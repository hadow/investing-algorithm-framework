"""港股适配的离线验收。所有账户、报价和委托均为内存替身。"""

from datetime import date, timedelta
from decimal import Decimal
from importlib import import_module
from types import SimpleNamespace as Row
from unittest.mock import Mock

import pytest

from tests.test_asm_pro_us import PACKAGE, ENHANCED, config


hk = import_module(f"{PACKAGE}.hk.market")
cli = import_module(f"{PACKAGE}.hk.cli")
orders = import_module(f"{PACKAGE}.hk.orders")
data = import_module(f"{PACKAGE}.hk.data")
events = import_module(f"{PACKAGE}.data.events")
rank = import_module(f"{PACKAGE}.strategy.intraday_rank")
market = import_module(f"{PACKAGE}.market")
enhanced = import_module(f"{PACKAGE}.strategy.enhanced")
paths = import_module(f"{PACKAGE}.paths")
api = orders.sdk()
DAY = date(2026, 12, 21)
MIN = market.MINUTE
SESSIONS = hk.calendar(DAY)
SESSION = SESSIONS[DAY]
LOTS = {symbol: 100 for symbol in hk.load().universe.symbols}
LOTS.update({"5.HK": 400, "1299.HK": 200, "2800.HK": 500})


def test_market_boundaries_and_existing_profile():
    assert hk.DIRECTORY != paths.DIRECTORY
    assert config.load_config(ENHANCED).legacy_universe().config_hash().startswith("57fdb345")
    with pytest.raises(ValueError):
        hk.load(ENHANCED)
    with pytest.raises(ValueError):
        config.load_config(hk.DEFAULT_CONFIG)
    for code in ("AAPL.US", "0700.HK", "700", "../5.HK", "0.HK"):
        with pytest.raises(ValueError):
            hk.security(code)
    for options in ([], ["--authorize-asm-paper"], ["--authorize-asm-hk-paper", "--capital-hkd", "1"]):
        with pytest.raises(SystemExit) as error:
            cli.main(["run", "--env", "never-accessed", *options])
        assert error.value.code == 2


def test_half_day_and_staggered_sessions():
    assert cli.describe(hk.load(), SESSION)["trend_ends"] == ["14:30", "16:00"]
    half = date(2026, 12, 24)
    report = cli.describe(hk.load(), hk.calendar(half)[half])
    assert report["segments"] == [["09:30", "12:00"]]
    assert report["trend_ends"] == ["12:00"]
    with pytest.raises(ValueError):
        hk.calendar(date(2026, 12, 25))


def minute(t, symbol="700.HK", lag=0):
    end = t + MIN
    at = end + timedelta(seconds=lag)
    bar = market.Bar(symbol, t, end, 20, 21, 19, 20, 100, available_at=at, turnover=2000)
    return market.Observation(symbol, t, at, bar)


@pytest.mark.parametrize("missing", [False, True])
def test_lunch_has_no_synthetic_minutes_or_forward_data(missing):
    stream = events.MarketStream(hk.load(), {DAY: SESSION})
    assert len(stream.grid) == 330
    assert SESSION.break_start not in stream.grid
    assert SESSION.break_end in stream.grid
    bars = {}
    for t in sorted(stream.grid):
        if missing and t == SESSION.open + MIN:
            continue
        obs = minute(t)
        bars[obs.bar.end] = {obs.symbol: obs.bar}
        for event in stream.advance(obs.available_at, [obs]):
            if event.decision and event.decision.higher:
                assert event.decision.higher.end <= event.raw.start
    closed = stream.closed["700.HK"]
    assert len(closed[15]) == 22 - missing
    assert len(closed[240]) == 2 - missing
    assert len(closed[events.DAY]) == 1 - missing
    if not missing:
        assert closed[240][SESSION.break_end + 90 * MIN].volume == 24000
        assert closed[events.DAY][SESSION.close].volume == 33000
    result = rank.intraday(SESSION, SESSION.close, "700.HK", bars, {}, SESSION.close, 1)
    assert result["vwap"] == (None if missing else 20)


def test_prewarm_selection_and_confirmed_minute_batch():
    values = hk.load().model_dump()
    values["universe"]["symbols"] = ["700.HK"]
    profile = hk.HKConfig.model_validate(values)
    previous = list(SESSIONS.values())[:-1]
    rows = [[int(t.timestamp()), 20, 20.4, 19.6, 20, 1000000, 20000000] for day in previous
            for t, _, _ in data.buckets(day, 15)]
    snapshot = dict(day=str(DAY), config=profile.config_hash(), source="longbridge", adjustment="raw",
                    cutoff=previous[-1].close.isoformat(), lots={"700.HK": 100, "2800.HK": 500},
                    history={"700.HK": rows, "2800.HK": rows})
    signals = data.build(profile, SESSIONS, snapshot)
    assert signals.pool.symbols == ("700.HK",)
    assert signals.coverage()["700.HK"][240] >= 200
    inputs = [minute(SESSION.open + i * MIN, symbol, 2)
              for i in range(15) for symbol in signals.monitor]
    end = SESSION.open + 15 * MIN
    assert not list(signals.advance(inputs[:-1], end + timedelta(seconds=2)))
    # 最后一条更晚收到，不能把同一时间已处理的推送重新送入事件流。
    last = minute(SESSION.open + 14 * MIN, signals.monitor[-1], 3)
    batch, = signals.advance([last], end + timedelta(seconds=3))
    row = batch[2]["700.HK"]
    assert row["windows_ready"] and row["checks"]["spy_filter"]
    assert row["spy"]["symbol"] == "2800.HK"
    assert row["htf_end"] == previous[-1].close
    assert row["rvol"] == pytest.approx(0.0015)
    assert row["paper_at"] == last.available_at
    snapshot["history"]["700.HK"] = rows + [[int(SESSION.open.timestamp()), 20, 21, 19, 20, 100, 2000]]
    with pytest.raises(ValueError, match="越界"):
        data.build(profile, SESSIONS, snapshot)


def test_price_ladder_and_stamp_rounding():
    assert hk.tick(9.9, date(2026, 7, 31)) == 0.01
    assert hk.check_price(9.995, DAY) == 9.995
    assert hk.tick(20, DAY) == 0.01 and hk.tick(20.02, DAY) == 0.02
    with pytest.raises(ValueError):
        hk.check_price(20.01, DAY)
    assert hk.load().order_fee("buy", 10.01, 100) == pytest.approx(2.8008)


def plan(symbol):
    return enhanced.Candidate(symbol, SESSION.open, enhanced.Levels(20, 19.7, 21))


@pytest.fixture
def book(tmp_path):
    return orders.HKBook(hk.load(), tmp_path, SESSION, LOTS, "offline")


def test_board_lots_and_restart(book, tmp_path):
    first = book.reserve(plan("5.HK"), SESSION.open, book.equity)
    second = book.reserve(plan("700.HK"), SESSION.open, book.equity)
    assert (first.quantity, second.quantity) == (400, 700)
    assert book.snapshot()["pending_risk"] < 1500
    assert book.tranche("5.HK", Row(original=1600)) == 400
    for code in ("SPY.US", "2800.HK"):
        with pytest.raises(ValueError):
            book.reserve(plan(code), SESSION.open, book.equity)
    book.save()
    with pytest.raises(ValueError):
        orders.HKBook(hk.load(), tmp_path, SESSION, LOTS, "another")
    with pytest.raises(ValueError):
        orders.HKBook(hk.load(), tmp_path, SESSION, dict(LOTS, **{"5.HK": 200}), "offline")
    with pytest.raises(ValueError):
        orders.BrokerBook(config.load_config(ENHANCED), tmp_path, SESSION)


def fake_client(cash=100000):
    channel = Row(account_channel="lb_papertrading", positions=[Row(symbol="MSFT.US", quantity=3)])
    trade = Mock()
    trade.stock_positions.return_value = Row(channels=[channel])
    trade.today_orders.return_value = []
    trade.account_balance.return_value = [Row(cash_infos=[
        Row(currency="USD", available_cash=1000000), Row(currency="HKD", available_cash=cash)])]
    trade.submit_order.return_value = Row(order_id="fake-order")
    quote = Mock()
    quote.depth.return_value = Row(bids=[Row(price=19.99)], asks=[Row(price=20)])
    return Row(paper=True, trading_enabled=False, trade=trade, quote=quote)


def test_quote_after_decision_only_and_recovery(book, tmp_path):
    client = fake_client(6100)
    now = SESSION.open + timedelta(seconds=8)
    router = orders.HKRouter(client, book, SESSION, lambda: now)
    order = book.reserve(plan("700.HK"), SESSION.open, book.equity)
    client.trading_enabled = True
    router.send(order, SESSION.open, 20)
    client.trade.submit_order.assert_not_called()
    router.send(order, now, 20)
    router.send(order, now, 20)
    client.trade.submit_order.assert_called_once()
    request = client.trade.submit_order.call_args.kwargs
    assert request["submitted_quantity"] == 300
    assert request["order_type"] == api.OrderType.ELO
    assert request["remark"].startswith("ASMHK-")
    client.trading_enabled = False
    restored = orders.HKBook(hk.load(), tmp_path, SESSION, LOTS, "offline")
    router = orders.HKRouter(client, restored, SESSION, lambda: now)
    detail = Row(order_id="fake-order", symbol="700.HK", currency="HKD", side=api.OrderSide.Buy,
                 quantity=Decimal(300), executed_quantity=Decimal(100), executed_price=Decimal(20),
                 remark="foreign", charge_detail=None, updated_at=now, status=api.OrderStatus.PartialFilled)
    client.trade.order_detail.return_value = detail
    working = restored.working["700.HK"]
    with pytest.raises(ValueError):
        router.reconcile(working, recovery=True)
    detail.remark = request["remark"]
    router.reconcile(working, recovery=True)
    router.reconcile(working, recovery=True)
    assert restored.positions["700.HK"].shares == 100 and restored.frozen > 0
    detail.status = api.OrderStatus.Canceled
    router.reconcile(working, recovery=True)
    assert not restored.working and restored.frozen == 0
    client.trade.cancel_order.assert_not_called()


def test_hk_guardrails(book):
    client = fake_client(0)
    client.paper = False
    with pytest.raises(ValueError):
        orders.HKRouter(client, book, SESSION)
    client.paper = True
    now = SESSION.break_start
    router = orders.HKRouter(client, book, SESSION, lambda: now)
    buy = book.reserve(plan("700.HK"), SESSION.open, book.equity)
    client.trading_enabled = True
    with pytest.raises(ValueError):
        router.send(buy, now, 20)
    now = SESSION.open + timedelta(seconds=10)
    router.send(buy, now, 20)
    assert not book.working
    client.trade.submit_order.assert_not_called()
    client.trade.stock_positions.return_value.channels[0].account_channel = "real"
    with pytest.raises(RuntimeError):
        router.refresh()


def test_hk_metadata_and_quota_source():
    client = fake_client()
    wide = hk.load(hk.DEFAULT_CONFIG.with_name("hk_100.json"))
    lots = {s: LOTS.get(s, 100) for s in [*wide.universe.symbols, wide.universe.benchmark]}
    client.quote.trading_days.return_value = Row(trading_days=[DAY], half_trading_days=[])
    rows = [Row(symbol=s, currency="HKD", exchange="SEHK", board=api.SecurityBoard.HKEquity,
                lot_size=q) for s, q in lots.items()]
    client.quote.static_info.side_effect = lambda codes: [r for r in rows if r.symbol in codes]
    assert data.metadata(client, wide, SESSION) == lots
    assert client.quote.static_info.call_count == 3
    assert all(len(call.args[0]) <= 50 for call in client.quote.static_info.call_args_list)
    rows[0].currency = "USD"
    with pytest.raises(ValueError):
        data.metadata(client, hk.load(), SESSION)
    rows[0].currency = "HKD"
    client.quote.trading_days.return_value.half_trading_days = [DAY]
    with pytest.raises(ValueError):
        data.metadata(client, hk.load(), SESSION)
    quotes = data.Quotes(client=client, sleep=lambda _: None)
    quotes.yahoo_history = Mock(return_value=["fallback"])
    client.quote.history_candlesticks_by_date.side_effect = RuntimeError("301607")
    assert data.history_chunk(quotes, "700.HK", DAY, DAY) == (["fallback"], "yfinance")
    client.quote.history_candlesticks_by_date.side_effect = RuntimeError("403")
    with pytest.raises(data.QuoteError):
        data.history_chunk(quotes, "700.HK", DAY, DAY)
    quotes.yahoo_history.assert_called_once_with("700.HK", DAY, DAY, "15m")


def test_exit_and_cancellation_only_after_own_order_check(book):
    ledger = import_module(f"{PACKAGE}.engine.ledger")
    entry = book.reserve(plan("700.HK"), SESSION.open, book.equity)
    book.update(ledger.Report("fill", entry.id, SESSION.open, "fill", entry.quantity, 20))
    client = fake_client()
    positions = client.trade.stock_positions.return_value.channels[0].positions
    positions.append(Row(symbol="700.HK", quantity=700, available_quantity=700))
    now = SESSION.open + 2 * MIN
    router = orders.HKRouter(client, book, SESSION, lambda: now)
    client.trading_enabled = True
    sell = book.exit("700.HK", SESSION.open + MIN, "stop")
    router.send(sell, now, 19.99)
    request = client.trade.submit_order.call_args.kwargs
    assert request["side"] == api.OrderSide.Sell
    assert request["submitted_quantity"] == 700 and request["submitted_price"] == Decimal("19.99")
    router.expire_orders(now)
    client.trade.order_detail.return_value = Row(
        order_id="fake-order", symbol="700.HK", currency="HKD", side=api.OrderSide.Sell,
        quantity=Decimal(700), executed_quantity=Decimal(0), executed_price=None,
        remark=request["remark"], charge_detail=None, updated_at=now, status=api.OrderStatus.New)
    router.reconcile(sell)
    client.trade.cancel_order.assert_called_once_with("fake-order")
    assert book.working["700.HK"] is sell
    client.trade.order_detail.return_value.status = api.OrderStatus.Canceled
    router.reconcile(sell)
    assert book.working["700.HK"].id != sell.id
    client.trade.submit_order.assert_called_once()


def test_unknown_submission_is_not_retried(book):
    client = fake_client()
    now = SESSION.open + timedelta(seconds=10)
    router = orders.HKRouter(client, book, SESSION, lambda: now)
    buy = book.reserve(plan("700.HK"), SESSION.open, book.equity)
    client.trade.submit_order.side_effect = TimeoutError()
    client.trade.history_orders.return_value = []
    client.trading_enabled = True
    with pytest.raises(TimeoutError):
        router.send(buy, now, 20)
    router.send(buy, now, 20)
    client.trading_enabled = False
    with pytest.raises(ValueError, match="未知"):
        router.reconcile(buy, recovery=True)
    assert book.remote[buy.id]["uncertain"] and book.frozen > 0
    client.trade.submit_order.assert_called_once()


def test_prepare_verify_and_overnight_without_writes(tmp_path, monkeypatch):
    values = hk.load().model_dump()
    values["universe"]["symbols"] = ["700.HK"]
    profile = hk.HKConfig.model_validate(values)
    lots = {"700.HK": 100, "2800.HK": 500}
    client = fake_client()
    client.credential = Row(initialize=Mock(), client_id="test")
    monkeypatch.setattr(data, "metadata", lambda *args: lots)

    def candles(quotes, symbol, first, last):
        return [Row(timestamp=t, open=200, high=201, low=199, close=200,
                    volume=1000000, turnover=200000000)
                for d, day in SESSIONS.items() if first <= d <= last
                for t, _, _ in data.buckets(day, 15)], "longbridge"

    monkeypatch.setattr(data, "history_chunk", candles)
    folder = tmp_path / str(DAY)
    signals = data.prepare(client, profile, SESSIONS, folder)
    assert not signals.pool.selected
    assert signals.pool.excluded[0].reason == "lot_over_position_limit"
    assert cli.lot_warnings(profile, signals.pool.excluded, lots, 100000, 100000) == {
        "700.HK": {"lot": 100, "notional_hkd": 20000}}
    snapshot = data.verify_data(client, profile, SESSIONS, folder)
    yesterday = list(SESSIONS.values())[-2]
    old = orders.HKBook(profile, tmp_path / str(yesterday.date), yesterday, lots, data.digest("test"))
    candidate = enhanced.Candidate("700.HK", yesterday.open, enhanced.Levels(100, 99, 104))
    order = old.reserve(candidate, yesterday.open, old.equity)
    ledger = import_module(f"{PACKAGE}.engine.ledger")
    old.update(ledger.Report("fill", order.id, yesterday.open, "fill", order.quantity, 100))
    old.save()
    before = old.path.read_bytes()
    client.trade.stock_positions.return_value.channels[0].positions.append(
        Row(symbol="700.HK", quantity=order.quantity))
    router, _, _ = orders.open_account(client, profile, SESSIONS, snapshot, folder, apply=False)
    assert router.book.carried_from == str(yesterday.date)
    assert router.book.stale == {"700.HK"}
    assert router.book.positions["700.HK"].stop == 99
    assert router.book.positions["700.HK"].mark == 200
    assert old.path.read_bytes() == before and not router.book.path.exists()
    client.trade.submit_order.assert_not_called()
    client.trade.cancel_order.assert_not_called()
