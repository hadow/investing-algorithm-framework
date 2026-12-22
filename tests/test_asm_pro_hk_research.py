"""港股研究的离线测试。使用合成交易日和本地连接替身，不读 OAuth 或券商数据。"""

from importlib import import_module
from types import SimpleNamespace as Row
from unittest.mock import Mock

import pytest

from tests.test_asm_pro_hk import DAY, LOTS, MIN, SESSION, SESSIONS, api, hk, market, plan
from tests.test_asm_pro_us import PACKAGE


pool = import_module(f"{PACKAGE}.hk.pool")
history = import_module(f"{PACKAGE}.hk.history")
backtest = import_module(f"{PACKAGE}.hk.backtest")
isolation = import_module(f"{PACKAGE}.hk.isolation")


def selection_data():
    previous = list(SESSIONS.values())[-21:-1]
    settings = hk.load().model_dump()
    settings["universe"].update(symbols=["5.HK", "700.HK", "1299.HK", "9988.HK"], max_symbols=1)
    config = hk.HKConfig.model_validate(settings)
    closed = {}
    for symbol, price, amount, fraction in (
        ("5.HK", 50, 8e8, .03), ("700.HK", 20, 6e8, .001),
        ("1299.HK", 25, 4e8, .05), ("9988.HK", 21, 3e8, .03),
    ):
        daily = {}
        for day in previous:
            value = 9e9 if symbol == "9988.HK" and day == previous[-1] else amount
            daily[day.close] = market.Bar(symbol, day.open, day.close, price,
                                          price * (1 + fraction), price, price, 1e7,
                                          available_at=day.close, turnover=value)
        closed[symbol] = {pool.DAY: daily, 240: {previous[-1].close - i * MIN: 1 for i in range(200)}}
    return config, previous, Row(now=previous[-1].close, closed=closed)


def test_liquidity_not_distorted_by_one_spike_and_exclusions_before_top_n():
    config, previous, stream = selection_data()
    result = pool.select(config, DAY, previous, stream, LOTS)
    assert result.symbols == ("1299.HK",)
    assert {item.symbol: item.reason for item in result.excluded} == {
        "5.HK": "lot_over_position_limit", "700.HK": "volatility_out_of_range",
        "9988.HK": "outside_top_n"}
    assert result.selected[0].median_turnover == 4e8
    assert result.selected[0].atr_pct == pytest.approx(.05)


def test_daily_selection_cannot_read_late_or_future_data():
    config, previous, stream = selection_data()
    daily = stream.closed["1299.HK"][pool.DAY]
    today = market.Bar("1299.HK", SESSION.open, SESSION.close, 500, 501, 499, 500, 1,
                       available_at=SESSION.close)
    daily[SESSION.close] = today
    assert pool.select(config, DAY, previous, stream, LOTS).symbols == ("1299.HK",)
    daily[stream.now] = pool.replace(daily[stream.now], available_at=stream.now + MIN)
    assert pool.select(config, DAY, previous, stream, LOTS).symbols == ("9988.HK",)
    with pytest.raises(ValueError):
        pool.select(config, DAY, previous[1:] + [SESSION], stream, LOTS)


def test_hk_execution_strictly_later_and_board_lot_targets():
    book = backtest.HKLedger(hk.load(), LOTS)
    book.session(SESSION)
    execution = backtest.HistoricalExecution(book)
    buy = book.reserve(plan("700.HK"), SESSION.open, book.equity)
    execution.open_minute(SESSION.open, {"700.HK": 20})
    assert not buy.filled
    execution.open_minute(SESSION.open + MIN, {"700.HK": 20})
    assert buy.filled == 700
    p = book.positions["700.HK"]
    p.first = 20.319
    execution.open_minute(SESSION.open + 2 * MIN, {"700.HK": 20.4})
    assert p.tp1_sold == 200
    assert book.log[-1]["price"] == pytest.approx(20.30)
    assert not book.working


def test_offline_cache_detects_changed_content(tmp_path, monkeypatch):
    monkeypatch.setattr(history, "STUDY", tmp_path)
    row = Row(timestamp=SESSION.open, open=20, high=21, low=19, close=20, volume=10, turnover=200)
    monkeypatch.setattr(history, "history_chunk", lambda *a, **k: ([row], "longbridge"))
    original = history.chunk(object(), "700.HK", [SESSION], 1)
    assert original["missing"] == 329
    assert history.chunk(None, "700.HK", [SESSION], 1) == original
    file, = (tmp_path / "1m").glob("*.json")
    file.write_text(file.read_text().replace("longbridge", "yfinance"))
    with pytest.raises(ValueError):
        history.chunk(None, "700.HK", [SESSION], 1)
    with pytest.raises(ValueError):
        history.chunk(None, "5.HK", [SESSION], 1)


def connected():
    active = set()
    quote = Mock()
    quote.subscriptions.side_effect = lambda: [Row(symbol=s, candlesticks=[api.Period.Min_1]) for s in active]
    return Row(paper=True, trading_enabled=False, credential=Row(client_id="local"),
               quote=quote, subscribe_candlesticks=lambda s, _: active.add(s),
               subscribe=lambda symbols, _: active.update(symbols), close=active.clear)


@pytest.mark.parametrize("lose_subscription", [False, True])
def test_two_clients_and_hk_unsubscribe(monkeypatch, lose_subscription):
    us, hong = connected(), connected()
    monkeypatch.setattr(isolation, "account_state", lambda _: (100, {}, {}))
    monkeypatch.setattr(isolation.broker, "HKPaperBroker", lambda _: Row(positions=lambda: {}, cash=lambda: 0))
    if lose_subscription:
        close = hong.close
        hong.close = lambda: (close(), us.close())
        with pytest.raises(ValueError, match="退订"):
            isolation.check(us, hong, SESSION, "SPY.US", "2800.HK")
    else:
        report = isolation.check(us, hong, SESSION, "SPY.US", "2800.HK")
        assert report["usd_positive"] and not report["hkd_positive"]
        assert report["remaining_monthly_quota"] is None
        assert not report["trading_enabled"]


def test_probe_refuses_enabled_or_shared_context():
    us, hong = connected(), connected()
    hong.trading_enabled = True
    with pytest.raises(ValueError):
        isolation.check(us, hong, SESSION, "SPY.US", "2800.HK")
    with pytest.raises(ValueError):
        isolation.check(us, us, SESSION, "SPY.US", "2800.HK")
