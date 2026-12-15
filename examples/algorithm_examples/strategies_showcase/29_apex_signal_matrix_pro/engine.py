# SPDX-License-Identifier: GPL-3.0-or-later
# Port of Apex Signal Matrix Pro, Copyright (C) 2026 FarbodGhasemlu.
"""ASM Pro 的双向评分、信号和交易价位。计算层独立于账户、券商和选股。"""

from collections import deque
from dataclasses import dataclass
from datetime import time
import math
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from investing_algorithm_framework.domain.utils.wilder import rma, wilder_atr


@dataclass(frozen=True)
class Settings:
    lookback: int = 34
    swing: int = 4
    atr: int = 14
    fast: int = 21
    mid: int = 55
    slow: int = 200
    adx: int = 14
    smooth: int = 3
    entry: float = 67
    strong: float = 80
    exit: float = 48
    edge: float = 8
    cooldown: int = 6
    entry_trigger: str = "score_cross"
    use_htf: bool = True
    avoid_chop: bool = True
    session: tuple[time, time] | None = None
    session_timezone: str = "America/New_York"
    min_rr: float = 1.2
    stop_atr: float = 1.4
    trail_atr: float = 1.2
    trail_lookback: int = 10
    targets: tuple[float, float, float] = (1.0, 2.0, 3.0)
    weights: tuple[float, float, float, float, float] = (.28, .28, .22, .10, .12)
    zone_depth: int = 24
    zone_width_atr: float = .22
    tick_size: float = .01
    clear_map_on_exit: bool = False
    legacy_trail_carry: bool = False

    def __post_init__(self):
        lengths = (self.lookback, self.swing, self.atr, self.fast, self.mid,
                   self.slow, self.adx, self.smooth, self.cooldown,
                   self.trail_lookback, self.zone_depth)
        if any(type(value) is not int or value < 1 for value in lengths):
            raise ValueError("Indicator lengths must be positive integers")
        if not (len(self.weights) == 5 and np.isfinite(self.weights).all()
                and min(self.weights) >= 0 and sum(self.weights) > 0):
            raise ValueError("Five nonnegative weights with a positive sum are required")
        if len(self.targets) != 3:
            raise ValueError("Three target multiples are required")
        positives = (*self.targets, self.min_rr, self.stop_atr, self.trail_atr,
                     self.zone_width_atr, self.tick_size, self.edge)
        if not np.isfinite(positives).all() or min(positives) <= 0:
            raise ValueError("Risk parameters, target multiples and edge must be positive")
        if any(not 0 <= value <= 100 for value in (self.entry, self.strong, self.exit)):
            raise ValueError("Score thresholds must be in [0, 100]")
        if self.entry_trigger not in ("score_cross", "qualified_cross"):
            raise ValueError("Unknown ASM entry trigger")
        if self.session is not None:
            ZoneInfo(self.session_timezone)


def ohlcv(frame):
    """统一时区，拒绝重复或乱序行情。Volume 缺失时使用 Pine 的中性回退。"""
    if (not isinstance(frame.index, pd.DatetimeIndex) or frame.index.tz is None
            or not frame.index.is_monotonic_increasing or not frame.index.is_unique
            or frame.index.hasnans):
        raise ValueError("OHLCV requires a unique, ascending, timezone-aware index")
    prices = frame[["Open", "High", "Low", "Close"]].astype(float)
    if (not np.isfinite(prices).all().all() or (prices <= 0).any().any()
            or (prices.High < prices[["Open", "Low", "Close"]].max(axis=1)).any()
            or (prices.Low > prices[["Open", "Close"]].min(axis=1)).any()):
        raise ValueError("Invalid OHLC prices")
    prices["Volume"] = frame.get("Volume", np.nan)
    prices["Volume"] = prices.Volume.astype(float)
    if np.isinf(prices.Volume).any() or (prices.Volume < 0).any():
        raise ValueError("Volume must be nonnegative or missing")
    prices.index = prices.index.tz_convert("UTC")
    return prices


def _norm(value, low, high):
    return np.clip((value - low) * (100.0 / (high - low)), 0.0, 100.0)


def _ema(values, span):
    return values.ewm(span=span, adjust=False, ignore_na=True).mean()


def _rma(values, period):
    return pd.Series(rma(values.to_numpy(), period), index=values.index)


def _adx(frame, period):
    up, down = frame.High.diff(), -frame.Low.diff()
    previous = frame.Close.shift()
    tr = np.maximum(frame.High - frame.Low,
                    np.maximum(abs(frame.High - previous), abs(frame.Low - previous)))
    tr = _rma(tr, period)
    up_di = (100 * _rma(up.where((up > down) & (up > 0), 0).where(up.notna()), period)
             / tr.replace(0, np.nan)).ffill()
    down_di = (100 * _rma(down.where((down > up) & (down > 0), 0).where(down.notna()), period)
               / tr.replace(0, np.nan)).ffill()
    denominator = up_di + down_di
    dx = abs(up_di - down_di) / denominator.mask(denominator == 0, 1)
    return 100 * _rma(dx, period)


def _trend_and_momentum(frame, atr, adx, cfg):
    close = frame.Close
    fast, mid, slow = (_ema(close, span) for span in (cfg.fast, cfg.mid, cfg.slow))
    slope = fast.diff(5) / (atr * 5)
    compression = abs(fast - mid) / atr
    common = .25 * _norm(adx, 10, 40) + .10 * _norm(compression, .15, 1.8)
    trend_long = np.clip(28 * (fast > mid) + 24 * (mid > slow) + 10 * (close > fast)
                         + common + .13 * _norm(slope, -.2, .9), 0, 100)
    trend_short = np.clip(28 * (fast < mid) + 24 * (mid < slow) + 10 * (close < fast)
                          + common + .13 * _norm(-slope, -.2, .9), 0, 100)

    delta = close.diff()
    gains = _rma(delta.clip(lower=0), 14)
    losses = _rma(-delta.clip(upper=0), 14)
    rsi = (100 - 100 / (1 + gains / losses)).mask(losses == 0, 100)
    macd = _ema(close, 12) - _ema(close, 26)
    hist = macd - _ema(macd, 9)
    hist_window = hist.rolling(cfg.lookback)
    hist_z = ((hist - hist_window.mean()) / hist_window.std(ddof=0)).fillna(0)
    roc = 100 * (close / close.shift(5) - 1)
    body = 100 * (close - frame.Open) / (frame.High - frame.Low).clip(lower=cfg.tick_size)
    volume = frame.Volume
    # 只是用 K 线实体方向给整根成交量赋符号，保留上游的 CVD 代理定义。
    cvd = (volume.fillna(0) * np.sign(close - frame.Open)).cumsum()
    cvd_norm = (cvd - cvd.rolling(21).mean()) / volume.dropna().rolling(21).mean().reindex(
        volume.index).ffill().clip(lower=1)
    relative_volume = (volume / volume.dropna().rolling(cfg.lookback).mean().reindex(
        volume.index).ffill().replace(0, np.nan)).fillna(1)

    def momentum(direction, directional_rsi):
        return (.30 * _norm(directional_rsi, 45, 75)
                + .24 * _norm(direction * hist_z, -.3, 1.8)
                + .20 * _norm(direction * roc, -.5, 2.8)
                + .16 * _norm(direction * body, -20, 80)
                + (.10 * _norm(direction * cvd_norm, -.5, 4)).where(volume.notna(), 5))

    return {
        "ema_fast": fast, "ema_mid": mid, "ema_slow": slow, "adx": adx,
        "trend_long": trend_long, "trend_short": trend_short,
        "momentum_long": momentum(1, rsi), "momentum_short": momentum(-1, 100 - rsi),
        "relative_volume": relative_volume,
        "participation": _norm(relative_volume, .7, 2.6).where(volume.notna(), 55),
    }


def _higher_alignment(index, higher, ends, cfg):
    aligned = pd.DataFrame(index=index)
    if cfg.use_htf and higher is not None and len(higher):
        higher = ohlcv(higher)
        if ends is None:
            raise ValueError("Provide actual close timestamps for higher-timeframe bars")
        ends = pd.DatetimeIndex(ends)
        if (len(ends) != len(higher) or ends.tz is None or ends.hasnans
                or not ends.is_monotonic_increasing or not ends.is_unique
                or (ends <= higher.index).any() or (ends[:-1] > higher.index[1:]).any()):
            raise ValueError("Invalid higher-timeframe close timestamps")
        mid, slow = _ema(higher.Close, cfg.mid), _ema(higher.Close, cfg.slow)
        source = pd.DataFrame({
            "htf_long": (mid > slow) & (higher.Close > mid),
            "htf_short": (mid < slow) & (higher.Close < mid),
            "htf_adx": _adx(higher, cfg.adx),
        })
        # 按真实收盘时刻对齐到小周期起点。整个小周期只使用已经确认的大周期值，
        # 普通交易日、半日市、周末与历史重跑沿用同一口径。
        source.index = ends.tz_convert("UTC")
        aligned = source.reindex(index, method="ffill")
    for key in ("htf_long", "htf_short"):
        aligned[key] = aligned[key].eq(True) if key in aligned else False
    if "htf_adx" not in aligned:
        aligned["htf_adx"] = np.nan
    if cfg.use_htf:
        aligned["htf_ready"] = aligned.htf_adx.notna()
    else:
        aligned["htf_ready"] = True
    return aligned


def _confirmed_pivots(values, length, highest):
    # 枢轴要等右侧窗口完成。相同极值取窗口中最后一个，不能回填到枢轴当天。
    if len(values) < 2 * length + 1:
        return np.full(len(values), np.nan)
    windows = np.lib.stride_tricks.sliding_window_view(values, 2 * length + 1)
    choose = (np.argmax if highest else np.argmin)(windows[:, ::-1], axis=1) == length
    return np.r_[np.full(2 * length, np.nan), np.where(choose, windows[:, length], np.nan)]


def _zone(levels, close, atr, tolerance, direction):
    if not levels:
        return np.nan, 0.0
    levels = np.asarray(levels)
    distances = direction * (levels - close) / atr
    eligible = (distances >= .2) & (distances <= 6)
    if not eligible.any():
        return np.nan, 0.0
    candidates = levels[eligible]
    peers = (abs(candidates[:, None] - levels) <= tolerance).sum(axis=1)
    scores = peers * 18 + (6 - distances[eligible]) * 7
    best = np.argmax(scores)
    return candidates[best], min(scores[best], 100)


def _structure(frame, atr, cfg):
    close, high, low = frame.Close, frame.High, frame.Low
    pivot_high = _confirmed_pivots(high.to_numpy(), cfg.swing, True)
    pivot_low = _confirmed_pivots(low.to_numpy(), cfg.swing, False)
    highs, lows = deque(maxlen=cfg.zone_depth), deque(maxlen=cfg.zone_depth)
    zones = []
    for price, width, top, bottom in zip(close, atr, pivot_high, pivot_low):
        if np.isfinite(top):
            highs.append(top)
        if np.isfinite(bottom):
            lows.append(bottom)
        supply, supply_strength = _zone(highs, price, width, cfg.zone_width_atr * width, 1)
        demand, demand_strength = _zone(lows, price, width, cfg.zone_width_atr * width, -1)
        zones.append((supply, supply_strength, demand, demand_strength))
    result = pd.DataFrame(
        zones, index=frame.index, columns=["supply", "supply_strength", "demand", "demand_strength"],
        dtype=float,
    )
    result["pivot_high"] = pivot_high
    result["pivot_low"] = pivot_low
    top, bottom = result.pivot_high.ffill(), result.pivot_low.ffill()
    result["bos_long"] = (close > top) & (close.shift() <= top)
    result["bos_short"] = (close < bottom) & (close.shift() >= bottom)
    sweep_window = max(8, (cfg.lookback + 1) // 2)
    prev_low = low.shift().rolling(sweep_window, min_periods=1).min()
    prev_high = high.shift().rolling(sweep_window, min_periods=1).max()
    result["sweep_long"] = (low < prev_low) & (close > prev_low)
    result["sweep_short"] = (high > prev_high) & (close < prev_high)
    room_up = (result.supply - close) / atr
    room_down = (close - result.demand) / atr
    for side, nearby, opposing, strength in (
        ("long", room_down, room_up, result.supply_strength),
        ("short", room_up, room_down, result.demand_strength),
    ):
        raw = (.24 * _norm(3.5 - nearby, 0, 3.5).fillna(50)
               + .30 * _norm(opposing, .5, 4.5).fillna(60)
               + .12 * (100 - strength)
               + 20 * result[f"bos_{side}"] + 16 * result[f"sweep_{side}"])
        result[f"structure_{side}"] = raw.clip(0, 100)
    return result


def _risk(frame, cfg):
    atr, close = frame.atr, frame.Close
    low = frame.Low.rolling(cfg.swing * 2, min_periods=1).min()
    high = frame.High.rolling(cfg.swing * 2, min_periods=1).max()
    support_stop = (frame.demand - atr * .35).fillna(low - atr * .25)
    resistance_stop = (frame.supply + atr * .35).fillna(high + atr * .25)
    frame["stop_long"] = np.minimum(support_stop, close - atr * max(cfg.stop_atr, .15))
    frame["stop_short"] = np.maximum(resistance_stop, close + atr * max(cfg.stop_atr, .15))
    for side, direction, zone in (("long", 1, frame.supply), ("short", -1, frame.demand)):
        risk = direction * (close - frame[f"stop_{side}"])
        # 保留原始指标以 TP2 衡量 R:R 的定义。结构约束只作用于 TP1 候选值。
        room = direction * (zone - close) - atr * .05
        reward_1 = np.minimum(risk * cfg.targets[0], room.fillna(np.inf)).clip(lower=atr * .2)
        frame[f"tp1_candidate_{side}"] = close + direction * reward_1
        for target, floor in ((2, .4), (3, .6)):
            reward = np.maximum(risk * cfg.targets[target - 1], atr * floor)
            frame[f"tp{target}_candidate_{side}"] = close + direction * reward
        frame[f"rr_{side}"] = np.maximum(risk * cfg.targets[1], atr * .4) / risk
        frame[f"risk_{side}"] = _norm(frame[f"rr_{side}"], .9, 3.5)
    frame["trail_long"] = frame.High.rolling(cfg.trail_lookback, min_periods=1).max() - atr * cfg.trail_atr
    frame["trail_short"] = frame.Low.rolling(cfg.trail_lookback, min_periods=1).min() + atr * cfg.trail_atr


def _scores(frame, cfg):
    close = frame.Close
    noise = abs(close.diff()).rolling(cfg.lookback).sum()
    efficiency = (abs(close.diff(cfg.lookback)) / noise.replace(0, np.nan)).fillna(0)
    band = 4 * close.rolling(20).std(ddof=0) / close.rolling(20).mean()
    relative_band = (band / band.rolling(100).mean().replace(0, np.nan)).fillna(1)
    trend = (frame.adx >= 20) & (efficiency >= .22)
    chop = (frame.adx <= 16) & (efficiency <= .17) & (relative_band < .95)
    frame["efficiency"] = efficiency
    frame["band_width_ratio"] = relative_band
    frame["regime"] = np.select([trend, chop], ["trend", "chop"], default="balanced")
    frame["regime_score"] = np.select([trend, chop], [100, 25], default=60)
    weights = np.asarray(cfg.weights) / sum(cfg.weights)
    for side in ("long", "short"):
        factors = [f"trend_{side}", f"momentum_{side}", f"structure_{side}",
                   "participation", f"risk_{side}"]
        score = frame[factors] @ weights
        if cfg.use_htf:
            bonus = (65 + .35 * _norm(frame.htf_adx, 10, 35)).where(frame[f"htf_{side}"], 35)
            score = score * .82 + bonus * .18
        if cfg.avoid_chop:
            score *= np.select([trend, chop], [1.05, .65], default=.90)
        frame[f"score_{side}"] = _ema(score, cfg.smooth).where(score.notna()).clip(0, 100)

    frame["spread"] = frame.score_long - frame.score_short
    frame["bias"] = np.select([frame.spread > cfg.edge, frame.spread < -cfg.edge],
                              [1, -1], default=0)
    frame["confidence"] = (.65 * np.maximum(frame.score_long, frame.score_short)
                           + .70 * abs(frame.spread)).clip(0, 100)
    frame["session_allowed"] = True
    if cfg.session is not None:
        start, end = cfg.session
        clock = frame.index.tz_convert(cfg.session_timezone).time
        # 支持跨午夜时段；起止相同对应 Pine 的全天窗口。
        frame["session_allowed"] = ((clock >= start) & (clock < end) if start < end
                                    else (clock >= start) | (clock < end))

    for side, direction in (("long", 1), ("short", -1)):
        score = frame[f"score_{side}"]
        frame[f"quality_{side}"] = ((score >= cfg.entry) & (frame.bias == direction)
                                    & (frame[f"trend_{side}"] >= 45)
                                    & (frame[f"momentum_{side}"] >= 45)
                                    & (frame[f"rr_{side}"] >= cfg.min_rr))
        permitted = frame.session_allowed & (~chop if cfg.avoid_chop else True)
        if cfg.use_htf:
            permitted &= frame.htf_ready & frame[f"htf_{side}"]
        crossed = (score >= cfg.entry) & (score.shift() < cfg.entry)
        accelerated = (score >= cfg.strong) & (score.diff() > 2)
        qualified = permitted & frame[f"quality_{side}"]
        # 研究模式允许分数达标后，方向、动量或过滤器首次同时放行时触发。
        # 连续合格的 K 线不会因此重复触发，原强势加速事件继续适用。
        if cfg.entry_trigger == "qualified_cross":
            crossed |= qualified & ~qualified.shift(fill_value=False)
        frame[f"candidate_{side}"] = qualified & (crossed | accelerated)
        frame[f"filter_{side}"] = permitted


def exit_reason(close, stop, trail, own_score, opposing_score, direction, threshold):
    """区间止损仅比较已确认的收盘价；跟踪线和分数都保持对称。"""
    if direction * (close - stop) <= 0:
        return "stop"
    if direction * (close - trail) <= 0:
        return "trail"
    if own_score <= threshold:
        return "score"
    if opposing_score > own_score + 4:
        return "opposing_score"
    return ""


def target_room(bar, settings, side):
    """用对侧供需区约束 TP2 空间，补上原版固定倍数 R:R 的筛选盲点。"""
    direction = 1 if side == "long" else -1
    stop = bar[f"stop_{side}"]
    risk = direction * (bar.Close - stop)
    zone = bar.supply if direction == 1 else bar.demand
    reward = risk * settings.targets[1]
    if math.isfinite(zone):
        reward = min(reward, direction * (zone - bar.Close) - .05 * bar.atr)
    return float(bar.Close + direction * reward), float(reward / risk)


def _trade_map(frame, cfg):
    last_signal = -cfg.cooldown
    active = map_side = 0
    trade_map = (np.nan,) * 5
    trail = np.nan
    rows = []
    columns = ["signal_long", "signal_short", "strong_long", "strong_short", "exit_long",
               "exit_short", "exit_reason", "active_side", "map_side", "map_entry",
               "map_stop", "map_tp1", "map_tp2", "map_tp3", "active_trail", "bars_since_signal"]
    for i, bar in enumerate(frame.itertuples()):
        direction = 0
        if i - last_signal >= cfg.cooldown:
            direction = 1 if bar.candidate_long else -1 if bar.candidate_short else 0
        if direction:
            last_signal = i
            active = map_side = direction
            stop = bar.stop_long if direction == 1 else bar.stop_short
            risk = direction * (bar.Close - stop)
            trade_map = (bar.Close, stop, *(bar.Close + direction * risk * m for m in cfg.targets))
            # 新地图从本次保护线开始。复刻原脚本遗留行为时可保留上一方向的线。
            if not cfg.legacy_trail_carry:
                trail = np.nan
        reason = ""
        exited = 0
        if active:
            if active == 1:
                base, own, opposing = bar.trail_long, bar.score_long, bar.score_short
                trail = max(base, trail)
            else:
                base, own, opposing = bar.trail_short, bar.score_short, bar.score_long
                trail = min(base, trail)
            reason = exit_reason(bar.Close, trade_map[1], trail, own, opposing, active, cfg.exit)
            if reason:
                exited, active, trail = active, 0, np.nan
                if cfg.clear_map_on_exit:
                    map_side, trade_map = 0, (np.nan,) * 5
        strong = bar.confidence >= 70 and max(bar.score_long, bar.score_short) >= cfg.strong
        since = i - last_signal if map_side else np.nan
        rows.append((direction == 1, direction == -1, direction == 1 and strong,
                     direction == -1 and strong, exited == 1, exited == -1, reason,
                     active, map_side, *trade_map, trail, since))
    for key, series in pd.DataFrame(rows, columns=columns, index=frame.index).items():
        frame[key] = series


def evaluate(bars, higher=None, *, higher_ends=None, settings=None):
    """逐根计算已收盘 K 线。索引为开盘时间，输入高周期时要提供实际收盘时间。"""
    cfg = settings or Settings()
    frame = ohlcv(bars)
    atr = wilder_atr(frame.High.to_numpy(), frame.Low.to_numpy(), frame.Close.to_numpy(), cfg.atr)
    frame["atr"] = pd.Series(atr, index=frame.index).where(lambda value: value > 0, frame.Close * .01)
    indicators = _trend_and_momentum(frame, frame.atr, _adx(frame, cfg.adx), cfg)
    frame = frame.join(pd.DataFrame(indicators, index=frame.index))
    frame = frame.join(_higher_alignment(frame.index, higher, higher_ends, cfg))
    frame = frame.join(_structure(frame, frame.atr, cfg))
    _risk(frame, cfg)
    _scores(frame, cfg)
    _trade_map(frame, cfg)
    return frame
