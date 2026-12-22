"""研究模型只切换登记的因子或执行选项。所有主动账户共用阶段 06 的订单状态机。"""

from collections import Counter
from dataclasses import asdict, dataclass
from math import isfinite

from ....market_data import buckets
from ...engine.backtest import Simulation
from ...strategy.enhanced import Candidate, EntryGate, Switches, benchmark_check
from ...strategy.indicators import SIDES
from ...market import MINUTE
from .research_data import SPY
from ...strategy.scan import rank_candidates
from ...strategy.signals import Scores, Signals, TradeMap
from ...strategy.space import Levels, net_space


@dataclass(frozen=True)
class Model:
    name: str
    switches: Switches
    intent_clock: bool = False
    split: bool = False
    rank: bool = False


def switches(*enabled):
    return Switches(**{name: name in enabled for name in Switches.model_fields})


MODELS = (
    Model("original", switches()),
    *(Model(key, switches(key)) for key in Switches.model_fields),
    Model("combined", Switches(), True),
    Model("split", Switches(), True, split=True),
    Model("rank", Switches(), True, rank=True),
    Model("full", Switches(), True, True, True),
    Model("breakout", switches("previous_htf", "spy_filter")),
)


def factors(row, flags, config):
    """每个成本水平重新计算阻力净空间及平滑分，原版仍用展示 TP2。"""
    if flags.slot_rvol:
        row["participation"] = row["slot_participation"]
    for side, direction in SIDES:
        if flags.simple_momentum:
            row[f"momentum_{side}"] = row[f"simple_{side}"]
        if flags.resistance_rr:
            target = row[f"resistance_{side}"]
            space = net_space(row["close"], row[f"stop_{side}"], target, config.fee_bps,
                              direction=direction, min_rr=config.min_rr)
            row[f"rr_{side}"] = space.rr or 0.0
            row[f"rr_score_{side}"] = space.score
            row[f"net_{side}"] = asdict(space)
        else:
            target = row[f"tp2_candidate_{side}"]
        row[f"target_{side}"] = target


def score_tape(tape, model, config):
    flags = model.switches
    states, rows, indices = {}, {}, Counter()
    changes = iter(sorted(tape.actions.items()))
    change = next(changes, None)
    for at, source in tape.rows.items():
        while change and change[0] <= at:
            for event in change[1]:
                if event.action.symbol in states:
                    states[event.action.symbol][2].adjust(event)
            change = next(changes, None)
        batch = rows[at] = {}
        for (symbol, previous), base in source.items():
            if previous != flags.previous_htf:
                continue
            if symbol not in states:
                states[symbol] = Scores(config.weights), Signals(config.min_rr), TradeMap()
            scores, signals, chart = states[symbol]
            row = base.copy()
            factors(row, flags, config)
            scores.update(row)
            # 提醒时钟与账户无关。增强版入场意图时钟在各自的账本回放中更新。
            index = row["index"] = indices[symbol]
            indices[symbol] += 1
            direction = signals.update(row, index)
            chart.update(row, direction)
            batch[symbol] = row
    return rows


def check_original(tape, scored):
    """逐根核对原版引擎，不以此替代 TradingView 外部真值。"""
    checked, alerts = 0, Counter()
    if set(tape.reference) != {at for at, rows in scored.items() if SPY in rows}:
        raise ValueError("原指标与策略的 SPY 时点集合不一致")
    for at, expected in tape.reference.items():
        row = scored[at][SPY]
        for key, wanted in expected.items():
            actual = row[key]
            if isinstance(actual, float) and not isfinite(actual):
                actual = None
            if actual != wanted:
                raise ValueError(f"原指标首处分歧 {at} {key}")
        checked += 1
        for key in ("signal_long", "signal_short", "same_bar_exit", "exit_long"):
            alerts[key] += int(row[key])
    if not checked:
        raise ValueError("没有可核对的 SPY 15 分钟行情")
    return dict(bars=checked, **alerts)


def breakout(row, benchmark, gate, held, pending, executable, eligible):
    high = row["prior_high17"]
    trigger = high is not None and row["close"] > high
    checks = dict(windows_ready=row["windows_ready"], higher_bullish=row["htf_aligned_long"],
                  spy_filter=not benchmark_check(row, benchmark), not_chop=row["regime"] != "chop",
                  breakout=trigger, flat=not held, no_pending_entry=not pending,
                  executable_today=executable, in_universe=eligible)
    row.update(checks=checks, signal_long=trigger, signal_short=False, candidate=all(checks.values()))
    gate.candidate = None
    if row["candidate"]:
        gate.candidate = Candidate(row["symbol"], row["end"],
                                   Levels(row["close"], row["stop_long"], row["target_long"]))


class Trial(Simulation):
    def __init__(self, config, model, delay, scope):
        super().__init__(config, delay_minutes=delay, split_targets=model.split)
        self.model = model
        self.scope = scope
        self.gates = {}
        self.trails = {}
        self.denominators = Counter()
        self.failures = Counter()
        self.alerts = Counter()
        self.exposure = []

    def evaluate(self, at, source, eligible):
        rows = {}
        book = self.book
        model = self.model
        cutoff = self.current.close - (0 if book.config.allow_overnight else 15) * MINUTE
        for symbol in sorted(set(eligible) | book.occupied):
            if symbol not in source:
                if symbol in eligible:
                    self.alerts["missing"] += 1
                continue
            row = source[symbol].copy()
            if symbol not in self.gates:
                self.gates[symbol] = EntryGate(book.config, model.switches)
            gate = self.gates[symbol]
            flags = dict(held=symbol in book.positions, pending=symbol in book.working,
                         executable=at < cutoff, eligible=symbol in eligible)
            if model.name == "breakout":
                breakout(row, source.get(SPY), gate, **flags)
            else:
                # 退池、预热和隔离期间也计入已闭合的信号根数。历史提醒不等于已发意图。
                gate.index = row["index"] - 1
                gate.signals.previous = {side: row[f"previous_{side}"] for side, _ in SIDES}
                if not model.intent_clock:
                    gate.signals.last_signal = row["index"] - row["bars_since_signal"]
                gate.evaluate(row, source.get(SPY), **flags, record_signal=not model.intent_clock)
                if not model.intent_clock:
                    row["checks"]["no_same_bar_exit"] = not row["same_bar_exit"]
                    if row["same_bar_exit"]:
                        row["candidate"] = False
                        gate.candidate = None
            if symbol in eligible:
                for key in ("signal_long", "signal_short", "windows_ready", "missed_cross"):
                    self.alerts[key] += int(row.get(key, False))
                if not model.intent_clock and model.name != "breakout":
                    self.alerts["same_bar_exit"] += int(row["same_bar_exit"])
                for name, passed in row["checks"].items():
                    self.denominators[name] += 1
                    self.failures[name] += int(not passed)
            rows[symbol] = row
        return rows

    def exits(self, at, rows):
        book = self.book
        # 保护止损由逐分钟撮合先处理。原版图上止盈点不创建限价卖单。
        for symbol, position in book.positions.items():
            row = rows.get(symbol)
            if not row or symbol in book.working and book.working[symbol].side == "sell":
                continue
            reason = ""
            if self.model.name == "breakout":
                if (not row["htf_aligned_long"] or row["prior_low17"] is not None
                        and row["close"] < row["prior_low17"]):
                    reason = "breakout_exit"
            elif not self.model.intent_clock:
                if row["signal_short"] or row["exit_long"]:
                    reason = "reverse" if row["signal_short"] else "map_exit"
            elif not self.model.split:
                key = position.entry_id
                self.trails[key] = max(self.trails.get(key, position.stop), row["trail_long"])
                if row["close"] <= self.trails[key]:
                    reason = "trail_exit"
            if reason:
                book.exit(symbol, at, reason)

    def decide(self, at, source, eligible):
        rows = self.evaluate(at, source, eligible)
        ranked = rank_candidates(rows.values()) if self.model.rank else [
            row for row in rows.values() if row["candidate"]
        ]
        report = dict(candidates=[r["symbol"] for r in ranked], warnings=[], date=str(self.current.date),
                      delayed=[], selected=[], excluded=[], cutoff=None, results=[])
        # 沿用阶段 06 的冻结净值、同根卖出限制和意图确认。突破对照不使用评分退出。
        self.capture(at, report, {} if self.model.name == "breakout" else rows)
        self.exits(at, rows)
        self.release(at, at, report, self)

    def play(self, tape, scores, sessions, span, pools):
        self.sessions = {s.date: s for s in sessions}
        self.quotes = Prices(tape.prices)
        for session in sessions:
            eligible = pools[session.date].symbols if self.scope == "portfolio" else (self.scope,)
            signals = {end for _, end, _ in buckets(session, span)}
            ends = signals.copy()
            if not self.book.config.allow_overnight:
                cutoff = session.close - 15 * MINUTE
                ends.add(cutoff)
            total = 0.0
            for step in range((session.close - session.open) // MINUTE + 1):
                at = session.open + step * MINUTE
                # 空账本在无信号、无交易的分钟没有状态变化。开盘和收盘仍须推进。
                if step and at not in ends and not self.book.occupied:
                    continue
                batch = tape.actions.get(at, ()) if not step else tape.minutes.get(at, ())
                if not step:
                    for action in batch:
                        p = self.book.positions.get(action.action.symbol)
                        if p and p.entry_id in self.trails:
                            self.trails[p.entry_id] = action.price(self.trails[p.entry_id])
                self.before(at, batch)
                if at in ends:
                    if at in signals:
                        self.decide(at, scores.get(at, {}), eligible)
                    else:
                        self.execution.signal_close(at, {}, session)
                self.after(at)
                if at < session.close and self.book.positions:
                    total += sum(p.shares * p.mark for p in self.book.positions.values()) / self.book.equity
            self.exposure.append(total / ((session.close - session.open) // MINUTE))
        return self


class Prices:
    def __init__(self, prices):
        self.prices = prices

    def at(self, stamp):
        return self.prices[stamp]
