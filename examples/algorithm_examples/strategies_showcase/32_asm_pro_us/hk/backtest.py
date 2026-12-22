"""港股多标的整手回放。各对照账户独立计算冷却、手续费、现金及剩余风险。"""

from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import json

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ...market_data import HK, buckets
from ..engine.backtest import Simulation
from ..engine.execution import Execution
from ..engine.ledger import Ledger
from ..market import MINUTE, Bar, Observation
from ..engine.replay import encode
from ..strategy.scan import scan_batch
from .data import digest, warmed_engine
from .history import parts
from .market import tick
from .pool import select


class HKLedger(Ledger):
    def __init__(self, config, lots):
        super().__init__(config, strategy="asm_pro_hk_backtest", order_fee=config.order_fee)
        self.lots = lots

    def lot_for(self, symbol):
        if symbol not in self.config.universe.symbols:
            raise ValueError("仅可撮合名单中的港股普通股")
        return self.lots[symbol]


class HistoricalExecution(Execution):
    def _fill(self, order, at, count, price):
        # 理论保护价、止盈价及压力滑点可能落在两档之间。按成交方向向不利一档取整。
        step = Decimal(str(tick(price, at.astimezone(HK).date())))
        direction = ROUND_CEILING if order.side == "buy" else ROUND_FLOOR
        rounded = (Decimal(str(price)) / step).to_integral_value(rounding=direction) * step
        super()._fill(order, at, count, float(rounded))

    def _buy(self, order, at, quote):
        # 分钟开盘代理必须严格晚于信号，跳过与决策同时的开盘报价。
        if at > order.created:
            super()._buy(order, at, quote)

    def _sell(self, order, at, reference):
        if order.reason in ("spread_exit", "trail_exit") and at <= order.created:
            return
        super()._sell(order, at, reference)


class HKSimulation(Simulation):
    zone = HK

    def __init__(self, config, lots, days, slip):
        super().__init__(config)
        self.book = HKLedger(config, lots)
        self.execution = HistoricalExecution(self.book, slippage_bps=slip, timeout_minutes=15)
        self.sessions = {s.date: s for s in days}
        self.funnel = Counter()
        self.rr_failures = Counter()
        self.high = self.book.equity
        self.drawdown = self.peak = self.max_count = 0

    def capture(self, now, report, rows):
        super().capture(now, report, rows)
        for row in report["results"]:
            if not row["selected"]:
                continue
            self.funnel["selected_slots"] += 1
            checks = rows.get(row["symbol"], {}).get("checks", {})
            if not checks.get("windows_ready"):
                continue
            self.funnel["ready"] += 1
            if not checks.get("spread_above_entry"):
                continue
            self.funnel["spread"] += 1
            if checks.get("rr_allowed"):
                self.funnel["spread_and_rr"] += 1
            else:
                self.rr_failures[rows[row["symbol"]]["net_long"]["reason"] or "rr_below_min"] += 1
        self.funnel["candidates"] += len(report["candidates"])
        self.funnel["competing_batches"] += int(len(report["candidates"]) > 1)

    def audit(self):
        equity = self.book.equity
        self.high = max(self.high, equity)
        self.drawdown = max(self.drawdown, 1 - equity / self.high)
        state = self.book.portfolio()
        self.peak = max(self.peak, state["position_risk"] + state["pending_risk"])
        self.max_count = max(self.max_count, len(self.book.positions))

    def summary(self):
        book = self.book
        for event in book.log:
            if event["kind"] == "intent" and (event["planned_cash"] > event["entry_cash"] + 1e-7
                    or event["planned_risk"] > event["remaining_risk"] + 1e-7):
                raise ValueError("回放出现超预算意图")
        for order in book.orders.values():
            if order.filled % book.lot_for(order.symbol):
                raise ValueError("出现非整手成交")
        entries = [o for o in book.orders.values() if o.side == "buy" and o.filled]
        return dict(net_hkd=round(book.equity - book.config.risk.capital, 2),
                    fees_hkd=round(book.fees, 2), max_drawdown_pct=round(self.drawdown * 100, 4),
                    entries=len(entries), symbols=len({o.symbol for o in entries}),
                    peak_risk_hkd=round(self.peak, 2), peak_positions=self.max_count,
                    open_positions=len(book.positions), funnel=dict(self.funnel),
                    rr_failures=dict(self.rr_failures),
                    quote_rejections=dict(Counter(e["rejection"] for e in book.log
                                                  if e["kind"] == "quote" and e["rejection"])),
                    rejected=dict(Counter(e["reason"] for e in book.log if e["kind"] == "risk_rejected")),
                    exits=dict(Counter(o.reason for o in book.orders.values() if o.side == "sell" and o.filled)))


def inputs(config, previous, days, info):
    expected = {*config.universe.symbols, config.universe.benchmark}
    if (set(info["lots"]) != expected or info["start"] != str(days[0].date)
            or info["end"] != str(days[-1].date)):
        raise ValueError("港股回测日期或名单绑定错误")
    grid = {t for session in days for t, _, _ in buckets(session, 1)}
    history, minutes = {}, defaultdict(dict)
    for symbol in sorted(expected):
        history[symbol] = []
        chunks = list(parts(None, symbol, previous, days))
        if [digest(p) for p in chunks] != info["hashes"][symbol]:
            raise ValueError("港股行情分片已变更")
        for part in chunks:
            if part["key"]["span"] == 15:
                history[symbol].extend(part["rows"])
                continue
            for stamp, o, h, low, c, volume, amount in part["rows"]:
                start = datetime.fromtimestamp(stamp, timezone.utc)
                if start not in grid or symbol in minutes[start]:
                    raise ValueError("回测分钟重复或越界")
                end = start + MINUTE
                bar = Bar(symbol, start, end, o, h, low, c, volume, available_at=end, turnover=amount)
                minutes[start][symbol] = Observation(symbol, start, end, bar, source=part["source"],
                                                      assumed_at_close=True)
    return history, minutes


def session_batches(stream, session, minutes, accounts):
    """所有账户先用本分钟开盘价，再接收闭合数据。只在批次边界交还控制权。"""
    batch = stream.advance(session.open)
    for sim in accounts:
        sim.before(session.open, batch)
    for start, end, _ in buckets(session, 1):
        if start == session.break_end:
            stream.advance(start)
        minute = minutes.get(start, {})
        quotes = {s: r.bar.open for s, r in minute.items()}
        for sim in accounts:
            if end in (session.break_start, session.close):
                sim.book.cancel_entries(start, "entry_expired")
            sim.execution.open_minute(start, quotes)
            sim.audit()
        batch = stream.advance(end, minute.values())
        for sim in accounts:
            sim.before(end, batch)
        if (end - session.open) % (15 * MINUTE) == 0 * MINUTE:
            yield end, batch
        for sim in accounts:
            sim.audit()
    for sim in accounts:
        sim.after(session.close)


def decide(sim, engine, pool, session, end, rows):
    book = sim.book
    if end == session.close:
        # 连续交易结束时不把末批退出信号延到次日开盘执行。
        book.cancel_entries(end, "session_end", "expired")
        return
    report = scan_batch(book.config, pool, end, rows, held=set(book.positions),
                        pending=set(book.working), engine=engine, session=session)
    sim.capture(end, report, rows)
    if session.trading_at(end):
        sim.release(end, end, report, engine)


def simulate(config, previous, days, lots, history, minutes, slip=0):
    sessions = {s.date: s for s in [*previous, *days]}
    engine = warmed_engine(config, sessions, previous, history)
    sim = HKSimulation(config, lots, days, slip)
    prior = list(previous)
    for session in days:
        pool = select(config, session.date, prior, engine.stream, lots)
        for end, batch in session_batches(engine.stream, session, minutes, [sim]):
            rows = engine.evaluate_batch(batch, held=sim.book.positions, pending=sim.book.working,
                                         eligible=pool.symbols)
            decide(sim, engine, pool, session, end, rows)
        prior.append(session)
    return sim


def replay(config, previous, days, info, directory):
    history, minutes = inputs(config, previous, days, info)
    raw = config.model_copy(update={"spread": config.spread.model_copy(update={"ranking": "spread"})})
    results = {}
    for name, profile, slip in (("combined", config, 0), ("spread", raw, 0), ("stress", config, 5)):
        print(f"回放 {name}，共 {len(days)} 个交易日", flush=True)
        sim = simulate(profile, previous, days, info["lots"], history, minutes, slip)
        results[name] = sim.summary()
        detail = sim.result()
        detail.update(lot=info["lots"], currency="HKD", summary=results[name],
                      assumptions=["minute_open_proxy_after_signal", "fixed_list_and_current_lots",
                                   "no_corporate_action_adjustments", "no_depth_or_queue"])
        atomic_json(directory / f"{name}.json", json.loads(encode(detail)))
        del sim
    missing = {span: sum(s["missing"][span] for s in info["stats"].values()) for span in ("1", "15")}
    output = dict(start=info["start"], end=info["end"], days=len(days), missing=missing,
                  lot_as_of=info["lot_as_of"], config=info["config"], results=results)
    atomic_json(directory / "results.json", output)
    print(json.dumps(output, ensure_ascii=False))
    return output
