from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from investing_algorithm_framework.infrastructure.longbridge import history_fallback as fallback


def test_yahoo_hk_daily_keeps_turnover_on_raw_price_basis(monkeypatch):
    zone = ZoneInfo("Asia/Hong_Kong")
    start, end = date(2026, 12, 8), date(2026, 12, 9)
    index = pd.date_range(start, periods=3, tz=zone)
    frame = pd.DataFrame(
        [[20, 22, 19, 21, 1000, 10.5],
         [22, 23, 20, 22, 2000, 22],
         [100, 101, 99, 100, 8000, 100]],
        index=index, columns=["Open", "High", "Low", "Close", "Volume", "Adj Close"],
    )
    requests = []

    def ticker(symbol):
        assert symbol == "0700.HK"

        def history(**kwargs):
            requests.append(kwargs)
            return frame

        return SimpleNamespace(history=history, history_metadata={"currency": "HKD"})

    monkeypatch.setattr(fallback, "_ensure_yfinance", lambda: SimpleNamespace(Ticker=ticker))
    bars = fallback.yahoo_candles("700.HK", start, end, "1d", adjusted=True)
    assert [bar.close for bar in bars] == [10.5, 22]
    assert [bar.turnover for bar in bars] == [21_000, 44_000]
    assert [bar.reference_close for bar in bars] == [21, 22]
    assert requests[0]["end"] == "2026-12-10" and not requests[0]["auto_adjust"]
    assert fallback.yahoo_symbol("BRK.B.US/USD") == "BRK-B"
    assert fallback.yahoo_symbol("80700.HK") == "80700.HK"
    with pytest.raises(ValueError):
        fallback.yahoo_symbol("700.HK/USD")


def test_us_hourly_yahoo_aggregates_only_completed_exchange_buckets(monkeypatch):
    import investing_algorithm_framework.infrastructure.longbridge as longbridge

    zone = longbridge.NEW_YORK
    day = datetime.now(zone).date() - timedelta(days=2)
    opening = datetime.combine(day, datetime.min.time(), zone).replace(hour=9, minute=30)
    rows = [fallback.YahooCandle(opening + timedelta(hours=i), 100 + i, 105 + i,
                                95 + i, 101 + i, 10, 1010 + i, 101 + i)
            for i in range(4)]
    monkeypatch.setattr(fallback, "yahoo_candles", lambda *_: rows)
    monkeypatch.setattr(longbridge, "us_calendar", lambda *_: SimpleNamespace(
        trading_days=[day], half_trading_days=[]))
    bars = fallback.yahoo_us_intraday(None, "SPY.US", "2h", opening + timedelta(hours=3), 10)
    assert [(bar.timestamp, bar.open, bar.close, bar.volume) for bar in bars] == [
        (opening, 100, 102, 20)
    ]


def test_us_hourly_yahoo_recovers_half_day_tail_from_complete_quarters(monkeypatch):
    import investing_algorithm_framework.infrastructure.longbridge as longbridge

    zone = longbridge.NEW_YORK
    day = datetime.now(zone).date() - timedelta(days=2)
    opening = datetime.combine(day, datetime.min.time(), zone).replace(hour=9, minute=30)
    tail = opening + timedelta(hours=3)
    prior = fallback.YahooCandle(tail - timedelta(hours=1), 100, 104, 99, 102, 20, 2040, 102)
    quarters = [
        fallback.YahooCandle(tail, 102, 104, 101, 103, 15, 1545, 103),
        fallback.YahooCandle(tail + timedelta(minutes=15), 103, 106, 102, 104, 10, 1040, 104),
    ]
    calls = []

    def history(_symbol, start, end, interval):
        calls.append((start, end, interval))
        return quarters if interval == "15m" else [prior]

    monkeypatch.setattr(fallback, "yahoo_candles", history)
    monkeypatch.setattr(longbridge, "us_calendar", lambda *_: SimpleNamespace(
        trading_days=[], half_trading_days=[day]))
    close = tail + timedelta(minutes=30)
    assert fallback.yahoo_us_intraday(None, "V.US", "1h", close - timedelta(minutes=1), 10) == [prior]
    assert all(interval == "1h" for _, _, interval in calls)
    assert fallback.yahoo_us_intraday(None, "V.US", "1h", close, 10) == [
        prior, fallback.YahooCandle(tail, 102, 106, 101, 104, 25, 2585, 104),
    ]
    assert calls[-1] == (day, day, "15m")
    quarters.pop()
    assert fallback.yahoo_us_intraday(None, "V.US", "1h", close, 10) == [prior]


def test_live_us_warmup_keeps_the_current_signal_bar_from_longbridge(monkeypatch):
    import investing_algorithm_framework.infrastructure.longbridge as longbridge

    now = datetime.now(longbridge.NEW_YORK)
    latest = now - timedelta(hours=3)
    old = SimpleNamespace(timestamp=latest - timedelta(hours=1))
    yahoo_latest = SimpleNamespace(timestamp=latest)
    broker_latest = SimpleNamespace(timestamp=latest)
    requests = []

    def quota(*_):
        requests.append("Longbridge")
        error = RuntimeError("monthly quota")
        error.code = 301607
        raise error

    api = SimpleNamespace(
        Period=SimpleNamespace(Min_60="hourly"), AdjustType=SimpleNamespace(NoAdjust="raw"),
        TradeSessions=SimpleNamespace(Intraday="regular"),
    )
    monkeypatch.setattr(longbridge, "sdk", lambda: api)
    monkeypatch.setattr(longbridge, "latest_completed_us_bar", lambda *_: latest)
    monkeypatch.setattr(fallback, "yahoo_us_intraday", lambda *_: [old, yahoo_latest])
    client = longbridge.LongbridgeClient(yahoo_warmup=True)
    client.quote = SimpleNamespace(candlesticks=quota)
    monkeypatch.setattr(client, "subscribe_candlesticks", lambda *_: None)
    monkeypatch.setattr(client, "_backfill_candles", lambda *_: None)
    key = ("SPY.US", "1h")
    client._candles[key] = {}
    assert client.get_candlesticks(key[0], key[1], count=3) == [old]
    client._candles[key][latest] = (broker_latest, True)
    assert client.get_candlesticks(key[0], key[1], count=3) == [old, broker_latest]
    assert requests == ["Longbridge"]
