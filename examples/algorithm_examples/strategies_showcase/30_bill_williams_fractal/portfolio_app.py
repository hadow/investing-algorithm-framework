"""读取每日候选池，在长桥模拟账户运行多标的分形突破。"""

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
from pathlib import Path

from dotenv import load_dotenv

from investing_algorithm_framework import LongbridgeClient, LongbridgeOAuthCredential, LongbridgeOrderExecutor
from investing_algorithm_framework.infrastructure.longbridge.operations import preflight, reconcile_account, runtime_report
from investing_algorithm_framework.infrastructure.longbridge.portfolio import portfolio_risk
from investing_algorithm_framework.infrastructure.longbridge.runner import (
    configure_app, retained_symbols, run_iterations, single_runner,
)
from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

if __package__:
    from .paper_app import BillWilliamsFractalStrategy, DIRECTORY, FractalPaperControls, paper_settings
    from .profitunity.config import PROFILES, settings_payload
    from .profitunity.risk.position_sizing import whole_share_entry
    from .screener import BASE, load_pool, pool_directory, pool_window
else:
    from paper_app import BillWilliamsFractalStrategy, DIRECTORY, FractalPaperControls, paper_settings
    from profitunity.config import PROFILES, settings_payload
    from profitunity.risk.position_sizing import whole_share_entry
    from screener import BASE, load_pool, pool_directory, pool_window


DEFAULT_UNIT_FRACTION = .40


@dataclass(frozen=True)
class EntryBudget:
    capital: float
    max_positions: int = 4
    risk_fraction: float = .02
    sizing: str = "auto"
    unit_fraction: float = DEFAULT_UNIT_FRACTION

    def __post_init__(self):
        if not math.isfinite(self.capital) or self.capital <= 0 or self.max_positions < 1:
            raise ValueError("Capital and maximum positions must be positive")
        if not math.isfinite(self.risk_fraction) or not 0 < self.risk_fraction <= 1:
            raise ValueError("Risk fraction must be in (0, 1]")
        if self.sizing not in ("auto", "fixed"):
            raise ValueError("Sizing must be auto or fixed")
        if not math.isfinite(self.unit_fraction) or not 0 < self.unit_fraction <= 1:
            raise ValueError("Unit fraction must be in (0, 1]")

    def shares(self, context, symbol, price, held, stop_distance, fixed_shares):
        # 同一标的的加仓不再占一个名额，但仍增加所需风险额度。
        # 保护卖单预留的股份和还没成交的买单都由共享账本纳入计算。
        try:
            occupied, used = portfolio_risk(context)
        except (ValueError, TypeError, KeyError, AttributeError, IndexError) as exc:
            return 0, f"portfolio_risk_unavailable: {exc}"
        if symbol not in occupied and len(occupied) >= self.max_positions:
            return 0, "portfolio_slots_full"
        risk_limit = self.capital * self.risk_fraction
        if self.sizing == "fixed":
            if not context.has_balance("USD", price * fixed_shares, market="LONGBRIDGE"):
                return 0, "insufficient_entry_cash"
            if used + fixed_shares * stop_distance > risk_limit:
                return 0, "portfolio_risk_limit"
            return int(fixed_shares), None

        # 本地 USD 余额已扣除有效买单的资金预留，并经过券商账户对账。
        balance = context.get_position("USD", market="LONGBRIDGE")
        cash = float(balance.amount) if balance is not None else 0.0
        if not math.isfinite(cash):
            return 0, "entry_cash_unavailable"
        symbol_budget = self.capital / self.max_positions
        return whole_share_entry(price, held, cash, symbol_budget * self.unit_fraction,
                                 symbol_budget, stop_distance, risk_limit - used)


class PaperPortfolio:
    def __init__(self, client, directory, pool_directory, settings, budget, peers=(), clock=None):
        if not client.paper:
            raise ValueError("The fractal portfolio requires a Longbridge paper account")
        self.client, self.settings, self.budget = client, settings, budget
        self.directory, self.pool_directory = Path(directory), Path(pool_directory)
        self.peers = peers
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.app, self.members = None, {}

    def _new_app(self):
        executor = LongbridgeOrderExecutor(self.client, paper_stop_orders=True, paper_stop_buy_day_only=True)
        app = configure_app(self.client, self.directory, self.budget.capital, order_executor=executor)
        app.container.portfolio_sync_service.add_kwargs(check_initialized_cash=False)
        app.initialize_config()
        app.initialize_storage()
        return app

    def refresh(self):
        now = self.clock()
        self.selected, self.selection_date, self.selection_issue = (), None, None
        try:
            target, cutoff = pool_window(self.client, now)
            self.selection_date = target.isoformat()
            _, self.selected = load_pool(self.pool_directory, target, cutoff, now, self.settings)
            if not self.selected:
                self.selection_issue = "The current fractal pool has no eligible symbols"
        except Exception as exc:
            self.selection_issue = str(exc) or type(exc).__name__

        new = self.app is None
        if new:
            self.app = self._new_app()
        # 有持仓、有效委托、未知提交标记的标的都留在运行中。优先处理这些标的的风控。
        retained = retained_symbols(self.client, self.app, self.directory)
        tracked = tuple(dict.fromkeys((*sorted(retained), *self.selected)))
        if new or tuple(self.members) != tracked:
            if not new:
                self.app = self._new_app()
            previous = self.members
            self.members = {}
            for symbol in tracked:
                strategy = previous.get(symbol)
                if strategy is None:
                    runtime = FractalPaperControls(self.client, self.directory, clock=self.clock,
                                                   entry_budget=self.budget)
                    strategy = BillWilliamsFractalStrategy(symbol, BASE, self.settings, runtime)
                self.members[symbol] = strategy
                self.app.add_strategy(strategy)
            self.app.on_strategy_run(self)
        self.checked = False
        self.tradable = ()
        # 等本轮券商对账确认归属后才启用开仓。核对失败时仍调用策略维护保护卖单。
        for strategy in self.members.values():
            strategy.entry_enabled = False

    def _apply_account(self, account):
        outside = set(account["external_positions"]) | set(account["peer_strategy_positions"])
        self.ownership_blocked = sorted(set(self.selected) & outside)
        self.client.entry_blockers = list(account["entry_blockers"])
        self.tradable = tuple(symbol for symbol in self.selected
                              if symbol not in outside and not self.client.entry_blockers)
        for symbol, strategy in self.members.items():
            strategy.entry_enabled = symbol in self.tradable

    def execute(self, strategy, context, data):
        # 框架先同步委托成交，再调用这个钩子。一轮只读取一次账户级状态。
        if self.checked:
            return
        self.checked = True
        try:
            account = reconcile_account(self.client, self.app, self.budget.capital, self.peers,
                                        allow_external_positions=True)
        except Exception as exc:
            self.client.entry_blockers = [f"Account reconciliation failed: {exc}"]
        else:
            self._apply_account(account)

    def checks(self):
        self.refresh()
        checks = preflight(self.client, self.app, tuple(self.members), self.budget.capital,
                           selection_issue=self.selection_issue, time_frame=BASE,
                           minimum_bars=self.settings.minimum_bars, peer_directories=self.peers,
                           allow_external_positions=True, order_book_required=False)
        self._apply_account(checks)
        if self.selected and not self.tradable and not checks["entry_blockers"]:
            checks["issues"].append("All selected symbols are held outside this strategy ledger")
        checks.update(ready=not checks["issues"], **self.details())
        atomic_json(self.directory / "preflight.json", checks)
        return checks

    def details(self):
        return {"selection_date": self.selection_date, "selection_issue": self.selection_issue,
                "selected": list(self.selected), "managed": list(self.members),
                "entry_eligible": list(self.tradable), "ownership_blocked": self.ownership_blocked,
                "entry_sizing": {"mode": self.budget.sizing, "unit_fraction": self.budget.unit_fraction}}

    def tick(self):
        self.refresh()
        self.ownership_blocked = []
        report = self.app.run(number_of_iterations=1) if self.members else None
        self.client.retain_subscriptions(self.members)
        return runtime_report(self.client, self.app, self.directory, report,
                              risk_reader=portfolio_risk, details=self.details(), recent_order_limit=10)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("check", "paper"), default="check")
    parser.add_argument("--pool-directory", type=Path)
    parser.add_argument("--directory", type=Path)
    parser.add_argument("--settings", type=Path)
    parser.add_argument("--profile", choices=PROFILES)
    parser.add_argument("--tick-size", type=float, default=0.01)
    parser.add_argument("--capital", type=float, default=10_000)
    parser.add_argument("--max-positions", type=int, default=4)
    parser.add_argument("--risk-fraction", type=float, default=.02)
    parser.add_argument("--sizing", choices=("auto", "fixed"), default="auto",
                        help="Auto-size whole shares or use the configured fixed shares per order")
    parser.add_argument("--unit-fraction", type=float, default=DEFAULT_UNIT_FRACTION,
                        help="Maximum fraction of a symbol's capital allocation per auto-sized order")
    parser.add_argument("--peer-directory", action="append", type=Path, default=[])
    parser.add_argument("--iterations", type=int, default=0, help="0 = keep running")
    parser.add_argument("--env-file", type=Path, default=DIRECTORY / ".env")
    args = parser.parse_args()
    if args.iterations < 0:
        parser.error("--iterations must be nonnegative")
    # 下单规模可以在重启时调整，沿用老账本的策略参数与组合预算签名。
    budget_data = {"capital": args.capital, "max_positions": args.max_positions,
                   "risk_fraction": args.risk_fraction}
    try:
        settings = paper_settings(args.settings, args.tick_size, args.profile)
        budget = EntryBudget(**budget_data, sizing=args.sizing, unit_fraction=args.unit_fraction)
    except (OSError, TypeError, ValueError) as exc:
        parser.error(str(exc))
    args.pool_directory = args.pool_directory or pool_directory(settings.profile)
    ledger = "portfolio" if settings.profile == "pine" else "portfolio-profitunity"
    args.directory = args.directory or DIRECTORY / "resources" / "paper" / ledger
    load_dotenv(args.env_file, encoding="utf-8-sig")
    client = LongbridgeClient(LongbridgeOAuthCredential(), paper=True, trading_enabled=False, yahoo_warmup=True)
    try:
        with single_runner(args.directory):
            identity = {"time_frame": BASE, "settings": settings_payload(settings), "budget": budget_data}
            binding = args.directory / "strategy.json"
            if binding.exists() and json.loads(binding.read_text(encoding="utf-8")) != identity:
                parser.error("Strategy or risk settings differ from this paper ledger")
            atomic_json(binding, identity)
            session = PaperPortfolio(client, args.directory, args.pool_directory, settings, budget,
                                     peers=args.peer_directory)
            checks = session.checks()
            print(json.dumps(checks, indent=2), flush=True)
            if args.mode == "check":
                return 0 if checks["ready"] else 2
            client.trading_enabled = True
            run_iterations(session.tick, args.iterations, args.directory, "paper")
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
