# SPDX-License-Identifier: GPL-3.0-or-later
# Apex Signal Matrix Pro © 2026 FarbodGhasemlu，基于 asmPro.pine 150aa19 的 Python 移植。
"""原版逐根因子。只接受已闭合的行情，未初始化的数值保留为 NaN。"""

from collections import deque
from math import fsum, isfinite, nan, sqrt

from investing_algorithm_framework.domain.utils.wilder import WilderAverage


SIDES = (("long", 1), ("short", -1))


def clamp(value):
    return min(max(value, 0.0), 100.0)


def norm(value, low, high):
    return clamp((value - low) / (high - low) * 100)


def mean(values, size):
    return fsum(values) / size if len(values) == size else nan


def deviation(values, average):
    # Pine 的总体标准差，常量窗口显式归零。
    if not isfinite(average):
        return nan
    if min(values) == max(values):
        return 0.0
    return sqrt(fsum((x - average) ** 2 for x in values) / len(values))


class EMA:
    def __init__(self, period):
        self.alpha = 2 / (period + 1)
        self.value = nan

    def update(self, value):
        if not isfinite(value):
            return nan
        if isfinite(self.value):
            self.value = self.alpha * value + (1 - self.alpha) * self.value
        else:
            self.value = value
        return self.value


class Trend:
    """信号和高周期分别维护 EMA、真实波幅、DMI 与 ADX。"""

    def __init__(self):
        self.mid = EMA(55)
        self.slow = EMA(200)
        self.atr = WilderAverage(14)
        self.tr = WilderAverage(14)
        self.plus = WilderAverage(14)
        self.minus = WilderAverage(14)
        self.adx = WilderAverage(14)
        self.previous = None

    def update(self, bar):
        prev, self.previous = self.previous, bar
        tr = bar.high - bar.low
        plus = minus = adx = nan
        if prev is not None:
            tr = max(tr, abs(bar.high - prev.close), abs(bar.low - prev.close))
            up, down = bar.high - prev.high, prev.low - bar.low
            # DM 从首个差分开始。相等的方向移动不计入任一方向。
            p = self.plus.update(up if up > down and up > 0 else 0)
            m = self.minus.update(down if down > up and down > 0 else 0)
            width = self.tr.update(tr)
            if width is not None and width > 0:
                plus, minus = 100 * p / width, 100 * m / width
                dx = abs(plus - minus) / (plus + minus or 1)
                smoothed = self.adx.update(dx)
                if smoothed is not None:
                    adx = 100 * smoothed
        # ATR 的首个 TR 只用当根高低，不等待前收。
        atr = self.atr.update(tr)
        return dict(ema55=self.mid.update(bar.close), ema200=self.slow.update(bar.close),
                    tr=tr, atr=nan if atr is None else atr, plus_di=plus, minus_di=minus,
                    adx=adx)


def regime(adx, er, width_ratio):
    if adx >= 20 and er >= 0.22:
        return "trend", 100, 1.05
    if adx <= 16 and er <= 0.17 and width_ratio < 0.95:
        return "chop", 25, 0.65
    return "balanced", 60, 0.90


class Supertrend:
    """按 27 号的 ATR(10) 和三倍轨道逐根更新，复用高周期真实波幅。"""

    def __init__(self):
        self.atr = WilderAverage(10)
        self.upper = self.lower = self.line = self.previous = None

    def update(self, bar, tr):
        previous, self.previous = self.previous, bar.close
        atr = self.atr.update(tr)
        if atr is None:
            return None, False
        middle = (bar.high + bar.low) / 2
        upper, lower = middle + 3 * atr, middle - 3 * atr
        bullish = False
        if self.upper is not None:
            if upper >= self.upper and previous <= self.upper:
                upper = self.upper
            if lower <= self.lower and previous >= self.lower:
                lower = self.lower
            # 沿用 27 号对等轨和等价的边界判断，首根有 ATR 时从空头开始。
            bullish = bar.close > upper if self.line == self.upper else bar.close >= lower
        self.upper, self.lower = upper, lower
        self.line = lower if bullish else upper
        return self.line, bullish


class Factors:
    def __init__(self, tick_size):
        if not isfinite(tick_size) or tick_size <= 0:
            raise ValueError("最小报价单位须为正数")
        self.tick_size = tick_size
        self.trend = Trend()
        self.fast = EMA(21)
        self.fast_history = deque(maxlen=5)
        self.gains = WilderAverage(14)
        self.losses = WilderAverage(14)
        self.macd_fast, self.macd_slow, self.macd_signal = EMA(12), EMA(26), EMA(9)
        self.closes = deque(maxlen=35)
        self.histograms = deque(maxlen=34)
        self.volumes = deque(maxlen=34)
        self.cumulative = 0.0
        self.proxy = deque(maxlen=21)
        self.widths = deque(maxlen=100)

    def update(self, bar):
        data = self.trend.update(bar)
        close = bar.close
        # nz 仅替换尚未初始化的 ATR，零波动时不能人为制造价格波幅。
        atr = data["atr"] if isfinite(data["atr"]) else close * 0.01
        fast = self.fast.update(close)
        slope = ((fast - self.fast_history[0]) / (5 * atr)
                 if len(self.fast_history) == 5 and atr else nan)
        self.fast_history.append(fast)
        compression = abs(fast - data["ema55"]) / atr if atr else nan
        rsi = nan
        if self.closes:
            change = close - self.closes[-1]
            gain = self.gains.update(max(0, change))
            loss = self.losses.update(max(0, -change))
            if gain is not None:
                rsi = 100.0 if loss == 0 else 100 - 100 / (1 + gain / loss)
        self.closes.append(close)
        closes = list(self.closes)
        roc = 100 * (close - closes[-6]) / closes[-6] if len(closes) >= 6 else nan
        macd = self.macd_fast.update(close) - self.macd_slow.update(close)
        signal = self.macd_signal.update(macd)
        hist = macd - signal
        self.histograms.append(hist)
        avg = mean(self.histograms, 34)
        std = deviation(self.histograms, avg)
        z = (hist - avg) / std if std > 0 else 0.0
        body = (close - bar.open) / max(bar.high - bar.low, self.tick_size) * 100

        # 实体方向乘整根成交量只是代理量，缺量与实际零成交量分开。
        has_volume = bar.volume is not None
        signed = 0.0
        if has_volume:
            self.volumes.append(bar.volume)
            signed = bar.volume * ((close > bar.open) - (close < bar.open))
        self.cumulative += signed
        self.proxy.append(self.cumulative)
        base = mean(self.proxy, 21)
        avg21 = mean(list(self.volumes)[-21:], 21)
        q = (self.cumulative - base) / (max(avg21, 1) if has_volume else 1)
        avg_volume = mean(self.volumes, 34)
        ratio = bar.volume / avg_volume if has_volume and avg_volume > 0 else 1.0

        basis = mean(closes[-20:], 20)
        width = 4 * deviation(closes[-20:], basis) / basis if basis > 0 else 0.0
        self.widths.append(width)
        width_avg = mean(self.widths, 100)
        width_ratio = width / width_avg if width_avg > 0 else 1.0
        noise = (fsum(abs(a - b) for a, b in zip(closes, closes[1:]))
                 if len(closes) == 35 else nan)
        er = abs(close - closes[0]) / noise if noise > 0 else 0.0
        label, points, factor = regime(data["adx"], er, width_ratio)
        data.update(
            atr_safe=atr, ema21=fast, slope=slope, compression=compression,
            rsi=rsi, macd=macd, macd_signal=signal, macd_hist=hist,
            hist_mean=avg, hist_std=std, hist_z=z, roc5=roc, body_pct=body,
            signed_volume_proxy=signed, cumulative_proxy=self.cumulative,
            proxy_mean21=base, proxy_norm=q, volume_mean21=avg21,
            volume_mean34=avg_volume, volume_ratio=ratio,
            participation=norm(ratio, 0.7, 2.6) if has_volume else 55.0,
            bb_basis=basis, bbw20=width, bbw_mean100=width_avg, bbw_ratio=width_ratio,
            noise34=noise, er34=er, regime=label, regime_score=points, regime_factor=factor,
        )
        mid, slow = data["ema55"], data["ema200"]
        for side, d in SIDES:
            data[f"trend_{side}"] = clamp(
                28 * (d * (fast - mid) > 0) + 24 * (d * (mid - slow) > 0)
                + 10 * (d * (close - fast) > 0) + 0.25 * norm(data["adx"], 10, 40)
                + 0.13 * norm(d * slope, -0.2, 0.9) + 0.10 * norm(compression, 0.15, 1.8)
            )
            data[f"momentum_{side}"] = clamp(
                0.30 * norm(rsi if d == 1 else 100 - rsi, 45, 75)
                + 0.24 * norm(d * z, -0.3, 1.8) + 0.20 * norm(d * roc, -0.5, 2.8)
                + 0.16 * norm(d * body, -20, 80)
                + (0.10 * norm(d * q, -0.5, 4) if has_volume else 5)
            )
        return data
