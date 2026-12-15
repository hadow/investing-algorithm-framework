"""长桥模拟盘回归。所有交易上下文均为内存替身，绝不连接券商。"""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from tests.test_asm_pro_us import PACKAGE
from tests.test_asm_pro_us_backtest import FIRST, MINUTE, ONE, T, api, plan
from tests.test_asm_pro_us_market import SYMBOL, minute
from tests.test_asm_pro_us_universe import A, B, history

orders = import_module(f"{PACKAGE}.broker_orders")
live = import_module(f"{PACKAGE}.broker_signals")
driver = import_module(f"{PACKAGE}.broker_paper")
try:
    sdk = import_module("longbridge.openapi")
except ImportError:
    sdk = None


def delayed(row, seconds):
    when = row.available_at + timedelta(seconds=seconds)
    return replace(row, available_at=when, bar=replace(row.bar, available_at=when))


class Timing(unittest.TestCase):
    def setUp(self):
        self.engine = api.Enhanced(ONE, history(names=(A, SYMBOL)))
        self.engine.stream.advance(FIRST.open)
        pool = live.Pool(FIRST.date, FIRST.open, (live.Selection(A, 100, 1e9, 0, ""),), (), ())
        self.signals = live.Signals(self.engine, pool, FIRST)
        self.rows = [minute(FIRST.open + i * MINUTE, symbol=s)
                     for s in (A, SYMBOL) for i in range(15)]

    def test_wait_receipts_and_decide_only_when_complete(self):
        last = self.rows.pop()
        self.assertFalse(list(self.signals.advance(self.rows, T)))
        now = T + timedelta(seconds=7)
        end, report, values = next(self.signals.advance([delayed(last, 7)], now))
        self.assertEqual(end, T)
        self.assertEqual(values[SYMBOL]["available_at"], now)
        self.assertEqual(values[A]["paper_at"], now)
        self.assertEqual(report["delayed"], [])
        self.assertFalse(list(self.signals.advance([], now)))

    def test_ten_seconds_is_inclusive_and_later_is_not_replayed(self):
        self.rows[14] = delayed(self.rows[14], 10)
        self.rows[-1] = delayed(self.rows[-1], 11)
        result = list(self.signals.advance(self.rows, T + timedelta(seconds=12)))
        self.assertEqual(len(result), 1)
        _, report, values = result[0]
        self.assertIn(A, values)
        self.assertEqual(report["delayed"], [SYMBOL])
        self.assertIn("spy_missing", values[A]["rejected"])
        self.assertTrue(self.engine.inputs[SYMBOL].dirty)
        self.assertIn(T, self.engine.stream.closed[SYMBOL][15])

    def test_future_rejected(self):
        with self.assertRaises(ValueError):
            list(self.signals.advance(self.rows, T - MINUTE))

    def test_no_higher_or_daily_across_gaps(self):
        engine = api.Enhanced(ONE, history(names=(A, SYMBOL)))
        bars = {}
        for i in range(26):
            start = FIRST.open + i * 15 * MINUTE
            end = start + 15 * MINUTE
            bars[start] = {s: live.Bar(s, start, end, 100, 101, 99, 100, 10, available_at=end)
                           for s in (A, SYMBOL) if s == SYMBOL or i != 3}
        live.prewarm(engine, [FIRST], bars)
        self.assertEqual(len(engine.stream.closed[SYMBOL][240]), 2)
        self.assertEqual(len(engine.stream.closed[A][240]), 1)
        self.assertEqual(len(engine.stream.closed[A][1440]), 0)


@unittest.skipIf(sdk is None, "需要长桥 SDK 枚举")
class Routing(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.book = orders.BrokerBook(ONE, self.folder, FIRST)
        self.now = T + timedelta(seconds=5)
        self.trade = Mock()
        self.client = NS(paper=True, trading_enabled=False, trade=self.trade)
        self.trade.account_balance.return_value = [NS(cash_infos=[NS(currency="USD", available_cash=100000)])]
        self.trade.stock_positions.return_value = NS(channels=[])
        self.trade.today_orders.return_value = []
        self.trade.submit_order.return_value = NS(order_id="own")
        self.router = orders.Router(self.client, self.book, FIRST, lambda: self.now)
        self.client.trading_enabled = True
        self.buy = self.book.reserve(plan(), T, 100000)

    def send(self):
        self.router.send(self.buy, self.now, 100)

    def fill(self, amount, price, status):
        self.trade.order_detail.return_value = NS(
            order_id="own", symbol=A, side=sdk.OrderSide.Buy, status=status,
            quantity=Decimal(self.buy.quantity), executed_quantity=Decimal(amount),
            executed_price=Decimal(str(price)), charge_detail=None, updated_at=self.now,
        )
        self.router.reconcile(self.buy)

    def test_paper_only_switch_and_session_boundaries(self):
        for paper, enabled, now in ((False, True, T), (True, False, T), (True, True, FIRST.close)):
            self.client.paper, self.client.trading_enabled, self.now = paper, enabled, now
            with self.assertRaises(ValueError):
                self.send()
        self.trade.submit_order.assert_not_called()

    def test_post_decision_only_and_no_synthetic_fill(self):
        self.router.send(self.buy, T, 100)
        self.router.send(self.buy, self.now + MINUTE, 100)
        self.trade.submit_order.assert_not_called()
        self.send()
        self.send()
        self.trade.submit_order.assert_called_once()
        kwargs = self.trade.submit_order.call_args.kwargs
        self.assertEqual(kwargs["outside_rth"], sdk.OutsideRTH.RTHOnly)
        self.assertEqual(kwargs["order_type"], sdk.OrderType.LO)
        self.assertFalse(self.book.positions)
        self.assertGreater(self.book.frozen, 0)

    def test_external_position_and_remote_order_are_never_managed(self):
        self.trade.stock_positions.return_value = NS(channels=[NS(positions=[NS(symbol=A, quantity=1)])])
        self.trade.today_orders.return_value = [NS(order_id="other", symbol=B, status=sdk.OrderStatus.New)]
        self.send()
        self.assertEqual(self.router.forbidden, {A, B})
        self.assertFalse(self.book.working)
        self.trade.submit_order.assert_not_called()
        self.trade.cancel_order.assert_not_called()

    def test_cash_and_jump_cap(self):
        self.trade.account_balance.return_value[0].cash_infos[0].available_cash = 310
        self.send()
        self.assertEqual(self.buy.quantity, 3)
        other = self.book.reserve(plan(B), T, 100000)
        self.router.send(other, self.now, 105)
        self.assertEqual(other.status, "cancelled")
        self.trade.submit_order.assert_called_once()

    def test_recover_partial_reconcile_duplicate_and_vwap(self):
        self.send()
        self.fill(3, 100, sdk.OrderStatus.PartialFilled)
        book = orders.BrokerBook(ONE, self.folder, FIRST)
        self.assertEqual(book.positions[A].shares, 3)
        self.client.trading_enabled = False
        self.router = orders.Router(self.client, book, FIRST, lambda: self.now)
        self.client.trading_enabled = True
        self.buy = book.working[A]
        self.fill(3, 100, sdk.OrderStatus.PartialFilled)
        self.fill(6, 99.5, sdk.OrderStatus.PartialFilled)
        self.assertEqual(book.positions[A].shares, 6)
        self.assertEqual(book.positions[A].average, 99.5)
        self.trade.submit_order.assert_called_once()

    def test_pending_cancel_then_late_fill_only_sells_confirmed_holding(self):
        self.send()
        self.fill(5, 100, sdk.OrderStatus.PartialFilled)
        self.book.exit(A, self.now, "stop")
        self.assertIs(self.book.working[A], self.buy)
        self.fill(5, 100, sdk.OrderStatus.PartialFilled)
        self.trade.cancel_order.assert_called_once_with("own")
        self.fill(7, 100, sdk.OrderStatus.PartialWithdrawal)
        sell = self.book.working[A]
        self.assertEqual((sell.quantity, sell.side, sell.reason), (7, "sell", "stop"))
        self.assertEqual(self.book.frozen, 0)
        self.trade.submit_order.assert_called_once()

    def test_ambiguous_response_blocks_resubmit(self):
        self.trade.submit_order.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.send()
        self.send()
        with self.assertRaises(ValueError):
            self.router.reconcile(self.buy)
        self.trade.submit_order.assert_called_once()

    def test_stop_file_blocks_entries_and_rejection_is_terminal(self):
        self.send()
        self.fill(0, 0, sdk.OrderStatus.Rejected)
        self.assertEqual(self.buy.status, "rejected")
        (self.folder / "STOP").touch()
        other = self.book.reserve(plan(B), self.now, 100000)
        self.now += timedelta(seconds=1)
        self.router.send(other, self.now, 100)
        self.trade.submit_order.assert_called_once()
        self.assertFalse(self.book.working)

    def test_full_sale_only_after_owned_buy_and_remote_confirmation(self):
        self.send()
        qty = self.buy.quantity
        self.fill(qty, 100, sdk.OrderStatus.Filled)
        self.now += MINUTE
        self.book.protect(A, self.now, 97, 105)
        sell = self.book.working[A]
        self.assertEqual(sell.reason, "stop")
        self.trade.stock_positions.return_value = NS(channels=[NS(positions=[
            NS(symbol=A, quantity=qty, available_quantity=qty)])])
        self.trade.submit_order.return_value = NS(order_id="exit")
        self.now += timedelta(seconds=2)
        self.router.send(sell, self.now, 97)
        self.assertEqual(self.trade.submit_order.call_args.kwargs["order_type"], sdk.OrderType.MO)
        self.assertIn(A, self.book.positions)
        self.trade.order_detail.return_value = NS(
            order_id="exit", symbol=A, side=sdk.OrderSide.Sell, status=sdk.OrderStatus.Filled,
            quantity=Decimal(qty), executed_quantity=Decimal(qty), executed_price=Decimal("97"),
            charge_detail=None, updated_at=self.now)
        self.router.reconcile(sell)
        self.assertFalse(self.book.positions)
        self.assertIn(A, self.book.sold)
        self.assertLess(self.book.cash, 100000)

    def test_cycle_and_restart_preserve_observation_times(self):
        self.book.cancel(self.buy, T, "fixture")

        def signals():
            engine = api.Enhanced(ONE, history(names=(A, SYMBOL)))
            engine.stream.advance(FIRST.open)
            pool = live.Pool(FIRST.date, FIRST.open, (live.Selection(A, 100, 1e9, 0, ""),), (), ())
            return live.Signals(engine, pool, FIRST)

        stream = signals()
        rows = [delayed(minute(FIRST.open + i * MINUTE, symbol=s), 2)
                for s in (A, SYMBOL) for i in range(15)]
        self.client.drain = lambda: (rows, self.now)
        with patch.object(driver, "now_utc", return_value=self.now):
            driver.cycle(self.router, stream, Mock(), self.folder)
        self.assertEqual(self.book.last_end, T.isoformat())
        restored = signals()
        driver.restore_feed(self.folder, restored, self.book)
        self.assertEqual(restored.ends, stream.ends)
        self.assertEqual(restored.engine.stream.closed[A][15][T].available_at,
                         T + timedelta(seconds=2))
        self.trade.submit_order.assert_not_called()

    def test_paper_lock_during_cancel_does_not_erase_actual_fill(self):
        self.send()
        self.book.locked = True
        self.book.cancel_entries(self.now, "loss_lock")
        self.fill(5, 100, sdk.OrderStatus.PartialWithdrawal)
        self.assertTrue(self.book.locked)
        self.assertEqual(self.book.positions[A].shares, 5)
        self.assertIsNone(self.book.reserve(plan(B), self.now, 100000))
