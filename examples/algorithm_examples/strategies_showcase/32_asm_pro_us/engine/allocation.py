"""新开仓的同批资金分配。只读决策时的候选、持仓与已冻结预算。"""

from dataclasses import dataclass, replace
from decimal import Decimal
from math import ceil, floor, fsum, isfinite

from ..market import MINUTE
from ..strategy.space import net_space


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
        if rule.strict_minimum and review.shares < minimum:
            # 风控下买不到最低规模就跳过，绝不抬高风险预算凑金额。
            plans[symbol] = Plan(review.shares, minimum, 0)
            continue
        minimum = min(minimum, review.shares)
        plans[symbol] = Plan(review.shares, minimum, review.shares)
        demand.append((symbol, lot, review.space))
    if rule.method in ("ranked", "minimum"):
        return plans

    state = book.portfolio()
    if rule.method == "balanced":
        return distribute(book, candidates, plans, state)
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


def distribute(book, candidates, plans, state):
    """按排名先为可行订单留足下限，再按尚未满足的需求同比分配，最后回收整股舍入余量。"""
    cash, risk = state["entry_cash"], state["remaining_risk"]
    selected = []

    def cost(candidate, quantity):
        p = candidate.levels
        return net_space(p.entry, p.stop, p.target, book.config.fee_bps, direction=p.direction,
                         min_rr=book.config.min_rr, quantity=quantity, order_fee=book.order_fee)

    for candidate in candidates:
        s = candidate.symbol
        plan = plans.get(s)
        if not plan or not plan.shares:
            continue
        low = cost(candidate, plan.minimum)
        if not low.passed or low.entry_cost > cash or low.order_risk > risk:
            plans[s] = replace(plan, shares=0)
            continue
        cash -= low.entry_cost
        risk -= low.order_risk
        selected.append((candidate, low, cost(candidate, plan.target)))
        plans[s] = replace(plan, shares=plan.minimum)

    need_cash = fsum(high.entry_cost - low.entry_cost for _, low, high in selected)
    need_risk = fsum(high.order_risk - low.order_risk for _, low, high in selected)
    fraction = min(1, cash / need_cash if need_cash > 0 else 1,
                   risk / need_risk if need_risk > 0 else 1)
    # 用整单费用复核增量，不能将固定佣金乘以追加股数。
    for residual in (False, True):
        for candidate, low, _ in selected:
            s = candidate.symbol
            plan = plans[s]
            lot = book.lot_for(s)
            lots = (plan.target - plan.shares) // lot
            if not residual:
                lots = floor(lots * fraction)
            if not lots:
                continue
            before = cost(candidate, plan.shares) if residual else low
            # 剩余预算可容纳的最大整手增量。
            left, right = 0, lots
            while left < right:
                mid = (left + right + 1) // 2
                after = cost(candidate, plan.shares + mid * lot)
                if (after.passed and after.entry_cost - before.entry_cost <= cash
                        and after.order_risk - before.order_risk <= risk):
                    left = mid
                else:
                    right = mid - 1
            if left:
                qty = plan.shares + left * lot
                after = cost(candidate, qty)
                cash -= after.entry_cost - before.entry_cost
                risk -= after.order_risk - before.order_risk
                plans[s] = replace(plan, shares=qty)
    return plans


def review_pending(book, at, rejected, equity):
    """一批至多申请撤一笔老买单，只有确认后才释放预算，本批不追单。"""
    rule = getattr(book.config.risk, "allocation", None)
    if not rule or not rule.review_minutes or not rejected or book.locked or book.stale:
        return
    state = book.portfolio()
    capital = min(equity, book.equity, book.config.risk.capital)
    pending = sorted(book.working.values(), key=lambda o: o.signal_at)
    for order in pending:
        if (not order.opening or order.side != "buy" or order.filled
                or at - order.signal_at < rule.review_minutes * MINUTE):
            continue
        remote = getattr(book, "remote", {}).get(order.id, {})
        if remote.get("cancel") or remote.get("uncertain") or remote.get("cancel_sent"):
            continue
        for candidate, plan in rejected:
            if not plan or plan.target < plan.minimum or not plan.minimum:
                continue
            levels = candidate.levels
            minimum = net_space(levels.entry, levels.stop, levels.target, book.config.fee_bps,
                                direction=levels.direction, min_rr=book.config.min_rr,
                                quantity=plan.minimum, order_fee=book.order_fee)
            if (minimum.passed and levels.direction == 1
                    and state["entry_cash"] < minimum.entry_cost <= state["entry_cash"] + order.cash
                    and minimum.order_risk <= min(state["remaining_risk"],
                                                  capital * book.config.risk.risk_per_trade)):
                book.record(at, "cash_timeout", order, blocked_symbol=candidate.symbol,
                            age_minutes=(at - order.signal_at) / MINUTE)
                book.cancel(order, at, "cash_timeout", "timeout")
                return
