"""用合成价格核对 ER 的窗口、排序和样本边界，不推断真实收益。"""

from collections import Counter
from dataclasses import replace
from datetime import date
from importlib import import_module
from types import SimpleNamespace

import pytest

from tests.test_asm_pro_us import PACKAGE
from tests.test_asm_pro_us_backtest import FIRST, MINUTE, T
from tests.test_asm_pro_us_entry_timing import A, prefix
from tests.test_asm_pro_us_momentum import base
from tests.test_asm_pro_us_trend_rank import pair, study as prior


er = import_module(f"{PACKAGE}.studies.spread.er_rank")


def batch(i, price):
    end = (T + i * 15 * MINUTE).isoformat()
    row = dict(end=end, available_at=end, symbol=A, close=price, long_ready=True, candidate=True)
    return dict(end=end, cutoff=end, rows={A: row})


def test_periods_require_n_changes_and_adaptive_stops_at_eight():
    data = [batch(i, 100 + i) for i in range(11)]
    original = data[0]["rows"][A]
    er.signal_windows(FIRST, data)
    rows = [b["rows"][A]["er"] for b in data]
    assert "er" not in original
    assert [r["length"] for r in rows] == [None, None, None, 3, 4, 5, 6, 7, 8, 8, 8]
    for n in (4, 6, 8):
        assert rows[n-1][f"er{n}"] is None and rows[n][f"er{n}"] == 1
    assert rows[2]["adaptive"] is None and rows[3]["adaptive"] == 1
    assert rows[-1]["adaptive"] == rows[-1]["er8"]


def test_declining_flat_reversal_and_missing_bar_do_not_use_future_prices():
    data = [batch(i, p) for i, p in enumerate([105, 104, 103, 102, 101, 102, 102, 102, 102, 102])]
    data.append(batch(11, 150))
    er.signal_windows(FIRST, data)
    values = [b["rows"][A]["er"] for b in data]
    assert values[4]["er4"] == -1 and values[5]["er4"] == pytest.approx(-.5)
    assert values[9]["er4"] == 0
    assert values[10]["adaptive"] is None
    assert data[4]["rows"][A]["close"] == 101


def test_signal_window_rejects_future_and_ignores_exit_only_row():
    row = batch(0, 105)
    row["rows"][A]["available_at"] = (T + MINUTE).isoformat()
    with pytest.raises(ValueError, match="不可用"):
        er.signal_windows(FIRST, [row])
    row["rows"][A].pop("long_ready")
    er.signal_windows(FIRST, [row])
    assert "er" not in row["rows"][A]


def minutes(end):
    bars = {end-i*MINUTE: {A: prefix(end-(i+1)*MINUTE, 1, 100 if i % 5 else 200-i)}
            for i in range(65)}
    return {end: end}, bars, {}


def test_five_minute_uses_thirteen_complete_bars_no_future_or_cross_day():
    end = FIRST.open + 75 * MINUTE
    data = minutes(end)
    assert er.five_minute(FIRST, end, A, data) == 1
    data[1][end + MINUTE] = {A: prefix(end, 1, 10)}
    assert er.five_minute(FIRST, end, A, data) == 1
    early = FIRST.open + 60 * MINUTE
    assert er.five_minute(FIRST, early, A, minutes(early)) is None
    del data[1][end - 61 * MINUTE]
    assert er.five_minute(FIRST, end, A, data) is None


def test_revisions_only_affect_decisions_after_they_arrive():
    end = FIRST.open + 90 * MINUTE
    inputs = minutes(end)
    stamp = end - 13 * MINUTE
    inputs[2][stamp, A] = end + MINUTE
    assert er.five_minute(FIRST, end, A, inputs) == 1
    inputs[2][stamp, A] = end
    assert er.five_minute(FIRST, end, A, inputs) is None
    inputs[2].clear()
    inputs[1][stamp][A] = replace(inputs[1][stamp][A], available_at=end + MINUTE)
    assert er.five_minute(FIRST, end, A, inputs) is None


def test_early_coverage_uses_official_denominator_and_excludes_paused_batches():
    data = [batch(i, 101 + i) for i in range(9)]
    er.signal_windows(FIRST, data)
    counts = {k: Counter() for k in ("all", "early", "later")}
    states = {T+i*15*MINUTE: dict(ready=True, joint=i == 2) for i in range(9)}
    er.add_inputs(FIRST, dict(batches=data), ({k: k for k in states}, {}, {}), states, counts)
    assert counts["all"]["signals"] == 8 and counts["early"]["signals"] == 7
    assert counts["early"]["er8"] == 0 and counts["later"]["er8"] == 1
    assert counts["early"]["adaptive"] == 5 and counts["early"]["m5_er12"] == 0


def test_grid_has_fifteen_trials_and_equal_weight_reproduces_prior_er():
    assert len(er.TRIALS) == 15
    x, y = pair()
    for row, value in ((x, -.3), (y, .2)):
        row["er"] = dict.fromkeys(er.PERIODS, value)
        row["rank_inputs"]["er"] = value
    assert er.rank([x, y], "er8_third") == prior.prioritize([x, y], "er") == [y, x]
    assert er.rank([x, y], "A") == [x, y]
    y["er"]["er4"] = None
    assert er.rank([x, y], "er4_20") == [x, y]
    with pytest.raises(ValueError):
        prior.weighted_order([x, y], [0, 1], 0, 1)


def test_weight_can_change_priority_without_changing_membership():
    rows = [dict(spread=s, rr_long=rr, er={"er6": value})
            for s, rr, value in [(21, 2, -1), (17, 2, 1), (15, 1.5, 0)]]
    assert er.rank(rows, "er6_10") == rows
    assert er.rank(rows, "er6_third") == [rows[1], rows[0], rows[2]]


def test_oos_cannot_mix_or_skip_dates_and_uses_only_frozen_selection(monkeypatch):
    def session(day):
        return SimpleNamespace(date=day)
    with pytest.raises(ValueError, match="新增交易日"):
        er.plan(base, [session(date(2026, 12, 28))], False)
    for day in (er.CUTOFF, date(2026, 12, 29)):
        with pytest.raises(ValueError, match="2026-12-28"):
            er.plan(base, [session(day)], True)
    metrics = {k: dict(qualified=k == "er6_10", mean_net=0 if k == "er6_10" else 100)
               for k in er.TRIALS}
    locked = er.select(metrics, base)
    assert locked["mode"] == "er6_10"
    report = dict(selection=locked, config=base.config_hash(), phase="research", stability=metrics,
                  coverage=[dict(day=str(d)) for d in er.xnys_sessions(er.START, er.CUTOFF)])
    monkeypatch.setattr(er, "load", lambda _: report)
    first = [session(date(2026, 12, 28))]
    assert er.plan(base, first, True) == locked
    report["selection"] = dict(locked, mode="er8_third")
    with pytest.raises(ValueError, match="冻结选型"):
        er.plan(base, first, True)


def test_no_promotion_for_in_sample_only_failed_or_insufficient_observations():
    metrics = {m: dict(qualified=False, mean_net=i) for i, m in enumerate(er.TRIALS)}
    frozen = er.select(metrics, base)
    report = dict(coverage=[dict(full=True)]*4 + [dict(full=False)], stability=metrics)
    assert er.validation(report, None) == "pending_new_sessions"
    assert er.validation(report, frozen) == "exploratory_only"
    frozen["qualified"] = True
    assert er.validation(report, frozen) == "insufficient_days"
    report["coverage"].append(dict(full=True))
    assert er.validation(report, frozen) == "failed"
    metrics[frozen["mode"]]["qualified"] = True
    assert er.validation(report, frozen) == "passed"


def test_frozen_oos_has_only_baseline_primary_and_early_comparator():
    assert len(er.modes_for(None)) == 16
    assert er.modes_for({"mode": "er8_10"}) == ("A", "er8_10", "adaptive_third")
    assert er.modes_for({"mode": "adaptive_third"}) == ("A", "adaptive_third")


def test_missing_future_archive_cannot_substitute_a_training_day(tmp_path, monkeypatch):
    monkeypatch.setattr(er, "DIRECTORY", tmp_path)
    sessions = [SimpleNamespace(date=date(2026, 12, 28))]
    with pytest.raises(ValueError, match="2026-12-28"):
        er.check_archives(sessions)
    day = tmp_path / "2026-12-28"
    day.mkdir()
    (day / "selection.json").touch()
    for name in ("decisions", "feed"):
        (day / name).mkdir()
        (day / name / "item.json").touch()
    er.check_archives(sessions)


def test_duplicate_signal_and_out_of_order_clock_are_rejected():
    for rows in ([batch(0, 1), batch(0, 1)], [batch(3, 4), batch(1, 1)]):
        with pytest.raises(ValueError, match="时钟"):
            er.signal_windows(FIRST, rows)
