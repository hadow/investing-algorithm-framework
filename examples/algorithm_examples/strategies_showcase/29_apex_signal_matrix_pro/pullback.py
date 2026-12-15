# SPDX-License-Identifier: GPL-3.0-or-later
"""回测专用的趋势回踩入场，沿用 ASM 的方向、过滤与风险模型。"""

import numpy as np
import pandas as pd

from .engine import _trade_map


PATTERNS = ("score", "pullback_reclaim", "pullback_break", "score_or_pullback")
CONFIRMATIONS = ("score", "momentum_turn")
PULLBACK_WINDOW = 4
MAX_EXTENSION_ATR = 1.5


def _setup(frame, cfg, side, minimum_score, require_break, confirmation="score"):
    direction = 1 if side == "long" else -1
    close = frame.Close
    distance = direction * (close - frame.ema_fast)
    # 趋势仍同向，收盘守住 EMA55。收盘回到 EMA21 内侧才能建立回踩观察；
    # 持续跌破 EMA55 或日内/高周期过滤失效时取消观察。
    context = (frame[f"filter_{side}"] & (direction * (frame.ema_fast - frame.ema_mid) > 0)
               & (direction * (close - frame.ema_mid) >= 0))
    touch = context & (distance <= 0)
    previous_bar = frame.High.shift() if direction == 1 else frame.Low.shift()
    continuation = direction * (close - (previous_bar if require_break else close.shift())) > 0
    trend, momentum = frame[f"trend_{side}"], frame[f"momentum_{side}"]
    if confirmation == "momentum_turn":
        # 回踩结束时绝对动量仍可能偏低。保持更强的趋势门槛，要求本方动量较
        # 上根抬升至少 3 分，并要求总分达到独立的回踩门槛。
        quality = (trend >= 60) & (momentum.diff() >= 3)
    else:
        quality = (trend >= 45) & (momentum >= 45)
    confirmed = (context & (distance > 0) & (distance <= MAX_EXTENSION_ATR * frame.atr)
                 & continuation & (direction * (close - frame.Open) > 0)
                 & (frame[f"score_{side}"] >= minimum_score) & (frame.bias == direction)
                 & quality
                 & (frame[f"rr_{side}"] >= cfg.min_rr))
    expiry = -1
    signal = np.zeros(len(frame), dtype=bool)
    for index, (valid, pulled_back, recovered) in enumerate(zip(context, touch, confirmed)):
        if not valid:
            expiry = -1
        elif pulled_back:
            expiry = index + PULLBACK_WINDOW
        elif index <= expiry and recovered:
            # 每次回踩只消费一次；下一根再次拉升不会成为同一回踩的第二个信号。
            signal[index] = True
            expiry = -1
    return touch, pd.Series(signal, index=frame.index)


def apply_entry_pattern(frame, cfg, pattern, minimum_score, confirmation="score"):
    """从同一份已确认因子派生候选事件，保持原始冷却和交易地图计算。"""
    result = frame.copy()
    for side in ("long", "short"):
        touch, candidate = _setup(result, cfg, side, minimum_score, pattern == "pullback_break",
                                  confirmation)
        source = f"candidate_{side}"
        original = result[source]
        if pattern == "score_or_pullback":
            result[source] = original | candidate
            added = candidate & ~original
        else:
            result[source], added = candidate, candidate
        result[f"pullback_setup_{side}"] = touch
        result[f"pullback_candidate_{side}"] = candidate
        result[f"entry_kind_{side}"] = np.where(added, "pullback", "score")
    _trade_map(result, cfg)
    return result
