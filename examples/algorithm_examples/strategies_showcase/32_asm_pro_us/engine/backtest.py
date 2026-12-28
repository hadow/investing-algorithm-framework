"""阶段 06 的本地事件回测。没有券商上下文、网络连接或外部交易接口。"""

from collections import Counter
from itertools import tee
from math import isfinite

from ..data.actions import ActionEvent
from ..config import STRATEGY_VERSION
from ..data.events import CloseEvent
from .execution import Execution
from .ledger import Ledger
from ..market import MINUTE, NY
from ..strategy.scan import account_order, replay


class OpeningQuotes:
    """历史研究假设按时分钟的 Open 可独立观察。只向撮合器暴露这个字段。"""

    def __init__(self, observations):
        self.source = iter(observations)
        self.next = next(self.source, None)

    def at(self, stamp):
        prices, conflicts = {}, set()
        while self.next is not None and self.next.available_at <= stamp + MINUTE:
            item = self.next
            self.next = next(self.source, None)
            if item.start != stamp or item.bar is None:
                continue
            price = item.bar.open
            if prices.setdefault(item.symbol, price) != price:
                conflicts.add(item.symbol)
        for symbol in conflicts:
            del prices[symbol]
        return prices


class Simulation:
    observed_prices = False
    zone = NY

    def __init__(self, config, *, strategy="asm_pro_us", lot=1, order_fee=None, **execution):
        self.book = Ledger(config, strategy=strategy, lot=lot, order_fee=order_fee)
        self.execution = Execution(self.book, **execution)
        self.sessions = {}
        self.days = []
        self.pools = {}
        self.signals = []
        self.warnings = set()
        if getattr(config, "allow_short", False):
            self.warnings.add("short_borrow_availability_fees_and_recalls_not_modeled")
        self.counts = Counter()

    def prepare(self, inputs, sessions, first, last, ticks):
        # 两条输入流共用同一份有序缓存。开盘代理与真实闭合行情分两个事件消费。
        closed, quotes = tee(inputs)
        self.quotes = OpeningQuotes(quotes)
        for session in sessions:
            if first <= session.date <= last:
                self.sessions[session.date] = session
                ticks.update(session.open + i * MINUTE
                             for i in range((session.close - session.open) // MINUTE + 1))
        return closed

    def before(self, now, batch):
        session = self.sessions.get(now.astimezone(self.zone).date())
        self.current = None
        if session is None or not session.open <= now <= session.close or now.second or now.microsecond:
            return
        self.current = session
        if now == session.open:
            actions = [event for event in batch if isinstance(event, ActionEvent)]
            self.book.session(session, actions)
            self.execution.volume.clear()
            self.execution.sold.clear()
        else:
            # 迟到的分钟只送入因子历史，不允许按历史价格补做撮合。
            bars = {e.raw.symbol: e.raw for e in batch if isinstance(e, CloseEvent)
                    and e.minutes == 1 and e.raw.end == now}
            self.execution.close_minute(now, bars)

    def capture(self, now, report, rows):
        self.execution.signal_close(now, rows, self.current)
        report["equity"] = self.book.equity
        report["blocked"] = ("loss_lock" if self.book.locked else
                             "stale_mark" if self.book.stale else "")
        report["sold"] = sorted(self.execution.sold)
        self.execution.sold.clear()
        self.warnings.update(report["warnings"])
        if report["date"] not in self.pools:
            self.pools[report["date"]] = {k: report[k] for k in ("cutoff", "selected", "excluded")}
        self.counts["batches"] += 1
        self.counts["missing"] += len(report["delayed"])
        self.counts["candidates"] += len(report["candidates"])
        for row in report["results"]:
            raw = rows.get(row["symbol"])
            if raw and (row["candidate"] or raw["signal_long"] or raw["signal_short"]):
                # 信号仅作诊断，实际开仓必须通过候选和共享账本复核。
                self.signals.append(dict(row, end=report["end"], signal_short=raw["signal_short"]))

    def release(self, now, end, report, engine):
        # 同批共用收盘时点净值。等待期间不读取之后的分数替换原候选。
        session = self.sessions[end.astimezone(self.zone).date()]
        cutoff = session.close if self.book.config.allow_overnight else session.close - 15 * MINUTE
        blocked = set(report["sold"]) | self.execution.sold | self.book.occupied
        batch = []
        for symbol in account_order(report, blocked):
            gate = engine.gates[symbol]
            candidate = gate.candidate
            reason = report["blocked"]
            if symbol in report["sold"] or symbol in self.execution.sold:
                reason = "sold_same_bar"
            if (not candidate or candidate.end != end or now >= end + 15 * MINUTE
                    or now >= cutoff or (getattr(self.book.config, "overnight_limits", None)
                                         and candidate.levels.direction == 1
                                         and now >= session.close - 15 * MINUTE)):
                reason = "expired_batch"
            if reason:
                self.book.record(now, "risk_rejected", symbol=symbol,
                                 signal_at=end.isoformat(), reason=reason)
                continue
            batch.append(candidate)
        for candidate, order in self.book.reserve_ranked(batch, now, report["equity"]):
            if order:
                # 候选按时到达且仍是当前批，只有实际冻结成功才启动标的冷却。
                engine.gates[candidate.symbol].record_intent(candidate)

    def has_opening(self, now):
        return self.current is not None and now < self.current.close

    def after(self, now):
        session = self.current
        if session is None:
            return
        if now < session.close:
            self.last_prices = self.quotes.at(now)
            self.execution.open_minute(now, self.last_prices)
        else:
            self.days.append(dict(date=session.date.isoformat(), **self.book.snapshot()))

    def result(self):
        book = self.book
        return dict(
            strategy_version=STRATEGY_VERSION, strategy=book.strategy,
            config_hash=book.config.config_hash(), variant=book.config.variant,
            trading_writes_enabled=False, mode="offline", warnings=sorted(self.warnings),
            fee_bps=book.config.fee_bps, order_fee_model=book.order_fee is not None,
            delay_minutes=self.execution.delay // MINUTE, slippage_bps=self.execution.slip * 10000,
            participation=self.execution.participation, lot=book.lot,
            initial_cash=book.config.risk.capital, counts=dict(self.counts),
            universe=self.pools, days=self.days, final=book.snapshot(),
            signals=self.signals, events=book.log,
            holdings={s: p.payload() for s, p in book.positions.items()},
            outstanding=[o.payload() for o in book.working.values()],
        )


def backtest(config, history, membership, first, last, *, daily=None, wait_seconds=0,
             tick_size=0.01, **options):
    simulation = Simulation(config, **options)
    simulation.warnings.add("no_action_file" if history.actions is None else "action_coverage_unverified")
    simulation.warnings.add("idealized_open_proxy")
    for name in ("assumed_raw", "assumed_at_close"):
        if any(stats[name] for stats in history.quality.values()):
            simulation.warnings.add(name)
    for _ in replay(config, history, membership, first, last, daily=daily, wait_seconds=wait_seconds,
                    tick_size=tick_size, simulation=simulation):
        pass
    return simulation.result()


def simulation_options(config, args):
    if args.held_symbols or args.pending_symbols:
        raise ValueError("回测从初始现金开始，不能注入外部持仓或挂单")
    minimum = args.minimum_fee
    order_fee = None
    if minimum is not None:
        if not isfinite(minimum) or minimum < 0:
            raise ValueError("最低佣金无效")

        def order_fee(side, price, quantity):
            return max(minimum, price * quantity * config.fee_bps / 10000)

    return dict(
        wait_seconds=args.wait_seconds or 0,
        tick_size=0.01 if args.tick_size is None else args.tick_size,
        delay_minutes=args.delay_minutes or 0, slippage_bps=args.slippage_bps or 0,
        participation=args.participation, timeout_minutes=args.timeout_minutes,
        lot=1 if args.lot is None else args.lot, order_fee=order_fee,
    )


def run(config, history, members, first, last, daily, args):
    result = backtest(config, history, members, first, last, daily=daily,
                      **simulation_options(config, args))
    result.update(minimum_fee=args.minimum_fee, timeout_minutes=args.timeout_minutes,
                  wait_seconds=args.wait_seconds or 0)
    return result
