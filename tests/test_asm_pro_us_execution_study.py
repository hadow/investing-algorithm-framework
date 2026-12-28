"""入场执行对照。合成行情只用于核对时序、报价约束和独立账本。"""

from dataclasses import replace
from importlib import import_module

import pytest

from tests.test_asm_pro_us import ENHANCED, PACKAGE, config
from tests.test_asm_pro_us_entry_timing import A, FIRST, MINUTE, T, prefix, signal


study = import_module(f"{PACKAGE}.studies.spread.execution_study")
cli = import_module(f"{PACKAGE}.studies.spread.spread_study")
base = config.load_config(ENHANCED)


def start(mode, *, slip=0, price=100, vwap=None, pause=False):
    arm = study.ExecutionArm(base, slip, {T: dict(ready=True, joint=pause)}, mode)
    arm.book.session(FIRST)
    bars = {}
    if vwap:
        bars = {FIRST.open + i * MINUTE: {A: prefix(FIRST.open + (i-1)*MINUTE, 1, vwap)}
                for i in range(1, 16)}
    arm.inputs = ({T: T}, bars, {})
    arm.minute(T, T, {})
    row = dict(signal(), entry_atr=1, entry_side="long", trail_long=98)
    arm.decide(FIRST, T, T, {A: row})
    tick(arm, 1, 100)
    if price:
        arm.observe(T, 0, A, T + MINUTE + study.GRACE, price)
    return arm


def tick(arm, i, price, **fields):
    end = T + i * MINUTE
    bars = {A: replace(prefix(end-MINUTE, 1, price), **fields)} if price else {}
    arm.minute(end, end + study.GRACE, bars)


def test_immediate_stays_on_first_quote_and_respects_rr_and_pause():
    arm = start("immediate")
    assert arm.records[0]["delay"] == 0
    assert arm.book.positions[A].average == 100
    assert not start("immediate", price=103).records
    assert not start("limit", pause=True).pending
    assert arm.book.config.config_hash() == base.config_hash()


def test_limit_uses_slipped_close_not_low_or_later_minimum():
    arm = start("limit", slip=5)
    assert arm.plans[A]["limit"] == 99.9
    tick(arm, 2, 99.88, low=99)
    assert A in arm.pending and not arm.records
    tick(arm, 3, 99.84)
    assert arm.records[0]["fill"] == pytest.approx(99.84 * 1.0005)
    assert arm.records[0]["delay"] == 2
    tick(arm, 4, 99)
    assert len(arm.records) == 1
    assert study.ceiling(101.03, 10) == 100.92


@pytest.mark.parametrize("previous,current,filled", [(99.9, 99.95, True), (100, 99, False),
                                                      (99, 100, False)])
def test_confirm5_waits_for_closed_bar_and_next_quote(previous, current, filled):
    arm = start("confirm5")
    for i in range(2, 5):
        tick(arm, i, 99.5)
    tick(arm, 5, previous)
    assert not arm.records
    tick(arm, 6, current)
    assert bool(arm.records) is filled
    if not filled:
        for i in range(7, 12):
            tick(arm, i, 99.6)
        assert arm.records[0]["delay"] == 10


def test_vwap_only_uses_decision_data_and_missing_fallback():
    assert start("vwap").routes["missing_vwap"] == 1
    assert start("vwap", vwap=99.2).records[0]["delay"] == 0
    arm = start("vwap", vwap=98)
    assert not arm.records
    assert arm.plans[A]["bp"] == pytest.approx(10)
    assert study.discount("vwap", 100, 99, 1) == 0
    assert study.discount("vwap", 100, 98.9, 1) == 5
    assert study.discount("vwap", 100, 90, 1) == 20


def test_no_replacement_for_missing_first_quote_or_revised_history():
    arm = start("limit", price=None)
    tick(arm, 2, 99)
    assert arm.outcomes["missing_first"] == 1 and not arm.records
    arm = start("limit")
    arm.inputs[2][T + MINUTE, A] = T + 3*MINUTE
    tick(arm, 2, 100)
    assert A in arm.pending
    tick(arm, 3, 99)
    assert arm.outcomes["minute_revision"] == 1 and not arm.records


@pytest.mark.parametrize("fields", [dict(low=98), dict(high=104)])
def test_cancel_before_fill_if_either_level_touched(fields):
    arm = start("limit")
    tick(arm, 2, 99.5, **fields)
    assert not arm.records and arm.outcomes["level_touched"] == 1
    assert arm.book.available == arm.book.equity


def test_wait_reserves_budget_and_expires_without_chasing():
    arm = start("limit")
    assert arm.book.available < arm.book.equity
    for i in range(2, 12):
        tick(arm, i, 100)
    tick(arm, 12, 99.5)
    assert not arm.pending and not arm.records
    assert arm.outcomes["expired"] == 1 and arm.book.available == arm.book.equity


def test_entry_costs_compare_like_quantity_include_fees():
    x = study.costs([dict(signal_price=100, first=100, fill=99.9, shares=10,
                          fee=.3, delay=1)])
    assert x["first_bp"] == pytest.approx(-7)
    assert x["signal_bp"] == x["first_bp"]
    assert x["delayed"] == x["count"] == 1
    assert study.costs([]) == {"count": 0}


def test_original_exit_is_active_during_execution_study():
    arm = start("limit")
    tick(arm, 2, 99.8)
    end = T + 15 * MINUTE
    arm.states[end] = dict(ready=True, joint=False)
    arm.inputs[0][end] = end
    held = dict(signal(end), entry_side="long", entry_atr=1, score_long=45, trail_long=98)
    arm.decide(FIRST, end, end, {A: held})
    assert arm.book.working[A].reason == "spread_exit"


def test_frozen_mode_fails_if_fills_change():
    keys = ("net", "fees", "max_drawdown", "mean_capital_used", "fills", "daily")
    row = dict.fromkeys(keys, 0)
    reference = {"segments": [{str(s): {"B": row} for s in study.SLIPPAGE}]}
    current = {"segments": [{str(s): {"immediate": row.copy()} for s in study.SLIPPAGE}]}
    assert study.verify_baseline(current, reference) == 3
    current["segments"][0]["0"]["immediate"]["fills"] = ["different"]
    with pytest.raises(ValueError, match="立即组"):
        study.verify_baseline(current, reference)


def test_no_mix_of_legacy_or_depth_inputs():
    dates = ["--start", "2026-12-24", "--end", "2026-12-24"]
    for options in (["--frozen-momentum"], ["--frozen-momentum", "--execution", "--refresh"],
                    ["--execution", "--source", "depth"], ["--execution", "--momentum"]):
        with pytest.raises(SystemExit):
            cli.main(dates + options)
    with pytest.raises(ValueError, match="RSI65"):
        study.compare(base.original_momentum(), [])
