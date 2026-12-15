"""以实际长桥模拟委托和成交运行港股 ST-RSI。"""

import argparse
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
from math import isfinite
import os
from pathlib import Path
import time
from uuid import uuid4

from dotenv import load_dotenv

from investing_algorithm_framework import LongbridgeClient, LongbridgeOAuthCredential
from investing_algorithm_framework.infrastructure.longbridge.history_fallback import (
    history_quota_exhausted, yahoo_candles,
)
from investing_algorithm_framework.infrastructure.longbridge.runner import single_runner
from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

if not __package__:
    import sys

    script = Path(__file__).resolve()
    sys.path.insert(0, str(script.parents[4]))
    __package__ = f"examples.algorithm_examples.strategies_showcase.{script.parent.name}"

from .backtest import SECTORS, hk_symbol
from .config import ExitMode, load_config, minutes
from .hk_broker import (
    HKPaperBroker, PAPER_CHANNEL, TERMINAL, board_lots, candles_to_bars, enum_name, order_status, utc,
)
from .hk_screener import DEFAULT_WATCH_CONFIG, DailyWatch, load_watch
from .market import HK, buckets, exchange_sessions, feed
from .portfolio import Portfolio, Position
from .signals import MULTI, Entry, MarketRegime, SignalMachine
from .universe import Universe


ROOT = Path(__file__).resolve().parent
DEFAULT_SYMBOLS = ("2800.HK", "3033.HK", "700.HK", "9988.HK", "5.HK", "1299.HK")
ORDER_PREFIX = "st-rsi-hk-"
MAX_QUOTE_AGE = timedelta(seconds=60)
ENTRY_LIFETIME = timedelta(seconds=75)
ENTRY_TTL = timedelta(seconds=40)


def no_browser(_):
    raise RuntimeError("Authorize the configured paper OAuth client on this machine first")


def stop_price(value):
    # 整理为股票与 ETF 均兼容的较粗定价格网格。买单使用已观察到的实际卖一价。
    price = Decimal(str(value))
    limits = ((10, ".01"), (20, ".02"), (100, ".05"), (200, ".1"), (500, ".2"),
              (1000, ".5"), (2000, "1"), (5000, "5"), (10000, "10"))
    tick = next((Decimal(size) for upper, size in limits if price <= upper), Decimal("20"))
    return float(price // tick * tick)


def evaluate(config, bars_by_symbol, sessions, position_times):
    span = minutes(config.timeframes.signal)
    higher = minutes(config.timeframes.trend)
    multi = config.strategy.variant in MULTI
    spans = {span, higher} if multi else {span}
    machines = {symbol: SignalMachine(config) for symbol in bars_by_symbol}
    expected_trend = sorted(end for session in sessions.values() for _, end, shortened in buckets(session, higher)
                            if not shortened or config.timeframes.accept_shortened)
    latest = {}
    events = feed(bars_by_symbol, sessions, span, spans, config.timeframes.accept_shortened, zone=HK)
    for stamp, _, complete, _ in events:
        for size, bar in complete:
            if multi and size == higher:
                machines[bar.symbol].on_higher_close(bar)
            if size == span:
                machine = machines[bar.symbol]
                entered = position_times.get(bar.symbol)
                held = entered is not None and stamp > entered
                decision = machine.on_signal_close(bar, held=held)
                if decision.entry:
                    machine.finish_entry(held=False)
                    index = bisect_right(expected_trend, stamp) - 1
                    if multi and (index < 0 or machine.higher_end != expected_trend[index]):
                        decision = replace(decision, entry=None)
                latest[bar.symbol] = stamp, decision
    return latest


class Journal:
    def __init__(self, path, config, symbols, account):
        self.path = path
        settings = [config.to_dict(), list(symbols)]
        self.state = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {
            "settings": settings, "orders": {}, "stops": {}, "consumed": {},
            "exit": {}, "daily": {}, "last_exit": {},
        }
        if self.state["settings"] != settings:
            raise ValueError("Paper account directory belongs to a different configuration or symbol set")
        self.orders = self.state["orders"]
        if self.state.get("account", account) != account or (self.orders and "account" not in self.state):
            raise ValueError("Paper journal belongs to a different OAuth client")
        self.state["account"] = account
        self.save()

    def save(self):
        atomic_json(self.path, self.state)

    @staticmethod
    def working(row):
        return row["status"] not in TERMINAL

    def refresh(self, response, broker, now):
        by_id = {str(r.order_id): r for r in response}
        by_remark = {r.remark: r for r in response if r.remark in self.orders}
        for key, row in self.orders.items():
            if not self.working(row):
                continue
            record = by_remark.get(key)
            if record is None and row["order_id"]:
                record = by_id.get(row["order_id"]) or broker.history(row["order_id"])
            if record is None:
                continue  # 结果不明确时保留标记，禁止对该意图重新下单。
            status = order_status(record.status)
            filled = int(record.executed_quantity or 0)
            if not row["filled"] <= filled <= row["quantity"]:
                raise RuntimeError("Longbridge returned invalid cumulative fills")
            if filled > row["filled"]:
                row["filled_at"] = utc(record.updated_at).isoformat() if record.updated_at else now.isoformat()
                if row["kind"] != "entry":
                    self.state["last_exit"][row["symbol"]] = row["filled_at"]
                    if row["kind"] == "protect":
                        self.state["exit"][row["symbol"]] = "protective_stop_fill"
            row.update(order_id=str(record.order_id), status=status, filled=filled,
                       average=float(record.executed_price or 0))
        self.save()

    def submit(self, broker, now, symbol, kind, quantity, price=None, signal=None):
        identifier = ORDER_PREFIX + uuid4().hex
        row = {"id": identifier, "symbol": symbol, "kind": kind, "quantity": quantity,
               "price": price, "time": now.isoformat(), "filled": 0, "average": 0,
               "status": "submitting", "order_id": None}
        if signal is not None:
            row.update(stop=signal.stop, atr=signal.atr)
            self.state["stops"][symbol] = signal.stop
            self.state["consumed"][symbol] = signal.timestamp.isoformat()
        self.orders[identifier] = row
        self.save()
        response = broker.submit(row)
        row.update(order_id=str(response.order_id), status="submitted")
        self.save()

    def cancel(self, broker, row, now):
        if not row["order_id"]:
            return
        prior = row.get("cancel_at")
        if prior and now - datetime.fromisoformat(prior) < timedelta(seconds=20):
            return
        row["cancel_at"] = now.isoformat()
        self.save()
        broker.cancel(row["order_id"])

    def symbol_orders(self, symbol):
        return [row for row in self.orders.values() if row["symbol"] == symbol]

    def owned(self, symbol):
        return sum(row["filled"] * (1 if row["kind"] == "entry" else -1)
                   for row in self.symbol_orders(symbol))

    def managed_symbols(self):
        symbols = {row["symbol"] for row in self.orders.values()}
        return {symbol for symbol in symbols
                if self.owned(symbol) or any(self.working(row) for row in self.symbol_orders(symbol))}

    def latest_entry(self, symbol):
        return next((row for row in reversed(self.symbol_orders(symbol))
                     if row["kind"] == "entry" and row["filled"]), None)

    def cash_delta(self, fee):
        return sum(row["filled"] * row["average"] *
                   ((-1 - fee) if row["kind"] == "entry" else (1 - fee))
                   for row in self.orders.values())

    def loss_streak(self, day, fee):
        closes = []
        for symbol in {row["symbol"] for row in self.orders.values()}:
            shares = pnl = 0
            for row in self.symbol_orders(symbol):
                quantity = row["filled"]
                if not quantity:
                    continue
                signed = quantity if row["kind"] == "entry" else -quantity
                shares += signed
                pnl -= row["average"] * (signed + fee * quantity)
                if not shares and signed < 0:
                    stamp = datetime.fromisoformat(row.get("filled_at", row["time"]))
                    if stamp.astimezone(HK).date() == day:
                        closes.append((stamp, pnl))
                    pnl = 0
        streak = 0
        for _, pnl in sorted(closes, key=lambda row: row[0], reverse=True):
            if pnl >= 0:
                break
            streak += 1
        return streak


class Runner:
    def __init__(self, client, config, symbols, directory, mode, clock=None, watch=None):
        if config.session.timezone != str(HK) or config.execution.mode != "paper":
            raise ValueError("Use a Hong Kong paper configuration")
        if config.universe.dynamic or config.risk.allow_leverage or config.exit.mode != ExitMode.TRAILING:
            raise ValueError("Hong Kong broker execution uses cash only and trailing exit")
        if minutes(config.timeframes.signal) != 5 or minutes(config.timeframes.trend) % 5:
            raise ValueError("Hong Kong broker execution uses closed 5-minute signals")
        if config.session.allow_overnight:
            raise ValueError("Hong Kong pilot uses intraday risk only")
        self.client, self.config, self.directory, self.mode = client, config, directory, mode
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.broker = HKPaperBroker(client)
        client.credential.initialize()
        account = sha256(client.credential.client_id.encode("utf-8")).hexdigest()
        self.journal = Journal(directory / "journal.json", config, symbols, account)
        self.universe = Universe(config, symbols)
        self.watch = watch
        self.entry_symbols = tuple(symbols) if watch is None else ()
        self.symbols = self.entry_symbols
        self.sectors = {**SECTORS, **(watch.rules.sectors if watch else {})}
        self.pool_status = {}
        self.sessions = {}
        self.calendar_day = self.bar_slot = None
        self.lots_day = None
        self.lots = {}
        self.latest = {}
        self.candles = {}
        self.candle_errors = {}
        self.candle_jobs = {}
        self.candle_retry = {}
        self.warmup_days = {}
        self.broker_bar_ends = {}
        self.candle_subscriptions = set()
        self.evaluated = {}
        self.candle_workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="hk-signals")
        self.health = {}

    def close(self):
        self.candle_workers.shutdown(wait=True, cancel_futures=True)

    def market_calendar(self, day):
        if self.calendar_day == day:
            return
        sessions = exchange_sessions(day - timedelta(days=30), day + timedelta(days=7), HK)
        remote = self.client.quote.trading_days(self.broker.api.Market.HK, day, day + timedelta(days=7))
        for date_ in (d for d in sessions if d >= day):
            session = sessions[date_]
            if date_ not in remote.trading_days or ((session.break_start is None) != (date_ in remote.half_trading_days)):
                raise RuntimeError(f"HKEX calendar and Longbridge calendar disagree for {date_}")
        if (day in sessions) != (day in remote.trading_days):
            raise RuntimeError("HKEX calendar and Longbridge disagree on today's session")
        self.sessions = sessions
        self.calendar_day = day

    def update_symbols(self, now, day):
        if self.watch is not None:
            snapshot, status = self.watch.get(now, self.sessions, refresh=self.mode == "paper")
            selected = snapshot["selected"] if snapshot is not None else []
            self.entry_symbols = tuple(row["symbol"] for row in selected)
            self.universe.strength = {row["symbol"]: row["relative_strength"] for row in selected}
            self.universe.liquidity = {row["symbol"]: row["average_turnover_hkd"] for row in selected}
            self.pool_status = {
                "status": status, "trade_date": day.isoformat(),
                "as_of": snapshot["as_of"] if snapshot else None,
                "candidates": len(snapshot["audit"]) if snapshot else 0,
                "symbols": list(self.entry_symbols),
            }
            if snapshot:
                self.pool_status.update(coverage=snapshot["coverage"], counts=snapshot["counts"],
                                        max_symbols=snapshot["max_symbols"])
            if self.watch.error:
                self.pool_status["error"] = self.watch.error
        else:
            self.pool_status = {"status": "fixed", "symbols": list(self.entry_symbols)}
        symbols = tuple(sorted(set(self.entry_symbols) | self.journal.managed_symbols()))
        if symbols != self.symbols or self.lots_day != day:
            lots = board_lots(self.client.quote, symbols) if symbols else {}
            if symbols != self.symbols:
                for symbol in set(self.symbols) - set(symbols):
                    self.candles.pop(symbol, None)
                    self.latest.pop(symbol, None)
                    self.candle_errors.pop(symbol, None)
                    self.candle_retry.pop(symbol, None)
                    self.warmup_days.pop(symbol, None)
                    self.broker_bar_ends.pop(symbol, None)
                    self.evaluated.pop(symbol, None)
                    if symbol in self.candle_jobs:
                        _, job = self.candle_jobs[symbol]
                        if job.cancel():
                            self.candle_jobs.pop(symbol)
                    if symbol not in self.candle_jobs:
                        self.release_candles(symbol)
                self.bar_slot = None
            self.symbols, self.lots, self.lots_day = symbols, lots, day

    def signals(self, now, held):
        if not self.symbols:
            self.latest = {}
            return None
        slot = max((end for session in self.sessions.values() for _, end, _ in buckets(session, 5)
                    if end <= now), default=None)
        if slot is not None and slot != self.bar_slot:
            self.refresh_candles(now, slot, held)
            if all(self.broker_bar_ends.get(s) == slot for s in self.symbols):
                self.bar_slot = slot
        opened = {symbol: datetime.fromisoformat(self.journal.latest_entry(symbol)["time"])
                  for symbol in held}
        changed = {}
        for symbol, candles in self.candles.items():
            key = (candles[-1].end, opened.get(symbol), self.broker_bar_ends.get(symbol)) if candles else None
            if key and self.evaluated.get(symbol) != key:
                changed[symbol] = candles
                self.evaluated[symbol] = key
        if changed:
            ready = {symbol: candles for symbol, candles in changed.items()
                     if self.broker_bar_ends.get(symbol) == candles[-1].end}
            for symbol in changed.keys() - ready.keys():
                self.latest.pop(symbol, None)
            self.latest.update(evaluate(self.config, ready, self.sessions, opened))
        return slot

    def release_candles(self, symbol):
        if symbol in self.candle_subscriptions:
            try:
                self.client.quote.unsubscribe_candlesticks(symbol, self.broker.api.Period.Min_5)
            except Exception:
                return
            self.candle_subscriptions.discard(symbol)

    def fetch_candles(self, symbol, sessions, now, seed):
        api = self.broker.api
        quote = self.client.quote
        if not seed:
            try:
                raw = quote.candlesticks(
                    symbol, api.Period.Min_5, 500, api.AdjustType.NoAdjust, api.TradeSessions.Intraday,
                )
            except Exception as exc:
                if not history_quota_exhausted(exc):
                    raise
            else:
                bars = candles_to_bars(raw, symbol, sessions, 5, now)
                self.release_candles(symbol)
                return bars, False, bars[-1].end if bars else None, None
            day = now.astimezone(HK).date()
            raw = yahoo_candles(symbol, day - timedelta(days=21), day, "5m")
            seed = candles_to_bars(raw, symbol, sessions, 5, now)[-500:]
            if not seed:
                raise RuntimeError(f"{symbol}: yfinance returned no completed HKEX warmup candles")

        try:
            if symbol not in self.candle_subscriptions:
                quote.subscribe_candlesticks(symbol, api.Period.Min_5, api.TradeSessions.Intraday)
                self.candle_subscriptions.add(symbol)
            raw = quote.realtime_candlesticks(symbol, api.Period.Min_5, 500)
            current = candles_to_bars(raw, symbol, sessions, 5, now)
        except Exception as exc:
            return seed, True, None, str(exc)
        merged = {bar.start: bar for bar in (*seed, *current)}
        bars = sorted(merged.values(), key=lambda bar: bar.start)[-500:]
        return bars, True, current[-1].end if current else None, None

    def refresh_candles(self, now, slot, held=()):
        for symbol, (requested, job) in list(self.candle_jobs.items()):
            if requested != slot and job.cancel():
                self.candle_jobs.pop(symbol)
                if symbol not in self.symbols:
                    self.release_candles(symbol)
                continue
            if not job.done():
                continue
            self.candle_jobs.pop(symbol)
            if symbol not in self.symbols:
                self.release_candles(symbol)
                continue
            try:
                bars, yahoo, broker_end, stream_error = job.result()
                if bars:
                    self.candles[symbol] = bars
                self.broker_bar_ends[symbol] = broker_end
                if yahoo:
                    self.warmup_days[symbol] = now.astimezone(HK).date()
                else:
                    self.warmup_days.pop(symbol, None)
                if stream_error:
                    self.candle_errors[symbol] = f"Longbridge streaming after yfinance warmup: {stream_error}"
                else:
                    self.candle_errors.pop(symbol, None)
            except Exception as exc:
                # 单标的行情异常不应阻断其他持仓的退出及委托同步。
                self.candle_errors[symbol] = str(exc)
            self.candle_retry[symbol] = (requested, now + timedelta(seconds=20))
        priority = dict.fromkeys((*held, *self.entry_symbols, *self.symbols))
        for symbol in priority:
            if symbol not in self.symbols or symbol in self.candle_jobs:
                continue
            if self.broker_bar_ends.get(symbol) == slot:
                continue
            retry = self.candle_retry.get(symbol)
            if retry and retry[0] == slot and now < retry[1]:
                continue
            seed = self.candles.get(symbol, ()) if self.warmup_days.get(symbol) == now.astimezone(HK).date() else ()
            self.candle_jobs[symbol] = (
                slot, self.candle_workers.submit(self.fetch_candles, symbol, self.sessions, now, seed),
            )

    def live_quotes(self):
        latest = {}
        if not self.symbols:
            return latest
        quotes = self.client.quote.quote(list(self.symbols))
        received = self.clock()
        for q in quotes:
            mark = float(q.last_done)
            age = received - utc(q.timestamp)
            if enum_name(q.trade_status) == "Normal" and isfinite(mark) and mark > 0 and (
                -timedelta(seconds=10) <= age <= MAX_QUOTE_AGE
            ):
                latest[q.symbol] = mark
        return latest

    def depth(self, symbol):
        depth = self.client.quote.depth(symbol)
        bid = next((float(x.price) for x in depth.bids if x.price), 0)
        ask = next((float(x.price) for x in depth.asks if x.price), 0)
        return (bid, ask) if 0 < bid <= ask and isfinite(ask) else (0, 0)

    def tick(self, now):
        day = now.astimezone(HK).date()
        self.market_calendar(day)
        positions = self.broker.positions()
        cash = self.broker.cash()
        response = self.broker.orders()
        self.journal.refresh(response, self.broker, now)
        self.update_symbols(now, day)
        foreign = {r.symbol for r in response if order_status(r.status) not in TERMINAL
                   and r.remark not in self.journal.orders}
        held = {symbol: count for symbol in self.symbols if (count := self.journal.owned(symbol))}
        mismatches = {symbol for symbol in self.symbols
                      if held.get(symbol, 0) != int(getattr(positions.get(symbol), "quantity", 0))
                      or held.get(symbol, 0) < 0}
        slot = self.signals(now, {s: q for s, q in held.items() if q > 0})
        session = self.sessions.get(day)
        now = self.clock()
        regular = session is not None and session.trading_at(now)
        quotes = self.live_quotes() if regular else {}
        now = self.clock()
        regular = session is not None and session.trading_at(now)
        fee = self.config.execution.fee_bps / 10_000
        own_equity = self.config.risk.capital + self.journal.cash_delta(fee) + sum(
            qty * quotes.get(symbol, self.journal.latest_entry(symbol)["average"])
            for symbol, qty in held.items() if qty > 0
        )
        daily = self.journal.state["daily"]
        if daily.get("date") != day.isoformat():
            daily.update(date=day.isoformat(), equity=own_equity, halted=False)
        if own_equity <= daily["equity"] * (1 - self.config.risk.max_daily_loss):
            daily["halted"] = True
        daily["loss_streak"] = self.journal.loss_streak(day, fee)
        self.health = {
            "time": now.astimezone(HK).isoformat(), "pid": os.getpid(),
            "mode": self.mode, "account": PAPER_CHANNEL, "currency": "HKD",
            "watch": self.pool_status, "managed_symbols": list(self.symbols),
            "candle_errors": self.candle_errors,
            "yfinance_warmup_symbols": sorted(self.warmup_days),
            "session": "continuous" if regular else "lunch" if session and session.open <= now < session.close else "closed",
            "lots": self.lots, "last_completed_signal_bar": slot.isoformat() if slot else None,
            "confirmed_signal_data": sorted(symbol for symbol, (stamp, _) in self.latest.items() if stamp == slot),
            "fresh_quotes": sorted(quotes), "owned_positions": held,
            "reconciliation_required": sorted(mismatches | (foreign & set(self.symbols))),
            "daily_halt": daily["halted"], "orders_submitted": sum(bool(r["order_id"]) for r in self.journal.orders.values()),
        }
        self.journal.save()
        if self.mode != "paper":
            return
        self.manage(now, session, regular, quotes, held, mismatches, foreign, cash, own_equity)

    def manage(self, now, session, regular, quotes, held, mismatches, foreign, cash, equity):
        allowed = regular and now >= session.open + timedelta(minutes=self.config.session.entry_delay_minutes)
        if allowed:
            segment_end = next(end for start, end in session.segments() if start <= now < end)
            allowed = (now < session.close - timedelta(minutes=self.config.session.stop_entry_before_close_minutes)
                       and now + ENTRY_LIFETIME < segment_end)
        daily = self.journal.state["daily"]
        limit = self.config.risk.max_consecutive_losses
        paused = ((self.directory / "pause_entries").exists() or daily["halted"]
                  or (limit > 0 and daily["loss_streak"] >= limit))
        stop_new = paused or bool(mismatches | (foreign & set(self.symbols))) or any(
            row["order_id"] is None and self.journal.working(row) for row in self.journal.orders.values()
        )
        for symbol in self.symbols:
            if symbol in mismatches or symbol in foreign:
                for row in self.journal.symbol_orders(symbol):
                    if self.journal.working(row):
                        self.journal.cancel(self.broker, row, now)
            else:
                self.manage_symbol(now, session, regular, allowed and not paused and symbol in self.entry_symbols,
                                   symbol, held.get(symbol, 0), quotes.get(symbol))
        if not allowed or stop_new:
            return
        candidates = []
        for symbol, (stamp, decision) in self.latest.items():
            if (symbol not in self.entry_symbols or decision.entry is None
                    or now - stamp > ENTRY_LIFETIME or symbol not in quotes):
                continue
            if held.get(symbol) or self.journal.state["consumed"].get(symbol, "") >= stamp.isoformat():
                continue
            if any(self.journal.working(row) for row in self.journal.symbol_orders(symbol)):
                continue
            last_exit = self.journal.state["last_exit"].get(symbol)
            if last_exit and now - datetime.fromisoformat(last_exit) < timedelta(
                minutes=5 * self.config.risk.cooldown_bars
            ):
                continue
            candidates.append(decision.entry)
        book = self.risk_book(equity, cash, held, quotes)
        for signal in self.universe.rank_signals(candidates):
            if session.trading_at(self.clock()):
                self.place_entry(book, signal, quotes[signal.symbol], session)

    def risk_book(self, equity, cash, held, quotes):
        book = Portfolio(self.config, self.sectors, self.lots)
        for symbol, shares in held.items():
            entry = self.journal.latest_entry(symbol)
            basis, stop = entry["average"], self.journal.state["stops"][symbol]
            signal = Entry(symbol, datetime.fromisoformat(entry["time"]), basis, stop, entry["atr"],
                           0, 0, MarketRegime.UNKNOWN)
            book.positions[symbol] = Position(
                0, self.sectors.get(symbol, "Unclassified"), signal.timestamp, signal, stop,
                quotes.get(symbol, basis), stop, shares=shares, basis=basis, bought=shares,
                buy_value=shares * basis, risk_paid=shares * max(0, basis - stop),
            )
        book.cash = min(max(0, equity - book.notional), cash)
        for row in self.journal.orders.values():
            if row["kind"] == "entry" and self.journal.working(row) and row["quantity"] > row["filled"]:
                signal = Entry(row["symbol"], datetime.fromisoformat(row["time"]),
                               row["price"], row["stop"], row["atr"], 0, 0, MarketRegime.UNKNOWN)
                book.submit(row["symbol"], "buy", row["quantity"] - row["filled"], signal.timestamp,
                            "working_entry", signal, row["price"])
        return book

    def place_entry(self, book, signal, mark, session):
        bid, ask = self.depth(signal.symbol)
        now = self.clock()
        if (not session.trading_at(now) or now - signal.timestamp > ENTRY_LIFETIME
                or not bid or abs(ask - mark) / mark > 0.01 or (ask - bid) / bid > 0.004):
            return
        signal = replace(signal, stop=stop_price(signal.stop))
        quantity = book.size(signal, ask)
        if quantity and signal.stop > 0:
            self.journal.submit(self.broker, now, signal.symbol, "entry", quantity, ask, signal)
            book.submit(signal.symbol, "buy", quantity, now, "entry", signal, ask)

    def manage_symbol(self, now, session, regular, can_enter, symbol, shares, mark):
        rows = self.journal.symbol_orders(symbol)
        buys = [r for r in rows if r["kind"] == "entry" and self.journal.working(r)]
        sells = [r for r in rows if r["kind"] != "entry" and self.journal.working(r)]
        if len(buys) > 1 or len(sells) > 1:
            return
        for row in buys:
            if shares or not can_enter or now - datetime.fromisoformat(row["time"]) >= ENTRY_TTL:
                self.journal.cancel(self.broker, row, now)
        exits = self.journal.state["exit"]
        if not shares:
            for row in sells:
                self.journal.cancel(self.broker, row, now)
            if not sells and not buys:
                exits.pop(symbol, None)
            return
        if not regular:
            return
        stop = self.journal.state["stops"][symbol]
        if symbol in self.latest:
            stamp, decision = self.latest[symbol]
            entry = self.journal.latest_entry(symbol)
            if stamp > datetime.fromisoformat(entry["time"]) and decision.trail:
                stop = max(stop, stop_price(decision.trail))
                self.journal.state["stops"][symbol] = stop
            if stamp > datetime.fromisoformat(entry["time"]) and decision.exit_reason:
                exits[symbol] = decision.exit_reason
        if (now >= session.close - timedelta(minutes=self.config.session.force_exit_before_close_minutes)
                or datetime.fromisoformat(self.journal.latest_entry(symbol)["time"]).astimezone(HK).date()
                < now.astimezone(HK).date()):
            exits[symbol] = "session_exit"
        if (mark is not None and mark <= stop) or self.journal.state["daily"]["halted"]:
            exits[symbol] = "risk_exit"
        self.journal.save()
        if mark is None and symbol not in exits:
            return
        if buys:
            return
        if sells:
            row = sells[0]
            if row["kind"] == "protect" and (
                symbol in exits or stop != row["price"] or row["quantity"] - row["filled"] != shares
            ):
                if exits.get(symbol) == "risk_exit" and mark is not None and mark <= row["price"]:
                    started = row.setdefault("observed_trigger", now.isoformat())
                    self.journal.save()
                    if now - datetime.fromisoformat(started) < timedelta(seconds=20):
                        return
                self.journal.cancel(self.broker, row, now)
            return
        if not session.trading_at(self.clock()):
            return
        lot = self.lots[symbol]
        if symbol in exits or shares % lot:
            whole = shares // lot * lot
            if whole:
                self.journal.submit(self.broker, now, symbol, "exit", whole)
            else:
                bid, _ = self.depth(symbol)
                if bid:
                    self.journal.submit(self.broker, now, symbol, "odd_exit", shares, bid)
        else:
            failed = next((r for r in reversed(rows) if r["kind"] == "protect"), None)
            if failed and failed["status"] == "Rejected" and (
                datetime.fromisoformat(failed["time"]) >= datetime.fromisoformat(
                    self.journal.latest_entry(symbol)["time"]
                )
            ):
                exits[symbol] = "protection_rejected"
                self.journal.save()
                self.journal.submit(self.broker, now, symbol, "exit", shares)
            else:
                self.journal.submit(self.broker, now, symbol, "protect", shares, stop)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("check", "paper"), default="check")
    parser.add_argument("--env", type=Path)
    parser.add_argument("--config", type=Path, default=ROOT / "configs/hk_paper.yaml")
    parser.add_argument("--symbols", nargs="+", type=hk_symbol, help="Use a manually fixed list instead of daily screening")
    parser.add_argument("--watch-config", type=Path, default=DEFAULT_WATCH_CONFIG)
    parser.add_argument("--directory", type=Path, default=ROOT / "resources/hk-paper")
    parser.add_argument("--iterations", type=int, default=1, help="0 runs continuously")
    parser.add_argument("--interval", type=int, default=10)
    args = parser.parse_args()
    if args.iterations < 0 or args.interval < 5:
        parser.error("Use nonnegative iterations and an interval of at least five seconds")
    if args.env is not None:
        load_dotenv(args.env, encoding="utf-8-sig", override=True)
    else:
        load_dotenv(args.directory / ".env", encoding="utf-8-sig")
    credential = LongbridgeOAuthCredential()
    credential.initialize()
    client = LongbridgeClient(credential, paper=True,
                              trading_enabled=args.mode == "paper", on_open_url=no_browser)
    watch = None
    runner = None
    try:
        config = load_config(args.config)
        if args.symbols is None:
            watch = DailyWatch(args.directory / "watch", config, load_watch(args.watch_config, config),
                               credential.client_id)
        with single_runner(args.directory):
            runner = Runner(client, config, tuple(dict.fromkeys(args.symbols or DEFAULT_SYMBOLS)),
                            args.directory, args.mode, watch=watch)
            iterations = 0
            while args.iterations == 0 or iterations < args.iterations:
                if (args.directory / "stop_runner").exists():
                    break
                try:
                    runner.tick(datetime.now(timezone.utc))
                    runtime = runner.health
                except Exception as exc:
                    runtime = {**runner.health, "error": str(exc), "mode": args.mode,
                               "time": datetime.now(HK).isoformat()}
                    atomic_json(args.directory / "health.json", runtime)
                    if args.iterations:
                        raise
                atomic_json(args.directory / "health.json", runtime)
                print(json.dumps(runtime, ensure_ascii=False), flush=True)
                iterations += 1
                if args.iterations == 0 or iterations < args.iterations:
                    time.sleep(args.interval if runtime.get("session") == "continuous" else 30)
    finally:
        if runner:
            runner.close()
        if watch:
            watch.close()
        client.close()


if __name__ == "__main__":
    main()
