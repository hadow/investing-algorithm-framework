"""美股机会时效性研究。合成评分和虚拟预算仅用于逻辑验收。"""

from copy import deepcopy
from importlib import import_module
from types import SimpleNamespace as Row
from unittest.mock import Mock

import pytest

from tests.test_asm_pro_us import PACKAGE, ENHANCED, config
from tests.test_asm_pro_us_spread_cycle import START, cycle, data, row


study = import_module(f"{PACKAGE}.studies.spread.opportunity")
profile = config.load_config(ENHANCED)


def sample(spread, price=100, atr=2, **options):
    return dict(row(spread, **options), close=price, atr=atr, rr_long=1.6,
                rvol=1, htf_supertrend_bullish=True, stop_long=price - 1,
                target_long=price + 2, trail_long=price - 1)


def opportunities(*values):
    archive = cycle.annotate(data(*values), 12)
    study.anchor(archive)
    return [r["cycle"]["opportunity"] for b in archive["batches"] for r in b["rows"] if r["candidate"]]


def test_first_qualified_price_and_atr_frozen_through_rr_gap():
    before = [sample(15, 98, ready=False), sample(16), sample(17, 105, ready=False), sample(14, 103, 5)]
    saved = deepcopy(before)
    a, b = opportunities(*before)
    assert b["reference"]["close"] == 100 and b["reference"]["atr"] == 2
    assert b["atr_move"] == 1.5 and b["elapsed"] == 2 and b["premium_bps"] == 300
    assert b["spread_delta"] == -2 and b["rr_delta"] == 0
    assert [a, b] == opportunities(*before, sample(18, 90))[:2]
    assert saved == before


def test_missing_batch_and_threshold_reset_reference():
    samples = opportunities(sample(15), None, sample(20, 110), sample(12), sample(13, 95))
    assert [item["reference"]["close"] for item in samples] == [100, 110, 95]
    assert all(item["elapsed"] == 0 for item in samples)


@pytest.mark.parametrize("invalid", [0, -1, None, float("nan")])
def test_bad_first_atr_is_not_replaced_by_a_later_observation(invalid):
    with pytest.raises(ValueError, match="ATR"):
        opportunities(sample(17, atr=invalid), sample(19))


def test_price_refuses_future_or_mismatched_atr_archive(monkeypatch):
    candidate = dict(sample(18), cutoff="cut", available_at="now", htf_end="past")
    del candidate["atr"]
    original = dict(candidate, atr=2)
    batch = dict(end="end", published_at="published", rows=[candidate])
    cached = dict(batch, rows=[original])
    monkeypatch.setattr(study.phase_data, "archive", lambda *a: dict(batches=[cached]))
    for field in ("cutoff", "available_at", "htf_end", "close"):
        cached["rows"] = [dict(original, **{field: "different"})]
        with pytest.raises(ValueError):
            study.attach_atr(dict(batches=[batch]), None, None, 1)
    cached["rows"] = [original]
    study.attach_atr(dict(batches=[batch]), None, None, 1)
    assert candidate["atr"] == 2


def test_pullbacks_and_first_candidates_are_never_penalized():
    first, pullback, higher = opportunities(sample(15), sample(16, 98), sample(17, 102))
    for mode in study.MODES:
        assert study.penalty(mode, first, True) == 0
        assert study.penalty(mode, pullback, True) == 0
    assert study.penalty("premium", higher, False) == 200
    assert study.penalty("elapsed_atr", higher, False) == 2
    assert study.penalty("fading_atr", higher, True) == 0
    assert study.penalty("fading_atr", dict(higher, spread_delta=-1), True) == 1
    assert study.penalty("released_atr", higher, False) == 0
    assert study.penalty("released_atr", higher, True) == 1


def ranking_case(capacity, *, blocked=True, locked=False, stale=False):
    session = Row(open=START - cycle.STEP, close=START + 20 * cycle.STEP)
    book = Row(locked=locked, stale=stale, equity=100000,
               portfolio=lambda: dict(entry_cash=1000, remaining_risk=300),
               entry_review=Mock(return_value=Row(shares=capacity)))
    rank = study.OpportunityRanking("released_atr", book)
    _, higher = opportunities(sample(16), sample(19, 102))
    if blocked:
        rank.waiting["old"] = dict(reason="insufficient_cash", end=START - cycle.STEP)
    a = dict(sample(19, 102), end=START, cycle=dict(episode="old", opportunity=higher))
    b = dict(sample(16, symbol="B.US"), end=START,
             cycle=dict(episode="new", opportunity=opportunities(sample(16))[0]))
    rerank = rank.prepare(session, START, {r["symbol"]: r for r in [a, b]}, {}, 1)
    return rank, book, rerank, a, b


def test_only_restored_candidates_change_order_no_filter():
    rank, book, rerank, a, b = ranking_case(2)
    assert rerank([a, b]) == [b, a]
    assert rank.batches[-1]["official_order"] == ["A.US", "B.US"]
    assert rank.checks[START, "A.US"]["restored"]
    assert book.entry_review.call_count == 1
    assert rerank([a]) == [a]
    assert a["candidate"] and a["spread"] == 19


@pytest.mark.parametrize("options", [dict(capacity=0), dict(capacity=2, blocked=False),
                                     dict(capacity=2, locked=True), dict(capacity=2, stale=True)])
def test_prior_cash_rejection_alone_never_implies_restoration(options):
    rank, book, rerank, a, b = ranking_case(**options)
    assert rerank([a, b]) == [a, b]
    assert not rank.checks[START, "A.US"]["restored"]


def test_blocked_state_is_independent_and_clears_after_fill():
    trial = study.OpportunityArm(profile, 0, "released_atr")
    other = study.OpportunityArm(profile, 0, "baseline")
    trial.rank.waiting["episode"] = dict(end=START)
    trial.episodes[START, "A.US"] = "episode"
    assert not other.rank.waiting
    trial.buys[START, "A.US"] = dict(price=99)
    trial.observe(START, 0, "A.US", START + cycle.STEP, 99)
    assert not trial.rank.waiting


def test_pairing_keeps_unchanged_and_unmatched_separate():
    same = dict(end=START, price=100)
    base = {k: same for k in "ABCD"}
    trial = dict(A=same, B=dict(end=START + cycle.STEP, price=99),
                 C=dict(end=START + cycle.STEP, price=100.2), E=same)
    result = study.match_first_buys(base, trial)
    assert result["common"] == 3 and result["changed"] == ["B", "C"]
    assert result["added"] == ["E"] and result["dropped"] == ["D"]
    assert result["price_delta_bps"]["mean"] == pytest.approx(-40)
    assert result["without_best_bps"] == pytest.approx(20)
    assert result["cheaper"] == 1
