"""逐日选股与同批信号排序。"""

from collections import deque
from statistics import mean

from .indicators import EfficiencyRatio, Supertrend


def percentiles(values):
    ordered = sorted(values, key=values.get)
    ranks = {}
    start = 0
    while start < len(ordered):
        end = start + 1
        while end < len(ordered) and values[ordered[end]] == values[ordered[start]]:
            end += 1
        rank = (start + end - 1) / (2 * (len(ordered) - 1)) if len(ordered) > 1 else 1.0
        for symbol in ordered[start:end]:
            ranks[symbol] = rank
        start = end
    return ranks


class DailyFactors:
    def __init__(self, universe, er_period):
        self.settings = universe
        self.closes = deque(maxlen=max(universe.relative_strength_period, 5) + 1)
        self.turnover = deque(maxlen=universe.average_volume_period)
        self.atr = Supertrend(universe.atr_period, 1.0, 1)
        self.er = EfficiencyRatio(er_period)
        self.ema = None
        self.count = 0
        self.day = None

    def update(self, day, bar, *, turnover=None):
        self.day = day
        self.count += 1
        self.closes.append(bar.close)
        self.turnover.append(bar.close * bar.volume if turnover is None else turnover)
        self.atr.update(bar)
        self.er.update(bar.close)
        weight = 2 / (self.settings.ema_period + 1)
        self.ema = bar.close if self.ema is None else self.ema + weight * (bar.close - self.ema)

    @property
    def strength(self):
        lookback = self.settings.relative_strength_period
        return self.closes[-1] / self.closes[-lookback - 1] - 1 if len(self.closes) > lookback else None

    @property
    def liquidity(self):
        return mean(self.turnover) if len(self.turnover) == self.turnover.maxlen else None

    @property
    def momentum(self):
        return self.closes[-1] / self.closes[-6] - 1 if len(self.closes) >= 6 else None

    def passes(self):
        settings = self.settings
        if self.count < settings.ema_period or None in (
            self.atr.atr, self.strength, self.liquidity, self.momentum, self.er.value
        ):
            return False
        close = self.closes[-1]
        return (
            close >= settings.min_price and close > self.ema
            and self.liquidity > settings.min_average_dollar_volume
            and settings.min_atr_pct <= self.atr.atr / close <= settings.max_atr_pct
        )


class Universe:
    def __init__(self, config, symbols, entry_symbols=None, membership=None):
        self.settings = config.universe
        self.symbols = set(symbols if entry_symbols is None else entry_symbols)
        self.factors = {symbol: DailyFactors(self.settings, config.regime.er_period) for symbol in symbols}
        self.membership = membership
        self.selected = set()
        self.daily_log = []
        self.strength = {}
        self.liquidity = {}
        self.last_session = None

    def begin(self, day):
        before = self.last_session
        self.last_session = day
        available = {s: f for s, f in self.factors.items() if f.day == before and before is not None}
        benchmark = available.get(self.settings.benchmark)
        benchmark_return = benchmark.strength if benchmark else None
        self.strength = {
            s: f.strength - (benchmark_return or 0) for s, f in available.items()
            if f.strength is not None
        }
        self.liquidity = {s: f.liquidity for s, f in available.items() if f.liquidity is not None}
        if not self.settings.dynamic:
            self.selected = self.symbols.copy()
            return
        # 成分快照由调用者提供明确的可用交易日。无快照时只研究固定候选中的每日重新排名。
        members = self.symbols if self.membership is None else self.symbols.intersection(
            self.membership.get(day, ())
        )
        eligible = sorted(s for s in members if s in available and available[s].passes())
        if benchmark_return is None:
            eligible = []
        rs, er, mom, liquidity = (
            percentiles({s: measure(s) for s in eligible}) for measure in (
                self.strength.__getitem__, lambda s: available[s].er.value,
                lambda s: available[s].momentum, self.liquidity.__getitem__,
            )
        )
        total = {
            s: 0.4 * rs[s] + 0.3 * er[s] + 0.2 * mom[s] + 0.1 * liquidity[s]
            for s in eligible if rs[s] >= self.settings.relative_strength_percentile
        }
        self.selected = set(sorted(total, key=lambda s: (-total[s], s))[:self.settings.max_symbols])
        self.daily_log.extend(
            {"date": day, "symbol": s, "score": total[s], "selected": s in self.selected}
            for s in sorted(total)
        )

    def completed_daily(self, day, bar):
        self.factors[bar.symbol].update(day, bar)

    def reset_symbol(self, symbol, er_period):
        self.factors[symbol] = DailyFactors(self.settings, er_period)
        self.selected.discard(symbol)

    def rank_signals(self, signals):
        if not signals:
            return []
        rs, er, momentum, liquidity = (
            percentiles({s.symbol: metric(s) for s in signals}) for metric in (
                lambda s: self.strength.get(s.symbol, float("-inf")), lambda s: s.efficiency,
                lambda s: s.recovery, lambda s: self.liquidity.get(s.symbol, float("-inf")),
            )
        )
        score = {s.symbol: 0.4 * rs[s.symbol] + 0.3 * er[s.symbol]
                 + 0.2 * momentum[s.symbol] + 0.1 * liquidity[s.symbol] for s in signals}
        return sorted(signals, key=lambda s: (-score[s.symbol], s.symbol))
