# SPDX-License-Identifier: GPL-3.0-or-later
# Apex Signal Matrix Pro © 2026 FarbodGhasemlu，基于 asmPro.pine 150aa19 的 Python 移植。
"""增强版逐时点评估。只生成候选，入场意图由调用者显式确认。"""

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from itertools import islice, takewhile
from math import fsum, isfinite, nan

from .actions import ActionEvent
from .config import Settings
from .events import CloseEvent, Conflict, MarketStream
from .indicators import SIDES, norm
from .market import MINUTE
from .original import IndicatorState
from .signals import Scores, Signals
from .space import Levels, net_space


class Switches(Settings):
    previous_htf: bool = True
    spy_filter: bool = True
    slot_rvol: bool = True
    simple_momentum: bool = True
    resistance_rr: bool = True


@dataclass(frozen=True)
class Candidate:
    symbol: str
    end: datetime
    levels: Levels


def relative_volume(stream, bar):
    """用历史同期已生效的拆股口径。正常日缺行不能用更远的日子掩盖。"""
    dates, values, visible = [], [], []
    reason = ""
    for day, previous in islice(stream.prior_slots(bar), 20):
        if previous is None or previous.available_at > bar.end:
            reason = "missing_slot"
            continue
        adjusted = stream.signal_view(previous)
        volume = adjusted.volume
        if volume is None or not isfinite(volume) or volume < 0:
            reason = "invalid_slot_volume"
            continue
        dates.append(day.isoformat())
        values.append(volume)
        visible.append(adjusted.available_at)
    baseline = fsum(values) / 20 if len(values) == 20 else None
    if bar.volume is None or not isfinite(bar.volume) or bar.volume <= 0:
        reason = "invalid_current_volume"
    elif baseline is None:
        reason = reason or "insufficient_slots"
    elif baseline <= 0:
        reason = "zero_baseline"
    ratio = None if reason else bar.volume / baseline
    return dict(rvol=ratio, rvol_mean=baseline, rvol_dates=dates, rvol_reason=reason,
                rvol_history_available_at=max(visible, default=None))


def nearest(levels, bar, direction, *, visible_at=None):
    # 候选目标不使用结构分的强度排名、聚类和距离下限。近端过窄也不能越过。
    return min((p for p in levels if p.confirmed_at <= (visible_at or bar.end)
                and direction * (p.price - bar.close) > 0),
               key=lambda p: direction * p.price, default=None)


def components(row, bar, structure, config, switches):
    atr = row["atr_safe"]
    row["original_participation"] = row["participation"]
    if switches.slot_rvol:
        row["participation"] = norm(row["rvol"], 0.7, 2.6) if row["rvol"] is not None else nan
    for side, d in SIDES:
        row[f"original_momentum_{side}"] = row[f"momentum_{side}"]
        if switches.simple_momentum:
            row[f"momentum_{side}"] = (
                0.5 * norm(row["rsi"] if d == 1 else 100 - row["rsi"], 45, 75)
                + 0.3 * norm(d * row["hist_z"], -0.3, 1.8)
                + 0.2 * norm(d * row["body_pct"], -20, 80)
            )
        pivot = nearest(structure.highs if d == 1 else structure.lows, bar, d,
                        visible_at=row.get("paper_at"))
        target = pivot.price - d * 0.05 * atr if pivot else None
        row[f"pivot_target_{side}"] = asdict(pivot) if pivot else None
        row[f"original_rr_{side}"] = row[f"rr_{side}"]
        row[f"target_{side}"] = target if switches.resistance_rr else row[f"tp2_candidate_{side}"]
        space = net_space(bar.close, row[f"stop_{side}"], target, config.fee_bps,
                          direction=d, min_rr=config.min_rr)
        row[f"net_{side}"] = asdict(space)
        if switches.resistance_rr:
            # 缺目标只把本方向 RR 分置零，避免污染对侧分数及分差。
            row[f"rr_{side}"] = space.rr if space.rr is not None else 0.0
            row[f"rr_score_{side}"] = space.score
    # 保留原版最强支撑的口径，目标单独取最近的已确认阻力。
    row["stop_source"] = "demand" if row["demand"] is not None else "lowest_8"
    if row["demand"] is not None:
        row["stop_anchor"] = row["demand"]
        row["stop_anchor_available_at"] = row["demand_confirmed"]
    else:
        recent = list(structure.bars)[-8:]
        row["stop_anchor"] = min(b.low for b in recent)
        row["stop_anchor_available_at"] = max(b.available_at for b in recent)
    row["stop_rule"] = ("atr" if row["atr_stop_long"] <= row["structural_stop_long"]
                        else "structure")


def benchmark_check(row, benchmark):
    """只使用本批 SPY 的同一段 4 小时趋势，SPY 自身已经有同口径高周期门槛。"""
    if row["symbol"] == "SPY.US":
        return ""
    if benchmark is None:
        return "spy_missing"
    visible_at = row.get("paper_at", row["end"])
    if (benchmark["symbol"] != "SPY.US" or benchmark["end"] != row["end"]
            or benchmark["available_at"] > visible_at
            or benchmark["htf_end"] is None or benchmark["htf_end"] != row["htf_end"]
            or benchmark["htf_end"] > row["start"]
            or benchmark["htf_available_at"] is None or benchmark["htf_available_at"] > visible_at):
        return "spy_stale"
    if benchmark["higher_count"] < 200:
        return "spy_warmup"
    if not benchmark["htf_aligned_long"]:
        return "spy_not_bullish"
    return ""


class EntryGate:
    """每标的独立的上穿、加速、漏过上穿与意图冷却状态。"""

    def __init__(self, config, switches):
        self.switches = switches
        self.signals = Signals(config.min_rr if switches.resistance_rr else 1.2)
        self.index = -1
        self.missed = 0
        self.candidate = None

    def evaluate(self, row, benchmark, *, held, pending, executable, eligible=True,
                 record_signal=False):
        self.index += 1
        self.signals.update(row, self.index, record_signal=record_signal)
        spy = benchmark_check(row, benchmark) if self.switches.spy_filter else ""
        rr = row["net_long"]["reason"] if self.switches.resistance_rr else ""
        checks = {
            "windows_ready": row["windows_ready"],
            "higher_bullish": row["htf_aligned_long"],
            "not_chop": row["regime"] != "chop",
            "spy_filter": not spy,
            "valid_volume": not self.switches.slot_rvol or not row["rvol_reason"],
            "score_at_least_67": row["score_long"] >= 67,
            "spread_above_8": row["spread"] > 8,
            "trend_at_least_45": row["trend_long"] >= 45,
            "momentum_at_least_45": row["momentum_long"] >= 45,
            "rr_allowed": not rr and row["rr_long"] >= self.signals.min_rr,
            "cooldown_ready": row["cooldown_ready"],
            "flat": not held, "no_pending_entry": not pending,
            "executable_today": executable,
            "cross_or_acceleration": row["cross_long"] or row["acceleration_long"],
        }
        if not eligible:
            checks["in_universe"] = False
        details = {"spy_filter": spy, "rr_allowed": rr, "valid_volume": row["rvol_reason"],
                   "in_universe": "outside_universe"}
        failures = [details.get(name) or name for name, ok in checks.items() if not ok]
        missed = row["cross_long"] and bool(failures)
        self.missed += int(missed)
        self.candidate = None
        if not failures:
            levels = Levels(row["close"], row["stop_long"], row["target_long"])
            self.candidate = Candidate(row["symbol"], row["end"], levels)
        row.update(checks=checks, rejected=failures, candidate=not failures,
                   missed_cross=missed, missed_crosses=self.missed,
                   repeated_while_held=held and row["signal_long"],
                   rr_threshold=self.signals.min_rr,
                   plan=asdict(self.candidate) if self.candidate else None)

    def record_intent(self, candidate):
        if candidate is None or candidate != self.candidate:
            raise ValueError("拒绝过期、重复或未通过的入场意图")
        self.signals.last_signal = self.index
        self.candidate = None


class Enhanced:
    def __init__(self, config, history, switches=Switches(), tick_size=0.01):
        if config.variant != "enhanced":
            raise ValueError("增强版候选要求 enhanced 配置")
        self.config = config
        self.switches = switches
        self.stream = MarketStream(config, history.sessions, history.actions,
                                   previous_htf=switches.previous_htf)
        self.inputs = {k.symbol: IndicatorState(config, k.symbol, tick_size) for k in history.keys}
        self.scores = {s: Scores(config.weights) for s in self.inputs}
        self.gates = {s: EntryGate(config, switches) for s in self.inputs}

    def record_intent(self, candidate):
        if candidate.end != self.stream.now:
            raise ValueError("不能追发过去的入场意图")
        self.gates[candidate.symbol].record_intent(candidate)

    def evaluate_batch(self, batch, *, held=(), pending=(), eligible=None, paper_at=None):
        rows = {}
        for event in batch:
            if isinstance(event, ActionEvent):
                symbol = event.action.symbol
            elif isinstance(event, Conflict):
                symbol = event.symbol
            elif isinstance(event, CloseEvent) and event.minutes == 15:
                symbol = event.raw.symbol
            else:
                continue
            model = self.inputs[symbol]
            # 仅券商模拟入口显式传入批次可见时刻，不改变历史回测的收盘截止。
            if (paper_at is not None and isinstance(event, CloseEvent)
                    and not event.raw.end <= paper_at <= event.raw.end + timedelta(seconds=10)):
                raise ValueError("模拟盘信号超过确认窗口")
            row = model.prepare(self.stream, event, paper_at=paper_at)
            if row is None:
                continue
            if paper_at is not None:
                row["paper_at"] = paper_at
            bar = event.decision.signal
            row.update(relative_volume(self.stream, bar))
            components(row, bar, model.structure, self.config, self.switches)
            self.scores[symbol].update(row)
            rows[symbol] = row

        # 同一时刻的标的先全部算完再取 SPY，禁止沿用前一批的过滤结果。
        benchmark = rows.get(self.config.universe.benchmark)
        for symbol, row in rows.items():
            end = row["end"]
            next_time = end if self.config.allow_overnight else end + 15 * MINUTE
            self.gates[symbol].evaluate(
                row, benchmark, held=symbol in held, pending=symbol in pending,
                eligible=eligible is None or symbol in eligible,
                executable=next_time in self.stream.grid and next_time.date() == end.date(),
            )
            row["spy"] = ({key: benchmark[key] for key in (
                "symbol", "end", "available_at", "htf_end", "htf_available_at", "htf_ema55",
                "htf_ema200", "htf_close", "htf_aligned_long", "higher_count",
            )} if benchmark else None)
        return rows


def _diagnostic(value):
    # 包括嵌套的 SPY 快照和枢轴。未预热的分值不能伪装成 0 或输出非法 JSON。
    if isinstance(value, dict):
        return {key: _diagnostic(item) for key, item in value.items()}
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, float) and not isfinite(value):
        return None
    return value


def explain(config, history, symbol, at, *, switches=Switches(), tick_size=0.01,
            held=False, pending=False):
    """回放到指定的信号收盘，不假设历史候选已发意图。持仓和挂单只描述当前快照。"""
    engine = Enhanced(config, history, switches, tick_size)
    result = dict(symbol=symbol, end=at, variant=config.variant, config_hash=config.config_hash(),
                  fee_bps=config.fee_bps, switches=switches.model_dump(),
                  action_coverage=("no_action_file" if history.actions is None else "unverified"),
                  held=held, pending_entry=pending, trading_writes_enabled=False)
    observed = takewhile(lambda obs: obs.available_at <= at, history.observations)
    for batch in engine.stream.batches(observed):
        current = engine.stream.now == at
        rows = engine.evaluate_batch(batch, held=(symbol,) if current and held else (),
                                     pending=(symbol,) if current and pending else ())
        if current and symbol in rows:
            result.update(rows[symbol])
            break
    else:
        result.update(candidate=False, plan=None, rejected=["no_on_time_signal_bar"])
    return _diagnostic(result)
