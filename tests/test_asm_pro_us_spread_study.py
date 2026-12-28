"""美股多空分差归因和入场对照，合成数据只用于时序和数值验收。"""

from datetime import datetime, timezone
from importlib import import_module
from math import nan

import pytest

from tests.test_asm_pro_us import PACKAGE, ENHANCED, config


factors = import_module(f"{PACKAGE}.studies.spread.spread_factors")
report = import_module(f"{PACKAGE}.studies.spread.spread_report")
signals = import_module(f"{PACKAGE}.strategy.signals")
# 该组分解样本冻结在原分差 12、净 RR 1.3 的研究版本。
active = config.load_config(ENHANCED)
profile = active.model_copy(update=dict(
    dual_index_pause=False, min_rr=1.3,
    spread=active.spread.model_copy(update={"entry_above": 12.0})))
END = datetime(2026, 12, 18, 15, tzinfo=timezone.utc)
MIN = factors.MINUTE


def inputs(level=70, participation=60):
    return dict(htf_ema55=103, htf_ema200=99, htf_close=105, htf_adx=32,
                regime_factor=1.03, participation=participation,
                trend_long=level, trend_short=100 - level, momentum_long=65, momentum_short=35,
                structure_long=50, structure_short=65, rr_score_long=75, rr_score_short=15)


def test_components_reproduce_both_emas_through_missing_and_clipping():
    formal = signals.Scores(profile.weights)
    research = factors.FactorScores(profile.weights)
    for original in [inputs(95), inputs(5), inputs(50, nan), inputs(82), inputs(40)]:
        row = dict(original)
        formal.update(original)
        research.update(row)
        if row["parts"] is None:
            assert row["score_long"] != row["score_long"]
            continue
        assert row["score_long"] == original["score_long"]
        assert row["score_short"] == original["score_short"]
        assert sum(row["parts"].values()) == pytest.approx(row["score_long"] - row["score_short"])
        assert row["parts"]["participation"] == 0
    clipped = dict(inputs(), regime_factor=2)
    factors.FactorScores(profile.weights).update(clipped)
    assert clipped["parts"]["clamp"] < 0
    assert sum(clipped["parts"].values()) == pytest.approx(100 - clipped["score_short"])


def test_volume_common_to_both_sides_does_not_directly_change_spread():
    results = []
    for volume in [0, 100]:
        row = inputs(participation=volume)
        factors.FactorScores(profile.weights).update(row)
        results.append(row)
    assert results[0]["score_long"] < results[1]["score_long"]
    assert sum(results[0]["parts"].values()) == pytest.approx(sum(results[1]["parts"].values()))


def sample():
    return dict(symbol="AAPL.US", end=END.isoformat(), cutoff=END.isoformat(),
                available_at=END.isoformat(), htf_end=(END - 15 * MIN).isoformat(),
                ready=True, candidate=True, spread=15, score_long=50, score_short=35,
                parts={"rr": 3, "higher": 12}, raw_spread=8, rr_long=1.4,
                close=50, stop_long=49, target_long=52)


def test_entry_only_ablation_keeps_formal_scores_and_strict_boundary():
    row = sample()
    assert not report.variant(row, "no_rr", 12)["candidate"]
    assert not report.variant(row, "raw", 12)["candidate"]
    ranked = report.variant(row, "rank_no_rr", 12)
    assert ranked["candidate"] and ranked["spread"] == 12
    assert ranked["score_long"] - ranked["score_short"] == row["spread"] == 15
    assert row["candidate"]
    blocked = dict(row, candidate=False, ready=False, raw_spread=50)
    assert not report.variant(blocked, "raw", 12)["candidate"]
    assert not report.variant(dict(blocked, spread=None), "raw", 12)["candidate"]


@pytest.mark.parametrize("field", ["available_at", "htf_end", "cutoff"])
def test_no_future_inputs(field):
    row = sample()
    factors.check_row(row, END, END, profile)
    row[field] = (END + MIN).isoformat()
    with pytest.raises(ValueError):
        factors.check_row(row, END, END, profile)


def test_corrupt_or_changed_baseline_is_rejected():
    for patch in [dict(candidate=False), dict(parts={"rr": 0}), dict(score_short=39)]:
        with pytest.raises(ValueError):
            factors.check_row(dict(sample(), **patch), END, END, profile)


def test_decomposition_never_bridges_a_missing_batch(monkeypatch):
    monkeypatch.setattr(report, "outcome", lambda *args: ("incomplete", None))
    batches = []
    for i, long, short in [(0, 50, 35), (15, 55, 34), (30, 56, 31), (45, 55, 32), (75, 58, 30)]:
        row = dict(sample(), score_long=long, score_short=short, spread=long - short)
        batches.append(dict(end=(END + i * MIN).isoformat(), rows=[row]))
    rows = report.analyze(profile, dict(day="2026-12-18", batches=batches), {}, "minute", {})
    assert [r["phase"] for r in rows] == ["unknown", "long_rising", "short_falling", "fading", "unknown"]
    counts = report.summarize(rows)
    assert counts["n"] == 0 and counts["status"]["incomplete"] == 5


def test_no_proxy_when_depth_is_missing(monkeypatch):
    monkeypatch.setattr(report, "visible_minutes", lambda *a: {END: {}})
    monkeypatch.setattr(report.entry_quotes, "depth_records", lambda *a: {})
    batch = dict(end=END.isoformat(), cutoff=END.isoformat(), published_at=END.isoformat(), rows=[sample()])
    with pytest.raises(ValueError, match="卖一"):
        report.compare(profile, [(None, dict(day="2026-12-18", batches=[batch], expected=1))], "depth")


def test_truncated_day_cannot_be_carried_into_next_account_session():
    partial = (None, dict(expected=25, batches=[{}] * 23))
    with pytest.raises(ValueError, match="断流"):
        report.compare(profile, [partial, partial])
