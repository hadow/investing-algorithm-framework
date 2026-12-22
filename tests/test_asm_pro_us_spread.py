"""分差模式的离线规则、排序和本地订单生命周期。"""

from importlib import import_module
import unittest

from tests.test_asm_pro_us import ENHANCED, ORIGINAL, PACKAGE, config
from tests.test_asm_pro_us_backtest import FIRST, MINUTE, T, execution, ledger, plan, row, scanner
from tests.test_asm_pro_us_staged import EntryCase, api, simple
from tests.test_asm_pro_us_market import minute
from tests.test_asm_pro_us_original import bar
from tests.test_asm_pro_us_universe import A, history


spread = config.load_config(ENHANCED)
timing = import_module(f"{PACKAGE}.studies.entry.timing_study")


class TestSpread(EntryCase):
    profile = spread

    def test_direct_entry_without_prior_bar_or_other_technical_gates(self):
        self.gate.signals.previous["long"] = float("nan")
        result = self.step(0, 43, rsi=35, trend_long=10, momentum_long=20,
                           regime="chop", htf_supertrend_bullish=False, open=102)
        self.assertEqual(result["spread"], 13)
        self.assertTrue(result["signal_long"])
        self.assertTrue(result["candidate"])
        self.assertEqual(result["plan"]["end"], T)
        self.assertEqual(result["entry_mode"], "spread")
        self.assertFalse(result["spread_exit"])
        self.assertIsNone(self.gate.observation)

    def test_strict_signed_threshold_rr_and_no_carry(self):
        self.assertEqual(self.step(0, 42)["rejected"], ["spread_above_entry"])
        self.assertFalse(self.step(1, 15)["candidate"])
        self.assertTrue(self.step(2, 42.01)["candidate"])
        self.assertFalse(self.step(3, 45, rr_long=1.2999)["candidate"])
        self.assertIsNone(self.gate.observation)
        self.assertFalse(self.step(4, 41, rr_long=3)["candidate"])
        self.assertIsNone(self.gate.candidate)
        self.assertFalse(self.step(5, 45, net_long={"reason": "no_target"},
                                   target_long=None)["candidate"])
        self.assertTrue(self.step(6, 45, rr_long=1.3)["candidate"])

    def test_data_and_account_checks(self):
        for change in (dict(spy=False), dict(windows_ready=False), dict(eligible=False),
                       dict(held=True), dict(pending=True), dict(executable=False),
                       dict(rvol_reason="missing_slot"), dict(score_short=float("nan")),
                       dict(rr_long=float("inf"))):
            with self.subTest(change=change):
                result = self.step(0, 45, **change)
                self.assertFalse(result["candidate"])
                self.assertIsNone(result["plan"])
        self.step(1, 43)
        self.gate.record_intent(self.gate.candidate)
        # 冷却按实际收到的信号根数推进，不能只跳过时间戳。
        for index in range(2, 7):
            self.assertFalse(self.step(index, 43)["candidate"])
        self.assertTrue(self.step(7, 43)["candidate"])

    def test_configurable_thresholds_and_exit_during_cooldown(self):
        rule = config.Spread(entry_above=15, exit_below=-6)
        gate = api.EntryGate(spread.model_copy(update={"spread": rule}), api.Switches())
        self.assertFalse(self.step(0, 45, gate=gate)["candidate"])
        self.assertTrue(self.step(1, 46, gate=gate)["candidate"])
        gate.record_intent(gate.candidate)
        self.assertFalse(self.step(2, 24, gate=gate)["spread_exit"])
        self.assertTrue(self.step(3, 23.99, gate=gate)["spread_exit"])
        self.assertEqual(execution.score_exit(spread.model_copy(update={"spread": rule}),
                                              row(24, 30)[A]), "")

    def test_rank_in_scan_report(self):
        universe = import_module(f"{PACKAGE}.strategy.universe")
        # 强分差优先于净 RR，后者又优先于 Supertrend，最终按量比和代码。
        inputs = [("F.US", 13, 2, False, 5), ("E.US", 13, 2, True, 1),
                  ("D.US", 13, 2, True, 1), ("C.US", 13, 2, True, 2),
                  ("B.US", 13, 3, False, 1), ("A.US", 14, 1.3, False, 1)]
        rows = {}
        for symbol, gap, rr, bullish, rvol in inputs:
            gate = api.EntryGate(spread, api.Switches())
            rows[symbol] = self.step(0, 30 + gap, gate=gate, symbol=symbol, rr_long=rr,
                                     htf_supertrend_bullish=bullish, htf_supertrend=99,
                                     rvol=rvol, available_at=T, higher_count=220,
                                     structure_long=20, participation=50, rr_score_long=20)
        selected = tuple(universe.Selection(s, 100, 1e9, 0, "") for s in rows)
        pool = universe.Pool(FIRST.date, FIRST.open, selected, (), ())
        report = scanner.scan_batch(spread, pool, T, rows)
        self.assertEqual(report["candidates"], sorted(rows))
        self.assertEqual(sum(r["candidate"] for r in report["results"]), 6)

    def test_config_rejects_ambiguous_modes_and_preserves_hashes(self):
        self.assertEqual(simple.config_hash()[:8], "e1343d10")
        self.assertNotEqual(spread.config_hash(), simple.config_hash())
        for invalid in (dict(entry_above=0, exit_below=-4), dict(entry_above=12, exit_below=1),
                        dict(entry_above="12", exit_below=-4), dict(entry_above=12)):
            with self.assertRaises(ValueError):
                config.Spread.model_validate(invalid)
        for base in (simple, config.load_config(ORIGINAL)):
            with self.assertRaises(ValueError):
                config.Config.model_validate(dict(base.model_dump(), spread=spread.spread))


class TestSpreadExecution(unittest.TestCase):
    def setUp(self):
        self.book = ledger.Ledger(spread)
        self.book.session(FIRST)
        self.sim = execution.Execution(self.book)
        self.order = self.book.reserve(plan(), T, 100000)

    def test_entry_survives_low_absolute_score_until_strict_reversal(self):
        self.sim.signal_close(T + 15 * MINUTE, row(40, 44), FIRST)
        self.assertIn(A, self.book.working)
        self.sim.signal_close(T + 30 * MINUTE, row(40, 44.01), FIRST)
        self.assertEqual(self.order.status, "cancelled")
        self.assertFalse(self.book.working)
        self.assertEqual(self.book.frozen, 0)

    def test_position_exit_only_after_strict_reversal(self):
        self.sim.open_minute(T, {A: 100})
        self.sim.signal_close(T + 15 * MINUTE, row(40, 44), FIRST)
        self.assertFalse(self.book.working)
        at = T + 30 * MINUTE
        self.sim.signal_close(at, row(40, 44.01), FIRST)
        self.assertIn(A, self.book.positions)
        self.assertEqual(self.book.working[A].reason, "spread_exit")
        self.sim.open_minute(at, {A: 101})
        self.assertNotIn(A, self.book.positions)

    def test_stop_still_applies_without_reversal(self):
        self.sim.open_minute(T, {A: 100})
        self.sim.signal_close(T + 15 * MINUTE, row(43, 30, close=98), FIRST)
        self.assertEqual(self.book.working[A].reason, "trail_exit")

    def test_first_quote_rechecks_rr(self):
        self.sim.open_minute(T, {A: 101})
        self.assertEqual(self.order.status, "cancelled")
        self.assertFalse(self.book.positions)


class TestTimingStudy(unittest.TestCase):
    def test_forward_marks_only_after_signal_and_ignore_missing_horizon(self):
        start = FIRST.open
        rows = [(T, k, A, True) for k in (5, 10, 15)]
        feed = {A: [minute(start + i * MINUTE, price, symbol=A)
                    for i, price in ((4, 70), (5, 100), (15, 101), (20, 102))]}
        summary = timing.summarize(rows, feed)
        self.assertAlmostEqual(summary[5]["to_close"]["median_pct"], 1)
        self.assertAlmostEqual(summary[5]["forward"][15]["median_pct"], 2)
        self.assertEqual(summary[10]["forward"][15]["n"], 0)

    def test_probe_only_sees_received_prefix_and_does_not_update_live_state(self):
        engine = api.Enhanced(spread, history(names=(A,)))
        start = FIRST.open
        stream = engine.stream
        for i in range(5):
            obs = minute(start + i * MINUTE, 100 + i, symbol=A)
            stream.advance(obs.available_at, [obs])
        cutoff = start + 5 * MINUTE + timing.GRACE
        stream.advance(cutoff)
        sample = timing.preview(engine, A, start, 5, cutoff)
        self.assertEqual(sample["close"], 104)
        self.assertIsNone(engine.inputs[A].last_end)
        self.assertFalse(engine.inputs[A].structure.bars)
        self.assertFalse(stream.closed[A][15])
        with self.assertRaises(ValueError):
            timing.preview(engine, A, start, 10, cutoff)
        stream.closed[A][1].pop(start + MINUTE)
        self.assertIsNone(timing.preview(engine, A, start, 5, cutoff))

    def test_provisional_fourth_bar_cannot_confirm_pivot(self):
        structure = import_module(f"{PACKAGE}.strategy.structure")
        for confirm in (False, True):
            state = structure.Structure()
            for i in range(8):
                state.update(bar(i, high=110 if i == 4 else 102), 1)
            state.update(bar(8), 1, confirm_pivots=confirm)
            self.assertEqual(bool(state.highs), confirm)
