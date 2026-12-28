"""合成行情只验证趋势评分和回放边界，不用于评价收益。"""

from importlib import import_module
from math import nan

import pytest

from tests.test_asm_pro_us import PACKAGE
from tests.test_asm_pro_us_backtest import FIRST, MINUTE, T, execution
from tests.test_asm_pro_us_entry_timing import A, prefix, signal
from tests.test_asm_pro_us_momentum import bar, base, model


trend = import_module(f"{PACKAGE}.studies.spread.trend_scores")
study = import_module(f"{PACKAGE}.studies.spread.trend_study")


def point(i, **kwargs):
    row = dict(bar(i, 63), ema21=100 + .01 * i**2, ema55=100 + .04 * i,
               ema200=100, plus_di=35, minus_di=10, adx=40, slope=.1, compression=.6)
    row.update(kwargs)
    return row


def test_dmi_strength_has_direction_and_zero_denominator_is_neutral():
    assert trend.directional(point(0)) == pytest.approx(25 / 45)
    assert trend.directional(point(0, plus_di=10, minus_di=35)) == pytest.approx(-25 / 45)
    assert trend.directional(point(0, adx=15)) == pytest.approx(25 / 45 / 6)
    for row in (point(0, plus_di=0, minus_di=0), point(0, adx=nan), point(0, adx=10)):
        assert trend.directional(row) == 0


def test_continuous_crossing_bounded_and_single_factor_isolated():
    def score(fast, **kwargs):
        return trend.TrendHistory().update(point(0, ema21=fast, close=fast, **kwargs))
    left, right = score(99.99), score(100.01)
    assert right["B"]["trend_long"] - left["B"]["trend_long"] == pytest.approx(.18)
    assert right["C"]["trend_long"] - left["C"]["trend_long"] == pytest.approx(28)
    assert right["B"] == score(100.01, plus_di=0)["B"]
    assert right["D"]["trend_long"] > score(100.01, plus_di=0)["D"]["trend_long"]
    assert score(102)["B"] == score(110)["B"]
    assert all(r == left["A"] for r in score(99, atr_safe=0).values())


def test_efficiency_short_windows_gap_and_acceleration():
    assert trend.efficiency([2, 3, 4]) == 1
    assert trend.efficiency([3, 2, 1]) == -1
    assert trend.efficiency([1, 1]) == 0
    assert trend.efficiency([1, 3, 2]) == pytest.approx(1/3)
    hist = trend.TrendHistory()
    for i in range(10):
        result = hist.update(point(i))
        assert all(0 <= score <= 100 for group in result.values() for score in group.values())
        if i < 5:
            assert result["D"] == result["E"]
        if i < 8:
            assert result["E"] == result["F"] == result["G"]
        else:
            assert result["F"]["trend_long"] - result["E"]["trend_long"] == pytest.approx(6)
            assert result["G"]["trend_long"] > result["F"]["trend_long"]
    for i in (11, 120):
        reset = hist.update(point(i))
        assert reset["D"] == reset["E"] == reset["F"] == reset["G"]


def test_baseline_uses_rsi65_and_original_exits_even_after_missing_data():
    scores = trend.TrendScores(base.weights)
    official = model.SaturatedEntryScores(base.weights)
    records = []
    for i in range(20):
        row = point(i)
        if i == 5:
            row["participation"] = nan
        if i > 12:
            row.update(trend_long=0, trend_short=100, momentum_long=0, momentum_short=100)
        ref = row.copy()
        official.update(ref)
        scores.update(row)
        assert set(row["entry_spreads"]) == set(trend.MODES)
        assert row["entry_spreads"]["A"] == (None if i == 5 else ref["entry_spread"])
        for key in ("score_long", "score_short"):
            assert row[key] == pytest.approx(ref[key], nan_ok=True)
        assert execution.score_exit(base, row) == execution.score_exit(base, ref)
        records.append(row)
    assert execution.score_exit(base, row) == "spread_exit"
    assert records[0]["entry_spreads"] != records[-1]["entry_spreads"]
    assert len({id(m.smoothing["long"]) for m in scores.models.values()}) == 7


def candidate():
    return dict(signal(), entry_side="short", spread=-2, candidate=False, long_ready=True,
                entry_spreads=dict(A=12, B=None, C=11, D=12.01, E=0, F=-8, G=13), trail_long=98)


def test_only_ready_variants_may_enter_and_does_not_reuse_momentum_mapping():
    raw = candidate()
    row = study.candidates(raw, 12)
    assert row["candidate"] and row["entry_side"] == "long"
    assert [m for m in trend.MODES if study.select(row, m)["candidate"]] == ["D", "G"]
    assert study.select(row, "F")["spread"] == -8
    assert not study.candidates(dict(raw, long_ready=False), 12)["candidate"]
    assert not study.candidates(signal(), 12)["candidate"]
    for invalid in ({"B": 14}, dict(raw["entry_spreads"], G=nan)):
        with pytest.raises(ValueError):
            study.candidates(dict(raw, entry_spreads=invalid), 12)


def test_arm_uses_separate_cash_index_pause_and_raw_exit():
    states = {T: dict(ready=True, joint=False)}
    group = {m: study.TrendArm(base, 0, states, m) for m in "AD"}
    row = study.candidates(candidate(), 12)
    for arm in group.values():
        arm.book.session(FIRST)
        arm.inputs = ({T: T}, {}, {})
        arm.minute(T, T, {})
        arm.decide(FIRST, T, T, {A: row})
        arm.observe(T, 0, A, T, 100)
        assert not arm.book.positions
        arm.observe(T, 0, A, T + MINUTE, 100)
    assert not group["A"].book.positions
    held = group["D"]
    assert A in held.book.positions
    end = T + 15 * MINUTE
    states[end] = dict(ready=True, joint=True)
    held.inputs[0][end] = end
    new = dict(row, end=end, score_long=45, score_short=50)
    held.decide(FIRST, end, end, {A: new, "B.US": dict(new, symbol="B.US")})
    assert held.book.working[A].reason == "spread_exit"
    assert "B.US" not in held.pending


def test_distribution_uses_only_matched_ready_scores():
    spreads = dict.fromkeys(trend.MODES, 12.0)
    rows = {A: dict(candidate(), entry_spreads=dict(spreads, G=13)),
            "B.US": dict(candidate(), entry_spreads=dict(spreads, A=13)),
            "C.US": candidate(), "D.US": dict(candidate(), long_ready=False)}
    sample = study.distribution([(None, dict(batches=[dict(rows=rows)]))], 12)
    assert sample["G"] == dict(n=2, median=12.5, above=1, added=1, dropped=1)


def test_reference_rejects_altered_exit_even_for_non_candidate(monkeypatch):
    ref = dict(candidate(), entry_spreads={"B": 12})
    batch = dict(end="end", cutoff="cutoff", published_at="pub", rows={A: ref})
    old = dict(day="day", binding="test", pool=[A], batches=[batch])
    reference = dict(inputs={"day": dict(expired=[], binding="test")})
    monkeypatch.setattr(study, "load", lambda path: dict(data=old, digest=study.digest(old)))
    row = candidate()
    days = [(None, dict(old, batches=[dict(batch, rows={A: row})]))]
    assert study.verify_rows(days, reference) == 1
    row["score_long"] += 1
    with pytest.raises(ValueError, match="退出"):
        study.verify_rows(days, reference)


def test_diagnostics_separate_signal_and_actual_fill_and_missing_vwap():
    stamp = T.isoformat()
    anchors = {(stamp, A): dict(strong=True, signals={"A": 0, "C": 15})}
    locations = [dict(symbol=A, signal=stamp, vwap=None, opening=100)]
    fill = dict(symbol=A, signal_at=stamp, shares=1, value=101)
    group = {m: dict(locations=locations, fills=[fill] if m == "A" else []) for m in trend.MODES}
    result = study.diagnostics([{"0": group}], anchors)
    assert result["A"]["strong_filled"] == result["A"]["strong_start"] == 1
    assert result["A"]["opening"]["mean_bp"] == pytest.approx(100)
    assert result["A"]["vwap"]["n"] == result["C"]["strong_filled"] == 0
    assert result["C"]["delay_minutes"] == 15 and result["C"]["by_30"] == 1


def test_first_opportunity_only_after_pause_and_never_measure_through_gap():
    bars = {T + i*MINUTE: {A: prefix(T + (i-1)*MINUTE, 1, 100 if i <= 16 else 101)}
            for i in range(1, 78)}
    batches, states = [], {}
    for i, modes in enumerate(("B", "D", "AD", "E", "G")):
        end = T + 15*i*MINUTE
        states[end] = dict(ready=True, joint=i == 0)
        batches.append(dict(end=end.isoformat(), published_at=(end + study.momentum.GRACE).isoformat(),
                            rows={A: dict(signal(end), variants=modes)}))
    for expected in (True, None):
        anchors = {}
        study.measure_day(FIRST, batches, bars, states, {}, anchors)
        assert list(anchors.values()) == [dict(strong=expected, signals=dict(D=0, A=15, E=30))]
        bars.pop(T + 25*MINUTE, None)


@pytest.mark.parametrize("risk,day,symbol,qualified", [
    (0, 1, 1, True), (.001, 1, 1, False), (0, None, 1, False), (0, -1, 1, False),
    (0, 1, -1, False)])
def test_stability_requires_broad_advantage(risk, day, symbol, qualified):
    report = dict(totals={}, paired={})
    for slip in ("0", "5", "10"):
        report["paired"][slip] = {m: dict(without_best=day) for m in trend.MODES}
        report["totals"][slip] = {
            m: dict(net=0 if m == "A" else 100 if m != "G" or slip == "0" else -1,
                    worst_drawdown=.01 + (0 if m == "A" else risk), delta_without_best_symbol=symbol)
            for m in trend.MODES}
    result = study.stability(report)
    assert not result["A"]["qualified"] and not result["G"]["qualified"]
    assert result["B"]["qualified"] is qualified
