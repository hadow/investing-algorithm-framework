"""正式综合排名、组合预算和旧模拟账本的离线验收。"""

from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from tests.test_asm_pro_us import PACKAGE, ENHANCED, config
from tests.test_asm_pro_us_backtest import FIRST, MINUTE, T, execution, ledger, plan, scanner
from tests.test_asm_pro_us_entry_timing import prefix
from tests.test_asm_pro_us_staged import EntryCase, api
from tests.test_asm_pro_us_universe import A, B


profile = config.load_config(ENHANCED)
recovery = import_module(f"{PACKAGE}.broker.recovery")
universe = import_module(f"{PACKAGE}.strategy.universe")


class AllocationTest(unittest.TestCase):
    def setUp(self):
        self.book = ledger.Ledger(profile)
        self.book.session(FIRST)

    def reserve(self, symbol, stop=98):
        return self.book.reserve(plan(symbol, stop=stop), T, 100000)

    def fill(self, order, quantity, price=100):
        self.book.update(ledger.Report(str(len(self.book.reports)), order.id, T, "fill", quantity, price))

    def test_strict_config_and_previous_hash(self):
        self.assertTrue(profile.combined)
        self.assertIsNone(profile.risk.max_open_positions)
        self.assertEqual(profile.risk.max_portfolio_risk, .015)
        fixed = profile.fixed_baseline()
        previous = fixed.legacy_universe().model_copy(update=dict(
            min_rr=1.3, dual_index_pause=False,
            spread=fixed.spread.model_copy(update={"entry_above": 12.0})))
        self.assertEqual(previous.config_hash()[:8], "4a566ac0")
        self.assertNotEqual(previous.config_hash(), fixed.config_hash())
        self.assertNotEqual(profile.config_hash(), fixed.config_hash())
        for changes in (dict(max_open_positions=5), dict(max_portfolio_risk=None),
                        dict(max_portfolio_risk=.016), dict(max_portfolio_risk=True)):
            with self.assertRaises(ValueError):
                config.Risk.model_validate(dict(profile.risk.model_dump(), **changes))

    def test_cash_cap_seven_plans_and_shrunk_final_lot(self):
        orders = [self.reserve(f"S{i}.US", 99) for i in range(7)]
        self.assertEqual([o.quantity for o in orders], [150] * 6 + [99])
        self.assertEqual(len(self.book.occupied), 7)
        self.assertLessEqual(self.book.frozen, 100000)
        self.assertIsNone(self.reserve("EXTRA.US", 99))
        self.assertEqual(self.book.log[-1]["reason"], "insufficient_cash")
        self.book.cancel(orders[0], T, "test")
        self.assertEqual(self.reserve("NEXT.US", 99).quantity, 150)

    def test_portfolio_limit_includes_all_remaining_orders(self):
        orders = [self.reserve(f"S{i}.US") for i in range(6)]
        self.assertEqual([o.quantity for o in orders], [145] * 5 + [3])
        self.assertIsNone(self.reserve("EXTRA.US"))
        self.assertEqual(self.book.log[-1]["reason"], "portfolio_risk_limit")
        self.assertLessEqual(self.book.snapshot()["pending_risk"], 1500)
        self.assertGreater(self.book.available, 20000)
        before = self.book.portfolio()
        self.fill(orders[0], 80)
        after = self.book.portfolio()
        self.assertAlmostEqual(before["pending_risk"], after["pending_risk"] + after["position_risk"])
        self.book.cancel(orders[0], T, "cancel_remaining")
        self.assertAlmostEqual(self.book.portfolio()["position_risk"], after["position_risk"])

    def test_quote_review_cannot_reuse_another_reservation(self):
        orders = [self.reserve(f"S{i}.US") for i in range(6)]
        last = orders[-1]
        review = self.book.entry_review(last.levels, last.equity, order=last, quote=100.3)
        self.assertEqual(review.shares, 2)
        execution.Execution(self.book).open_minute(T, {last.symbol: 100.3})
        self.assertEqual(last.filled, 2)
        state = self.book.portfolio()
        self.assertLessEqual(state["position_risk"] + state["pending_risk"], 1500)
        order = orders[0]
        review = self.book.entry_review(order.levels, order.equity, order=order, quote=100, cash=250)
        self.assertEqual(review.shares, 2)

    def test_a_pending_exit_does_not_release_risk_and_profit_cannot_offset_other_stops(self):
        a, b = self.reserve(A), self.reserve(B)
        self.fill(a, a.quantity)
        self.fill(b, b.quantity)
        state = self.book.portfolio()
        sell = self.book.exit(A, T, "stop", 12)
        self.assertEqual(self.book.portfolio(), state)
        self.fill(sell, 12)
        self.assertLess(self.book.portfolio()["position_risk"], state["position_risk"])
        self.book.positions[A].stop = 103
        self.assertAlmostEqual(self.book.portfolio()["position_risk"], state["position_risk"] / 2)

    def test_loss_reduces_budget_and_gains_do_not_raise_cap(self):
        self.book.cash = 99000
        self.assertAlmostEqual(self.book.portfolio()["portfolio_budget"], 1485)
        self.book.cash = 110000
        self.assertEqual(self.book.portfolio()["entry_cash"], 100000)
        self.assertEqual(self.book.portfolio()["portfolio_budget"], 1500)
        self.assertEqual(self.reserve(A, 99).quantity, 150)

    def test_old_book_is_read_under_exact_old_binding_only(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            book = recovery.BrokerBook(profile.fixed_baseline(), folder, FIRST)
            book.save()
            saved = book.path.read_bytes()
            with self.assertRaises(recovery.RecoveryError):
                recovery.BrokerBook(profile, folder, FIRST)
            previous = recovery.historical_book(profile, folder, FIRST)
            self.assertEqual(previous.binding, book.binding)
            with self.assertRaises(recovery.RecoveryError):
                recovery.historical_book(profile.model_copy(update={"min_rr": 1.7}), folder, FIRST)
            self.assertEqual(book.path.read_bytes(), saved)

    def test_remote_cancel_and_restart_preserve_unconfirmed_risk(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            book = recovery.BrokerBook(profile, folder, FIRST)
            order = book.reserve(plan(A), T, 100000)
            book.remote[order.id] = {"price": 100}
            book.update(ledger.Report("partial", order.id, T, "fill", 10, 100))
            state = book.portfolio()
            self.assertGreater(state["pending_risk"], 0)
            self.assertGreater(state["position_risk"], 0)
            book.cancel(order, T, "test_cancel")
            self.assertEqual(book.portfolio(), state)
            book.save()
            restored = recovery.BrokerBook(profile, folder, FIRST)
            self.assertEqual(restored.portfolio(), state)
            self.assertEqual(restored.stale, {A})
            restored.update(ledger.Report("cancelled", order.id, T, "cancelled"))
            self.assertEqual(restored.portfolio()["pending_risk"], 0)
            self.assertEqual(restored.portfolio()["position_risk"], state["position_risk"])

    def test_missing_marks_and_daily_lock_override_free_budget(self):
        order = self.reserve(A)
        self.fill(order, order.quantity)
        self.book.mark(T, {})
        self.assertIsNone(self.reserve(B))
        self.assertEqual(self.book.log[-1]["reason"], "stale_mark")
        self.book.mark(T, {A: 80})
        self.assertTrue(self.book.locked)
        self.assertIsNone(self.reserve(B))
        self.assertEqual(self.book.log[-1]["reason"], "loss_lock")


class FormalRankTest(EntryCase):
    profile = profile

    def test_two_official_batches_prioritize_quality_and_keep_both_plans(self):
        names = [A, B]
        selected = tuple(universe.Selection(s, 100, 1e9, 0, "") for s in names)
        pool = universe.Pool(FIRST.date, FIRST.open, selected, (), ())
        closed = {s: {1: {}} for s in names}
        engine = SimpleNamespace(stream=SimpleNamespace(closed=closed))
        gates = {s: api.EntryGate(profile, api.Switches()) for s in names}
        for index in (0, 1):
            end = T + 15 * index * MINUTE
            rows = {}
            for s in names:
                for i in range(15):
                    stamp = end - i * MINUTE
                    price = 98 if s == A and index == 0 else 100
                    closed[s][1][stamp] = prefix(stamp - MINUTE, 1, price, s)
                score = (56 if s == A else 48) if index == 0 else (50 if s == A else 49)
                rows[s] = self.step(index, score, gate=gates[s], symbol=s, close=100,
                                    htf_supertrend=99, rvol=(3 - index if s == A else 1 + index),
                                    available_at=end, higher_count=220, structure_long=20,
                                    participation=50, rr_score_long=20)
            report = scanner.scan_batch(profile, pool, end, rows, engine=engine, session=FIRST)
        self.assertEqual(report["intraday"]["base"], [A, B])
        self.assertEqual(report["intraday"]["mode"], "quality")
        self.assertEqual(report["candidates"], [A, B])
        self.assertEqual(scanner.account_order(report, {A}), [B, A])
        self.assertEqual(scanner.account_order(report, {B}), [A, B])
        self.assertEqual(report["intraday"]["values"][B]["spread_change"], 1)
        self.assertTrue(all(g.candidate for g in gates.values()))
