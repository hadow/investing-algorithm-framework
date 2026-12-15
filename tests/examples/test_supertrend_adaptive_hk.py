"""港股时段、券商授权隔离与模拟订单生命周期测试。"""

from concurrent.futures import wait
from datetime import date, datetime, timedelta, timezone
from dataclasses import replace
from importlib import import_module
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


PACKAGE = "examples.algorithm_examples.strategies_showcase.31_supertrend_rsi_adaptive"
hk = import_module(f"{PACKAGE}.hk_paper")
gateway = import_module(f"{PACKAGE}.hk_broker")
market = import_module(f"{PACKAGE}.market")
configs = import_module(f"{PACKAGE}.config")
backtest = import_module(f"{PACKAGE}.backtest")
positions = import_module(f"{PACKAGE}.portfolio")
signals = import_module(f"{PACKAGE}.signals")
screener = import_module(f"{PACKAGE}.hk_screener")


CONFIG = Path(hk.__file__).with_name("configs") / "hk_paper.yaml"
SYMBOL = "2800.HK"
NOW = datetime(2026, 12, 10, 3, 0, tzinfo=timezone.utc)


def test_hk_regular_lunch_and_early_close():
    sessions = market.exchange_sessions(date(2026, 12, 23), date(2026, 12, 25), market.HK)
    regular, half = sessions.values()
    assert regular.open.astimezone(market.HK).hour == 9
    assert regular.break_start.astimezone(market.HK).hour == 12
    assert regular.break_end.astimezone(market.HK).hour == 13
    assert not regular.trading_at(regular.break_start + timedelta(minutes=15))
    assert regular.trading_at(regular.break_end)
    assert len(list(market.buckets(regular, 1))) == 330
    assert len(list(market.buckets(half, 1))) == 150
    bars = [market.Bar(SYMBOL, start, end, 20, 21, 19, 20, 100)
            for start, end, _ in market.buckets(regular, 5)]
    daily, = market.aggregate(bars, regular, market.DAY, 5)
    assert daily.volume == 6600 and daily.end == regular.close
    assert len(list(market.aggregate(bars, regular, 30, 5))) == 11
    assert not list(market.aggregate(bars[1:], regular, market.DAY, 5))


def test_hk_only_closed_candles_and_only_continuous_session():
    regular, = market.exchange_sessions(date(2026, 12, 10), date(2026, 12, 10), market.HK).values()
    candles = [SimpleNamespace(timestamp=start, open=20, high=21, low=19, close=20, volume=100)
               for start in (regular.open, regular.open + timedelta(minutes=5), regular.break_start)]
    bars = gateway.candles_to_bars(candles, SYMBOL, {regular.date: regular}, 5,
                                  regular.open + timedelta(minutes=7))
    assert len(bars) == 1 and bars[0].end == regular.open + timedelta(minutes=5)
    assert backtest.hk_symbol("00700.hk") == "700.HK"
    with pytest.raises(ValueError, match="Invalid Hong Kong"):
        backtest.hk_symbol("SPY.US")


class FakeTrade:
    def __init__(self, channel=gateway.PAPER_CHANNEL):
        self.channel = channel
        self.position = None
        self.writes = []
        self.working = []

    def stock_positions(self):
        channels = [] if self.channel is None else [
            SimpleNamespace(account_channel=self.channel, positions=[self.position] if self.position else [])
        ]
        return SimpleNamespace(channels=channels)

    def today_orders(self, **_):
        return self.working

    def cancel_order(self, order_id):
        self.writes.append(("cancel", order_id))

    def submit_order(self, **kwargs):
        self.writes.append(("submit", kwargs))
        return SimpleNamespace(order_id=str(len(self.writes)))


def client(trade):
    return SimpleNamespace(paper=True, trading_enabled=True, trade=trade,
                           credential=SimpleNamespace(initialize=lambda: None, client_id="paper-test"))


@pytest.mark.parametrize("channel", [None, "lb", "lb_us"])
def test_paper_guard_prevents_live_order_mutations(channel):
    trade = FakeTrade(channel)
    broker = gateway.HKPaperBroker(client(trade))
    with pytest.raises(RuntimeError, match="not verified"):
        broker.submit({"symbol": SYMBOL, "quantity": 500, "kind": "entry", "price": 20, "id": "entry"})
    with pytest.raises(RuntimeError, match="not verified"):
        broker.cancel("external")
    assert not trade.writes


def test_gateway_uses_matching_order_types_and_rejects_oversell():
    trade = FakeTrade()
    broker = gateway.HKPaperBroker(client(trade))
    broker.submit({"symbol": SYMBOL, "quantity": 500, "kind": "entry", "price": 20, "id": "entry"})
    assert trade.writes[-1][1]["client_request_id"] == "entry"
    assert trade.writes[-1][1]["order_type"] == broker.api.OrderType.ELO
    trade.position = SimpleNamespace(symbol=SYMBOL, quantity=500, available_quantity=400)
    with pytest.raises(RuntimeError, match="available quantity"):
        broker.submit({"symbol": SYMBOL, "quantity": 500, "kind": "exit", "id": "exit"})
    broker.submit({"symbol": SYMBOL, "quantity": 400, "kind": "odd_exit", "price": 20, "id": "odd"})
    assert trade.writes[-1][1]["order_type"] == broker.api.OrderType.ODD
    trade.working = [SimpleNamespace(symbol=SYMBOL, status="OrderStatus.New")]
    with pytest.raises(RuntimeError, match="working order"):
        broker.submit({"symbol": SYMBOL, "quantity": 400, "kind": "exit", "id": "collision"})


def test_hk_board_lot_and_journal_recovers_broker_fills(tmp_path):
    config = configs.load_config(CONFIG)
    book = positions.Portfolio(config, {}, {SYMBOL: 500})
    signal = signals.Entry(SYMBOL, NOW, 20, 19.88, .2, .5, 10, signals.MarketRegime.TRENDING)
    quantity = book.size(signal, 20)
    assert quantity == 1000
    trader = FakeTrade()
    broker = gateway.HKPaperBroker(client(trader))
    path = tmp_path / "journal.json"
    journal = hk.Journal(path, config, (SYMBOL,), "test-account")
    journal.submit(broker, NOW, SYMBOL, "entry", quantity, 20, signal)
    assert journal.owned(SYMBOL) == 0
    row, = journal.orders.values()
    filled = SimpleNamespace(order_id=row["order_id"], remark=row["id"], status="OrderStatus.PartialFilled",
                             executed_quantity=500, executed_price=20, updated_at=NOW)
    journal.refresh([filled], broker, NOW)
    same = hk.Journal(path, config, (SYMBOL,), "test-account")
    assert same.owned(SYMBOL) == 500 and same.state["consumed"][SYMBOL] == NOW.isoformat()
    filled.status = "OrderStatus.Canceled"
    same.refresh([filled], broker, NOW)
    same.refresh([filled], broker, NOW)
    assert same.owned(SYMBOL) == 500 and not same.working(next(iter(same.orders.values())))
    with pytest.raises(ValueError, match="different OAuth"):
        hk.Journal(path, config, (SYMBOL,), "wrong-account")


def test_order_unknown_is_persisted_and_never_counted_as_filled(tmp_path):
    config = configs.load_config(CONFIG)
    journal = hk.Journal(tmp_path / "journal.json", config, (SYMBOL,), "paper")
    signal = signals.Entry(SYMBOL, NOW, 20, 19.8, .2, .5, 10, signals.MarketRegime.TRENDING)

    def fail(_):
        raise TimeoutError("lost broker response")

    with pytest.raises(TimeoutError):
        journal.submit(SimpleNamespace(submit=fail), NOW, SYMBOL, "entry", 500, 20, signal)
    restarted = hk.Journal(journal.path, config, (SYMBOL,), "paper")
    restarted.refresh([], SimpleNamespace(), NOW)
    row, = restarted.orders.values()
    assert row["order_id"] is None and restarted.working(row)
    assert restarted.owned(SYMBOL) == 0


def test_hk_cutoff_exits_only_reconciled_owned_position(tmp_path):
    config = configs.load_config(CONFIG)
    session, = market.exchange_sessions(date(2026, 12, 10), date(2026, 12, 10), market.HK).values()
    cutoff = session.close - timedelta(minutes=14)
    trade = FakeTrade()
    runner = hk.Runner(client(trade), config, (SYMBOL,), tmp_path, "paper", clock=lambda: cutoff)
    runner.lots = {SYMBOL: 500}
    runner.journal.state["daily"]["halted"] = False
    signal = signals.Entry(SYMBOL, NOW, 20, 19.80, .2, .5, 10, signals.MarketRegime.TRENDING)
    runner.journal.submit(runner.broker, NOW, SYMBOL, "entry", 500, 20, signal)
    row, = runner.journal.orders.values()
    row.update(filled=500, status="Filled", average=20)
    trade.position = SimpleNamespace(symbol=SYMBOL, quantity=500, available_quantity=500)
    runner.manage_symbol(cutoff, session, True, False, SYMBOL, 500, None)
    assert trade.writes[-1][1]["order_type"] == runner.broker.api.OrderType.MO
    assert len(trade.writes) == 2


def test_quote_freshness_uses_receipt_time(tmp_path):
    config = configs.load_config(CONFIG)
    quote = SimpleNamespace(symbol=SYMBOL, timestamp=NOW + timedelta(seconds=20),
                            trade_status="TradeStatus.Normal", last_done=20)
    connection = client(FakeTrade())
    connection.quote = SimpleNamespace(quote=lambda symbols: [quote])
    runner = hk.Runner(connection, config, (SYMBOL,), tmp_path, "check",
                       clock=lambda: NOW + timedelta(seconds=21))
    assert runner.live_quotes() == {SYMBOL: 20}


def watch_rules(config, **overrides):
    return replace(screener.load_watch(screener.DEFAULT_WATCH_CONFIG, config), **overrides)


def test_watch_uses_prior_complete_session_and_skips_future_bar():
    day = date(2026, 12, 10)
    sessions = market.exchange_sessions(day - timedelta(days=3), day, market.HK)
    previous = screener.as_of_session(day, NOW, sessions)
    assert previous == date(2026, 12, 9)
    with pytest.raises(ValueError, match="not finalized"):
        screener.as_of_session(day, sessions[previous].close + timedelta(minutes=5), sessions)
    raw = [SimpleNamespace(timestamp=sessions[d].open, open=20, high=21, low=19, close=decimal,
                           volume=1000, turnover=60_000_000)
           for d, decimal in [(previous, 20), (day, 100)]]
    calls = []
    api = SimpleNamespace(Period=SimpleNamespace(Day="daily"),
                          AdjustType=SimpleNamespace(ForwardAdjust="adjusted"),
                          TradeSessions=SimpleNamespace(Intraday="regular"))
    quote = SimpleNamespace(candlesticks=lambda *args: calls.append(args) or raw)
    source = screener.DailyQuotes(quote, api, sessions, day)
    rows, excluded = source.adjusted(SYMBOL, previous, previous)
    assert calls == [(SYMBOL, "daily", 4, "adjusted", "regular")]
    assert list(rows) == [previous] and not excluded
    assert rows[previous][1] == 60_000_000
    both, bad = source.normalized(SYMBOL, raw, previous, day)
    assert list(both) == [previous] and bad == {day}


def test_watch_uses_date_range_for_older_replays():
    day = date(2026, 12, 10)
    end, begin = day - timedelta(days=30), day - timedelta(days=130)
    calls = []
    api = SimpleNamespace(Period=SimpleNamespace(Day="daily"),
                          TradeSessions=SimpleNamespace(Intraday="regular"))
    quote = SimpleNamespace(history_candlesticks_by_date=lambda *args: calls.append(args) or [])
    source = screener.DailyQuotes(quote, api, {}, day)
    assert source.last_candles(SYMBOL, begin, end, "adjusted") == []
    assert calls == [(SYMBOL, "daily", "adjusted", begin, end, "regular")]


def test_watch_retries_daily_request_timeout(monkeypatch):
    day = date(2026, 12, 10)
    api = SimpleNamespace(Period=SimpleNamespace(Day="daily"),
                          TradeSessions=SimpleNamespace(Intraday="regular"))
    delays = []
    monkeypatch.setattr(screener, "sleep", delays.append)
    outcomes = iter([TimeoutError(), ["bar"]])

    def candlesticks(*_):
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    quote = SimpleNamespace(candlesticks=candlesticks)
    source = screener.DailyQuotes(quote, api, {}, day)
    assert source.last_candles(SYMBOL, day - timedelta(days=1), day, "adjusted") == ["bar"]
    assert delays == [1]


def test_daily_quota_falls_back_and_reuses_yahoo_reference_close(monkeypatch):
    from investing_algorithm_framework.infrastructure.longbridge.history_fallback import YahooCandle

    day = date(2026, 12, 10)
    previous = day - timedelta(days=1)
    sessions = market.exchange_sessions(previous, day, market.HK)
    api = SimpleNamespace(Period=SimpleNamespace(Day="daily"),
                          AdjustType=SimpleNamespace(ForwardAdjust="adjusted", NoAdjust="raw"),
                          TradeSessions=SimpleNamespace(Intraday="regular"))
    primary_calls, yahoo_calls = [], []

    def no_quota(*args):
        primary_calls.append(args)
        error = RuntimeError("monthly quota")
        error.code = 301607
        raise error

    def yahoo(*args, **kwargs):
        yahoo_calls.append((args, kwargs))
        return [YahooCandle(sessions[previous].open, 19, 22, 18, 20, 1000, 21_000, 21)]

    monkeypatch.setattr(screener, "yahoo_candles", yahoo)
    quote = SimpleNamespace(candlesticks=no_quota)
    source = screener.DailyQuotes(quote, api, sessions, day)
    rows, _ = source.adjusted(SYMBOL, previous, previous)
    assert rows[previous][1] == 21_000
    assert source.reference(SYMBOL, previous) == 21
    assert source.yahoo_adjusted == {SYMBOL}
    assert len(primary_calls) == len(yahoo_calls) == 1


def test_watch_market_factors_prefer_hkd_turnover_and_enforce_board_lot():
    config = configs.load_config(CONFIG)
    venue = market.exchange_sessions(date(2026, 8, 1), date(2026, 12, 9), market.HK)
    days = list(venue)
    rows = {}
    for index, day in enumerate(days):
        s = venue[day]
        price = 10 + index / 10
        rows[day] = market.Bar(SYMBOL, s.open, s.close, price, price + 0.2, price - 0.2,
                               price, 100), 70_000_000
    factors = screener.build_factors(config, rows, days[-60:])
    assert factors.liquidity == 70_000_000
    benchmark = SimpleNamespace(strength=0.05)
    item = SimpleNamespace(name_hk="測試", lot_size=500, board="SecurityBoard.HKEquity",
                           exchange="SEHK", currency="HKD")
    rules = watch_rules(config)
    source = SimpleNamespace(adjusted=lambda *_: (rows, set()), reference=lambda *_: 15)
    record, accepted = screener.evaluate_candidate(
        config, rules, source, SYMBOL, item, "ETF", days[0], days[-1], days[-60:], benchmark,
    )
    assert accepted and record["one_lot_cost_hkd"] > 7500
    item.lot_size = 2000
    expensive, accepted = screener.evaluate_candidate(
        config, rules, source, SYMBOL, item, "ETF", days[0], days[-1], days[-60:], benchmark,
    )
    assert not accepted and expensive["status"] == "board_lot_over_position_budget"
    rows.pop(days[-2])
    assert screener.build_factors(config, rows, days[-60:]) is None


def test_watch_ranks_and_caps_sectors():
    config = configs.load_config(CONFIG)
    rules = watch_rules(config, max_symbols=2, max_per_sector=1, relative_strength_percentile=0.0)
    stats = {s: {"symbol": s, "sector": sector, "relative_strength": score, "efficiency": score,
                 "momentum": score, "average_turnover_hkd": score * 10**7}
             for s, sector, score in [("1.HK", "Bank", 5), ("2.HK", "Bank", 4), ("3.HK", "Tech", 3),
                                      ("4.HK", "Energy", 2)]}
    assert [r["symbol"] for r in screener.rank_watch(stats, rules)] == ["1.HK", "3.HK"]
    assert stats["2.HK"]["status"] == "sector_limit"
    assert stats["4.HK"]["status"] == "watch_size_limit"


def test_daily_watch_reuses_snapshot_and_blocks_stale_new_entries(tmp_path, monkeypatch):
    config = configs.load_config(CONFIG)
    rules = watch_rules(config)
    day, previous = date(2026, 12, 10), date(2026, 12, 9)
    sessions = market.exchange_sessions(previous, day + timedelta(days=1), market.HK)
    watch = screener.DailyWatch(tmp_path, config, rules, "quote-client")
    runs = []

    def publish(target, _now):
        runs.append(target)
        result = {"trade_date": target.isoformat(), "as_of": previous.isoformat(),
                  "policy": watch.key, "selected": [], "audit": []}
        watch.path(target).write_text(json.dumps(result), encoding="utf-8")
        return result

    monkeypatch.setattr(watch, "publish", publish)
    try:
        assert watch.get(NOW, sessions) == (None, "refreshing")
        watch.job.result(timeout=5)
        snapshot, status = watch.get(NOW, sessions)
        assert snapshot["selected"] == [] and status == "ready"
        assert watch.get(NOW, sessions)[1] == "ready" and runs == [day]
        assert watch.get(NOW + timedelta(days=1), sessions, refresh=False) == (None, "unavailable")
    finally:
        watch.close()


def test_removed_watch_name_remains_managed_without_new_entries(tmp_path, monkeypatch):
    config = configs.load_config(CONFIG)
    rules = watch_rules(config)
    old, new = "700.HK", SYMBOL
    current = {"as_of": "2026-12-09", "audit": [old, new], "counts": {},
               "coverage": "complete", "max_symbols": 100, "selected": [
        {"symbol": new, "relative_strength": 0.1, "average_turnover_hkd": 60_000_000},
    ]}
    watch = SimpleNamespace(rules=rules, get=lambda *_a, **_k: (current, "ready"), error=None)
    runner = hk.Runner(client(FakeTrade()), config, hk.DEFAULT_SYMBOLS, tmp_path, "paper",
                       clock=lambda: NOW, watch=watch)
    monkeypatch.setattr(hk, "board_lots", lambda _quote, symbols: dict.fromkeys(symbols, 100))
    runner.client.quote = object()
    runner.journal.orders["existing"] = {
        "symbol": old, "kind": "entry", "filled": 100, "status": "Filled", "order_id": "1",
    }
    day = NOW.astimezone(market.HK).date()
    runner.sessions = market.exchange_sessions(day, day, market.HK)
    runner.update_symbols(NOW, day)
    assert runner.entry_symbols == (new,) and set(runner.symbols) == {old, new}
    assert runner.universe.strength[new] == 0.1
    checked = {}
    monkeypatch.setattr(runner, "manage_symbol",
                        lambda _now, _session, _regular, can_enter, symbol, *_: checked.update({symbol: can_enter}))
    monkeypatch.setattr(runner, "risk_book", lambda *_: None)
    runner.journal.state["daily"].update(halted=False, loss_streak=0)
    runner.manage(NOW, runner.sessions[day], True, {}, {old: 100}, set(), set(), 1, 1)
    assert checked == {new: True, old: False}
    watch.get = lambda *_a, **_k: (None, "unavailable")
    runner.update_symbols(NOW, day)
    assert not runner.entry_symbols and runner.symbols == (old,)


def test_bad_watch_candle_does_not_block_another_symbol(tmp_path):
    config = configs.load_config(CONFIG)
    day = NOW.astimezone(market.HK).date()
    session, = market.exchange_sessions(day, day, market.HK).values()
    slot = session.open + timedelta(minutes=5)

    def quotes(symbol, *_):
        if symbol != SYMBOL:
            raise RuntimeError("test unavailable")
        return [SimpleNamespace(timestamp=session.open, open=20, high=21, low=19,
                                close=20, volume=100)]

    connection = client(FakeTrade())
    connection.quote = SimpleNamespace(candlesticks=quotes)
    runner = hk.Runner(connection, config, ("700.HK", SYMBOL), tmp_path, "check")
    runner.sessions = {day: session}
    try:
        runner.refresh_candles(slot, slot)
        wait(job for _, job in runner.candle_jobs.values())
        runner.refresh_candles(slot, slot)
        assert runner.candles[SYMBOL][0].end == slot
        assert not runner.candles.get("700.HK") and "700.HK" in runner.candle_errors
    finally:
        runner.close()


def test_full_market_uses_broker_list_and_does_not_prune_on_today_last_trade():
    config = configs.load_config(CONFIG)
    rules = watch_rules(config)
    api = SimpleNamespace(Market=SimpleNamespace(HK="HK"))
    day = NOW.astimezone(market.HK).date()
    previous = day - timedelta(days=1)
    names = [SYMBOL, "200.HK", "201.HK", "202.HK", "203.HK", "204.HK", "205.HK", "206.HK"]
    metadata = [SimpleNamespace(symbol=s, exchange="SEHK", currency="HKD",
                                lot_size=100, board="SecurityBoard.HKEquity", total_shares=100)
                for s in names]
    metadata[1].board = "SecurityBoard.HKWarrant"
    quotes = [
        SimpleNamespace(symbol=SYMBOL, timestamp=NOW, prev_close=20, last_done=20, turnover=5000),
        SimpleNamespace(symbol="201.HK", timestamp=NOW, prev_close=4, last_done=50, turnover=100),
        SimpleNamespace(symbol="202.HK", timestamp=NOW, prev_close=10, last_done=4, turnover=1000),
        SimpleNamespace(symbol="203.HK", timestamp=NOW, prev_close=500, last_done=10, turnover=1000),
        SimpleNamespace(symbol="204.HK", timestamp=NOW - timedelta(days=2), prev_close=3,
                        last_done=3, turnover=1000),
        SimpleNamespace(symbol="205.HK", timestamp=NOW - timedelta(days=1), prev_close=20,
                        last_done=3, turnover=1000),
        SimpleNamespace(symbol="206.HK", timestamp=NOW - timedelta(days=1), prev_close=3,
                        last_done=15, turnover=5000),
    ]
    broker = SimpleNamespace(security_list=lambda _: [SimpleNamespace(symbol=s) for s in names],
                             static_info=lambda _: metadata, quote=lambda _: quotes)
    audit, queue, counts = screener.market_candidates(
        broker, api, config, rules, day, previous, {SYMBOL}, lambda _: None,
    )
    assert counts == {"market_symbols": 8, "eligible_hkd_securities": 7}
    assert audit["200.HK"]["status"] == "ineligible_security"
    assert audit["201.HK"]["status"] == "snapshot_price_below_minimum"
    assert audit["203.HK"]["status"] == "snapshot_lot_over_position_budget"
    assert audit["205.HK"]["status"] == "snapshot_price_below_minimum"
    checked = {entry[0]: entry[3] for entry in queue}
    assert checked == {SYMBOL: 20, "202.HK": 10, "204.HK": None, "206.HK": 15}


def test_one_hundred_watch_names_can_load_without_blocking_the_runner(tmp_path):
    config = configs.load_config(CONFIG)
    rules = watch_rules(config, relative_strength_percentile=0)
    day = NOW.astimezone(market.HK).date()
    session, = market.exchange_sessions(day, day, market.HK).values()
    slot = session.open + timedelta(minutes=5)
    eligible = {f"{200 + i}.HK": {
        "symbol": f"{200 + i}.HK", "sector": "未分类", "relative_strength": i,
        "efficiency": i, "momentum": i, "average_turnover_hkd": i,
    } for i in range(102)}
    ranked = screener.rank_watch(eligible, rules)
    assert rules.max_symbols == len(ranked) == 100
    connection = client(FakeTrade())
    candle = SimpleNamespace(timestamp=session.open, open=20, high=21, low=19, close=20, volume=100)
    connection.quote = SimpleNamespace(candlesticks=lambda *_: [candle])
    runner = hk.Runner(connection, config, tuple(row["symbol"] for row in ranked), tmp_path, "check")
    runner.sessions = {day: session}
    try:
        runner.refresh_candles(slot, slot)
        assert len(runner.candle_jobs) == 100
        wait(job for _, job in runner.candle_jobs.values())
        runner.refresh_candles(slot, slot)
        assert len(runner.candles) == 100 and not runner.candle_jobs
    finally:
        runner.close()


def test_yahoo_warmup_requires_a_longbridge_signal_bar(tmp_path, monkeypatch):
    from investing_algorithm_framework.infrastructure.longbridge.history_fallback import YahooCandle

    config = configs.load_config(CONFIG)
    day = NOW.astimezone(market.HK).date()
    session, = market.exchange_sessions(day, day, market.HK).values()
    slot = session.open + timedelta(minutes=5)
    candle = YahooCandle(session.open, 20, 21, 19, 20, 100, 2000, 20)

    def no_quota(*_):
        error = RuntimeError("monthly quota")
        error.code = 301607
        raise error

    subscribed = []
    broker_bars = []
    connection = client(FakeTrade())
    connection.quote = SimpleNamespace(
        candlesticks=no_quota, subscribe_candlesticks=lambda *args: subscribed.append(args),
        realtime_candlesticks=lambda *_: broker_bars,
    )
    monkeypatch.setattr(hk, "yahoo_candles", lambda *_: [candle])
    decisions = SimpleNamespace(entry=None)
    monkeypatch.setattr(hk, "evaluate", lambda *args: {s: (slot, decisions) for s in args[1]})
    runner = hk.Runner(connection, config, (SYMBOL,), tmp_path, "check")
    runner.sessions = {day: session}
    try:
        runner.signals(slot, {})
        wait(job for _, job in runner.candle_jobs.values())
        runner.signals(slot, {})
        assert runner.candles[SYMBOL][-1].end == slot
        assert runner.warmup_days[SYMBOL] == day and SYMBOL not in runner.latest
        broker_bars.append(candle)
        now = slot + timedelta(seconds=21)
        runner.signals(now, {})
        wait(job for _, job in runner.candle_jobs.values())
        runner.signals(now, {})
        assert runner.latest[SYMBOL] == (slot, decisions)
        assert len(subscribed) == 1
    finally:
        runner.close()
