"""15 分钟评分与 5 分钟检测的时序、账户及配对回归。"""

from dataclasses import replace
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import pandas as pd

from tests.test_asm_pro_us import ENHANCED, PACKAGE, config
from tests.test_asm_pro_us_backtest import FIRST, MINUTE, T
from tests.test_asm_pro_us_market import HALF, minute
from tests.test_asm_pro_us_universe import A, history


study = import_module(f"{PACKAGE}.studies.entry.entry_timing")
profile = config.load_config(ENHANCED)


def prefix(start=T, minutes=5, price=100, symbol=A):
    end = start + minutes * MINUTE
    return study.Bar(symbol, start, end, price, price + 0.1, price - 0.1, price, 500,
                     available_at=end)


def signal(at=T):
    return dict(symbol=A, end=at, spread=17, rr_long=1.5, rvol=1.2,
                candidate=True, htf_supertrend_bullish=True, close=100,
                stop_long=98, target_long=104, score_long=67, score_short=50,
                checks=dict(windows_ready=True, spread_above_entry=True, rr_allowed=True))


class EntryTiming(unittest.TestCase):
    def test_fixed_score_reprices_only_rr(self):
        previous = signal()
        previous.update(candidate=False, close=102, rr_long=0.4)
        previous["checks"]["rr_allowed"] = False
        row = study.frozen_entry(profile, previous, prefix())
        self.assertGreaterEqual(row["rr_long"], profile.min_rr)
        self.assertEqual((row["spread"], row["close"], previous["close"]), (17, 100, 102))
        self.assertIsNone(study.frozen_entry(profile, previous, prefix(price=102)))
        previous["checks"]["spread_above_entry"] = False
        self.assertIsNone(study.frozen_entry(profile, previous, prefix()))

    def test_stale_touched_or_late_plan_invalid(self):
        bar = prefix(minutes=10)
        for changed in (replace(bar, low=98), replace(bar, high=104),
                        replace(bar, available_at=bar.end + MINUTE),
                        prefix(start=T + 15 * MINUTE), prefix(minutes=15)):
            self.assertIsNone(study.frozen_entry(profile, signal(), changed))
        self.assertIsNone(study.frozen_entry(profile, {}, bar))
        self.assertIsNone(study.frozen_entry(profile, dict(signal(), target_long=None), bar))

    def test_next_open_rechecks_space_and_cooldown_is_in_trading_minutes(self):
        trial = study.Trial(profile, 0)
        trial.book.session(FIRST)
        trial.decide(T, {A: signal()}, FIRST, False)
        self.assertFalse(trial.book.positions)
        trial.match({A: prefix(price=102)})
        self.assertFalse(trial.book.occupied)
        for i in range(1, 19):
            at = T + i * 5 * MINUTE
            trial.decide(at, {A: signal(at)}, FIRST, i % 3 == 0)
            self.assertEqual(bool(trial.book.working), i == 18)
            trial.match({A: prefix(start=at)})
        self.assertEqual(trial.book.positions[A].average, 100)
        self.assertGreater(trial.book.fees, 0)

    def test_early_exit_is_ignored_and_comparison_matches_same_slot(self):
        arms = {mode: study.Trial(profile, 0) for mode in study.MODES}
        for mode, trial in arms.items():
            trial.book.session(FIRST)
            early = mode != "close"
            at = T - 10 * MINUTE if early else T
            trial.decide(at, {A: signal(at)}, FIRST, not early)
            trial.match({A: prefix(start=at, price=99 if early else 100)})
            if early:
                reverse = dict(signal(T), candidate=False, score_short=75, rejected=["spread_above_entry"])
                trial.decide(T - 5 * MINUTE, {A: reverse}, FIRST, False)
                self.assertFalse(trial.book.working)
                trial.decide(T, {A: reverse}, FIRST, True)
                self.assertEqual(trial.book.working[A].side, "sell")
            trial.decide(FIRST.close, {}, FIRST, True)
        report = study.compare(arms)
        self.assertEqual(report["frozen"]["matched"], 1)
        self.assertEqual(report["frozen"]["confirmed"], 0)
        self.assertEqual(report["preview"]["rejected_at_close"], {"spread_above_entry": 1})
        self.assertAlmostEqual(report["preview"]["median_saving_bps"], 100)

    def test_half_day_previews_cannot_change_formal_state(self):
        names = (A, study.SPY)
        sessions = {HALF.date: HALF}
        data = {t: {s: prefix(t, price=100 + i % 5, symbol=s) for s in names}
                for i, (t, _, _) in enumerate(study.buckets(HALF, 5))}
        engines = [study.Enhanced(profile, history(names=names, sessions=sessions)) for _ in range(2)]
        trials = {0: {mode: study.Trial(profile, 0) for mode in study.MODES}}
        for engine, groups in zip(engines, ({}, trials)):
            for average in engine.scores[A].smoothing.values():
                average.update(55)
            study.replay_day(engine, HALF, data, (A,), groups)
            book = engine.stream.closed[A]
            self.assertEqual(len(book[15]), 14)
            self.assertEqual(book[240][HALF.close].volume, 42 * 500)
            self.assertEqual(engine.gates[A].index + 1, 14)
        self.assertEqual(engines[0].stream.closed[A], engines[1].stream.closed[A])
        for side in ("long", "short"):
            self.assertEqual(engines[0].scores[A].smoothing[side].value,
                             engines[1].scores[A].smoothing[side].value)

    def test_aggregation_matches_regular_minute_stream(self):
        sessions = {FIRST.date: FIRST}
        engines = [study.Enhanced(profile, history(names=(A,), sessions=sessions)) for _ in range(2)]
        data = {}
        for i, (t, end, _) in enumerate(study.buckets(FIRST, 5)):
            values = [minute(t + j * MINUTE, 100 + i + j, A) for j in range(5)]
            data[t] = {A: study._aggregate([v.bar for v in values], t, end, False)}
            for obs in values:
                engines[0].stream.advance(obs.available_at, [obs])
        study.replay_day(engines[1], FIRST, data, (), {})
        for span in (15, 240, study.DAY):
            self.assertEqual(engines[0].stream.closed[A][span], engines[1].stream.closed[A][span])

    def test_equal_opportunity_window_keeps_last_official_close(self):
        sessions = {HALF.date: HALF}
        engine = study.Enhanced(profile, history(names=(A,), sessions=sessions))
        data = {t: {A: prefix(t)} for t, _, _ in study.buckets(HALF, 5)}
        arms = {m: study.Trial(profile, 0) for m in study.MODES}
        with patch.object(study, "early_rows", return_value={}) as check:
            study.replay_day(engine, HALF, data, (A,), {0: arms}, skip_final=True)
        self.assertEqual(check.call_count, 26)
        self.assertEqual(engine.inputs[A].last_end, HALF.close)

    def test_missing_delayed_or_conflicting_cache_fails_closed(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            frame = pd.DataFrame([vars(prefix(t)) for t, _, _ in study.buckets(HALF, 5)])
            frame = frame.rename(columns={"start": "Datetime"}).set_index("Datetime")
            path = root / f"{A}-one.parquet"
            sessions = {HALF.date: HALF}
            frame.iloc[:-1].to_parquet(path)
            with self.assertRaisesRegex(ValueError, "缺少"):
                study.five_minute_data(root, sessions, (A,))
            frame.to_parquet(path)
            self.assertEqual(len(study.five_minute_data(root, sessions, (A,))), 42)
            other = root / f"{A}-two.parquet"
            frame.assign(volume=501).to_parquet(other)
            with self.assertRaisesRegex(ValueError, "冲突"):
                study.five_minute_data(root, sessions, (A,))
            frame.assign(available_at=frame.available_at + MINUTE).to_parquet(other)
            with self.assertRaisesRegex(ValueError, "不可见"):
                study.five_minute_data(root, sessions, (A,))
