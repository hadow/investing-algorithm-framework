"""港美股只读监控。使用合成行情和可推进的时钟，不访问外部服务。"""

from datetime import datetime, timedelta, timezone
from importlib import import_module
import json
from types import SimpleNamespace

import pytest

from tests.test_asm_pro_us import PACKAGE


api = import_module(f"{PACKAGE}.analysis.score")
watch = import_module(f"{PACKAGE}.analysis.watch")
history = import_module(f"{PACKAGE}.analysis.history")
cli = import_module(f"{PACKAGE}.cli")
AT = datetime(2026, 12, 22, 2, 0, 10, tzinfo=timezone.utc)
STEP = timedelta(minutes=15)


@pytest.mark.parametrize("zone, start, due", [
    (api.HK, "2026-12-22T11:59:59+08:00", "2026-12-22T12:00:10+08:00"),
    (api.HK, "2026-12-22T12:00:00+08:00", "2026-12-22T13:15:10+08:00"),
    (api.HK, "2026-12-22T16:00:00+08:00", "2026-12-23T09:45:10+08:00"),
    (api.NY, "2026-11-27T13:00:00-05:00", "2026-11-30T09:45:10-05:00"),
    (api.NY, "2026-03-06T16:00:00-05:00", "2026-03-09T09:45:10-04:00"),
])
def test_next_regular_close(zone, start, due):
    assert watch.next_check(datetime.fromisoformat(start), zone) == datetime.fromisoformat(due)


def frame(end, spread, candidate=False, bullish=False, rejected=()):
    return dict(start=end - STEP, end=end, spread=spread, windows_ready=True,
                candidate=candidate, rejected=rejected, spread_above_entry=spread > 12,
                spread_exit=spread < -4, htf_supertrend=40, htf_end=end - STEP,
                htf_supertrend_bullish=bullish)


def test_score_cross_is_distinct_from_rr_and_full_entry():
    a, b = frame(AT, 12), frame(AT + STEP, 14, rejected=["rr_below_min"])
    c, d = frame(AT + 2 * STEP, 14, True), frame(AT + 3 * STEP, 15, True)
    assert watch.changes([a, b], dict(latest=True, technical_candidate=False)) == ["spread_entry"]
    report = dict(latest=True, technical_candidate=True)
    assert watch.changes([b, c], report) == ["entry_opportunity"]
    assert not watch.changes([c, d], report)


def test_exit_and_higher_reversal_only_once_per_change():
    a, b = frame(AT, -4, bullish=True), frame(AT + STEP, -5)
    report = dict(latest=True, technical_candidate=False)
    assert watch.changes([a, b], report) == ["spread_exit", "htf_bearish"]
    c = frame(AT + 2 * STEP, -6, bullish=True)
    assert watch.changes([b, c], report) == ["htf_bullish"]
    c["htf_end"] = b["htf_end"]
    assert not watch.changes([b, c], report)


@pytest.mark.parametrize("issue", ["gap", "unready", "stale", "missing", "warmup", "nan"])
def test_incomplete_comparison_never_creates_an_event(issue):
    a, b = frame(AT, 12), frame(AT + STEP, 14, True, True)
    if issue == "gap":
        a["end"] -= STEP
    if issue == "unready":
        b["windows_ready"] = False
    if issue == "missing":
        b["rejected"] = ["spy_missing"]
    if issue == "warmup":
        a["rejected"] = ["spy_warmup"]
    if issue == "nan":
        a["spread"] = float("nan")
    assert not watch.changes([a, b], dict(latest=issue != "stale", technical_candidate=True))


def simulate(symbol, now, env, *, recent, memory):
    assert symbol == "981.HK" and env is None
    end = now.replace(second=0, microsecond=0)
    for index in range(7, -1, -1):
        recent.append(frame(end - index * STEP, 10 if index else 13, candidate=index == 0))
    return dict(symbol=symbol, checked_at=now.isoformat(), latest=True, rejected=[],
                as_of=end.astimezone(api.HK).isoformat(), expected_end=end.isoformat(),
                spread=13, technical_candidate=True, htf_bullish=False, trading_enabled=False)


def test_watch_json_cli_retries_missing_benchmark_and_blocks_revised_cross(monkeypatch, capsys):
    ticks = [AT]

    def analyze(*args, **kwargs):
        result = simulate(*args, **kwargs)
        if args[1] == AT:
            result.update(technical_candidate=False, rejected=["spy_missing"])
        return result

    monkeypatch.setattr(api, "analyze", analyze)
    monkeypatch.setattr(api, "now_utc", lambda: ticks[-1])
    monkeypatch.setattr(watch.time, "sleep", lambda s: ticks.append(ticks[-1] + timedelta(seconds=s)))
    cli.main(["score", "0981.HK", "--watch", "--iterations", "2", "--json"])
    first, second = map(json.loads, capsys.readouterr().out.splitlines())
    assert first["events"] == ["spread_entry", "entry_opportunity"]
    assert first["checked_at"] == (AT + watch.GRACE).isoformat()
    assert len(first["recent"]) == 6
    assert first["next_check"] == (AT + STEP).astimezone(api.HK).isoformat()
    assert second["checked_at"] == (AT + STEP).isoformat()
    assert second["comparison_revised"] and not second["events"]
    assert second["next_check"] is None and not second["trading_enabled"]


def test_persistent_lag_is_bounded_and_has_no_events(monkeypatch):
    waits = []

    def delayed(*args, **kwargs):
        report = simulate(*args, **kwargs)
        report.update(latest=False, technical_candidate=False, rejected=["stale_bar"])
        return report

    monkeypatch.setattr(watch.time, "sleep", waits.append)
    report = watch.snapshot("981.HK", None, {}, api.HK, delayed, lambda: AT)
    assert waits == [10, 10] and not report["events"]


def test_network_error_is_reported_without_an_old_signal_but_credentials_fail():
    def fail(*args, **kwargs):
        raise api.QuoteError(error)

    error = "network"
    report = watch.snapshot("981.HK", None, {}, api.HK, fail, lambda: AT)
    assert report["error"] == error and report["events"] == [] and not report["trading_enabled"]
    error = "credentials"
    with pytest.raises(api.QuoteError):
        watch.snapshot("981.HK", None, {}, api.HK, fail, lambda: AT)


@pytest.mark.parametrize("args", [["--iterations", "3"], ["--watch", "--iterations", "0"]])
def test_invalid_iterations(args):
    with pytest.raises(SystemExit, match="2"):
        api.main(["0981.HK", *args])


def test_stop_watch_during_sleep(monkeypatch, capsys):
    def stop(seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(api, "analyze", simulate)
    monkeypatch.setattr(api, "now_utc", lambda: AT)
    monkeypatch.setattr(watch.time, "sleep", stop)
    assert api.main(["0981.HK", "--watch", "--json"]) is None
    assert json.loads(capsys.readouterr().out)["next_check"]


def test_offline_engine_replays_only_bars_closed_at_each_check(monkeypatch, capsys):
    ticks = [AT]

    def cached(name, grid):
        book = {}
        for start, end in grid.items():
            price = 48 + len(book) % 30 * .02
            book[start] = history.Bar(name, start, end, price, price + .1, price - .1,
                                      price, 2000, available_at=end)
        return book, {"longbridge"}

    monkeypatch.setattr(history, "hk_cache", cached)
    monkeypatch.setattr(history, "Quotes", lambda **kw: pytest.fail("离线监控不得连接券商"))
    monkeypatch.setattr(api, "now_utc", lambda: ticks[-1])
    monkeypatch.setattr(watch.time, "sleep", lambda s: ticks.append(ticks[-1] + timedelta(seconds=s)))
    cli.main(["score", "0981.HK", "--watch", "--iterations", "2", "--json"])
    first, second = map(json.loads, capsys.readouterr().out.splitlines())
    for i, report in enumerate((first, second)):
        cutoff = AT + i * STEP - watch.GRACE
        assert report["latest"] and report["windows_ready"]
        assert datetime.fromisoformat(report["as_of"]) == cutoff
        assert datetime.fromisoformat(report["htf_end"]) <= cutoff - STEP
        assert not report["trading_enabled"]
        assert report["recent"][-1]["spread"] == report["spread"]
    assert second["recent"][:-1] == first["recent"][1:]
    assert not second.get("comparison_revised")


def test_online_watch_reuses_past_sessions_only_and_closes_each_client(monkeypatch):
    now = AT.replace(hour=16)
    sessions = history.exchange_sessions(now.date() - timedelta(days=1), now.date(), api.NY)
    yesterday, today = sessions.values()
    calls, closed, memory = [], [], {}

    class Client:
        def broker_history(self, symbol, interval, first, last):
            calls.append((symbol, first, last))
            return [SimpleNamespace(timestamp=s.open, open=10, high=12, low=9,
                                    close=10 + len(closed), volume=10, turnover=None)
                    for s in sessions.values() if first <= s.date <= last]

        def close(self):
            closed.append(True)

    monkeypatch.setattr(history, "Quotes", lambda **kwargs: Client())
    monkeypatch.setattr(history, "us_cache", lambda *args: ({}, set()))
    for index in range(2):
        bars, _, coverage, _ = history.read("AAPL.US", "SPY.US", sessions, now + index * STEP,
                                            "env", memory=memory)
        assert coverage["AAPL.US"]["cached"] == 0
        assert coverage["AAPL.US"]["reused"] == index
        assert bars[yesterday.open]["AAPL.US"].close == 10
        assert bars[today.open]["SPY.US"].close == 10 + index
    assert len(closed) == 2
    assert calls == [(name, first, today.date) for first in sessions for name in ("AAPL.US", "SPY.US")]
