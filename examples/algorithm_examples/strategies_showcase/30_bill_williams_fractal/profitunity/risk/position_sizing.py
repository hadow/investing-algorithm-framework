"""离线回放资金检查与模拟组合整股仓位计算。"""

from decimal import Decimal


def can_fund(cash, position, side, price, quantity, commission):
    if price <= 0:
        return False
    equity = cash
    held = 0
    if position is not None:
        held = position.units * quantity
        equity += position.side * held * price
        if position.side != side:
            # 反手结清旧方向，同时保留旧仓平仓佣金。
            equity -= held * commission
            held = 0
    return held * price + quantity * price + quantity * commission <= equity


def whole_share_entry(price, held, cash, unit_budget, symbol_budget, stop_distance, risk_left):
    """按触发价与保护距离计算可买整股，同时返回限制最低一股的原因。"""
    price, held, cash, unit_budget, symbol_budget, stop_distance, risk_left = (
        Decimal(str(value)) for value in (price, held, cash, unit_budget, symbol_budget,
                                          stop_distance, risk_left)
    )
    # 已有仓位按这次买单触发价估算。组合剩余风险除以每股止损距离。
    shares, reason = min(
        (cash / price, "insufficient_entry_cash"),
        (unit_budget / price, "entry_unit_budget_below_one_share"),
        ((symbol_budget - held * price) / price, "symbol_allocation_limit"),
        (risk_left / stop_distance, "portfolio_risk_limit"),
        key=lambda limit: limit[0],
    )
    return (int(shares), None) if shares >= 1 else (0, reason)
