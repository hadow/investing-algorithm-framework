"""保留 Pine 分形止损，并允许 Zone 保护线收紧现有仓位。"""

import math

from ..indicators.ohlc import offset_ticks
from ..state import Protection


def protection_for(bar, cfg, side, previous=None):
    price = bar.raw_long_stop if side == 1 else bar.raw_short_stop
    if not math.isfinite(price):
        price = bar.Close - side * cfg.atr_multiple * bar.atr
    candidate = Protection(price) if math.isfinite(price) and price > 0 else None

    if cfg.profile == "profitunity" and bar.zone == side and bar.zone_count >= 5:
        # 第五根同色柱开始用该根 K 线的极值建立 Zone 保护，后续只向有利方向调整。
        extreme = bar.Low if side == 1 else bar.High
        zone_price = offset_ticks(extreme, cfg.tick_size, -side)
        if zone_price > 0 and (candidate is None or side * (zone_price - candidate.price) > 0):
            candidate = Protection(zone_price, "zone_stop")

    if candidate is None:
        return previous
    if previous is None or cfg.trail_stops and side * (candidate.price - previous.price) > 0:
        return candidate
    return previous


def ratchet_stop(bar, cfg, side, previous=None):
    previous = Protection(previous) if previous is not None else None
    stop = protection_for(bar, cfg, side, previous)
    return stop.price if stop is not None else None
