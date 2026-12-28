"""增强版美股双向交易。只使用合成行情、临时账本和内存长桥替身。"""

from datetime import timedelta
from hashlib import sha256
import json
from decimal import Decimal
from importlib import import_module
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from tests.test_asm_pro_us import ENHANCED, PACKAGE, config
from tests.test_asm_pro_us_backtest import (
    A, B, FIRST, HALF, MINUTE, NORMAL, T, actions, api, candle, execution, ledger, plan,
)
from tests.test_asm_pro_us_broker import orders, sdk
from tests.test_asm_pro_us_staged import EntryCase
from tests import test_asm_pro_us_paper as local


recovery = import_module(f"{PACKAGE}.broker.recovery")
ranking = import_module(f"{PACKAGE}.strategy.intraday_rank")
score = import_module(f"{PACKAGE}.analysis.score")
watch = import_module(f"{PACKAGE}.analysis.watch")
base = config.load_config(ENHANCED)
both = config.Config.model_validate(base.model_dump() | {"allow_short": True})


def short(symbol=A, at=T):
    return api.Candidate(symbol, at, api.Levels(100, 102, 96, direction=-1))


def opened(**kwargs):
    book = ledger.Ledger(both)
    book.session(FIRST)
    order = book.reserve(short(), T, book.equity)
    sim = execution.Execution(book, **kwargs)
    sim.open_minute(T, {A: 100})
    return book, sim, order


def test_opt_in_strict_and_legacy_binding():
    assert not base.allow_short
    legacy = base.model_dump(exclude={"allow_short"}, exclude_none=True)
    if base.spy_trend_filter:
        legacy.pop("spy_trend_filter")
    canonical = json.dumps(legacy, sort_keys=True, separators=(",", ":"))
    assert base.config_hash() == sha256(canonical.encode()).hexdigest()
    assert both.config_hash() != base.config_hash()
    assert not config.Config.model_validate(base.model_dump(exclude={"allow_short"})).allow_short
    for change in (dict(allow_short="false"), dict(allow_short=1), dict(spread=None)):
        with pytest.raises(ValidationError):
            config.Config.model_validate(both.model_dump() | change)
    book = ledger.Ledger(base)
    assert not book.reserve(short(), T, book.equity)
    assert book.log[-1]["reason"] == "short_disabled"


class TestShortSignals(EntryCase):
    profile = both

    def signal(self, index, spread, **kw):
        args = dict(rr_short=1.5, target_short=96, net_short={"reason": ""}, rr_long=0)
        return self.step(index, 30 + spread, **(args | kw))

    def test_thresholds_rr_benchmark_and_intent_cooldown(self):
        for index, spread in enumerate((-4.1, -12, -11)):
            result = self.signal(index, spread)
            assert result["spread_exit"] and not result["candidate"]
        assert not self.signal(3, -17, rr_short=1.2999)["candidate"]
        assert not self.signal(4, -17, spy=False)["candidate"]
        assert not self.signal(5, -17, held=True)["candidate"]
        assert not self.signal(6, -17, net_short={"reason": "no_target"})["candidate"]
        good = self.signal(7, -12.01, rr_short=1.3)
        assert good["candidate"] and good["signal_short"]
        assert self.gate.candidate.levels == short().levels
        self.gate.record_intent(self.gate.candidate)
        assert not self.signal(8, -17)["candidate"]
        assert not self.step(9, 50)["candidate"]
        assert self.signal(10, 4)["short_exit"] is False
        assert self.signal(11, 4.01)["short_exit"]
        self.step(12, 50)
        assert self.step(13, 50)["candidate"]
        assert self.gate.candidate.levels.direction == 1

    def test_watch_separates_short_entry_from_long_exit(self):
        prior, current = self.signal(0, -8), self.signal(1, -18)
        report = dict(latest=True, technical_candidate=True)
        assert watch.changes([prior, current], report) == ["short_entry", "short_opportunity"]
        assert not watch.changes([current, self.signal(2, -19)], report)

    def test_score_uses_short_support_and_rr_floor(self):
        current = self.signal(0, -18)
        current.update(pivot_target_long=None, pivot_target_short={"price": 95.9},
                       net_short={"rr": 1.94}, higher_count=220, rvol=1.2,
                       structure_short=55, structure_long=20, participation=60,
                       rr_score_short=60, rr_score_long=0, htf_score_long=35, htf_score_short=65)
        report = score.describe(both, A, current, None, {}, T, T, None)
        assert report["entry_side"] == "short" and report["technical_candidate"]
        assert report["levels"]["rr_floor"] < 100 and report["levels"]["rr_ceiling"] is None
        assert report["levels"]["target"] == 96 and report["levels"]["first"] == 98
        assert report["spread_exit"] and not report["short_exit"]


def test_bearish_benchmark_is_required_only_when_filter_is_on():
    row = dict(symbol=A, start=T, end=T + MINUTE, htf_end=T)
    benchmark = dict(symbol="SPY.US", available_at=T, htf_available_at=T, htf_end=T,
                     end=row["end"], higher_count=200, htf_aligned_long=True, htf_aligned_short=False)
    assert api.benchmark_check(row, benchmark, side="short") == "spy_not_bearish"
    assert not api.benchmark_check(row, benchmark, side="short", require_bullish=False)
    benchmark["htf_aligned_short"] = True
    assert not api.benchmark_check(row, benchmark, side="short")


def test_combined_ranking_mirrors_short_breakdown_and_avoids_chasing():
    common = dict(candidate=True, rr_long=3, rr_short=2, htf_supertrend_bullish=False, rvol=2)
    rows = [dict(common, symbol=A, spread=15), dict(common, symbol=B, entry_side="short", spread=-16)]
    assert ranking.rank_candidates(rows, by_spread=True)[0]["symbol"] == B
    factors = ranking.features(dict(rows[1], close=98), dict(close=100, rvol=1, spread=-13),
                               dict(high=102, low=99, vwap=100, opening=100))
    assert factors["breakout"] == 1 and factors["spread_change"] == 3
    assert factors["vwap_excess"] == pytest.approx(.02)


def test_net_floor_and_side_specific_fee_and_gap():
    level = short().levels
    floor = score.rr_floor(both, level.stop, level.target)
    assert level.review(both, 100000, 100000, quote=floor).shares
    assert not level.review(both, 100000, 100000, quote=floor - .01).shares
    assert not level.review(both, 100000, 100000, quote=102).shares
    fee = lambda side, price, qty: 2 if side == "sell" else 3
    review = level.review(both, 100000, 100000, order_fee=fee)
    assert review.space.entry_cost == review.shares * 100 + 2
    assert review.space.order_risk == review.shares * 2 + 5


def test_short_proceeds_are_locked_and_long_shares_same_risk_budget():
    book, sim, order = opened()
    qty = order.quantity
    assert order.side == "sell" and order.opening
    assert book.snapshot()["positions"] == {A: -qty}
    assert book.cash == pytest.approx(100000 + qty * 100 - book.fees)
    assert book.equity == pytest.approx(100000 - book.fees)
    assert book.available == pytest.approx(100000 - qty * 100 - book.fees)
    assert book.portfolio()["position_risk"] == pytest.approx(qty * (2 + .0003 * 202))
    assert book.reserve(plan(B), T, book.equity).side == "buy"
    assert book.portfolio()["pending_risk"] > 0
    book.mark(T, {A: 97})
    assert book.snapshot()["unrealized"] == 3 * qty
    assert book.equity == pytest.approx(100000 + 3 * qty - book.fees)
    book.mark(T, {A: 112})
    assert book.locked and not book.working
    cover = book.exit(A, T, "stop")
    assert cover.side == "buy" and not cover.opening
    sim.open_minute(T + MINUTE, {A: 112})
    assert not book.positions and book.realized == -12 * qty
    assert book.cash == pytest.approx(100000 + book.realized - book.fees)


def test_short_stop_first_gap_slippage_and_no_reverse():
    book, sim, order = opened(slippage_bps=10)
    assert book.positions[A].average == pytest.approx(99.9)
    sim.open_minute(T + MINUTE, {A: 104})
    assert not book.positions
    assert list(book.orders.values())[-1].value == pytest.approx(order.filled * 104 * 1.001)
    assert A in sim.sold
    book, sim, order = opened()
    sim.close_minute(T + MINUTE, {A: candle(T, 100, 95, 104, 99)})
    assert book.realized == -2 * order.filled
    assert not book.positions


def test_short_tp_and_trailing_are_mirrored():
    book, sim, order = opened()
    sim.close_minute(T + MINUTE, {A: candle(T, 100, 95, 101, 97)})
    p = book.positions[A]
    assert p.tp1_sold == p.tp2_sold == order.quantity // 3
    assert book.realized == 6 * p.tp1_sold
    sim.signal_close(T + STEP, {A: dict(score_long=20, score_short=50, trail_short=99, close=97)}, FIRST)
    assert p.stop == 99
    sim.open_minute(T + STEP, {A: 99})
    assert not book.positions


STEP = 15 * MINUTE


def test_partial_short_cancel_and_cover_exit_does_not_expire():
    book = ledger.Ledger(both)
    order = book.reserve(short(), T, book.equity)
    sim = execution.Execution(book, timeout_minutes=1)
    book.update(ledger.Report("partial", order.id, T, "fill", 7, 100))
    sim.signal_close(T + STEP, {A: dict(score_long=55, score_short=50, close=100)}, FIRST)
    cover = book.working[A]
    assert order.status == "cancelled" and not cover.opening and cover.quantity == 7
    sim.expire_entries(T + 2 * STEP)
    assert book.working[A] is cover
    sim.open_minute(T + 2 * STEP, {A: 99})
    assert book.realized == 7


def test_short_split_dividend_obligation_and_settlement():
    book, _, order = opened()
    before = book.equity
    event = actions.ActionEvent(NORMAL.open, actions.CorporateAction(
        A, NORMAL.date, split_ratio=2, cash_dividend=.5, pay_date=HALF.date))
    book.session(NORMAL, [event])
    assert book.receivable == book.dividends == -order.filled
    assert book.equity == pytest.approx(before)
    assert book.positions[A].signed_shares == -2 * order.filled
    book.session(HALF)
    assert book.equity == pytest.approx(before)
    assert book.receivable == 0


@pytest.fixture
def route(tmp_path):
    if sdk is None:
        pytest.skip("需要本地 SDK 枚举")
    book = orders.BrokerBook(both, tmp_path, FIRST)
    trade = Mock()
    trade.account_balance.return_value = [NS(cash_infos=[NS(currency="USD", available_cash=100000)])]
    trade.stock_positions.return_value = NS(channels=[])
    trade.today_orders.return_value = []
    trade.estimate_max_purchase_quantity.return_value = NS(margin_max_qty=Decimal("9"))
    trade.submit_order.return_value = NS(order_id="test-short")
    client = NS(paper=True, trading_enabled=False, trade=trade)
    router = orders.Router(client, book, FIRST, lambda: T + timedelta(seconds=5))
    client.trading_enabled = True
    order = book.reserve(short(), T, book.equity)
    return router, trade, book, order


@pytest.mark.parametrize("capacity", [0, None, "nan", -1, ""])
def test_broker_unknown_or_zero_capacity_fails_closed(route, capacity):
    router, trade, book, order = route
    trade.estimate_max_purchase_quantity.return_value = NS(margin_max_qty=capacity)
    router.send(order, router.clock(), 100)
    assert not book.working and order.status == "cancelled"
    trade.submit_order.assert_not_called()


def test_broker_existing_inventory_or_real_connection_never_short(route):
    router, trade, book, order = route
    router.client.paper = False
    with pytest.raises(ValueError):
        router.send(order, router.clock(), 100)
    router.client.paper = True
    trade.stock_positions.return_value = NS(channels=[NS(positions=[NS(symbol=A, quantity=1)])])
    router.send(order, router.clock(), 100)
    trade.estimate_max_purchase_quantity.assert_not_called()
    trade.submit_order.assert_not_called()


def test_expired_quote_after_capacity_check_cancels_entry(route):
    router, trade, book, order = route
    stamp = router.clock()

    def slow_estimate(**kwargs):
        router.clock = lambda: stamp + MINUTE
        return NS(margin_max_qty=9)

    trade.estimate_max_purchase_quantity.side_effect = slow_estimate
    router.send(order, stamp, 100)
    assert not book.working and order.status == "cancelled"
    assert book.log[-1]["cause"] == "expired_short_quote"
    trade.submit_order.assert_not_called()


def test_broker_partial_short_cancellation_waits_before_cover(route):
    router, trade, book, order = route
    router.send(order, router.clock(), 100)
    trade.order_detail.return_value = NS(
        order_id="test-short", symbol=A, side=sdk.OrderSide.Sell, quantity=Decimal(9),
        executed_quantity=Decimal(3), executed_price=Decimal(100), status=sdk.OrderStatus.PartialFilled,
        charge_detail=None, updated_at=router.clock())
    router.reconcile(order)
    book.protect(A, router.clock(), 99, 104)
    assert book.working[A] is order and book.deferred[A] == ["stop", None]
    assert book.remote[order.id]["cancel"] == "exit_pending"
    trade.order_detail.return_value.executed_quantity = Decimal(5)
    trade.order_detail.return_value.status = sdk.OrderStatus.PartialWithdrawal
    router.reconcile(order)
    assert book.working[A].side == "buy" and book.working[A].quantity == 5
    assert not book.working[A].opening and not book.deferred
    assert trade.submit_order.call_count == 1


def test_paper_short_cap_recovery_and_buy_to_cover(route, tmp_path):
    router, trade, book, order = route
    router.send(order, T, 100)
    trade.submit_order.assert_not_called()
    router.send(order, router.clock(), 100)
    req = trade.submit_order.call_args.kwargs
    assert req["side"] == sdk.OrderSide.Sell and req["submitted_quantity"] == 9
    assert req["order_type"] == sdk.OrderType.LO and not book.positions
    client = router.client
    client.trading_enabled = False
    trade.order_detail.return_value = NS(
        order_id="test-short", symbol=A, side=sdk.OrderSide.Sell, quantity=Decimal(9),
        executed_quantity=Decimal(9), executed_price=Decimal(100), status=sdk.OrderStatus.Filled,
        charge_detail=None, updated_at=router.clock())
    trade.stock_positions.return_value = NS(channels=[NS(positions=[NS(symbol=A, quantity=-9)])])
    copy = recovery.historical_book(base, tmp_path, FIRST)
    report = recovery.reconcile_book(client, copy, FIRST, apply=True, closed=True)
    assert report["positions"] == {A: -9}
    assert not copy.sold and len(copy.entries) == 1
    restored = orders.BrokerBook(both, tmp_path, FIRST)
    recovery.check_account(client, restored)
    assert restored.positions[A].signed_shares == -9
    trade.stock_positions.return_value.channels[0].positions[0].quantity = 9
    with pytest.raises(recovery.RecoveryError):
        recovery.check_account(client, restored)
    trade.stock_positions.return_value.channels[0].positions[0].quantity = -9
    tomorrow = orders.BrokerBook(base, tmp_path / "next", NORMAL)
    bars = {FIRST.close: NS(close=99, available_at=FIRST.close)}
    engine = NS(stream=NS(closed={A: {15: bars}}), gates={A: NS(index=250)})
    recovery.rollover(restored, tomorrow, {FIRST.date: FIRST, NORMAL.date: NORMAL},
                      NS(engine=engine, session=NORMAL), {})
    assert tomorrow.positions[A].signed_shares == -9
    assert tomorrow.cooldown[A] == 249
    tomorrow.mark(NORMAL.open, {A: 103})
    tomorrow.protect(A, NORMAL.open, 95, 103)
    cover = tomorrow.working[A]
    assert cover.side == "buy" and cover.reason == "stop" and not cover.opening
    route2 = orders.Router(client, tomorrow, NORMAL, lambda: NORMAL.open + timedelta(seconds=5))
    client.trading_enabled = True
    trade.submit_order.return_value = NS(order_id="test-cover")
    route2.send(cover, route2.clock(), 103)
    req = trade.submit_order.call_args.kwargs
    assert req["side"] == sdk.OrderSide.Buy and req["submitted_quantity"] == 9
    assert req["order_type"] == sdk.OrderType.MO
    assert trade.estimate_max_purchase_quantity.call_count == 1
    trade.order_detail.return_value = NS(
        order_id="test-cover", symbol=A, side=sdk.OrderSide.Buy, quantity=Decimal(9),
        executed_quantity=Decimal(9), executed_price=Decimal(103), status=sdk.OrderStatus.Filled,
        charge_detail=None, updated_at=route2.clock())
    route2.reconcile(cover)
    assert not tomorrow.positions and tomorrow.realized == -27
    assert A in tomorrow.sold


def test_short_full_pipeline_prefix_restart_and_cover(tmp_path, monkeypatch):
    # 仅注入收盘因子，原始入场门槛、同批排名、账本和撮合全部使用生产实现。
    original = api.Scores.update
    end = HALF.open + STEP

    def factors(self, row):
        original(self, row)
        if row["end"] in (end, end + STEP):
            row.update(htf_end=HALF.open, htf_available_at=HALF.open, higher_count=210,
                       windows_ready=True, rvol=2, rvol_reason="", score_long=30,
                       score_short=55 if row["end"] == end else 20, stop_short=102,
                       target_short=96, net_short={"reason": "", "rr": 1.94}, rr_short=1.94)

    monkeypatch.setattr(api.Scores, "update", factors)
    data = local.history(local.rows(HALF), (A, local.SYMBOL))
    inputs = (both, data, local.fixed(A), HALF.date, HALF.date)
    daily = local.daily_cache([A])
    prefix = local.play.compare(*inputs, daily=daily, through=end)
    assert prefix["matched"] and not prefix["holdings"]
    assert prefix["outstanding"][0]["side"] == "sell"
    assert prefix["outstanding"][0]["levels"]["direction"] == -1
    result = local.play.compare(*inputs, daily=daily)
    assert result["matched"] and result["trace"][:len(prefix["trace"])] == prefix["trace"]
    batch = local.bt.backtest(*inputs, daily=daily)
    assert batch["events"] == result["events"]
    fills = [r for r in batch["events"] if r.get("fill_qty")]
    assert [(r["side"], r["reason"]) for r in fills] == [("sell", "entry"), ("buy", "spread_exit")]
    assert not result["final"]["positions"]
    path = tmp_path / "short.sqlite3"
    for through in (end + timedelta(seconds=1), None, None):
        with local.paper.locked_account(path) as db:
            state = local.paper.synchronize(db, "short", *inputs, daily=daily, through=through)
        if through:
            assert state["final"]["positions"][A] < 0
        else:
            assert state["final"] == result["final"]
    assert state["new_orders"] == state["new_events"] == 0


def test_short_paper_executor_is_opt_in_and_rechecks_position(route):
    router, trade, book, order = route
    book.remote[order.id] = dict(price=100)
    req = router._request(order)
    executor = orders.LongbridgeOrderExecutor(router.client)
    from investing_algorithm_framework.infrastructure.order_executors.longbridge_order_executor import (
        OperationalException,
    )
    with pytest.raises(OperationalException):
        executor.execute_order(router.portfolio, req, None)
    trade.stock_positions.return_value = NS(channels=[NS(positions=[NS(symbol=A, quantity=1)])])
    with pytest.raises(OperationalException):
        router.executor.execute_order(router.portfolio, req, None)
    router.client.paper = False
    with pytest.raises(OperationalException):
        router.executor.execute_order(router.portfolio, req, None)
    trade.submit_order.assert_not_called()
