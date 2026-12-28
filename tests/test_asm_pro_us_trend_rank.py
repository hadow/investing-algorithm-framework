"""候选排名只改可买标的的顺序。合成行情只用于工程测试。"""

from importlib import import_module
from math import nan

import pytest

from tests.test_asm_pro_us import PACKAGE
from tests.test_asm_pro_us_backtest import FIRST, MINUTE, T
from tests.test_asm_pro_us_entry_timing import A, signal
from tests.test_asm_pro_us_momentum import base
from tests.test_asm_pro_us_trend_score import point, trend


study = import_module(f"{PACKAGE}.studies.spread.trend_rank")
inputs = import_module(f"{PACKAGE}.studies.spread.rank_inputs")
B = "ZZZ.US"


def pair():
    values = dict(dmi=-.2, acceleration=.4, er=None)
    x = dict(signal(), spread=19, rr_long=1.5, entry_side="long", rank_inputs=values)
    y = dict(x, symbol=B, spread=14, rr_long=2.1,
             rank_inputs=dict(dmi=.2, acceleration=-.1, er=None))
    return x, y


def test_only_one_factor_changes_the_existing_tie_break():
    x, y = pair()
    assert study.prioritize([x, y], "dmi") == [y, x]
    assert study.prioritize([x, y], "acceleration") == [x, y]
    assert study.prioritize([x, y], "er") == [x, y]
    assert study.prioritize([x, y], "A") == [x, y]
    assert study.prioritize([x], "dmi") == [x]
    assert x["spread"] == 19 and y["spread"] == 14
    y["rr_long"] = 1.4
    assert study.prioritize([x, y], "dmi") == [x, y]
    with pytest.raises(ValueError):
        study.prioritize([x, y], "future")


def test_only_eligible_names_participate_in_percentiles_and_original_score_is_preserved():
    x, y = pair()
    z = dict(x, symbol="C.US", spread=50, rr_long=5)
    rank = study.TrendRanking("dmi")
    order = rank.prepare(FIRST, T, {r["symbol"]: r for r in (x, y, z)}, {}, 1)
    assert order([x, y]) == [y, x]
    batch = rank.batches[-1]
    assert batch["formal_order"] == [A, B] and batch["changed"]
    assert batch["order"] == [B, A]
    assert order([]) == []


def test_short_histories_do_not_reward_missing_data_or_bridge_gaps():
    history = trend.TrendHistory()
    values = [history.features(point(i)) for i in range(9)]
    assert all(v["acceleration"] is None and v["er"] is None for v in values[:8])
    assert values[-1]["er"] == 1 and values[-1]["acceleration"] > 0
    old = values[-1].copy()
    after = history.features(point(10))
    assert after["acceleration"] is None and after["er"] is None
    assert values[-1] == old
    assert history.features(point(120))["er"] is None


def test_rebuilt_inputs_bind_clock_exit_and_all_eligible_rows():
    row = dict(signal(), available_at=T, entry_spreads={"B": 15}, long_ready=True,
               rank_inputs=dict(dmi=.1, acceleration=None, er=None))
    ref = dict(row, available_at=T.isoformat())
    required = {(T.isoformat(), A): (ref, T)}
    assert inputs.match([row], required)[T.isoformat()][A] == row["rank_inputs"]
    for altered in ([], [row, row], [dict(row, score_long=12)], [dict(row, available_at=T+MINUTE)],
                    [dict(row, entry_spreads={"B": 13})],
                    [dict(row, rank_inputs=dict(row["rank_inputs"], er=nan))]):
        with pytest.raises(ValueError):
            inputs.match(altered, required)


def test_rank_does_not_change_eligibility_or_exit():
    x, y = pair()
    states = {T: dict(ready=True, joint=False)}
    arms = {m: study.RankArm(base, 0, states, m) for m in study.MODES}
    for arm in arms.values():
        arm.book.session(FIRST)
        arm.inputs = ({T: T}, {}, {})
        arm.minute(T, T, {})
        arm.decide(FIRST, T, T, {A: x, B: y})
        assert set(arm.pending) == {A, B}
        arm.observe(T, 0, A, T, 100)
        assert not arm.book.positions
        arm.observe(T, 0, A, T + MINUTE, 100)
        assert A in arm.book.positions
    assert list(arms["A"].pending) == [B]
    assert arms["dmi"].rank.batches[-1]["order"] == [B, A]
    assert arms["A"].rank.batches[-1]["order"] == [A, B]
    end = T + 15 * MINUTE
    states[end] = dict(ready=True, joint=True)
    for arm in arms.values():
        arm.finish(end)
        arm.inputs[0][end] = end
        arm.decide(FIRST, end, end, {A: dict(x, end=end, score_long=40), B: dict(y, end=end)})
        assert arm.book.working[A].reason == "spread_exit" and B not in arm.pending


def test_budget_cost_matches_signal_and_symbol_not_merely_a_stock_or_day():
    base_arm = dict(cycles=[dict(signal="t", symbol=A, net=12), dict(signal="later", symbol=A, net=8),
                            dict(signal="t", symbol=B, net=-4), dict(signal="t", symbol="C.US", net=25)])
    trial = dict(blocked=[dict(signal="t", symbol=A, reason="insufficient_cash"),
                          dict(signal="t", symbol=B, reason="portfolio_risk_limit")])
    result = study.budget_cost(base_arm, trial)
    assert result == dict(count=2, profit=12, avoided_loss=4, net=8,
                          reasons=dict(insufficient_cash=1, portfolio_risk_limit=1))


def test_contributions_include_marked_open_cycles_and_reconcile():
    ref = dict(net=10, cycles=[dict(signal="t", symbol=A, net=15),
                               dict(signal="x", symbol=A, net=-5)])
    trial = dict(net=12, cycles=[dict(signal="t", symbol=A, net=9),
                                 dict(signal="t", symbol=B, net=3)])
    changes = study.opportunity(ref, trial)
    assert changes["missed_net"] == -5 and changes["added_net"] == 3
    assert changes["matched_delta"] == -6 and changes["net_delta"] == 2


def test_aggregate_keeps_one_common_strong_cohort_and_accounts_for_capital(monkeypatch):
    group = {m: dict(signals=2, net=10) for m in study.MODES}
    monkeypatch.setattr(study.momentum, "aggregate", lambda *args, **kwargs: {"0": group})
    anchors = {("t", A): dict(strong=True), ("t", B): dict(strong=None)}
    arms = {m: dict(cycles=[dict(signal="t", symbol=A if m == "A" else B, net=10)],
                    contests=1, small_fills=0, minutes=390, mean_capital_used=.5, blocked=[])
            for m in study.MODES}
    totals = study.aggregate([{"0": arms}], anchors, {}, 100000)["0"]
    assert totals["A"]["capture_rate"] == 1 and totals["er"]["captured"] == 0
    assert totals["A"]["capital_day_bp"] == pytest.approx(2)
    assert totals["er"]["opportunity"]["missed"] == 1
    group["er"]["signals"] = 1
    with pytest.raises(ValueError, match="正式信号"):
        study.aggregate([{"0": arms}], anchors, {}, 100000)
