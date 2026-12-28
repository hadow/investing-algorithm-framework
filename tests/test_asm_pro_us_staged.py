"""增强版两阶段入场。仅验证时序与规则，合成价格不用于收益估计。"""

from dataclasses import replace
from importlib import import_module
import json
from math import sin
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import pandas as pd

from tests.test_asm_pro_us import ENHANCED, PACKAGE, config
from tests.test_asm_pro_us_market import FIRST, MINUTE, NORMAL, SYMBOL, events, source
from tests.test_asm_pro_us_original import bar, sample
from tests.test_asm_pro_us_universe import A, SESSIONS, history


api = import_module(f"{PACKAGE}.strategy.enhanced")
indicators = import_module(f"{PACKAGE}.strategy.indicators")
simple = config.load_config(ENHANCED.with_name("simple.json"))
# 保持上一版观察回踩规则的回归用例独立于默认运行模式。
settings = simple.model_copy(update={"two_stage": config.TwoStage(min_score=50, watch_bars=3)})


class EntryCase(unittest.TestCase):
    profile = settings

    def setUp(self):
        self.gate = api.EntryGate(self.profile, api.Switches())
        self.gate.signals.previous["long"] = 49

    def step(self, index, score=50, *, gate=None, held=False, pending=False, eligible=True,
             executable=True, spy=True, **changes):
        start = FIRST.open + 15 * index * MINUTE
        row = sample(score, 30)
        row.update(symbol=A, start=start, end=start + 15 * MINUTE, open=99, low=98.5,
                   htf_end=FIRST.open, htf_aligned_long=False, htf_supertrend_bullish=True,
                   windows_ready=True, rsi=56, rr_long=self.profile.min_rr, rvol_reason="",
                   net_long={"reason": ""}, target_long=104)
        row.update(changes)
        benchmark = dict(symbol=SYMBOL, end=row["end"], available_at=row["end"],
                         htf_end=FIRST.open,
                         htf_available_at=FIRST.open, higher_count=210, htf_aligned_long=False)
        (gate or self.gate).evaluate(row, benchmark if spy else None, held=held, pending=pending,
                                     executable=executable, eligible=eligible)
        return row


class TestSimple(EntryCase):
    profile = simple

    def test_immediate_without_cross_or_secondary_filters(self):
        self.gate.signals.previous["long"] = 55
        result = self.step(0, htf_supertrend_bullish=False, trend_long=40, score_short=49,
                           momentum_long=30, regime="chop", open=101, rsi=50.01)
        self.assertFalse(result["cross_long"])
        self.assertTrue(result["signal_long"])
        self.assertTrue(result["candidate"])
        self.assertEqual(result["entry_stage"], "confirmed")
        self.assertIsNone(self.gate.observation)
        self.gate.record_intent(self.gate.candidate)
        for i in range(1, 6):
            self.assertIn("cooldown_ready", self.step(i)["rejected"])
        self.assertTrue(self.step(6)["candidate"])

    def test_wait_for_space_no_pullback_or_second_score(self):
        first = self.step(0, rr_long=0, net_long={"reason": "no_target"}, target_long=None)
        self.assertEqual(first["entry_stage"], "armed")
        self.assertEqual(first["rejected"], ["no_target"])
        self.assertIsNone(first["plan"])
        self.assertIsNone(self.gate.signals.last_signal)
        self.assertFalse(self.step(1, 52, rr_long=1.29)["candidate"])
        self.assertFalse(self.step(2, 48, rsi=50)["candidate"])
        result = self.step(3, 49, low=100.5, open=102, close=101, target_long=109,
                           htf_supertrend_bullish=False)
        self.assertTrue(result["candidate"])
        self.assertEqual(result["watch_age"], 3)
        self.assertEqual(result["watch_end"], first["end"])
        self.assertEqual(result["plan"]["levels"], dict(entry=101, stop=98, target=109))
        self.assertIsNone(self.gate.observation)

    def test_window_does_not_roll_forward(self):
        for i in range(4):
            result = self.step(i, rr_long=1.2)
            self.assertFalse(result["candidate"])
            self.assertEqual(result["watch_age"], i)
        self.assertEqual(result["entry_stage"], "expired")
        self.assertFalse(self.step(4, 49)["candidate"])
        self.assertIsNone(self.gate.observation)

    def test_cannot_bypass_common_guards_or_join_across_gap(self):
        for change in (dict(held=True), dict(pending=True), dict(eligible=False),
                       dict(executable=False), dict(windows_ready=False), dict(spy=False),
                       dict(rvol_reason="missing_slot"), dict(score_short=float("nan"))):
            with self.subTest(change=change):
                gate = api.EntryGate(simple, api.Switches())
                self.step(0, gate=gate, rr_long=1)
                self.assertEqual(self.step(1, gate=gate, **change)["entry_stage"], "cancelled")
                self.assertFalse(self.step(2, 49, gate=gate)["candidate"])
        self.assertFalse(self.step(0, 49.99)["candidate"])
        self.assertFalse(self.step(1, rsi=50)["candidate"])
        self.assertIsNone(self.gate.observation)
        self.step(2, rr_long=1)
        self.assertFalse(self.step(4, 49)["candidate"])
        self.step(5, rr_long=1)
        tomorrow = (NORMAL.open - FIRST.open) // (15 * MINUTE)
        self.assertFalse(self.step(tomorrow, 49)["candidate"])

    def test_supertrend_prioritizes_without_excluding(self):
        scanner = import_module(f"{PACKAGE}.strategy.scan")
        inputs = [dict(symbol=name, score_long=score, rr_long=2, rvol=1,
                       htf_supertrend_bullish=bull, candidate=True)
                  for name, score, bull in (("A", 60, False), ("B", 51, True), ("C", 55, True))]
        ranked = scanner.rank_candidates(inputs, prefer_supertrend=True)
        self.assertEqual([r["symbol"] for r in ranked], ["C", "B", "A"])
        self.assertEqual(scanner.rank_candidates(inputs)[0]["symbol"], "A")

    def test_old_bindings_are_separate(self):
        self.assertEqual(simple.two_stage.mode, "simple")
        self.assertNotEqual(settings.config_hash(), simple.config_hash())
        old = settings.model_dump()
        old["two_stage"].pop("mode")
        self.assertEqual(config.Config.model_validate(old).config_hash(), settings.config_hash())
        with self.assertRaises(ValueError):
            config.TwoStage(mode="unknown", min_score=50, watch_bars=3)


class TestStaged(EntryCase):
    def test_observe_then_reprice_without_second_cross_or_ema_alignment(self):
        first = self.step(0, rr_long=0, net_long={"reason": "no_target"}, target_long=None)
        self.assertEqual(first["entry_stage"], "armed")
        self.assertTrue(first["cross_long"] and first["signal_long"])
        self.assertIsNone(first["plan"])
        self.assertFalse(first["missed_cross"])
        self.assertIsNone(self.gate.signals.last_signal)
        wait = self.step(1, 52, low=100, open=101, close=102)
        self.assertEqual(wait["entry_stage"], "watching")
        self.assertIn("pullback", wait["rejected"])
        self.assertFalse(self.step(2, 49, rr_long=1.29)["candidate"])
        result = self.step(3, 48, trend_long=40, momentum_long=38, close=99.5,
                           stop_long=97, target_long=105)
        self.assertTrue(result["candidate"])
        self.assertFalse(result["cross_long"])
        self.assertEqual(result["watch_end"], first["end"])
        self.assertEqual(result["watch_age"], 3)
        self.assertEqual(result["plan"]["levels"], dict(entry=99.5, stop=97, target=105))
        self.assertEqual(result["plan"]["end"], result["end"])
        self.gate.record_intent(self.gate.candidate)
        self.assertIn("cooldown_ready", self.step(4)["rejected"])
        self.assertIsNone(self.gate.observation)

    def test_setup_edges(self):
        for change in (dict(rsi=50), dict(htf_supertrend_bullish=False),
                       dict(score_short=42), dict(trend_long=44), dict(momentum_long=44),
                       dict(regime="chop"), dict(rvol_reason="missing_slot"),
                       dict(windows_ready=False), dict(spy=False), dict(eligible=False)):
            with self.subTest(change=change):
                self.setUp()
                self.assertEqual(self.step(0, **change)["entry_stage"], "idle")
        self.setUp()
        self.gate.signals.previous["long"] = 50
        self.assertFalse(self.step(0)["cross_long"])
        self.assertEqual(self.step(1, 80)["entry_stage"], "armed")

    def test_never_buy_setup_bar_or_extend_deadline(self):
        self.assertFalse(self.step(0)["candidate"])
        for i in (1, 2, 3):
            row = self.step(i, close=99, open=99.5)
            self.assertFalse(row["candidate"])
        self.assertEqual(row["entry_stage"], "expired")
        self.assertFalse(self.step(4)["candidate"])
        self.assertIsNone(self.gate.observation)

    def test_cancel_on_break_gap_or_invalid_account(self):
        for change in (dict(close=98), dict(htf_supertrend_bullish=False),
                       dict(held=True), dict(pending=True), dict(eligible=False),
                       dict(spy=False), dict(executable=False), dict(windows_ready=False)):
            with self.subTest(change=change):
                self.setUp()
                self.step(0)
                self.assertEqual(self.step(1, **change)["entry_stage"], "cancelled")
                self.assertFalse(self.step(2)["candidate"])
        for index in (2, (NORMAL.open - FIRST.open) // (15 * MINUTE)):
            self.setUp()
            self.step(0)
            self.assertEqual(self.step(index)["entry_stage"], "expired")

    def test_conflict_cancels_live_observation(self):
        engine = api.Enhanced(settings, history(names=(A, SYMBOL)))
        engine.gates[A] = self.gate
        self.step(0)
        engine.evaluate_batch([events.Conflict(A, FIRST.open, FIRST.open + 16 * MINUTE)])
        self.assertIsNone(self.gate.observation)
        self.assertFalse(self.step(1)["candidate"])

    def test_restart_keeps_only_published_observation_and_never_candidate(self):
        driver = import_module(f"{PACKAGE}.broker.paper")
        engine = api.Enhanced(settings, history(names=(A, SYMBOL)))
        engine.gates[A] = self.gate
        first = self.step(0)
        end = first["end"]
        report = dict(end=end.isoformat(), config_hash=settings.config_hash(),
                      results=[api._diagnostic(first)])
        with TemporaryDirectory() as root:
            folder = Path(root)
            (folder / "decisions").mkdir()
            path = folder / "decisions" / end.strftime("%H%M.json")
            path.write_text(json.dumps(report), encoding="utf-8")
            driver.restore_observations(folder, engine, end)
            self.assertIsNotNone(self.gate.observation)
            report["results"][0]["entry_stage"] = "idle"
            path.write_text(json.dumps(report), encoding="utf-8")
            driver.restore_observations(folder, engine, end)
            self.assertIsNone(self.gate.observation)
            self.assertFalse(self.step(1)["candidate"])
            self.step(2, 49)
            self.step(3)
            confirmed = self.step(4)
            self.assertTrue(confirmed["candidate"])
            driver.restore_observations(folder, engine, confirmed["end"])
            self.assertIsNone(self.gate.candidate)

    def test_legacy_hash_and_settings(self):
        legacy = settings.model_copy(update={"two_stage": None})
        self.assertNotEqual(legacy.config_hash(), settings.config_hash())
        self.assertEqual(config.Config.model_validate(
            settings.model_dump(exclude={"two_stage"})).config_hash(), legacy.config_hash())
        for key, value in (("watch_bars", 0), ("watch_bars", 4), ("watch_bars", True),
                           ("min_score", 0), ("min_score", 101), ("min_score", "50")):
            with self.assertRaises(ValueError):
                config.TwoStage.model_validate({**settings.two_stage.model_dump(), key: value})
        with self.assertRaises(ValueError):
            config.Config.model_validate(dict(settings.model_dump(), variant="original",
                                              spy_trend_filter=True, min_rr=1.2))


class TestTrend(unittest.TestCase):
    def test_matches_strategy_27_including_flips(self):
        reference = import_module(PACKAGE.rsplit(".", 1)[0] + ".27_supertrend_rsi.supertrend_rsi")
        bars = [bar(i, 100 + 12 * sin(i / 6)) for i in range(150)]
        frame = pd.DataFrame([dict(Datetime=b.end, High=b.high, Low=b.low, Close=b.close)
                              for b in bars])
        expected = reference.prepare_indicators(frame)
        self.assertEqual(set(expected.Direction), {-1, 1})
        trend, factors = indicators.Supertrend(), indicators.Factors(0.01)
        for b, row in zip(bars, expected.itertuples()):
            values = factors.update(b)
            line, bullish = trend.update(b, values["tr"])
            self.assertEqual(bullish, row.Direction < 0)
            if pd.isna(row.Supertrend):
                self.assertIsNone(line)
            else:
                self.assertAlmostEqual(line, row.Supertrend)
            if not pd.isna(row.RSI):
                self.assertAlmostEqual(values["rsi"], row.RSI)

    def test_only_previous_closed_four_hour_bar(self):
        engine = api.Enhanced(settings, history(names=(A, SYMBOL)))
        # 预热十段平价高周期，当前交易日跳高足以使 Supertrend 翻多。
        periods = [period for session in SESSIONS.values() if session.close <= FIRST.open
                   for period in events.buckets(session, 240)][-10:]
        for start, end, short in periods:
            engine.stream.closed[SYMBOL][240][end] = replace(
                bar(0), start=start, end=end, available_at=end, shortened=short)
        switch = FIRST.open + 240 * MINUTE
        values = {}
        for batch in engine.stream.batches(source(FIRST, price=120)):
            row = engine.evaluate_batch(batch).get(SYMBOL)
            if row:
                values[row["end"]] = row
        self.assertEqual(values[switch]["htf_end"], periods[-1][1])
        self.assertFalse(values[switch]["htf_supertrend_bullish"])
        self.assertEqual(values[switch]["htf_supertrend"], 106)
        self.assertEqual(values[switch + 15 * MINUTE]["htf_end"], switch)
        self.assertTrue(values[switch + 15 * MINUTE]["htf_supertrend_bullish"])
        self.assertEqual(engine.inputs[SYMBOL].higher_count, 11)
