"""仅用合成的批次和本地账本验证仓位研究。"""

from datetime import timedelta
from importlib import import_module
from types import SimpleNamespace as Row

import pytest

from tests.test_asm_pro_us import PACKAGE
from tests.test_asm_pro_us_opportunity import START, profile, sample


study = import_module(f"{PACKAGE}.studies.sizing.sizing_study")
attr = import_module(f"{PACKAGE}.studies.sizing.sizing_attribution")
Candidate = import_module(f"{PACKAGE}.strategy.enhanced").Candidate


def candidate(symbol, spread, speed, delta, atr):
    return dict(sample(spread, symbol=symbol, atr=atr),
                cycle=dict(speed=speed, opportunity=dict(spread_delta=delta)))


def test_current_technical_batch_only_and_permutation_invariance():
    rows = {"A": candidate("A", 22, 4, 3, 4), "B": candidate("B", 13, -1, -2, 1),
            "C": candidate("C", 10, 8, 8, 8)}
    observed = study.factors(rows)
    assert observed == study.factors(dict(reversed(rows.items())))
    assert observed.keys() == {"A", "B"}
    assert observed["A"]["volatility"] == pytest.approx(.625)
    assert observed["B"]["volatility"] == 1
    assert [study.allocation("quality", v, 100000)[0] for v in observed.values()] == [1, .5]
    assert study.factors({"A": rows["A"]})["A"]["quality"] == .5
    assert not study.factors({"C": rows["C"]})


def test_ties_and_missing_history_stay_neutral():
    rows = {s: candidate(s, 16, v, 0, 2) for s, v in zip("ABC", (None, -2, 3))}
    result = study.factors(rows)
    assert result["A"]["quality"] == .5
    assert sum(v["quality"] for v in result.values()) == pytest.approx(1.5)
    rows["B"]["atr"] = 0
    with pytest.raises(ValueError, match="波动率"):
        study.factors(rows)


@pytest.mark.parametrize("hours", [3.5, 6.5])
def test_actual_session_thirds_and_exclusive_close(hours):
    part = timedelta(hours=hours) / 3
    session = Row(open=START, close=START + 3 * part)
    assert [study.stage(session, START + i * part) for i in range(3)] == [.5, .75, 1]
    with pytest.raises(ValueError):
        study.stage(session, session.close)


def test_risk_is_frozen_at_reservation_and_rechecked_on_new_quote():
    book = study.make_trials(profile, 0)["quality"].book
    book.batch = {"A": {"quality": 0}}
    order = book.reserve(Candidate("A", START, study.Levels(100, 97, 107)), START, book.equity)
    assert order.risk <= 150 and order.quantity > 0
    book.batch["A"]["quality"] = 1
    assert order.levels.scale == .5
    def review(price):
        return book.entry_review(order.levels, book.equity, order=order, quote=price)
    assert review(99).shares == order.quantity
    assert 0 < review(100.5).shares < order.quantity
    assert review(100.5).space.order_risk <= 150
    assert not review(106).shares


def test_cash_ceiling_and_staged_budget_include_pending():
    levels = study.Levels(100, 99, 104)
    book = study.make_trials(profile, 0)["equal_cash"].book
    book.batch = {"A": {}}
    order = book.reserve(Candidate("A", START, levels), START, book.equity)
    assert 9900 <= order.cash <= 10000
    assert book.entry_review(order.levels, book.equity, order=order,
                             quote=100.5).space.entry_cost <= 10000
    book.release = .5
    assert book.portfolio()["remaining_risk"] == pytest.approx(750 - order.risk)
    book.release = 1
    assert book.portfolio()["remaining_risk"] == pytest.approx(1500 - order.risk)
    assert book.portfolio(order)["remaining_risk"] == 1500


def test_partial_fills_reentry_and_marked_shares_reconcile():
    def fill(key, side, quantity, price):
        return dict(entry_id=key, symbol="A", side=side, fill_qty=quantity,
                    price=price, fee=1, signal_at=START.isoformat(), at=START.isoformat())

    book = Row(config=profile, equity=100013, positions={"A": Row(entry_id="two", shares=2, mark=104)},
               log=[fill("one", "buy", 2, 100), fill("one", "buy", 1, 101),
                    fill("one", "sell", 3, 103), fill("two", "buy", 3, 100),
                    fill("two", "sell", 1, 102)])
    episodes = {(START, "A"): "episode"}
    trades = attr.trades(book, episodes)
    assert trades["episode#1"]["closed"] and trades["episode#1"]["net"] == 5
    assert not trades["episode#2"]["closed"] and trades["episode#2"]["net"] == 8
    book.equity += 1
    with pytest.raises(ValueError, match="权益"):
        attr.trades(book, episodes)
    book.positions["A"].shares = 1
    with pytest.raises(ValueError, match="股数"):
        attr.trades(book, episodes)


def test_decomposition_separates_price_size_selection_and_open_trades():
    a = dict(symbol="A", qty=10, cost=1000, value=1050, fees=2, net=48, opened="11", closed=True)
    b = dict(symbol="A", qty=5, cost=490, value=530, fees=2, net=38, opened="10", closed=False)
    result = attr.attribute({"a": a, "old": dict(a, symbol="B")},
                            {"a": b, "new": dict(b, symbol="C")})
    parts = result["total"]
    assert parts["entry"] == 10 and parts["exit_mark"] == 5
    assert parts["fees"] == -1 and parts["size"] == -24
    assert parts["added_net"] == 38 and parts["dropped_net"] == -48
    assert parts["delta"] == -20 and parts["changed"] == 1
    assert result["closed"]["delta"] == -96 and result["closure_changed"] == ["a"]
    assert result["excluding_best"] == -58
    assert attr.attribute({}, {})["total"]["delta"] == 0
