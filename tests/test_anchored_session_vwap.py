"""VWAP 的时区、累计量、趋势过滤及成交先后次序回归测试。"""

import importlib
import unittest
from datetime import timedelta
from types import SimpleNamespace as NS

import pandas as pd

PACKAGE = "examples.algorithm_examples.strategies_showcase.28_anchored_session_vwap"
replay = importlib.import_module(PACKAGE + ".backtest")
indicators = importlib.import_module(PACKAGE + ".session_vwap")
portfolio = importlib.import_module(PACKAGE + ".universe_backtest")
universe_history = importlib.import_module(PACKAGE + ".universe_history")


def flat(index, price=100):
    return pd.DataFrame({"Open": price, "High": price, "Low": price,
                         "Close": price, "Volume": 10}, index=index, dtype=float)


def session(day, periods, freq):
    return pd.date_range(f"{day} 09:30", periods=periods, freq=freq, tz=indicators.NY)


class TestSessionVWAP(unittest.TestCase):
    def test_historical_pool_uses_only_previous_sessions(self):
        index = pd.bdate_range("2026-07-31", periods=22, tz=indicators.NY)
        days = list(index.date)
        data = pd.DataFrame({"Close": 50.0, "Turnover": 150_000_000.0}, index=index)
        data.loc[index[-2], "Close"] = 5
        source = NS(collect=lambda requests, description: {request: data for request in requests})
        candidates = {"SPY.US": {"symbol": "SPY.US", "asset": "etf", "group": "equity"}}
        selected, missing = universe_history.historical_members(
            source, candidates, days[:20], days[20:], size=30, sector_cap=5,
        )
        self.assertEqual(selected[days[20]], {"SPY.US": "equity"})
        self.assertEqual(selected[days[21]], {})
        self.assertEqual(missing, [])

    def test_history_reconciles_opening_print_with_reported_range(self):
        index = session("2026-09-08", 2, "5min")
        raw = flat(index)
        raw.iloc[0] = [99, 101, 100, 101, 10]
        day = index[0].date()
        close = index[0] + timedelta(minutes=10)
        source = NS(collect=lambda requests, description: {request: raw for request in requests})
        rows, missing, adjustments = universe_history.intraday(
            source, {day: close}, "Min_5", {"SPY.US": {day}}, "fixture",
        )
        self.assertEqual(rows["SPY.US", day].iloc[0]["Low"], 99)
        self.assertEqual(raw.iloc[0]["Low"], 100)
        self.assertEqual(missing, [])
        self.assertEqual(adjustments, [(day, "SPY.US", "Min_5", 99.0, 101.0, 100.0)])

    def test_portfolio_preserves_group_limit_until_intraminute_exit(self):
        index = session("2026-09-08", 11, "min")
        first, second = index[5], index[10]
        day = first.date()
        symbols = ["SPY.US", "DIA.US", "QQQ.US"]
        groups = {day: dict(zip(symbols, ["broad", "broad", "technology"]))}
        signals = pd.DataFrame({
            "entry_time": [first, second, second], "Date": day, "symbol": symbols,
            "stop": 99.0, "target": 102.0,
        })
        bars = {stamp: NS(Open=100, High=100, Low=100, Close=100) for stamp in index[5:]}
        bars[second] = NS(Open=100, High=103, Low=100, Close=100)
        minute_bars = {
            ("SPY.US", day): bars,
            ("DIA.US", day): {second: NS(Open=100, High=102, Low=100, Close=100)},
            ("QQQ.US", day): {second: NS(Open=100, High=103, Low=98, Close=100)},
        }
        trades, daily, result = portfolio.replay(
            "rolling", [(day, "16:00")], groups, signals, minute_bars, 20_000, 2.5, 2,
        )
        self.assertEqual([(t["symbol"], t["exit_reason"]) for t in trades],
                         [("SPY.US", "target"), ("QQQ.US", "stop")])
        self.assertEqual(result["skipped"], {"risk_group_occupied": 1})
        self.assertEqual(result["ambiguous_stop_first"], 1)
        self.assertAlmostEqual(daily[0]["equity"], 20_000 + sum(t["net_pnl"] for t in trades))

    def test_weighted_bands_and_dst_reset(self):
        idx = session("2025-03-07", 78, "5min").append(session("2025-03-10", 2, "5min"))
        bars = flat(idx)
        bars.iloc[-2] = [50, 50, 50, 50, 10]
        bars.iloc[-1] = [54, 54, 54, 54, 30]
        out = indicators.prepare_bars(bars)
        self.assertEqual(out.vwap.iloc[-2], 50)
        self.assertEqual(out.vwap.iloc[-1], 53)
        self.assertAlmostEqual(out.sigma.iloc[-1], 3 ** 0.5)
        self.assertFalse(out.entry.iloc[-2])

    def test_missing_open_or_gap_blocks_session(self):
        bars = flat(session("2025-03-10", 30, "5min"))
        self.assertTrue(indicators.prepare_bars(bars.iloc[1:]).vwap.isna().all())
        out = indicators.prepare_bars(bars.drop(bars.index[15]))
        self.assertTrue(out.vwap.iloc[15:].isna().all())

    def test_volume_strict_touch_and_ten_bar_dedup(self):
        bars = flat(session("2025-03-10", 46, "5min"))
        bars["High"], bars["Low"] = 101, 99
        bars["Close"] += [0.5 if i % 2 else -0.5 for i in range(len(bars))]
        # 前波动需足以使平常 K 线最低价高于 -2σ；触带棒只穿下影线。
        for i in range(20):
            p = 97 if i % 2 else 103
            bars.iloc[i] = [p, p, p, p, 10]
        bars.iloc[20] = [100, 100, 100, 100, 10]
        for i, vol in [(21, 12), (23, 30), (26, 30), (33, 30)]:
            bars.iloc[i] = [99, 100, 90, 99, vol]
        out = indicators.prepare_bars(bars)
        self.assertFalse(out.entry.iloc[21])
        self.assertTrue(out.entry.iloc[23])
        self.assertFalse(out.entry.iloc[26])
        self.assertTrue(out.entry.iloc[33])

    def test_spy_filter_only_uses_closed_quarters(self):
        idx = session("2025-03-10", 9, "5min")
        spy = flat(idx)
        spy["vwap"] = 100.0
        spy.loc[idx[5], ["Close", "vwap"]] = 98
        mask = indicators.trend_allows(spy, idx)
        self.assertFalse(mask.iloc[:8].any())
        self.assertTrue(mask.iloc[8])
        changed = spy.copy()
        changed.loc[idx[8], "Close"] = 50
        self.assertTrue(mask.iloc[:8].equals(indicators.trend_allows(changed, idx[:8])))
        self.assertFalse(indicators.trend_allows(spy.drop(idx[5]), idx).iloc[7])

    def test_replay_gap_ambiguity_and_costs(self):
        idx = session("2025-03-10", 12, "min")
        bars = flat(idx)
        signals = pd.DataFrame(dict(entry=[True], Close=[99], stop=[97], vwap=[101]),
                               index=idx[[0]])
        calendar = pd.DataFrame({"Date": ["2025-03-10"], "Close": ["16:00"]})
        bars.loc[idx[4], ["High", "Low"]] = [105, 80]  # 入场前的触带不参与退出。
        bars.loc[idx[5], ["High", "Low"]] = [102, 96]
        for model, buy in [("close", 99), ("next_open", 100)]:
            trades, result = replay.replay(bars, signals, calendar, model, 100000, 2.5, 0)
            t, = trades
            self.assertEqual(t["entry"], buy)
            self.assertEqual(t["exit"], 97)
            self.assertEqual(result["ambiguous_minutes"], 1)
            self.assertAlmostEqual(t["net_pnl"], t["shares"] * (97 - buy - (97 + buy) * 0.00025))
        bars.loc[idx[5], "Open"] = 102
        self.assertEqual(replay.replay(bars, signals, calendar, "next_open",
                                       100000, 0, 0)[0], [])

    def test_calendar_half_day_flat_and_missing_minute(self):
        idx = session("2025-11-28", 211, "min")
        minutes = flat(idx)
        cal = pd.DataFrame({"Date": ["2025-11-28"], "Close": ["13:00"]})
        regular = replay.regular_minutes(minutes, cal)
        self.assertEqual(len(regular), 210)
        with self.assertRaises(ValueError):
            replay.regular_minutes(minutes.drop(idx[13]), cal)
        signals = pd.DataFrame(dict(entry=[True, True], Close=[100, 100],
                                    vwap=[101, 101], stop=[99, 99]), index=idx[[195, 200]])
        trades, _ = replay.replay(regular, signals, cal, "next_open", 100000, 0, 0)
        t, = trades
        self.assertEqual(t["reason"], "session_end")
        self.assertEqual(pd.Timestamp(t["exit_minute"]), idx[205])
