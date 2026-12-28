"""独立订单流验收。所有测试都使用合成行情，不连接券商。"""

from datetime import datetime, timedelta, timezone
from importlib import import_module
import json
from types import SimpleNamespace as NS

import pytest

from tests.test_asm_pro_us import PACKAGE


MODULE = PACKAGE + ".analysis.order_flow"
cli = import_module(MODULE + ".cli")
metrics = import_module(MODULE + ".metrics")
feed = import_module(MODULE + ".feed")
OPEN = datetime(2026, 12, 23, 14, 30, tzinfo=timezone.utc)
SYMBOL = "AAPL.US"


def stamp(seconds=0):
    return (OPEN + timedelta(seconds=seconds)).isoformat()


def start(*symbols, offset=0):
    return dict(kind="start", schema=1, source="longbridge_push", at=stamp(offset),
                symbols=list(symbols) or [SYMBOL])


def stop(seconds, ready=0):
    return dict(kind="stop", at=stamp(seconds), ready=stamp(ready), interrupted=False)


def depth(t, bid="99", ask="101", symbol=SYMBOL):
    return dict(kind="depth", symbol=symbol, at=stamp(t), bid=bid, ask=ask,
                bid_size=100, ask_size=200)


def trade(t, price, direction="Neutral", size=10, session="Intraday"):
    return dict(time=stamp(t), price=str(price), direction=direction, volume=size,
                session=session, trade_type="")


def trades(t, *rows, symbol=SYMBOL, sequence=None):
    return dict(kind="trades", symbol=symbol, at=stamp(t), rows=list(rows), sequence=sequence)


def candle(t, volume, delay=1):
    return dict(kind="candle", symbol=SYMBOL, at=stamp(t + 60 + delay),
                time=stamp(t), volume=volume)


def run(events, symbol=SYMBOL):
    stream = cli.Stream()
    for event in events:
        stream.push(event)
    return stream.report()["symbols"][symbol]


def series(prices, side=1):
    for i, value in enumerate(prices):
        t = 60 * i
        yield depth(t + 1, str(value if side < 0 else value - 1),
                    str(value if side > 0 else value + 1))
        yield trades(t + 2, trade(t + 2, value, "Neutral"))
        yield candle(t, 10)


def test_side_inference_keeps_identical_prints_and_unknown_volume():
    same = trade(2, 101, "Down", 7)
    result = run([start(), depth(1), trades(2, same, same, trade(2, 99, "Up", 3),
                  trade(2, 100, size=2), trade(2, "100.001", size=1)),
                  candle(0, 20), stop(70)])
    bar = result["bars"][0]
    assert (bar["tick_cvd"], bar["cvd"]) == (-11, 12)
    assert (bar["buy"], bar["sell"], bar["unknown"]) == (15, 3, 2)
    assert bar["imbalance"] == round(12 / 18, 8)
    assert result["book_share"] == result["classified_share"] == 0.9
    assert result["stats"]["direction_conflicts"] == 3
    assert result["stats"]["unsequenced_batches"] == 1
    assert result["verified_minutes"] == 1


def test_no_lookahead_stale_crossed_and_same_second_books():
    result = run([start(), depth(1), depth(2, "105", "106"),
                  trades(3, trade(2, 102)), depth(4, "101", "100"),
                  trades(5, trade(5, 101)), trades(8, trade(8, 99, "Up")),
                  trades(9, trade(10, 100)), trades(11, trade(2, 101)),
                  candle(0, 40), stop(70)])
    assert result["method_volume"] == {"ask": 20, "invalid": 10, "stale": 10}
    assert result["stats"]["future_trade"] == result["stats"]["out_of_order"] == 1
    assert result["bars"][0]["close"] == "99"
    assert result["bars"][0]["cvd"] == 30


def test_no_inter_symbol_leakage_no_invented_side():
    events = [start(SYMBOL, "MSFT.US"), depth(1, symbol="MSFT.US"),
              trades(2, trade(2, 101)), candle(0, 10), stop(70)]
    result = run(events)
    assert result["bars"][0]["imbalance"] is None
    assert "no_book_evidence" in result["bars"][0]["flags"]
    assert run(events, "MSFT.US")["status"] == "no_regular_trades"


def test_coverage_sequence_and_time_boundaries():
    result = run([start(offset=1), trades(2, trade(0, 101), trade(2, 101, session="Post")),
                  depth(3), trades(4, trade(4, 102), sequence=1),
                  trades(5, trade(4, 102), sequence=1), trades(6, trade(5, 102), sequence=3),
                  candle(0, 19), candle(0, 20, 2), trades(70, trade(59, 90, "Down")),
                  trades(70.1, trade(59, 100)), candle(0, 30, 11), stop(75, ready=1)])
    for key in ("before_capture", "outside_session", "duplicate_or_old_batch",
                "late_trade", "late_candle", "sequence_gap"):
        assert result["stats"][key] == 1
    assert result["bars"][0]["volume"] == 30
    assert set(result["bars"][0]["flags"]) >= {
        "sequence_gap", "partial_start", "volume_mismatch", "candle_conflict",
    }
    assert "unsealed" in result["bars"][1]["flags"]


@pytest.mark.parametrize("side,prices,expected", [
    (1, [104, 103, 102, 101], "bullish"), (-1, [101, 102, 103, 104], "bearish"),
    (1, [101, 102, 103, 104], None),
])
def test_confirmed_divergence_only_on_contiguous_verified_windows(side, prices, expected):
    events = [start(), *series(prices, side)]
    result = run([*events, stop(250)])
    assert result["bars"][3]["divergence"] == expected
    assert run([*events, stop(249)])["bars"][3]["divergence"] is None
    events[6]["volume"] = 11
    assert run([*events, stop(250)])["bars"][3]["divergence"] is None


def test_windows_21_mean_and_late_data_cannot_rewrite_sealed_bars():
    events = [start(), *series(range(121, 100, -1))]
    original = run([*events, stop(1270)])["bars"]
    revised = run([*events, trades(1271, trade(1259, 105, "Down")),
                   candle(1200, 20, 12), stop(1273)])["bars"]
    assert original == revised
    assert original[19]["deviation_21"] is None
    assert original[20]["deviation_21"] == 100
    assert [bar["cvd"] for bar in original if bar["minutes"] == 5][:4] == [50, 100, 150, 200]
    assert [bar["delta"] for bar in original if bar["minutes"] == 15][0] == 150


def test_early_close_and_reset():
    tomorrow = 86400
    close = tomorrow + 210 * 60
    result = run([start(), depth(1), trades(2, trade(2, 101)),
                  depth(tomorrow + 1), trades(tomorrow + 2, trade(tomorrow + 2, 99)),
                  trades(close, trade(close, 101)), stop(close + 10)])
    regular = [bar for bar in result["bars"] if bar["minutes"] == 1]
    assert len(regular) == 390 + 210
    assert regular[389]["cvd"] == 10 and regular[390]["cvd"] == -10
    assert result["stats"]["outside_session"] == 1


def test_offline_archive_replay_no_credentials_and_no_mixing(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("回放不得创建行情上下文")
    monkeypatch.setattr(feed, "Quotes", forbidden)
    events = [start(), dict(kind="sample", at=stamp(), symbol=SYMBOL,
                            rows=[trade(2, 101, "Up")]), *series([104, 103, 102, 101]), stop(250)]
    path = tmp_path / "events.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    report = cli.replay(path)
    result = report["symbols"][SYMBOL]
    assert result["sample_only"]["count"] == 1 and result["stats"]["volume"] == 40
    assert result["bars"][3]["tick_cvd"] == 0
    ticks = tmp_path / "ticks.jsonl"
    assert cli.main(["replay", "--input", str(path), "--ticks", str(ticks)]) == 0
    rows = [json.loads(line) for line in ticks.read_text().splitlines()]
    assert [row["cvd"] for row in rows] == [10, 20, 30, 40]
    assert all(row["side"] == 1 and row["method"] == "ask" for row in rows)
    assert cli.main(["replay", "--input", str(path), "--ticks", str(ticks)]) == 1
    assert json.loads((tmp_path / "replay.json").read_text()) == report
    (tmp_path / "report.json").write_text("{}")
    assert cli.main(["replay", "--input", str(path)]) == 1


def test_incomplete_clock_reversal_and_invalid_prints():
    stream = cli.Stream()
    stream.push(start())
    stream.push(depth(2))
    with pytest.raises(ValueError):
        stream.push(depth(1))
    with pytest.raises(ValueError):
        stream.report()
    result = run([start(), trades(2, trade(1, "NaN"), trade(1, 101, size=-1)),
                  candle(0, 0, -1), stop(70)])
    assert result["stats"]["invalid_trade"] == 2
    assert result["stats"]["premature_candle"] == 1
    assert result["book_share"] is None


def test_live_health_reports_activity_and_excludes_premarket_depth():
    stream = cli.Stream()
    for event in [start(offset=-10), depth(-1), trades(1, trade(1, 101)),
                  depth(2), trades(3, trade(3, 99, "Up", 15))]:
        stream.push(event)
    flow = stream.flows[SYMBOL]
    status = flow.health(OPEN + timedelta(seconds=5))
    assert status["last_received_seconds"] == {"trades": 2, "depth": 3}
    assert status["regular_session"]
    assert status["cvd"] == -15 and status["tick_cvd"] == 15
    assert status["imbalance"] == -1 and status["book_share"] == 0.6
    assert flow.health(OPEN + timedelta(days=1))["cvd"] is None


def test_read_only_boundary_and_redacted_failures(monkeypatch, capsys, tmp_path):
    class Client:
        @property
        def quote(self):
            raise RuntimeError("do-not-log-token")

        @property
        def trade(self):
            pytest.fail("禁止访问交易上下文")

    closed = []
    def quotes(*, live, env):
        assert live
        return NS(client=Client(), close=lambda: closed.append(True))

    monkeypatch.setattr(feed, "Quotes", quotes)
    monkeypatch.setattr(feed, "sdk", lambda: NS())
    assert cli.main(["collect", "--symbols", SYMBOL, "--output", str(tmp_path)]) == 1
    assert closed == [True] and "do-not-log-token" not in capsys.readouterr().out
    with pytest.raises(SystemExit):
        cli.main(["collect", "--symbols", SYMBOL, "--sample-count", "1001"])
    with pytest.raises(SystemExit):
        cli.main(["collect", "--symbols", "0981.HK"])


def test_bounded_queue_marks_overflow_and_malformed_once(monkeypatch):
    monkeypatch.setattr(feed, "now_utc", lambda: OPEN + timedelta(seconds=45))
    inbox = feed.Inbox([SYMBOL], capacity=1)
    send = inbox.callback("depth")
    send(SYMBOL, NS())
    send(SYMBOL, NS())
    events = list(inbox.read(None, 0))
    send(SYMBOL, NS(bids=[], asks=[]))
    events.extend(inbox.read(None, 0))
    assert [event["kind"] for event in events] == ["malformed", "loss", "depth"]
    result = run([start(), *series([100]), stop(70)])
    assert result["verified_minutes"] == 1
    result = run([start(), *list(series([100]))[:2], *events, candle(0, 10), stop(70)])
    assert result["verified_minutes"] == 0
    assert set(result["bars"][0]["flags"]) == {"malformed", "loss"}


def test_sdk_callbacks_and_cleanup(monkeypatch):
    api = NS(TradeDirection=NS(Up=1, Down=2, Neutral=0), TradeSession=NS(Intraday=0),
             SubType=NS(Trade="trade", Depth="depth"), TradeSessions=NS(Intraday=0),
             Period=NS(Min_1="1m"))
    calls = []
    callbacks = {}
    def subscribe(symbols, types):
        calls.append((symbols, types))
        callbacks["depth"](SYMBOL, NS(bids=[NS(position=1, price=99, volume=10)],
                                      asks=[NS(position=1, price=101, volume=20)]))
        item = NS(timestamp=OPEN, price=100, volume=2, direction=1, trade_type="", trade_session=0)
        callbacks["trades"](SYMBOL, NS(trades=[item]))
        for confirmed in (False, True):
            callbacks["candle"](SYMBOL, NS(is_confirmed=confirmed, period="1m",
                                            candlestick=NS(timestamp=OPEN, volume=2)))

    ctx = NS(set_on_depth=lambda cb: callbacks.update(depth=cb),
             set_on_trades=lambda cb: callbacks.update(trades=cb),
             set_on_candlestick=lambda cb: callbacks.update(candle=cb),
             subscribe=subscribe, unsubscribe=lambda *args: calls.append("unsubscribed"),
             subscribe_candlesticks=lambda *args: [], unsubscribe_candlesticks=lambda *args:
             calls.append("candle_removed"))
    quotes = NS(client=NS(quote=ctx), _call=lambda fn: fn())
    monkeypatch.setattr(feed, "now_utc", lambda: OPEN)
    events = []
    feed.subscribe(quotes, api, [SYMBOL], 0, events.append, lambda: None)
    assert [e["kind"] for e in events] == ["start", "depth", "trades", "candle", "stop"]
    assert events[2]["rows"][0]["direction"] == "Up"
    assert calls == [([SYMBOL], ["trade", "depth"]), "candle_removed", "unsubscribed"]
    ctx.subscribe_candlesticks = lambda *args: 1 / 0
    with pytest.raises(ZeroDivisionError):
        feed.subscribe(quotes, api, [SYMBOL], 0, events.append, lambda: None)
    assert calls[-1] == "unsubscribed"
