"""因果增量指标。每次更新使用一根已收盘 K 线。"""

from collections import deque
from dataclasses import dataclass
from enum import IntEnum

from investing_algorithm_framework.domain.utils.wilder import WilderAverage


class Direction(IntEnum):
    BEARISH = -1
    BULLISH = 1


class Supertrend:
    def __init__(self, period, multiplier, flip_window):
        self.period = period
        self.multiplier = multiplier
        self.flip_window = flip_window
        self.reset()

    def reset(self):
        self.average = WilderAverage(self.period)
        self.upper = self.lower = self.previous_close = self.direction = None
        self.duration = 0
        self.flips = deque(maxlen=self.flip_window)
        self.flip_count = 0

    @property
    def atr(self):
        return self.average.value

    @property
    def value(self):
        return self.lower if self.direction == Direction.BULLISH else self.upper

    @property
    def flip_count_ready(self):
        return len(self.flips) == self.flip_window

    def update(self, bar):
        previous_close = self.previous_close
        self.previous_close = bar.close
        atr = self.average.update(true_range(bar, previous_close))
        if atr is None:
            return False
        middle = (bar.high + bar.low) / 2
        upper, lower = middle + self.multiplier * atr, middle - self.multiplier * atr
        previous = self.direction
        if previous is None:
            self.direction = Direction.BEARISH
        else:
            # 先继承有效轨道，再用本根收盘价判断方向。零波动时两轨相等，
            # 因此显式保存方向，避免通过轨道值相等推断方向。
            if upper >= self.upper and previous_close <= self.upper:
                upper = self.upper
            if lower <= self.lower and previous_close >= self.lower:
                lower = self.lower
            if previous == Direction.BEARISH and bar.close > upper:
                self.direction = Direction.BULLISH
            elif previous == Direction.BULLISH and bar.close < lower:
                self.direction = Direction.BEARISH
        self.upper, self.lower = upper, lower
        flipped = previous is not None and self.direction != previous
        self.duration = self.duration + 1 if self.direction == previous else 1
        if previous is not None:
            if len(self.flips) == self.flip_window:
                self.flip_count -= self.flips[0]
            self.flips.append(flipped)
            self.flip_count += flipped
        return flipped


def true_range(bar, previous_close):
    if previous_close is None:
        return bar.high - bar.low
    return max(bar.high - bar.low, abs(bar.high - previous_close), abs(bar.low - previous_close))


class RSI:
    def __init__(self, period, window):
        self.period = period
        self.window = window
        self.reset()

    def reset(self):
        self.gain = WilderAverage(self.period)
        self.loss = WilderAverage(self.period)
        self.close = self.value = self.previous = None
        self.values = deque(maxlen=self.window)

    def update(self, close):
        previous_close, self.close = self.close, close
        if previous_close is None:
            return None
        change = close - previous_close
        gain = self.gain.update(max(0, change))
        loss = self.loss.update(max(0, -change))
        if gain is None:
            return None
        self.previous = self.value
        if gain + loss == 0:
            self.value = 50.0
        else:
            self.value = 100 * gain / (gain + loss)
        self.values.append(self.value)
        return self.value

    @property
    def change(self):
        return None if self.previous is None else self.value - self.previous

    @property
    def rate_of_change(self):
        return None if not self.previous else self.value / self.previous - 1

    @property
    def minimum(self):
        return min(self.values, default=None)

    @property
    def maximum(self):
        return max(self.values, default=None)

    def crosses_above(self, threshold):
        return self.previous is not None and self.previous <= threshold < self.value

    def crosses_below(self, threshold):
        return self.previous is not None and self.previous >= threshold > self.value


class EfficiencyRatio:
    def __init__(self, period):
        self.period = period
        self.reset()

    def reset(self):
        self.closes = deque(maxlen=self.period + 1)
        self.distance = 0.0
        self.value = None

    def update(self, close):
        if len(self.closes) > self.period:
            self.distance -= abs(self.closes[0] - self.closes[1])
        if self.closes:
            self.distance += abs(close - self.closes[-1])
        self.closes.append(close)
        if len(self.closes) > self.period:
            displacement = abs(close - self.closes[0])
            self.value = min(1.0, displacement / self.distance) if self.distance > 0 else 0.0
        return self.value


class ADX:
    def __init__(self, period):
        self.period = period
        self.reset()

    def reset(self):
        self.tr, self.plus, self.minus, self.average = (
            WilderAverage(self.period) for _ in range(4)
        )
        self.previous = None

    @property
    def value(self):
        return self.average.value

    def update(self, bar):
        previous, self.previous = self.previous, bar
        if previous is None:
            return None
        up, down = bar.high - previous.high, previous.low - bar.low
        tr = self.tr.update(true_range(bar, previous.close))
        plus = self.plus.update(up if up > down and up > 0 else 0)
        minus = self.minus.update(down if down > up and down > 0 else 0)
        if tr is None:
            return None
        return self.average.update(100 * abs(plus - minus) / (plus + minus)
                                   if tr and plus + minus else 0.0)


@dataclass(frozen=True)
class Pivot:
    high: float
    rsi: float


class BearishDivergence:
    def __init__(self, left, right):
        self.bars = deque(maxlen=left + right + 1)
        self.left = left
        self.previous = None

    def update(self, high, rsi):
        # 右侧 K 线到齐才确认峰值，信号时间属于当前 K 线。
        self.bars.append(Pivot(high, rsi))
        if len(self.bars) != self.bars.maxlen:
            return False
        pivot = self.bars[self.left]
        if pivot.rsi is None or any(
            bar.high >= pivot.high for i, bar in enumerate(self.bars) if i != self.left
        ):
            return False
        previous, self.previous = self.previous, pivot
        return previous is not None and pivot.high > previous.high and pivot.rsi < previous.rsi
