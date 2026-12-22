"""阶段 03。确定性手算和时序夹具，不作为外部平台或收益对照。"""

from contextlib import redirect_stderr, redirect_stdout
import csv
from dataclasses import replace
from datetime import timedelta
from importlib import import_module
from io import StringIO
import math
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from tests.test_asm_pro_us import PACKAGE
from tests.test_asm_pro_us_market import (
    DAY, FIRST, MINUTE, NORMAL, SESSIONS, SYMBOL, actions, cli, enhanced,
    events, frame, market, minute, original, source,
)


ind = import_module(f"{PACKAGE}.strategy.indicators")
structure = import_module(f"{PACKAGE}.strategy.structure")
signals = import_module(f"{PACKAGE}.strategy.signals")
api = import_module(f"{PACKAGE}.strategy.original")


def bar(i, price=100, *, high=None, low=None, volume=10):
    start = FIRST.open + 15 * i * MINUTE
    return market.Bar(
        SYMBOL, start, start + 15 * MINUTE, price, price + 1 if high is None else high,
        price - 1 if low is None else low, price, volume, available_at=start + 15 * MINUTE,
    )


def sample(long, short, close=100):
    return dict(score_long=long, score_short=short, trend_long=45, momentum_long=45,
                trend_short=45, momentum_short=45, rr_long=1.2, rr_short=1.2,
                regime="balanced", htf_aligned_long=True, htf_aligned_short=True,
                close=close, end=NORMAL.close, stop_long=98, stop_short=102,
                atr_safe=1, trail_long=97, trail_short=103)


class TestIndicators(unittest.TestCase):
    def test_wilder_seeds_and_ema(self):
        model = ind.Factors(0.01)
        rows = [model.update(bar(i, 100 + i)) for i in range(35)]
        self.assertEqual(rows[0]["ema21"], 100)
        self.assertAlmostEqual(rows[1]["ema21"], 100 + 1 / 11)
        self.assertTrue(math.isnan(rows[12]["atr"]))
        self.assertEqual(rows[0]["atr_safe"], 1)
        self.assertEqual(rows[13]["atr"], 2)
        self.assertTrue(math.isnan(rows[13]["rsi"]))
        self.assertEqual(rows[14]["rsi"], 100)
        self.assertEqual(rows[14]["plus_di"], 50)
        self.assertTrue(math.isnan(rows[26]["adx"]))
        self.assertEqual(rows[27]["adx"], 100)
        self.assertEqual(rows[34]["er34"], 1)
        self.assertEqual(rows[34]["regime"], "trend")
        self.assertAlmostEqual(rows[5]["roc5"], 5)
        self.assertAlmostEqual(rows[19]["bbw20"], 4 * math.sqrt(33.25) / 109.5)
        ema = ind.EMA(3)
        self.assertEqual(ema.update(50), 50)
        self.assertTrue(math.isnan(ema.update(math.nan)))
        self.assertEqual(ema.update(70), 60)

    def test_equal_moves_zero_variance_and_no_volume(self):
        model = ind.Factors(0.01)
        for i in range(40):
            data = model.update(bar(i, high=101 + i, low=99 - i, volume=None))
        self.assertEqual((data["plus_di"], data["minus_di"], data["adx"]), (0, 0, 0))
        self.assertEqual((data["hist_std"], data["hist_z"], data["er34"]), (0, 0, 0))
        self.assertEqual(data["participation"], 55)
        expected = 30 + 24 * 0.3 / 2.1 + 20 * 0.5 / 3.3 + 16 * 0.2 + 5
        self.assertAlmostEqual(data["momentum_long"], expected)
        zero = model.update(bar(40, volume=0))
        self.assertEqual(zero["volume_ratio"], 1)
        self.assertNotEqual(zero["participation"], 55)
        flat = ind.Factors(0.01)
        for i in range(35):
            data = flat.update(bar(i, high=100, low=100))
        self.assertEqual(data["atr_safe"], 0)
        self.assertTrue(math.isnan(data["slope"]))
        self.assertEqual(data["body_pct"], 0)

    def test_volume_proxy_and_current_bar_in_mean(self):
        model = ind.Factors(0.01)
        for i in range(33):
            model.update(bar(i))
        row = model.update(replace(bar(33, volume=20), open=99))
        self.assertEqual(row["signed_volume_proxy"], 20)
        self.assertAlmostEqual(row["proxy_norm"], (20 - 20 / 21) / (220 / 21))
        self.assertAlmostEqual(row["volume_ratio"], 20 * 34 / 350)

    def test_regime_boundaries(self):
        self.assertEqual(ind.regime(20, 0.22, 1), ("trend", 100, 1.05))
        self.assertEqual(ind.regime(16, 0.17, 0.949), ("chop", 25, 0.65))
        self.assertEqual(ind.regime(16, 0.17, 0.95), ("balanced", 60, 0.9))

    def test_weighting_alignment_and_ema3(self):
        scores = signals.Scores(original.weights)
        row = sample(0, 0)
        row.update(htf_ema55=101, htf_ema200=100, htf_close=102, htf_adx=35,
                   regime_factor=1.05, structure_long=60, structure_short=60,
                   participation=50, rr_score_long=40, rr_score_short=40)
        scores.update(row)
        base = 45 * 0.56 + 60 * 0.22 + 50 * 0.1 + 40 * 0.12
        first = (base * 0.82 + 100 * 0.18) * 1.05
        second = (base * 0.82 + 35 * 0.18) * 1.05
        self.assertAlmostEqual(row["score_long"], first)
        self.assertAlmostEqual(row["score_short"], second)
        row["htf_close"] = 101
        scores.update(row)
        self.assertAlmostEqual(row["score_long"], (first + second) / 2)


class TestStructure(unittest.TestCase):
    def test_right_four_equal_pivots_and_bos(self):
        model = structure.Structure()
        rows = [model.update(bar(i, high=105 if i in (3, 4) else 101,
                                 low=95 if i in (3, 4) else 99), 2) for i in range(9)]
        self.assertTrue(all(r["pivot_high"] is None and r["pivot_low"] is None
                            for r in rows[:8]))
        self.assertEqual((rows[8]["pivot_high"], rows[8]["pivot_low"]), (105, 95))
        self.assertEqual(rows[8]["pivot_high_end"], bar(4).end)
        self.assertEqual(rows[8]["pivot_high_confirmed"], bar(8).end)
        self.assertFalse(model.update(bar(9, 105), 2)["bos_long"])
        self.assertTrue(model.update(bar(10, 106), 2)["bos_long"])
        self.assertFalse(model.update(bar(11, 107), 2)["bos_long"])
        self.assertTrue(model.update(bar(12, 94), 2)["bos_short"])

    def test_sweep_preceding_seventeen(self):
        model = structure.Structure()
        model.update(bar(0, high=110, low=90), 2)
        for i in range(1, 18):
            model.update(bar(i), 2)
        row = model.update(bar(18, low=98, high=102), 2)
        self.assertTrue(row["sweep_long"] and row["sweep_short"])
        self.assertEqual(row["prior_low17"], 99)
        self.assertEqual(row["prior_high17"], 101)
        self.assertFalse(model.update(bar(19, low=98), 2)["sweep_long"])

    def test_cluster_before_clamp_and_ties(self):
        pivot = structure.Pivot(106, FIRST.open, FIRST.close)
        nearer = replace(pivot, price=102)
        levels = [pivot] * 6 + [nearer] * 6
        self.assertEqual(structure.zone(levels, 100, 1, 1), (nearer, 100))
        self.assertEqual(structure.zone([pivot], 100, 1, 1), (pivot, 18))
        tied = replace(pivot, confirmed_at=NORMAL.close)
        self.assertIs(structure.zone([pivot, tied], 100, 1, 1)[0], pivot)
        self.assertEqual(structure.zone([pivot], 99, 1, 1), (None, 0))
        model = structure.Structure()
        for i in range(300):
            model.update(bar(i, high=102 + i if i % 10 == 4 else 101), 2)
        self.assertEqual(len(model.highs), 24)
        self.assertEqual(model.highs[0].price, 166)

    def test_tp2_rr_and_tp1_cap(self):
        for d in (1, -1):
            for gap in (1, 3, 6):
                r = structure.risk(100, 1, d, 100 - d * gap, 100 + d * 0.5, 100)
                self.assertAlmostEqual(r["risk_distance"], max(1.4, gap + 0.35))
                self.assertAlmostEqual(r["rr"], 2)
                self.assertAlmostEqual(r["tp1_candidate"], 100 + d * 0.45)
                self.assertAlmostEqual(r["rr_score"], 100 * 1.1 / 2.6)
        self.assertEqual(structure.risk(100, 0, 1, None, None, 100)["rr"], 0)

class TestSignals(unittest.TestCase):
    def test_cross_and_edge(self):
        for previous, score, other, expected in (
            (66, 67, 58, 1), (66, 67, 59, 0), (67, 68, 50, 0), (66, 66.99, 40, 0),
        ):
            gate = signals.Signals(1.2)
            gate.update(sample(previous, 50), 0)
            self.assertEqual(gate.update(sample(score, other), 1), expected)

    def test_acceleration_and_confidence(self):
        for previous, other, fired, strong in (
            (78, 50, 0, False), (77.99, 55, 1, False), (77, 54, 1, True),
        ):
            gate = signals.Signals(1.2)
            gate.update(sample(previous, 60), 0)
            row = sample(80, other)
            self.assertEqual(gate.update(row, 1), fired)
            self.assertEqual(row["strong_long"], strong)

    def test_shared_cooldown_and_short_mirror(self):
        for distance in (5, 6):
            gate = signals.Signals(1.2)
            gate.update(sample(60, 60), 0)
            self.assertEqual(gate.update(sample(67, 50), 1), 1)
            for i in range(2, 1 + distance):
                gate.update(sample(55, 55), i)
            row = sample(45, 80)
            self.assertEqual(gate.update(row, 1 + distance), -1 if distance == 6 else 0)
            self.assertEqual(row["bars_since_signal"], distance)
            self.assertEqual(row["strong_short"], distance == 6)

    def test_filters_do_not_defer_cross(self):
        for key, value in (("trend_long", 44.99), ("momentum_long", 44.99),
                           ("rr_long", 1.199), ("regime", "chop"),
                           ("htf_aligned_long", False)):
            gate = signals.Signals(1.2)
            gate.update(sample(60, 50), 0)
            row = sample(70, 50)
            row[key] = value
            self.assertEqual(gate.update(row, 1), 0)
            self.assertEqual(gate.update(sample(71, 50), 2), 0)
            self.assertIsNone(gate.last_signal)

    def test_map_overwrites_and_same_bar_exit(self):
        chart = signals.TradeMap()
        first = sample(70, 40)
        first["trail_long"] = 99
        chart.update(first, 1)
        self.assertEqual(first["map_tp1"], 102)
        again = sample(82, 40, close=101)
        chart.update(again, 1)
        self.assertTrue(again["same_side_overwrite"])
        self.assertEqual(again["map_entry"], 101)
        self.assertEqual(again["active_trail"], 99)
        reverse = sample(40, 85)
        chart.update(reverse, -1)
        self.assertTrue(reverse["reverse_overwrite"])
        self.assertEqual(reverse["checked_trail"], 99)
        self.assertTrue(reverse["same_bar_exit"] and reverse["exit_short"])
        self.assertEqual(reverse["exit_reason"], "trail")
        self.assertEqual(reverse["map_side"], -1)
        self.assertEqual(reverse["active_side"], 0)
        self.assertIsNone(reverse["active_trail"])
        direct = sample(70, 40)
        direct["trail_long"] = 100
        chart.update(direct, 1)
        self.assertTrue(direct["same_bar_exit"] and direct["exit_long"])

    def test_close_only_exits_and_targets_display_only(self):
        for close, own, other, reason in (
            (106, 60, 64, ""), (98, 60, 40, "stop"), (100, 48, 40, "score"),
            (100, 60, 64.01, "opposing_score"),
        ):
            chart = signals.TradeMap()
            chart.update(sample(70, 50), 1)
            row = sample(own, other, close)
            chart.update(row, 0)
            self.assertEqual(row["exit_reason"], reason)


def history(rows, records=None):
    key = market.CacheKey(SYMBOL, "raw", market.NY.key, "XNYS.regular", "start")
    return market.History(SESSIONS, (key,), rows, {}, records)


class TestSignalDump(unittest.TestCase):
    def test_higher_ema_ignores_newly_closed_tail(self):
        # 首日两个高周期及第二日首段的终值为 100、110、120。末段改价
        # 不得影响第二日收盘时引用的高周期 EMA，短尾在首日已计入。
        before = source(FIRST)[:240] + source(FIRST, 110)[240:]
        before += source(NORMAL, 120)[:240]
        one = list(api.signal_rows(original, history(before + source(NORMAL, 140)[240:])))
        two = list(api.signal_rows(original, history(before + source(NORMAL, 500)[240:])))
        self.assertEqual(one[:42], two[:42])
        self.assertEqual(one[-1]["htf_ema55"], two[-1]["htf_ema55"])
        second = 100 + 10 / 28
        self.assertAlmostEqual(one[41]["htf_ema55"], second)
        self.assertAlmostEqual(one[-1]["htf_ema55"], second + (120 - second) / 28)
        self.assertEqual(one[-1]["htf_close"], 120)
        self.assertNotEqual(one[-1]["ema21"], two[-1]["ema21"])

    def test_prefix_future_action_and_reference(self):
        past = source(FIRST)
        future = source(NORMAL, 50)
        records = {DAY: {SYMBOL: actions.CorporateAction(SYMBOL, DAY, split_ratio=2)}}
        prefix = list(api.signal_rows(original, history(past)))
        both = list(api.signal_rows(original, history(past + future, records)))
        self.assertEqual(both[:26], prefix)
        self.assertEqual(prefix[-1]["htf_close"], 100)
        self.assertEqual(both[26]["htf_close"], 50)
        self.assertAlmostEqual(both[26]["ema21"], 50)
        self.assertEqual(both[26]["volume_mean21"], (20 * 300 + 150) / 21)
        self.assertTrue(all(not row["windows_ready"] for row in both))
        for row in both:
            if row["htf_end"]:
                self.assertLessEqual(row["htf_end"], row["start"])
                self.assertLessEqual(row["htf_available_at"], row["end"])
        self.assertEqual(both[42]["htf_end"], FIRST.close)
        self.assertEqual(both[-1]["htf_end"], NORMAL.open + 240 * MINUTE)

    def test_no_retroactive_signals_or_cross_symbol_state(self):
        data = source(FIRST) + source(NORMAL)
        single = list(api.signal_rows(original, history(data)))
        revised = data + [minute(FIRST.open, 250, delay=2000)]
        self.assertEqual(list(api.signal_rows(original, history(revised))), single)
        pair = history([r for row in data for r in (row, minute(row.start, 70, "QQQ.US"))])
        pair.keys += (replace(pair.keys[0], symbol="QQQ.US"),)
        multi = list(api.signal_rows(original, pair))
        self.assertEqual([row for row in multi if row["symbol"] == SYMBOL], single)
        self.assertEqual(len(multi), 2 * len(single))

    def test_delayed_does_not_backdate_or_use_current_higher(self):
        rows = source(NORMAL)
        late = minute(rows.pop(0).start, 103, delay=255)
        rows.insert(255, late)
        emitted = list(api.signal_rows(original, history(rows)))
        self.assertEqual(len(emitted), 25)
        self.assertEqual(emitted[0]["start"], NORMAL.open + 15 * MINUTE)
        self.assertEqual(emitted[15]["ema21"], 100)
        self.assertEqual(emitted[-1]["htf_end"], NORMAL.open + 240 * MINUTE)
        self.assertEqual(emitted[-1]["htf_available_at"], late.available_at)

    def test_cli_missing_volume_and_csv(self):
        with TemporaryDirectory() as tmp:
            src = Path(tmp) / "input.csv"
            dst = Path(tmp) / "signals.csv"
            table = frame(NORMAL)
            table.loc[1, "Volume"] = math.nan
            table.to_csv(src, index=False)
            args = ["signal-dump", "--timestamp", "start", "--bars", str(src),
                    "--output", str(dst)]
            with redirect_stdout(StringIO()):
                cli.main(args)
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                cli.main(args)
            with dst.open(encoding="utf-8", newline="") as file:
                rows = list(csv.DictReader(file))
            self.assertEqual(len(rows), 26)
            self.assertEqual(rows[0]["volume"], "")
            self.assertEqual(float(rows[0]["participation"]), 55)
            self.assertEqual(float(rows[1]["volume"]), 150)
            self.assertEqual(rows[0]["variant"], "original")
            self.assertEqual(rows[0]["score_long"], "")
            self.assertIn("rr_score_short", rows[0])
            self.assertIn("exit_reason", rows[0])
            strict = market.read_history([src], timestamp="start")
            self.assertEqual(strict.quality[SYMBOL]["invalid"], 1)

    def test_invalid_config_or_empty_output(self):
        with self.assertRaises(ValueError):
            list(api.signal_rows(enhanced, history([])))
        with self.assertRaises(ValueError):
            api.write_dump([], StringIO())

    def test_warmup_and_per_bar_vs_batch(self):
        sessions = market.xnys_sessions(DAY, DAY + timedelta(days=165))
        model = api.Original(original, SYMBOL)
        stream = events.MarketStream(original, sessions)
        seen = []
        for i, session in enumerate(sessions.values()):
            for row in source(session, 100 + i):
                for event in stream.advance(row.available_at, [row]):
                    item = model.on_event(stream, event)
                    if item is not None:
                        seen.append(item)
        self.assertTrue(any(r["windows_ready"] for r in seen))
        self.assertFalse(any(r["long_after_warmup"] for r in seen if r["higher_count"] < 200))
        self.assertTrue(any(r["htf_aligned_long"] and r["htf_adx"] == 100 for r in seen))
        self.assertTrue(any(r["score_long"] is not None for r in seen))
        partial = history(source(FIRST) + source(NORMAL, 101)[:300])
        expected = list(api.signal_rows(original, partial))
        stream = events.MarketStream(original, SESSIONS)
        model = api.Original(original, SYMBOL)
        individual = []
        for row in partial.observations:
            for event in stream.advance(row.available_at, [row]):
                result = model.on_event(stream, event)
                if result is not None:
                    individual.append(result)
        self.assertEqual(individual, expected)
        self.assertTrue(any(row["score_long"] is not None for row in expected))
