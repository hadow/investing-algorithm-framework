"""分形确认、盘中撮合和模拟账户条件单的回归测试。"""

from dataclasses import asdict
from datetime import date, datetime, timezone
from decimal import Decimal
import importlib
from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, call, patch

import pandas as pd

from investing_algorithm_framework import Context, LongbridgeOrderExecutor, OperationalException, OrderSide
from investing_algorithm_framework.infrastructure.longbridge import sdk


PACKAGE = "examples.algorithm_examples.strategies_showcase.30_bill_williams_fractal"
strategy = importlib.import_module(PACKAGE + ".strategy")
backtest = importlib.import_module(PACKAGE + ".backtest")
paper = importlib.import_module(PACKAGE + ".paper_app")
universe = importlib.import_module(PACKAGE + ".universe_backtest")
screener = importlib.import_module(PACKAGE + ".screener")
portfolio = importlib.import_module(PACKAGE + ".portfolio_app")
candidate_universe = importlib.import_module(PACKAGE + ".candidate_universe")
core = importlib.import_module(PACKAGE + ".profitunity.strategy")
execution = importlib.import_module(PACKAGE + ".profitunity.execution")
momentum = importlib.import_module(PACKAGE + ".profitunity.signals.momentum")
balance_trade = importlib.import_module(PACKAGE + ".profitunity.signals.balance_trade")
zone_indicator = importlib.import_module(PACKAGE + ".profitunity.indicators.zone")
config = importlib.import_module(PACKAGE + ".profitunity.config")
HAS_LONGBRIDGE_SDK = find_spec("longbridge") is not None


def candles(highs, *, opens=None, lows=None, closes=None):
    length = len(highs)
    opens = opens if opens is not None else [100] * length
    lows = lows if lows is not None else [99] * length
    return pd.DataFrame({"Open": opens, "High": highs, "Low": lows,
                         "Close": closes if closes is not None else opens},
                        index=pd.date_range("2024-01-01", periods=length, freq="h", tz="UTC"))


def settings(**overrides):
    return strategy.Settings(**{"tick_size": 0.01, "allow_shorts": False,
                               "use_balance_filter": False, **overrides})


class TestFractalReplay(unittest.TestCase):
    def test_hourly_trend_filter_needs_past_close_and_applies_to_adds(self):
        cfg = settings(momentum_lookback=5, atr_len=1)
        raw = candles([101, 102, 105, 104, 103, 104], closes=[100, 100, 101, 103, 103, 103])
        prepared = strategy.prepare_bars(raw, cfg)
        before, after = list(prepared.tail(2).itertuples())
        self.assertTrue(pd.isna(before.price_change))
        self.assertIsNone(strategy.entry_signal(before, cfg, 1, 0, 0))
        self.assertEqual(after.price_change, 3)
        for held in (0, 1):
            self.assertEqual(strategy.entry_signal(after, cfg, 1, held, held).price, 105.01)
            self.assertIsNone(strategy.entry_signal(after._replace(price_change=0), cfg, 1, held, held))
            self.assertIsNone(strategy.entry_signal(after._replace(price_change=-1), cfg, 1, held, held))

    def test_close_trail_preserves_initial_fractal_and_only_tightens(self):
        cfg = settings(close_trail_atr=8, tick_size=.05)
        bar = NS(raw_long_stop=90, raw_short_stop=110, Close=100, atr=.91)
        self.assertEqual(strategy.ratchet_stop(bar, cfg, 1), 90)
        self.assertEqual(strategy.ratchet_stop(bar, cfg, -1), 110)
        self.assertEqual(strategy.ratchet_stop(bar, cfg, 1, 90), 92.70)
        self.assertEqual(strategy.ratchet_stop(bar, cfg, -1, 110), 107.30)
        for atr in (2, 0, float("nan")):
            bar.atr = atr
            self.assertEqual(strategy.ratchet_stop(bar, cfg, 1, 92.70), 92.70)
            self.assertEqual(strategy.ratchet_stop(bar, cfg, -1, 107.30), 107.30)

    def test_hourly_trend_config_and_legacy_payload(self):
        cfg = paper.paper_settings(paper.DIRECTORY / "configs/hourly_trend.json", .01)
        self.assertEqual((cfg.minimum_bars, cfg.max_units, cfg.close_trail_atr), (71, 3, 8))
        self.assertFalse(cfg.allow_shorts or cfg.use_bullet_exit)
        for profile in ("pine", "profitunity"):
            payload = config.settings_payload(settings(profile=profile))
            self.assertNotIn("momentum_lookback", payload)
            self.assertNotIn("close_trail_atr", payload)
        for invalid in ({"momentum_lookback": -1}, {"close_trail_atr": 0},
                        {"close_trail_atr": 2, "trail_stops": False}):
            with self.assertRaises(ValueError):
                settings(**invalid)

    def test_confirmation_dedup_and_prefix_causality(self):
        raw = candles([101, 102, 105, 105, 102, 101, 105.01])
        full = strategy.prepare_bars(raw, settings())
        self.assertTrue(pd.isna(full.new_up_center.iloc[3]))
        self.assertEqual(full.new_up_center.iloc[4], raw.index[2])
        self.assertTrue(pd.isna(full.new_up_center.iloc[5]))
        self.assertEqual(full.resting_buy.iloc[5], 105.01)
        self.assertTrue(full.broke_up.iloc[6])
        self.assertTrue(pd.isna(full.next_buy.iloc[6]))
        strict = strategy.prepare_bars(raw, settings(allow_ties=False))
        self.assertTrue(strict.new_up_center.isna().all())
        for count in range(1, len(raw) + 1):
            pd.testing.assert_frame_equal(strategy.prepare_bars(raw.iloc[:count], settings()),
                                          full.iloc[:count], check_dtype=False)

    def test_delayed_balance_and_pine_bearish_warmup(self):
        raw = candles([102, 103, 104, 105, 106, 107, 108])
        out = strategy.prepare_bars(raw, settings(balance_len=3, balance_offset=2))
        self.assertTrue(out.balance.iloc[:4].isna().all())
        self.assertEqual(out.balance.iloc[4], (102 + 103 + 104 + 3 * 99) / 6)
        self.assertEqual(out.bear_dims.iloc[0], 5)

    def test_intrabar_gap_and_no_protection_before_entry_bar_closes(self):
        raw = candles([102, 104, 105, 103, 104, 109, 103],
                      opens=[100, 100, 100, 100, 100, 108, 102],
                      lows=[99, 99, 99, 99, 99, 70, 101])
        fills, trace, summary = backtest.replay(
            raw, settings(use_bullet_exit=False, atr_len=1, atr_multiple=0.1), slip_ticks=1,
        )
        self.assertEqual(list(fills.bar), [raw.index[5], raw.index[6]])
        self.assertEqual(list(fills.reason), ["breakout", "protective_stop"])
        self.assertAlmostEqual(fills.price.iloc[0], 108.01)
        self.assertAlmostEqual(fills.price.iloc[1], 101.99)
        self.assertGreater(trace.protective_stop.iloc[5], 102)
        self.assertAlmostEqual(summary["realized_net_pnl"], -6.02)

    def test_protection_then_take_profit_order_uses_intrabar_path(self):
        stop = backtest.Order(-1, "stop", 97, "protective_stop")
        target = backtest.Order(-1, "limit", 103, "target")
        low_first = NS(Open=98, Low=96, High=106, Close=102)
        high_first = NS(Open=102, Low=96, High=104, Close=100)
        self.assertEqual(list(backtest._intrabar_fills(low_first, [stop, target]))[0], (stop, 97))
        self.assertEqual(list(backtest._intrabar_fills(high_first, [stop, target]))[0], (target, 103))

    def test_short_entry_and_cover_gap_sides(self):
        raw = candles([110] * 7, lows=[99, 97, 95, 98, 96, 92, 94],
                      opens=[100, 100, 100, 100, 100, 94, 98])
        fills, _, _ = backtest.replay(raw, settings(allow_longs=False, allow_shorts=True),
                                      slip_ticks=0)
        self.assertEqual(list(fills.side), [-1])
        self.assertEqual(list(fills.price), [94])
        # 五维多空计数按 Pine 定义。隔根高开越过已生效的空头保护单时按开盘价买回。
        protective = backtest.Order(1, "stop", 96, "protective_stop")
        self.assertEqual(list(backtest._intrabar_fills(NS(Open=98, High=110, Low=94, Close=98),
                                                      [protective])), [(protective, 98)])

    def test_bullet_exit_waits_until_next_open(self):
        raw = candles([102, 104, 105, 103, 104, 109, 103],
                      opens=[100, 100, 100, 100, 100, 108, 102])
        fills, _, _ = backtest.replay(raw, settings(bullets_required=2), slip_ticks=0)
        self.assertEqual(list(fills.reason), ["breakout", "five_bullets"])
        self.assertEqual(list(fills.bar), [raw.index[5], raw.index[6]])
        self.assertEqual(list(fills.price), [108, 102])

    def test_ratchet_and_unit_cap(self):
        cfg = settings(max_units=2)
        bar = NS(raw_long_stop=96, raw_short_stop=114, Close=105, atr=4, next_buy=106,
                 buy_center=pd.Timestamp("2024-01-01", tz="UTC"), balance_bull=True,
                 momentum_bull=True, slope_bull=True, accel_bull=True)
        self.assertEqual(strategy.ratchet_stop(bar, cfg, 1, 97), 97)
        self.assertEqual(strategy.ratchet_stop(bar, cfg, -1, 113), 113)
        self.assertEqual(strategy.entry_level(bar, cfg, 1, 1, 1)[0], 106)
        self.assertIsNone(strategy.entry_level(bar, cfg, 1, 1, 2))

    def test_csv_from_repository_reaches_the_replay_entry_point(self):
        root = Path(__file__).resolve().parent
        bars = backtest.read_bars(root / "resources/data/OHLCV_SOL-EUR_BITVAVO_1d.csv", "UTC")
        fills, trace, summary = backtest.replay(bars, settings(allow_shorts=True))
        self.assertEqual(len(trace), len(bars))
        self.assertGreater(summary["closed_positions"], 0)
        self.assertGreater(len(fills), summary["closed_positions"])


class TestFractalPaper(unittest.TestCase):
    def test_builds_normal_framework_strategy(self):
        instance = paper.BillWilliamsFractalStrategy("SPY.US", "1h", settings(), Mock())
        self.assertEqual(instance.data_sources[0].symbol, "SPY.US/USD")
        self.assertGreaterEqual(instance.minimum_bars, 34 + 5)
        instance.run_strategy(Mock(spec=Context), {})
        instance.runtime.step.assert_called_once()

    @unittest.skipUnless(HAS_LONGBRIDGE_SDK, "Longbridge SDK is optional")
    def test_opt_in_maps_stop_to_native_mit_without_a_limit(self):
        api = sdk()
        now = datetime.now(timezone.utc)
        client = NS(paper=True, trading_enabled=True, trade=Mock(),
                    get_quote=Mock(return_value=NS(last_done=Decimal("100"), timestamp=now,
                                                   trade_status=api.TradeStatus.Normal)))
        client.trade.submit_order.return_value = NS(order_id="test-conditional")
        portfolio = NS(id=1, trading_symbol="USD")
        order = Mock(id=1, order_side="BUY", order_type="STOP", amount=2, created_at=now)
        order.get_symbol.return_value = "SPY.US"
        order.get_stop_price.return_value = 101.01
        with TemporaryDirectory() as directory:
            executor = LongbridgeOrderExecutor(client, paper_stop_orders=True)
            executor.config = {"RESOURCE_DIRECTORY": directory}
            executor.execute_order(portfolio, order, None)
        request = client.trade.submit_order.call_args.kwargs
        self.assertEqual(request["order_type"], api.OrderType.MIT)
        self.assertEqual(request["trigger_price"], Decimal("101.01"))
        self.assertEqual(request["time_in_force"], api.TimeInForceType.GoodTilCanceled)
        self.assertNotIn("submitted_price", request)

    @unittest.skipUnless(HAS_LONGBRIDGE_SDK, "Longbridge SDK is optional")
    def test_rejects_wrong_side_and_live_route_before_submit(self):
        api = sdk()
        now = datetime.now(timezone.utc)
        client = NS(paper=True, trading_enabled=True, trade=Mock(),
                    get_quote=Mock(return_value=NS(last_done=Decimal("101"), timestamp=now,
                                                   trade_status=api.TradeStatus.Normal)))
        order = Mock(order_side="BUY", order_type="STOP", amount=2)
        order.get_symbol.return_value = "SPY.US"
        order.get_stop_price.return_value = 100
        executor = LongbridgeOrderExecutor(client, paper_stop_orders=True)
        portfolio = NS(id=1, trading_symbol="USD")
        with self.assertRaisesRegex(OperationalException, "correct side"):
            executor.execute_order(portfolio, order, None)
        client.paper = False
        with self.assertRaisesRegex(OperationalException, "LIMIT/MARKET"):
            executor.execute_order(portfolio, order, None)
        client.trade.submit_order.assert_not_called()

    @unittest.skipUnless(HAS_LONGBRIDGE_SDK, "Longbridge SDK is optional")
    def test_rotating_pool_expires_buy_stops_but_preserves_protection(self):
        api = sdk()
        now = datetime.now(timezone.utc)
        client = NS(paper=True, trading_enabled=True, trade=Mock(),
                    get_quote=Mock(return_value=NS(last_done=Decimal("100"), timestamp=now,
                                                   trade_status=api.TradeStatus.Normal)))
        client.trade.submit_order.return_value = NS(order_id="test-conditional")
        client.trade.stock_positions.return_value = NS(
            channels=[NS(positions=[NS(symbol="SPY.US", available_quantity=Decimal("2"))])],
        )
        portfolio_stub = NS(id=1, trading_symbol="USD")
        for side, trigger, tif in (("BUY", 101, api.TimeInForceType.Day),
                                   ("SELL", 99, api.TimeInForceType.GoodTilCanceled)):
            order = Mock(id=1, order_side=side, order_type="STOP", amount=2, created_at=now)
            order.get_symbol.return_value = "SPY.US"
            order.get_stop_price.return_value = trigger
            with self.subTest(side=side), TemporaryDirectory() as directory:
                executor = LongbridgeOrderExecutor(client, paper_stop_orders=True, paper_stop_buy_day_only=True)
                executor.config = {"RESOURCE_DIRECTORY": directory}
                executor.execute_order(portfolio_stub, order, None)
                self.assertEqual(client.trade.submit_order.call_args.kwargs["time_in_force"], tif)

    def test_does_not_replace_working_order_in_same_iteration(self):
        cfg = settings()
        raw = candles([101, 102, 105, 103, 102])
        expected = raw.index[-1]
        strategy_object = NS(symbols=["SPY.US"], market="LONGBRIDGE", data_key="bars",
                             time_frame="1h", strategy_id="test", minimum_bars=1, settings=cfg)
        client = NS(paper=True, trading_enabled=True)
        context = Mock()
        old = Mock(id=1, external_id="broker-1", status="OPEN", order_side="BUY",
                   order_type="STOP", amount=1, metadata={}, filled=0)
        old.get_stop_price.return_value = 102.0
        context.get_orders.return_value = [old]
        context.get_position.return_value = NS(amount=0)
        with TemporaryDirectory() as directory, \
                patch.object(paper, "latest_completed_us_bar", return_value=expected), \
                patch.object(paper, "is_us_regular_session", return_value=True):
            runtime = paper.FractalPaperControls(client, directory)
            runtime.step(strategy_object, context, {"bars": raw})
        context.order_service.cancel_order.assert_called_once_with(old)
        context.create_order.assert_not_called()
        self.assertEqual(paper._round_trigger(99.109, 0.01, OrderSide.SELL), 99.10)

    def test_paper_atr_trail_waits_for_a_new_bar_even_after_restart(self):
        cfg = settings(use_bullet_exit=False, atr_len=1, close_trail_atr=1)
        raw = candles([101, 102, 105, 103, 102, 102])
        instance = NS(symbols=["SPY.US"], market="LONGBRIDGE", data_key="bars",
                      time_frame="1h", strategy_id="test", minimum_bars=1, settings=cfg)
        client = NS(paper=True, trading_enabled=True)
        context = Mock()
        context.get_orders.return_value = []
        context.get_position.return_value = NS(amount=1)
        with TemporaryDirectory() as directory, \
                patch.object(paper, "latest_completed_us_bar", side_effect=[raw.index[4], raw.index[4], raw.index[5]]), \
                patch.object(paper, "is_us_regular_session", return_value=False):
            for size, expected in ((5, 94), (5, 94), (6, 97)):
                runtime = paper.FractalPaperControls(client, directory)
                runtime.step(instance, context, {"bars": raw.iloc[:size]})
                self.assertEqual(runtime.status["protective_stop"], expected)

    def test_working_protection_reserves_shares_without_making_position_flat(self):
        cfg = settings(use_bullet_exit=False, atr_len=1)
        raw = candles([101, 102, 105, 103, 102])
        expected = raw.index[-1]
        instance = NS(symbols=["SPY.US"], market="LONGBRIDGE", data_key="bars",
                      time_frame="1h", strategy_id="test", minimum_bars=1, settings=cfg)
        client = NS(paper=True, trading_enabled=True, get_quote=Mock(return_value=NS(last_done=100)))
        context = Mock()
        old = Mock(id=1, external_id="broker-1", status="OPEN", order_side="SELL",
                   order_type="STOP", amount=1, remaining=1, metadata={}, filled=0)
        old.get_stop_price.return_value = 94.0  # 100 - 2 × (102 - 99)
        context.get_orders.return_value = [old]
        context.get_position.return_value = NS(amount=0)
        with TemporaryDirectory() as directory, \
                patch.object(paper, "latest_completed_us_bar", return_value=expected), \
                patch.object(paper, "is_us_regular_session", return_value=True), \
                patch.object(paper, "is_tradable_quote", return_value=True):
            runtime = paper.FractalPaperControls(client, directory)
            runtime.step(instance, context, {"bars": raw})
        context.order_service.cancel_order.assert_not_called()
        self.assertEqual(context.create_order.call_args.kwargs["order_side"], "BUY")


class TestFractalUniverse(unittest.TestCase):
    def setUp(self):
        self.raw = candles([102, 104, 105, 103, 104, 109, 103, 105, 107, 110],
                           opens=[100, 100, 100, 100, 100, 108, 102, 104, 105, 106],
                           lows=[99, 99, 99, 99, 99, 70, 101, 99, 99, 99])
        self.cfg = settings(balance_len=1, balance_offset=0, ao_fast=1, ao_slow=2,
                            ac_len=1, atr_len=1, atr_multiple=0.1, use_bullet_exit=False)

    def test_batch_matches_single_replay_and_uses_only_the_evaluation_window(self):
        preceding = self.raw.iloc[:1].copy()
        preceding.index -= pd.Timedelta(hours=1)
        raw = pd.concat([preceding, self.raw])
        start, end = self.raw.index[[4, 7]]
        ledger, trace, stats = backtest.replay(raw.loc[:end], self.cfg, start=start, commission=0.01)
        self.assertEqual(list(ledger.action), ["entry", "exit"])
        batch = universe.evaluate_candidates({"A": raw * 2, "B": raw},
                                             {"A": 0.02, "B": None}, self.cfg,
                                             start=start, end=end, commission=0.01)
        b = batch.summary.set_index("symbol").loc["B"]
        self.assertEqual((batch.start, batch.end), (start, end))
        self.assertEqual(b.ending_equity, stats["ending_equity"])
        self.assertEqual(b.bars, 4)
        self.assertEqual(b.fees, ledger.fee.sum())
        self.assertAlmostEqual(b.buy_hold_pct, 100 * (trace.Close.loc[end] / trace.Open.loc[start] - 1))
        self.assertEqual(list(batch.equity.loc[batch.equity.symbol.eq("B"), "Datetime"]),
                         list(self.raw.loc[start:end].index))
        self.assertEqual(list(batch.summary["rank"]), [1, 2])

    def test_gap_missing_symbol_and_warmup_are_explicit_exclusions(self):
        start, end = self.raw.index[[5, 8]]
        gapped = self.raw.drop(self.raw.index[6])
        batch = universe.evaluate_candidates({"A": self.raw, "B": gapped, "C": self.raw.iloc[2:]},
                                             dict.fromkeys(("A", "B", "C", "D")), self.cfg,
                                             start=start, end=end)
        rows = batch.summary.set_index("symbol")
        self.assertEqual(rows.at["A", "rank"], 1)
        self.assertTrue(pd.isna(rows.at["B", "rank"]))
        self.assertIn("missing 1 bars", rows.at["B", "reason"])
        self.assertIn("only 3 warmup bars", rows.at["C", "reason"])
        self.assertIn("missing symbol", rows.at["D", "reason"])
        self.assertEqual(set(batch.equity.symbol), {"A"})

    def test_common_window_sizing_uses_last_close_before_measurement(self):
        batch = universe.evaluate_candidates({"A": self.raw, "B": self.raw.iloc[2:-1] * 2},
                                             dict.fromkeys(("A", "B")), self.cfg, unit_notional=1000)
        self.assertEqual((batch.start, batch.end), tuple(self.raw.index[[7, 8]]))
        rows = batch.summary.set_index("symbol")
        previous_close = self.raw.Close.iloc[6]
        self.assertAlmostEqual(rows.at["A", "qty_per_unit"], 1000 / previous_close)
        self.assertAlmostEqual(rows.at["B", "qty_per_unit"], 1000 / (previous_close * 2))

    def test_reads_long_table_and_candidate_specific_ticks(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "bars.csv"
            pd.concat([self.raw.assign(symbol="a"), self.raw.assign(symbol="B")]).to_csv(
                path, index_label="Datetime",
            )
            candidates = root / "candidates.csv"
            candidates.write_text("Symbol,tick_size\na,0.01\nb,\n", encoding="utf-8")
            inputs = universe.read_universe([path])
            ticks = universe.read_candidates(candidates)
        self.assertEqual(ticks, {"A": 0.01, "B": None})
        self.assertTrue(inputs["A"].index.equals(self.raw.index))
        self.assertTrue(inputs["B"].index.equals(self.raw.index))


class TestFractalStockPool(unittest.TestCase):
    def test_pool_switches_after_half_day_close_and_grace(self):
        wednesday, friday, monday = map(date.fromisoformat, ("2026-11-25", "2026-11-27", "2026-11-30"))
        calendar = NS(trading_days=[wednesday, monday], half_trading_days=[friday])
        with patch.object(screener, "us_calendar", return_value=calendar):
            before = datetime.fromisoformat("2026-11-27T18:01:00+00:00")
            after = datetime.fromisoformat("2026-11-27T18:03:00+00:00")
            self.assertEqual(screener.pool_window(object(), before)[0], friday)
            day, cutoff = screener.pool_window(object(), after)
        self.assertEqual(day, monday)
        self.assertEqual(cutoff.astimezone(timezone.utc).isoformat(), "2026-11-27T18:00:00+00:00")

    def test_latest_fractal_and_group_cap(self):
        raw = candles([102, 103, 105, 104, 103], closes=[100, 100, 101, 103, 103])
        cfg = settings(atr_len=1)
        rules = screener.ScanRules(size=2, max_per_group=1)
        row = screener.fractal_candidate(raw, cfg, rules)
        self.assertEqual(row["buy_stop"], 105.01)
        self.assertEqual(row["fractal_center"], raw.index[2].isoformat())
        rows = [{**row, "symbol": symbol, "group": group, "bull_dims": score, "turnover": 10.0}
                for symbol, group, score in (("A.US", "tech", 5), ("B.US", "tech", 4), ("C.US", "energy", 3))]
        selected, skipped = screener.rank_pool(rows, rules)
        self.assertEqual([item["symbol"] for item in selected], ["A.US", "C.US"])
        self.assertEqual(skipped, {"B.US": "group_cap"})

    def test_scan_removes_current_day_data_and_rejects_stale_hourly_grid(self):
        cutoff = datetime.fromisoformat("2026-12-04T16:00:00-05:00")
        now = datetime.fromisoformat("2026-12-07T17:00:00+00:00")
        target = date(2026, 12, 7)
        expected = pd.date_range(end="2026-12-04T20:30:00Z", periods=5, freq="h").as_unit("us")
        good = candles([102, 103, 105, 104, 103], closes=[100, 100, 101, 103, 103]).set_axis(expected)
        today = good.iloc[-1:].set_axis(pd.DatetimeIndex([pd.Timestamp(now)]).as_unit("us"))
        daily_index = pd.bdate_range(end="2026-12-04", periods=20, tz="America/New_York")
        daily = pd.DataFrame({"Close": 100, "Volume": 1_000_000, "DollarVolume": 100_000_000}, index=daily_index)
        source = Mock()
        source.signal_candlesticks.side_effect = [pd.concat([good, today]), good.iloc[:-1]]
        source.daily.return_value = daily
        with patch.object(screener, "history_grid", return_value=(expected, list(daily_index.date))), \
                patch.object(screener, "candle_frame", side_effect=lambda frame, **_: frame):
            report = screener.scan(source, {"A.US": "a", "B.US": "b"}, settings(atr_len=1),
                                   screener.ScanRules(), now, (target, cutoff))
        self.assertEqual(report["signal_bar"], expected[-1].isoformat())
        self.assertEqual(report["selected"][0]["symbol"], "A.US")
        self.assertEqual(report["data_errors"], {"B.US": "confirmed_hourly_grid_mismatch"})
        self.assertEqual(source.signal_candlesticks.call_args_list[0].args[2], cutoff)

    def test_scan_retries_invalid_longbridge_ohlc_with_yahoo(self):
        cutoff = datetime.fromisoformat("2026-12-04T16:00:00-05:00")
        now = datetime.fromisoformat("2026-12-07T17:00:00+00:00")
        expected = pd.date_range(end="2026-12-04T20:30:00Z", periods=5, freq="h").as_unit("us")
        frame = candles([102, 103, 105, 104, 103], closes=[100, 100, 101, 103, 103]).set_axis(expected)
        good = [NS(timestamp=stamp, open=o, high=h, low=l, close=c, volume=1000)
                for stamp, o, h, l, c in frame.itertuples(name=None)]
        bad = [NS(**{**vars(good[0]), "close": 110}), *good[1:]]
        daily_index = pd.bdate_range(end="2026-12-04", periods=20, tz="America/New_York")
        source = Mock(client=object(), yahoo_sources=set())
        source.signal_candlesticks.side_effect = [bad, bad, good, bad]
        source.daily.return_value = pd.DataFrame(
            {"Close": 100, "Volume": 1_000_000, "DollarVolume": 100_000_000}, index=daily_index,
        )
        candidates = {"V.US": "payments", "GEV.US": "power", "SPY.US": "index", "BA.US": "aviation"}
        with patch.object(screener, "history_grid", return_value=(expected, list(daily_index.date))), \
                patch.object(screener, "yahoo_us_intraday", side_effect=[good, good[1:], RuntimeError("timeout")]) as yahoo:
            report = screener.scan(source, candidates, settings(atr_len=1), screener.ScanRules(),
                                   now, (now.date(), cutoff))

        self.assertEqual({row["symbol"] for row in report["selected"]}, {"V.US", "SPY.US"})
        self.assertEqual(source.yahoo_sources, {("V.US", "1h")})
        self.assertEqual(yahoo.call_args_list, [call(source.client, symbol, "1h", cutoff, len(expected))
                                               for symbol in ("V.US", "GEV.US", "BA.US")])
        self.assertEqual(report["data_errors"], {
            "GEV.US": "Open and Close must lie within Low and High | yfinance 1h: confirmed_hourly_grid_mismatch",
            "BA.US": "Open and Close must lie within Low and High | yfinance 1h: timeout",
        })

    def test_pool_rejects_future_snapshot_and_different_settings(self):
        cutoff = datetime.fromisoformat("2026-12-04T16:00:00-05:00")
        now = datetime.fromisoformat("2026-12-07T14:00:00+00:00")
        target = date(2026, 12, 7)
        cfg = settings()
        report = {"schema_version": 1, "strategy": "bill_williams_fractal", "time_frame": "1h",
                  "trading_date": str(target), "generated_at": now.isoformat(), "data_through": cutoff.isoformat(),
                  "settings": asdict(cfg), "ready": True, "selected": [{"symbol": "SPY.US"}]}
        with TemporaryDirectory() as directory:
            (Path(directory) / f"{target}.json").write_text(json.dumps(report), encoding="utf-8")
            self.assertEqual(screener.load_pool(directory, target, cutoff, now, cfg)[1], ("SPY.US",))
            with self.assertRaisesRegex(ValueError, "Unusable"):
                screener.load_pool(directory, target, cutoff, cutoff, cfg)
            with self.assertRaisesRegex(ValueError, "Unusable"):
                screener.load_pool(directory, target, cutoff, now, settings(max_units=3))

    def test_dropped_symbol_cancels_buy_with_no_new_candle(self):
        cfg = settings()
        instance = NS(symbols=["SPY.US"], market="LONGBRIDGE", data_key="bars",
                      time_frame="1h", strategy_id="test", minimum_bars=1, settings=cfg, entry_enabled=False)
        client, context = NS(paper=True, trading_enabled=True), Mock()
        buy = NS(id=1, external_id="buy-1", status="OPEN", order_side="BUY", order_type="STOP", metadata={})
        context.get_orders.return_value = [buy]
        context.get_position.return_value = NS(amount=0)
        with TemporaryDirectory() as directory, \
                patch.object(paper, "latest_completed_us_bar", return_value=None), \
                patch.object(paper, "is_us_regular_session", return_value=False):
            paper.FractalPaperControls(client, directory).step(instance, context, {})
        context.order_service.cancel_order.assert_called_once_with(buy)
        context.create_order.assert_not_called()

    def test_rotation_keeps_exposure_and_blocks_external_holdings(self):
        now = datetime.fromisoformat("2026-12-07T14:00:00+00:00")
        client = NS(paper=True)
        app = Mock()
        with TemporaryDirectory() as directory, \
                patch.object(portfolio.PaperPortfolio, "_new_app", return_value=app), \
                patch.object(portfolio, "pool_window", return_value=(now.date(), now)), \
                patch.object(portfolio, "load_pool", return_value=({}, ("SPY.US", "QQQ.US"))), \
                patch.object(portfolio, "retained_symbols", return_value={"DIA.US"}):
            session = portfolio.PaperPortfolio(client, directory, directory, settings(),
                                               portfolio.EntryBudget(10000), clock=lambda: now)
            session.refresh()
            session._apply_account({"external_positions": {"SPY.US": 1},
                                    "peer_strategy_positions": {}, "entry_blockers": []})
        self.assertEqual(tuple(session.members), ("DIA.US", "SPY.US", "QQQ.US"))
        self.assertEqual(session.tradable, ("QQQ.US",))
        self.assertFalse(session.members["DIA.US"].entry_enabled)
        self.assertFalse(session.members["SPY.US"].entry_enabled)

    def test_portfolio_risk_limit_and_occupied_slots_apply_to_buys(self):
        budget = portfolio.EntryBudget(10_000, max_positions=1, risk_fraction=.02, sizing="fixed")
        with patch.object(portfolio, "portfolio_risk", return_value=({"SPY.US"}, 190)):
            self.assertEqual(budget.shares(Mock(), "QQQ.US", 100, 0, 5, 1), (0, "portfolio_slots_full"))
            self.assertEqual(budget.shares(Mock(), "SPY.US", 100, 1, 5, 3), (0, "portfolio_risk_limit"))
            self.assertEqual(budget.shares(Mock(), "SPY.US", 100, 1, 5, 1), (1, None))

    def test_auto_sizing_uses_the_smallest_cash_notional_or_risk_limit(self):
        symbol = "KO.US"
        budget = portfolio.EntryBudget(10_000)
        context = Mock()
        with patch.object(portfolio, "portfolio_risk") as risk:
            cases = (
                (10_000, 0, 0, (10, None)),    # 每笔上限是 $1,000，价格 $96.82
                (240, 0, 0, (2, None)),       # 扣除预留后的现金只能买 2 股
                (10_000, 23, 0, (2, None)),   # 单标的总额度剩 $273.14
                (10_000, 0, 181, (3, None)),  # 每股风险 $5，还剩 $19
                (10_000, 0, 196, (0, "portfolio_risk_limit")),
                (96, 0, 0, (0, "insufficient_entry_cash")),
            )
            for cash, held, used_risk, expected in cases:
                with self.subTest(cash=cash, held=held, used_risk=used_risk):
                    context.get_position.return_value = NS(amount=cash)
                    risk.return_value = ({symbol} if held else set(), used_risk)
                    self.assertEqual(budget.shares(context, symbol, 96.82, held, 5, 1), expected)

    def test_portfolio_sizes_new_buy_and_keeps_an_existing_legacy_order(self):
        cfg = settings(use_bullet_exit=False, atr_len=1)
        raw = candles([101, 102, 105, 103, 102])
        expected = raw.index[-1]
        instance = NS(symbols=["SPY.US"], market="LONGBRIDGE", data_key="bars",
                      time_frame="1h", strategy_id="test", minimum_bars=1, settings=cfg)
        client = NS(paper=True, trading_enabled=True, get_quote=Mock(return_value=NS(last_done=100)))
        context = Mock()
        positions = {"USD": NS(amount=10_000), "SPY.US": NS(amount=0)}
        context.get_position.side_effect = lambda symbol, **kwargs: positions[symbol]
        context.get_orders.return_value = []
        context.get_positions.return_value = []
        context.get_open_trades.return_value = []
        with TemporaryDirectory() as directory, \
                patch.object(paper, "latest_completed_us_bar", return_value=expected), \
                patch.object(paper, "is_us_regular_session", return_value=True), \
                patch.object(paper, "is_tradable_quote", return_value=True):
            runtime = paper.FractalPaperControls(client, directory, entry_budget=portfolio.EntryBudget(10_000))
            runtime.step(instance, context, {"bars": raw})
            submitted = context.create_order.call_args.kwargs
            self.assertEqual(submitted["order_side"], "BUY")
            self.assertEqual(submitted["amount"], 9)
            self.assertEqual(submitted["metadata"]["stop_distance"], 11.01)

            buy = NS(id=1, external_id="original-buy", order_side="BUY", status="OPEN", order_type="STOP",
                     amount=1, filled=0, remaining=1, metadata=submitted["metadata"],
                     get_stop_price=lambda: submitted["stop_price"])
            context.get_orders.return_value = [buy]
            positions["USD"].amount = 50
            runtime.step(instance, context, {"bars": raw})
            context.order_service.cancel_order.assert_not_called()
            context.create_order.assert_called_once()

            buy.amount, buy.filled, buy.remaining = 9, 3, 6
            positions["SPY.US"].amount = 3
            runtime.step(instance, context, {"bars": raw})
            context.order_service.cancel_order.assert_not_called()
            self.assertEqual(context.create_order.call_count, 2)
            protection = context.create_order.call_args.kwargs
            self.assertEqual((protection["order_side"], protection["amount"]), ("SELL", 3))

    def test_portfolio_counts_distinct_filled_buy_orders_for_adds(self):
        cfg = settings(use_bullet_exit=False, atr_len=1, max_units=2)
        raw = candles([101, 102, 105, 103, 102])
        instance = NS(symbols=["SPY.US"], market="LONGBRIDGE", data_key="bars",
                      time_frame="1h", strategy_id="test", minimum_bars=1, settings=cfg)
        client = NS(paper=True, trading_enabled=True, get_quote=Mock(return_value=NS(last_done=100)))
        context = Mock()
        sell = NS(id=20, external_id="protect", status="OPEN", order_side="SELL", order_type="STOP",
                  target_symbol="SPY.US", amount=10, remaining=10, metadata={}, filled=0,
                  get_stop_price=lambda: 94.0)
        context.get_orders.return_value = [sell]
        context.get_positions.return_value = []
        context.get_position.side_effect = lambda symbol, **kwargs: NS(amount=10_000 if symbol == "USD" else 0)
        first = NS(id=1, metadata={"stop_distance": 5})
        context.get_open_trades.return_value = [
            NS(target_symbol="SPY.US", buy_order=first, available_amount=5),
            NS(target_symbol="SPY.US", buy_order=first, available_amount=5),
        ]
        with TemporaryDirectory() as directory, \
                patch.object(paper, "latest_completed_us_bar", return_value=raw.index[-1]), \
                patch.object(paper, "is_us_regular_session", return_value=True), \
                patch.object(paper, "is_tradable_quote", return_value=True):
            runtime = paper.FractalPaperControls(client, directory, entry_budget=portfolio.EntryBudget(10_000))
            runtime.step(instance, context, {"bars": raw})
            self.assertEqual(runtime.status["reason"], "entry_submitted")
            self.assertEqual(context.create_order.call_args.kwargs["order_side"], "BUY")
            self.assertEqual(context.create_order.call_args.kwargs["amount"], 9)
            second = NS(id=2, metadata={"stop_distance": 5})
            context.get_open_trades.return_value.append(
                NS(target_symbol="SPY.US", buy_order=second, available_amount=1)
            )
            sell.amount = sell.remaining = 11
            runtime.step(instance, context, {"bars": raw})
        context.create_order.assert_called_once()


class TestDynamicFractalCandidates(unittest.TestCase):
    CSV = ('iShares test\nFund Holdings as of,"Dec 04, 2026"\n'
           'Ticker,Name,Asset Class,Sector,Price,Currency,Market Value\n'
           'BRK B,Berkshire,Equity,Financials,600.10,USD,"14,000,000.00"\n'
           'SKYD/WS.US,Warrant,Equity,Energy,20,USD,5000\n'
           'USD,Cash,Cash,Cash,1,USD,1000\n'
           'CA,Foreign,Equity,Industrials,3,CAD,300\n').encode("utf-8-sig")

    def test_holdings_keep_sector_and_normalize_share_class(self):
        day, rows = candidate_universe.issuer_holdings(self.CSV, date(2026, 12, 4))
        self.assertEqual(day, date(2026, 12, 4))
        self.assertEqual(rows, {"BRK.B.US": ("financials", 600.10, 14_000_000.0)})

    def test_holdings_reject_future_or_stale_publication(self):
        for as_of in (date(2026, 12, 3), date(2026, 12, 12)):
            with self.subTest(as_of=as_of), self.assertRaisesRegex(ValueError, "Stale or future"):
                candidate_universe.issuer_holdings(self.CSV, as_of)

    def test_turnover_ranking_deduplicates_and_reserves_mid_cap_capacity(self):
        large = {"A.US": ("software", 40, 800), "B.US": ("health care", 80, 100),
                 "C.US": ("industrials", 20, 1)}
        mid = {"B.US": ("health care", 80, 100), "D.US": ("energy", 30, 20),
               "E.US": ("real estate", 20, 10)}
        picks = candidate_universe.rank_candidates(large, mid, {"B.US": 200, "E.US": 20}, 3)
        self.assertEqual(list(picks.items()), [("B.US", "health care"), ("A.US", "software"),
                                              ("E.US", "real estate")])

    def test_turnover_ignores_quotes_outside_previous_regular_session(self):
        cutoff = datetime.fromisoformat("2026-11-27T13:00:00-05:00")
        quotes = [NS(symbol=symbol, turnover=turnover, timestamp=datetime.fromisoformat(stamp))
                  for symbol, turnover, stamp in (
                      ("A.US", "90000000", "2026-11-27T13:00:00-05:00"),
                      ("B.US", "140000000", "2026-11-27T13:01:00-05:00"),
                      ("C.US", "190000000", "2026-11-30T10:00:00-05:00"),
                      ("D.US", "140000000", "2026-11-27T09:29:59-05:00"),
                  )]
        invalid = Mock()
        invalid.astimezone.side_effect = OSError("Invalid argument")
        quotes.append(NS(symbol="E.US", turnover=1, timestamp=invalid))
        self.assertEqual(candidate_universe.completed_turnover(quotes, cutoff), {"A.US": 90_000_000})


class TestProfitunityProfile(unittest.TestCase):
    def test_alligator_uses_only_previous_smoothed_values(self):
        prices = list(range(100, 160))
        raw = candles([p + 1 for p in prices], opens=prices, lows=[p - 1 for p in prices])
        cfg = settings(profile="profitunity")
        full = core.prepare_bars(raw, cfg)
        self.assertEqual(full.jaw.first_valid_index(), raw.index[20])
        self.assertEqual(full.teeth.first_valid_index(), raw.index[12])
        self.assertEqual(full.lips.first_valid_index(), raw.index[7])
        self.assertEqual(full.regime.iloc[-1], 1)
        pd.testing.assert_series_equal(full.jaw, strategy.prepare_bars(raw, settings()).balance, check_names=False)
        pd.testing.assert_frame_equal(core.prepare_bars(raw.iloc[:48], cfg), full.iloc[:48])
        self.assertNotIn("profile", config.settings_payload(settings()))
        self.assertEqual(config.settings_payload(cfg)["profile"], "profitunity")

    def test_saucer_matches_histogram_colors_and_requires_balance_pullback(self):
        ao = pd.Series([5.0, 4.0, 2.0, 3.0])
        self.assertEqual(list(momentum.saucer_signals(ao)[0]), [False, False, False, True])
        self.assertTrue(momentum.saucer_signals(-ao)[1].iloc[-1])
        frame = pd.DataFrame({"Low": [101, 99, 101], "High": [104, 102, 105],
                              "Close": [103, 102, 104], "balance": [100, 100, 100]})
        pullback = balance_trade.balance_pullback(frame, 1)[0]
        self.assertEqual(list(pullback), [False, False, True])
        bar = NS(Index=pd.Timestamp("2024-01-01", tz="UTC"), High=105, Low=101, Close=104,
                 previous_close=103, saucer_long=True, balance_pullback_long=bool(pullback.iloc[-1]),
                 balance_bull=True, momentum_bull=True, slope_bull=True, accel_bull=True,
                 regime=1, teeth=102, zone=1, zone_count=3)
        cfg = settings(profile="profitunity")
        chosen = strategy.entry_signal(bar, cfg, 1, 1, 1)
        self.assertEqual((chosen.reason, chosen.price), ("saucer_balance", 105.01))
        bar.balance_pullback_long = False
        self.assertEqual(strategy.entry_signal(bar, cfg, 1, 1, 1).reason, "zone_add")
        bar.zone_count = 5
        self.assertIsNone(strategy.entry_signal(bar, cfg, 1, 1, 1))

    def test_zone_tracks_only_strict_same_color_runs(self):
        ao = pd.Series([0, 1, 2, 3, 4, 5, 6, 7])
        ac = pd.Series([0, 1, 2, 3, 4, 5, 5, 4])
        zone, count = zone_indicator.zone_state(ao, ac)
        self.assertEqual(list(zone), [0, 1, 1, 1, 1, 1, 0, 0])
        self.assertEqual(list(count), [0, 1, 2, 3, 4, 5, 0, 0])
        red, _ = zone_indicator.zone_state(-ao, -ac)
        self.assertEqual(list(red), list(-zone))

    @staticmethod
    def decision_frame():
        return candles([101, 104, 108, 106], opens=[100, 102, 105, 104], lows=[99, 101, 104, 100],
                       closes=[100, 103, 106, 104]).assign(
            next_buy=[101.01, float("nan"), float("nan"), float("nan")],
            buy_center=pd.Timestamp("2024-01-01T00:00:00Z"),
            balance_bull=True, momentum_bull=True, slope_bull=True, accel_bull=True,
            regime=1, teeth=95, saucer_long=False, balance_pullback_long=False,
            previous_close=[99, 100, 103, 106], zone=[0, 1, 1, 0], zone_count=[0, 2, 5, 0],
            raw_long_stop=98, bear_dims=0,
        )

    def test_replay_zone_add_and_protection_use_the_next_bar(self):
        features = self.decision_frame()
        cfg = settings(profile="profitunity")
        with patch.object(execution, "prepare_bars", return_value=features):
            fills, trace, _ = backtest.replay(features, cfg, slip_ticks=0)
        self.assertEqual(list(fills.reason), ["breakout", "zone_add", "zone_stop"])
        self.assertEqual(list(fills.bar), list(features.index[1:]))
        self.assertEqual(fills.signal_bar.iloc[1], features.index[1])
        self.assertEqual(trace.protective_stop.iloc[2], 103.99)

    def test_pending_add_cannot_reopen_after_the_protective_order(self):
        features = self.decision_frame()
        features.loc[features.index[2], ["Open", "Low"]] = [97, 96]
        with patch.object(execution, "prepare_bars", return_value=features):
            fills, _, _ = backtest.replay(features, settings(profile="profitunity"), slip_ticks=0)
        self.assertEqual(list(fills.reason), ["breakout", "protective_stop"])

    def test_paper_consumes_a_filled_zone_setup_after_restart(self):
        features = self.decision_frame().iloc[:2]
        symbol = "SPY.US"
        cfg = settings(profile="profitunity")
        strategy_object = NS(symbols=[symbol], market="LONGBRIDGE", data_key="bars", time_frame="1h",
                             strategy_id="test", minimum_bars=1, settings=cfg)
        sell = NS(id=1, external_id="sell", status="OPEN", order_side="SELL", order_type="STOP",
                  amount=1, remaining=1, metadata={}, filled=0, get_stop_price=lambda: 98.0)
        client = NS(paper=True, trading_enabled=True, get_quote=Mock(return_value=NS(last_done=103)))
        context = Mock()
        context.get_position.return_value = NS(amount=0)
        context.get_orders.return_value = [sell]
        with TemporaryDirectory() as directory, \
                patch.object(paper, "latest_completed_us_bar", return_value=features.index[-1]), \
                patch.object(paper, "is_us_regular_session", return_value=True), \
                patch.object(paper, "is_tradable_quote", return_value=True), \
                patch.object(paper, "prepare_bars", return_value=features):
            paper.FractalPaperControls(client, directory).step(strategy_object, context, {"bars": features})
            metadata = context.create_order.call_args.kwargs["metadata"]
            self.assertEqual(metadata["setup_id"], f"zone_add:{features.index[-1].isoformat()}")
            buy = NS(id=2, status="CLOSED", order_side="BUY", order_type="STOP", filled=1, metadata=metadata)
            sell.amount = sell.remaining = 2
            context.get_orders.return_value = [sell, buy]
            paper.FractalPaperControls(client, directory).step(strategy_object, context, {"bars": features})
        context.create_order.assert_called_once()
