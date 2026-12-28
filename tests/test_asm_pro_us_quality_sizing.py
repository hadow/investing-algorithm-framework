"""候选质量分配对照，使用合成事件验证排名、复核和事后统计。"""

from datetime import timedelta
from importlib import import_module
from types import SimpleNamespace as NS

import pytest

from tests.test_asm_pro_us import ENHANCED, PACKAGE, config
from tests.test_asm_pro_us_backtest import FIRST, HALF, MINUTE, T, plan


study = import_module(f"{PACKAGE}.studies.spread.quality_sizing")
base = config.load_config(ENHANCED)
share = study.profiles(base)["share15"]


def factors(i):
    return dict(edge=20+i, net_rr=1.5+i, vwap_excess=.1-i*.01, open_excess=.1-i*.01,
                spread_change=i, breakout=int(i > 2), rvol=i+1, volume_change=i)


def test_five_dimensions_percentiles_and_ties():
    points = study.quality({i: factors(i) for i in range(5)})
    assert [p["grade"] for p in points.values()] == ["C", "C", "M", "S", "S"]
    assert points[4]["dimensions"]["price"] == 1
    assert points[0]["dimensions"]["volume"] == 0
    assert study.quality({"X": factors(1)})["X"]["grade"] == "M"
    tied = study.quality({"B": factors(1), "A": factors(1)})
    assert tied["A"] == tied["B"] and tied["A"]["rank"] == .5
    assert study.quality({}) == {}


def test_missing_volume_and_price_neutral_no_reweighting():
    rows = {i: factors(i) for i in range(3)}
    rows[0].update(rvol=float("nan"), volume_change=None, vwap_excess=None, open_excess=None)
    point = study.quality(rows)[0]
    assert point["dimensions"]["price"] == point["dimensions"]["volume"] == .5
    assert point["score"] == pytest.approx(sum(point["dimensions"].values()) / 5)


def test_grade_and_continuous_limits_with_inverted_control():
    points = study.quality({i: factors(i) for i in range(7)})
    assert [study.weight("graded", row) for row in points.values()] == [5, 5, 8, 10, 12, 15, 15]
    for row in points.values():
        assert study.weight("continuous", row) + study.weight("reverse", row) == pytest.approx(20)
    assert study.weight("continuous", points[0]) == 5
    assert study.weight("continuous", points[6]) == 15


@pytest.mark.parametrize("pct", [5, 8, 10, 12, 15])
def test_weight_limits_both_risk_and_market_value(pct):
    tight = study.WeightedLevels(100, 99, 104, pct)
    wide = study.WeightedLevels(100, 96, 110, pct)
    assert tight.review(share, 100000, 100000).shares == pct * 10
    order = wide.review(share, 100000, 100000)
    assert order.space.order_risk <= pct * 20
    assert (order.shares + 1) * order.space.risk > pct * 20
    assert share.risk.max_position_weight == .15 and share.risk.risk_per_trade == .003
    with pytest.raises(ValueError):
        study.WeightedLevels(100, 99, 104, 16).review(share, 100000, 100000)


def test_freeze_before_account_filter_and_quote_never_expands():
    book = study.QualityLedger(share)
    book.session(FIRST)
    book.mode = "graded"
    book.points = {}
    ranking = study.QualityRanking(book)
    rows = {s: dict(candidate=True, symbol=s, end=T, entry_side="long", close=100,
                    rvol=i+1, spread=13+i, rr_long=2+i, htf_supertrend_bullish=True)
            for i, s in enumerate(("A.US", "B.US", "C.US"))}
    reorder = ranking.prepare(FIRST, T, rows, {}, 1, {}, T)
    assert [r["symbol"] for r in reorder([rows["A.US"]])] == ["A.US"]
    assert book.points[T]["A.US"]["grade"] == "C"
    order = list(book.reserve_ranked([plan("A.US", stop=99)], T, 100000))[0][1]
    assert order.quantity == 50
    book.points[T]["A.US"]["grade"] = "S"
    review = book.entry_review(order.levels, order.equity, order=order, quote=99.9)
    assert review.shares == 50 and order.levels.weight_pct == 5


def test_proportional_pool_keeps_shared_caps_and_original_order():
    book = study.QualityLedger(share)
    book.session(FIRST)
    book.mode = "continuous"
    rows = {f"S{i}.US": factors(i) for i in range(12)}
    book.points = {T: study.quality(rows)}
    batch = [plan(s, stop=99) for s in rows]
    orders = [o for _, o in book.reserve_ranked(batch, T, book.equity)]
    assert [o.symbol for o in orders] == list(rows)
    assert orders[0].quantity < orders[-1].quantity
    assert book.frozen <= 100000 and book.portfolio()["pending_risk"] <= 1500


def test_forward_endpoints_cannot_cross_close_or_use_future_revision():
    end = HALF.close - 45 * MINUTE
    first = end + MINUTE
    batch = dict(end=end.isoformat(), published_at=(end + timedelta(seconds=10)).isoformat(),
                 rows={"A": dict(candidate=True)})
    bars = {t: {"A": NS(close=price, end=t, available_at=t)}
            for t, price in [(end, 1), (first, 100), (first + 30 * MINUTE, 102),
                             (first + 60 * MINUTE, 104)]}
    result = study.forward(HALF, [batch], bars)
    assert result[end.isoformat()]["A"] == {"30": pytest.approx(.02)}
    bars[first]["A"].available_at = first + timedelta(seconds=11)
    assert not study.forward(HALF, [batch], bars)[end.isoformat()]["A"]
    with pytest.raises(ValueError):
        study.forward(HALF, [dict(batch, published_at=first.isoformat())], bars)


def test_signal_pairs_and_realized_capital_are_distinct():
    points = {"a": {"X": dict(grade="S"), "Y": dict(grade="C")}, "b": {"Q": dict(grade="S")}}
    labels = {"a": {"X": {"30": .01}, "Y": {"30": -.02}}, "b": {"Q": {"30": -.03}}}
    days = [dict(day="one", results={"0": {"share15": dict(points=points)}})]
    result = study.diagnostics(days, labels)
    assert result["30"]["top_minus_bottom"] == pytest.approx(.03)
    assert result["30"]["paired_batches"] == 1
    assert result["60"]["top_minus_bottom"] is None
    rows = [dict(grade="S", net=20, value=1000), dict(grade="S", net=-10, value=100)]
    grades = study.by_grade(rows)
    assert grades["S"]["weighted"] == pytest.approx(10 / 1100)
    assert grades["S"]["mean"] == pytest.approx(-.04)
    assert grades["C"]["weighted"] is None
