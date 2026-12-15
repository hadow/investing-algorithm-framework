# SPDX-License-Identifier: GPL-3.0-or-later
"""运行 ASM Pro 长桥美股模拟账户，默认只读预检。"""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path

from dotenv import load_dotenv

from investing_algorithm_framework import LongbridgeClient, LongbridgeOAuthCredential
from investing_algorithm_framework.infrastructure.data_providers.longbridge import candle_frame
from investing_algorithm_framework.infrastructure.longbridge.operations import (
    preflight, reconcile_account, runtime_report,
)
from investing_algorithm_framework.infrastructure.longbridge.portfolio import portfolio_risk
from investing_algorithm_framework.infrastructure.longbridge.runner import (
    configure_app, retained_symbols, run_iterations, single_runner,
)
from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from .market import BASE, HIGHER, HISTORY, MarketHistory, trading_day
from .screener import DIRECTORY, POOL, load_pool
from .strategy import ASMExecutor, ASMRuntime, ApexSignalMatrix


class Reconciliation:
    def __init__(self, session):
        self.session = session
        self.checked = False

    def execute(self, strategy, context, data):
        if self.checked:
            return
        self.checked = True
        session = self.session
        try:
            account = reconcile_account(
                session.client, session.app, session.args.capital, session.args.peer_directory,
                allow_external_positions=session.args.allow_external_positions,
            )
        except Exception as exc:
            session.client.entry_blockers = [f"Account reconciliation failed: {exc}"]
        else:
            session.client.entry_blockers = account["entry_blockers"]
            session.client.external_positions = account["external_positions"]


class PaperSession:
    def __init__(self, client, args, *, clock=None):
        if not client.paper:
            raise ValueError("ASM runner requires the Longbridge paper environment")
        self.client, self.args = client, args
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.history = MarketHistory(client, args.directory / "history")
        self.executor = ASMExecutor(client, max_positions=4, total_risk_fraction=.02)
        self.app = None
        self._wired = False
        self.members = {}

    def _new_app(self):
        app = configure_app(self.client, self.args.directory, self.args.capital)
        # 券商账户短缺现金时只阻断新增仓位，已有模拟仓仍可卖出。
        app.container.portfolio_sync_service.add_kwargs(check_initialized_cash=False)
        app.initialize_config()
        app.initialize_storage()
        return app

    def refresh(self):
        self.selection_issue = None
        now = self.clock()
        try:
            day = trading_day(self.client, now)
            self.selected, min_room = load_pool(self.args.universe_dir, day, now)
            if not self.selected:
                self.selection_issue = "ASM stock pool has no eligible symbols"
        except Exception as exc:
            self.selected, min_room = (), .75
            self.selection_issue = str(exc) or type(exc).__name__

        if self.app is None:
            self.app = self._new_app()
        retained = retained_symbols(self.client, self.app, self.args.directory)
        # 风险监控覆盖股票池、持仓和挂单。先处理已有敞口，再按选股顺序尝试开仓。
        active = set(self.selected)
        tracked = tuple(dict.fromkeys((*sorted(retained), *self.selected)))
        if self._wired and tuple(self.members) != tracked:
            self.app = self._new_app()
            self._wired = False
        if not self._wired:
            self.members = {
                symbol: ApexSignalMatrix(
                    symbol, self.history, executor=self.executor,
                    runtime=ASMRuntime(self.client, self.args.directory, limit_ttl=120, clock=self.clock),
                    entry_enabled=symbol in active, min_room=min_room,
                )
                for symbol in tracked
            }
            for member in self.members.values():
                self.app.add_strategy(member)
            self.reconciliation = Reconciliation(self)
            self.app.on_strategy_run(self.reconciliation)
            self._wired = True
        else:
            for symbol, member in self.members.items():
                member.entry_enabled = symbol in active
                member.min_room = min_room

    def checks(self):
        self.refresh()
        report = preflight(
            self.client, self.app, tuple(self.members), self.args.capital,
            selection_issue=self.selection_issue, time_frame=BASE, minimum_bars=1,
            peer_directories=self.args.peer_directory,
            allow_external_positions=self.args.allow_external_positions,
        )
        now = self.clock()
        for symbol, strategy in self.members.items():
            try:
                bars, higher = (
                    candle_frame(self.client.get_candlesticks(symbol, period, count=HISTORY[period]),
                                 pandas=True)
                    for period in (BASE, HIGHER)
                )
                result = strategy.prepare({strategy.data_key: bars, strategy.higher_key: higher})
                report["checks"].setdefault(symbol, {})["asm_score_ready"] = (
                    bool(result.score_long.notna().iloc[-1])
                )
                if not report["checks"][symbol]["asm_score_ready"]:
                    raise ValueError("ASM score is not ready")
            except Exception as exc:
                report["issues"].append(f"{symbol}: {exc}")
            else:
                report["checks"][symbol]["asm_checked_at"] = now.isoformat()
        report["ready"] = not report["issues"]
        report["selected"] = list(self.selected)
        atomic_json(self.args.directory / "preflight.json", report)
        return report

    def tick(self):
        self.client.execution_issues = {}
        self.refresh()
        self.reconciliation.checked = False
        result = self.app.run(number_of_iterations=1) if self.members else None
        self.client.retain_subscriptions(self.members)
        self.history.retain(self.members)
        return runtime_report(
            self.client, self.app, self.args.directory, result,
            risk_reader=portfolio_risk, strategies=list(self.members.values()), recent_order_limit=10,
            details={"selected": list(self.selected), "managed": list(self.members),
                     "selection_issue": self.selection_issue},
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("check", "paper"), default="check")
    parser.add_argument("--confirm-paper-account", action="store_true",
                        help="Confirm that OAuth was authorized against a Longbridge paper account")
    parser.add_argument("--capital", type=float, default=100_000)
    parser.add_argument("--universe-dir", type=Path, default=POOL)
    parser.add_argument("--directory", type=Path, default=DIRECTORY / "resources" / "paper")
    parser.add_argument("--peer-directory", type=Path, action="append", default=[])
    parser.add_argument("--allow-external-positions", action="store_true")
    parser.add_argument("--iterations", type=int, default=1, help="0 = continuous")
    args = parser.parse_args()
    if args.iterations < 0:
        parser.error("iterations must be nonnegative")
    if args.mode == "paper" and not args.confirm_paper_account:
        parser.error("--mode paper requires --confirm-paper-account")
    load_dotenv(DIRECTORY / ".env", encoding="utf-8-sig")
    client = LongbridgeClient(LongbridgeOAuthCredential(), paper=True, trading_enabled=False)
    try:
        with single_runner(args.directory):
            session = PaperSession(client, args)
            checks = session.checks()
            print(json.dumps(checks, indent=2), flush=True)
            if args.mode == "check":
                return 0 if checks["ready"] else 2
            client.entry_blockers = checks["entry_blockers"]
            client.external_positions = checks["external_positions"]
            client.trading_enabled = True
            run_iterations(session.tick, args.iterations, args.directory, "paper")
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
