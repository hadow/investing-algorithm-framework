"""单股评分只使用合成行情。本组测试不需要授权或任何券商连接。"""

from datetime import datetime, timedelta, timezone
from importlib import import_module
import json
from types import SimpleNamespace

import pytest

from tests.test_asm_pro_us import PACKAGE


api = import_module(f"{PACKAGE}.analysis.score")
history = import_module(f"{PACKAGE}.analysis.history")
cli = import_module(f"{PACKAGE}.cli")
market = import_module(f"{PACKAGE}.market")
hk = import_module(f"{PACKAGE}.hk.market")
AT = datetime(2026, 12, 22, 7, 44, tzinfo=timezone.utc)


@pytest.mark.parametrize("value, expected", [
    (" 0981.hk ", "981.HK"), ("00981.HK", "981.HK"), ("00005.HK", "5.HK"),
    ("700.HK", "700.HK"), ("aapl.us", "AAPL.US"),
])
def test_normalize_at_query_boundary_only(value, expected):
    assert history.normalize(value) == expected
    with pytest.raises(ValueError):
        hk.security("0981.HK")


@pytest.mark.parametrize("value", ["0000.HK", "981", "../981.HK", "X*.US", "0700.SZ", "700.HK.US/"])
def test_symbol_cannot_select_a_path(value):
    with pytest.raises(ValueError):
        history.normalize(value)


def test_hk_and_us_rr_ceiling_are_maximal_for_given_stop_and_target():
    for config in [api.load_hk(), api.load_config(api.DEFAULT_CONFIG)]:
        price = api.rr_ceiling(config, 45.5356, 49.1448, AT.date())
        step = .01 if config.calendar == "XNYS" else hk.tick(price, AT.date())
        assert api.net_space(price, 45.5356, 49.1448, config.fee_bps, min_rr=config.min_rr).passed
        assert not api.net_space(price + step, 45.5356, 49.1448, config.fee_bps, min_rr=config.min_rr).passed
        assert api.rr_ceiling(config, 45, None, AT.date()) is None
        assert api.rr_ceiling(config, 45, 44, AT.date()) is None


def test_merge_excludes_unfinished_and_off_grid_and_rejects_conflicts():
    start = AT.replace(minute=15)
    end = start + timedelta(minutes=15)
    grid, book = {start: end}, {}

    def candle(t, close):
        return [int(t.timestamp()), 49, 50, 48, close, 1000, None]

    history.merge([candle(start, 49), candle(end, 50), candle(start, 49)], "981.HK", grid, book)
    assert list(book) == [start]
    with pytest.raises(ValueError, match="行情冲突"):
        history.merge([candle(start, 50)], "981.HK", grid, book)


def test_complete_hk_history_uses_previous_closed_higher_bar_and_same_batch():
    sessions = history.calendar(api.HK, AT)
    bars = {}
    for session in sessions.values():
        for start, end, _ in history.buckets(session, 15):
            close = 48 + len(bars) % 30 * .02
            bars[start] = {symbol: market.Bar(symbol, start, end, close, close + .1,
                                               close - .1, close, 2000, available_at=end)
                           for symbol in ("981.HK", "2800.HK")}
    config = api.load_hk()
    row, prev = api.latest(config, "981.HK", sessions, bars, {}, AT)
    assert row["end"] == AT.replace(minute=30) and prev["end"] == row["start"]
    assert row["windows_ready"] and row["spread"] == row["score_long"] - row["score_short"]
    assert row["htf_end"] == AT.replace(hour=6, minute=30) <= row["start"]
    assert row["spy"]["end"] == row["end"]
    bars[row["start"]].pop("2800.HK")
    bars[row["end"]].clear()
    again, _ = api.latest(config, "981.HK", sessions, bars, {}, AT)
    assert again["spread"] == row["spread"]
    assert "spy_missing" in again["rejected"] and not again["candidate"]


def test_cache_only_never_connects_and_stale_signal_is_blocked(monkeypatch, capsys):
    def no_client(**kw):
        pytest.fail("离线查询不能创建长桥客户端")

    monkeypatch.setattr(history, "Quotes", no_client)
    sessions = history.calendar(api.HK, AT)
    monkeypatch.setattr(api, "calendar", lambda *args: sessions)
    monkeypatch.setattr(api, "now_utc", lambda: AT)
    stamp = AT.replace(minute=0)

    def cached(symbol, grid):
        assert max(grid.values()) == AT.replace(minute=30)
        return {stamp: market.Bar(symbol, stamp, grid[stamp], 48, 50, 47, 49, 1000,
                                  available_at=grid[stamp])}, {"longbridge"}

    monkeypatch.setattr(history, "hk_cache", cached)
    cli.main(["score", "0981.HK", "--json"])
    result = json.loads(capsys.readouterr().out)
    assert not result["latest"] and not result["technical_candidate"]
    assert "stale_bar" in result["rejected"] and result["levels"]["first"] is None
    assert result["symbol"] == "981.HK" and result["currency"] == "HKD"
    assert not result["trading_enabled"] and result["levels"]["rr_ceiling"] is None


def test_quote_request_frozen_before_next_close():
    day = AT.date()
    start = AT.replace(hour=15, minute=15)
    end = start + timedelta(minutes=15)
    quote = SimpleNamespace(broker_history=lambda *args: [
        SimpleNamespace(timestamp=t, open=10, high=12, low=9, close=11, volume=10, turnover=None)
        for t in (start, end)])
    book = {}
    source, count = history.refresh(quote, "AAPL.US", {day: None}, {start: end}, book, {})
    assert source == {"longbridge"} and count == 1
    assert list(book) == [start]
