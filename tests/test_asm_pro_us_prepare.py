"""盘前缺数隔离。只使用受控日线、临时目录和行情替身。"""

from collections import Counter
from importlib import import_module
import json
from unittest.mock import Mock

import pytest

from tests.test_asm_pro_us import PACKAGE
from tests.test_asm_pro_us_universe import AMOUNT, SESSIONS, active


data = import_module(f"{PACKAGE}.broker.data")
signals = import_module(f"{PACKAGE}.broker.signals")
recovery = import_module(f"{PACKAGE}.broker.recovery")
quotes = import_module(f"{PACKAGE}.studies.entry.entry_quotes")
profile = active.model_copy(update={"universe": active.universe.model_copy(update={"max_symbols": 30})})
names = [f"S{i:02}.US" for i in range(35)]
day = max(SESSIONS)
prior = sorted(SESSIONS)[:-1]


@pytest.fixture
def prepare(tmp_path, monkeypatch):
    members = tmp_path / "members.json"
    members.write_text(json.dumps({str(day): names[::-1]}), encoding="utf-8")
    calls = Counter()
    checks = Counter()

    def run(errors, *, managed=(), invalid=()):
        def cache(client, folder, symbol, period, first, last, **kwargs):
            calls[symbol, period] += 1
            assert last < day
            if (symbol, period) in errors:
                raise data.QuoteError(errors[symbol, period])
            if period == "Day":
                return [[SESSIONS[d].open.timestamp(), 20, 20, 20, 20, 10, AMOUNT] for d in prior[-20:]]
            assert period == "Min_15"
            return [[1]]

        def load(symbol, spec, folder, expected, *args, **kwargs):
            checks[symbol] += 1
            return ({}, len(expected)) if symbol in invalid else (expected, 0)

        monkeypatch.setattr(data, "cache_rows", cache)
        monkeypatch.setattr(signals, "load_bars", load)
        monkeypatch.setattr(recovery, "retained", lambda *args: list(managed))
        data.prepare(None, profile, SESSIONS, members, tmp_path, progress=data.PrepareProgress())
        return json.loads((tmp_path / "selection.json").read_bytes())

    return run, calls, checks


def test_skip_and_refill_without_recomputing_or_reloading(prepare, capsys):
    run, calls, checks = prepare
    spec = run({(names[0], "Min_15"): "empty_history", (names[30], "Min_15"): "yfinance_unavailable",
                (names[34], "Day"): "historical_unavailable"}, invalid={names[31]})
    assert spec["symbols"] == [*names[1:30], names[32]]
    assert spec["replacements"] == [names[32]]
    assert spec["daily_qualified"] == 34 and spec["qualified"] == 31
    assert spec["history_failures"][names[0]]["error"] == "empty_history"
    assert spec["history_failures"][names[34]]["period"] == "Day"
    assert {r["symbol"]: r["reason"] for r in spec["excluded"]} == {
        names[0]: "warmup_unavailable", names[30]: "warmup_unavailable", names[31]: "warmup_unavailable",
        names[33]: "outside_top_n", names[34]: "incomplete_daily_window",
    }
    assert not checks[names[0]] and max(checks.values()) == 1
    assert not calls[names[33], "Min_15"] and calls[names[0], "Min_15"] == 1
    assert all(calls[s, "Day"] == 1 for s in names)
    assert quotes.validate(spec, SESSIONS[day], profile) == set(spec["symbols"])
    output = capsys.readouterr()
    assert "跳过缺数标的" in output.err and "递补" in output.err
    assert json.loads(output.out.splitlines()[-1])["final_selected"] == 30


def test_exhausted_reserve_keeps_smaller_valid_pool(prepare):
    run, _, _ = prepare
    spec = run({(s, "Min_15"): "empty_history" for s in names[27:]})
    assert spec["symbols"] == names[:27] and spec["qualified"] == 27
    assert quotes.validate(spec, SESSIONS[day], profile) == set(names[:27])


@pytest.mark.parametrize("symbol", ["SPY.US", "QQQ.US", "HELD.US", names[0]])
def test_cannot_remove_benchmark_held_or_pending(prepare, tmp_path, symbol):
    run, _, _ = prepare
    path = tmp_path / "selection.json"
    path.write_bytes(b"previous")
    with pytest.raises(data.QuoteError, match="empty_history"):
        run({(symbol, "Min_15"): "empty_history"}, managed=("HELD.US", names[0]))
    assert path.read_bytes() == b"previous"


@pytest.mark.parametrize("reason", ["credentials", "network", "rate_limit", "provider_error", "quota"])
def test_global_errors_and_empty_pool_never_publish(prepare, tmp_path, reason):
    run, _, _ = prepare
    with pytest.raises(data.QuoteError, match=reason):
        run({(names[0], "Min_15"): reason})
    assert not (tmp_path / "selection.json").exists()


def test_all_failed_and_existing_account_cannot_be_rebound(prepare, tmp_path):
    run, _, _ = prepare
    with pytest.raises(signals.SelectionError):
        run({(s, "Min_15"): "empty_history" for s in names})
    assert not (tmp_path / "selection.json").exists()
    run({})
    before = (tmp_path / "selection.json").read_bytes()
    (tmp_path / "asm-account.json").write_text(json.dumps({"binding": {"config": profile.config_hash()}}))
    with pytest.raises(data.RecoveryError, match="禁止更换"):
        run({(names[0], "Min_15"): "empty_history"})
    assert (tmp_path / "selection.json").read_bytes() == before


def test_empty_minute_repair_preserves_gap_and_good_bars(tmp_path):
    first = SESSIONS[prior[-1]].open
    folder = tmp_path / "Min_15"
    folder.mkdir()
    path = folder / f"AAA.US-{prior[-1]}-{prior[-1]}.json"
    path.write_text(json.dumps([[first.timestamp(), 20, 20, 20, 20, 10, 200]]))
    provider = Mock()
    provider.broker_history.return_value = []
    spec = {"ranges": [(prior[-1], prior[-1])]}
    valid, gaps = signals.load_bars("AAA.US", spec, tmp_path, {first, first + 15 * signals.MINUTE}, provider)
    assert set(valid) == {first} and gaps == 1
    assert not (tmp_path / "Min_1").exists()
    provider.yahoo_history.assert_not_called()
    path.write_text("[]")
    with pytest.raises(data.QuoteError, match="empty_history"):
        data.cache_rows(provider, tmp_path, "AAA.US", "Min_15", prior[-1], prior[-1])
