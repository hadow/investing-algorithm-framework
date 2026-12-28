"""分批入场的合成订单、成交顺序、保护及事后归因。"""

from importlib import import_module

import pytest

from tests.test_asm_pro_us import PACKAGE
from tests.test_asm_pro_us_execution_study import A, FIRST, MINUTE, T, base, prefix, signal, tick


study = import_module(f"{PACKAGE}.studies.spread.split_entry")


def start(mode, *, slip=0, vwap=None, quote=100, pause=False, cap=None):
    arm = study.SplitArm(base, slip, {T: dict(ready=True, joint=pause)}, mode)
    arm.book.session(FIRST)
    bars = {}
    if vwap:
        bars = {FIRST.open + i * MINUTE: {A: prefix(FIRST.open + (i-1)*MINUTE, 1, vwap)}
                for i in range(1, 16)}
    arm.inputs = ({T: T}, bars, {})
    arm.minute(T, T, {})
    arm.decide(FIRST, T, T, {A: dict(signal(), entry_atr=1, entry_side="long", trail_long=98)})
    if cap:
        arm.pending[A].quantity = cap
    tick(arm, 1, 100)
    if quote:
        arm.observe(T, 0, A, T + MINUTE + study.single.GRACE, quote)
    return arm


@pytest.mark.parametrize("mode,pct", [("pull50", 50), ("pull70", 70)])
def test_partial_keeps_same_id_cash_risk_and_original_targets(mode, pct):
    arm = start(mode)
    order, item = arm.balance[A]
    assert order.filled == item["planned"] * pct // 100
    assert order.risk > 0 and order.cash > 0 and arm.book.available < arm.book.cash
    assert arm.book.positions[A].entry_id == order.id
    before = arm.book.portfolio()
    assert before["position_risk"] + before["pending_risk"] <= 300
    tick(arm, 2, 99.85)
    position = arm.book.positions[A]
    assert not arm.balance and A not in arm.book.working
    assert len(arm.records) == 1 and item["added"] > 0
    assert position.shares == item["initial"] + item["added"] <= item["planned"]
    assert position.average == pytest.approx((item["initial"]*100 + item["added"]*99.85)/position.shares)
    assert position.first == 2 * position.average - 98
    assert (position.stop, position.target) == (98, 104)
    assert arm.book.position_risk(position) <= 300
    assert order.risk == order.cash == 0
    assert arm.result()["net"] == pytest.approx(arm.result()["cycles"][0]["net"])


def test_small_order_never_rounded_up_or_reopened():
    arm = start("pull50", cap=1)
    assert arm.book.positions[A].shares == 1 and not arm.balance
    tick(arm, 2, 99)
    assert arm.book.positions[A].shares == 1
    assert not start("adaptive", pause=True).records
    assert not start("pull70", quote=103).records


def test_pullback_slip_is_inside_limit_and_only_first_valid_minute_is_used():
    arm = start("pull70", slip=5)
    tick(arm, 2, 99.89, low=99.5)
    assert A in arm.balance
    tick(arm, 3, 99.84)
    tick(arm, 4, 99.5)
    rec = arm.records[0]
    assert rec["delay"] == 2 and rec["second"] == pytest.approx(99.84 * 1.0005)
    assert rec["second"] <= rec["limit"]


def test_breakout_requires_confirmation_then_next_price_and_rechecks_risk():
    arm = start("breakout")
    tick(arm, 2, 100.2)
    assert A in arm.balance
    tick(arm, 3, 100)
    assert A in arm.balance
    tick(arm, 4, 100.15)
    tick(arm, 5, 100.25)
    rec = arm.records[0]
    assert rec["delay"] == 4 and rec["second"] == 100.25
    assert 0 < rec["added"] and rec["shares"] < rec["planned"]
    assert arm.book.position_risk(arm.book.positions[A]) <= 300


def test_breakout_insufficient_rr_releases_only_remainder():
    arm = start("breakout")
    tick(arm, 2, 100.2)
    tick(arm, 3, 101)
    rec = arm.records[0]
    assert rec["release"] == "review_rejected" and not rec["added"]
    assert arm.book.positions[A].shares == rec["initial"]


@pytest.mark.parametrize("touch", ["stop", "tp1"])
def test_protection_precedes_second_order_and_never_reopens(touch):
    arm = start("pull50")
    tick(arm, 2, 100)
    tick(arm, 3, 99.7, **({"low": 97} if touch == "stop" else {"high": 102.1}))
    assert not arm.balance and not arm.records[0]["added"]
    if touch == "stop":
        assert A not in arm.book.positions
    else:
        assert arm.book.positions[A].tp1_sold > 0
    tick(arm, 4, 99.5)
    assert not arm.records[0]["added"]


def test_expiry_missing_and_revision_cancel_remainder():
    for reason in ("expired", "missing", "revision"):
        arm = start("pull70")
        if reason == "revision":
            arm.inputs[2][T + MINUTE, A] = T + 3*MINUTE
        tick(arm, 2, 100)
        assert A in arm.balance
        if reason == "expired":
            for i in range(3, 12):
                tick(arm, i, 100)
        else:
            tick(arm, 3, 99.8 if reason == "revision" else None)
        assert not arm.balance and not arm.book.working
        assert arm.book.positions[A].shares == arm.records[0]["initial"]
        assert arm.book.available == arm.book.cash


def test_vwap_fraction_and_fallback():
    assert study.plan("adaptive", 100, 99, 1) == (100, 0)
    assert study.plan("adaptive", 100, 98, 1) == (70, 10)
    assert study.plan("adaptive", 100, 97, 1) == (50, 20)
    assert start("adaptive").records[0]["pct"] == 100
    assert start("adaptive", vwap=98.5).records[0]["pct"] == 70
    assert start("adaptive", vwap=97).records[0]["pct"] == 50


def test_strong_trend_cohort_is_fixed_including_missed_and_excluding_missing():
    labels = {("day", A): {30: dict(price=101), 60: dict(price=101)},
              ("day", "B"): {30: dict(price=101)}, ("day", "C"): {30: dict(price=99), 60: dict(price=110)}}
    group = {m: dict(cycles=[]) for m in study.MODES}
    group["immediate"].update(executions=[dict(signal="day", symbol=s, first=100) for s in [A, "B", "C"]],
                              cycles=[dict(signal="day", symbol=A, net=20)])
    group["pull50"]["cycles"] = [dict(signal="day", symbol=A, net=10)]
    values = study.cohort([{"0": group}], labels, "0")
    assert values["pull50"]["retention"] == .5
    assert values["adaptive"] == dict(complete=2, strong=1, captured=0, net=0, retention=0)


@pytest.mark.parametrize("mode", ["immediate", "adaptive"])
def test_unplanned_partial_is_not_a_second_tranche(mode):
    arm = start(mode, quote=None)
    # 用成交量参与上限构造非主动分批，不能追买或改变原订单终态处理。
    arm.execution.participation = .1
    arm.execution.volume[A] = 100
    arm.observe(T, 0, A, T + MINUTE + study.single.GRACE, 100)
    item = arm.records[0]
    assert item["initial"] == 10 < item["planned"]
    assert not arm.balance
    tick(arm, 2, 99.5)
    assert item["added"] == 0 and arm.book.positions[A].shares == 10


def test_same_day_end_releases_pending_balances_without_liquidation():
    arm = start("pull70")
    first = arm.book.positions[A].shares
    arm.finish(T + 3*MINUTE)
    assert not arm.balance and not arm.book.working and arm.book.positions[A].shares == first
    assert arm.records[0]["release"] == "end_of_window"
