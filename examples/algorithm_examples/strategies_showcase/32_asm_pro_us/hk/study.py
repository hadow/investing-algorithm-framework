"""港股离线配对研究。固定原始评分，分别改变执行空间、成本与持仓退出。"""

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ...market_data import buckets
from ..strategy.enhanced import EntryGate, Switches
from ..data.events import CloseEvent
from ..market import Bar, MINUTE, Observation
from ..engine.replay import encode
from ..strategy.space import net_space
from .backtest import HKSimulation, HistoricalExecution, decide, session_batches
from .data import digest, warmed_engine
from .study_data import load_rows, screen


@dataclass(frozen=True)
class Case:
    name: str
    min_rr: float | None = None
    fee_bps: float | None = None
    slip: int = 0
    atr: float | None = None
    trend: bool = False


CASES = (
    Case("baseline"), Case("rr_11", min_rr=1.1), Case("rr_15", min_rr=1.5),
    Case("fee_12", fee_bps=12.0), Case("fee_25", fee_bps=25.0), Case("slip_5", slip=5),
    Case("atr_3", atr=3), Case("trend", trend=True), Case("atr_3_trend", atr=3, trend=True),
    Case("atr_3_slip_5", atr=3, slip=5),
)


class TrendExecution(HistoricalExecution):
    def _targets(self, symbol, p, at, high):
        # 到达 1R 后只启动原有保本与跟踪保护。整手不足三份也能管理，不虚构止盈成交。
        if p.first_at is not None or high < p.first:
            return
        order = self.book.working.get(symbol)
        if order and order.side == "buy":
            self.book.cancel(order, at, "trend_armed")
        p.first_at = at
        self.book.record(at, "trend_armed", symbol=symbol, entry_id=p.entry_id, trigger=p.first)


def execution_row(base, config, atr):
    row = base.copy()
    target = base["target_long"] if atr is None else base["close"] + atr * base["atr_safe"]
    space = net_space(base["close"], base["stop_long"], target, config.fee_bps,
                      min_rr=config.min_rr)
    # 不把新目标或压力费用回写到综合评分，否则无法分辨评分与成交复核的影响。
    row.update(target_long=target, net_long=asdict(space), rr_long=space.rr or 0.0)
    return row


class Trial:
    def __init__(self, case, config, engine, lots, days):
        self.case = case
        self.config = config.model_copy(update={"min_rr": case.min_rr or config.min_rr,
                                                "fee_bps": case.fee_bps or config.fee_bps})
        self.sim = HKSimulation(self.config, lots, days, case.slip)
        if case.trend:
            self.sim.execution = TrendExecution(self.sim.book, slippage_bps=case.slip, timeout_minutes=15)
        self.stream = engine.stream
        # 分差模式没有上穿状态。预热不产生入场意图，冷却从首次成功冻结资金开始。
        self.gates = {s: EntryGate(self.config, Switches()) for s in engine.inputs}

    def evaluate(self, base, session, pool, end):
        book = self.sim.book
        benchmark = base.get(self.config.universe.benchmark)
        rows = {}
        for symbol, raw in base.items():
            row = execution_row(raw, self.config, self.case.atr)
            self.gates[symbol].evaluate(row, benchmark, held=symbol in book.positions,
                                        pending=symbol in book.working, eligible=symbol in pool.symbols,
                                        executable=session.trading_at(end))
            rows[symbol] = row
        decide(self.sim, self, pool, session, end, rows)


def inputs(config, previous, days, info):
    lots, active = info["lots"], set(info["active"])
    if set(lots) != {*config.universe.symbols, config.universe.benchmark}:
        raise ValueError("港股研究名单不一致")
    history = {}

    def archive():
        cutoff = days[0].open.timestamp()
        for s, rows in load_rows(None, lots, previous + days, 15, info):
            if s in active:
                history[s] = [row for row in rows if row[0] < cutoff]
            yield s, rows

    pools = screen(config, lots, previous, days, archive())
    expected = {s for pool in pools.values() for s in pool.symbols} | {config.universe.benchmark}
    if active != expected or info["pools"] != {str(d): list(p.symbols) for d, p in pools.items()}:
        raise ValueError("港股研究名单无法按前收盘复现")
    grid = {start for day in days for start, _, _ in buckets(day, 1)}
    minutes = defaultdict(dict)
    for symbol, rows in load_rows(None, active, days, 1, info, with_source=True):
        for (stamp, o, h, low, c, volume, amount), source in rows:
            start = datetime.fromtimestamp(stamp, timezone.utc)
            if start not in grid or symbol in minutes[start]:
                raise ValueError("回测分钟重复或越界")
            end = start + MINUTE
            bar = Bar(symbol, start, end, o, h, low, c, volume, available_at=end, turnover=amount)
            minutes[start][symbol] = Observation(symbol, start, end, bar, source=source,
                                                  assumed_at_close=True)
    return history, minutes, pools


def audit_windows(counts, batch, pool):
    """按首个缺失条件归因。原生 15 分钟仅用于盘前选股，不替代执行期缺失的分钟。"""
    inputs = {e.raw.symbol: e.decision for e in batch if isinstance(e, CloseEvent) and e.minutes == 15}
    for s in pool.symbols:
        item = inputs.get(s)
        if item is None:
            counts["missing_signal"] += 1
        elif item.signal_count < 200:
            counts["signal_history"] += 1
        elif item.higher is None or item.higher_count < 200:
            counts["higher_history"] += 1
        elif item.daily_count < 20:
            counts["daily_history"] += 1
        elif item.slot_count < 20:
            counts["slot_history"] += 1
        else:
            counts["ready"] += 1


def compare(config, previous, days, info, directory):
    print("核验历史分片并复算每日股票池", flush=True)
    history, minutes, pools = inputs(config, previous, days, info)
    symbols = sorted(set(history) - {config.universe.benchmark})
    universe = config.universe.model_copy(update={"symbols": symbols})
    sessions = {s.date: s for s in previous + days}
    print(f"预热 {len(history)} 个行情序列，独立回放 {len(CASES)} 组", flush=True)
    engine = warmed_engine(config.model_copy(update={"universe": universe}), sessions, previous, history)
    trials = [Trial(case, config, engine, info["lots"], days) for case in CASES]
    accounts = [trial.sim for trial in trials]
    windows = Counter()
    for i, session in enumerate(days, 1):
        pool = pools[session.date]
        print(f"[{i}/{len(days)}] {session.date} 入选 {len(pool.symbols)} 只", flush=True)
        for end, batch in session_batches(engine.stream, session, minutes, accounts):
            if end != session.close:
                audit_windows(windows, batch, pool)
            base = engine.evaluate_batch(batch, eligible=pool.symbols)
            for trial in trials:
                trial.evaluate(base, session, pool, end)

    output = dict(config=config.config_hash(), manifest=digest(info), start=str(days[0].date),
                  end=str(days[-1].date), days=len(days), members=len(config.universe.symbols),
                  selected=len(symbols), missing=info["missing"], sources=info["sources"],
                  unavailable=info.get("unavailable", {}), windows=dict(windows),
                  lot_as_of=info["lot_as_of"], trading_enabled=False, results={})
    split = len(days) * 2 // 3
    for trial in trials:
        sim, case = trial.sim, trial.case
        summary = sim.summary()
        funnel = summary["funnel"]
        if (windows["ready"] != funnel.get("ready", 0)
                or sum(windows.values()) != funnel.get("selected_slots", 0)):
            raise ValueError("批次窗口与候选统计不一致")
        if split:
            first = sim.days[split - 1]["equity"]
            summary.update(split_after=sim.days[split - 1]["date"],
                           early_hkd=round(first - config.risk.capital, 2),
                           late_hkd=round(sim.book.equity - first, 2))
        summary.update(case=asdict(case), min_rr=trial.config.min_rr, fee_bps=trial.config.fee_bps)
        output["results"][case.name] = summary
        detail = sim.result()
        detail.update(summary=summary, manifest=output["manifest"], lot=info["lots"], currency="HKD",
                      assumptions=["fixed_baseline_scores", "minute_open_proxy_after_signal",
                                   "fixed_list_and_current_lots", "no_corporate_action_adjustments",
                                   "no_depth_or_queue"])
        atomic_json(directory / f"{case.name}.json", json.loads(encode(detail)))
        print(case.name, summary["entries"], summary["net_hkd"], summary["max_drawdown_pct"], flush=True)
    atomic_json(directory / "results.json", output)
    return output
