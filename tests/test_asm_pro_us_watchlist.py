"""自选股批次、动态排名及提醒。全部使用本地合成数据和可控时钟。"""

from datetime import datetime, timedelta, timezone
from importlib import import_module
import json
from types import SimpleNamespace

import pytest

from tests.test_asm_pro_us import PACKAGE


board = import_module(f"{PACKAGE}.analysis.watchlist")
watch = import_module(f"{PACKAGE}.analysis.watch")
score = import_module(f"{PACKAGE}.analysis.score")
history = import_module(f"{PACKAGE}.analysis.history")
cli = import_module(f"{PACKAGE}.cli")
AT = datetime(2026, 12, 22, 2, 0, 10, tzinfo=timezone.utc)
STEP = timedelta(minutes=15)


def test_file_and_cli_merge_normalize_before_deduplication(tmp_path):
    path = tmp_path / "list.txt"
    path.write_text("# 自选\n0981.hk,0700.HK # 备注\naapl.us MSFT.US\n", encoding="utf-8-sig")
    assert board.groups(["981.HK", "AAPL.US"], path) == {
        board.HK: ["981.HK", "700.HK"], board.NY: ["AAPL.US", "MSFT.US"],
    }


@pytest.mark.parametrize("args", [[], ["0981.HK", "X*.US"], ["0981.HK", "--top", "0"],
                                  ["AAPL.US", "--sort", "price"]])
def test_reject_bad_list_before_network(monkeypatch, args):
    monkeypatch.setattr(history, "Quotes", lambda **kw: pytest.fail("参数错误不得联网"))
    with pytest.raises(SystemExit, match="2"):
        cli.main(["score", *args, "--source", "longbridge"])


def item(name, spread=10, change=2, rr=1.5, **kw):
    row = dict(symbol=name, spread=spread, spread_change=change, levels=dict(rr=rr),
               windows_ready=True, rejected=[], latest=True, events=[], config_hash="a",
               as_of="t2", recent=[dict(as_of="t1"), dict(as_of="t2")])
    return row | kw


@pytest.mark.parametrize("sort, order", [
    ("spread", ["B", "A", "C", "D"]), ("change", ["C", "B", "A", "D"]),
    ("rr", ["D", "A", "C"]),
])
def test_ranking_has_stable_ties_and_never_invents_missing_rr(sort, order):
    rows = dict(D=item("D", 4, 1, 3), B=item("B", 10, 3, None),
                C=item("C", 5, 4, 1.5), A=item("A", 10, 2, 1.5))
    result = board.rank(rows, sort, None, {})
    assert [r["symbol"] for r in result["ranking"]] == order
    assert all(r["rank_change"] is None for r in result["ranking"])
    if sort == "rr":
        assert result["excluded"][0]["reason"] == "no_rr"
    tied = board.rank(dict(B=item("B"), A=item("A")), sort, None, {})
    assert tied["ranking"][0]["symbol"] == "A"


def test_rank_delta_uses_full_previous_list_and_alerts_are_not_cut_by_top():
    prior = dict(A=item("A", as_of="t1", rank=2), B=item("B", as_of="t1", rank=1))
    rows = dict(A=item("A", 20), B=item("B", -6, events=["spread_exit"]))
    result = board.rank(rows, "spread", 1, prior)
    assert result["ranked_count"] == 2 and result["ranking"] == [rows["A"]]
    assert rows["A"]["rank_change"] == 1 and rows["B"]["rank_change"] == -1
    assert result["alerts"] == [dict(symbol="B", as_of="t2", events=["spread_exit"])]
    rows["A"]["spread_change"] = None
    result = board.rank(rows, "change", 1, prior)
    assert result["excluded"][0]["reason"] == "no_change"


def test_invalid_stale_and_unaligned_data_do_not_rank_or_alert():
    rows = dict(A=item("A", latest=False), B=item("B", rejected=["spy_missing"]),
                C=item("C", windows_ready=False), D=item("D", rejected=["benchmark_only"]),
                E=item("E", error="network"))
    for row in rows.values():
        row["events"] = ["spread_entry"]
    result = board.rank(rows, "spread", None, {})
    assert not result["alerts"] and not result["ranking"]
    assert [r["reason"] for r in result["excluded"]] == [
        "stale_bar", "spy_missing", "no_score", "benchmark_only", "network"]


def test_loss_of_another_symbol_does_not_create_a_fake_rise():
    prior = dict(A=item("A", as_of="t1", rank=2), B=item("B", as_of="t1", rank=1))
    rows = dict(A=item("A"), B=item("B", latest=False))
    result = board.rank(rows, "spread", None, prior)
    assert result["ranking"][0]["rank"] == 1 and rows["A"]["rank_change"] is None


def test_sign_flip_is_independent_of_thresholds_and_not_repeated():
    def frame(end, spread):
        return dict(start=end - STEP, end=end, windows_ready=True, spread=spread, rejected=[],
                    spread_above_entry=False, spread_exit=False, candidate=False)

    a, b, c = frame(AT, -1), frame(AT + STEP, 1), frame(AT + 2 * STEP, -2)
    report = item("981.HK", technical_candidate=False)
    assert watch.changes([a, b], report) == ["spread_positive"]
    assert watch.changes([b, c], report) == ["spread_negative"]
    repeated = watch.annotate(report.copy(), [a, b], board.HK, report)
    assert not repeated["events"]
    b["start"] -= STEP
    assert not watch.changes([a, b], report)


def test_mixed_watch_only_refreshes_due_market(monkeypatch, capsys):
    ticks, calls = [AT], []

    def market(zone, symbols, now, *args):
        calls.append((zone, now))
        return dict(timezone=zone.key, symbols=symbols)

    monkeypatch.setattr(score, "now_utc", lambda: ticks[-1])
    monkeypatch.setattr(board, "market_board", market)
    monkeypatch.setattr(watch.time, "sleep", lambda n: ticks.append(ticks[-1] + timedelta(seconds=n)))
    cli.main(["score", "0981.HK", "AAPL.US", "--watch", "--iterations", "2", "--json"])
    first, second = map(json.loads, capsys.readouterr().out.splitlines())
    assert calls == [(board.HK, AT), (board.NY, AT), (board.HK, AT + STEP)]
    assert len(first["markets"]) == 2 and len(second["markets"]) == 1
    assert not first["trading_enabled"] and second["next_check"] is None


def test_provider_retries_only_missing_name_and_freezes_cutoff(monkeypatch):
    calls, waits, closed = [], [], []
    sessions = history.exchange_sessions(AT.date(), AT.date(), board.HK)
    end = AT - watch.GRACE
    client = SimpleNamespace(close=lambda: closed.append(True))
    monkeypatch.setattr(history, "Quotes", lambda **kw: client)
    monkeypatch.setattr(history.time, "sleep", waits.append)

    def load(name, sessions, grid, memory, quotes):
        calls.append(name)
        assert max(grid.values()) == end and quotes is client
        latest = None if name == "700.HK" and calls.count(name) == 1 else end
        return {}, {}, dict(latest=latest)

    monkeypatch.setattr(history, "_load", load)
    history.read_many(["700.HK", "981.HK", "2800.HK"], "2800.HK", sessions, AT, "env",
                      clock=lambda: AT)
    assert calls == ["700.HK", "981.HK", "2800.HK", "700.HK"]
    assert waits == [10] and closed == [True]


def test_slow_batch_keeps_stale_snapshot_without_retrying_past_deadline(monkeypatch):
    sessions = history.exchange_sessions(AT.date(), AT.date(), board.HK)
    calls = []

    def load(name, sessions, grid, memory, quotes):
        calls.append(name)
        return {}, {}, dict(latest=None)

    monkeypatch.setattr(history, "_load", load)
    monkeypatch.setattr(history.time, "sleep", lambda n: pytest.fail("不应等待"))
    _, _, coverage, end = history.read_many(
        ["981.HK"], "2800.HK", sessions, AT, None, clock=lambda: AT + STEP)
    assert calls == ["981.HK", "2800.HK"] and end == AT - watch.GRACE
    assert coverage["981.HK"]["latest"] is None


def test_revised_previous_data_cannot_trigger_change_ranking_or_alert():
    def frame(end, spread):
        return dict(start=end - STEP, end=end, spread=spread, rejected=[], candidate=False,
                    windows_ready=True, spread_above_entry=False, spread_exit=False)

    a, b = frame(AT, 2), frame(AT + STEP, 3)
    previous = item("981.HK", spread=1, as_of=AT.astimezone(board.HK).isoformat(),
                    technical_candidate=False, htf_bullish=None)
    report = item("981.HK", spread=3, technical_candidate=False)
    watch.annotate(report, [a, b], board.HK, previous)
    assert report["comparison_revised"] and not report["events"]
    assert report["spread_change"] is None
    assert board.unavailable(report, "change") == "comparison_revised"
    assert board.unavailable(report, "spread") is None


def test_batch_and_single_share_engine_and_isolate_bad_symbol(monkeypatch, capsys):
    calls = []

    def cached(name, grid):
        calls.append(name)
        if name == "5.HK":
            raise ValueError("坏缓存")
        book = {}
        for start, end in grid.items():
            price = (50 if name == "700.HK" else 48) + len(book) % 30 * .02
            book[start] = history.Bar(name, start, end, price, price + .1, price - .1,
                                      price, 2000, available_at=end)
        return book, {"longbridge"}

    monkeypatch.setattr(history, "hk_cache", cached)
    monkeypatch.setattr(history, "Quotes", lambda **kw: pytest.fail("离线不得创建行情连接"))
    monkeypatch.setattr(score, "now_utc", lambda: AT)
    cli.main(["score", "0981.HK", "0700.HK", "0005.HK", "981.HK", "--json"])
    result = json.loads(capsys.readouterr().out)["markets"][0]
    assert calls == ["981.HK", "700.HK", "5.HK", "2800.HK"]
    assert result["count"] == 3 and result["ranked_count"] == 2
    assert result["excluded"][0]["reason"] == "invalid_data"
    single = score.analyze("0981.HK", AT)
    multi = next(r for r in result["ranking"] if r["symbol"] == "981.HK")
    for key in ("spread", "spread_change", "levels", "htf_end", "technical_candidate", "rejected"):
        assert multi[key] == single[key]
    assert multi["as_of"] == result["expected_end"] == (AT - watch.GRACE).astimezone(board.HK).isoformat()
    assert len(multi["recent"]) == 6 and not multi["trading_enabled"]
