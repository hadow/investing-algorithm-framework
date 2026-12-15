"""配置 Pine 兼容模式和扩展 Profitunity 模式。"""

from dataclasses import asdict, dataclass
import json
import math
from numbers import Integral


PROFILES = ("pine", "profitunity")


@dataclass(frozen=True)
class Settings:
    tick_size: float
    fractal_len: int = 2
    allow_ties: bool = True
    entry_ticks: int = 1
    max_stored: int = 50
    balance_len: int = 13
    balance_offset: int = 8
    balance_type: str = "rma"
    balance_source: str = "hl2"
    oscillator_source: str = "hl2"
    ao_fast: int = 5
    ao_slow: int = 34
    ac_len: int = 5
    ac_mode: str = "difference"
    ac_use_slope: bool = False
    allow_longs: bool = True
    allow_shorts: bool = True
    qty_per_unit: float = 1.0
    max_units: int = 6
    allow_reverse: bool = False
    use_balance_filter: bool = True
    use_momentum_filter: bool = False
    use_slope_filter: bool = False
    use_accel_filter: bool = False
    bullets_required: int = 5
    use_bullet_exit: bool = True
    trail_stops: bool = True
    atr_len: int = 14
    atr_multiple: float = 2.0
    target_r: float | None = None
    profile: str = "pine"
    balance_pullback_bars: int = 3
    alligator_min_spread_atr: float = 0.10
    close_trail_atr: float | None = None
    momentum_lookback: int = 0

    @property
    def minimum_bars(self):
        minimum = max(2 * self.fractal_len + 1, self.atr_len, self.momentum_lookback + 1,
                      self.balance_len + self.balance_offset,
                      max(self.ao_fast, self.ao_slow) + self.ac_len)
        if self.profile == "profitunity":
            minimum = max(minimum, 21, max(self.ao_fast, self.ao_slow) + 3)
        return minimum

    def __post_init__(self):
        for name in ("allow_ties", "ac_use_slope", "allow_longs", "allow_shorts", "allow_reverse",
                     "use_balance_filter", "use_momentum_filter", "use_slope_filter",
                     "use_accel_filter", "use_bullet_exit", "trail_stops"):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"{name} must be a boolean")
        if self.profile not in PROFILES:
            raise ValueError(f"Unknown strategy profile: {self.profile}")
        width = self.alligator_min_spread_atr
        if isinstance(width, bool) or not isinstance(width, (int, float)) or not math.isfinite(width) or width < 0:
            raise ValueError("alligator_min_spread_atr must be finite and nonnegative")
        ranges = {
            "fractal_len": (1, 20), "entry_ticks": (0, 100), "max_stored": (4, 200),
            "balance_len": (1, 200), "balance_offset": (0, 100), "ao_fast": (1, 100),
            "ao_slow": (2, 300), "ac_len": (1, 100), "max_units": (1, 20),
            "bullets_required": (2, 5), "atr_len": (1, 100), "balance_pullback_bars": (1, 20),
            "momentum_lookback": (0, 299),
        }
        for name, (lo, hi) in ranges.items():
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, Integral) or not lo <= value <= hi:
                raise ValueError(f"{name} must be an integer in [{lo}, {hi}]")
        positive = {"tick_size": self.tick_size, "qty_per_unit": self.qty_per_unit,
                    "atr_multiple": self.atr_multiple}
        if self.target_r is not None:
            positive["target_r"] = self.target_r
        if self.close_trail_atr is not None:
            if not self.trail_stops:
                raise ValueError("close_trail_atr requires trail_stops")
            positive["close_trail_atr"] = self.close_trail_atr
        for name, value in positive.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)) \
                    or not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be positive and finite")
        if self.balance_type not in ("rma", "sma", "ema"):
            raise ValueError("balance_type must be rma, sma or ema")
        if self.ac_mode not in ("difference", "sma"):
            raise ValueError("ac_mode must be difference or sma")
        sources = ("open", "high", "low", "close", "hl2", "hlc3", "ohlc4")
        if self.balance_source not in sources or self.oscillator_source not in sources:
            raise ValueError(f"Unknown OHLC source; expected one of {sources}")


def load_settings(path, tick_size, *, profile=None, allow_shorts=True):
    overrides = json.loads(path.read_text(encoding="utf-8-sig")) if path else {}
    values = {"allow_shorts": allow_shorts, **overrides, "tick_size": tick_size}
    if profile is not None:
        values["profile"] = profile
    return Settings(**values)


def settings_payload(settings):
    values = asdict(settings)
    if settings.close_trail_atr is None:
        values.pop("close_trail_atr")
    if not settings.momentum_lookback:
        values.pop("momentum_lookback")
    if settings.profile == "pine":
        # 旧股票池和长桥账本按配置逐字段比对。兼容模式保留原序列化格式。
        values.pop("profile")
        values.pop("balance_pullback_bars")
        values.pop("alligator_min_spread_atr")
    return values
