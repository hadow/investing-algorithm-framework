# SPDX-License-Identifier: GPL-3.0-or-later
# Apex Signal Matrix Pro © 2026 FarbodGhasemlu，基于 asmPro.pine 150aa19 的 Python 移植。
"""增强版逐时点评估。只生成候选，入场意图由调用者显式确认。"""

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from itertools import islice, takewhile
from math import fsum, isfinite, nan

from ..data.actions import ActionEvent
from ..config import Settings
from ..data.events import CloseEvent, Conflict, MarketStream
from ..engine.overnight import hourly_support
from .entry_momentum import SaturatedEntryScores
from .indicators import SIDES, norm
from .market_filter import dual_index_state
from ..market import MINUTE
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
    # 止损诊断跟随本根评估方向，目标仍取最近的已确认枢轴。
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
    if getattr(config, "allow_short", False):
        supply = row["supply"]
        recent = list(structure.bars)[-8:]
        row.update(short_stop_source="supply" if supply is not None else "highest_8",
                   short_stop_anchor=supply if supply is not None else max(b.high for b in recent),
                   short_stop_anchor_available_at=(row["supply_confirmed"] if supply is not None
                                                   else max(b.available_at for b in recent)),
                   short_stop_rule="atr" if row["atr_stop_short"] >= row["structural_stop_short"]
                   else "structure")


def benchmark_check(row, benchmark, *, require_bullish=True, symbol="SPY.US", side="long"):
    """关闭方向过滤后仍检查同批可见性、高周期对齐和预热，SPY 自身只检查一次。"""
    if row["symbol"] == symbol:
        return ""
    if benchmark is None:
        return "spy_missing"
    visible_at = row.get("paper_at", row["end"])
    if (benchmark["symbol"] != symbol or benchmark["end"] != row["end"]
            or benchmark["available_at"] > visible_at
            or benchmark["htf_end"] is None or benchmark["htf_end"] != row["htf_end"]
            or benchmark["htf_end"] > row["start"]
            or benchmark["htf_available_at"] is None or benchmark["htf_available_at"] > visible_at):
        return "spy_stale"
    if benchmark["higher_count"] < 200:
        return "spy_warmup"
    if require_bullish and not benchmark[f"htf_aligned_{side}"]:
        return "spy_not_bullish" if side == "long" else "spy_not_bearish"
    return ""


@dataclass(frozen=True)
class Observation:
    end: datetime
    close: float
    support: float | None = None


class EntryGate:
    """每标的独立的上穿、加速、漏过上穿与意图冷却状态。"""

    def __init__(self, config, switches):
        self.switches = switches
        self.spy_trend_filter = config.spy_trend_filter
        self.dual_index_pause = getattr(config, "dual_index_pause", False)
        self.benchmark = config.universe.benchmark
        self.two_stage = config.two_stage
        self.spread = config.spread
        self.allow_short = getattr(config, "allow_short", False)
        self.signals = Signals(config.min_rr if switches.resistance_rr else 1.2,
                               self.two_stage, self.spread, allow_short=self.allow_short)
        self.observation = None
        self.last_end = None
        self.index = -1
        self.missed = 0
        self.candidate = None

    def _stages(self, row, checks, rr_allowed):
        """简化版当根即可确认。两种模式都只使用当前可见的价位，观察不续期。"""
        end = row["end"]
        watch = self.observation
        self.observation = None
        stage = "idle"
        age = 0
        if watch:
            age = (end - watch.end) // (15 * MINUTE)
            # 漏掉的时段不能延长窗口，也不能用晚到的行情补做确认。
            if (end.date() != watch.end.date() or self.last_end != row["start"]
                    or not 1 <= age <= self.two_stage.watch_bars):
                watch = None
                stage = "expired"
        self.last_end = end
        checks["valid_score"] = isfinite(row["score_long"]) and isfinite(row["score_short"])
        simple = self.two_stage.mode == "simple"
        if not simple:
            checks["htf_supertrend_bullish"] = row["htf_supertrend_bullish"]
        if not watch:
            if simple:
                checks[f"score_at_least_{self.two_stage.min_score:g}"] = row["quality_long"]
            else:
                checks.update(self._setup(row))
        elif not simple:
            checks["support_held"] = row["close"] >= watch.support

        # 资格失效直接取消。有效观察内，RSI 和净 RR 可以等到最后一根再满足。
        valid = all(checks.values())
        checks["rsi_above_50"] = row["rsi"] > 50
        if simple or watch:
            checks["rr_allowed"] = rr_allowed
        if not simple and watch:
            checks.update(pullback=row["low"] < watch.close,
                          bullish_close=row["close"] > row["open"])

        if not valid:
            if watch:
                stage = "cancelled"
        elif not watch and checks["rsi_above_50"] and (not simple or not rr_allowed):
            watch = self.observation = Observation(end, row["close"], None if simple else row["low"])
            stage, age = "armed", 0
            if not simple:
                checks["await_next_bar"] = False
        elif all(checks.values()):
            stage = "confirmed"
        elif watch:
            if age == self.two_stage.watch_bars:
                stage = "expired"
            else:
                stage = "watching"
                self.observation = watch
        row.update(entry_mode=self.two_stage.mode, entry_stage=stage, min_score=self.two_stage.min_score,
                   watch_bars=self.two_stage.watch_bars, watch_age=age if watch else None,
                   watch_end=watch.end if watch else None, watch_close=watch.close if watch else None,
                   watch_support=watch.support if watch else None)

    def _setup(self, row):
        """保留回踩版和原单根版的额外技术条件。"""
        threshold = self.two_stage.min_score if self.two_stage else 67
        return {
            f"score_at_least_{threshold:g}": row["score_long"] >= threshold,
            "spread_above_8": row["spread"] > 8,
            "trend_at_least_45": row["trend_long"] >= 45,
            "momentum_at_least_45": row["momentum_long"] >= 45,
            "cross_or_acceleration": row["cross_long"] or row["acceleration_long"],
        }

    def evaluate(self, row, benchmark, *, held, pending, executable, eligible=True,
                 record_signal=False):
        self.index += 1
        self.signals.update(row, self.index, record_signal=record_signal)
        # 两侧互斥，平多线不等于开空线。共用持仓检查和意图冷却。
        side = row.get("entry_side", "long") if self.allow_short else "long"
        short = side == "short"
        # 只有原有研究对照开关可以完全跳过基准检查。
        spy = (benchmark_check(row, benchmark, require_bullish=self.spy_trend_filter,
                               symbol=self.benchmark, side=side)
               if self.switches.spy_filter else "")
        rr = row[f"net_{side}"]["reason"] if self.switches.resistance_rr else ""
        checks = {
            "windows_ready": row["windows_ready"],
            "spy_filter": not spy,
            "valid_volume": not self.switches.slot_rvol or not row["rvol_reason"],
            "cooldown_ready": row["cooldown_ready"],
            "flat": not held, "no_pending_entry": not pending,
            "executable_today": executable,
        }
        if self.dual_index_pause and not short and row.get("dual_index", {}).get("paused"):
            checks["dual_index_pause"] = False
        if not eligible:
            checks["in_universe"] = False
        if not self.spread and (not self.two_stage or self.two_stage.mode == "pullback"):
            checks["not_chop"] = row["regime"] != "chop"
        ratio = row[f"rr_{side}"]
        rr_allowed = not rr and isfinite(ratio) and ratio >= self.signals.min_rr
        if self.spread:
            key = "spread_below_entry" if short else "spread_above_entry"
            checks.update({key: row[key]}, rr_allowed=rr_allowed)
        elif self.two_stage:
            self._stages(row, checks, rr_allowed)
        else:
            checks.update(self._setup(row), higher_bullish=row["htf_aligned_long"], rr_allowed=rr_allowed)
        details = {"spy_filter": spy, "rr_allowed": rr, "valid_volume": row["rvol_reason"],
                   "in_universe": "outside_universe"}
        failures = [details.get(name) or name for name, ok in checks.items() if not ok]
        missed = not self.spread and row["cross_long"] and bool(failures) and self.observation is None
        self.missed += int(missed)
        self.candidate = None
        if not failures:
            levels = Levels(row["close"], row[f"stop_{side}"], row[f"target_{side}"],
                            direction=-1 if short else 1)
            self.candidate = Candidate(row["symbol"], row["end"], levels)
        row.update(checks=checks, rejected=failures, candidate=not failures,
                   missed_cross=missed, missed_crosses=self.missed,
                   repeated_while_held=held and row[f"signal_{side}"],
                   rr_threshold=self.signals.min_rr,
                   plan=asdict(self.candidate) if self.candidate else None)
        if self.candidate and not short:
            # 多头沿用原版序列化，历史回放检查点不能因新增默认字段而漂移。
            row["plan"]["levels"].pop("direction")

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
        self.sessions = history.sessions
        self.switches = switches
        self.stream = MarketStream(config, history.sessions, history.actions,
                                   previous_htf=switches.previous_htf)
        self.inputs = {k.symbol: IndicatorState(config, k.symbol, tick_size) for k in history.keys}
        # 仅美股单向做多经过对照。双向、港股和旧版保留共用分差。
        saturated = (getattr(config.spread, "entry_momentum", None) == "rsi65"
                     and not config.allow_short and switches.simple_momentum)
        scoring = SaturatedEntryScores if saturated else Scores
        self.scores = {s: scoring(config.weights) for s in self.inputs}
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
            if (self.config.two_stage or self.config.spread) and isinstance(event, (ActionEvent, Conflict)):
                # 结构历史发生改变，旧观察和未发布的候选均不能再沿用。
                self.gates[symbol].observation = None
                self.gates[symbol].candidate = None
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
        environments = {}
        for symbol, row in rows.items():
            end = row["end"]
            limits = getattr(self.config, "overnight_limits", None)
            if limits and limits.trail in ("hourly", "runner") and symbol in held:
                # 仅向退出执行器提供已闭合的正盘小时低点，冲突分钟已由事件流移除。
                session = self.sessions[end.astimezone(self.stream.zone).date()]
                row["hourly_support"] = hourly_support(
                    session, end, paper_at or end, self.stream.closed[symbol][1].get)
            if getattr(self.config, "dual_index_pause", False):
                if end not in environments:
                    session = self.sessions[end.astimezone(self.stream.zone).date()]
                    environments[end] = dual_index_state(
                        self.config, self.stream, session, end, paper_at or end)
                row["dual_index"] = environments[end]
            # 尾盘限仓批次只接受退出，交易所提前收盘日使用相同的相对时间。
            trim = getattr(self.config, "overnight_limits", None) and row.get("entry_side") != "short"
            next_time = end if self.config.allow_overnight and not trim else end + 15 * MINUTE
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
                  spy_trend_filter=config.spy_trend_filter and switches.spy_filter,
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
