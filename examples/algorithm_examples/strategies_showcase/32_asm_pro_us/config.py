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
    # 各层严格校验类型，禁止将字符串或布尔值隐式转成数值。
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
    max_symbols: int = Field(ge=30, le=150)
    lookback_days: int = Field(ge=20, le=20)
    min_price: float = Field(ge=10)
    min_average_dollar_volume: float = Field(ge=100_000_000)


class RiskLimits(Settings):
    # 比例按净值的小数表示。第一版只允许收紧组合风险上限。
    risk_per_trade: float = Field(gt=0, le=0.003)
    max_position_weight: float = Field(gt=0, le=0.15)
    max_open_positions: int | None = Field(ge=1, le=5)
    max_portfolio_risk: float | None = Field(default=None, gt=0, le=0.015)
    max_daily_loss: float = Field(gt=0, le=0.015)

    @model_validator(mode="after")
    def check_allocation(self):
        if (self.max_open_positions is None) == (self.max_portfolio_risk is None):
            raise ValueError("固定名额和动态组合风险预算必须且只能设置一项")
        return self


class Risk(RiskLimits):
    initial_cash_usd: float = Field(gt=0)

    @property
    def capital(self):
        return self.initial_cash_usd


class TwoStage(Settings):
    """旧配置沿用回踩确认，简化版单独绑定快照和账本。"""

    mode: Literal["pullback", "simple"] = "pullback"
    min_score: float = Field(gt=0, le=100)
    watch_bars: int = Field(ge=1, le=3)


class Spread(Settings):
    """有符号分差为多头分减空头分。两端均为严格不等式。"""

    entry_above: float = Field(gt=0, lt=100)
    exit_below: float = Field(gt=-100, lt=0)
    ranking: Literal["spread", "combined"] = "spread"


class Config(Settings):
    variant: Variant
    data_mode: Literal["offline"]
    timezone: Literal["America/New_York"]
    calendar: Literal["XNYS"]
    timeframes: Timeframes
    weights: Weights
    # 增强版信号筛选和首个可见报价复核共用此正数门槛。
    min_rr: float = Field(gt=0)
    universe: Universe
    risk: Risk
    fee_bps: float = Field(ge=0, lt=10_000)
    allow_overnight: bool
    # 旧版 enhanced 配置始终要求 SPY 多头，缺省时保留这一行为。
    spy_trend_filter: bool = True
    two_stage: TwoStage | None = None
    spread: Spread | None = None

    @model_validator(mode="after")
    def check_variant(self):
        if self.variant == "original" and self.min_rr != 1.2:
            raise ValueError("original 的 min_rr 必须为 1.2")
        if self.variant == "original" and not self.spy_trend_filter:
            raise ValueError("spy_trend_filter 只适用于 enhanced")
        if self.variant == "original" and self.two_stage is not None:
            raise ValueError("two_stage 只适用于 enhanced")
        if self.spread and (self.variant != "enhanced" or self.two_stage):
            raise ValueError("spread 只适用于 enhanced，不能与 two_stage 同时启用")
        if self.risk.max_portfolio_risk is not None and self.variant != "enhanced":
            raise ValueError("动态风险预算仅适用于 enhanced")
        return self

    @property
    def combined(self):
        return self.spread is not None and self.spread.ranking == "combined"

    def fixed_baseline(self):
        """仅用于原五仓历史对照和核对旧账本，不改变当前交易配置。"""
        values = self.model_dump()
        if self.combined:
            values["spread"]["ranking"] = "spread"
        if self.risk.max_portfolio_risk is not None:
            values["risk"].update(max_open_positions=5, max_portfolio_risk=None)
        return Config.model_validate(values)

    def config_hash(self) -> str:
        # 保留原有启用状态的快照和账本哈希。关闭过滤必须生成不同的配置绑定。
        values = self.model_dump()
        if self.risk.max_portfolio_risk is None:
            values["risk"].pop("max_portfolio_risk")
        else:
            values["risk"].pop("max_open_positions")
        if self.spread is None:
            values.pop("spread")
        elif not self.combined:
            values["spread"].pop("ranking")
        if self.two_stage is None:
            values.pop("two_stage")
        elif self.two_stage.mode == "pullback":
            values["two_stage"].pop("mode")
        if self.spy_trend_filter:
            values.pop("spy_trend_filter")
        canonical = json.dumps(
            values, sort_keys=True, separators=(",", ":"),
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
