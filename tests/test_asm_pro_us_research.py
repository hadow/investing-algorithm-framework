"""阶段 08 的工程验收。合成行情仅验证因果边界和核算，不作收益样本。"""

from contextlib import redirect_stderr
from datetime import date
from importlib import import_module
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import pandas as pd

from tests.test_asm_pro_us import PACKAGE
from tests.test_asm_pro_us_backtest import ONE, T, bt, candle, execution, ledger, plan
from tests.test_asm_pro_us_market import (
    FIRST, HALF, MINUTE, NORMAL, SYMBOL, cli, enhanced, events, frame, market, original, source,
)
from tests.test_asm_pro_us_universe import A, B, daily_cache, fixed, history, warm_minutes


data = import_module(f"{PACKAGE}.studies.history.research_data")
models = import_module(f"{PACKAGE}.studies.history.research_models")
stats = import_module(f"{PACKAGE}.studies.history.research_stats")
research = import_module(f"{PACKAGE}.studies.history.research")
universe = import_module(f"{PACKAGE}.strategy.universe")
FULL = next(m for m in models.MODELS if m.name == "full")


def inputs(rows, sessions):
    return data.Inputs(history(rows, (SYMBOL,), sessions), {}, {}, {}, {}, [])


class TestTiming(unittest.TestCase):
    def test_hourly_signal_does_not_take_simultaneous_trend(self):
        sessions = {s.date: s for s in (NORMAL, HALF)}
        tape = data.build_tape(inputs(source(NORMAL) + source(HALF), sessions), original, (60, 240))
        boundary = HALF.open + 3 * 60 * MINUTE
        self.assertEqual(tape.rows[boundary][SYMBOL, True]["htf_end"], NORMAL.close)
        self.assertEqual(tape.rows[HALF.close][SYMBOL, True]["start"], boundary)
        self.assertEqual(tape.rows[HALF.close][SYMBOL, True]["htf_end"], NORMAL.close)
        self.assertEqual(len(tape.rows), 7 + 4)

    def test_15_60_alignment_and_prefix(self):
        sessions = {NORMAL.date: NORMAL}
        rows = source(NORMAL)
        now = NORMAL.open + 75 * MINUTE
        full = data.build_tape(inputs(rows, sessions), original, (15, 60))
        prefix = data.build_tape(inputs(rows[:75], sessions), original, (15, 60))
        self.assertIsNone(full.rows[now - 15 * MINUTE][SYMBOL, True]["htf_end"])
        self.assertEqual(full.rows[now][SYMBOL, True]["htf_end"], now - 15 * MINUTE)
        self.assertIsNone(full.rows[now][SYMBOL, False]["htf_end"])
        for key in ("close", "htf_close", "htf_end", "signal_count", "higher_count"):
            self.assertEqual(prefix.rows[now][SYMBOL, True][key], full.rows[now][SYMBOL, True][key])

    def test_hourly_seed_no_future_or_partial_trend(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "seed.csv"
            candles = pd.concat([frame(FIRST).iloc[::60], frame(NORMAL).iloc[::60]])
            candles.drop(candles.index[0]).to_csv(path, index=False)
            seeds, _ = data.hourly_seed(path, {SYMBOL}, FIRST.date, NORMAL.date, {})
            self.assertEqual(len(seeds[60][SYMBOL]), 6)
            self.assertEqual(list(seeds[240][SYMBOL]), [FIRST.close])
            self.assertTrue(seeds[240][SYMBOL][FIRST.close].shortened)

    def test_spy_matches_original_and_detects_changed_score(self):
        tape = data.build_tape(inputs(source(NORMAL), {NORMAL.date: NORMAL}), original, (15, 240))
        scored = models.score_tape(tape, models.MODELS[0], original)
        self.assertEqual(models.check_original(tape, scored)["bars"], 26)
        scored[NORMAL.close][SYMBOL]["score_long"] = -1
        with self.assertRaisesRegex(ValueError, "首处分歧"):
            models.check_original(tape, scored)

    def test_no_future_members_or_fixed_pool_in_rolling(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            types = path / "types.csv"
            members = path / "members.csv"
            types.write_text("symbol,asset,group\nAAA.US,stock,a\nBBB.US,stock,b\nSPY.US,etf,c\n")
            members.write_text("universe,Date,symbol\nrolling,2024-07-02,AAA.US\n"
                               "fixed,2024-07-02,BBB.US\nrolling,2024-07-02,SPY.US\n"
                               "rolling,2024-07-03,BBB.US\n")
            result = data.rolling_members(members, types, {A, B, SYMBOL})
            self.assertEqual(set(result.visible(NORMAL.date, FIRST.close)), {A})
            self.assertEqual(set(result.visible(HALF.date, NORMAL.close)), {B})
            self.assertFalse(result.visible(FIRST.date, FIRST.open))

    def test_required_isolation_between_periods(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "bars.csv"
            frame(NORMAL).to_csv(path, index=False)
            args = SimpleNamespace(start=FIRST.date, trade_date=NORMAL.date, train_end=NORMAL.date,
                                   validation=HALF.date, end=HALF.date, bars=path, timestamp="start",
                                   actions=None, membership=None, stocks=None)
            with self.assertRaisesRegex(ValueError, "隔离"):
                data.load_inputs(args, enhanced)

    def test_research_cannot_enable_broker(self):
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            cli.main(["research", "--source", "longbridge"])


class TestResearchAccounts(unittest.TestCase):
    def test_r1_spy_controls_remain_fixed(self):
        disabled = enhanced.model_copy(update={"spy_trend_filter": False, "min_rr": 1.3})
        with patch.object(research, "load_config", side_effect=[original, disabled]), \
                patch.object(research, "load_inputs", side_effect=ValueError("到此为止")) as read, \
                self.assertRaisesRegex(ValueError, "到此为止"):
            research.run(SimpleNamespace())
        self.assertTrue(read.call_args.args[1].spy_trend_filter)
        self.assertIsNone(read.call_args.args[1].two_stage)
        self.assertIsNone(read.call_args.args[1].spread)
        self.assertEqual(read.call_args.args[1].min_rr, 1.8)
        self.assertEqual(disabled.min_rr, 1.3)
        self.assertFalse(disabled.spy_trend_filter)

    def test_factor_only_switches_and_cost_before_score(self):
        for model in models.MODELS[1:6]:
            self.assertEqual(sum(model.switches.model_dump().values()), 1)
            self.assertTrue(getattr(model.switches, model.name))
            self.assertFalse(model.rank or model.split or model.intent_clock)
        self.assertEqual(len(models.MODELS), 11)
        row = dict(close=100, stop_long=98, resistance_long=103.6,
                   stop_short=102, resistance_short=96)
        zero = row.copy()
        rr = models.switches("resistance_rr")
        models.factors(zero, rr, enhanced.model_copy(update={"fee_bps": 0.0}))
        models.factors(row, rr, enhanced)
        self.assertFalse(zero["net_long"]["reason"])
        self.assertEqual(row["net_long"]["reason"], "rr_below_min")
        self.assertLess(row["rr_score_long"], zero["rr_score_long"])

    def test_cycle_fees_targets_and_open_trade_exclusion(self):
        book = ledger.Ledger(ONE)
        book.session(FIRST)
        sim = execution.Execution(book)
        book.reserve(plan(), T, 100000)
        sim.open_minute(T, {A: 100})
        sim.close_minute(T + MINUTE, {A: candle(T, 100, 99, 105, 103)})
        self.assertFalse(stats.cycles(book.log))
        sim.open_minute(T + MINUTE, {A: 99})
        trade, = stats.cycles(book.log)
        self.assertEqual(trade["fills"], 4)
        self.assertAlmostEqual(trade["net"], 49 * 2 + 49 * 4 - 50 - book.fees)
        self.assertAlmostEqual(trade["net"], book.cash - 100000)
        self.assertAlmostEqual(trade["r_multiple"], trade["net"] / 296)
        self.assertEqual(trade["holding_minutes"], 1)

    def test_display_only_targets_and_cash_dividend(self):
        book = ledger.Ledger(ONE)
        book.session(FIRST)
        sim = execution.Execution(book, split_targets=False)
        book.reserve(plan(), T, 100000)
        sim.open_minute(T, {A: 100})
        sim.close_minute(T + MINUTE, {A: candle(T, 100, 99, 105, 103)})
        self.assertEqual(book.positions[A].shares, 148)
        action = import_module(f"{PACKAGE}.data.actions")
        book.session(NORMAL, [action.ActionEvent(NORMAL.open, action.CorporateAction(
            A, NORMAL.date, split_ratio=2, cash_dividend=1, pay_date=HALF.date))])
        book.exit(A, NORMAL.open, "score")
        sim.open_minute(NORMAL.open, {A: 51})
        trade, = stats.cycles(book.log)
        self.assertTrue(trade["overnight"])
        self.assertAlmostEqual(trade["net"], book.equity - 100000)
        self.assertAlmostEqual(trade["net"], 592 - book.fees)

    def test_paired_blocks_preserve_dates_and_zero_interval(self):
        days = [dict(date=str(i), daily_return=i / 1000) for i in range(12)]
        report = dict(daily=days)
        self.assertEqual(stats.paired(report, report)["interval"], [0, 0])
        self.assertTrue(stats.paired(report, report)["includes_zero"])
        sample = stats.block_indices(12)[0]
        self.assertEqual(list(sample[:5]), list(range(sample[0], sample[0] + 5)))
        with self.assertRaises(ValueError):
            stats.paired(report, dict(daily=days[::-1]))

    def test_drawdown_pf_and_empty_sample(self):
        report = stats.curve(100, [dict(date="a", equity=90), dict(date="b", equity=99)],
                             [0.1, 0.3], 50, 1)
        self.assertAlmostEqual(report["max_drawdown"], 0.1)
        self.assertAlmostEqual(report["sharpe"], 0)
        self.assertAlmostEqual(report["mean_exposure"], 0.2)
        self.assertIsNone(stats.summary([])["expectancy"])
        self.assertIsNone(stats.summary([])["pf"])
        trades = [dict(net=v, r_multiple=v / 2, holding_minutes=1) for v in (2, 4, -3)]
        self.assertEqual(stats.summary(trades)["pf"], 2)

    def test_passive_never_uses_current_weight(self):
        sessions = [NORMAL, HALF]
        tape = data.build_tape(inputs(source(NORMAL) + source(HALF),
                                      {s.date: s for s in sessions}), original, (15, 240))
        report = stats.passive(tape, sessions, 100000, 3, [0.1, 1])
        self.assertEqual(report["daily"][0]["exposure"], 0)
        self.assertAlmostEqual(report["costs"], 3)
        self.assertEqual(report, stats.passive(tape, sessions, 100000, 3, [0.1, 0]))

    def test_removing_best_three_keeps_losing_trades(self):
        trades = [dict(entry_id=str(i), net=value, holding_minutes=1, r_multiple=value / 2)
                  for i, value in enumerate([2, 4, -3, 0, 5, 1])]
        self.assertEqual(stats.without_top_three(trades)["net"], -2)
        self.assertEqual(stats.without_top_three(trades[:3])["removed"], 2)
        self.assertEqual(stats.without_top_three(trades[:3])["net"], -3)

    def test_all_models_scenarios_and_separate_windows(self):
        sessions = {s.date: s for s in (FIRST, NORMAL, HALF)}
        dataset = inputs(source(FIRST) + source(NORMAL) + source(HALF), sessions)
        dataset.windows = {"train": (FIRST.date, FIRST.date), "validation": (HALF.date, HALF.date)}
        tape = data.build_tape(dataset, original, (15, 240))
        records = list(research.matrix(dataset, {False: original, True: enhanced}, (15, 240), tape))
        self.assertIn("spy_check", records[0])
        matrix = records[1:]
        self.assertEqual(len(matrix), 64)
        self.assertEqual({r["fee_bps"] for r in matrix}, {0, 1, 3, 5})
        self.assertEqual({r["delay_minutes"] for r in matrix}, {0, 1})
        self.assertEqual({r["overnight"] for r in matrix}, {True, False})
        self.assertEqual(len(matrix[0]["models"]), 13)
        self.assertEqual(matrix[0]["models"]["full"]["entries"], 0)
        self.assertEqual(matrix[-1]["models"]["original"]["daily"][0]["date"], str(HALF.date))

    def test_full_strategy_exactly_replays_shared_ledger(self):
        sessions = market.xnys_sessions(date(2024, 1, 2), date(2024, 6, 3))
        last = list(sessions.values())[-1]
        names = (A, B, SYMBOL)
        loaded = history(list(warm_minutes(sessions, names)), names, sessions)
        daily = daily_cache([A, B], sessions)
        expected = bt.backtest(ONE, loaded, fixed(A, B), last.date, last.date, daily=daily)
        clock = events.MarketStream(ONE, sessions)
        previous = list(sessions.values())[:-1]
        clock.advance(previous[-1].close)
        pool = universe.freeze(ONE, last.date, previous, fixed(A, B), clock, daily)
        dataset = data.Inputs(loaded, {}, {}, {last.date: pool}, {}, [])
        tape = data.build_tape(dataset, original, (15, 240))
        scores = models.score_tape(tape, FULL, ONE)
        trial = models.Trial(ONE, FULL, 0, "portfolio").play(tape, scores, [last], 15, dataset.pools)
        self.assertTrue(expected["counts"]["candidates"])
        self.assertEqual(trial.book.log, expected["events"])
        self.assertEqual(trial.book.snapshot(), expected["final"])
