"""ASM Pro 美股组合的版本、参数类型和离线配置读取。"""

from hashlib import sha256
import json
from math import fsum, isclose
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator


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
    max_symbols: int = Field(ge=30, le=300)
    ranking: Literal["turnover", "quality"] = "turnover"
    lookback_days: int = Field(ge=20, le=20)
    min_price: float = Field(ge=10)
    min_average_dollar_volume: float = Field(ge=100_000_000)


class RiskLimits(Settings):
    # 比例按净值的小数表示。第一版只允许收紧组合风险上限。
    risk_per_trade: float = Field(gt=0, le=0.004)
    max_position_weight: float = Field(gt=0, le=0.15)
    max_open_positions: int | None = Field(ge=1, le=5)
    max_portfolio_risk: float | None = Field(default=None, gt=0, le=0.015)
    max_daily_loss: float = Field(gt=0, le=0.015)

    @model_validator(mode="after")
    def check_allocation(self):
        if (self.max_open_positions is None) == (self.max_portfolio_risk is None):
            raise ValueError("固定名额和动态组合风险预算必须且只能设置一项")
        return self


class Allocation(Settings):
    """美股新开仓预算。软目标只能收紧原有单股上限。"""
    method: Literal["ranked", "proportional", "minimum", "balanced", "strict_proportional"]
    target_weight: float = Field(gt=0, le=0.15)
    min_weight: float = Field(ge=0, le=0.15)
    review_minutes: int | None = Field(default=None, ge=1, le=390)

    @property
    def strict_minimum(self):
        return self.method in ("minimum", "balanced", "strict_proportional")

    @model_serializer(mode="wrap")
    def serialize_allocation(self, handler):
        # 不改变旧分配方案的快照和账本绑定。
        values = handler(self)
        if self.review_minutes is None:
            values.pop("review_minutes", None)
        return values


class Risk(RiskLimits):
    initial_cash_usd: float = Field(gt=0)
    allocation: Allocation | None = None

    @model_serializer(mode="wrap")
    def serialize_risk(self, handler):
        # 未启用时保持旧配置、研究快照和账本的序列化结果完全一致。
        values = handler(self)
        if self.allocation is None:
            values.pop("allocation", None)
        return values

    @model_validator(mode="after")
    def check_weights(self):
        plan = self.allocation
        if plan and (self.max_portfolio_risk is None
                     or not plan.min_weight <= plan.target_weight <= self.max_position_weight):
            raise ValueError("分配方案要求动态风险预算，且最小权重 ≤ 目标权重 ≤ 单股上限")
        return self

    @property
    def capital(self):
        return self.initial_cash_usd


class TwoStage(Settings):
    """旧配置沿用回踩确认，简化版单独绑定快照和账本。"""

    mode: Literal["pullback", "simple"] = "pullback"
    min_score: float = Field(gt=0, le=100)
    watch_bars: int = Field(ge=1, le=3)


class OvernightLimits(Settings):
    """美股隔夜多仓限额和首次止盈后的保护周期。"""

    single: Weight
    portfolio: Weight
    trail: Literal["signal", "hourly", "runner"] = "signal"

    @model_serializer(mode="wrap")
    def serialize_limits(self, handler):
        # 旧快照、诊断和账本均未写出默认周期，只有改变行为时才改变绑定。
        values = handler(self)
        if self.trail == "signal":
            values.pop("trail", None)
        return values


class BaseSpread(Settings):
    """有符号分差为多头分减空头分。两端均为严格不等式。"""

    entry_above: float = Field(gt=0, lt=100)
    exit_below: float = Field(gt=-100, lt=0)
    ranking: Literal["spread", "combined"] = "spread"


class Spread(BaseSpread):
    """美股可额外启用分差和净 RR 等权排序及尾盘限仓。"""

    ranking: Literal["spread", "combined", "quality"] = "spread"
    overnight_limits: OvernightLimits | None = None
    entry_momentum: Literal["original", "rsi65"] = "original"

    @model_serializer(mode="wrap")
    def serialize_spread(self, handler):
        # 旧版配置、盘前快照与隔夜账本保持原绑定。
        values = handler(self)
        if self.entry_momentum == "original":
            values.pop("entry_momentum", None)
        return values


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
    allow_short: bool = False
    # 旧版 enhanced 配置始终要求 SPY 多头，缺省时保留这一行为。
    spy_trend_filter: bool = True
    dual_index_pause: bool = False
    two_stage: TwoStage | None = None
    spread: Spread | None = None

    @model_validator(mode="after")
    def check_variant(self):
        if self.variant == "original" and (
                self.universe.ranking != "turnover" or self.universe.max_symbols > 150):
            raise ValueError("扩容及质量选股仅适用于美股增强版")
        if self.dual_index_pause and self.variant != "enhanced":
            raise ValueError("双指数暂停仅适用于美股增强版")
        if self.allow_short and (self.variant != "enhanced" or self.spread is None):
            raise ValueError("做空仅适用于美股 enhanced 分差模式")
        if self.variant == "original" and self.min_rr != 1.2:
            raise ValueError("original 的 min_rr 必须为 1.2")
        if self.variant == "original" and not self.spy_trend_filter:
            raise ValueError("spy_trend_filter 只适用于 enhanced")
        if self.variant == "original" and self.two_stage is not None:
            raise ValueError("two_stage 只适用于 enhanced")
        if self.spread and (self.variant != "enhanced" or self.two_stage):
            raise ValueError("spread 只适用于 enhanced，不能与 two_stage 同时启用")
        limits = self.overnight_limits
        if limits and (not self.allow_overnight or limits.single > self.risk.max_position_weight
                       or limits.single > limits.portfolio):
            raise ValueError("隔夜限仓要求允许隔夜，且单股上限不得超过日内或组合上限")
        if self.risk.max_portfolio_risk is not None and self.variant != "enhanced":
            raise ValueError("动态风险预算仅适用于 enhanced")
        return self

    @property
    def overnight_limits(self):
        return self.spread.overnight_limits if self.spread else None

    def with_trail(self, trail):
        """仅切换已有隔夜限仓的保护规则，保留其余配置和账户约束。"""
        if not self.overnight_limits:
            raise ValueError("切换隔夜保护周期需要启用隔夜限仓")
        values = self.model_dump()
        values["spread"]["overnight_limits"]["trail"] = trail
        return type(self).model_validate(values)

    @property
    def combined(self):
        return self.spread is not None and self.spread.ranking in ("combined", "quality")

    def legacy_universe(self):
        """仅供还原扩容前的 150 股成交额基线，不更换当日冻结名单。"""
        return self.original_momentum().model_copy(update={"universe": self.universe.model_copy(
            update={"max_symbols": 150, "ranking": "turnover"})})

    def original_momentum(self):
        if not self.spread or self.spread.entry_momentum == "original":
            return self
        return self.model_copy(update={
            "spread": self.spread.model_copy(update={"entry_momentum": "original"}),
        })

    def fixed_baseline(self):
        """仅用于原五仓历史对照和核对旧账本，不改变当前交易配置。"""
        values = self.model_dump()
        if self.combined:
            values["spread"]["ranking"] = "spread"
        if self.spread:
            values["spread"].pop("overnight_limits")
            values["spread"].pop("entry_momentum", None)
        if self.risk.max_portfolio_risk is not None:
            values["risk"].update(max_open_positions=5, max_portfolio_risk=None, allocation=None)
        return Config.model_validate(values)

    def config_hash(self) -> str:
        # 保留原有启用状态的快照和账本哈希。关闭过滤必须生成不同的配置绑定。
        values = self.model_dump()
        if self.universe.ranking == "turnover":
            values["universe"].pop("ranking")
        if self.risk.max_portfolio_risk is None:
            values["risk"].pop("max_portfolio_risk")
        else:
            values["risk"].pop("max_open_positions")
        if self.spread is None:
            values.pop("spread")
        else:
            if not self.combined:
                values["spread"].pop("ranking")
            if not self.overnight_limits:
                values["spread"].pop("overnight_limits")
        if self.two_stage is None:
            values.pop("two_stage")
        elif self.two_stage.mode == "pullback":
            values["two_stage"].pop("mode")
        if self.spy_trend_filter:
            values.pop("spy_trend_filter")
        if not self.allow_short:
            values.pop("allow_short")
        if not self.dual_index_pause:
            values.pop("dual_index_pause")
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
