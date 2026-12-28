"""本地面板只接合成行情与回环端口，不载入任何券商凭据。"""

from datetime import timedelta
from http.client import HTTPConnection
from importlib import import_module
import json
from threading import Thread

import pytest

from tests.test_asm_pro_us import PACKAGE
from tests.test_asm_pro_us_watchlist import AT, STEP, item


panel = import_module(f"{PACKAGE}.analysis.dashboard")
cli = import_module(f"{PACKAGE}.cli")
history = import_module(f"{PACKAGE}.analysis.history")
HK, NY = panel.HK, panel.NY


def test_rankings_use_one_pass_and_keep_independent_history(monkeypatch):
    calls = []

    def board(zone, names, now, env, memory, previous, sort, top, clock, *, history_size):
        calls.append((zone, history_size))
        first = now == AT
        recent = [dict(as_of="t2"), dict(as_of="t3")]
        rows = dict(A=item("A", 10 if first else 20, 5, 1.6),
                    B=item("B", 15, 1, 2.5), C=item("C", 20, 8, 3, latest=False,
                                                   rejected=["stale_bar"], events=["spread_positive"]))
        if not first:
            for row in rows.values():
                row.update(as_of="t3", recent=recent)
        result = panel.rank(rows, sort, top, previous)
        previous.update(rows)
        return dict(result, expected_end="t2", benchmark="2800.HK")

    monkeypatch.setattr(panel, "market_board", board)
    previous, ranks = {}, {}
    for now in (AT, AT + STEP):
        result = panel.snapshot(HK, ["A", "B", "C"], now, None, {}, previous, ranks, None)
        previous = previous.copy()
        assert not result["alerts"]
        assert result["lists"]["spread"][-1] == dict(symbol="C", reason=panel.ISSUES["stale_bar"])
    assert calls == [(HK, 130)] * 2
    assert result["lists"]["spread"][0] == dict(symbol="A", rank=1, change=1)
    assert result["lists"]["rr"][0] == dict(symbol="B", rank=1, change=0)
    assert result["lists"]["change"][0] == dict(symbol="A", rank=1, change=0)
    assert result["rows"]["C"]["reasons"] == [panel.ISSUES["stale_bar"]]


def test_market_schedule_alert_dedup_and_failure_isolation(monkeypatch):
    now = AT
    calls = []

    def snapshot(zone, symbols, *args):
        calls.append(zone)
        if zone == NY:
            raise ValueError("private details")
        name = symbols[0]
        return dict(rows={name: dict(config_hash="old" if now == AT else "new")},
                    alerts=[dict(symbol=name, as_of=now.isoformat(), events=["spread_negative"])])

    monkeypatch.setattr(panel, "snapshot", snapshot)
    monkeypatch.setattr(panel, "next_check", lambda at, zone: at + STEP)
    m = panel.Monitor({HK: ["981.HK"], NY: ["AAPL.US"]}, clock=lambda: now)
    for zone in (NY, HK, HK, NY):
        m.update(zone, {}, {})
    assert calls == [NY, HK]
    first = m.state()
    assert "private" not in json.dumps(first)
    assert first["markets"]["US"]["error"]
    assert first["alerts"][0]["messages"] == ["多空分差由正转负"]
    m.refresh()
    m.update(HK, {}, {})
    now += STEP
    m.update(HK, {}, {})
    assert m.state()["alerts"] == first["alerts"]  # 同根重复和配置变化都不提醒
    now += STEP
    m.update(HK, {}, {})
    assert len(m.state()["alerts"]) == 2
    assert first["markets"]["HK"]["next_check"] == (AT + STEP).astimezone(HK).isoformat()


def test_watchlist_replacement_discards_inflight_result(monkeypatch):
    m = panel.Monitor({HK: ["981.HK"]}, clock=lambda: AT)

    def replace(*args):
        m.replace({HK: ["700.HK"]})
        return dict(rows={}, alerts=[dict(symbol="981.HK", as_of="old", events=["spread_entry"])])

    monkeypatch.setattr(panel, "snapshot", replace)
    monkeypatch.setattr(panel, "next_check", lambda at, zone: at + STEP)
    m.update(HK, {}, {})
    m.update(HK, {}, {}, generation=1)
    assert m.state()["markets"] == {"HK": dict(symbols=["700.HK"], next_check=None)}
    assert not m.state()["alerts"]


def test_real_engine_history_is_bounded_and_closed(monkeypatch):
    def cache(name, grid):
        bars = {}
        for start, end in grid.items():
            p = 50 + len(bars) % 30 * .02
            bars[start] = history.Bar(name, start, end, p, p+.1, p-.1, p, 2000, available_at=end)
        return bars, {"longbridge"}

    monkeypatch.setattr(history, "hk_cache", cache)
    monkeypatch.setattr(history, "Quotes", lambda **kw: pytest.fail("离线模式不得连接行情服务"))
    m = panel.Monitor({HK: ["981.HK"]}, clock=lambda: AT)
    m.update(HK, {}, {})
    state = m.state()
    json.dumps(state, allow_nan=False)
    market = state["markets"]["HK"]
    row = market["rows"]["981.HK"]
    assert len(row["recent"]) == 130
    expected = (AT - timedelta(seconds=10)).astimezone(HK).isoformat()
    assert row["recent"][-1]["as_of"] == market["expected_end"] == expected
    assert row["spread"] == row["recent"][-1]["spread"]
    assert not state["trading_enabled"] and not row["trading_enabled"]
    assert market["lists"]["spread"][0]["rank"] == 1
    monkeypatch.setattr(panel, "snapshot", lambda *args: pytest.fail("失效代次不得继续取行情"))
    m.refresh()
    m.update(HK, {}, {}, generation=0)

    def failed(*args):
        raise panel.QuoteError("credentials")

    monkeypatch.setattr(panel, "snapshot", failed)
    m.update(HK, {}, {})
    failed_market = m.state()["markets"]["HK"]
    assert failed_market["error"] == panel.ERRORS["credentials"]
    assert failed_market["rows"] == market["rows"]
    assert all("rank" not in rows[0] for rows in failed_market["lists"].values())
    assert market["lists"]["spread"][0]["rank"] == 1


def test_loopback_http_assets_etag_and_atomic_input():
    m = panel.Monitor({NY: ["AAPL.US"]}, clock=lambda: AT)
    with panel.Server(m, 0) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def call(path, data=None, **headers):
            client = HTTPConnection(*server.server_address, timeout=5)
            try:
                client.request("POST" if data is not None else "GET", path, data, headers)
                response = client.getresponse()
                return response.status, response.read(), response.getheader("ETag")
            finally:
                client.close()

        try:
            for asset in panel.FILES:
                status, body, _ = call(asset)
                assert status == 200 and body
            assert call("/.env")[0] == call("/../cli.py")[0] == 404
            assert call("/api/state", Host="external.example")[0] == 403
            status, data, tag = call("/api/state")
            assert status == 200 and json.loads(data)["source"] == "cache"
            assert tag and call("/api/state", **{"If-None-Match": tag})[0] == 304
            headers = {"X-ASM-Panel": "1", "Content-Type": "application/json"}
            assert call("/api/refresh", "")[0] == 403
            assert call("/api/refresh", "", Origin="http://example.org", **headers)[0] == 403
            for bad in ("[]", "null", "{}", "1", '["AAPL.US", "../.env"]', "[1]", "x"*8193):
                assert call("/api/watchlist", bad, **headers)[0] == 400
                assert m.markets == {NY: ["AAPL.US"]}
            assert call("/api/watchlist", '["0981.HK","981.hk","MSFT.US"]', **headers)[0] == 200
            assert m.markets == {HK: ["981.HK"], NY: ["MSFT.US"]}
            assert call("/api/refresh", "", Origin=server.origin, **headers)[0] == 200
            assert call("/api/state")[2] != tag
        finally:
            server.shutdown()
            thread.join(timeout=5)


@pytest.mark.parametrize("args", [["--port", "-1"], ["--port", "65536"], ["AAPL"],
                                  ["--source", "broker"], ["--authorize-asm-paper"]])
def test_cli_rejects_bad_values_before_start(args):
    with pytest.raises(SystemExit, match="2"):
        cli.main(["dashboard", *args])
