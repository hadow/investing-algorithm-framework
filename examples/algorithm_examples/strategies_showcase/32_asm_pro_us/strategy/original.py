# SPDX-License-Identifier: GPL-3.0-or-later
# Apex Signal Matrix Pro © 2026 FarbodGhasemlu，基于 asmPro.pine 150aa19 的 Python 移植。
"""把阶段 02 的闭合事件交给各标的独立的原版指标状态。"""

from datetime import datetime
from math import isfinite, nan

from ..data.actions import ActionEvent
from ..config import STRATEGY_VERSION
from ..data.events import CloseEvent, Conflict, MarketStream
from .indicators import Factors, Supertrend, Trend
from .signals import Scores, Signals, TradeMap
from .structure import Structure


class IndicatorState:
    """两分支共用的逐标的因子、已确认结构与高周期快照。"""

    def __init__(self, config, symbol, tick_size=0.01):
        self.variant = config.variant
        self.symbol = symbol
        self.tick_size = tick_size
        self.config_hash = config.config_hash()
        self.factors = Factors(0.01 if callable(tick_size) else tick_size)
        self.supertrend = Supertrend() if config.two_stage or config.spread else None
        self.structure = Structure()
        self.higher = Trend()
        self.higher_count = 0
        self.higher_values = {}
        self.last_end = None
        self.dirty = False

    def _inputs(self, bar, *, confirm_pivots=True):
        if callable(self.tick_size):
            self.factors.tick_size = self.tick_size(bar)
        values = self.factors.update(bar)
        values.update(self.structure.update(bar, values["atr_safe"], confirm_pivots=confirm_pivots))
        return values

    def _update_higher(self, bar):
        values = self.higher.update(bar)
        if self.supertrend is not None:
            line, bullish = self.supertrend.update(bar, values["tr"])
            values.update(supertrend=line, supertrend_bullish=bullish)
        return values

    def _higher(self, stream, item, visible_at):
        bar = item.higher
        if bar is None:
            return {}
        if bar.symbol != self.symbol or bar.end > item.signal.start or (
            bar.available_at > visible_at
        ):
            raise ValueError("高周期引用越过决策边界")
        if self.higher.previous is None or self.higher.previous.end != bar.end:
            # 首次接入、跳过了多个高周期或发生修订时，仅重建到实际引用点。
            if item.higher_count != self.higher_count + 1:
                self.higher = Trend()
                if self.supertrend is not None:
                    self.supertrend = Supertrend()
                for past in stream.signal_history(self.symbol, stream.trend_span, bar.start):
                    self._update_higher(past)
            self.higher_values = self._update_higher(bar)
            self.higher_count = item.higher_count
        return self.higher_values

    def prepare(self, stream, event, *, paper_at=None, confirm_pivots=True):
        if isinstance(event, ActionEvent):
            if event.action.symbol == self.symbol:
                self.dirty = True
            return None
        if isinstance(event, Conflict):
            if event.symbol == self.symbol:
                self.dirty = True
            return None
        if event.raw.symbol != self.symbol or event.minutes != stream.signal_span:
            return None
        item = event.decision
        if item is None:
            self.dirty = True
            return None
        bar, ref = item.signal, item.higher
        visible_at = paper_at or bar.end
        if (stream.variant != self.variant or stream.now != visible_at or bar.available_at > visible_at
                or (self.last_end is not None and bar.end <= self.last_end)):
            raise ValueError("必须按配置分支和收盘决策时钟逐根处理")
        if self.dirty or (self.last_end is None and item.signal_count > 1):
            # 晚到、冲突和公司行动仅改变此刻以后的因子历史。
            # 已发布分数、冷却和地图事件不重放，避免借修订信号追单。
            self.factors = Factors(self.tick_size(bar) if callable(self.tick_size) else self.tick_size)
            if self.supertrend is not None:
                self.supertrend = Supertrend()
            self.structure = Structure()
            for past in stream.signal_history(self.symbol, stream.signal_span, bar.start):
                self._inputs(past)
            self.higher = Trend()
            self.higher_count = 0
            self.dirty = False
        higher = self._higher(stream, item, visible_at)
        row = dict(
            strategy_version=STRATEGY_VERSION, config_hash=self.config_hash,
            variant=self.variant, symbol=self.symbol, start=bar.start, end=bar.end,
            available_at=bar.available_at, open=bar.open, high=bar.high, low=bar.low,
            close=bar.close, volume=bar.volume,
            tick_size=self.tick_size(bar) if callable(self.tick_size) else self.tick_size,
            signal_count=item.signal_count, higher_count=item.higher_count,
            daily_count=item.daily_count, slot_count=item.slot_count,
            windows_ready=item.windows_ready,
            htf_start=ref.start if ref else None, htf_end=ref.end if ref else None,
            htf_available_at=ref.available_at if ref else None,
            htf_shortened=ref.shortened if ref else None, htf_close=ref.close if ref else nan,
            htf_ema55=higher.get("ema55", nan), htf_ema200=higher.get("ema200", nan),
            htf_adx=higher.get("adx", nan),
        )
        # 盘中研究快照只更新副本，不允许用尚未闭合的第 4 根确认枢轴。
        row.update(self._inputs(bar, confirm_pivots=confirm_pivots))
        if self.supertrend is not None:
            row.update(htf_supertrend=higher.get("supertrend"),
                       htf_supertrend_bullish=higher.get("supertrend_bullish", False))
        self.last_end = bar.end
        return row


class Original(IndicatorState):
    def __init__(self, config, symbol, tick_size=0.01):
        if config.variant != "original":
            raise ValueError("原版指标要求 original 配置")
        super().__init__(config, symbol, tick_size)
        self.scores = Scores(config.weights)
        self.signals = Signals(config.min_rr)
        self.chart = TradeMap()
        self.index = 0

    def on_event(self, stream, event):
        if isinstance(event, ActionEvent) and event.action.symbol == self.symbol:
            self.chart.adjust(event)
        row = self.prepare(stream, event)
        if row is None:
            return None
        self.scores.update(row)
        direction = self.signals.update(row, self.index)
        self.chart.update(row, direction)
        # 原指标与入场预热分开记录。这里只诊断，不推断是否持仓、是否实际买入。
        row["long_after_warmup"] = bool(
            row["windows_ready"] and row["signal_long"] and not row["same_bar_exit"]
        )
        self.index += 1
        return {k: None if isinstance(v, float) and not isfinite(v) else v
                for k, v in row.items()}


def signal_rows(config, history, tick_size=0.01):
    if config.variant != "original":
        raise ValueError("signal-dump 只接受 original 配置")
    stream = MarketStream(config, history.sessions, history.actions)
    models = {key.symbol: Original(config, key.symbol, tick_size) for key in history.keys}
    for event in stream.feed(history.observations):
        if isinstance(event, CloseEvent):
            if event.minutes != 15:
                continue
            symbol = event.raw.symbol
        elif isinstance(event, ActionEvent):
            symbol = event.action.symbol
        else:
            symbol = event.symbol
        row = models[symbol].on_event(stream, event)
        if row is not None:
            yield row


def write_dump(rows, output):
    import csv

    writer = None
    count = 0
    for row in rows:
        if writer is None:
            writer = csv.DictWriter(output, fieldnames=list(row), lineterminator="\n")
            writer.writeheader()
        writer.writerow({k: v.isoformat() if isinstance(v, datetime) else v
                         for k, v in row.items()})
        count += 1
    if not count:
        raise ValueError("没有可按时发布的完整 15 分钟 K 线")
    return count
