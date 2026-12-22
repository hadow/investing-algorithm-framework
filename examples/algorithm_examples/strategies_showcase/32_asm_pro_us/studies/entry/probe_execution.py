"""仅用于离线对照的半仓试入。沿用一笔订单的累计成交和保护，不触及券商。"""

from collections import Counter
from math import isfinite

from .entry_timing import Trial
from ...engine.execution import Execution
from ...market import MINUTE
from ...strategy.space import Levels, net_space


def bucket_end(at):
    return at + (-at.minute % 15) * MINUTE


class ProbeExecution(Execution):
    """同一计划只允许一次试入和一次补足，期间冻结原计划的剩余资金。"""

    def __init__(self, book, slip):
        super().__init__(book, slippage_bps=slip)
        self.confirmed = {}
        self.stats = Counter()

    def confirm(self, end, at, rows):
        if end != bucket_end(end) or not end <= at < end + MINUTE:
            raise ValueError("确认时钟越界")
        for order in list(self.book.working.values()):
            if order.side != "buy" or not order.filled or end < bucket_end(order.signal_at):
                continue
            row = rows.get(order.symbol)
            if (end != bucket_end(order.signal_at) or not row or not row["candidate"]
                    or row["end"] != end or order.symbol in self.sold):
                self.book.cancel(order, at, "unconfirmed")
                self.stats["unconfirmed"] += 1
                continue
            if order.id in self.confirmed:
                continue
            levels = Levels(row["close"], row["stop_long"], row["target_long"])
            self.confirmed[order.id] = (at, levels)
            self.stats["confirmed"] += 1

    def _buy(self, order, at, quote):
        if order.signal_at == bucket_end(order.signal_at):
            return super()._buy(order, at, quote)
        book, symbol = self.book, order.symbol
        price = quote * (1 + self.slip)
        if order.filled:
            confirmation = self.confirmed.get(order.id)
            if not confirmation:
                return
            decision, official = confirmation
            if at < decision or at >= bucket_end(order.signal_at) + 2 * MINUTE:
                raise ValueError("补足报价不在确认后的成交窗口内")
            del self.confirmed[order.id]
            # 补足价同时满足正式信号与原保护计划，不能通过抬高目标救回失效的入场。
            p = book.positions[symbol]
            if (p.first_at or p.shares != order.filled or symbol in self.sold
                    or not net_space(price, official.stop, official.target, book.config.fee_bps,
                                     min_rr=book.config.min_rr).passed):
                book.cancel(order, at, "confirmation_price")
                return
        if not isfinite(price) or not order.levels.stop < price < order.levels.target:
            book.cancel(order, at, "invalid_price")
            return
        # 框架用累计均价和本次报价的较高者复核整单，预算只减不增。
        order.equity = min(order.equity, book.equity, book.config.risk.initial_cash_usd)
        if not self._review(order, at, price):
            return
        if not order.filled:
            count = order.quantity // (2 * book.lot) * book.lot
            if not count:
                book.cancel(order, at, "too_small")
                return
            order.first_quote = at
            self.stats["probes"] += 1
        else:
            count = order.remaining
            self.stats["added"] += 1
        self._fill(order, at, count, price)
        p = book.positions[symbol]
        p.mark = quote
        book.guard(at)
        if self._size_after_fill(order, p) != order.filled:
            raise ValueError("累计成交超过单笔风险或市值上限")

    def expire(self, at):
        # 只看确认后的第一份报价。缺失时也不能跨桶延续。
        for order in list(self.book.working.values()):
            if order.id in self.confirmed:
                self.book.cancel(order, at, "missing_confirmation_quote")
        self.confirmed.clear()

    def open_minute(self, at, quotes):
        super().open_minute(at, quotes)
        self.expire(at)


class CappedTrial(Trial):
    def budget(self):
        return min(self.book.equity, self.book.config.risk.initial_cash_usd)


class ProbeTrial(CappedTrial):
    source = "preview"

    def __init__(self, config, slip):
        super().__init__(config, slip)
        self.execution = ProbeExecution(self.book, slip)

    def decide(self, at, rows, session, formal):
        super().decide(at, rows, session, formal)
        if formal:
            self.execution.confirm(at, at, rows)

    def report(self):
        return dict(super().report(), probe=dict(self.execution.stats))


def trials(config, slip):
    return dict(close=CappedTrial(config, slip), preview=CappedTrial(config, slip),
                probe=ProbeTrial(config, slip))
