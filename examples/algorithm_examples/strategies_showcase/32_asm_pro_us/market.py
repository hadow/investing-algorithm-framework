"""未复权正盘分钟数据。保留每次观测的可见时间，冲突留给事件时钟裁决。"""

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from math import isfinite
from pathlib import Path
import re

import pandas as pd

from ..market_data import NY, Bar as OHLCV, read_actions, read_bar_frame, xnys_sessions


MINUTE = timedelta(minutes=1)


@dataclass(frozen=True)
class CacheKey:
    symbol: str
    adjustment: str
    timezone: str
    session: str
    timestamp: str
    period: str = "1m"


@dataclass(frozen=True, kw_only=True)
class Bar(OHLCV):
    # 覆盖父类类型时保留原来的位置参数顺序，避免误把成交量传给 shortened。
    volume: float | None = field(kw_only=False)
    available_at: datetime
    turnover: float | None = None

    def __post_init__(self):
        if any(t.utcoffset() != timedelta(0) for t in (
            self.start, self.end, self.available_at
        )) or not self.start < self.end <= self.available_at:
            raise ValueError("K 线必须使用 UTC 且 start < end <= available_at")
        prices = self.open, self.high, self.low, self.close
        if not (all(map(isfinite, prices))
                and (self.volume is None or (isfinite(self.volume) and self.volume >= 0))
                and 0 < self.low <= min(self.open, self.close)
                <= max(self.open, self.close) <= self.high):
            raise ValueError("OHLCV 无效")
        if self.turnover is not None and not (
            isfinite(self.turnover) and self.turnover >= 0
        ):
            raise ValueError("成交额无效")


@dataclass(frozen=True)
class Observation:
    symbol: str
    start: datetime
    available_at: datetime
    bar: Bar | None
    reason: str = ""
    # 时间和价格口径的假设随分片传递，不参与同一分钟成交内容的判重。
    assumed_at_close: bool = field(default=False, compare=False)
    assumed_raw: bool = field(default=False, compare=False)
    source: str = field(default="unknown", compare=False)

    def __post_init__(self):
        if (self.start.utcoffset() != timedelta(0)
                or self.available_at.utcoffset() != timedelta(0)
                or self.available_at < self.start + MINUTE):
            raise ValueError("分钟观测必须使用 UTC，且不能在闭合前可见")
        if self.bar is None:
            if self.reason not in {"invalid", "halted"}:
                raise ValueError("缺少分钟数据原因")
        elif (self.reason or self.bar.symbol != self.symbol or self.bar.start != self.start
              or self.bar.end != self.start + MINUTE or self.bar.available_at != self.available_at):
            raise ValueError("分钟行情和观测时间不一致")

    def payload(self):
        # 重传可能改变到达时间，但同一标的同一分钟的有效载荷必须一致。
        b = self.bar
        return self.reason if b is None else (b.open, b.high, b.low, b.close, b.volume, b.turnover)


@dataclass
class History:
    sessions: dict
    keys: tuple[CacheKey, ...]
    observations: list[Observation]
    quality: dict[str, Counter]
    actions: dict | None


def _utc(value, field):
    # 不能用 utc=True 直接解析无时区字符串，否则美东时间会被静默当作 UTC。
    if isinstance(value, str) and not re.search(r"(Z|[+-]\d\d:?\d\d)$", value):
        raise ValueError(f"{field} 缺少明确时区")
    stamp = pd.Timestamp(value)
    if pd.isna(stamp) or stamp.tzinfo is None or stamp.nanosecond:
        raise ValueError(f"{field} 需要有时区、精度不超过微秒的时间")
    return stamp.tz_convert("UTC").to_pydatetime()


def _symbol(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("缺少 Symbol")
    return value.strip().upper()


def _observation(row, symbol, start, available, allow_missing_volume, *,
                 assumed_at_close=False, assumed_raw=False, source="unknown"):
    def observation(bar, reason=""):
        return Observation(symbol, start, available, bar, reason, assumed_at_close, assumed_raw,
                           source=source)

    # 停牌需要源数据明示。零成交量和缺行均不能直接推断为停牌。
    halted = str(getattr(row, "halted", False)).lower()
    if halted in {"true", "1"}:
        return observation(None, "halted")
    if halted not in {"false", "0"}:
        raise ValueError("Halted 必须为布尔值或 0/1")
    try:
        turnover = None if source == "yfinance" else getattr(row, "turnover", None)
        prices = tuple(float(value) for value in (row.open, row.high, row.low, row.close))
        volume = None if allow_missing_volume and pd.isna(row.volume) else float(row.volume)
        turnover = None if pd.isna(turnover) else float(turnover)
    except (TypeError, ValueError, OverflowError):
        return observation(None, "invalid")
    try:
        bar = Bar(
            symbol, start, start + MINUTE, *prices, volume,
            available_at=available, turnover=turnover,
        )
    except ValueError:
        return observation(None, "invalid")
    return observation(bar)


def _assumed(row, name, source):
    value = str(getattr(row, name, False)).lower()
    if value not in {"true", "false", "0", "1"}:
        raise ValueError(f"{name} 必须为布尔值或 0/1")
    return not hasattr(row, source) or value in {"true", "1"}


def read_history(paths, *, timestamp, symbols=None, start=None, end=None, actions=None,
                 allow_missing_volume=False, empty_start=None):
    """一次只读取一种未复权分钟缓存。日期筛选采用美东交易日，首尾均包含。"""
    if timestamp not in ("start", "end"):
        raise ValueError("必须声明分钟时间戳为 start 或 end")
    selected = {_symbol(s) for s in symbols or ()}
    quality = {s: Counter() for s in selected}
    rows = []
    days = set()
    for path in map(Path, paths):
        if path.suffix not in (".parquet", ".csv") or not path.is_file():
            raise ValueError("仅接受本地 .csv 或 .parquet 行情文件")
        frame = read_bar_frame(path)
        if not frame.columns.is_unique:
            raise ValueError("行情列名重复")
        for row in frame.itertuples(index=False):
            symbol = _symbol(row.symbol)
            if selected and symbol not in selected:
                continue
            stamp = _utc(row.datetime, "Datetime")
            if timestamp == "end":
                stamp -= MINUTE
            day = stamp.astimezone(NY).date()
            if (start and day < start) or (end and day > end):
                continue
            if getattr(row, "adjustment", "raw") != "raw":
                raise ValueError("仅接受未复权成交价")
            stats = quality.setdefault(symbol, Counter())
            assumed_at_close = _assumed(row, "assumed_at_close", "available_at")
            assumed_raw = _assumed(row, "assumed_raw", "adjustment")
            if assumed_at_close:
                stats["assumed_at_close"] += 1
            if assumed_raw:
                stats["assumed_raw"] += 1
            available = _utc(getattr(row, "available_at", stamp + MINUTE), "available_at")
            if available < stamp + MINUTE:
                raise ValueError("available_at 早于分钟结束")
            days.add(day)
            source = getattr(row, "source", "unknown")
            rows.append(_observation(row, symbol, stamp, available, allow_missing_volume,
                                     assumed_at_close=assumed_at_close, assumed_raw=assumed_raw,
                                     source=source if source in ("longbridge", "yfinance") else "unknown"))

    # 扫描有独立的交易日范围。全部标的缺行情时仍按交易所时钟发布缺数批次。
    if not days and start is None:
        start = empty_start
    if not days and not (selected and start and end):
        raise ValueError("无所选行情，审计空区间须指定标的和起止日期")
    start, end = start or min(days), end or max(days)
    if start > end:
        raise ValueError("起始日期晚于结束日期")
    sessions = xnys_sessions(start, end)
    names = sorted(selected or {row.symbol for row in rows})
    keys = tuple(CacheKey(s, "raw", NY.key, "XNYS.regular", timestamp) for s in names)
    previous = {}
    regular = []
    for row in rows:
        stamp = row.start
        stats = quality[row.symbol]
        if stamp < previous.get(row.symbol, stamp):
            stats["out_of_order"] += 1
        previous[row.symbol] = stamp
        session = sessions.get(stamp.astimezone(NY).date())
        if session is None or not session.trading_at(stamp):
            stats["outside_session"] += 1
        elif stamp.second or stamp.microsecond:
            stats["off_grid"] += 1
        else:
            regular.append(row)
            if row.reason:
                stats[row.reason] += 1
            elif row.bar.volume is None:
                stats["missing_volume"] += 1
            elif row.bar.volume == 0:
                stats["zero_volume"] += 1
            if row.available_at > stamp + MINUTE:
                stats["delayed"] += 1
    regular.sort(key=lambda r: (r.available_at, r.symbol, r.start))
    records = None
    if actions is not None:
        records = {}
        for day, group in read_actions(actions).items():
            selected_actions = {s: a for s, a in group.items() if s in quality}
            if start <= day <= end and selected_actions:
                if day not in sessions:
                    raise ValueError(f"公司行动除权日不在 XNYS 交易日内 {day}")
                records[day] = selected_actions
    return History(sessions, keys, regular, quality, records)
