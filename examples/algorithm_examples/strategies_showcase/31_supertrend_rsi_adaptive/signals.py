"""基于已完成信号 K 线的单标的状态机。"""

from collections import deque
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from .config import ExitMode, RegimeMode, RegimeTiming, StopMode, Variant
from .indicators import ADX, RSI, BearishDivergence, Direction, EfficiencyRatio, Supertrend


class State(StrEnum):
    WARMING_UP = "warming_up"
    IDLE = "idle"
    TREND_READY = "trend_ready"
    PULLBACK = "pullback"
    ENTRY_READY = "entry_ready"
    ENTRY_PENDING = "entry_pending"
    IN_POSITION = "in_position"
    EXIT_PENDING = "exit_pending"
    COOLDOWN = "cooldown"


class MarketRegime(StrEnum):
    TRENDING = "Trending"
    TRANSITION = "Transition"
    CHOPPY = "Choppy"
    UNKNOWN = "Unknown"


MULTI = {Variant.MULTI_TIMEFRAME, Variant.MULTI_TIMEFRAME_REGIME}
FILTERED = {Variant.REGIME, Variant.MULTI_TIMEFRAME_REGIME}


@dataclass
class Pullback:
    start_time: datetime
    start_bar: int
    low: float
    high: float
    minimum_rsi: float
    duration: int = 1
    recovery_bar: int | None = None
    fast_recovery_bar: int | None = None

    def observe(self, bar, rsi, index):
        self.low = min(self.low, bar.low)
        self.high = max(self.high, bar.high)
        self.minimum_rsi = min(self.minimum_rsi, rsi)
        self.duration = index - self.start_bar + 1


@dataclass(frozen=True)
class Entry:
    symbol: str
    timestamp: datetime
    reference: float
    stop: float
    atr: float
    efficiency: float
    recovery: float
    regime: MarketRegime
    setup_start: datetime | None = None
    setup_low: float | None = None
    setup_high: float | None = None
    setup_min_rsi: float | None = None
    setup_bars: int | None = None


@dataclass(frozen=True)
class Decision:
    entry: Entry | None = None
    exit_reason: str | None = None
    trim_reason: str | None = None
    trail: float | None = None
    cancel_entry: bool = False


class SignalMachine:
    def __init__(self, config):
        self.config = config
        self.variant = config.strategy.variant
        self.deep = config.strategy.deep_pullback
        self.fast_model = self.deep or self.variant == Variant.DUAL_SUPERTREND
        trend = config.supertrend
        window = config.regime.flip_count_window
        self.local = Supertrend(trend.ltf.atr_period, trend.ltf.multiplier, window)
        self.higher = Supertrend(trend.htf.atr_period, trend.htf.multiplier, window)
        if self.variant == Variant.DUAL_SUPERTREND:
            self.local = Supertrend(trend.fast.atr_period, trend.fast.multiplier, window)
            self.higher = Supertrend(trend.slow.atr_period, trend.slow.multiplier, window)
        self.rsi = RSI(config.rsi.period, config.pullback.max_bars)
        self.er = EfficiencyRatio(config.regime.er_period)
        self.adx = ADX(config.regime.adx_period)
        self.chandelier_atr = Supertrend(config.exit.chandelier_period, 1.0, 1)
        self.highs = deque(maxlen=config.exit.chandelier_period)
        self.divergence = BearishDivergence(config.exit.pivot_left, config.exit.pivot_right)
        self.divergence_bar = None
        self.state = State.WARMING_UP
        self.regime = MarketRegime.UNKNOWN
        self.setup = self.confirmed_flip = None
        self.bearish_leg = self.last_trend = self.trend_allowed = False
        self.trend_regime_known = False
        self.index = 0
        self.cooldown_until = 0
        self.previous = self.higher_end = None

    @property
    def structural_trend(self):
        return self.higher if self.variant in MULTI or self.fast_model else self.local

    def on_higher_close(self, bar):
        if self.higher_end is None or bar.end > self.higher_end:
            self.higher.update(bar)
            self.higher_end = bar.end
            if self.higher.direction == Direction.BEARISH:
                self.setup = None
                self.bearish_leg = self.last_trend = self.trend_allowed = False
                self.trend_regime_known = False

    def clear_setup(self):
        self.setup = self.confirmed_flip = None
        self.bearish_leg = False

    def submit_entry(self):
        if self.state != State.ENTRY_READY:
            raise ValueError(f"Entry submission from {self.state}")
        self.state = State.ENTRY_PENDING

    def finish_entry(self, held):
        self.state = State.IN_POSITION if held else State.TREND_READY

    def submit_exit(self):
        self.state = State.EXIT_PENDING

    def finish_exit(self, held):
        self.state = State.IN_POSITION if held else State.COOLDOWN
        if not held:
            self.cooldown_until = self.index + self.config.risk.cooldown_bars
            self.divergence_bar = None
            self.clear_setup()

    def _classify(self):
        config = self.config.regime
        mode = config.mode if self.variant in FILTERED else RegimeMode.ER_FLIPS
        if mode == RegimeMode.NONE:
            mode = RegimeMode.ER_FLIPS
        checks = []
        if mode in {RegimeMode.ER, RegimeMode.ER_FLIPS, RegimeMode.ADX_ER}:
            checks.append(None if self.er.value is None else self.er.value > config.er_threshold)
        if mode in {RegimeMode.ADX, RegimeMode.ADX_ER}:
            checks.append(None if self.adx.value is None else self.adx.value > config.adx_threshold)
        if mode in {RegimeMode.FLIPS, RegimeMode.ER_FLIPS}:
            checks.append(self.local.flip_count <= config.max_flip_count
                          if self.local.flip_count_ready else None)
        if None in checks:
            return MarketRegime.UNKNOWN
        if all(checks):
            return MarketRegime.TRENDING
        return MarketRegime.TRANSITION if any(checks) else MarketRegime.CHOPPY

    def on_signal_close(self, bar, held=False):
        previous = self.previous
        if previous and bar.end <= previous.end:
            return Decision()
        self.previous = bar
        self.index += 1
        flipped = self.local.update(bar)
        if self.variant == Variant.DUAL_SUPERTREND:
            self.on_higher_close(bar)
        current_rsi = self.rsi.update(bar.close)
        self.er.update(bar.close)
        self.adx.update(bar)
        self.chandelier_atr.update(bar)
        self.highs.append(bar.high)
        if held and self.divergence.update(bar.high, current_rsi):
            self.divergence_bar = self.index
        elif not held:
            self.divergence.bars.clear()
            self.divergence.previous = None

        trend = self.structural_trend
        if trend.direction is None or self.local.direction is None or (
            current_rsi is None and self.variant != Variant.BASELINE
        ):
            return Decision()
        self.regime = self._classify()
        bullish = trend.direction == Direction.BULLISH
        local_bull = self.local.direction == Direction.BULLISH
        previous_trend = self.last_trend
        self.last_trend = bullish
        if not bullish or not previous_trend:
            self.trend_allowed = self.trend_regime_known = False
        if bullish and not self.trend_regime_known and self.regime != MarketRegime.UNKNOWN:
            self.trend_allowed = self.regime == MarketRegime.TRENDING
            self.trend_regime_known = True

        reg = self.config.regime
        filter_enabled = self.variant in FILTERED and reg.mode != RegimeMode.NONE
        degraded = filter_enabled and self.regime != MarketRegime.TRENDING
        regime_allowed = (self.trend_allowed if filter_enabled and reg.timing == RegimeTiming.TREND
                          else not degraded)
        invalidation = self.config.rsi.deep_invalidation if self.deep else (
            self.config.rsi.confirmation_invalidation if self.variant == Variant.CONFIRMATION
            else self.config.rsi.invalidation_threshold
        )
        invalid_rsi = self.variant != Variant.BASELINE and current_rsi < invalidation
        if self.state in {State.ENTRY_READY, State.ENTRY_PENDING}:
            cancel = not bullish or not local_bull or bar.close <= self.local.value or invalid_rsi
            cancel = cancel or (degraded and reg.cancel_setup)
            if not held:
                return Decision(cancel_entry=cancel)
        else:
            cancel = False
        if held:
            return self._management(bar, bullish, local_bull, degraded, cancel)
        if self.state == State.COOLDOWN and self.index <= self.cooldown_until:
            return Decision()
        if not bullish or (
            not self.fast_model and (not local_bull or bar.close <= self.local.value)
        ):
            self.clear_setup()
            self.state = State.IDLE
            return Decision()
        if invalid_rsi or (degraded and reg.cancel_setup):
            self.clear_setup()
            self.state = State.TREND_READY
            return Decision()

        if self.variant == Variant.BASELINE:
            return self._emit(bar) if flipped and local_bull else Decision()
        if self.variant == Variant.CONFIRMATION:
            return self._confirmation(bar, flipped, current_rsi)

        # D2/G 要求观察到快线的真实翻空，慢趋势转空会使旧回调失效。
        if self.fast_model and flipped and not local_bull:
            self.bearish_leg = True
            self.setup = None
        if self.fast_model and not self.bearish_leg:
            self.state = State.TREND_READY
            return Decision()
        rsi = self.config.rsi
        lower, upper, recovery = (
            (rsi.deep_lower, rsi.deep_upper, rsi.deep_recovery) if self.deep
            else (rsi.pullback_lower, rsi.pullback_upper, rsi.recovery_threshold)
        )
        if self.setup is None:
            self.state = State.TREND_READY
            in_range = lower <= current_rsi <= upper
            if self.variant == Variant.DUAL_SUPERTREND:
                in_range = current_rsi <= recovery or self.rsi.crosses_above(recovery)
            if in_range and (not self.fast_model or not local_bull or flipped):
                self.setup = Pullback(bar.end, self.index, bar.low, bar.high, current_rsi)
                self.state = State.PULLBACK
            else:
                if self.fast_model and local_bull:
                    self.clear_setup()
                return Decision()
        setup = self.setup
        setup.observe(bar, current_rsi, self.index)
        if setup.duration > self.config.pullback.max_bars:
            self.clear_setup()
            self.state = State.TREND_READY
            return Decision()
        if flipped and local_bull:
            setup.fast_recovery_bar = self.index
        if self.rsi.crosses_above(recovery) and setup.recovery_bar is None:
            setup.recovery_bar = self.index
        if setup.recovery_bar is None or (self.fast_model and setup.fast_recovery_bar is None):
            trigger = setup.recovery_bar if setup.recovery_bar is not None else setup.fast_recovery_bar
            if trigger is not None and self.index - trigger > self.config.pullback.confirmation_bars:
                self.clear_setup()
                self.state = State.TREND_READY
            return Decision()
        confirmation = self.config.pullback.confirmation_bars
        if self.index - setup.recovery_bar > confirmation or (
            self.fast_model and self.index - setup.fast_recovery_bar > confirmation
        ):
            self.clear_setup()
            self.state = State.TREND_READY
            return Decision()
        needs_breakout = self.config.pullback.require_price_confirmation and not self.fast_model
        if local_bull and current_rsi > recovery and regime_allowed and (
            not needs_breakout or (previous is not None and bar.close > previous.high)
        ):
            return self._emit(bar, setup)
        return Decision()

    def _confirmation(self, bar, flipped, rsi):
        if flipped:
            self.confirmed_flip = self.index
        self.state = State.TREND_READY
        if self.confirmed_flip is None:
            return Decision()
        if self.index - self.confirmed_flip > self.config.pullback.rsi_confirmation_bars:
            self.clear_setup()
            return Decision()
        if rsi > self.config.rsi.confirmation_threshold:
            return self._emit(bar)
        return Decision()

    def _emit(self, bar, setup=None):
        exits = self.config.exit
        atr = self.local.atr
        if exits.initial_stop_mode == StopMode.SUPERTREND:
            stop = self.structural_trend.value
        elif exits.initial_stop_mode == StopMode.STRUCTURE and setup is not None:
            stop = setup.low - exits.stop_atr_buffer * atr
        else:
            stop = bar.close - exits.atr_stop_multiple * atr
        self.clear_setup()  # 每个结构只发出一个入场请求，包括被拒绝的请求。
        distance = bar.close - stop
        if not atr or stop <= 0 or not (
            exits.min_stop_distance_atr * atr <= distance <= exits.max_stop_distance_atr * atr
        ):
            self.state = State.TREND_READY
            return Decision()
        self.state = State.ENTRY_READY
        signal = Entry(
            bar.symbol, bar.end, bar.close, stop, atr, self.er.value or 0,
            self.rsi.change or 0, self.regime,
            setup.start_time if setup else None, setup.low if setup else None,
            setup.high if setup else None, setup.minimum_rsi if setup else None,
            setup.duration if setup else None,
        )
        return Decision(entry=signal)

    def _management(self, bar, bullish, local_bull, degraded, cancel_entry):
        exits = self.config.exit
        if not bullish or (self.variant in MULTI and not self.deep and not local_bull):
            return Decision(exit_reason="supertrend_reversal", cancel_entry=True)
        if degraded and self.config.regime.exit_position:
            return Decision(exit_reason="regime_exit", cancel_entry=True)
        if exits.mode == ExitMode.CHANDELIER:
            if len(self.highs) == self.highs.maxlen:
                stop = max(self.highs) - self.chandelier_atr.atr * exits.chandelier_multiplier
                return Decision(trail=stop, cancel_entry=cancel_entry)
        if exits.mode in {ExitMode.TRAILING, ExitMode.PARTIAL, ExitMode.RSI_DECAY}:
            trailing = self.structural_trend.value
            if self.variant in MULTI and not self.deep:
                trailing = self.local.value
            trim = None
            if exits.mode == ExitMode.RSI_DECAY and self.divergence_bar is not None and (
                self.index - self.divergence_bar <= self.config.pullback.max_bars
                and self.rsi.crosses_below(exits.divergence_rsi_exit)
            ):
                trim = "rsi_divergence"
            return Decision(trail=trailing, trim_reason=trim, cancel_entry=cancel_entry)
        return Decision(cancel_entry=cancel_entry)
