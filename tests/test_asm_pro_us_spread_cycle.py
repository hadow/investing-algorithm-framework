"""分差持续时间、增速、独立多空变化和同一段配对的离线验收。"""

from copy import deepcopy
from datetime import datetime, timezone
from importlib import import_module
from types import SimpleNamespace

import pytest

from tests.test_asm_pro_us import PACKAGE


cycle = import_module(f"{PACKAGE}.studies.spread.spread_cycle")
report = import_module(f"{PACKAGE}.studies.spread.spread_cycle_report")
START = datetime(2026, 12, 18, 14, 45, tzinfo=timezone.utc)


def row(spread, long=50, ready=True, symbol="A.US"):
    return dict(symbol=symbol, spread=spread, score_long=long, score_short=long - spread,
                candidate=spread > 12 and ready, ready=ready)


def data(*items):
    return dict(batches=[dict(end=(START + i * cycle.STEP).isoformat(),
                              rows=[r] if r is not None else [])
                         for i, r in enumerate(items)])


def events(*items):
    return [r["cycle"] for b in cycle.annotate(data(*items), 12)["batches"]
            for r in b["rows"] if r["candidate"]]


def test_trend_precedes_first_tradable_price_and_survives_lost_rr():
    a, b, c, d = events(row(12), row(13, ready=False), row(15, 51), row(16, 53),
                        row(14, ready=False), row(13), row(12), row(15))
    assert (a["age"], a["ordinal"], a["streak"]) == (2, 1, 1)
    assert (a["speed"], a["acceleration"], a["phase"]) == (2, 1, "accelerating")
    assert b["phase"] == "steady" and b["streak"] == 2
    assert (c["age"], c["ordinal"], c["streak"]) == (5, 3, 1)
    assert c["phase"] == "fading" and c["episode"] == a["episode"]
    assert d["episode"] != a["episode"] and d["phase"] == "start" and d["age"] == 1


def test_missing_and_opening_do_not_invent_new_cross_or_acceleration():
    a, b, c, d = events(row(15), row(16), None, row(20), row(21))
    assert a["age"] is a["speed"] is a["freshness"] is None
    assert a["phase"] == "unknown"
    assert c["episode"] != a["episode"] and c["speed"] is None
    assert b["acceleration"] is d["acceleration"] is None
    assert d["age"] is None and d["phase"] == "rising_unknown"


def test_no_lookahead_or_input_mutation():
    prefix = data(row(11), row(14), row(18))
    saved = deepcopy(prefix)
    longer = data(row(11), row(14), row(18), row(-50), row(60))
    assert cycle.annotate(prefix, 12)["batches"] == cycle.annotate(longer, 12)["batches"][:3]
    assert prefix == saved
    prefix["batches"][2]["end"] = prefix["batches"][0]["end"]
    with pytest.raises(ValueError, match="倒序"):
        cycle.annotate(prefix, 12)


@pytest.mark.parametrize("gain,relief,forces,driver", [
    (5, -2, "both_rising", "long_gain"), (-2, 5, "both_falling", "short_relief"),
    (2, 2, "bullish", "equal"), (-1, -1, "bearish", "not_rising"),
    (0, 0, "flat", "not_rising"),
])
def test_contribution_signs(gain, relief, forces, driver):
    sample = events(row(17), row(17 + gain + relief, 50 + gain))[-1]
    assert sample["long_gain"] == gain and sample["short_relief"] == relief
    assert sample["driver"] == driver and sample["forces"] == forces
    assert sample["speed"] == gain + relief


def test_invalid_candidate_or_inconsistent_scores_stop_replay():
    with pytest.raises(ValueError, match="放宽"):
        events(dict(row(12), candidate=True))
    with pytest.raises(ValueError, match="复原"):
        events(row(13), dict(row(15), score_short=0))


def test_deduplication_does_not_replace_missing_first_observation():
    items = events(row(12), row(15), row(17), row(21), row(13))
    records = [dict(r, day="2026-12-18", end=START + i * cycle.STEP,
                    status="observed" if i else "missing_quote", quote=20 if i else None,
                    net_bps=5, mfe_bps=10, mae_bps=-2) for i, r in enumerate(items)]
    result = report.diagnostics(records)
    assert result["first"]["total"] == 1 and result["first"]["n"] == 0
    assert result["repeats"] == 3 and result["first_vs_second"]["pairs"] == 1
    assert result["first_vs_fading"]["later_price_bps"]["n"] == 0
    assert result["first_per_stage"]["accelerating"]["total"] == 1


def test_paired_prices_and_return_deltas_do_not_cross_episodes():
    base = dict(episode="A", end=START, quote=100, status="observed", net_bps=4, mae_bps=-5)
    later = dict(base, end=START + cycle.STEP, quote=101, net_bps=-6, mae_bps=-7)
    result = report.paired([(base, later)])
    assert result["later_price_bps"]["mean"] == pytest.approx(100)
    assert result["later_net_delta_bps"]["mean"] == -10
    assert result["later_mae_delta_bps"]["mean"] == -2
    with pytest.raises(ValueError):
        report.paired([(base, dict(later, episode="B"))])


def test_rank_changes_no_candidate_or_exit_and_only_one_factor():
    session = SimpleNamespace(open=START - cycle.STEP, close=START + 20 * cycle.STEP)
    current = dict(row(15), close=100, rvol=1, rr_long=2, htf_supertrend_bullish=True,
                   end=START, cycle=dict(speed=None, acceleration=None))
    prior = {s: dict(current, symbol=s) for s in ("A.US", "B.US")}
    end = START + cycle.STEP
    after = {s: dict(r, end=end, spread=16, score_long=51, cycle=dict(speed=1, acceleration=i))
             for i, (s, r) in enumerate(prior.items())}
    saved = deepcopy(after)
    for mode in ("baseline", "acceleration"):
        rank = cycle.CycleRanking(mode)
        rank.prepare(session, START, prior, {}, 1)(list(prior.values()))
        rerank = rank.prepare(session, end, after, {}, 1)
        assert rerank([after["B.US"]]) == [after["B.US"]]
        assert rank.batches[-1]["raw"] == ["A.US", "B.US"]
        value = rank.batches[-1]["factors"]["A.US"]["spread_change"]
        assert value == (1 if mode == "baseline" else 0)
    assert after == saved


def test_incomplete_middle_day_must_not_bridge_positions():
    incomplete = (None, dict(batches=[{}], expected=2))
    with pytest.raises(ValueError, match="断流"):
        report.compare(None, [incomplete, incomplete])


def test_first_opportunity_uses_account_outcome_not_hindsight():
    batch = dict(filled={"A": 10}, rejected={"B": "portfolio_risk_limit"},
                 eligible=["A", "B", "C"], reserved={"A": 10, "C": 1})
    assert report.first_outcome(batch, "A") == "already_filled"
    assert report.first_outcome(batch, "B") == "portfolio_risk_limit"
    assert report.first_outcome(batch, "C") == "reserved_unfilled"
    assert report.first_outcome(batch, "D") == "held_sold_or_cooldown"
