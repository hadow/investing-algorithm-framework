"""仅本地撮合。开盘输入只有报价，分钟终值只交给之后的闭合事件。"""

from math import floor, isfinite

from .ledger import Report
from .overnight import apply_limits, long_trail
from ..market import MINUTE
from ..strategy.space import net_space


def score_exit(config, row, direction=1):
    """持仓和待买单使用同一退出规则，分差模式不检查多头绝对分。"""
    spread = row["score_long"] - row["score_short"]
    if config.spread:
        return "spread_exit" if isfinite(spread) and direction * spread < config.spread.exit_below else ""
    if row["score_long"] <= 48:
        return "score"
    return "opposing_score" if spread < -4 else ""


class Execution:
    def __init__(self, ledger, *, delay_minutes=0, slippage_bps=0, participation=None,
                 timeout_minutes=None, split_targets=True):
        if delay_minutes not in (0, 1) or not 0 <= slippage_bps < 10000:
            raise ValueError("成交延迟或滑点无效")
        if participation is not None and not 0 < participation <= 1:
            raise ValueError("成交量参与率必须在 (0, 1] 内")
        if timeout_minutes is not None and (type(timeout_minutes) is not int or timeout_minutes < 1):
            raise ValueError("超时分钟数必须为正整数")
        self.book = ledger
        self.split_targets = split_targets
        self.delay = delay_minutes * MINUTE
        self.slip = slippage_bps / 10000
        self.participation = participation
        self.timeout = timeout_minutes * MINUTE if timeout_minutes else None
        self.used = {}
        self.volume = {}
        self.sold = set()

    def _capacity(self, symbol, wanted):
        if self.participation is None:
            return wanted
        cap = floor(self.volume.get(symbol, 0) * self.participation)
        return min(wanted, max(0, cap - self.used.get(symbol, 0)))

    def _fill(self, order, at, count, price):
        key = f"{order.id}/fill/{order.filled + count}"
        self.book.update(Report(key, order.id, at, "fill", count, price))
        symbol = order.symbol
        self.used[symbol] = self.used.get(symbol, 0) + count
        if not order.opening:
            self.sold.add(symbol)

    def _sell(self, order, at, reference):
        count = self._capacity(order.symbol, order.remaining)
        if count < order.remaining:
            count -= count % self.book.lot_for(order.symbol)
        if count:
            self._fill(order, at, count, reference * (1 - order.direction * self.slip))

    def _review(self, order, at, quote):
        book = self.book
        # 部分成交只复核同一笔订单余量，不得以更好价格重新放大总量。
        adverse = max if order.direction == 1 else min
        price = adverse(quote, order.value / order.filled) if order.filled else quote
        review = book.entry_review(order.levels, order.equity, order=order, quote=price)
        if order.direction == -1 and price != quote:
            # 空单低价更不利于 RR，高价更占用资金，两个约束取严。
            current = book.entry_review(order.levels, order.equity, order=order, quote=quote)
            if current.shares <= review.shares:
                review = current
        book.record(at, "quote", order, quote=quote, rr=review.space.rr,
                    cap=review.shares, rejection=review.reason, **book.portfolio(order))
        if review.shares <= order.filled:
            book.cancel(order, at, review.reason or "quantity_cap")
            return False
        order.quantity = review.shares
        order.cash = max(0, review.space.entry_cost - order.value - order.fees)
        order.risk = review.space.order_risk * order.remaining / order.quantity
        return True

    def _buy(self, order, at, quote):
        book = self.book
        if not self._review(order, at, quote):
            return
        if order.first_quote is None:
            order.first_quote = at
        if at < order.first_quote + self.delay:
            return
        price = quote * (1 + order.direction * self.slip)
        count = self._capacity(order.symbol, order.remaining)
        lot = book.lot_for(order.symbol)
        count -= count % lot
        # 任何情况下都不能挪用其他标的的冻结现金。
        while count and (count * price + book.fee_increment(order, count, price)
                         > book.available + order.cash + 1e-8):
            count -= lot
        if count == 0:
            if self._capacity(order.symbol, order.remaining) >= lot:
                book.cancel(order, at, "insufficient_cash")
            return
        self._fill(order, at, count, price)
        p = book.positions[order.symbol]
        p.mark = quote
        book.guard(at)
        if self.slip:
            # 不能用事后成交价撤销已发生的成交。只按实际超出的风险和市值减量。
            keep = self._size_after_fill(order, p)
            excess = order.filled - keep
            if excess > 0:
                book.record(at, "over_budget", order, excess=excess, average=p.average)
                book.exit(order.symbol, at, "slippage_trim", excess)

    def _size_after_fill(self, order, p):
        book = self.book
        limits = book.config.risk
        cap = min(order.filled, floor(order.equity * limits.max_position_weight / p.average))
        budget = order.equity * limits.risk_per_trade
        if limits.max_portfolio_risk is not None:
            state = book.portfolio(order)
            budget = min(budget, state["remaining_risk"])
            cap = min(cap, floor(state["entry_cash"] / p.average))
        lot = book.lot_for(order.symbol)
        cap -= cap % lot
        while cap > 0:
            risk = net_space(p.average, p.stop, p.target, book.config.fee_bps,
                             direction=p.direction, quantity=cap, order_fee=book.order_fee).order_risk
            if risk <= budget:
                break
            cap -= lot
        return cap

    def expire_entries(self, at):
        """入场超时跟随交易时钟推进，断线时也要释放本地冻结。"""
        if self.timeout:
            for order in list(self.book.working.values()):
                if order.opening and at - order.created >= self.timeout:
                    self.book.cancel(order, at, "entry_timeout", "timeout")

    def open_minute(self, at, quotes):
        """当前时刻先处理旧退出和跳空，买入仅能看到本次报价及此前闭合的量。"""
        book = self.book
        self.used = {}
        book.mark(at, quotes)
        for symbol, p in list(book.positions.items()):
            if p.first_at is not None:
                p.stop = (max if p.direction == 1 else min)(p.stop, p.average)
            if symbol not in quotes:
                continue
            quote = quotes[symbol]
            order = book.working.get(symbol)
            if p.direction * (quote - p.stop) <= 0:
                order = book.exit(symbol, at, "stop")
            if order and not order.opening:
                self._sell(order, at, quote)
            elif p.direction * (quote - p.first) >= 0:
                self._targets(symbol, p, at, quote)
        self.expire_entries(at)
        for symbol, order in list(book.working.items()):
            if not order.opening or book.working.get(symbol) is not order:
                continue
            if symbol in quotes:
                self._buy(order, at, quotes[symbol])

    def _targets(self, symbol, p, at, high):
        if not self.split_targets:
            return
        # 部分买入有保护。首次触及退出时撤销余下买单，锁定实际累计成交量。
        lot = self.book.lot_for(symbol)
        tranche = p.original // (3 * lot) * lot
        for reason, trigger, sold in (("tp1", p.first, p.tp1_sold),
                                      ("tp2", p.target, p.tp2_sold)):
            wanted = min(tranche - sold, p.shares)
            if p.direction * (high - trigger) < 0:
                break
            if wanted <= 0:
                continue
            order = self.book.exit(symbol, at, reason, wanted)
            self._sell(order, at, trigger)
            if order.remaining:
                # 限价止盈未成交部分必须再次触价，不能转为任意价格卖出。
                self.book.cancel(order, at, "target_unfilled")
                break

    def close_minute(self, at, bars):
        """区间内只检查已生效的保护。价位冲突时不推断高低点先后。"""
        book = self.book
        self.volume = {s: bar.volume or 0 for s, bar in bars.items()}
        for symbol, p in list(book.positions.items()):
            bar = bars.get(symbol)
            if bar is None or bar.start < p.opened:
                continue
            order = book.working.get(symbol)
            short = p.direction == -1
            if (bar.high >= p.stop if short else bar.low <= p.stop):
                # 突破止损时若已在开盘跳空，禁止按更好的保护价成交。
                order = book.exit(symbol, at, "stop")
                self._sell(order, at, (max if short else min)(bar.open, p.stop))
            elif not order or order.opening:
                self._targets(symbol, p, at, bar.low if short else bar.high)
        book.mark(at, {s: bar.close for s, bar in bars.items()})

    def signal_close(self, at, rows, session):
        """保护价的变更在已完成的分钟撮合之后生效，不能回溯该根高低点。"""
        book = self.book
        cutoff = not book.config.allow_overnight and at >= session.close - 15 * MINUTE
        if cutoff or at == session.close:
            book.cancel_entries(at, "session_cutoff", "expired")
        for symbol, order in list(book.working.items()):
            row = rows.get(symbol)
            if (order.opening and symbol not in book.positions and row
                    and score_exit(book.config, row, order.direction)):
                book.exit(symbol, at, "signal_exit")
        for symbol, p in book.positions.items():
            row = rows.get(symbol)
            reason = "session_exit" if cutoff else ""
            if row:
                if p.first_at is not None:
                    previous = p.stop
                    if p.direction == 1:
                        p.stop = max(p.stop, p.average, long_trail(book.config, p, session, row))
                    else:
                        p.stop = min(p.stop, p.average, row["trail_short"])
                    if p.stop != previous:
                        book.record(at, "trail", symbol=symbol, stop=p.stop, entry_id=p.entry_id)
                if not reason:
                    reason = score_exit(book.config, row, p.direction)
                    if not reason and p.direction * (row["close"] - p.stop) <= 0:
                        reason = "trail_exit"
            if reason:
                existing = book.working.get(symbol)
                if not existing or existing.opening or existing.remaining < p.shares:
                    book.exit(symbol, at, reason)
        # 先保留分差退出和原止损意图，再按当前账户一次性计算尾盘目标。
        self.overnight(at, rows, session)

    def overnight(self, at, rows, session):
        """正常退出处理后再限仓，离线对照可以在同一时点使用本批可见评分。"""
        apply_limits(self.book, at, session)
