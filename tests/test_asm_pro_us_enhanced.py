"""阶段 04。手算、确定性时序与只读命令夹具，均不提交订单。"""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import date, timedelta
from importlib import import_module
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from tests.test_asm_pro_us import PACKAGE
from tests.test_asm_pro_us_market import (
    FIRST, HALF, MINUTE, NORMAL, SESSIONS, SYMBOL, actions, cli, enhanced,
    events, frame, market, minute, original, source,
)
from tests.test_asm_pro_us_original import bar, sample, structure


api = import_module(f"{PACKAGE}.strategy.enhanced")
space = import_module(f"{PACKAGE}.strategy.space")
ONE_BP = enhanced.model_copy(update={"fee_bps": 1.0})
OTHER = "QQQ.US"


class TestSpace(unittest.TestCase):
    def test_cost_and_near_resistance(self):
        result = space.net_space(100, 98, 104, 1)
        self.assertTrue(result.passed)
        self.assertAlmostEqual(result.risk, 2.0198)
        self.assertAlmostEqual(result.room, 3.9796)
        self.assertAlmostEqual(result.rr, 1.970294, places=6)
        self.assertAlmostEqual(result.score, 100 * (result.rr - 0.9) / 2.6)
        near = space.net_space(100, 98, 102, 1)
        self.assertAlmostEqual(near.rr, 0.980196, places=6)
        self.assertEqual(near.reason, "rr_below_min")
        self.assertTrue(space.net_space(100, 95, 109, 0).passed)
        self.assertTrue(space.net_space(100, 98, 103.60, 0).passed)
        self.assertFalse(space.net_space(100, 98, 103.599999, 0).passed)

    def test_short_comparison_and_invalid_levels(self):
        result = space.net_space(100, 102, 96, 1, direction=-1)
        self.assertAlmostEqual(result.risk, 2.0202)
        self.assertAlmostEqual(result.room, 3.9804)
        for stop, target, reason in (
            (100, 104, "invalid_stop"), (0, 104, "invalid_stop"),
            (98, 100, "target_not_beyond_entry"), (98, None, "no_target"),
        ):
            result = space.net_space(100, stop, target, 1)
            self.assertEqual(result.reason, reason)
            self.assertEqual(result.score, 0)

    def test_frozen_gap_review(self):
        levels = space.Levels(100, 98, 104)
        initial = levels.review(ONE_BP, 100000, 100000)
        self.assertEqual(initial.shares, 148)
        self.assertEqual(initial.space.quantity, 148)
        self.assertAlmostEqual(initial.space.order_risk, 148 * 2.0198)
        self.assertLessEqual(initial.shares * initial.space.risk, 300)
        self.assertGreater(149 * initial.space.risk, 300)
        cancel = levels.review(ONE_BP, 100000, 100000, quote=100.50)
        self.assertAlmostEqual(cancel.space.rr, 1.380856, places=6)
        self.assertEqual((cancel.shares, cancel.reason), (0, "rr_below_min"))
        reduce = levels.review(ONE_BP, 100000, 100000, quote=100.10)
        self.assertAlmostEqual(reduce.space.rr, 1.830159, places=6)
        self.assertEqual(reduce.shares, 141)
        self.assertEqual(levels.review(ONE_BP, 100000, 100000, quote=99).shares, 148)
        self.assertEqual(levels.review(ONE_BP, 100000, 100000, quote=98).shares, 0)
        self.assertEqual(levels, space.Levels(100, 98, 104))

    def test_cash_lot_value_and_frozen_cap(self):
        levels = space.Levels(100, 99, 104)
        self.assertEqual(levels.review(enhanced, 100000, 100000).shares, 150)
        self.assertEqual(levels.review(enhanced, 100000, 1000).shares, 9)
        self.assertEqual(levels.review(enhanced, 100000, 100000, cap=87, lot=10).shares, 80)
        self.assertEqual(levels.review(enhanced, 100000, 100, lot=10).reason, "no_capacity")

    def test_min_commission_replaces_proportional_fee(self):
        def fee(side, price, quantity):
            return 3 if side == "buy" else 5

        levels = space.Levels(100, 98, 104)
        check = levels.review(enhanced, 100000, 100000, order_fee=fee)
        self.assertEqual(check.shares, 146)
        self.assertEqual(check.space.order_risk, 300)
        self.assertEqual(check.space.entry_cost, 14603)
        self.assertAlmostEqual(check.space.risk * 146, 300)
        self.assertAlmostEqual(check.space.room * 146, 576)
        self.assertEqual(levels.review(enhanced, 100000, 10003, order_fee=fee).shares, 100)
        check = levels.review(enhanced, 100000, 10002, order_fee=fee)
        self.assertEqual(check.shares, 99)
        with self.assertRaises(ValueError):
            levels.review(enhanced, 100000, 100000, order_fee=lambda *_: -1)


def components(highs=(), lows=(), **changes):
    model = structure.Structure()
    current = bar(8)
    model.bars.append(bar(7, low=98))
    for prices, levels in ((highs, model.highs), (lows, model.lows)):
        levels.extend(structure.Pivot(p, bar(4).end, current.end) for p in prices)
    row = model.update(current, 1)
    row.update(atr_safe=1, participation=55, rvol=1.65, momentum_long=12,
               momentum_short=34, rsi=75, hist_z=1.8, body_pct=80)
    api.components(row, current, model, ONE_BP, api.Switches(**changes))
    return row


class TestComponents(unittest.TestCase):
    def test_nearest_not_strongest_or_profitable(self):
        row = components((104, 104, 104, 100.01))
        self.assertEqual(row["supply"], 104)
        self.assertEqual(row["pivot_target_long"]["price"], 100.01)
        self.assertEqual(row["net_long"]["reason"], "target_not_beyond_entry")
        row = components((104, 104, 104, 101))
        self.assertAlmostEqual(row["target_long"], 100.95)
        self.assertEqual(row["net_long"]["reason"], "rr_below_min")

    def test_stop_support_and_fallback(self):
        row = components((104,), (97,))
        self.assertEqual((row["stop_source"], row["stop_rule"]), ("demand", "structure"))
        self.assertAlmostEqual(row["stop_long"], 96.65)
        self.assertAlmostEqual(row["target_short"], 97.05)
        self.assertAlmostEqual(components(lows=(99,))["stop_long"], 98.6)
        row = components()
        self.assertEqual((row["stop_source"], row["stop_anchor"]), ("lowest_8", 98))
        self.assertEqual(row["stop_long"], 97.75)

    def test_no_target_and_late_confirmation(self):
        row = components((99,), (94,))
        self.assertEqual(row["net_long"]["reason"], "no_target")
        self.assertEqual(row["rr_score_long"], 0)
        self.assertGreater(row["rr_score_short"], 0)
        future = structure.Pivot(103, bar(5).end, bar(9).end)
        self.assertIsNone(api.nearest([future], bar(8), 1))
        self.assertEqual(api.nearest([future], bar(9), 1), future)

    def test_switches_momentum_participation_and_rr(self):
        row = components()
        self.assertEqual((row["momentum_long"], row["momentum_short"]), (100, 0))
        self.assertEqual((row["original_momentum_long"], row["original_momentum_short"]), (12, 34))
        self.assertAlmostEqual(row["participation"], 50)
        self.assertEqual(components(slot_rvol=False)["participation"], 55)
        old = components(simple_momentum=False)
        self.assertEqual((old["momentum_long"], old["momentum_short"]), (12, 34))
        self.assertAlmostEqual(old["participation"], 50)
        self.assertEqual(old["rr_score_long"], 0)
        old = components(resistance_rr=False)
        self.assertAlmostEqual(old["rr_long"], 2)
        self.assertEqual(old["target_long"], old["tp2_candidate_long"])
        self.assertEqual(old["momentum_long"], 100)
        self.assertEqual(old["structure_long"], row["structure_long"])


def slot_history(first=date(2024, 5, 20), last=date(2024, 7, 8), *, days=None,
                 volume=150, split=False):
    # 只生成目标时段，避免日总量或当日其他时段可用于计算。
    sessions = market.xnys_sessions(first, last)
    if days:
        sessions = dict(list(sessions.items())[-days:])
    action = actions.CorporateAction(SYMBOL, last, split_ratio=2)
    stream = events.MarketStream(enhanced, sessions, {last: {SYMBOL: action}} if split else None)
    for day, session in sessions.items():
        start = session.open + 270 * MINUTE
        if start >= session.close:
            continue
        end = start + 15 * MINUTE
        current = replace(bar(0), start=start, end=end, available_at=end,
                          volume=300 if day == last else volume)
        stream.closed[SYMBOL][15][end] = current
    stream.advance(current.end)
    return stream, current


class TestVolume(unittest.TestCase):
    def test_half_day_skipped_missing_regular_not_skipped(self):
        stream, current = slot_history()
        result = api.relative_volume(stream, current)
        self.assertEqual(result["rvol"], 2)
        self.assertEqual(len(result["rvol_dates"]), 20)
        self.assertNotIn("2024-07-03", result["rvol_dates"])
        self.assertNotIn("2024-07-08", result["rvol_dates"])
        _, previous = next(stream.prior_slots(current))
        del stream.closed[SYMBOL][15][previous.end]
        result = api.relative_volume(stream, current)
        self.assertEqual(result["rvol_reason"], "missing_slot")
        self.assertIsNone(result["rvol"])

    def test_zero_and_nineteen_slots(self):
        stream, current = slot_history(volume=0)
        self.assertEqual(api.relative_volume(stream, current)["rvol_reason"], "zero_baseline")
        stream, current = slot_history(days=21)
        result = api.relative_volume(stream, current)
        self.assertEqual(len(result["rvol_dates"]), 19)
        self.assertEqual(result["rvol_reason"], "insufficient_slots")
        for volume in (0, None):
            result = api.relative_volume(stream, replace(current, volume=volume))
            self.assertEqual(result["rvol_reason"], "invalid_current_volume")

    def test_dst_mean_and_split(self):
        stream, current = slot_history(date(2024, 2, 1), date(2024, 3, 12))
        _, previous = next(stream.prior_slots(current))
        stream.closed[SYMBOL][15][previous.end] = replace(previous, volume=350)
        self.assertEqual(api.relative_volume(stream, current)["rvol_mean"], 160)
        stream, current = slot_history(split=True)
        adjusted = api.relative_volume(stream, current)
        self.assertEqual(adjusted["rvol"], 1)
        self.assertEqual(adjusted["rvol_history_available_at"], current.start - 270 * MINUTE)


def gate_row(gate, score, *, symbol=SYMBOL, benchmark=None, held=False, pending=False,
             executable=True, **changes):
    row = sample(score, 50)
    row.update(symbol=symbol, start=NORMAL.close - 15 * MINUTE, htf_end=FIRST.close,
               windows_ready=True, rr_long=2, net_long={"reason": ""}, rvol_reason="",
               target_long=104)
    row.update(changes)
    gate.evaluate(row, benchmark, held=held, pending=pending, executable=executable)
    return row


class TestEntry(unittest.TestCase):
    def setUp(self):
        self.gate = api.EntryGate(enhanced, api.Switches())
        gate_row(self.gate, 66)

    def test_custom_rr_applies_to_signal_and_post_decision_quote(self):
        config = ONE_BP.model_copy(update={"min_rr": 1.3, "spy_trend_filter": False})
        benchmark = dict(self.benchmark(), htf_aligned_long=False)
        for rr, expected in ((1.299, False), (1.3, True), (1.5, True)):
            gate = api.EntryGate(config, api.Switches())
            gate_row(gate, 66, symbol=OTHER, benchmark=benchmark)
            row = gate_row(gate, 67, symbol=OTHER, rr_long=rr, benchmark=benchmark)
            self.assertEqual(row["rr_threshold"], 1.3)
            self.assertEqual(row["signal_long"], expected)
            self.assertEqual(row["candidate"], expected)
        levels = space.Levels(100, 98, 104)
        self.assertGreater(levels.review(config, 100000, 100000, quote=100.50).shares, 0)
        self.assertEqual(levels.review(config, 100000, 100000, quote=100.60).reason, "rr_below_min")
        self.assertEqual(levels.review(ONE_BP, 100000, 100000, quote=100.50).reason, "rr_below_min")

    def test_no_cooldown_for_rejection_or_unissued_candidate(self):
        result = gate_row(self.gate, 67, symbol=OTHER)
        self.assertEqual(result["rejected"], ["spy_missing"])
        self.assertEqual(result["missed_crosses"], 1)
        self.assertTrue(gate_row(self.gate, 80, symbol=OTHER,
                                 benchmark=self.benchmark())["candidate"])
        self.assertTrue(gate_row(self.gate, 83, symbol=OTHER,
                                 benchmark=self.benchmark())["candidate"])

    def test_issued_intent_cooldown_independent_and_non_repeatable(self):
        row = gate_row(self.gate, 67)
        self.assertTrue(row["candidate"])
        candidate = self.gate.candidate
        self.gate.record_intent(candidate)
        with self.assertRaises(ValueError):
            self.gate.record_intent(candidate)
        for _ in range(4):
            gate_row(self.gate, 66)
        self.assertEqual(gate_row(self.gate, 80)["rejected"], ["cooldown_ready"])
        self.assertTrue(gate_row(self.gate, 83)["candidate"])
        second = api.EntryGate(enhanced, api.Switches())
        gate_row(second, 66, symbol=OTHER)
        row = gate_row(second, 67, symbol=OTHER, benchmark=self.benchmark())
        self.assertTrue(row["candidate"])
        self.assertEqual(row["missed_crosses"], 0)

    def test_held_pending_and_no_future_execution(self):
        repeated = gate_row(self.gate, 67, held=True)
        self.assertTrue(repeated["repeated_while_held"])
        self.assertIsNone(repeated["plan"])
        self.assertEqual(gate_row(self.gate, 80, pending=True)["rejected"], ["no_pending_entry"])
        self.assertEqual(gate_row(self.gate, 83, executable=False)["rejected"], ["executable_today"])
        self.assertIsNone(self.gate.candidate)
        self.assertIsNone(self.gate.signals.last_signal)

    def test_spread_acceleration_volume_and_rr(self):
        self.assertEqual(gate_row(self.gate, 67, score_short=59)["rejected"], ["spread_above_8"])
        gate_row(self.gate, 78)
        self.assertEqual(gate_row(self.gate, 80)["rejected"], ["cross_or_acceleration"])
        row = gate_row(self.gate, 83, rr_long=1.799, net_long={"reason": "rr_below_min"},
                       rvol_reason="zero_baseline")
        self.assertEqual(set(row["rejected"]), {"rr_below_min", "zero_baseline"})
        self.assertTrue(gate_row(self.gate, 86, rr_long=1.8)["candidate"])

    @staticmethod
    def benchmark():
        return dict(symbol=SYMBOL, end=NORMAL.close, available_at=NORMAL.close,
                    htf_end=FIRST.close, htf_available_at=FIRST.close, higher_count=200,
                    htf_aligned_long=True)

    def test_spy_stale_late_bearish_warmup_and_self(self):
        row = dict(symbol=OTHER, end=NORMAL.close, start=NORMAL.close - 15 * MINUTE,
                   htf_end=FIRST.close)
        good = self.benchmark()
        for field, value, reason in (
            ("symbol", OTHER, "spy_stale"),
            ("available_at", NORMAL.close + MINUTE, "spy_stale"),
            ("htf_available_at", NORMAL.close + MINUTE, "spy_stale"),
            ("htf_end", FIRST.close - MINUTE, "spy_stale"),
            ("end", NORMAL.close - 15 * MINUTE, "spy_stale"),
            ("htf_aligned_long", False, "spy_not_bullish"),
            ("higher_count", 199, "spy_warmup"),
        ):
            self.assertEqual(api.benchmark_check(row, {**good, field: value}), reason)
        self.assertTrue(gate_row(self.gate, 67)["candidate"])

    def test_spy_trend_switch_only_relaxes_market_direction(self):
        bearish = dict(self.benchmark(), htf_aligned_long=False)

        def decision(enabled, benchmark, **changes):
            config = enhanced.model_copy(update={"spy_trend_filter": enabled})
            gate = api.Enhanced(config, history([])).gates[OTHER]
            gate_row(gate, 66, symbol=OTHER, benchmark=benchmark)
            return gate_row(gate, 67, symbol=OTHER, benchmark=benchmark, **changes)

        blocked = decision(True, bearish)
        self.assertTrue(blocked["signal_long"])
        self.assertFalse(blocked["candidate"])
        self.assertEqual(blocked["rejected"], ["spy_not_bullish"])
        self.assertTrue(decision(False, bearish)["candidate"])
        self.assertTrue(decision(True, self.benchmark())["candidate"])
        for benchmark, changes, reason in (
            (None, {}, "spy_missing"),
            (dict(bearish, higher_count=199), {}, "spy_warmup"),
            (dict(bearish, htf_end=FIRST.close - MINUTE), {}, "spy_stale"),
            (dict(bearish, available_at=NORMAL.close + MINUTE), {}, "spy_stale"),
            (dict(bearish, htf_available_at=NORMAL.close + MINUTE), {}, "spy_stale"),
            (bearish, {"htf_aligned_long": False}, "higher_bullish"),
            (bearish, {"held": True}, "flat"),
            (bearish, {"pending": True}, "no_pending_entry"),
            (bearish, {"rr_long": 1.7}, "rr_allowed"),
        ):
            with self.subTest(reason=reason, changes=changes):
                result = decision(False, benchmark, **changes)
                self.assertEqual(result["rejected"], [reason])
                self.assertFalse(result["candidate"])

    def test_spy_trend_off_still_observes_paper_cutoff(self):
        cutoff = NORMAL.close + timedelta(seconds=10)
        row = dict(symbol=OTHER, end=NORMAL.close, start=NORMAL.close - 15 * MINUTE,
                   htf_end=FIRST.close, paper_at=cutoff)
        benchmark = dict(self.benchmark(), htf_aligned_long=False, available_at=cutoff)
        self.assertEqual(api.benchmark_check(row, benchmark, require_bullish=False), "")
        benchmark["available_at"] += timedelta(microseconds=1)
        self.assertEqual(api.benchmark_check(row, benchmark, require_bullish=False), "spy_stale")

    def test_switches_for_spy_and_rr_are_independent(self):
        gate = api.EntryGate(enhanced, api.Switches(spy_filter=False))
        gate_row(gate, 66, symbol=OTHER)
        result = gate_row(gate, 67, symbol=OTHER, rr_long=1.2)
        self.assertEqual(result["rejected"], ["rr_allowed"])
        gate = api.EntryGate(enhanced, api.Switches(resistance_rr=False))
        gate_row(gate, 66, symbol=OTHER)
        result = gate_row(gate, 67, symbol=OTHER, rr_long=1.2)
        self.assertEqual(result["rejected"], ["spy_missing"])


def history(rows):
    keys = tuple(market.CacheKey(s, "raw", market.NY.key, "XNYS.regular", "start")
                 for s in (SYMBOL, OTHER))
    return market.History(SESSIONS, keys, rows, {}, None)


class TestWarmCandidate(unittest.TestCase):
    def test_warm_both_symbols_and_confirm_after_four_closes(self):
        sessions = market.xnys_sessions(date(2024, 1, 2), date(2024, 6, 3))
        data = history([])
        data.sessions = sessions
        engine = api.Enhanced(enhanced, data)
        last = list(sessions.values())[-1]

        def observations():
            # 上行序列最后一天先出现一个孤立高点，四根后放量，检验完整计算链。
            price = 100
            for session in sessions.values():
                for i in range((session.close - session.open) // MINUTE):
                    stamp = session.open + i * MINUTE
                    spike = session == last and i == 0
                    surge = session == last and i >= 60
                    price += 0.08 if surge else 0.005
                    for symbol in (OTHER, SYMBOL):
                        obs = minute(stamp, price, symbol)
                        yield replace(obs, bar=replace(
                            obs.bar, high=price + (12 if spike else 0.005),
                            low=price - 0.005, volume=40 if surge else 10,
                        ))

        for batch in engine.stream.batches(observations()):
            rows = engine.evaluate_batch(batch)
            if not rows or engine.stream.now <= last.open:
                continue
            row = rows[OTHER]
            self.assertTrue(row["windows_ready"])
            self.assertTrue(row["checks"]["spy_filter"])
            if row["end"] < last.open + 75 * MINUTE:
                self.assertIsNone(row["pivot_target_long"])
                self.assertFalse(row["candidate"])
            if row["candidate"]:
                self.assertEqual(row["pivot_target_long"]["confirmed_at"], last.open + 75 * MINUTE)
                self.assertEqual(row["score_long"], rows[SYMBOL]["score_long"])
                candidate = engine.gates[OTHER].candidate
                engine.record_intent(candidate)
                self.assertIsNone(engine.gates[SYMBOL].signals.last_signal)
                break
        else:
            self.fail("预热后未产生预期的候选")


class TestTiming(unittest.TestCase):
    def setUp(self):
        self.boundary = NORMAL.open + 240 * MINUTE
        self.at = self.boundary + 15 * MINUTE
        self.rows = [minute(r.start, r.bar.close, symbol)
                     for r in source(FIRST) + source(NORMAL, 110)
                     for symbol in (SYMBOL, OTHER)]

    def test_htf_alignment_and_original_switch(self):
        data = history(self.rows)
        for at, expected in ((self.boundary, FIRST.close), (self.at, self.boundary)):
            row = api.explain(enhanced, data, OTHER, at)
            self.assertEqual(row["htf_end"], expected.isoformat())
            self.assertEqual(row["htf_end"], row["spy"]["htf_end"])
            self.assertLessEqual(row["htf_end"], row["start"])
        old = api.explain(enhanced, data, OTHER, self.at,
                          switches=api.Switches(previous_htf=False))
        self.assertEqual(old["htf_end"], FIRST.close.isoformat())
        self.assertEqual(old["spy"]["htf_end"], old["htf_end"])
        with self.assertRaises(ValueError):
            api.Enhanced(original, data)

    def test_prefix_order_and_future_revision(self):
        prefix = [r for r in self.rows if r.available_at <= self.at]
        expected = api.explain(enhanced, history(prefix), OTHER, self.at)
        rows = self.rows + [minute(self.at - MINUTE, 999, OTHER, delay=1)]
        rows.sort(key=lambda r: (r.available_at, r.symbol))
        self.assertEqual(api.explain(enhanced, history(rows), OTHER, self.at), expected)
        # 同批结果与逐时点重放相同，结束后不能用新行情重算旧决策。
        engine = api.Enhanced(enhanced, history(rows))
        for batch in engine.stream.batches(rows):
            result = engine.evaluate_batch(batch)
            if engine.stream.now == self.at:
                seen = result[OTHER]
        self.assertEqual(api._diagnostic(seen), {key: expected[key] for key in seen})

    def test_late_benchmark_and_no_catchup(self):
        rows = [r for r in self.rows if r.available_at != self.at or r.symbol != SYMBOL]
        rows.append(minute(self.at - MINUTE, 110, delay=1))
        rows.sort(key=lambda r: r.available_at)
        data = history(rows)
        row = api.explain(enhanced, data, OTHER, self.at)
        self.assertIsNone(row["spy"])
        self.assertIn("spy_missing", row["rejected"])
        engine = api.Enhanced(enhanced, data)
        for batch in engine.stream.batches(rows):
            result = engine.evaluate_batch(batch)
            if engine.stream.now == self.at + MINUTE:
                self.assertNotIn(SYMBOL, result)
                break
        else:
            self.fail("迟到批次未出现")

    def test_half_day_cutoff(self):
        rows = source(HALF)
        day_only = enhanced.model_copy(update={"allow_overnight": False})
        for cfg, at, allowed in (
            (enhanced, HALF.close, False), (enhanced, HALF.close - 15 * MINUTE, True),
            (day_only, HALF.close - 15 * MINUTE, False),
            (day_only, HALF.close - 30 * MINUTE, True),
        ):
            row = api.explain(cfg, history(rows), SYMBOL, at)
            self.assertEqual(row["checks"]["executable_today"], allowed)

    def test_cli_strict_json_visibility_and_missing_bar(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "sample.csv"
            frame(NORMAL).to_csv(path, index=False)
            args = ["explain", "--bars", str(path), "--timestamp", "start",
                    "--symbol", "spy.us", "--held", "--pending-entry",
                    "--disable", "simple_momentum", "--at"]
            output = StringIO()
            with redirect_stdout(output):
                cli.main(args + ["2024-07-02T09:45:00-04:00"])
            row = json.loads(output.getvalue())
            self.assertFalse(row["trading_writes_enabled"])
            self.assertEqual(row["action_coverage"], "no_action_file")
            self.assertFalse(row["switches"]["simple_momentum"])
            self.assertEqual(row["available_at"], (NORMAL.open + 15 * MINUTE).isoformat())
            self.assertIsNone(row["score_long"])
            self.assertIn("flat", row["rejected"])
            self.assertIn("no_pending_entry", row["rejected"])
            for name in ("net_long", "stop_source", "pivot_target_long", "original_momentum_long"):
                self.assertIn(name, row)
            output = StringIO()
            with redirect_stdout(output):
                cli.main(args + ["2024-07-02T09:44:00-04:00"])
            self.assertEqual(json.loads(output.getvalue())["rejected"], ["no_on_time_signal_bar"])
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                cli.main(args + ["2024-07-02T09:45:00"])
