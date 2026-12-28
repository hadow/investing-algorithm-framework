"""美股入场动量。原始分数始终单独计算，保留持仓信号。"""

from collections import deque
from math import isfinite

from ..market import MINUTE
from .indicators import SIDES, norm
from .signals import Scores


def momentum(row, direction, dr, dh, mode):
    rsi = row["rsi"] if direction == 1 else 100 - row["rsi"]
    level = norm(rsi, 45, 65 if mode == "B" else 75)
    hist = norm(direction * row["hist_z"], -0.3, 1.8)
    body = norm(direction * row["body_pct"], -20, 80)
    if mode == "B":
        return .5 * level + .3 * hist + .2 * body
    # 缺少连续历史时使用原分项，避免隔夜跳空和断档被当成加速度。
    speed = norm(direction * dr, -10, 10) if dr is not None else level
    if mode == "C":
        return .3 * level + .2 * speed + .3 * hist + .2 * body
    if mode != "D":
        raise ValueError("未知动量模型")
    change = norm(direction * dh, -1, 1) if dh is not None else hist
    return .25 * level + .2 * speed + .2 * hist + .15 * change + .2 * body


def evidence(row, history):
    rsi, hist = row["rsi"], row["hist_z"]
    dr = rsi - history[0]["rsi"] if len(history) == 3 else None
    dh = hist - history[-2]["hist_z"] if len(history) >= 2 else None
    flags = []
    if len(history) == 3:
        a, b, c = history
        if a["rsi"] >= 70 and a["rsi"] > b["rsi"] > c["rsi"] > rsi:
            flags.append("rsi_fade")
        if b["hist_z"] > c["hist_z"] > hist >= 0:
            flags.append("macd_fade")
        peak = max(history, key=lambda x: x["high"])
        if row["high"] > peak["high"] and rsi < peak["rsi"]:
            flags.append("divergence")
        if (row["volume"] and c["volume"] and row["volume"] > c["volume"]
                and 0 <= row["close"] / c["close"] - 1 < .5 * (c["close"] / b["close"] - 1)):
            flags.append("stall")
    return dr, dh, flags


def trial_spread(row, scores, mode, dr=None, dh=None):
    trial = row.copy()
    for side, d in SIDES:
        trial[f"momentum_{side}"] = momentum(row, d, dr, dh, mode)
    scores.update(trial)
    return trial["score_long"] - trial["score_short"]


class SaturatedEntryScores(Scores):
    """正式做多使用 B 组独立的入场 EMA，退出仍使用原 EMA。"""

    def __init__(self, weights):
        super().__init__(weights)
        self.entry = Scores(weights)

    def update(self, row):
        super().update(row)
        row["entry_spread"] = trial_spread(row, self.entry, "B")


class EntryScores(Scores):
    def __init__(self, weights, modes=("B", "C", "D")):
        super().__init__(weights)
        self.models = {key: Scores(weights) for key in modes}
        self.history = deque(maxlen=3)

    def update(self, row):
        super().update(row)
        if self.history and self.history[-1]["end"] != row["end"] - 15 * MINUTE:
            self.history.clear()
        dr, dh, flags = evidence(row, self.history)
        self.history.append({k: row[k] for k in ("end", "high", "close", "rsi", "hist_z", "volume")})
        # 每组保留独立 EMA，绝不覆盖原始分差、退出分数、目标或止损。
        spreads = {}
        for mode, scores in self.models.items():
            value = trial_spread(row, scores, mode, dr, dh)
            spreads[mode] = value if isfinite(value) else None
        row.update(entry_spreads=spreads, exhaustion=flags, entry_atr=row["atr_safe"])
