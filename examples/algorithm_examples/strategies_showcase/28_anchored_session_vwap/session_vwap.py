"""美股正盘 5 分钟 VWAP 均值回归。行索引始终表示 K 线开始时间。"""

from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

NY = ZoneInfo("America/New_York")
COLUMNS = ["Open", "High", "Low", "Close", "Volume"]
FIVE = pd.Timedelta(minutes=5)
FIFTEEN = pd.Timedelta(minutes=15)


def validate_bars(bars):
    if not isinstance(bars.index, pd.DatetimeIndex) or bars.index.tz is None:
        raise ValueError("Bar timestamps must have an explicit timezone")
    if not bars.index.is_monotonic_increasing or not bars.index.is_unique:
        raise ValueError("Bar timestamps must be ordered and unique")
    bars = bars[COLUMNS].astype(float)
    if (not np.isfinite(bars.values).all() or (bars.Volume < 0).any()
            or (bars.Low <= 0).any()
            or (bars.High < bars[["Low", "Open", "Close"]].max(axis=1)).any()
            or (bars.Low > bars[["Open", "Close"]].min(axis=1)).any()):
        raise ValueError("Invalid OHLCV")
    return bars


def prepare_bars(bars):
    """输入为正盘已完成的 5m K 线；拒绝用午间截断的数据冒充开盘锚点。"""
    frame = validate_bars(bars).copy()
    local = frame.index.tz_convert(NY)
    minute = local.hour * 60 + local.minute
    if ((minute < 570) | (minute >= 960) | (minute % 5 != 0)).any() or not (
        local == local.floor("min")
    ).all():
        raise ValueError("Expected regular-session 5-minute bar starts")
    day = local.normalize()
    # 缺根后累计值不再完整；保留行用于诊断，直到下一交易日才重新允许入场。
    ordinal = frame.groupby(day).cumcount()
    complete = ordinal.eq((minute - 570) // 5)
    vol = frame.Volume
    px = (frame.High + frame.Low + frame.Close) / 3
    # 中心化后二阶矩数值更稳定，避免高价、低波动标的出现虚假的标准差。
    origin = px.groupby(day).transform("first")
    delta = px - origin
    weight = vol.groupby(day).cumsum().replace(0, np.nan)
    mean = (vol * delta).groupby(day).cumsum() / weight
    variance = (vol * delta**2).groupby(day).cumsum() / weight - mean**2
    frame["vwap"] = (origin + mean).where(complete)
    frame["sigma"] = np.sqrt(variance.clip(lower=0)).where(complete)
    lower = frame.vwap - 2 * frame.sigma
    frame["stop"] = frame.vwap - 3 * frame.sigma
    # 量均线跨正盘交易日，排除当前根。触带必须由上一根带内转为本根触带。
    frame["volume_ratio"] = vol / vol.shift().rolling(20).mean().replace(0, np.nan)
    touch = ((frame.Low <= lower) & (frame.Low.shift() > lower.shift())
             & (ordinal > 0) & (vol > 1.2 * vol.shift().rolling(20).mean()))
    accepted = np.zeros(len(frame), dtype=bool)
    last = -10
    for i in np.flatnonzero(touch.to_numpy()):
        if i - last >= 10:
            last = i  # 冷却从有效信号开始，即使已有仓位或收盘价已失去盈亏空间。
            accepted[i] = True
    frame["entry"] = accepted & (frame.stop > 0) & (frame.stop < frame.Close) & (
        frame.Close < frame.vwap
    )
    return frame


def trend_allows(benchmark, index):
    """用 SPY 已完成的两个 15m 收盘比较价格和当日 VWAP，禁止跨日沿用。"""
    # 15m 的最后一根 5m 开始于 :10/:25/...。此时两根 K 线在同一时刻收盘。
    closes = benchmark.loc[benchmark.index.minute % 15 == 10, ["Close", "vwap"]]
    prior = closes.shift()
    valid = (closes.vwap.notna() & prior.vwap.notna()
             & closes.index.to_series().diff().eq(FIFTEEN))
    allowed = valid & ~((closes.Close < prior.Close) & (closes.vwap < prior.vwap))
    # 严格定位当前已经收完的那根 15m。缺数时禁开，不能无限延用旧结论。
    key = (index + FIVE).floor("15min") - FIVE
    return pd.Series(allowed.reindex(key, fill_value=False).to_numpy(), index=index)
