"""分形、挂单信号和持仓保护的共享状态。"""

from dataclasses import dataclass

import pandas as pd


@dataclass
class Fractal:
    price: float
    trigger: float
    bar: int
    time: pd.Timestamp
    broken: bool = False


@dataclass(frozen=True)
class EntrySignal:
    price: float
    stamp: pd.Timestamp
    reason: str = "breakout"

    @property
    def setup_id(self):
        return None if self.reason == "breakout" else f"{self.reason}:{self.stamp.isoformat()}"


@dataclass(frozen=True)
class Protection:
    price: float
    reason: str = "protective_stop"


@dataclass
class Position:
    side: int
    units: int = 0
    entry_value: float = 0.0
    entry_fees: float = 0.0
    stop: Protection | None = None
