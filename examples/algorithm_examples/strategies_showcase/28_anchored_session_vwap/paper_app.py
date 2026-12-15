"""运行长桥 VWAP 模拟组合，默认模式只检查账户和行情。"""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path

from dotenv import load_dotenv

from investing_algorithm_framework import LongbridgeClient, LongbridgeOAuthCredential
from investing_algorithm_framework.infrastructure.longbridge.operations import (
    preflight, reconcile_account, runtime_report,
)
from investing_algorithm_framework.infrastructure.longbridge.portfolio import portfolio_risk
from investing_algorithm_framework.infrastructure.longbridge.runner import (
    configure_app, retained_symbols, run_iterations, single_runner,
)
from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

if __package__:
    from .strategy import AnchoredSessionVWAP, RankedVWAPPortfolio, SessionControls, VWAPExecutor
    from .universe import load_universe
else:
    from strategy import AnchoredSessionVWAP, RankedVWAPPortfolio, SessionControls, VWAPExecutor
    from universe import load_universe

SYMBOLS = ("SPY.US", "QQQ.US")


class PaperReconciliation:
    def __init__(self, client, app, capital, peer_directories=(), *, allow_external_positions=False):
        self.client, self.app, self.capital = client, app, capital
        self.peer_directories = peer_directories
        self.allow_external_positions = allow_external_positions
        self.checked = False

    def execute(self, strategy, context, data):
        # 事件循环先同步已知成交，再运行策略钩子。所有标的共用同一轮对账，
        # 人工委托或现金差异只阻断开仓；查询故障也不能让已持久化的退出停掉。
        if self.checked:
            return
        self.checked = True
        try:
            result = reconcile_account(
                self.client, self.app, self.capital, self.peer_directories,
                allow_external_positions=self.allow_external_positions,
            )
        except Exception as exc:
            self.client.entry_blockers = [f"Account reconciliation failed: {exc}"]
        else:
            self.client.entry_blockers = result["entry_blockers"]
            self.client.external_positions = result["external_positions"]


def build_app(client, directory, capital, spy_filter, *, groups=None, tracked=None,
              fee_bps=2.5, exit_slip_bps=2):
    if not client.paper:
        raise ValueError("This runner requires a Longbridge paper account")
    app = configure_app(client, directory, capital)
    # 已有账本在每轮开仓前检查券商现金，余额不足时仍须先同步成交和允许减仓。
    app.container.portfolio_sync_service.add_kwargs(check_initialized_cash=False)
    ranked = groups is not None
    active = groups if ranked else SYMBOLS
    if tracked is None:
        app.initialize_config()
        app.initialize_storage()
        retained = retained_symbols(client, app, directory)
        tracked = tuple(dict.fromkeys((*active, *sorted(retained))))
    executor = VWAPExecutor(client, ranked=ranked, fee_bps=fee_bps,
                            exit_slip_bps=exit_slip_bps,
                            max_positions=2, total_risk_fraction=0.01)
    members = [
        AnchoredSessionVWAP(
            target, spy_filter=spy_filter and target in active, executor=executor,
            runtime=SessionControls(client, directory, limit_ttl=60),
            entry_enabled=target in active,
            risk_group=groups.get(target) if ranked else None,
        )
        for target in tracked
    ]
    if ranked and members:
        app.add_strategy(RankedVWAPPortfolio(members, executor))
    elif not ranked:
        for member in members:
            app.add_strategy(member)
    return app


class PaperSession:
    def __init__(self, client, args):
        self.client, self.args = client, args
        self.app, self.key = None, None
        self.tracked = SYMBOLS
        self.selection_issue = None

    def refresh(self, now):
        args = self.args
        groups = None
        self.selection_issue = None
        if args.universe_dir is not None:
            try:
                groups = load_universe(args.universe_dir, now)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                groups, self.selection_issue = {}, str(exc)
        active = SYMBOLS if groups is None else tuple(groups)
        retained = retained_symbols(self.client, self.app, args.directory) if self.app else set()
        tracked = tuple(dict.fromkeys((*active, *sorted(retained))))
        key = (None if groups is None else tuple(groups.items()), tracked)
        if self.app is None or self.key != key:
            # 账户目录中的持仓、工作单和提交标记决定掉池标的是否继续订阅。
            self.app = build_app(self.client, args.directory, args.capital, args.spy_filter,
                                 groups=groups, tracked=tracked if self.app else None,
                                 fee_bps=args.fee_bps, exit_slip_bps=args.exit_slip_bps)
            strategies = self.app.get_algorithm().strategies
            self.members = strategies[0].members if groups is not None and strategies else strategies
            self.tracked = tuple(member.symbols[0] for member in self.members)
            self.key = (key[0], self.tracked)
            self.reconciliation = PaperReconciliation(
                self.client, self.app, args.capital, args.peer_directory,
                allow_external_positions=args.allow_external_positions,
            )
            self.app.on_strategy_run(self.reconciliation)
        self.selected = active

    def tick(self):
        self.client.execution_issues = {}
        self.refresh(datetime.now(timezone.utc))
        self.reconciliation.checked = False
        report = self.app.run(number_of_iterations=1) if self.members else None
        subscriptions = set(self.tracked)
        if self.args.spy_filter and self.selected:
            subscriptions.add("SPY.US")
        self.client.retain_subscriptions(subscriptions)
        return runtime_report(
            self.client, self.app, self.args.directory, report, risk_reader=portfolio_risk,
            strategies=self.members, recent_order_limit=10, details={
                "spy_filter": self.args.spy_filter, "selected": list(self.selected),
                "managed": list(self.tracked), "selection_issue": self.selection_issue,
                "external_positions": vars(self.client).get("external_positions", {}),
            },
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("check", "paper"), default="check")
    parser.add_argument("--confirm-paper-account", action="store_true",
                        help="Confirm that OAuth was authorized against a Longbridge paper account")
    parser.add_argument("--capital", type=float, default=100000)
    parser.add_argument("--spy-filter", action="store_true")
    parser.add_argument("--universe-dir", type=Path, help="Use dated JSON produced by universe.py")
    parser.add_argument("--peer-directory", type=Path, action="append", default=[],
                        help="Read another strategy ledger for shared-account reconciliation")
    parser.add_argument("--allow-external-positions", action="store_true",
                        help="Allow entries in symbols without external account holdings")
    parser.add_argument("--fee-bps", type=float, default=2.5, help="Entry estimate fee per side")
    parser.add_argument("--exit-slip-bps", type=float, default=2, help="Entry estimate exit slippage")
    parser.add_argument("--directory", type=Path,
                        default=Path(__file__).parent / "resources" / "paper")
    parser.add_argument("--iterations", type=int, default=1, help="0 = continuous")
    args = parser.parse_args()
    if args.iterations < 0:
        parser.error("iterations must be nonnegative")
    if args.mode == "paper" and not args.confirm_paper_account:
        parser.error("--mode paper requires --confirm-paper-account; OAuth selects the account")
    # 模块和脚本两种入口都读取策略目录的 .env，已导出的环境变量仍优先。
    load_dotenv(Path(__file__).with_name(".env"), encoding="utf-8-sig")
    # 始终使用模拟环境；检查账户时提交开关保持关闭。阻断新仓不能同时阻断旧仓退出。
    client = LongbridgeClient(LongbridgeOAuthCredential(), paper=True, trading_enabled=False)
    try:
        with single_runner(args.directory):
            session = PaperSession(client, args)
            session.refresh(datetime.now(timezone.utc))
            check_symbols = set(session.tracked)
            if args.spy_filter and session.selected:
                check_symbols.add("SPY.US")
            checks = preflight(client, session.app, sorted(check_symbols), args.capital,
                               selection_issue=session.selection_issue, time_frame="5m",
                               minimum_bars=AnchoredSessionVWAP.minimum_bars,
                               peer_directories=args.peer_directory,
                               allow_external_positions=args.allow_external_positions)
            checks["paper_account_confirmed_by_operator"] = args.confirm_paper_account
            atomic_json(args.directory / "preflight.json", checks)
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
