"""按可见时间排序回放，每个时点共享一个组合风险账簿。"""

from collections import Counter
from datetime import timedelta
from zoneinfo import ZoneInfo

from .config import ExitMode, minutes
from .market import DAY, buckets, feed
from .portfolio import OrderEvent, Portfolio
from .signals import MULTI, SignalMachine
from .universe import Universe


class Engine:
    def __init__(self, config, symbols, sectors=None, entry_symbols=None, membership=None, actions=None,
                 lots=None):
        self.config = config.validate()
        self.execution = minutes(config.timeframes.execution)
        self.signal = minutes(config.timeframes.signal)
        self.trend = minutes(config.timeframes.trend)
        self.multi = config.strategy.variant in MULTI
        self.zone = ZoneInfo(config.session.timezone)
        self.portfolio = Portfolio(config, sectors or {}, lots)
        self.universe = Universe(config, symbols, entry_symbols, membership)
        self.machines = {symbol: SignalMachine(config) for symbol in sorted(symbols)}
        self.actions = actions or {}
        self.signals, self.equity, self.audit = [], [], Counter()
        self.queued, self.liquidate, self.trim = {}, {}, {}
        self.volume = {}
        self.tick = 0
        self._event_id = 0

    def market_events(self, bars, sessions):
        spans = {self.signal, DAY} | ({self.trend} if self.multi else set())
        return feed(bars, sessions, self.execution, spans, self.config.timeframes.accept_shortened,
                    zone=self.zone)

    def replay(self, bars, sessions, first_trade_day=None, last_trade_day=None, events=None,
               flatten_end=False):
        events = iter(self.market_events(bars, sessions) if events is None else events)
        event = next(events, None)
        for day, session in sorted(sessions.items()):
            if last_trade_day is not None and day > last_trade_day:
                break
            enabled = first_trade_day is None or day >= first_trade_day
            self.universe.begin(day)
            self.portfolio.new_session()
            self.volume.clear()
            self.queued.clear()
            self._expire_buys(session.open, "session_reset")
            self._apply_actions(day, session.open)
            self.portfolio.settle_distributions(day)
            boundary = flatten_end and day == last_trade_day
            window = self._session_window(session, boundary)
            self.exposure_seconds = self.invested_seconds = 0.0
            previous = session.open
            while event is not None and event[0] <= session.close:
                stamp, closed, completed, opened = event
                if stamp >= session.open:
                    self._exposure(previous, stamp, session)
                    self._process(stamp, day, closed, completed, opened, window,
                                  enabled and session.trading_at(stamp))
                    previous = stamp
                event = next(events, None)
            self._exposure(previous, session.close, session)
            self._expire_buys(session.close, "session_end")
            for symbol in self.queued:
                self.machines[symbol].finish_entry(symbol in self.portfolio.positions)
            if enabled:
                self._record_equity(session)
        return self

    def _apply_actions(self, day, stamp):
        for symbol, action in self.actions.get(day, {}).items():
            if symbol not in self.machines:
                continue
            current = self.portfolio.working.get(symbol)
            if current is not None:
                self._event(current, stamp, "cancelled")
            self.portfolio.corporate_action(action, stamp)
            self.audit["corporate_actions"] += 1
            if action.split_ratio != 1:
                self.machines[symbol] = SignalMachine(self.config)
                if symbol in self.portfolio.positions:
                    self.machines[symbol].finish_entry(held=True)
                self.universe.reset_symbol(symbol, self.config.regime.er_period)

    def _exposure(self, before, now, session):
        book = self.portfolio
        if book.positions and now > before:
            seconds = sum(max(0, (min(now, end) - max(before, start)).total_seconds())
                          for start, end in session.segments())
            self.exposure_seconds += seconds
            if book.equity > 0:
                self.invested_seconds += seconds * book.notional / book.equity

    def _session_window(self, session, boundary=False):
        config = self.config.session
        earliest = session.open + timedelta(minutes=config.entry_delay_minutes)
        latest = session.close - timedelta(minutes=config.stop_entry_before_close_minutes)
        cutoff = session.close - timedelta(minutes=config.force_exit_before_close_minutes)
        last_open = max((start for start, _, _ in buckets(session, self.execution)
                         if start <= cutoff), default=session.open)
        return earliest, latest, None if config.allow_overnight and not boundary else last_open

    def _record_equity(self, session):
        book = self.portfolio
        self.equity.append({
            "date": session.date, "timestamp": session.close, "equity": book.equity,
            "cash": book.cash, "notional": book.notional, "positions": len(book.positions),
            "dividend_receivables": sum(book.receivables.values()),
            "transaction_costs": book.fees + book.execution_cost, "fees": book.fees,
            "execution_cost": book.execution_cost, "turnover": book.turnover,
            "market_seconds": sum((end - start).total_seconds() for start, end in session.segments()),
            "exposure_seconds": self.exposure_seconds, "invested_seconds": self.invested_seconds,
        })
        if not self.config.session.allow_overnight and book.positions:
            self.audit["missing_forced_exit"] += len(book.positions)

    def _process(self, stamp, day, closed, completed, opened, window, enabled):
        self.tick += 1
        first, last, force_exit = window
        can_enter = enabled and first <= stamp < last and (force_exit is None or stamp < force_exit)
        for bar in closed:
            if bar.volume <= 0:
                self.audit["zero_volume_closed_bars"] += 1
                self.volume[bar.symbol] = 0
                continue
            self._on_close(bar)
        # 同时闭合的高周期先更新，之后才读取低周期信号。新止损仅影响之后成交事件。
        if self.multi:
            for span, bar in completed:
                if span == self.trend:
                    machine = self.machines[bar.symbol]
                    machine.on_higher_close(bar)
                    if machine.higher.direction is not None and machine.higher.direction < 0:
                        if self.queued.pop(bar.symbol, None) is not None:
                            machine.finish_entry(bar.symbol in self.portfolio.positions)
                        self._cancel_buy(bar.symbol, stamp, "higher_trend_reversal")
                        if bar.symbol in self.portfolio.positions:
                            self.liquidate[bar.symbol] = "higher_trend_reversal"
        for span, bar in completed:
            if span == DAY:
                self.universe.completed_daily(day, bar)
            if span == self.signal:
                self._signal(bar, can_enter)
        if not opened:
            return
        for bar in opened:
            position = self.portfolio.positions.get(bar.symbol)
            if position:
                position.mark = bar.open
        self.portfolio.update_halt()
        if not can_enter or self.portfolio.halted:
            self._expire_buys(stamp, "entry_window_or_circuit_breaker")
            for symbol in self.queued:
                self.machines[symbol].finish_entry(symbol in self.portfolio.positions)
            self.queued.clear()
        for bar in opened:
            self._on_open(bar, force_exit, self.portfolio.daily_loss_halted)
        if can_enter and not self.portfolio.halted:
            self._enter(stamp, opened)

    def _signal(self, bar, can_enter):
        symbol = bar.symbol
        machine = self.machines[symbol]
        position = self.portfolio.positions.get(symbol)
        decision = machine.on_signal_close(bar, held=position is not None)
        if decision.cancel_entry:
            if self.queued.pop(symbol, None) is not None:
                machine.finish_entry(position is not None)
            self._cancel_buy(symbol, bar.end, "signal_invalidated")
        if position is not None:
            if decision.trail is not None:
                position.stop = max(position.stop, decision.trail)
            if decision.exit_reason:
                self.liquidate[symbol] = decision.exit_reason
            if decision.trim_reason and not position.trimmed:
                self.trim[symbol] = decision.trim_reason
        if decision.entry is not None:
            if can_enter and symbol in self.universe.selected:
                self.queued[symbol] = (decision.entry, self.tick)
                self.signals.append(decision.entry)
            else:
                machine.finish_entry(held=False)

    def _enter(self, stamp, opened):
        by_symbol = {bar.symbol: bar for bar in opened}
        timeout = self.config.execution.order_timeout_bars + self.config.execution.delay_bars
        for symbol, (_, tick) in list(self.queued.items()):
            if self.tick - tick >= timeout:
                self.queued.pop(symbol)
                self.machines[symbol].finish_entry(held=False)
                self.audit["missing_execution_event"] += 1
        for symbol in list(self.portfolio.working):
            order = self.portfolio.working[symbol]
            if order.side == "buy" and symbol in by_symbol:
                self._buy_open(order, by_symbol[symbol])
        entries = [signal for symbol, (signal, tick) in self.queued.items()
                   if symbol in by_symbol and self.tick - tick >= self.config.execution.delay_bars]
        for signal in self.universe.rank_signals(entries):
            symbol = signal.symbol
            self.queued.pop(symbol)
            if symbol in self.portfolio.positions or symbol in self.portfolio.working:
                self.machines[symbol].finish_entry(symbol in self.portfolio.positions)
                continue
            bar = by_symbol[symbol]
            price = self.portfolio.side_price(bar.open, "buy")
            quantity = self.portfolio.size(signal, price)
            if not quantity:
                self.machines[symbol].finish_entry(held=False)
                self.audit["sizing_or_gap_rejection"] += 1
                continue
            order = self.portfolio.submit(symbol, "buy", quantity, stamp, "entry", signal, price)
            self.machines[symbol].submit_entry()
            self._buy_open(order, bar)

    def _capacity(self, symbol, remaining):
        participation = self.config.execution.participation
        if participation == 1:
            return remaining
        # 开盘成交使用最近已完成 K 线估算流动性，不读取正在开始的 K 线成交量。
        lot = self.portfolio.lot_size(symbol)
        return min(remaining, int(self.volume.get(symbol, 0) * participation / lot) * lot)

    def _buy_open(self, order, bar):
        order.eligible_events += 1
        price = self.portfolio.side_price(bar.open, "buy")
        allowed = self.portfolio.size(order.signal, price, own_order=order)
        quantity = min(allowed, self._capacity(order.symbol, order.remaining))
        if quantity:
            self._event(order, bar.start, "fill", quantity, price, bar.open)
        if self.portfolio.working.get(order.symbol) is order:
            if not allowed or allowed < order.remaining + quantity:
                self._event(order, bar.start, "rejected")
            elif order.eligible_events >= self.config.execution.order_timeout_bars:
                self._event(order, bar.start, "expired")

    def _event(self, order, stamp, status, quantity=0, price=0, reference=None):
        self._event_id += 1
        self.on_order_event(OrderEvent(
            f"sim-{self._event_id}", order.id, stamp, status, quantity, price, reference,
        ))

    def on_order_event(self, event):
        order = self.portfolio.orders[event.order_id]
        if not self.portfolio.update(event):
            return
        work = self.portfolio.working.get(order.symbol)
        machine = self.machines[order.symbol]
        position = self.portfolio.positions.get(order.symbol)
        if order.side == "buy":
            if work is None:
                machine.finish_entry(position is not None)
            if position is not None and event.status == "fill" and event.reference is None:
                risk = self.config.risk
                if position.risk_paid > max(0, self.portfolio.equity * risk.risk_per_trade) or (
                    not risk.allow_leverage and self.portfolio.cash < 0
                ):
                    self.liquidate[order.symbol] = "actual_fill_risk_exceeded"
        elif work is None:
            machine.finish_exit(position is not None)
            if position is None:
                self.liquidate.pop(order.symbol, None)
                self.trim.pop(order.symbol, None)

    def _cancel_buy(self, symbol, stamp, reason):
        order = self.portfolio.working.get(symbol)
        if order is not None and order.side == "buy":
            self._event(order, stamp, "cancelled")
            self.audit[reason] += 1

    def _expire_buys(self, stamp, reason):
        for symbol in list(self.portfolio.working):
            self._cancel_buy(symbol, stamp, reason)

    def _sell(self, symbol, stamp, price, reason, partial=False):
        book = self.portfolio
        position = book.positions[symbol]
        self._cancel_buy(symbol, stamp, "cancelled_for_protection")
        existing = book.working.get(symbol)
        if existing is not None and existing.reason != reason:
            self._event(existing, stamp, "cancelled")
            existing = None
        if existing is None:
            quantity = position.shares
            if partial:
                lot = book.lot_size(symbol)
                quantity = int(quantity * self.config.exit.partial_fraction / lot) * lot
                if quantity == 0:
                    position.trimmed = True
                    return
            existing = book.submit(symbol, "sell", quantity, stamp, reason)
            self.machines[symbol].submit_exit()
        quantity = self._capacity(symbol, existing.remaining) if partial else existing.remaining
        if quantity:
            self._event(existing, stamp, "fill", quantity, book.side_price(price, "sell"), price)
        if existing.id in book.orders and book.working.get(symbol) is existing:
            existing.eligible_events += 1
            if existing.eligible_events >= self.config.execution.order_timeout_bars:
                self._event(existing, stamp, "expired")

    def _on_open(self, bar, force_exit, daily_halt):
        symbol = bar.symbol
        position = self.portfolio.positions.get(symbol)
        if position is None:
            return
        position.excursion(bar.open, bar.open)
        target = self.portfolio.target(position)
        working = self.portfolio.working.get(symbol)
        if bar.open <= position.stop:
            self._sell(symbol, bar.start, bar.open, "gap_stop")
        elif daily_halt:
            self._sell(symbol, bar.start, bar.open, "daily_loss_limit")
        elif force_exit is not None and (
            bar.start >= force_exit or position.opened.astimezone(self.zone).date() < bar.start.astimezone(self.zone).date()
        ):
            self._sell(symbol, bar.start, bar.open, "session_exit")
        elif symbol in self.liquidate:
            self._sell(symbol, bar.start, bar.open, self.liquidate[symbol])
        elif working is not None and working.side == "sell":
            self._sell(symbol, bar.start, bar.open, working.reason, partial=True)
        elif symbol in self.trim:
            self._sell(symbol, bar.start, bar.open, self.trim.pop(symbol), partial=True)
        elif target is not None and bar.open >= target:
            partial = self.config.exit.mode == ExitMode.PARTIAL
            self._sell(symbol, bar.start, bar.open, "partial_target" if partial else "target", partial)

    def _on_close(self, bar):
        self.volume[bar.symbol] = bar.volume
        position = self.portfolio.positions.get(bar.symbol)
        if position is None:
            return
        target = self.portfolio.target(position)
        if bar.low <= position.stop:
            if target is not None and bar.high >= target:
                self.audit["stop_target_collision"] += 1
            position.excursion(position.stop, max(bar.open, position.stop))
            self._sell(bar.symbol, bar.end, min(bar.open, position.stop), "stop")
        elif target is not None and bar.high >= target:
            position.excursion(bar.low, target)
            partial = self.config.exit.mode == ExitMode.PARTIAL
            self._sell(bar.symbol, bar.end, target, "partial_target" if partial else "target", partial)
        else:
            position.excursion(bar.low, bar.high)
        if bar.symbol in self.portfolio.positions:
            self.portfolio.positions[bar.symbol].mark = bar.close
