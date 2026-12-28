"""现金储备研究的时钟、资金隔离和事后机会归因。全程使用合成事件。"""

from importlib import import_module
from types import SimpleNamespace as NS

import pytest

from tests.test_asm_pro_us import ENHANCED, PACKAGE, config
from tests.test_asm_pro_us_backtest import FIRST, HALF, MINUTE, T, ledger, plan


cash = import_module(f"{PACKAGE}.studies.spread.cash_reserve")
base = config.load_config(ENHANCED)
share = cash.profiles(base)["share15"]
STRONG = dict(ready=True, spy=False, qqq=False, joint=False)


def fraction(mode, minutes, session=FIRST, state=STRONG, candidates=1, risk=5):
    decision = cash.Decision(session, session.open + minutes * MINUTE, state)
    return cash.reserve_fraction(mode, decision, candidates, risk, .15)


@pytest.mark.parametrize("session", [FIRST, HALF])
def test_session_clock_and_no_early_release_on_data_loss(session):
    third = (session.close - session.open) // MINUTE // 3
    for mode, expected in (("stage50", [.50, .25, 0]), ("stage70", [.30, .15, 0]),
                           ("hybrid", [.15, .075, 0])):
        assert [fraction(mode, m, session) for m in (third - 1, third, 2 * third)] == expected
    assert fraction("dynamic", 3 * third - 45, session) == .15
    assert fraction("dynamic", 3 * third - 30, session) == 0
    with pytest.raises(ValueError):
        fraction("stage50", 3 * third, session)


def test_dynamic_does_not_infer_strength_from_incomplete_indices():
    assert fraction("dynamic", 15, state=dict(ready=False)) == .30
    assert fraction("dynamic", 30, state=dict(ready=True, joint=False)) == .30
    assert fraction("dynamic", 30, state=dict(STRONG, spy=True)) == .30
    assert fraction("dynamic", 30, candidates=4, risk=2) == .075
    assert fraction("dynamic", 30, candidates=4, risk=0) == 0
    assert fraction("fixed", 360) == .15
    assert fraction("current", 15) == fraction("share15", 15) == 0


def book_for(mode):
    book = cash.ReserveLedger(share)
    book.session(FIRST)
    book.mode = mode
    book.decision = cash.Decision(FIRST, T, STRONG)
    return book


def test_cash_holdback_is_not_a_withdrawal_or_double_counted_on_recheck():
    book = book_for("stage50")
    signals = [plan(f"S{i}.US", stop=99) for i in range(5)]
    orders = [o for _, o in book.reserve_ranked(signals, T, book.equity)]
    assert book.buffer == 50000 and book.cash == book.equity == 100000
    assert [o.quantity for o in orders] == [99] * 5
    state = book.portfolio()
    assert state["entry_cash"] == pytest.approx(50000 - book.frozen)
    assert state["portfolio_budget"] == 1500
    order = orders[0]
    assert book.entry_review(order.levels, order.equity, order=order, quote=100).shares == 99
    book.update(ledger.Report("partial", order.id, T, "fill", 20, 100))
    assert book.portfolio()["entry_cash"] == pytest.approx(state["entry_cash"])
    # 成交费用 0.60 美元已扣减净值，对应的风险总额也会按 1.5% 同步收缩。
    after = book.portfolio()
    assert after["pending_risk"] + after["position_risk"] == pytest.approx(state["pending_risk"])
    assert after["remaining_risk"] == pytest.approx(state["remaining_risk"] - .60 * .015)
    book.cancel(orders[1], T, "test")
    assert book.portfolio()["entry_cash"] == pytest.approx(state["entry_cash"] + 9902.97)
    assert order.quantity == 99


def test_existing_positions_not_sold_to_raise_buffer_and_no_retroactive_order():
    book = book_for("share15")
    signals = [plan(f"S{i}.US", stop=99) for i in range(4)]
    for _, order in list(book.reserve_ranked(signals, T, book.equity)):
        book.update(ledger.Report(order.id, order.id, T, "fill", order.quantity, 100))
    book.mode = "stage50"
    follow = T + 15 * MINUTE
    book.decision = cash.Decision(FIRST, follow, STRONG)
    results = list(book.reserve_ranked([plan("X.US", at=follow)], follow, book.equity))
    assert results[0][1] is None and len(book.positions) == 4 and not book.working
    assert not book.locked and book.equity == pytest.approx(99982)
    late = FIRST.close - 30 * MINUTE
    book.decision = cash.Decision(FIRST, late, STRONG)
    result = list(book.reserve_ranked([plan("Y.US", at=late)], late, book.equity))
    assert result[0][1] and set(book.working) == {"Y.US"}


def test_future_batch_rejected_and_formal_ledger_unchanged():
    book = book_for("dynamic")
    with pytest.raises(ValueError):
        list(book.reserve_ranked([plan(at=T + MINUTE)], T, book.equity))
    assert not book.working
    formal = ledger.Ledger(base)
    formal.session(FIRST)
    assert formal.portfolio()["entry_cash"] == 100000 and base.risk.allocation is None


def test_partial_exits_and_open_positions_are_marked_once():
    orders = {"a": NS(entry_id="a", symbol="A.US", signal_at=T, filled=4,
                      side="buy", value=400, fees=1),
              "b": NS(entry_id="a", filled=2, side="sell", value=220, fees=.5)}
    positions = {"A.US": NS(entry_id="a", signed_shares=2, mark=95)}
    rows = cash.contributions(NS(orders=orders, positions=positions))
    assert rows == [dict(symbol="A.US", shares=4, signal=T.isoformat(), net=8.5)]


def test_opportunity_separates_losses_and_same_symbol_different_times():
    def arm(items):
        return dict(cycles=[dict(symbol=s, signal=t, net=v) for s, t, v in items],
                    net=sum(v for _, _, v in items))

    baseline = arm([("A", 1, 12), ("B", 1, -9), ("C", 1, 3)])
    trial = arm([("A", 2, -1), ("C", 1, 10)])
    assert cash.opportunity(baseline, trial) == dict(
        missed=2, missed_profit=12, avoided_loss=9, missed_net=3,
        added=1, added_net=-1, matched=1, matched_delta=7, net_delta=3)
    with pytest.raises(ValueError):
        cash.opportunity(baseline, dict(trial, net=12))
    with pytest.raises(ValueError):
        cash.opportunity(baseline, arm([("A", 1, 2), ("A", 1, 3)]))


def test_stability_excludes_incomplete_days_and_rejects_single_day_lift():
    def group(net):
        return {str(slip): {name: dict(net=net if name == "dynamic" else 0, max_drawdown=.01,
                                      cycles=[dict(symbol="A", signal=1, net=net if name == "dynamic" else 0)])
                            for name in cash.MODES} for slip in cash.SLIPPAGE}

    days = [dict(results=group(n)) for n in (999, 5, -2)]
    paired = cash.stability(days, [dict(full=v) for v in (False, True, True)])
    scores = paired["0"]["share15"]["dynamic"]
    assert scores["days"] == 2 and scores["net_delta"] == 3 and scores["without_best"] == -2
    report = dict(paired=paired, segments=[group(3)])
    cash.summarize(report)
    assert report["robust_candidates"] == []
