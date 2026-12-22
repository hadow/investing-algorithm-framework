"""只读半仓试入对照的时序、风险和归档一致性。"""

from importlib import import_module
import unittest

from tests.test_asm_pro_us import PACKAGE
from tests.test_asm_pro_us_entry_timing import A, FIRST, MINUTE, T, prefix, profile, signal


probe = import_module(f"{PACKAGE}.studies.entry.probe_execution")
study = import_module(f"{PACKAGE}.studies.entry.probe_study")
EARLY = T - 10 * MINUTE


def opened():
    trial = probe.ProbeTrial(profile, 0)
    trial.book.session(FIRST)
    trial.decide(EARLY, {A: signal(EARLY)}, FIRST, False)
    trial.match({A: prefix(EARLY)})
    return trial


class ProbeTest(unittest.TestCase):
    def test_half_waits_for_close_then_only_remaining_quantity(self):
        trial = opened()
        book = trial.book
        order = book.working[A]
        cap = order.quantity
        self.assertEqual(order.filled, cap // 2)
        self.assertGreater(book.frozen, 0)
        mid = T - 5 * MINUTE
        trial.decide(mid, {A: signal(mid)}, FIRST, False)
        trial.match({A: prefix(mid)})
        self.assertEqual(order.filled, cap // 2)
        trial.decide(T, {A: signal()}, FIRST, True)
        self.assertEqual(order.filled, cap // 2)
        trial.match({A: prefix(T, price=100.2)})
        self.assertGreater(order.filled, cap // 2)
        self.assertLessEqual(order.filled, cap)
        self.assertEqual(len(book.orders), 1)
        self.assertFalse(book.working)
        self.assertEqual(book.frozen, 0)
        p = book.positions[A]
        self.assertEqual(p.shares, order.filled)
        self.assertEqual((p.stop, p.target), (98, 104))
        self.assertLessEqual(p.average * p.shares, order.equity * profile.risk.max_position_weight)
        space = probe.net_space(p.average, p.stop, p.target, profile.fee_bps, quantity=p.shares)
        self.assertLessEqual(space.order_risk, order.equity * profile.risk.risk_per_trade)
        trial.match({A: prefix(T + 5 * MINUTE)})
        self.assertEqual(trial.execution.stats["added"], 1)

    def test_missing_failed_and_cross_bucket_leave_half_protected(self):
        for at, rows in ((T, {}), (T, {A: dict(signal(), candidate=False)}),
                         (T + 15 * MINUTE, {A: signal(T + 15 * MINUTE)})):
            with self.subTest(at=at, rows=rows):
                trial = opened()
                qty = trial.book.positions[A].shares
                trial.decide(at, rows, FIRST, True)
                self.assertFalse(trial.book.working)
                self.assertEqual(trial.book.positions[A].shares, qty)
                trial.match({A: prefix(at, price=97)})
                self.assertFalse(trial.book.occupied)

    def test_confirmation_needs_both_price_reviews(self):
        for target in (103, 110):
            with self.subTest(target=target):
                trial = opened()
                qty = trial.book.positions[A].shares
                trial.decide(T, {A: dict(signal(), target_long=target)}, FIRST, True)
                trial.match({A: prefix(T, price=100.3 if target == 103 else 101)})
                self.assertEqual(trial.book.positions[A].shares, qty)
                self.assertFalse(trial.book.working)

    def test_signal_exit_and_target_cancel_remaining(self):
        trial = opened()
        trial.decide(T, {A: dict(signal(), candidate=False, score_short=80)}, FIRST, True)
        self.assertEqual(trial.book.working[A].reason, "spread_exit")
        trial.match({A: prefix(T)})
        self.assertFalse(trial.book.occupied)
        trial = opened()
        trial.match({A: prefix(T - 5 * MINUTE, price=102)})
        trial.decide(T, {A: dict(signal(), close=102, trail_long=99)}, FIRST, True)
        self.assertFalse(trial.book.working)
        self.assertTrue(trial.book.positions[A].first_at)

    def test_missing_quote_and_risk_lock_cancel_plan(self):
        for locked in (False, True):
            trial = opened()
            trial.decide(T, {A: signal()}, FIRST, True)
            trial.book.locked = locked
            trial.execution.open_minute(T, {A: 100} if locked else {})
            self.assertFalse(trial.book.working)
            self.assertEqual(trial.execution.stats["added"], 0)

    def test_archive_confirmation_only_after_published(self):
        arm = study.EarlyArm(profile, 0, True)
        arm.book.session(FIRST)
        arm.decide(FIRST, EARLY, EARLY + study.GRACE, {A: dict(signal(), end=EARLY.isoformat())})
        arm.observe(EARLY, 0, A, EARLY + study.GRACE, 100)
        self.assertFalse(arm.book.positions)
        arm.observe(EARLY, 0, A, EARLY + MINUTE + study.GRACE, 100)
        qty = arm.book.positions[A].shares
        arm.decide(FIRST, T, T + study.GRACE, {A: dict(signal(), end=T.isoformat())})
        with self.assertRaises(ValueError):
            arm.execution._buy(arm.book.working[A], T, 100)
        arm.minute(T + MINUTE, T + MINUTE + study.GRACE, {A: prefix(T, minutes=1)})
        self.assertGreater(arm.book.positions[A].shares, qty)
        self.assertEqual(arm.execution.stats["added"], 1)
        trade, = study.attribution(arm, {})
        self.assertTrue(trade["added"])
        self.assertAlmostEqual(trade["net"], arm.book.equity - profile.risk.initial_cash_usd)

    def test_prefix_visibility_and_official_parity(self):
        row = dict(signal(), end=T.isoformat())
        archive = dict(pool=[A], batches=[dict(end=T.isoformat(), published_at=T.isoformat(), rows=[row])])
        full = dict(row, formal_end=T.isoformat(), cutoff=T.isoformat(), available_at=T.isoformat(),
                    htf_end=None)
        early = dict(full, end=EARLY.isoformat(), available_at=EARLY.isoformat(),
                     cutoff=EARLY.isoformat(), ready=True, raw_spread=12)
        batches, alerts = study.expanded(archive, [early, full], profile)
        self.assertEqual(len(batches["batches"]), 3)
        self.assertEqual(alerts["raw"]["total"], 0)
        self.assertEqual(alerts["smooth"]["confirmed"], 1)
        for rows in ([dict(early, available_at=T.isoformat()), full], [early, early, full],
                     [early, dict(full, spread=1)], [dict(early, htf_end=T.isoformat()), full]):
            with self.assertRaises(ValueError):
                study.expanded(archive, rows, profile)
