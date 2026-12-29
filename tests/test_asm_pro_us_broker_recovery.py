"""长桥模拟账户恢复。只使用临时目录和内存券商替身。"""

from datetime import timedelta
from decimal import Decimal
from importlib import import_module
from types import SimpleNamespace as NS
from unittest.mock import patch
import json
import unittest

import pytest

from tests.test_asm_pro_us import PACKAGE
from tests.test_asm_pro_us_broker import FIRST, A, ONE, orders, sdk, T
from tests import test_asm_pro_us_broker as broker_tests


recovery = import_module(f"{PACKAGE}.broker.recovery")


def parameters(risk, exit_below, momentum="rsi65"):
    config = recovery.load_config(recovery.DEFAULT_CONFIG)
    values = config.model_dump()
    values["risk"]["risk_per_trade"] = risk
    values["spread"].update(exit_below=exit_below, entry_momentum=momentum)
    return type(config).model_validate(values)


def test_legacy_ledger_rolls_to_new_risk_exit_and_momentum_without_rebinding(tmp_path):
    old = parameters(.003, -4., "original")
    old = old.model_copy(update={"risk": old.risk.model_copy(update={"allocation": None})})
    new = parameters(.004, -6.)
    previous = orders.BrokerBook(old, tmp_path / str(FIRST.date), FIRST)
    previous.save()
    saved = json.loads(previous.path.read_bytes())
    saved.pop("strategy_parameters")
    previous.path.write_text(json.dumps(saved), encoding="utf-8")
    before = previous.path.read_bytes()
    with pytest.raises(recovery.RecoveryError):
        orders.BrokerBook(new, previous.path.parent, FIRST)
    assert recovery.historical_book(new, previous.path.parent, FIRST).config == old
    day = FIRST.date + timedelta(days=1)
    today = broker_tests.SESSIONS[day]
    signals = NS(session=today, engine=NS(stream=NS(closed={}), gates={}))
    client = NS(paper=True, trading_enabled=False)
    with patch.object(recovery, "check_account"), patch.object(recovery, "Router"):
        current = recovery.open_book(client, new, tmp_path / str(day), {FIRST.date: FIRST, day: today},
                                     signals, None, apply=False)
    assert current.config == new and current.carried_from == str(FIRST.date)
    assert not current.path.exists() and previous.path.read_bytes() == before


def test_recorded_parameters_support_rollback_but_never_override_binding(tmp_path):
    old = parameters(.0037, -5.5)
    new = parameters(.003, -4.)
    book = orders.BrokerBook(old, tmp_path, FIRST)
    book.save()
    assert recovery.historical_book(new, tmp_path, FIRST).config == old
    with pytest.raises(recovery.RecoveryError):
        recovery.historical_book(new.model_copy(update={"fee_bps": 7.}), tmp_path, FIRST)
    saved = json.loads(book.path.read_bytes())
    for params in (None, {}, {"risk_per_trade": .0037, "exit_below": -6.},
                   {"risk_per_trade": .03, "exit_below": -5.5}):
        saved["strategy_parameters"] = params
        book.path.write_text(json.dumps(saved), encoding="utf-8")
        with pytest.raises(recovery.RecoveryError):
            recovery.historical_book(new, tmp_path, FIRST)
        with pytest.raises(recovery.RecoveryError):
            orders.BrokerBook(old, tmp_path, FIRST)


def test_formal_allocation_can_read_pre_ranking_book_and_rejects_altered_rule(tmp_path):
    new = recovery.load_config(recovery.DEFAULT_CONFIG)
    values = parameters(.003, -4., "original").legacy_universe().model_dump()
    values["risk"].pop("allocation")
    values["dual_index_pause"] = False
    values["spread"].update(ranking="combined", overnight_limits=None)
    old = type(new).model_validate(values)
    assert old.config_hash().startswith("e4432f2c")
    previous = orders.BrokerBook(old, tmp_path / "previous", FIRST)
    previous.save()
    assert recovery.historical_book(new, previous.path.parent, FIRST).config == old
    current = orders.BrokerBook(new, tmp_path / "current", FIRST)
    current.save()
    saved = json.loads(current.path.read_bytes())
    saved["allocation"]["min_weight"] = .01
    current.path.write_text(json.dumps(saved), encoding="utf-8")
    with pytest.raises(recovery.RecoveryError, match="资金分配规则"):
        orders.BrokerBook(new, current.path.parent, FIRST)


@unittest.skipIf(sdk is None, "需要长桥 SDK 枚举")
class TestReconciliation(unittest.TestCase):
    # 复用现有模拟路由夹具，所有提交、撤单均为 Mock。
    setUp = broker_tests.Routing.setUp
    send = broker_tests.Routing.send
    fill = broker_tests.Routing.fill

    def start_recovery(self, *, partial=False):
        self.send()
        if partial:
            self.fill(5, 99, sdk.OrderStatus.PartialFilled)
        self.client.trading_enabled = False
        qty = self.buy.quantity
        self.trade.order_detail.return_value = NS(
            order_id="own", symbol=A, side=sdk.OrderSide.Buy, status=sdk.OrderStatus.Filled,
            quantity=Decimal(qty), executed_quantity=Decimal(qty), executed_price=Decimal("99.50"),
            charge_detail=None, updated_at=self.now)
        self.trade.stock_positions.return_value = NS(channels=[NS(positions=[NS(symbol=A, quantity=qty)])])
        self.trade.reset_mock()
        return self.book.path.read_bytes()

    def recover(self, apply=False, closed=True):
        book = orders.BrokerBook(ONE, self.folder, FIRST)
        result = recovery.reconcile_book(self.client, book, FIRST, apply=apply, closed=closed)
        self.trade.submit_order.assert_not_called()
        self.trade.cancel_order.assert_not_called()
        return book, result

    def test_preview_commit_backup_and_repeat(self):
        original = self.start_recovery()
        preview, report = self.recover()
        self.assertEqual(self.book.path.read_bytes(), original)
        self.assertFalse(report["applied"])
        self.assertEqual(report["changes"][0]["added"], self.buy.quantity)
        book, report = self.recover(True)
        self.assertEqual((self.folder / report["backup"]).read_bytes(), original)
        self.assertTrue(report["applied"])
        self.assertEqual(book.positions[A].shares, self.buy.quantity)
        self.assertAlmostEqual(book.cash, 100000 - self.buy.quantity * 99.5 - book.fees)
        self.assertEqual(book.frozen, 0)
        saved = book.path.read_bytes()
        again, report = self.recover(True)
        self.assertEqual(saved, again.path.read_bytes())
        self.assertEqual(again.cash, preview.cash)
        self.assertEqual(report["changes"], [])
        self.assertFalse(report["applied"])
        self.trade.order_detail.assert_called_with("own")

    def test_partial_fill_uses_only_new_quantity_and_vwap(self):
        self.start_recovery(partial=True)
        book, report = self.recover(True)
        self.assertEqual(report["changes"][0]["added"], self.buy.quantity - 5)
        self.assertAlmostEqual(book.positions[A].average, 99.5)
        self.assertEqual(sum(e.get("fill_qty", 0) for e in book.log), self.buy.quantity)

    def test_reject_mismatches_and_unknown_marker_without_writing(self):
        original = self.start_recovery()
        detail = self.trade.order_detail.return_value
        for key, value in (("order_id", "other"), ("symbol", "OTHER.US"), ("quantity", 1),
                           ("side", sdk.OrderSide.Sell)):
            with self.subTest(key=key), patch.object(detail, key, value), self.assertRaises(ValueError):
                self.recover(True)
        self.trade.stock_positions.return_value = NS(channels=[])
        with self.assertRaisesRegex(ValueError, "数量不一致"):
            self.recover(True)
        marker = self.router._marker(self.buy)
        marker.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "提交结果未知"):
            self.recover(True)
        self.assertEqual(original, self.book.path.read_bytes())
        self.assertFalse((self.folder / "recovery").exists())

    def test_no_cancellation_even_with_pending_cancel(self):
        self.start_recovery()
        self.book.cancel(self.buy, self.now, "operator_stop")
        self.book.save()
        before = self.book.path.read_bytes()
        detail = self.trade.order_detail.return_value
        detail.executed_quantity = 0
        detail.status = sdk.OrderStatus.New
        self.trade.stock_positions.return_value = NS(channels=[])
        with self.assertRaisesRegex(ValueError, "尚未终结"):
            self.recover(True)
        self.assertEqual(before, self.book.path.read_bytes())
        self.recover(closed=False)

    def test_offline_retry_only_reads_and_does_not_double_book(self):
        self.start_recovery()
        self.trade.order_detail.side_effect = [TimeoutError(), self.trade.order_detail.return_value]
        with patch.object(broker_tests.data.time, "sleep"):
            book, result = self.recover(True)
        self.assertEqual(self.trade.order_detail.call_count, 2)
        self.assertEqual(len(result["changes"]), 1)
        self.assertEqual(book.positions[A].shares, self.buy.quantity)

    def test_live_or_enabled_client_refused(self):
        self.start_recovery()
        for paper, enabled in ((False, False), (True, True)):
            self.client.paper, self.client.trading_enabled = paper, enabled
            with self.assertRaises(ValueError):
                self.recover(True)
        self.trade.order_detail.assert_not_called()

    def rollover_inputs(self):
        next_session = broker_tests.SESSIONS[FIRST.date + timedelta(days=1)]
        sessions = {FIRST.date: FIRST, next_session.date: next_session}
        folder = self.folder / str(next_session.date)
        source = self.folder / str(FIRST.date)
        source.mkdir()
        self.book.path = source / "asm-account.json"
        self.router.book = self.book
        self.start_recovery()
        bars = {FIRST.close: NS(close=104, available_at=FIRST.close)}
        engine = NS(config=ONE, stream=NS(closed={A: {15: bars}}), gates={A: NS(index=250)})
        signals = NS(engine=engine, session=next_session)
        return folder, sessions, signals

    def test_preview_and_atomic_rollover_after_unrecorded_fill(self):
        folder, sessions, signals = self.rollover_inputs()
        paths = (self.client, ONE, folder, sessions, signals, None)
        before = self.book.path.read_bytes()
        self.assertEqual(recovery.retained(folder, signals.session.date), [A])
        preview = recovery.open_book(*paths, apply=False)
        self.assertEqual(preview.positions[A].shares, self.buy.quantity)
        self.assertFalse(preview.path.exists())
        self.assertEqual(self.book.path.read_bytes(), before)
        book = recovery.open_book(*paths, apply=True)
        self.assertTrue(book.path.exists())
        restored = orders.BrokerBook(ONE, self.book.path.parent, FIRST)
        self.assertEqual(restored.positions[A].average, 99.50)
        self.assertEqual(book.cash, restored.cash)
        self.assertEqual(book.fees, restored.fees)
        self.assertEqual(book.reference, book.cash + self.buy.quantity * 104)
        self.assertEqual(book.carried_from, str(FIRST.date))
        self.assertEqual(book.stale, {A})
        self.assertFalse(book.remote or book.working or book.orders)
        before = book.path.read_bytes()
        same_day = recovery.open_book(*paths, apply=True)
        self.assertEqual(before, same_day.path.read_bytes())
        self.assertEqual(same_day.reference, book.reference)
        self.assertEqual(same_day.cooldown[A], 249)
        self.assertEqual(same_day.positions[A].entry_id, self.buy.id)
        self.assertFalse(same_day.locked)
        same_day.mark(signals.session.open, {A: 80})
        self.assertTrue(same_day.locked)
        same_day.protect(A, signals.session.open, 80, 80)
        self.assertEqual(same_day.working[A].reason, "stop")
        self.assertNotEqual(same_day.working[A].id, self.buy.id)
        self.trade.submit_order.assert_not_called()
        self.trade.cancel_order.assert_not_called()

    def test_missing_close_or_unowned_shares_abort_both_books(self):
        folder, sessions, signals = self.rollover_inputs()
        before = self.book.path.read_bytes()
        for shares in (self.buy.quantity + 1, self.buy.quantity):
            self.trade.stock_positions.return_value.channels[0].positions[0].quantity = shares
            if shares == self.buy.quantity:
                signals.engine.stream.closed[A][15].clear()
            with self.assertRaises(recovery.RecoveryError):
                recovery.open_book(self.client, ONE, folder, sessions, signals, None, apply=True)
            self.assertFalse((folder / "asm-account.json").exists())
            self.assertEqual(before, self.book.path.read_bytes())

    def test_protection_profit_state_and_deferred_exit_survive_session(self):
        folder, sessions, signals = self.rollover_inputs()
        prior = orders.BrokerBook(ONE, self.book.path.parent, FIRST)
        recovery.reconcile_book(self.client, prior, FIRST, apply=False, closed=True)
        p = prior.positions[A]
        p.stop, p.tp1_sold, p.first_at = 101, 3, FIRST.close
        p.shares -= 3
        prior.locked = True
        prior.deferred[A] = ["spread_exit", None]
        book = orders.BrokerBook(ONE, folder, signals.session)
        recovery.rollover(prior, book, sessions, signals, {})
        self.assertFalse(book.locked)
        self.assertEqual(book.positions[A].stop, 101)
        self.assertEqual(book.positions[A].tp1_sold, 3)
        self.assertEqual(book.positions[A].first_at, FIRST.close)
        self.assertFalse(book.working)
        router = orders.Router(self.client, book, signals.session)
        router.release_deferred(signals.session.open)
        self.assertEqual(book.working[A].reason, "spread_exit")
        self.assertEqual(book.working[A].quantity, p.shares)
        router.release_deferred(signals.session.open)
        self.assertEqual(len(book.orders), 1)

    def test_reconnect_resubscribes_and_reconciles_before_writes(self):
        self.start_recovery()
        driver = broker_tests.driver
        signals = NS(session=FIRST, engine=NS(config=ONE), pool=NS(symbols=[A]))
        self.client.push_candlestick_mode = "confirmed"
        self.client.close = broker_tests.Mock()
        with patch.object(driver, "paper_client", return_value=self.client), \
                patch.object(driver, "now_utc", return_value=T), \
                patch.object(driver.time, "sleep"), patch.object(driver, "status"), \
                patch.object(driver, "subscribe", side_effect=[TimeoutError(), "quotes"]) as subscribe:
            router, quotes = driver.connect_session(NS(env=None), self.folder, signals, {})
        self.assertEqual(subscribe.call_count, 2)
        self.assertEqual(quotes, "quotes")
        self.assertFalse(router.client.trading_enabled)
        self.assertFalse(router.book.working)
        self.assertEqual(router.book.positions[A].shares, self.buy.quantity)
        self.trade.submit_order.assert_not_called()
        self.trade.cancel_order.assert_not_called()

    def test_sdk_read_failure_reconnects_but_does_not_retry_submission(self):
        self.start_recovery()
        error = type("OpenApiException", (Exception,), {})
        self.trade.order_detail.side_effect = error("sensitive_marker")
        with patch.object(broker_tests.data.time, "sleep"), \
                self.assertRaises(broker_tests.data.BrokerReadError) as failed:
            self.recover(True)
        self.assertEqual(self.trade.order_detail.call_count, 3)
        self.assertTrue(broker_tests.driver.transient(failed.exception))
        self.assertNotIn("sensitive_marker", str(failed.exception))
        self.trade.submit_order.assert_not_called()
        self.trade.cancel_order.assert_not_called()

    def test_retain_delisted_from_pool_only_for_monitoring(self):
        folder, sessions, signals = self.rollover_inputs()
        live = broker_tests.live
        managed = recovery.retained(folder, signals.session.date)
        spec = dict(day=str(signals.session.date), config=ONE.config_hash(),
                    cutoff=FIRST.close.isoformat(), symbols=[broker_tests.B],
                    benchmark=ONE.universe.benchmark, warnings=[], retained=managed)
        folder.mkdir()
        snapshot = folder / "selection.json"
        snapshot.write_text(json.dumps(spec), encoding="utf-8")
        with patch.object(live, "load_bars", return_value=({}, 0)), patch.object(live, "prewarm"):
            warmed = live.build(ONE, sessions, folder, managed=managed)
        self.assertIn(A, warmed.monitor)
        self.assertIn(A, warmed.engine.gates)
        self.assertNotIn(A, warmed.pool.symbols)
        snapshot.write_text(json.dumps(dict(spec, retained=[])), encoding="utf-8")
        with self.assertRaises(live.SelectionError):
            live.build(ONE, sessions, folder, managed=managed)

    def test_external_overlap_and_later_book_block_recovery(self):
        folder, sessions, signals = self.rollover_inputs()
        self.trade.today_orders.return_value = [
            NS(order_id="other", symbol=A, status=sdk.OrderStatus.New)]
        with self.assertRaisesRegex(recovery.RecoveryError, "未核对"):
            recovery.open_book(self.client, ONE, folder, sessions, signals, None, apply=True)
        self.assertFalse((folder / "asm-account.json").exists())
        with self.assertRaisesRegex(recovery.RecoveryError, "禁止回退"):
            recovery.retained(folder, FIRST.date - timedelta(days=1))

    def test_split_and_dividend_receivable_survive_restart(self):
        folder, sessions, signals = self.rollover_inputs()
        prior = orders.BrokerBook(ONE, self.book.path.parent, FIRST)
        recovery.reconcile_book(self.client, prior, FIRST, apply=False, closed=True)
        p = prior.positions[A]
        book = orders.BrokerBook(ONE, folder, signals.session)
        day = signals.session.date
        action = NS(symbol=A, day=day, split_ratio=2.0, cash_dividend=0.25,
                    cash_in_lieu_price=None, pay_date=day + timedelta(days=1))
        recovery.rollover(prior, book, sessions, signals, {day: {A: action}})
        self.assertEqual(book.positions[A].shares, p.shares * 2)
        self.assertEqual(book.positions[A].stop, p.stop / 2 - 0.25)
        self.assertEqual(book.receivable, p.shares * 0.5)
        self.assertEqual(book.equity, book.reference)
        book.save()
        copy = orders.BrokerBook(ONE, folder, signals.session)
        self.assertEqual(copy.receivable, book.receivable)
        self.assertEqual(copy.reference, book.reference)
        copy.apply_action(recovery.ActionEvent(signals.session.open, action))
        self.assertEqual(copy.positions[A].shares, p.shares * 2)
        self.assertEqual(copy.receivable, book.receivable)

    def test_recover_cli_rejects_write_authorization_and_defaults_to_preview(self):
        cli = broker_tests.cli
        with patch.object(recovery, "recover") as callback:
            cli.main(["broker", "recover", "--day", str(FIRST.date)])
            self.assertFalse(callback.call_args.args[0].apply)
            cli.main(["broker", "recover", "--day", str(FIRST.date), "--apply"])
            self.assertTrue(callback.call_args.args[0].apply)
            with broker_tests.redirect_stderr(broker_tests.StringIO()), self.assertRaises(SystemExit):
                cli.main(["broker", "recover", "--day", str(FIRST.date), "--authorize-asm-paper"])
            self.assertEqual(callback.call_count, 2)
