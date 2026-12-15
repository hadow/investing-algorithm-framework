"""统一价格字段并保证逐根计算的时间顺序。"""

from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

import numpy as np
import pandas as pd


OHLC = ("Open", "High", "Low", "Close")
OHLC_BOUNDS_ERROR = "Open and Close must lie within Low and High"


class OHLCBoundsError(ValueError):
    """The opening or closing price falls outside the candle's price range."""


def normalize_bars(bars):
    """统一使用唯一、递增且带时区的开盘时间索引。"""
    missing = set(OHLC).difference(bars.columns)
    if missing:
        raise ValueError(f"Missing OHLC columns: {sorted(missing)}")
    if not isinstance(bars.index, pd.DatetimeIndex) or bars.index.tz is None:
        raise ValueError("OHLC index must be a timezone-aware DatetimeIndex")
    if bars.empty or bars.index.hasnans or not bars.index.is_unique or not bars.index.is_monotonic_increasing:
        raise ValueError("OHLC needs nonempty, unique, increasing timestamps")
    frame = bars.loc[:, list(OHLC)].astype(float)
    if not np.isfinite(frame.to_numpy()).all() or (frame <= 0).any().any():
        raise ValueError("OHLC prices must be finite and positive")
    if ((frame.Low > frame[["Open", "Close"]].min(axis=1))
            | (frame.High < frame[["Open", "Close"]].max(axis=1))).any():
        raise OHLCBoundsError(OHLC_BOUNDS_ERROR)
    return frame.tz_convert("UTC")


def price_source(frame, name):
    if name == "hl2":
        return (frame.High + frame.Low) / 2
    if name == "hlc3":
        return (frame.High + frame.Low + frame.Close) / 3
    if name == "ohlc4":
        return frame.loc[:, list(OHLC)].mean(axis=1)
    return frame[name.title()]


def offset_ticks(price, tick_size, ticks):
    return float(Decimal(str(price)) + Decimal(str(tick_size)) * ticks)


def round_trigger(price, tick_size, *, buy):
    """买入触发价向上、卖出触发价向下取整到最小报价单位。"""
    tick = Decimal(str(tick_size))
    rounding = ROUND_CEILING if buy else ROUND_FLOOR
    return float((Decimal(str(price)) / tick).to_integral_value(rounding=rounding) * tick)
