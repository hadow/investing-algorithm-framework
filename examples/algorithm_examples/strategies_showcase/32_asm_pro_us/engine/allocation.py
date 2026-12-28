"""新开仓的同批资金分配。只读决策时的候选、持仓与已冻结预算。"""

from dataclasses import dataclass, replace
from decimal import Decimal
from math import ceil, floor, fsum, isfinite


@dataclass(frozen=True)
class Plan:
    target: int
    minimum: int
    shares: int


def plan_batch(book, candidates, at, equity):
    rule = getattr(book.config.risk, "allocation", None)
    if not rule or not candidates or book.locked or book.stale:
        return {}
    capital = min(equity, book.equity, book.config.risk.capital)
    if capital <= 0:
        return {}
    plans, demand = {}, []
    occupied = book.occupied
    for candidate in candidates:
        symbol, levels = candidate.symbol, candidate.levels
        if candidate.end > at or candidate.end != candidates[0].end or symbol in plans:
            raise ValueError("资金分配要求同一已闭合批次，标的不可重复")
        if (symbol in occupied or (symbol, candidate.end) in book.entries
                or (levels.direction < 0 and not book.config.allow_short)):
            continue
        lot = book.lot_for(symbol)
        if not isfinite(levels.entry) or levels.entry <= 0:
            raise ValueError("资金分配要求有效的入场价")
        units = Decimal(str(capital)) / Decimal(str(levels.entry)) / lot
        cap = floor(units * Decimal(str(rule.target_weight))) * lot
        # 单独核算自然需求，不能把剩余现金造成的缩量误认为正常的小仓位。
        review = levels.review(book.config, capital, capital, order_fee=book.order_fee,
                               lot=lot, cap=cap)
        if not review.shares:
            plans[symbol] = Plan(0, 0, 0)
            continue
        minimum = max(lot, ceil(units * Decimal(str(rule.min_weight))) * lot)
        # 宽止损导致的自然小仓只允许按原风险上限下单，绝不为凑门槛加仓。
        minimum = min(minimum, review.shares)
        plans[symbol] = Plan(review.shares, minimum, review.shares)
        demand.append((symbol, lot, review.space))
    if rule.method == "ranked":
        return plans

    state = book.portfolio()
    # 单独也达不到最低规模的候选不占名额，避免一只高价股阻塞整个批次。
    viable = []
    for symbol, lot, space in demand:
        plan = plans[symbol]
        if (space.entry_cost * plan.minimum > state["entry_cash"] * plan.target
                or space.order_risk * plan.minimum > state["remaining_risk"] * plan.target):
            plans[symbol] = replace(plan, shares=0)
        else:
            viable.append((symbol, lot, space))
    demand = viable
    # 只在已排序的可行前缀内按相同比例缩量，现金和计划风险取更紧的一侧。
    # 无法同时满足下限时依次移除末位，不按随后报价好坏重排或重分配。
    while demand:
        scale = min(1.0, state["entry_cash"] / fsum(s.entry_cost for _, _, s in demand),
                    state["remaining_risk"] / fsum(s.order_risk for _, _, s in demand))
        amounts = {symbol: floor(plans[symbol].target * scale / lot) * lot
                   for symbol, lot, _ in demand}
        if all(n >= plans[s].minimum for s, n in amounts.items()):
            for symbol, shares in amounts.items():
                plans[symbol] = replace(plans[symbol], shares=shares)
            break
        symbol, _, _ = demand.pop()
        plans[symbol] = replace(plans[symbol], shares=0)
    return plans
