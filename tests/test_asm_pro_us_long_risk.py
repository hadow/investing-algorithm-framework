"""美股新多仓风险控制的时序、仓位及资金占用测试。"""

from importlib import import_module

import pytest

from tests.test_asm_pro_us import PACKAGE
from tests.test_asm_pro_us_backtest import A, B, FIRST, T, MINUTE, plan, candle
from tests.test_asm_pro_us_directions import base, batch, sample, cli
from tests.test_asm_pro_us_short import short


risk = import_module(f"{PACKAGE}.studies.spread.long_risk")
STEP = risk.STEP


def state(spy=False, qqq=False, *, persistent=False, ready=True):
    return dict(ready=ready, joint=spy and qqq, persistent=persistent, spy=spy, qqq=qqq)


@pytest.mark.parametrize("snapshot, expected", [
    (state(), (1, 1, 1, 1)),
    (state(True), (0.75, 1, 1, 0.75)),
    (state(False, True), (0.75, 1, 1, 0.75)),
    (state(True, True), (0.5, 1, 0, 0.5)),
    (state(True, True, persistent=True), (0.5, 0, 0, 0)),
    (state(True, None, ready=False), (1, 1, 1, 1)),
])
def test_rules(snapshot, expected):
    assert tuple(risk.multiplier(k, snapshot) for k in risk.LONG_RULES) == expected


def test_adjacent_closed_windows_only():
    times = [T + i * STEP for i in (0, 1, 3, 4, 5)]
    states = {t: state(True, True) for t in times}
    states[times[3]] = state(ready=False)
    data = dict(batches=[batch(t, sample(A, "long", t)) for t in times])
    risk.annotate(states, data)
    assert [states[t]["persistent"] for t in times] == [False, True, False, False, False]
    assert all(s["long_candidates"] == 1 for s in states.values())
    # 删除未来批次不得改变较早的判断。
    prior = {t: state(True, True) for t in times[:2]}
    risk.annotate(prior, dict(batches=data["batches"][:2]))
    assert prior == {t: states[t] for t in times[:2]}


def test_scale_caps_risk_and_notional_through_fill():
    obj = risk.LongArm(base, 0, "scale", {T: state(True, True)})
    obj.book.session(FIRST)
    obj.inputs = {T: T}, {}, {}
    obj.decide(FIRST, T, T, {A: sample(A, "long"), B: dict(sample(B, "long"), stop_long=99)})
    first, second = (obj.book.working[s] for s in (A, B))
    assert first.equity == second.equity == 50000
    assert first.quantity == 72 and second.quantity == 75
    assert first.risk <= 150
    assert obj.book.portfolio()["portfolio_budget"] == 1500
    obj.book.factor = 1.0
    obj.observe(T, 0, A, T + MINUTE, 100.10)
    assert first.filled < 72
    assert obj.book.position_risk(obj.book.positions[A]) <= 150
    assert base.risk.risk_per_trade == 0.003 and not base.allow_short


def test_pause_preserves_exit_and_reopens_with_no_phantom_cooldown():
    end = T + STEP
    obj = risk.LongArm(base, 0, "pause", {T: state(True, True, persistent=True), end: state()})
    obj.inputs = {T: T, end: end}, {}, {}
    obj.book.session(FIRST)
    obj.book.reserve(plan(), T, obj.book.equity)
    obj.execution.open_minute(T, {A: 100})
    obj.decide(FIRST, T, T, {A: sample(A, "short"), B: sample(B, "long")})
    assert not obj.book.working[A].opening and obj.book.working[A].reason == "spread_exit"
    assert B not in obj.book.occupied and B not in obj.last
    obj.execution.open_minute(T + MINUTE, {A: 100})
    obj.decide(FIRST, end, end, {B: sample(B, "long", end)})
    assert obj.book.working[B].opening
    assert obj.book.working[B].quantity == 145


def test_utilization_excludes_short_proceeds_and_adds_mark_loss():
    obj = risk.variants(base, {})["0"]["both"]
    obj.book.session(FIRST)
    order = obj.book.reserve(short(), T, obj.book.equity)
    obj.execution.open_minute(T, {A: 100})
    for i, price in enumerate([99, 101]):
        bar = candle(T + i * MINUTE, price, price, price, price)
        obj.minute(bar.end, bar.end, {A: bar})
    result = obj.result()
    assert result["mean_capital_used"] == pytest.approx(order.filled * 100.5 / 100000)
    assert result["peak_capital_used"] == pytest.approx(order.filled * 101 / 100000)
    assert result["mean_gross_exposure"] == pytest.approx(order.filled * 100 / 100000)


def test_wrong_source_rejected_before_loading_archives():
    with pytest.raises(SystemExit):
        cli.main(["--long-risk", "--source", "depth", "--start", "2026-12-15", "--end", "2026-12-15"])
