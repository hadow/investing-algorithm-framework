"""趋势阶段只读研究的阈值、缺口、归档和前视偏差回归。"""

from dataclasses import replace
from importlib import import_module
import unittest

from tests.test_asm_pro_us import PACKAGE
from tests.test_asm_pro_us_entry_timing import A, FIRST, MINUTE, T, prefix, profile, signal


phase = import_module(f"{PACKAGE}.studies.ranking.trend_phase")
study = import_module(f"{PACKAGE}.studies.ranking.phase_study")
SPAN = phase.SPAN


def row(end=T, **values):
    result = dict(signal(end), ema21=97, atr=2, room=3.9)
    result.update(values)
    return result


def advance(state, i, **values):
    end = T + i * SPAN
    return state.apply(end, {A: row(end, **values)})[A]


def quotes():
    return {T + i * MINUTE: {A: prefix(T + (i - 1) * MINUTE, minutes=1)}
            for i in range(1, 61)}


class PhaseTest(unittest.TestCase):
    def test_opening_gap_and_missing_protection_coverage(self):
        move = study.opening_move(100, 110, 108)
        self.assertAlmostEqual(move["gap"], 0.1)
        self.assertAlmostEqual(move["intraday"], -2 / 110)
        self.assertAlmostEqual(move["total"], 0.08)
        self.assertIsNone(study.opening_move(100, None, 108))
        arm = study.PoolArm(profile, 0, "close")
        arm.book.session(FIRST)
        arm.decide(FIRST, T, T, {A: row()})
        arm.observe(T, 0, A, T + MINUTE, 100)
        arm.minute(T + 2 * MINUTE, T + 2 * MINUTE, {})
        self.assertEqual(arm.missing[arm.book.positions[A].entry_id], 1)

    def test_exact_thresholds_and_first_cross(self):
        state = phase.Phase(profile, "late")
        advance(state, 0, candidate=False, spread=profile.spread.entry_above)
        self.assertTrue(advance(state, 1)["candidate"])
        sample = state.candidates[A, T + SPAN]
        self.assertTrue(sample["start"])
        self.assertEqual(sample["distance"], 1.5)
        self.assertFalse(sample["extended"])
        self.assertIsNone(sample["depleted"])
        advance(state, 2, ema21=96)
        second = state.candidates[A, T + 2 * SPAN]
        self.assertFalse(second["fading"])
        self.assertFalse(second["late"])
        self.assertFalse(second["first"])

    def test_depletion_requires_four_adjacent_previous_closes(self):
        state = phase.Phase(profile, "late")
        for i in range(4):
            advance(state, i, candidate=False, close=96)
        self.assertTrue(advance(state, 4, room=4, ema21=96)["candidate"])
        self.assertFalse(advance(state, 5, ema21=96)["candidate"])
        self.assertTrue(state.candidates[A, T + 5 * SPAN]["depleted"])
        self.assertTrue(advance(state, 7, ema21=96, spread=13)["candidate"])
        sample = state.candidates[A, T + 7 * SPAN]
        self.assertTrue(sample["first"])
        self.assertIsNone(sample["advance"])
        self.assertIsNone(sample["delta"])

    def test_overnight_reset_and_duplicate_clock(self):
        state = phase.Phase(profile, "fading")
        advance(state, 0, spread=36)
        self.assertTrue(advance(state, 96)["candidate"])
        with self.assertRaises(ValueError):
            advance(state, 96)
        with self.assertRaises(ValueError):
            state.apply(T, {A: row(T + SPAN)})

    def test_only_new_entries_are_filtered_and_future_cannot_relabel(self):
        state = phase.Phase(profile, "late")
        advance(state, 0, spread=19, candidate=False)
        at = T + SPAN
        raw = row(at, ema21=96)
        filtered = state.apply(at, {A: raw})
        self.assertEqual(filtered[A], dict(raw, candidate=False))
        self.assertTrue(raw["candidate"])
        frozen = state.candidates[A, at].copy()
        self.assertFalse(advance(state, 2, ema21=96, spread=13)["candidate"])
        self.assertEqual(frozen, state.candidates[A, at])
        self.assertFalse(state.candidates[A, at + SPAN]["first"])

    def test_history_matches_archive_factors(self):
        archive = row()
        old = row(atr_safe=2, net_long={"room": 3.9})
        del old["room"], old["atr"]
        archive["end"] = T.isoformat()
        states = [phase.Phase(profile, "extended") for _ in range(2)]
        for state, record in zip(states, [archive, old]):
            state.apply(T, {A: record})
        self.assertEqual(states[0].candidates, states[1].candidates)

    def test_late_group_preserves_risk_exit(self):
        arm = study.PoolArm(profile, 0, "late")
        arm.book.session(FIRST)
        arm.decide(FIRST, T, T, {A: row(spread=20)})
        arm.observe(T, 0, A, T + MINUTE, 100)
        self.assertIn(A, arm.book.positions)
        end = T + SPAN
        arm.decide(FIRST, end, end, {A: row(end, candidate=False, score_short=80)})
        self.assertEqual(arm.book.working[A].reason, "spread_exit")

    def test_proxy_high_low_excluded_and_fees_charged(self):
        state = phase.Phase(profile, "close")
        advance(state, 0)
        advance(state, 1)
        bars = quotes()
        first = bars[T + MINUTE]
        first[A] = replace(first[A], high=300, low=1)
        report = phase.labels(profile, state.candidates, bars, "minute")
        self.assertEqual(report["first"], {"observed": 1})
        event = report["events"][0]
        self.assertAlmostEqual(event["mfe_bps"], 10)
        self.assertAlmostEqual(event["mae_bps"], -10)
        self.assertAlmostEqual(event["net_bps"], -6 / 1.0003)

    def test_missing_depth_never_uses_minute_and_rr_is_rechecked(self):
        state = phase.Phase(profile, "close")
        advance(state, 0)
        bars = quotes()
        for price, status in ((None, "missing_quote"), (103, "quote_rejected"), (100, "observed")):
            with self.subTest(price=price):
                asks = {(T, A): price} if price else {}
                report = phase.labels(profile, state.candidates, bars, "depth", asks)
                self.assertEqual(report["first"], {status: 1})
        del bars[T + 31 * MINUTE]
        report = phase.labels(profile, state.candidates, bars, "minute")
        self.assertEqual(report["first"], {"incomplete": 1})

    def test_next_five_minute_open_is_the_only_entry_input(self):
        state = phase.Phase(profile, "close")
        advance(state, 0)
        bars = {T + i * MINUTE: {A: prefix(T + (i - 5) * MINUTE)}
                for i in range(5, 61, 5)}
        first = bars[T + 5 * MINUTE]
        first[A] = replace(first[A], high=108, close=107)
        event = phase.labels(profile, state.candidates, bars, "history")["events"][0]
        self.assertEqual(event["price"], 100)
        self.assertAlmostEqual(event["mfe_bps"], 800)
