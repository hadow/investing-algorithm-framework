"""只改入场趋势的七组对照。所有历史均按标的、闭合信号逐根推进。"""

from collections import deque
from math import fsum, isfinite

from ...market import MINUTE
from ...strategy.entry_momentum import trial_spread
from ...strategy.indicators import SIDES, clamp, norm
from ...strategy.signals import Scores


MODES = "ABCDEFG"


def signed(value, limit=1.0):
    return max(-1.0, min(1.0, value / limit))


def directional(row):
    plus, minus = row["plus_di"], row["minus_di"]
    if not all(isfinite(x) for x in (plus, minus, row["adx"])) or not plus + minus:
        return 0.0
    return (plus - minus) / (plus + minus) * norm(row["adx"], 10, 40) / 100


def efficiency(closes):
    distance = fsum(abs(b - a) for a, b in zip(closes, closes[1:]))
    return (closes[-1] - closes[0]) / distance if distance else 0.0


class TrendHistory:
    def __init__(self):
        self.history = deque(maxlen=12)

    def features(self, row):
        """短窗不跨日、不跨缺口。缺少历史时回退到上一组，避免虚构趋势。"""
        hist = self.history
        if hist and row["end"] != hist[-1][0] + 15 * MINUTE:
            hist.clear()
        fast, mid = row["ema21"], row["ema55"]
        close, atr = row["close"], row["atr_safe"]
        slope = change = er = None
        if atr > 0 and len(hist) >= 5:
            slope = (.7 * (fast - hist[-3][1]) / 3 + .3 * (mid - hist[-5][2]) / 5) / atr
            if hist[-3][4] is not None:
                change = slope - hist[-3][4]
        if len(hist) >= 8:
            er = efficiency([x[3] for x in list(hist)[-8:]] + [close])
        hist.append((row["end"], fast, mid, close, slope))
        return dict(dmi=directional(row), slope=slope, acceleration=change, er=er)

    def update(self, row):
        features = self.features(row)
        fast, mid, slow = row["ema21"], row["ema55"], row["ema200"]
        close, atr = row["close"], row["atr_safe"]
        edge, slope = features["dmi"], features["slope"]
        change, er = features["acceleration"], features["er"] or 0.0
        result = {m: {} for m in MODES}
        for side, d in SIDES:
            key = "trend_" + side
            original = row[key]
            for m in MODES:
                result[m][key] = original
            if not isfinite(original) or not atr > 0:
                continue
            # B 以连续有向距离代替三个开关及无方向的扩张。C 只替换原 ADX 项。
            alignment = (18 * signed((fast - mid) / atr)
                         + 10 * signed((mid - slow) / atr, 2)
                         + 10 * signed((close - fast) / atr))
            old_slope = .13 * norm(d * row["slope"], -.2, .9)
            old_adx = .25 * norm(row["adx"], 10, 40)
            discrete = (28 * (d * (fast - mid) > 0) + 24 * (d * (mid - slow) > 0)
                        + 10 * (d * (close - fast) > 0))
            result["B"][key] = 31 + d * alignment / 2 + old_adx + old_slope
            result["C"][key] = clamp(discrete + old_slope + 11 * (1 + d * edge)
                                      + .1 * norm(row["compression"], .15, 1.8))
            # 未启用的分项取中性，保持多空对称，不因减少权重而放大剩余因子。
            base = 50 + d * (alignment + 22 * edge) / 2
            result["D"][key] = base + old_slope - 6.5
            result["E"][key] = (base + 9 * d * signed(slope, .2)
                                if slope is not None else result["D"][key])
            result["F"][key] = result["E"][key] + 6 * d * er
            result["G"][key] = result["F"][key] + (5 * d * signed(change, .1)
                                                    if change is not None else 0)
        return result


class TrendScores(Scores):
    def __init__(self, weights):
        super().__init__(weights)
        self.trends = TrendHistory()
        self.models = {m: Scores(weights) for m in MODES}

    def update(self, row):
        super().update(row)
        spreads = {}
        for mode, values in self.trends.update(row).items():
            spread = trial_spread(dict(row, **values), self.models[mode], "B")
            spreads[mode] = spread if isfinite(spread) else None
        row.update(entry_spreads=spreads, entry_atr=row["atr_safe"], exhaustion=[])
