"""按最低成交金额、风险预算和委托终态核验新分配方案。"""

from importlib import import_module
from types import SimpleNamespace as NS

import pytest

from tests.test_asm_pro_us import PACKAGE, FORMAL, config
from tests.test_asm_pro_us_backtest import FIRST, T, MINUTE, ledger, plan


study = import_module(f"{PACKAGE}.studies.spread.allocation_replay")
orders = import_module(f"{PACKAGE}.broker.orders")
formal = config.load_config(FORMAL)
rules = study.variants(formal)
base = rules["current"]


def test_formal_matches_replayed_profile_and_preserves_sequential_control():
    assert formal == rules["strict_proportional_2.5_0"]
    assert base.risk.allocation is None
    assert base.config_hash() == "0d377846777b5fc33ab5faadd78da57bcfc5c4d4d29db3ad60d82353cbc16534"
    b = ledger.Ledger(formal)
    b.session(FIRST)
    assert not reserve(b, ["WIDE.US"], entry=100, stop=80, target=140)[0]
    active = reserve(b, [f"S{i}.US" for i in range(7)], stop=99)
    assert [(o.quantity, o.minimum_shares) for o in active] == [(142, 25)] * 7
    assert not reserve(b, ["LATE.US"], T+60*MINUTE, stop=99)[0]
    assert len(b.working) == 7 and not any(e["kind"] == "cash_timeout" for e in b.log)


def book(name="balanced_2_45", lot=1):
    result = ledger.Ledger(rules[name], lot=lot)
    result.session(FIRST)
    return result


def reserve(b, names, at=T, **kw):
    return [order for _, order in b.reserve_ranked(
        [plan(s, at=at, **kw) for s in names], at, b.equity)]


def test_ranked_minimum_and_balanced_residual():
    names = [f"S{i}.US" for i in range(7)]
    b = book()
    allocation = reserve(b, names, stop=99)
    assert [o.quantity for o in allocation] == [147, 142, 142, 142, 142, 142, 142]
    assert all(o.minimum_shares == 20 for o in allocation)
    assert b.frozen <= 100000 and b.portfolio()["pending_risk"] <= 1500
    assert [o.quantity for o in reserve(book("minimum_2_0"), names, stop=99)] == [150]*6 + [99]
    assert len(rules) == 60 and base.risk.allocation is None
    assert "review_minutes" not in rules["proportional_2_0"].risk.allocation.model_dump()


def test_skip_unaffordable_minimum_and_never_inflate_natural_size():
    b = book()
    assert not b.reserve(plan("WIDE.US", entry=100, stop=70, target=160), T, b.equity)
    assert b.log[-1]["reason"] == "allocation_minimum"
    reserve(b, [f"S{i}.US" for i in range(6)], stop=99)
    reserve(b, ["L.US"], entry=7000, stop=6950, target=7200)
    candidates = [plan("EXP.US", entry=3200, stop=3180, target=3250), plan("OK.US", stop=99)]
    high, low = [o for _, o in b.reserve_ranked(candidates, T, b.equity)]
    assert not high and low.quantity == 29
    assert not reserve(b, ["DUST.US"], stop=99)[0]


def test_lot_order_fees_and_price_recheck_do_not_round_up():
    b = book(lot=10)
    b.order_fee = lambda side, price, count: 5.
    filled = reserve(b, [f"S{i}.US" for i in range(35)], stop=99)
    assert all(o.quantity % 10 == 0 and o.quantity >= 20 for o in filled)
    assert b.frozen <= b.equity and b.portfolio()["pending_risk"] <= 1500
    b = book()
    first = reserve(b, ["X.US"], stop=99)[0]
    check = b.entry_review(first.levels, first.equity, order=first, quote=99.9, cash=2001)
    assert check.reason == "allocation_minimum" and not check.shares


def test_pressure_review_skips_partial_and_waits_for_broker_confirmation(tmp_path):
    b = orders.BrokerBook(rules["balanced_2_45"], tmp_path, FIRST)
    active = reserve(b, [f"S{i}.US" for i in range(7)], stop=99)
    for o in active:
        b.remote[o.id] = {"external": o.id}
    first, second = active[:2]
    b.update(ledger.Report("part", first.id, T, "fill", 1, 100))
    frozen = b.frozen
    assert not reserve(b, ["Y.US"], T+44*MINUTE, stop=99)[0]
    assert not any("cancel" in r for r in b.remote.values())
    assert not reserve(b, ["Z.US"], T+45*MINUTE, stop=99)[0]
    assert [k for k, v in b.remote.items() if v.get("cancel") == "cash_timeout"] == [second.id]
    assert b.frozen == frozen and second.symbol in b.working
    b.save()
    b = orders.BrokerBook(rules["balanced_2_45"], tmp_path, FIRST)
    assert b.remote[second.id]["cancel"] == "cash_timeout" and b.frozen == frozen
    b.update(ledger.Report("cancel", second.id, T+46*MINUTE, "cancelled"))
    assert b.frozen < frozen and first.symbol in b.positions


def test_pressure_review_needs_cash_pressure_and_does_not_touch_exits():
    b = book()
    first = reserve(b, ["FIRST.US"], stop=99)[0]
    b.update(ledger.Report("buy", first.id, T, "fill", first.quantity, 100))
    sell = b.exit(first.symbol, T, "tp1", 5)
    older = reserve(b, ["OLDER.US"], stop=99)[0]
    assert reserve(b, ["NEXT.US"], T+45*MINUTE, stop=99)[0]
    assert not reserve(b, ["WIDE.US"], T+46*MINUTE, stop=60, target=180)[0]
    assert b.working[older.symbol] is older and b.working[first.symbol] is sell


def test_cancel_in_flight_can_still_fill():
    b = study.ReplayLedger(rules["balanced_2_45"])
    b.session(FIRST)
    old = reserve(b, [f"S{i}.US" for i in range(7)], stop=99)[0]
    reserve(b, ["Y.US"], T+45*MINUTE, stop=99)
    assert old.id in b.requests and old.cash > 0
    b.update(ledger.Report("late", old.id, T+46*MINUTE, "fill", old.quantity, 100))
    b.confirm(T+46*MINUTE)
    assert old.status == "filled" and old.symbol in b.positions and not b.requests


def test_replay_no_fill_from_publication_bar_and_no_over_limit():
    arm = study.Replay(base, {"positions": {}}, dict(cash=100000, equity=100000, marks={}), FIRST, 5)
    order = arm.book.reserve(plan("A.US", stop=99), T+study.GRACE, 100000)
    def minute(i, low):
        bar = NS(start=T+i*MINUTE, low=low, high=103, close=100, open=100, volume=10000)
        arm.minute(T+(i+1)*MINUTE+study.GRACE, {"A.US": bar})
    minute(0, 99.8)
    minute(1, 99.99)
    assert order.filled == 0
    minute(2, 99.80)
    assert order.filled == order.quantity and order.value == order.quantity * 100


def test_invalid_wait_rejected():
    for value in (0, -1, True, 391):
        with pytest.raises(ValueError):
            config.Allocation(method="balanced", min_weight=.02, target_weight=.15, review_minutes=value)


def test_strict_proportional_drops_natural_dust_and_shares_cash():
    b = book("strict_proportional_2_0")
    assert not b.reserve(plan("WIDE.US", entry=100, stop=70, target=160), T, b.equity)
    allocation = reserve(b, [f"S{i}.US" for i in range(7)], stop=99)
    assert [o.quantity for o in allocation] == [142] * 7
    assert b.frozen <= 100000 and b.portfolio()["pending_risk"] <= 1500


def test_next_quote_is_frozen_and_not_matched_against_its_own_low():
    arm = study.Replay(base, {"positions": {}}, dict(cash=100000, equity=100000, marks={}),
                       FIRST, 0, "next")
    order = arm.book.reserve(plan("A.US", stop=99), T+study.GRACE, 100000)
    for i, (low, close) in enumerate([(99.2, 99.8), (99.9, 100.), (99.7, 100.)]):
        bar = NS(start=T+i*MINUTE, low=low, high=101., close=close, open=100., volume=10000)
        arm.minute(T+(i+1)*MINUTE+study.GRACE, {"A.US": bar})
        if i < 2:
            assert not order.filled
    assert order.value == pytest.approx(order.quantity * 99.8)


def test_budget_only_comparison_verifies_baseline_and_never_uses_later_fills():
    event = dict(at=T.isoformat(), signal_at=T.isoformat(), kind="intent", symbol="X.US",
                 portfolio_budget=1500., entry_cash=500., remaining_risk=1500., equity=100000.,
                 budget=400., cap=4)
    row = dict(symbol="X.US", candidate=True, close=100., stop_long=99., target_long=104.)
    reports = [dict(end=T.isoformat(), results=[row])]
    data = dict(log=[event], orders=[])
    result = study.audit(data, reports, rules)
    assert result["plans"]["current"]["count"] == 1
    assert not result["plans"]["strict_proportional_2_0"]["count"]
    event["cap"] = 7
    with pytest.raises(ValueError, match="原始计划股数"):
        study.audit(data, reports, rules)
