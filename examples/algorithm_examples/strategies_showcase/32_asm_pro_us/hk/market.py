"""港股交易参数和港币计价。美股配置、路径和交易授权均不作为后备。"""

from datetime import date, timedelta
from decimal import Decimal, ROUND_CEILING
from hashlib import sha256
import json
import re
from typing import Literal

from pydantic import Field, model_validator

from ...market_data import HK, exchange_sessions
from ..config import BaseSpread, RiskLimits, Settings, Weights, _unique_keys
from ..paths import ROOT


DIRECTORY = ROOT / "resources" / "hk-paper"
DEFAULT_CONFIG = ROOT / "configs" / "hk.json"


def security(symbol):
    if not isinstance(symbol, str) or not re.fullmatch(r"[1-9][0-9]{0,4}\.HK", symbol):
        raise ValueError("港股须用不带前导零的长桥代码，例如 700.HK")
    return symbol


class HKUniverse(Settings):
    benchmark: Literal["2800.HK"]
    comparison: Literal[None] = None
    symbols: list[str] = Field(min_length=1, max_length=150)
    max_symbols: int = Field(ge=1, le=150)
    lookback_days: Literal[20]
    min_price: float = Field(gt=0)
    min_average_dollar_volume: float = Field(gt=0)
    min_atr_pct: float = Field(ge=0, lt=1)
    max_atr_pct: float = Field(gt=0, le=1)

    @model_validator(mode="after")
    def validate_symbols(self):
        if self.min_atr_pct >= self.max_atr_pct:
            raise ValueError("港股日波幅区间无效")
        codes = {security(s) for s in self.symbols}
        if self.benchmark in codes or len(codes) != len(self.symbols):
            raise ValueError("基准不可交易，港股名单不得重复")
        return self


class HKRisk(RiskLimits):
    initial_cash_hkd: float = Field(gt=0)
    max_open_positions: None
    max_portfolio_risk: float = Field(gt=0, le=0.015)

    @property
    def capital(self):
        return self.initial_cash_hkd


class HKConfig(Settings):
    calendar: Literal["XHKG"]
    timezone: Literal["Asia/Hong_Kong"]
    currency: Literal["HKD"]
    variant: Literal["enhanced"]
    universe: HKUniverse
    weights: Weights
    spread: BaseSpread
    min_rr: float = Field(gt=0)
    benchmark_trend_filter: bool
    fee_bps: float = Field(gt=10, lt=10000)
    allow_overnight: Literal[True]
    risk: HKRisk
    two_stage: None = None

    @property
    def combined(self):
        return self.spread.ranking == "combined"

    @property
    def spy_trend_filter(self):
        return self.benchmark_trend_filter

    def config_hash(self):
        return sha256(json.dumps(self.model_dump(), sort_keys=True).encode()).hexdigest()

    def order_fee(self, side, price, shares):
        # 单边综合估算内已含 10 个基点印花税，只补整元向上取整的差额。
        value = Decimal(str(price)) * shares
        duty = value / 1000
        return float(value * (Decimal(str(self.fee_bps)) - 10) / 10000
                     + duty.to_integral_value(rounding=ROUND_CEILING))


def load(path=DEFAULT_CONFIG):
    return HKConfig.model_validate(json.loads(path.read_text(encoding="utf-8-sig"),
                                              object_pairs_hook=_unique_keys))


def calendar(day):
    sessions = exchange_sessions(day - timedelta(days=200), day, HK)
    if day not in sessions:
        raise ValueError("指定日期不是 XHKG 交易日")
    return dict(list(sessions.items())[-113:])


def tick(price, day):
    """港交所普通股价差表 01，含 2025、2026 两阶段变更，不用于 ETF 下单。"""
    if not 0.01 <= price <= 9995:
        raise ValueError("报价超出港股价差表")
    first = day >= date(2025, 8, 4)
    second = day >= date(2026, 8, 3)
    bands = ((0.25, 0.001), (0.5, 0.005), (10, 0.005 if second else 0.01),
             (20, 0.01 if first else 0.02), (50, 0.02 if first else 0.05),
             (100, 0.05), (200, 0.1), (500, 0.2), (1000, 0.5),
             (2000, 1.0), (5000, 2.0), (9995, 5.0))
    return next(step for upper, step in bands if price <= upper)


def check_price(price, day):
    if Decimal(str(price)) % Decimal(str(tick(price, day))):
        raise ValueError("港股盘口价格不在有效价位")
    return price
