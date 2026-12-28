"""尾盘多仓目标与隔夜保护。成交和费用仍由原执行器处理。"""

from datetime import timedelta
from math import floor, fsum, isfinite

from ..market import MINUTE


def hourly_support(session, end, cutoff, minute_at):
    """使用从正盘开盘锚定的完整一小时，缺线、冲突和迟到都不更新。"""
    if not session.open < end <= session.close or (end - session.open) % (60 * MINUTE):
        return None
    lows = []
    for i in range(60):
        stamp = end - i * MINUTE
        bar = minute_at(stamp)
        if (not bar or bar.start != stamp - MINUTE or bar.end != stamp
                or bar.available_at > min(cutoff, stamp + timedelta(seconds=10))):
            return None
        lows.append(bar.low)
    return min(lows)


def uses_hourly(mode, position, session, row):
    """两种小时保护的切入时机不同。美股按整股分三批，零股数或部分成交不切换。"""
    if not position.first_at:
        return False
    if mode == "hourly":
        return position.opened < session.open and row["close"] > position.average
    tranche = position.original // 3
    return mode == "runner" and 0 < tranche <= min(position.tp1_sold, position.tp2_sold)


def long_trail(config, position, session, row):
    """无有效小时支撑时沿用保护价，执行器同步保留保本和分差反转保护。"""
    limits = getattr(config, "overnight_limits", None)
    if limits and uses_hourly(limits.trail, position, session, row):
        support = row.get("hourly_support")
        return support if support is not None else position.stop
    return row["trail_long"]


def retained(book, single, portfolio):
    """在已知价格下先限单股，再同比缩减组合。整股向下取整，绝不增仓。"""
    capital = max(0, min(book.equity, book.config.risk.capital))
    keep = {}
    for symbol, p in book.positions.items():
        # 已有退出和等待券商终态的订单优先，不得覆盖或重复挂单。
        if p.direction != 1 or symbol in book.working or symbol in getattr(book, "deferred", {}):
            continue
        if not isfinite(p.mark) or p.mark <= 0:
            raise ValueError("隔夜限仓需要有效的多仓估值")
        keep[symbol] = min(p.shares, floor(capital * single / p.mark)) if single is not None else p.shares
    if portfolio is not None:
        value = fsum(book.positions[s].mark * n for s, n in keep.items())
        if value > capital * portfolio:
            keep = {s: floor(n * (capital * portfolio / value)) for s, n in keep.items()}
    return keep


def reduce_positions(book, at, single, portfolio, *, resize=None):
    orders = []
    keep = retained(book, single, portfolio)
    if resize is not None:
        # 额外风控只能缩小固定目标。在产生第一笔减仓意图前校验整批。
        adjusted = resize(keep.copy())
        if adjusted.keys() != keep.keys() or any(
                type(n) is not int or not 0 <= n <= keep[s] for s, n in adjusted.items()):
            raise ValueError("隔夜调整不能增仓、修改标的或使用非整股")
        keep = adjusted
    for symbol, target in keep.items():
        shares = book.positions[symbol].shares
        if shares > target:
            order = book.exit(symbol, at, "overnight_reduce", shares - target)
            if order:
                orders.append(order)
    return orders


def apply_limits(book, at, session, *, resize=None):
    limits = getattr(book.config, "overnight_limits", None)
    cutoff = session.close - 15 * MINUTE
    if not limits or not cutoff <= at < cutoff + MINUTE:
        return
    for order in list(book.working.values()):
        if order.opening and order.direction == 1:
            book.cancel(order, at, "overnight_cutoff", "expired")
    orders = reduce_positions(book, at, limits.single, limits.portfolio, resize=resize)
    book.record(at, "overnight_review", reductions={o.symbol: o.quantity for o in orders},
                stale=sorted(book.stale), working=sorted(book.working))
