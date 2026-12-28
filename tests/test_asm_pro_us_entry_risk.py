"""独立入场、软排序与隔夜仓位研究的离线边界验证。"""

from datetime import timedelta
from importlib import import_module
from types import SimpleNamespace

import pytest

from tests.test_asm_pro_us import PACKAGE
from tests.test_asm_pro_us_backtest import HALF, NORMAL, execution, ledger, plan
from tests.test_asm_pro_us_directions import A, B, FIRST, MINUTE, T, base, candle, sample


study = import_module(f"{PACKAGE}.studies.spread.entry_risk")
overnight = import_module(f"{PACKAGE}.engine.overnight")
ranking = import_module(f"{PACKAGE}.strategy.intraday_rank")
paper = import_module(f"{PACKAGE}.broker.paper")
recovery = import_module(f"{PACKAGE}.broker.recovery")
normal = dict(ready=True, joint=False)
weak = dict(ready=True, joint=True)


def test_independent_rules_do_not_change_each_other_or_formal_settings():
    original = study.profiles(base.legacy_universe())["original"]
    rules = {k: v.profile(original) for k, v in study.TRIALS.items()}
    assert rules["current"].config_hash().startswith("0c981ca4")
    assert rules["original"] == rules["quality"] == rules["caps"] == original
    assert all(rule.risk == base.risk and not rule.allow_short for rule in rules.values())
    first = dict(sample(A, "long"), rr_long=1.3)
    second = dict(sample(B, "long"), spread=16)
    assert study.eligible(rules["spread"], first, weak)
    assert not study.eligible(rules["spread"], second, normal)
    assert study.eligible(rules["rr"], second, weak)
    assert not study.eligible(rules["rr"], first, normal)
    assert study.eligible(rules["pause"], first, normal)
    assert not study.eligible(rules["pause"], first, weak)


def test_priority_keeps_weaker_rows_and_preserves_ties():
    factors = {0: dict(edge=13, net_rr=1.3), 1: dict(edge=20, net_rr=1.8),
               2: dict(edge=19, net_rr=2.1), 3: dict(edge=21, net_rr=2.2)}
    assert ranking.prioritize(list(factors), factors) == [3, 1, 2, 0]
    assert ranking.prioritize([], {}) == []


@pytest.mark.parametrize("policy,shares", [("single", 75), ("portfolio", 62), ("caps", 62), ("flat", 0)])
def test_cap_sizing_uses_current_equity_and_rounds_down(policy, shares):
    book = SimpleNamespace(config=base, equity=100_000, working={},
                           positions={s: SimpleNamespace(direction=1, mark=100, shares=140)
                                      for s in range(8)})
    assert set(overnight.retained(book, *study.LIMITS[policy]).values()) == {shares}
    book.equity = 80_000
    assert set(overnight.retained(book, .075, None).values()) == {60}
    book.working[0] = object()
    assert 0 not in overnight.retained(book, .075, .5)


def near_close(policy):
    end = FIRST.close - 15 * MINUTE
    arm = study.RiskArm(study.profiles(base)["original"], 0, {T: normal, end: normal}, study.TRIALS[policy])
    arm.book.session(FIRST)
    arm.inputs = {T: T, end: end}, {}, {}
    arm.decide(FIRST, T, T, {A: sample(A, "long")})
    arm.observe(T, 0, A, T + MINUTE, 100)
    return arm, end


def test_trim_waits_for_next_available_bar_and_never_opens_at_cutoff():
    arm, end = near_close("single")
    initial = arm.book.positions[A].shares
    arm.decide(FIRST, end, end + timedelta(seconds=7), {B: sample(B, "long", end)})
    assert B not in arm.pending and arm.book.positions[A].shares == initial
    assert arm.book.working[A].reason == "overnight_reduce"
    arm.minute(end + MINUTE, end + MINUTE, {})
    assert arm.book.positions[A].shares == initial
    arm.minute(end + 2 * MINUTE, end + 2 * MINUTE,
               {A: candle(end + MINUTE, 101, 101, 101, 101, symbol=A)})
    assert arm.book.positions[A].shares == 74
    arm.finish_day()
    assert arm.daily[-1]["reduced"] == initial - 74


def test_prior_exit_and_stop_take_precedence():
    arm, end = near_close("single")
    arm.decide(FIRST, end, end, {A: dict(sample(A, "short", end), candidate=False)})
    assert arm.book.working[A].reason == "spread_exit"
    assert not arm.reductions
    arm, end = near_close("single")
    arm.decide(FIRST, end, end, {})
    arm.minute(end + MINUTE, end + MINUTE, {A: candle(end, 97, 96, 99, 99, symbol=A)})
    assert not arm.book.positions
    assert arm.result()["closed_trades"][0]["exit_reason"] == "stop"


def test_cutoff_control_does_not_sell_and_truncation_cannot_force_a_sale():
    arm, end = near_close("cutoff")
    arm.decide(FIRST, end, end, {B: sample(B, "long", end)})
    assert not arm.book.working and A in arm.book.positions
    arm, _ = near_close("flat")
    arm.finish_day()
    assert arm.daily[-1]["requested"] == 0 and A in arm.book.positions


def test_acceptance_needs_continuous_history_and_all_costs():
    coverage = [dict(day=str(i), full=True) for i in range(2)]
    segment = {str(slip): {name: dict(net=100, max_drawdown=.02, daily=coverage)
                           for name in study.TRIALS} for slip in study.SLIPPAGE}
    report = dict(coverage=coverage, segments=[segment])
    assert study.assess(report) == []
    segment["0"]["quality"]["max_drawdown"] = .01
    assert study.assess(report) == ["quality"]
    segment["10"]["quality"]["net"] = 99
    assert study.assess(report) == []
    segment["10"]["quality"]["net"] = 100
    coverage[1]["full"] = False
    assert study.assess(report) == []


def test_formal_profile_matches_selected_arm_and_preserves_previous_ledger(tmp_path):
    limits = base.overnight_limits
    assert base.spread.ranking == "quality" and base.dual_index_pause
    assert (limits.single, limits.portfolio) == study.LIMITS["caps"]
    assert (base.spread.entry_above, base.min_rr) == (12, 1.3)
    old = study.profiles(base)["combined"]
    recovery.BrokerBook(old, tmp_path, FIRST).save()
    assert recovery.historical_book(base, tmp_path, FIRST).binding["config"] == old.config_hash()
    with pytest.raises(recovery.RecoveryError):
        recovery.BrokerBook(base, tmp_path, FIRST)


@pytest.mark.parametrize("single,portfolio", [(0, .5), (.16, .5), (.1, .09), (.1, 1.01), (True, .5)])
def test_invalid_limits_rejected(single, portfolio):
    values = base.model_dump()
    values["spread"]["overnight_limits"] = dict(single=single, portfolio=portfolio)
    with pytest.raises(ValueError):
        type(base).model_validate(values)


@pytest.mark.parametrize("session", [FIRST, HALF])
def test_formal_paper_batch_waits_for_following_quote_and_cannot_repeat(tmp_path, session):
    book = recovery.BrokerBook(base, tmp_path, session)
    t = session.open + 15 * MINUTE
    buy = book.reserve(plan(at=t), t, book.equity)
    book.update(ledger.Report("buy", buy.id, t + MINUTE, "fill", buy.quantity, 100))
    router = SimpleNamespace(book=book, session=session, execution=execution.Execution(book), forbidden=set())
    end = session.close - 15 * MINUTE
    router.execution.signal_close(end - 15 * MINUTE, {}, session)
    assert not book.working
    gate = SimpleNamespace(candidate=plan(B, at=end))
    signals = SimpleNamespace(engine=SimpleNamespace(gates={B: gate}))
    now = end + timedelta(seconds=7)
    for _ in range(2):
        paper.reserve_batch(router, signals, end, dict(candidates=[B]), {}, now)
    assert set(book.working) == {A}
    order = book.working[A]
    assert order.created == now and order.quantity == buy.quantity - 74
    assert book.positions[A].shares == buy.quantity and order.reason == "overnight_reduce"
    restored = recovery.BrokerBook(base, tmp_path, session)
    assert restored.working[A].id == order.id
    assert sum(e["kind"] == "overnight_review" for e in restored.log) == 1


def test_partially_filled_overnight_reduction_does_not_become_full_exit(tmp_path):
    book = recovery.BrokerBook(base, tmp_path, FIRST)
    buy = book.reserve(plan(), T, book.equity)
    book.update(ledger.Report("buy", buy.id, T + MINUTE, "fill", buy.quantity, 100))
    end = FIRST.close - 15 * MINUTE
    execution.Execution(book).signal_close(end, {}, FIRST)
    order = book.working[A]
    book.update(ledger.Report("partial", order.id, end + MINUTE, "fill", 10, 100))
    book.cancel(order, FIRST.close, "timeout", "expired")
    next_book = recovery.BrokerBook(base, tmp_path / "next", NORMAL)
    bars = {FIRST.close: SimpleNamespace(close=100, available_at=FIRST.close)}
    engine = SimpleNamespace(stream=SimpleNamespace(closed={A: {15: bars}}), gates={})
    recovery.rollover(book, next_book, {FIRST.date: FIRST, NORMAL.date: NORMAL},
                      SimpleNamespace(engine=engine, session=NORMAL), {})
    assert next_book.positions[A].shares == buy.quantity - 10
    assert not next_book.working and not next_book.deferred
