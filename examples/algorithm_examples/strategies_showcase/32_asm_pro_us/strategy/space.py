"""增强版的可用空间与跳空复核。只计算研究上限，不改变现金、持仓或订单。"""

from dataclasses import dataclass, field
from decimal import Decimal
from math import floor, isfinite

from .indicators import norm


@dataclass(frozen=True)
class Space:
    risk: float
    room: float | None
    rr: float | None
    score: float
    reason: str
    quantity: int
    order_risk: float
    entry_cost: float

    @property
    def passed(self):
        return not self.reason


def net_space(entry, stop, target, fee_bps, *, direction=1, min_rr=1.8,
              quantity=1, order_fee=None):
    """费用函数按 (买卖方向, 单价, 整单股数) 返回整单费用，替换比例费用。"""
    if direction not in (-1, 1) or type(quantity) is not int or quantity <= 0:
        raise ValueError("方向或股数无效")
    if not 0 <= fee_bps < 10000 or not isfinite(min_rr) or min_rr <= 0:
        raise ValueError("成本或 RR 门槛无效")
    if not isfinite(entry) or entry <= 0 or not isfinite(stop):
        raise ValueError("入场或保护价无效")
    if target is not None and not isfinite(target):
        raise ValueError("目标价无效")

    # 按输入的十进制价差计算，避免如 103.60 - 100 的尾差误拒恰好 1.8R。
    def fee(price, side):
        if order_fee is None:
            return Decimal(str(price)) * quantity * Decimal(str(fee_bps)) / 10000
        total = order_fee("buy" if side == 1 else "sell", price, quantity)
        if not isfinite(total) or total < 0:
            raise ValueError("整单费用无效")
        return Decimal(str(total))

    d = direction
    if stop <= 0 or d * (entry - stop) <= 0:
        return Space(0, None, None, 0, "invalid_stop", quantity, 0, 0)
    opening = fee(entry, d)
    price = Decimal(str(entry))
    # 先计算整单金额并用于预算比较，避免每股佣金的循环小数再乘回股数。
    risk = d * (price - Decimal(str(stop))) * quantity + opening + fee(stop, -d)
    amounts = dict(risk=float(risk / quantity), quantity=quantity,
                   order_risk=float(risk), entry_cost=float(price * quantity + opening))
    if target is None:
        return Space(**amounts, room=None, rr=None, score=0, reason="no_target")
    if target <= 0 or d * (target - entry) <= 0:
        return Space(**amounts, room=None, rr=None, score=0, reason="target_not_beyond_entry")
    room = d * (Decimal(str(target)) - price) * quantity - opening - fee(target, -d)
    rr = float(room / risk)
    return Space(**amounts, room=float(room / quantity), rr=rr, score=norm(rr, 0.9, 3.5),
                 reason="" if rr >= min_rr else "rr_below_min")


@dataclass(frozen=True)
class Review:
    price: float
    space: Space
    shares: int
    reason: str


@dataclass(frozen=True)
class Levels:
    """信号收盘时冻结的三个价位，复核不移动保护价和目标。"""

    entry: float
    stop: float
    target: float
    direction: int = field(default=1, kw_only=True)

    def __post_init__(self):
        if type(self.direction) is not int or self.direction not in (-1, 1):
            raise ValueError("交易方向无效")

    def review(self, config, equity, cash, *, quote=None, lot=1, order_fee=None,
               cap=None, risk_budget=None):
        """以同一预算重算首个可见报价下的股数。外部已冻结的更小上限可通过 cap 传入。"""
        if (type(lot) is not int or lot < 1 or not isfinite(equity) or not isfinite(cash)
                or (cap is not None and (type(cap) is not int or cap < 0))):
            raise ValueError("预算、交易单位或数量上限无效")
        risk = config.risk
        budget = Decimal(str(equity)) * Decimal(str(risk.risk_per_trade))
        if risk_budget is not None:
            if not isfinite(risk_budget) or risk_budget < 0:
                raise ValueError("剩余组合风险预算无效")
            budget = min(budget, Decimal(str(risk_budget)))
        value_cap = Decimal(str(equity)) * Decimal(str(risk.max_position_weight))
        available = Decimal(str(cash))

        def check(price, limit):
            # 不含费用的上界只负责缩小整单费用搜索范围。
            actual = net_space(price, self.stop, self.target,
                               config.fee_bps if order_fee is None else 0, min_rr=config.min_rr,
                               direction=self.direction)
            if not actual.passed:
                return Review(price, actual, 0, actual.reason)
            upper = min(value_cap / Decimal(str(price)), available / Decimal(str(actual.entry_cost)),
                        budget / Decimal(str(actual.risk)))
            if limit is not None:
                upper = min(upper, limit)
            shares = max(0, floor(upper / lot) * lot)
            # 统一按最终股数给出整单金额。最低佣金替代比例费，超出预算逐手减量。
            while shares:
                actual = net_space(price, self.stop, self.target, config.fee_bps,
                                   min_rr=config.min_rr, quantity=shares, order_fee=order_fee,
                                   direction=self.direction)
                if (actual.passed and Decimal(str(actual.order_risk)) <= budget
                        and Decimal(str(actual.entry_cost)) <= available):
                    break
                shares -= lot
            return Review(price, actual, shares, "" if shares else actual.reason or "no_capacity")

        initial = check(self.entry, cap)
        if quote is None or not initial.shares:
            return initial
        return check(quote, initial.shares)
