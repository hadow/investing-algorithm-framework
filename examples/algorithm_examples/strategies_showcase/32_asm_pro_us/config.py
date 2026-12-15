"""ASM Pro 美股组合的版本、参数类型和离线配置读取。"""

from hashlib import sha256
import json
from math import fsum, isclose
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


STRATEGY_VERSION = "1.0.0"
Variant = Literal["original", "enhanced"]
Weight = Annotated[float, Field(gt=0, le=1)]


class Settings(BaseModel):
    # 所有层级都要求显式填写，禁止将字符串或布尔值隐式转成数值。
    model_config = ConfigDict(
        strict=True, extra="forbid", frozen=True, allow_inf_nan=False,
        hide_input_in_errors=True,
    )


class Timeframes(Settings):
    # 第一版主实验固定为正盘分钟执行、15 分钟决策和 4 小时趋势。
    execution: Literal["1m"]
    signal: Literal["15m"]
    trend: Literal["240m"]
    selection: Literal["1d"]


class Weights(Settings):
    trend: Weight
    momentum: Weight
    structure: Weight
    participation: Weight
    rr: Weight

    @model_validator(mode="after")
    def check_sum(self):
        total = fsum(self.model_dump().values())
        if not isclose(total, 1.0, rel_tol=0, abs_tol=1e-12):
            raise ValueError("五项权重之和必须为 1")
        return self


class Universe(Settings):
    benchmark: Literal["SPY.US"]
    comparison: Literal["QQQ.US"]
    max_symbols: int = Field(ge=30, le=50)
    lookback_days: int = Field(ge=20, le=20)
    min_price: float = Field(ge=10)
    min_average_dollar_volume: float = Field(ge=100_000_000)


class Risk(Settings):
    # 比例按净值的小数表示。第一版只允许收紧组合风险上限。
    initial_cash_usd: float = Field(gt=0)
    risk_per_trade: float = Field(gt=0, le=0.003)
    max_position_weight: float = Field(gt=0, le=0.15)
    max_open_positions: int = Field(ge=1, le=5)
    max_daily_loss: float = Field(gt=0, le=0.015)


class Config(Settings):
    variant: Variant
    data_mode: Literal["offline"]
    timezone: Literal["America/New_York"]
    calendar: Literal["XNYS"]
    timeframes: Timeframes
    weights: Weights
    min_rr: float
    universe: Universe
    risk: Risk
    fee_bps: float = Field(ge=0, lt=10_000)
    allow_overnight: bool

    @model_validator(mode="after")
    def check_variant(self):
        required = 1.2 if self.variant == "original" else 1.8
        if self.min_rr != required:
            raise ValueError(f"{self.variant} 的 min_rr 必须为 {required}")
        return self

    def config_hash(self) -> str:
        # 只哈希校验后的有效配置，避免文件路径、缩进和键顺序影响复现。
        canonical = json.dumps(
            self.model_dump(), sort_keys=True, separators=(",", ":"),
            allow_nan=False,
        )
        return sha256(canonical.encode("utf-8")).hexdigest()


def _unique_keys(pairs):
    # JSON 默认保留最后一次赋值，可能无声地覆盖前面的风险限制。
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("配置中存在重复字段")
        result[key] = value
    return result


def load_config(path: str | Path) -> Config:
    with Path(path).open(encoding="utf-8-sig") as stream:
        return Config.model_validate(json.load(stream, object_pairs_hook=_unique_keys))
