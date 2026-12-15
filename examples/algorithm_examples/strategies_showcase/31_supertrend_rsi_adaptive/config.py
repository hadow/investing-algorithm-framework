"""配置、取值范围和实验复现。"""

from dataclasses import asdict, dataclass, field, fields
from enum import StrEnum
from math import isfinite
from pathlib import Path
import re
from typing import get_type_hints
from zoneinfo import ZoneInfo


class Variant(StrEnum):
    BASELINE = "baseline"
    CONFIRMATION = "confirmation"
    PULLBACK = "pullback"
    MULTI_TIMEFRAME = "multi_timeframe"
    REGIME = "regime"
    MULTI_TIMEFRAME_REGIME = "multi_timeframe_regime"
    DUAL_SUPERTREND = "dual_supertrend"


class RegimeMode(StrEnum):
    NONE = "none"
    ADX = "adx"
    ER = "efficiency_ratio"
    FLIPS = "supertrend_flip_count"
    ER_FLIPS = "er_and_flip_count"
    ADX_ER = "adx_and_er"


class RegimeTiming(StrEnum):
    ENTRY = "entry"
    TREND = "trend"


class StopMode(StrEnum):
    STRUCTURE = "structure"
    ATR = "atr"
    SUPERTREND = "supertrend"


class ExitMode(StrEnum):
    TRAILING = "supertrend_trailing"
    FIXED_R = "fixed_r"
    PARTIAL = "partial"
    CHANDELIER = "chandelier"
    RSI_DECAY = "rsi_momentum_decay"


class FillMode(StrEnum):
    OPEN = "next_bar_open"
    SPREAD_PROXY = "spread_proxy"


def minutes(label):
    match = re.fullmatch(r"([1-9]\d*)([mMhHdD])", label)
    if not match:
        raise ValueError(f"Invalid timeframe {label!r}")
    amount, unit = match.groups()
    return int(amount) * {"m": 1, "h": 60, "d": 1440}[unit.lower()]


@dataclass(frozen=True)
class Strategy:
    name: str = "ST_RSI_Adaptive_Pullback"
    variant: Variant = Variant.PULLBACK
    direction: str = "long_only"
    deep_pullback: bool = False


@dataclass(frozen=True)
class Timeframes:
    trend: str = "60m"
    signal: str = "5m"
    execution: str = "1m"
    accept_shortened: bool = False


@dataclass(frozen=True)
class Trend:
    atr_period: int = 10
    multiplier: float = 3.0


@dataclass(frozen=True)
class Supertrends:
    htf: Trend = field(default_factory=Trend)
    ltf: Trend = field(default_factory=lambda: Trend(10, 2.5))
    slow: Trend = field(default_factory=lambda: Trend(21, 3.5))
    fast: Trend = field(default_factory=lambda: Trend(10, 2.0))


@dataclass(frozen=True)
class RSISettings:
    period: int = 14
    pullback_lower: float = 40
    pullback_upper: float = 50
    recovery_threshold: float = 50
    invalidation_threshold: float = 35
    deep_lower: float = 30
    deep_upper: float = 45
    deep_recovery: float = 50
    deep_invalidation: float = 25
    confirmation_threshold: float = 55
    confirmation_invalidation: float = 35


@dataclass(frozen=True)
class PullbackSettings:
    max_bars: int = 10
    confirmation_bars: int = 3
    require_price_confirmation: bool = True
    rsi_confirmation_bars: int = 3


@dataclass(frozen=True)
class RegimeSettings:
    mode: RegimeMode = RegimeMode.ER_FLIPS
    timing: RegimeTiming = RegimeTiming.ENTRY
    er_period: int = 20
    er_threshold: float = 0.30
    adx_period: int = 14
    adx_threshold: float = 20
    flip_count_window: int = 20
    max_flip_count: int = 2
    cancel_setup: bool = False
    exit_position: bool = False


@dataclass(frozen=True)
class ExitSettings:
    mode: ExitMode = ExitMode.TRAILING
    initial_stop_mode: StopMode = StopMode.STRUCTURE
    stop_atr_buffer: float = 0.2
    atr_stop_multiple: float = 1.5
    min_stop_distance_atr: float = 0.5
    max_stop_distance_atr: float = 3.0
    target_r: float = 2.0
    partial_fraction: float = 0.50
    chandelier_period: int = 22
    chandelier_multiplier: float = 3.0
    pivot_left: int = 2
    pivot_right: int = 2
    divergence_rsi_exit: float = 50


@dataclass(frozen=True)
class RiskSettings:
    capital: float = 100_000
    risk_per_trade: float = 0.005
    max_position_weight: float = 0.20
    max_open_positions: int = 5
    max_portfolio_heat: float = 0.025
    max_sector_weight: float = 0.40
    max_daily_loss: float = 0.02
    max_consecutive_losses: int = 3
    cooldown_bars: int = 5
    allow_leverage: bool = False
    lot_size: int = 1


@dataclass(frozen=True)
class UniverseSettings:
    dynamic: bool = False
    benchmark: str = "SPY.US"
    min_price: float = 10
    min_average_dollar_volume: float = 50_000_000
    average_volume_period: int = 20
    min_atr_pct: float = 0.015
    max_atr_pct: float = 0.06
    atr_period: int = 14
    relative_strength_period: int = 20
    relative_strength_percentile: float = 0.70
    ema_period: int = 50
    max_symbols: int = 40


@dataclass(frozen=True)
class ExecutionSettings:
    mode: str = "backtest"
    fill_model: FillMode = FillMode.OPEN
    fee_bps: float = 1
    slippage_bps: float = 5
    spread_bps: float = 4
    impact_bps: float = 0
    delay_bars: int = 0
    order_timeout_bars: int = 3
    participation: float = 1.0


@dataclass(frozen=True)
class SessionSettings:
    timezone: str = "America/New_York"
    entry_delay_minutes: int = 15
    stop_entry_before_close_minutes: int = 30
    force_exit_before_close_minutes: int = 5
    allow_overnight: bool = False


@dataclass(frozen=True)
class Config:
    strategy: Strategy = field(default_factory=Strategy)
    timeframes: Timeframes = field(default_factory=Timeframes)
    supertrend: Supertrends = field(default_factory=Supertrends)
    rsi: RSISettings = field(default_factory=RSISettings)
    pullback: PullbackSettings = field(default_factory=PullbackSettings)
    regime: RegimeSettings = field(default_factory=RegimeSettings)
    exit: ExitSettings = field(default_factory=ExitSettings)
    risk: RiskSettings = field(default_factory=RiskSettings)
    universe: UniverseSettings = field(default_factory=UniverseSettings)
    execution: ExecutionSettings = field(default_factory=ExecutionSettings)
    session: SessionSettings = field(default_factory=SessionSettings)

    def validate(self):
        trend, signal, execution = (minutes(getattr(self.timeframes, k))
                                    for k in ("trend", "signal", "execution"))
        if execution > signal or signal > trend or signal % execution or trend % execution:
            raise ValueError("Timeframes must be ordered and divisible by execution timeframe")
        if execution > 60 or trend > 1440 or signal > 1440:
            raise ValueError("Execution must be intraday and trend/signal at most one day")
        if self.strategy.direction != "long_only" or self.execution.mode not in {"backtest", "paper"}:
            raise ValueError("Only long_only and backtest/paper are supported")
        if self.strategy.deep_pullback and self.strategy.variant not in {
            Variant.MULTI_TIMEFRAME, Variant.MULTI_TIMEFRAME_REGIME,
        }:
            raise ValueError("Deep pullback requires a multi-timeframe variant")
        ZoneInfo(self.session.timezone)
        if self.session.timezone not in {"America/New_York", "Asia/Hong_Kong"}:
            raise ValueError("Use America/New_York or Asia/Hong_Kong for regular-hours sessions")
        if self.session.timezone == "Asia/Hong_Kong" and not self.universe.benchmark.endswith(".HK"):
            raise ValueError("Hong Kong sessions require a .HK universe benchmark")
        for settings in (self.rsi, self.regime, self.exit, self.risk, self.universe,
                         self.execution, self.session, self.pullback, *(
                             getattr(self.supertrend, k) for k in ("htf", "ltf", "slow", "fast")
                         )):
            for entry in fields(settings):
                value = getattr(settings, entry.name)
                if type(value) in (int, float) and (not isfinite(value) or value < 0):
                    raise ValueError(f"{entry.name} must be finite and nonnegative")
                if (entry.name.endswith("period") or entry.name in {
                    "multiplier", "lot_size", "max_open_positions", "max_symbols", "max_bars",
                    "flip_count_window", "order_timeout_bars", "capital", "target_r",
                    "atr_stop_multiple", "chandelier_multiplier", "pivot_left", "pivot_right",
                    "min_stop_distance_atr",
                }) and value <= 0:
                    raise ValueError(f"{entry.name} must be positive")
        for prefix in ("", "deep_"):
            lower, upper, recovery, invalidation = (
                getattr(self.rsi, prefix + k) for k in (
                    ("lower", "upper", "recovery", "invalidation") if prefix else
                    ("pullback_lower", "pullback_upper", "recovery_threshold", "invalidation_threshold")
                )
            )
            if not 0 <= invalidation <= lower <= upper <= recovery <= 100:
                raise ValueError("RSI thresholds must be ordered and within [0, 100]")
        if not 0 <= self.rsi.confirmation_invalidation <= self.rsi.confirmation_threshold <= 100:
            raise ValueError("Invalid RSI confirmation thresholds")
        if not 0 <= self.exit.divergence_rsi_exit <= 100 or self.regime.adx_threshold > 100:
            raise ValueError("RSI/ADX threshold exceeds 100")
        for value in (
            self.risk.risk_per_trade, self.risk.max_position_weight, self.risk.max_sector_weight,
            self.risk.max_portfolio_heat, self.risk.max_daily_loss, self.execution.participation,
        ):
            if not 0 < value <= 1:
                raise ValueError("Risk and participation fractions must be in (0, 1]")
        if not 0 < self.exit.partial_fraction < 1:
            raise ValueError("Partial fraction must be in (0, 1)")
        if self.exit.min_stop_distance_atr > self.exit.max_stop_distance_atr:
            raise ValueError("Stop ATR bounds are reversed")
        if not 0 <= self.regime.er_threshold <= 1 or self.regime.max_flip_count > self.regime.flip_count_window:
            raise ValueError("Invalid ER or flip-count threshold")
        if not 0 <= self.universe.relative_strength_percentile <= 1:
            raise ValueError("Relative strength threshold must be in [0, 1]")
        if not 0 <= self.universe.min_atr_pct <= self.universe.max_atr_pct <= 1:
            raise ValueError("Invalid universe ATR percentage bounds")
        if self.execution.fee_bps >= 10_000 or (
            self.execution.slippage_bps + self.execution.spread_bps / 2 + self.execution.impact_bps
            >= 10_000
        ):
            raise ValueError("Order costs must be less than 100%")
        if self.session.force_exit_before_close_minutes > self.session.stop_entry_before_close_minutes:
            raise ValueError("Force exit cannot precede the end of the entry window")
        return self

    def to_dict(self):
        return _serialize(asdict(self))


def _serialize(value):
    if isinstance(value, dict):
        return {key: _serialize(item) for key, item in value.items()}
    return value.value if isinstance(value, StrEnum) else value


def _parse(kind, values, prefix=""):
    if not isinstance(values, dict):
        raise ValueError(f"{prefix or 'config'} must be a mapping")
    hints = get_type_hints(kind)
    unknown = values.keys() - hints.keys()
    if unknown:
        raise ValueError(f"Unknown config setting(s): {prefix}{', '.join(sorted(unknown))}")
    converted = {}
    for key, value in values.items():
        expected = hints[key]
        name = f"{prefix}{key}"
        if hasattr(expected, "__dataclass_fields__"):
            value = _parse(expected, value, name + ".")
        elif issubclass(expected, StrEnum):
            value = expected(value)
        elif expected is float and type(value) in (float, int):
            value = float(value)
        elif type(value) is not expected:
            raise ValueError(f"{name} requires {expected.__name__}")
        converted[key] = value
    return kind(**converted)


def load_config(path):
    import yaml

    with Path(path).open(encoding="utf-8") as file:
        return _parse(Config, yaml.safe_load(file)).validate()
