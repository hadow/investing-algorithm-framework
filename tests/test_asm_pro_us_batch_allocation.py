"""现金、总在险预算与整股分配。合成行情，不创建券商连接。"""

from importlib import import_module
from types import SimpleNamespace as NS

import pytest

from tests.test_asm_pro_us import PACKAGE, ENHANCED, FORMAL, config
from tests.test_asm_pro_us_backtest import FIRST, T, MINUTE, bt, execution, ledger, plan


study = import_module(f"{PACKAGE}.studies.spread.allocation")
paper = import_module(f"{PACKAGE}.broker.paper")
recovery = import_module(f"{PACKAGE}.broker.recovery")
base = config.load_config(ENHANCED)
groups = study.profiles(base)


def account(group="share10", lot=1):
    book = ledger.Ledger(groups[group], lot=lot)
    book.session(FIRST)
    return book


def reserve(book, n, stop=99):
    candidates = [plan(f"S{i}.US", stop=stop) for i in range(n)]
    return [order for _, order in book.reserve_ranked(candidates, T, book.equity)]


def test_legacy_and_opt_in_plans_with_same_cash():
    previous = account("current")
    assert [o.quantity for o in reserve(previous, 7)] == [150] * 6 + [99]
    book = account("share15")
    orders = reserve(book, 7)
    assert [o.quantity for o in orders] == [142] * 7
    assert book.frozen <= book.equity and book.snapshot()["pending_risk"] <= 1500
    first = next(e for e in book.log if e["kind"] == "intent")
    assert first["allocation"] == dict(target=150, minimum=20, shares=142)
    assert not any("allocation" in e for e in previous.log)


def test_risk_binding_independent_of_spare_cash_and_recheck():
    book = account("share15")
    orders = reserve(book, 6, 98)
    assert [o.quantity for o in orders] == [121] * 6
    assert book.available > 25000 and 0 <= book.portfolio()["remaining_risk"] < 6
    book.cancel(orders[0], T, "test")
    order = orders[1]
    assert book.entry_review(order.levels, order.equity, order=order, quote=99.8).shares == 121
    book.update(ledger.Report("partial", order.id, T, "fill", 10, 100))
    assert book.portfolio()["position_risk"] + book.portfolio()["pending_risk"] <= 1500
    assert orders[2].quantity == 121


def test_respects_frozen_cash_and_ranked_prefix_no_top_up():
    book = account("share15")
    for i in range(6):
        book.reserve(plan(f"H{i}.US", stop=99), T, book.equity)
    orders = reserve(book, 5)
    assert [o.quantity if o else None for o in orders] == [24, 24, 24, 24, None]
    assert book.log[-1]["reason"] == "allocation_minimum"
    assert book.frozen <= 100000
    book.cancel(orders[1], T, "test")
    assert orders[0].quantity == 24


def test_too_expensive_for_remaining_cash_does_not_block_next():
    book = account("share15")
    for i in range(6):
        book.reserve(plan(f"H{i}.US", stop=99), T, book.equity)
    book.reserve(plan("LAST.US", entry=7000, stop=6950, target=7200), T, book.equity)
    high = plan("HIGH.US", entry=3200, stop=3180, target=3250)
    low = plan("LOW.US", stop=99)
    results = list(book.reserve_ranked([high, low], T, book.equity))
    assert results[0][1] is None and results[1][1].quantity == 29


def test_single_candidate_cannot_bypass_allocation():
    book = account()
    assert book.reserve(plan(stop=99), T, book.equity).quantity == 100


@pytest.mark.parametrize("rate,expected", [(.003, 14), (.004, 19)])
def test_small_natural_demand_is_never_rounded_up(rate, expected):
    profile = groups["share10"]
    book = ledger.Ledger(profile.model_copy(update={
        "risk": profile.risk.model_copy(update={"risk_per_trade": rate})}))
    book.session(FIRST)
    wide = plan("WIDE.US", entry=100, stop=80, target=140)
    order = list(book.reserve_ranked([wide], T, book.equity))[0][1]
    assert order.quantity == expected and order.risk <= rate * 100000
    assert next(e for e in book.log if e["kind"] == "intent")["allocation"]["minimum"] == expected


def test_lots_and_fees_remain_within_frozen_limits():
    book = account("share15", lot=10)
    book.order_fee = lambda side, price, shares: 5.0
    orders = reserve(book, 9)
    assert all(o and o.quantity % 10 == 0 for o in orders)
    assert book.frozen <= 100000 and book.portfolio()["pending_risk"] <= 1500


def test_low_broker_cash_does_not_create_dust_or_force_partial_top_up():
    book = account()
    order = reserve(book, 1)[0]
    review = book.entry_review(order.levels, order.equity, order=order, quote=100, cash=350)
    assert (review.shares, review.reason) == (0, "allocation_minimum")
    book.update(ledger.Report("partial", order.id, T, "fill", 2, 100))
    assert book.entry_review(order.levels, order.equity, order=order, quote=100, cash=350).shares == 3


def test_no_future_or_mixed_batches_or_duplicate_symbols():
    book = account()
    for batch in ([plan(at=T + MINUTE)], [plan(), plan("B.US", at=T - MINUTE)], [plan(), plan()]):
        with pytest.raises(ValueError):
            list(book.reserve_ranked(batch, T, 100000))
        assert not book.working


def test_locked_stale_and_occupied_are_not_new_demand():
    book = account("share15")
    first = book.reserve(plan("S0.US", stop=99), T, book.equity)
    orders = reserve(book, 7)
    assert not orders[0] and [o.quantity for o in orders[1:]] == [141] * 6
    assert book.working["S0.US"] is first
    for key, value in (("locked", True), ("stale", {"A.US"})):
        book = account()
        setattr(book, key, value)
        assert reserve(book, 1) == [None]


def test_config_validation_and_legacy_binding(tmp_path):
    assert base.risk.allocation is None
    assert base.config_hash() != groups["share10"].config_hash()
    assert base.fixed_baseline().config_hash() == groups["share10"].fixed_baseline().config_hash()
    for changes in (dict(min_weight=.11), dict(method="random"), dict(target_weight=.16),
                    dict(min_weight=-.01), dict(min_weight=True)):
        values = groups["share10"].model_dump()
        values["risk"]["allocation"].update(changes)
        with pytest.raises(ValueError):
            config.Config.model_validate(values)
    for old, new in ((base, groups["share10"]), (groups["share15"], base)):
        path = tmp_path / old.config_hash()
        old_book = recovery.BrokerBook(old, path, FIRST)
        old_book.save()
        assert recovery.historical_book(new, path, FIRST).binding == old_book.binding
        with pytest.raises(recovery.RecoveryError):
            recovery.BrokerBook(new, path, FIRST)


@pytest.mark.parametrize("profile,minimum", [(groups["share10"], 20), (config.load_config(FORMAL), 25)])
def test_paper_and_backtest_have_identical_caps_and_cooldowns(tmp_path, profile, minimum):
    names = [f"S{i}.US" for i in range(11)]
    orders = []
    for live in (False, True):
        intents = []
        engine = NS(gates={s: NS(candidate=plan(s, stop=99), record_intent=intents.append, index=6)
                           for s in names})
        report = dict(candidates=names, sold=[], blocked="", equity=100000)
        if live:
            book = recovery.BrokerBook(profile, tmp_path, FIRST)
            router = NS(book=book, session=FIRST, execution=execution.Execution(book), forbidden=set())
            paper.reserve_batch(router, NS(engine=engine), T, report, {}, T)
            book = recovery.BrokerBook(profile, tmp_path, FIRST)
            assert set(book.cooldown) == set(names)
            assert all(o.minimum_shares == minimum for o in book.working.values())
        else:
            sim = bt.Simulation(profile)
            sim.sessions[FIRST.date] = FIRST
            book = sim.book
            book.session(FIRST)
            sim.release(T, T, report, engine)
        assert len(intents) == 11
        orders.append([book.working[s].quantity for s in names])
    assert orders == [[90] * 11] * 2


def test_historical_intents_exclude_old_schema():
    events = [dict(kind="intent"), dict(kind="intent", equity=100000, cap=1, entry=30,
              planned_cash=30.01, entry_cash=45, planned_risk=1, remaining_risk=600)]
    assert study.audit_intents(events) == dict(intents=1, small=1, cash_bound=1, risk_bound=0,
                                              rejected={})


def test_paper_attribution_includes_partial_sale_fees_and_ending_mark():
    order = dict(id="first", reason="entry", side="buy", symbol="A.US",
                 value=300, filled=3, fees=.1)
    books = [dict(log=[dict(kind="intent", remaining_risk=500)],
                  orders=[order, dict(order, id="unknown")], positions={}),
             dict(log=[dict(kind="fill", entry_id="first", side="sell",
                            fill_qty=2, price=110, fee=.2)], orders=[],
                  positions={"A.US": dict(entry_id="first", shares=1, mark=90)})]
    result = study.paper_fills(books, 2000)
    assert result["unmatched"] == 1
    assert len(result["small"]) == 1 and result["small"][0]["net"] == pytest.approx(9.7)


def test_paired_checks_exclude_incomplete_days_and_best_day():
    rows = [dict(results={"0": {"current": dict(net=0, max_drawdown=.02),
                               "trial": dict(net=n, max_drawdown=.01)}})
            for n in (12, 99, -2)]
    coverage = [dict(full=ok) for ok in (True, False, True)]
    result = study.paired(rows, coverage)["0"]["trial"]
    assert result == dict(days=2, higher_net=1, lower_drawdown=2, net_delta=10, without_best=-2)
