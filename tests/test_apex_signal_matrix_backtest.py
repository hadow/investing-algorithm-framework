from dataclasses import replace
from datetime import date, time
import importlib
import unittest

import pandas as pd


bt = importlib.import_module(
    "examples.algorithm_examples.strategies_showcase.29_apex_signal_matrix_pro.backtest")
engine = importlib.import_module(
    "examples.algorithm_examples.strategies_showcase.29_apex_signal_matrix_pro.engine")
pullback = importlib.import_module(
    "examples.algorithm_examples.strategies_showcase.29_apex_signal_matrix_pro.pullback")


class TestApexBacktest(unittest.TestCase):
    def test_half_day_and_daylight_saving_aggregation(self):
        sessions = pd.DataFrame({"Date": ["2026-07-02", "2026-11-27"], "Close": ["16:00", "13:00"]})
        grid = bt.session_grid(sessions, 5)
        days = list(grid.day.unique())
        full, half = (grid.loc[grid.day == day] for day in days)
        self.assertEqual((len(full), len(half)), (78, 42))
        self.assertEqual(full.index[0], pd.Timestamp("2026-07-02 13:30Z"))
        self.assertEqual(half.index[0], pd.Timestamp("2026-11-27 14:30Z"))
        self.assertEqual(half.higher_end.iloc[-1], pd.Timestamp("2026-11-27 18:00Z"))
        candles = pd.DataFrame({"Open": 100., "High": 102., "Low": 98., "Close": 101.,
                                "Volume": 1_000.}, index=grid.index)
        frame, higher, _ = bt._prepare(candles, grid, bt.Settings())
        self.assertEqual((len(frame), len(higher)), (11, 3))
        self.assertEqual(frame.loc[half.base.iloc[-1], "Volume"], 6_000)
        fast = bt.session_grid(sessions, 5, signal_minutes=30)
        fast_frame, fast_higher, _ = bt._prepare(candles, fast, bt.Settings())
        self.assertEqual((len(fast_frame), len(fast_higher)), (20, 3))
        self.assertEqual(fast_higher.tolist(), higher.tolist())
        with self.assertRaises(ValueError):
            bt.session_grid(sessions, 60, signal_minutes=30)
        with self.assertRaisesRegex(ValueError, "required bars missing"):
            bt._prepare(candles.iloc[1:], grid, bt.Settings())

    def test_entry_and_exit_are_filled_at_following_open(self):
        idx = pd.to_datetime(["2026-07-02 17:30Z", "2026-07-02 18:30Z", "2026-07-02 19:30Z",
                              "2026-07-06 13:30Z", "2026-07-06 14:30Z"], utc=True)
        frame = self._frame(idx)
        frame["Open"] = [100., 101., 103., 81., 82.]
        frame["Close"] = [100., 103., 88., 82., 83.]
        frame["Low"] = [95., 75., 80., 80., 80.]
        frame["signal_long"] = [True, False, False, False, False]
        frame.loc[idx[2], "base_end"] = pd.Timestamp("2026-07-02 20:00Z")
        params = bt.Parameters(selection="fixed", min_room=.5)
        trades, equity, opened, skipped = bt.replay(
            {"TEST.US": frame}, {}, date(2026, 7, 2), date(2026, 7, 6), bt.Settings(), params)
        self.assertTrue(opened.empty)
        self.assertFalse(skipped)
        trade = trades.iloc[0]
        self.assertEqual(trade.entry_time, idx[1])
        self.assertEqual(trade.exit_signal_close_time, pd.Timestamp("2026-07-02 20:00Z"))
        self.assertEqual(trade.exit_time, idx[3])
        self.assertEqual(trade.reason, "stop")
        self.assertAlmostEqual(trade.entry_price, 101 * 1.0002)
        self.assertAlmostEqual(trade.exit_price, 81 * .9998)
        self.assertAlmostEqual(equity.equity.iloc[-1] - params.capital, trade.net_pnl)

    def test_overnight_entries_and_gaps_are_rejected(self):
        idx = pd.to_datetime(["2026-07-02 18:30Z", "2026-07-02 19:30Z",
                              "2026-07-06 13:30Z"], utc=True)
        frame = self._frame(idx)
        frame.Open = [100., 121., 102.]
        frame.signal_long = [True, True, False]
        trades, _, opened, skipped = bt.replay(
            {"TEST.US": frame}, {}, date(2026, 7, 2), date(2026, 7, 6),
            bt.Settings(), bt.Parameters(selection="fixed"))
        self.assertTrue(trades.empty and opened.empty)
        self.assertEqual(dict(skipped), {"opening_price_outside_bracket": 1, "expired_entry": 1})

    def test_short_mark_and_fees(self):
        idx = pd.date_range("2026-07-02 13:30Z", periods=2, freq="h")
        frame = self._frame(idx)
        frame.Close = [100., 95.]
        frame.signal_short = [True, False]
        params = bt.Parameters(selection="fixed", side="short")
        trades, equity, opened, _ = bt.replay(
            {"TEST.US": frame}, {}, date(2026, 7, 2), date(2026, 7, 2), bt.Settings(), params)
        self.assertTrue(trades.empty)
        pos = opened.iloc[0]
        self.assertEqual(pos.direction, -1)
        self.assertAlmostEqual(pos.marked_net_pnl, pos.shares * (pos.entry_price - 95) - pos.entry_fee)
        self.assertAlmostEqual(equity.equity.iloc[-1] - params.capital, pos.marked_net_pnl)

    def test_ranked_entries_compete_for_available_portfolio_slot(self):
        idx = pd.date_range("2026-07-02 13:30Z", periods=2, freq="h")
        frame = self._frame(idx)
        frame.signal_long = [True, False]
        day = idx[0].date()
        members = {day: {("A.US", "long"): 2, ("B.US", "long"): 1}}
        _, _, opened, skipped = bt.replay({"A.US": frame, "B.US": frame}, members, day, day,
                                          bt.Settings(), bt.Parameters(max_positions=1))
        self.assertEqual(opened.symbol.tolist(), ["B.US"])
        self.assertEqual(dict(skipped), {"portfolio_slots": 1})

    def test_selection_uses_only_the_prior_session(self):
        days = pd.bdate_range("2026-05-04", periods=21, tz="UTC")
        source = self._frame(days)
        turnover = pd.DataFrame({"A.US": 35_000_000., "B.US": 60_000_000.}, index=days.date)
        turnover.iloc[-1] = [5e8, 0]
        frames = {"A.US": source.copy(), "B.US": source.copy()}
        frames["A.US"].loc[days[-1], "score_long"] = 100.
        params = replace(bt.Parameters(), pool_size=1)
        pool, records = bt._selections(frames, turnover, bt.Settings(), params, ("long",))
        self.assertEqual(pool[days[-1].date()], {("B.US", "long"): 1})
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["selected_from"], days[-2].date())
        self.assertEqual(records[0]["turnover_20d"], 60_000_000.)

    def test_rolling_pool_uses_only_preceding_bar_and_prior_day_turnover(self):
        days = pd.bdate_range("2026-05-04", periods=21, tz="UTC")
        following = days[-1] + pd.Timedelta(hours=1)
        index = days.append(pd.DatetimeIndex([following]))
        frames = {symbol: self._frame(index) for symbol in ("A.US", "B.US")}
        frames["A.US"].loc[days[-1], "score_long"] = 99.
        turnover = pd.DataFrame({"A.US": 35_000_000., "B.US": 60_000_000.}, index=days.date)
        turnover.iloc[-1] = [0, 0]
        params = bt.Parameters(pool_size=1, selection="rolling")
        pools, rows = bt._selections(frames, turnover, bt.Settings(), params, ("long",))
        self.assertEqual(pools[days[-1]], {("B.US", "long"): 1})
        self.assertEqual(pools[following], {("A.US", "long"): 1})
        self.assertTrue(all(row["observed_at"] <= row["active_from"] for row in rows))
        self.assertEqual(rows[-1]["turnover_20d"], 35_000_000.)

    def test_qualified_cross_rearms_when_session_first_allows_signal(self):
        index = pd.date_range("2026-07-02 13:30Z", periods=3, freq="h")
        frame = pd.DataFrame(
            {"Close": [100., 101., 102.], "adx": 25., "participation": 90.}, index=index,
        )
        for side, score in (("long", 90.), ("short", 30.)):
            for factor in ("trend", "momentum", "structure", "risk"):
                frame[f"{factor}_{side}"] = score
            frame[f"rr_{side}"] = 2.
        cfg = bt.Settings(use_htf=False, avoid_chop=False, smooth=1, session=(time(10, 30), time(16)))
        engine._scores(frame, cfg)
        self.assertEqual(frame.candidate_long.tolist(), [False, False, False])
        engine._scores(frame, replace(cfg, entry_trigger="qualified_cross"))
        self.assertEqual(frame.candidate_long.tolist(), [False, True, False])

    def test_pullback_confirmation_requires_a_recent_unbroken_setup(self):
        index = pd.date_range("2026-07-02 13:30Z", periods=8, freq="h")
        frame = self._frame(index)
        frame["Close"] = [100.5, 99.5, 101.0, 101.3, 99., 97., 100.7, 101.1]
        frame["Open"] = [100., 100., 100.2, 101., 100., 98., 100.1, 100.8]
        frame["High"] = [100.7, 101.1, 101.1, 101.4, 100.2, 98.2, 101., 101.2]
        frame["ema_fast"], frame["ema_mid"], frame["atr"] = 100., 98., 1.
        frame["bias"], frame["filter_long"], frame["trend_long"] = 1, True, 75.
        frame["momentum_long"], frame["rr_long"] = 55., 2.
        cfg = bt.Settings()
        touch, reclaim = pullback._setup(frame, cfg, "long", 62, require_break=False)
        _, breakout = pullback._setup(frame, cfg, "long", 62, require_break=True)
        self.assertEqual(touch[touch].index.tolist(), [index[1], index[4]])
        self.assertEqual(reclaim[reclaim].index.tolist(), [index[2]])
        self.assertEqual(breakout[breakout].index.tolist(), [index[3]])
        _, prefix = pullback._setup(frame.iloc[:3], cfg, "long", 62, require_break=True)
        pd.testing.assert_series_equal(prefix, breakout.iloc[:3])
        frame["score_long"] = 54.
        frame["momentum_long"] = [30., 28., 36., 41., 32., 30., 39., 40.]
        _, rebound = pullback._setup(frame, cfg, "long", 50, require_break=False,
                                     confirmation="momentum_turn")
        self.assertEqual(rebound[rebound].index.tolist(), [index[2]])

    def test_entry_anchored_trail_ignores_the_pre_entry_high(self):
        idx = pd.date_range("2026-07-02 13:30Z", periods=3, freq="h")
        frame = self._frame(idx)
        frame["High"] = [115., 101.4, 102.]
        frame["Close"] = [100., 100.5, 100.8]
        frame["trail_long"] = [102.] * 3
        frame["signal_long"], frame["exit_long"] = [True, False, False], [True, False, False]
        frame["entry_kind_long"] = "pullback"
        day = idx[0].date()
        args = {"TEST.US": frame}, {}, day, day, bt.Settings()
        params = bt.Parameters(selection="fixed")
        _, _, opened, skipped = bt.replay(*args, params)
        self.assertTrue(opened.empty)
        self.assertEqual(dict(skipped), {"same_bar_exit": 1})
        _, _, opened, skipped = bt.replay(*args, replace(params, trail_basis="pullback_entry"))
        self.assertEqual(opened.entry_time.iloc[0], idx[1])
        self.assertEqual(opened.trail_peak.iloc[0], 102.)
        self.assertAlmostEqual(opened.trail.iloc[0], 98.4)
        self.assertFalse(skipped)

    @staticmethod
    def _frame(index):
        return pd.DataFrame({
            "day": index.date, "base_end": index + pd.Timedelta(hours=1), "Open": 100., "Close": 100.,
            "score_long": 75., "score_short": 50., "spread": 25., "confidence": 75.,
            "signal_long": False, "exit_long": False, "strong_long": False, "stop_long": 90.,
            "signal_short": False, "exit_short": False, "strong_short": False, "stop_short": 110.,
            "trail_long": 91., "trail_short": 109., "supply": float("nan"), "demand": float("nan"),
            "atr": 3., "htf_long": True, "htf_short": False, "regime": "trend",
        }, index=index)
