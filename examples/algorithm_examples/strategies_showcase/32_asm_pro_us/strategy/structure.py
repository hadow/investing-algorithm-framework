# SPDX-License-Identifier: GPL-3.0-or-later
# Apex Signal Matrix Pro © 2026 FarbodGhasemlu，基于 asmPro.pine 150aa19 的 Python 移植。
"""供需区、结构事件以及原版的双向价位候选。"""

from collections import deque
from dataclasses import dataclass
from datetime import datetime

from .indicators import SIDES, clamp, norm


@dataclass(frozen=True)
class Pivot:
    price: float
    center_end: datetime
    confirmed_at: datetime


def zone(levels, close, atr, direction):
    best, strength = None, 0.0
    if atr > 0:
        for pivot in levels:
            distance = direction * (pivot.price - close) / atr
            if 0.2 <= distance <= 6:
                peers = sum(abs(p.price - pivot.price) <= 0.22 * atr for p in levels)
                raw = 18 * peers + 7 * (6 - distance)
                # 先比较未截断强度，同分保留最早入队的枢轴。
                if raw > strength:
                    best, strength = pivot, raw
    return best, clamp(strength)


def risk(close, atr, direction, support, resistance, fallback):
    """方向归一化，空头传入的保护区在上方、目标区在下方。"""
    d = direction
    structural = (support - d * 0.35 * atr if support is not None
                  else fallback - d * 0.25 * atr)
    atr_stop = close - d * 1.4 * atr
    stop = d * min(d * atr_stop, d * structural, d * close - 0.15 * atr)
    distance = max(d * (close - stop), 0.15 * atr)
    first = max(distance, 0.2 * atr)
    if resistance is not None:
        first = min(first, d * (resistance - close) - 0.05 * atr)
    second = close + d * max(2 * distance, 0.4 * atr)
    # 上游按展示目标 TP2 反算，默认正风险下约为 2，不代表到阻力的实际空间。
    rr = d * (second - close) / distance if distance > 0 else 0.0
    return dict(
        structural_stop=structural, atr_stop=atr_stop, stop=stop, risk_distance=distance,
        tp1_candidate=close + d * max(first, 0.2 * atr), tp2_candidate=second,
        tp3_candidate=close + d * max(3 * distance, 0.6 * atr),
        rr=rr, rr_score=norm(rr, 0.9, 3.5),
    )


class Structure:
    def __init__(self):
        self.bars = deque(maxlen=18)
        self.highs = deque(maxlen=24)
        self.lows = deque(maxlen=24)

    def update(self, bar, atr, *, confirm_pivots=True):
        self.bars.append(bar)
        bars = list(self.bars)
        high = [b.high for b in bars]
        low = [b.low for b in bars]
        data = {}
        for label, values, levels, d in (
            ("high", high, self.highs, 1), ("low", low, self.lows, -1)
        ):
            pivot = None
            # 同高同低取窗口最后一次极值。中心只在右侧四根全部闭合后入队。
            if confirm_pivots and len(bars) >= 9:
                window = [d * x for x in values[-9:]]
                if window[4] >= max(window[:4]) and window[4] > max(window[5:]):
                    pivot = Pivot(values[-5], bars[-5].end,
                                  max(b.available_at for b in bars[-9:]))
                    levels.append(pivot)
            data[f"pivot_{label}"] = pivot.price if pivot else None
            data[f"pivot_{label}_end"] = pivot.center_end if pivot else None
            data[f"pivot_{label}_confirmed"] = pivot.confirmed_at if pivot else None
            data[f"last_swing_{label}"] = levels[-1].price if levels else None

        for name, levels, d in (("supply", self.highs, 1), ("demand", self.lows, -1)):
            level, strength = zone(levels, bar.close, atr, d)
            data[name] = level.price if level else None
            data[f"{name}_confirmed"] = level.confirmed_at if level else None
            data[f"{name}_strength"] = strength
            data[f"{name}_atr"] = d * (level.price - bar.close) / atr if level else 2.5

        data["prior_low17"] = min(low[:-1], default=None)
        data["prior_high17"] = max(high[:-1], default=None)
        for side, d in SIDES:
            bullish = d == 1
            near, far = ("demand", "supply") if bullish else ("supply", "demand")
            swing = data["last_swing_high" if bullish else "last_swing_low"]
            prior = data["prior_low17" if bullish else "prior_high17"]
            extreme = bar.low if bullish else bar.high
            bos = (swing is not None and d * (bar.close - swing) > 0
                   and d * (bars[-2].close - swing) <= 0)
            sweep = (prior is not None and d * (extreme - prior) < 0
                     and d * (bar.close - prior) > 0)
            proximity = (norm(3.5 - data[f"{near}_atr"], 0, 3.5)
                         if data[near] is not None else 50)
            room = norm(data[f"{far}_atr"], 0.5, 4.5) if data[far] is not None else 60
            data[f"bos_{side}"] = bos
            data[f"sweep_{side}"] = sweep
            data[f"structure_{side}"] = clamp(
                0.24 * proximity + 0.30 * room + 0.12 * (100 - data[f"{far}_strength"])
                + 20 * bos + 16 * sweep
            )
            fallback = min(low[-8:]) if bullish else max(high[-8:])
            plan = risk(bar.close, atr, d, data[near], data[far], fallback)
            data.update({f"{key}_{side}": value for key, value in plan.items()})
            base = max(high[-10:]) if bullish else min(low[-10:])
            data[f"trail_{side}"] = base - d * 1.2 * atr
        return data
