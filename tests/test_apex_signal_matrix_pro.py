"""ASM 的历史时序、选股清单与模拟订单集成。"""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import importlib
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import numpy as np
import pandas as pd

from investing_algorithm_framework import LongbridgeClient, LongbridgeOAuthCredential, TimeFrame
from investing_algorithm_framework.infrastructure.database import teardown_sqlalchemy
from investing_algorithm_framework.infrastructure.longbridge import NEW_YORK, execution, operations, sdk
from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json


PACKAGE = "examples.algorithm_examples.strategies_showcase.29_apex_signal_matrix_pro"
engine = importlib.import_module(f"{PACKAGE}.engine")
market_data = importlib.import_module(f"{PACKAGE}.market")
screener = importlib.import_module(f"{PACKAGE}.screener")
strategy_module = importlib.import_module(f"{PACKAGE}.strategy")
paper = importlib.import_module(f"{PACKAGE}.paper_app")


def make_bars(index, close, *, spread=.35, volume=None):
    close = np.asarray(close)
    if volume is None:
        volume = np.full(len(close), 1_000_000)
    return pd.DataFrame(
        {"Open": close - spread / 2, "High": close + spread,
         "Low": close - spread, "Close": close, "Volume": volume}, index=index,
    )


def weekdays(*args, **kwargs):
    start, end = args[-2:]
    assert (end - start).days <= 31
    return NS(trading_days=list(pd.bdate_range(start, end).date), half_trading_days=[])


def bullish_fixture():
    days = pd.bdate_range("2024-01-01", periods=180, tz=NEW_YORK)
    stamp = pd.DatetimeIndex([day + pd.Timedelta(hours=9 + h, minutes=30)
                              for day in days for h in range(7)]).tz_convert("UTC")
    rng = np.random.default_rng(29)
    close = 100 * np.exp(np.cumsum(rng.normal(.0009, .005, len(stamp))))
    base = make_bars(stamp, close, volume=rng.integers(600_000, 2_700_000, len(stamp)))
    group = [day + pd.Timedelta(hours=9 if h < 4 else 13, minutes=30)
             for day in days for h in range(7)]
    higher = base.groupby(pd.DatetimeIndex(group).tz_convert("UTC")).agg(
        {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"})
    client = NS(quote=NS(trading_days=weekdays))
    history = market_data.MarketHistory(client, Path("."))
    result = history.evaluate(base, higher, engine.Settings())
    candidates = result.index[(result.signal_long & ~result.exit_long).to_numpy()]
    for start in reversed(candidates):
        local = start.tz_convert(NEW_YORK)
        if local.date() < days[155].date() or local.hour >= 14:
            continue
        i = base.index.get_loc(start)
        candidate = history.evaluate(base.iloc[i+1-600:i+1], higher, engine.Settings()).iloc[-1]
        _, room = engine.target_room(candidate, engine.Settings(), "long")
        if i + 1 < len(base) and candidate.signal_long and not candidate.exit_long and room > 1.1:
            return base, higher, start
    raise AssertionError("No executable default ASM signal in fixed synthetic history")


class TestApexSignalMatrixPro(unittest.TestCase):
    def test_pivots_and_high_timeframe_are_prefix_invariant(self):
        higher_open = pd.date_range("2024-01-01", periods=80, freq="4h", tz="UTC")
        higher = make_bars(higher_open, 100 + np.arange(len(higher_open)) * .2)
        ends = higher_open + pd.Timedelta(hours=4)
        index = pd.date_range(higher_open[0], ends[-1], freq="h")
        close = 101 + np.arange(len(index)) * .02 + np.sin(np.arange(len(index)) / 3)
        base = make_bars(index, close)
        result = engine.evaluate(base, higher, higher_ends=ends)
        prefix_end = ends[-2] - pd.Timedelta(hours=1)
        prior = ends <= prefix_end
        partial = engine.evaluate(base.loc[:prefix_end], higher.loc[prior], higher_ends=ends[prior])
        pd.testing.assert_frame_equal(partial, result.loc[:prefix_end])
        assert not result.loc[ends[0] - pd.Timedelta(hours=1), "htf_long"]
        assert result.loc[ends[1], "htf_long"]
        high, = np.flatnonzero(np.isfinite(engine._confirmed_pivots(
            np.array([1, 2, 5, 5, 1, 2, 1]), 2, True)))
        assert high == 5  # 相同高点取最后一个，并延迟右侧 2 根确认。
        assert result.rr_long.dropna().eq(2).all()


    def test_confirmation_cooldown_and_reversal_trail(self):
        config = engine.Settings(cooldown=2)
        frame = pd.DataFrame({
            "Close": [100, 103, 103, 100], "candidate_long": [True, False, False, False],
            "candidate_short": [False, True, True, False],
            "score_long": [82, 75, 45, 40], "score_short": [50, 55, 85, 80],
            "confidence": [90] * 4, "stop_long": [98] * 4, "stop_short": [110] * 4,
            "trail_long": [99, 101, 101, 101], "trail_short": [107, 107, 107, 105],
        })
        engine._trade_map(frame, config)
        assert frame.signal_long.tolist() == [True, False, False, False]
        assert frame.signal_short.tolist() == [False, False, True, False]
        assert frame.strong_short.tolist() == [False, False, True, False]
        assert frame.active_trail.tolist() == [99, 101, 107, 105]
        engine._trade_map(frame, engine.Settings(cooldown=2, legacy_trail_carry=True))
        assert frame.exit_short.iloc[2]
        assert frame.exit_reason.iloc[2] == "trail"
        assert frame.map_side.iloc[2] == -1


    @unittest.skipUnless(importlib.util.find_spec("longbridge"), "Longbridge SDK not installed")
    def test_market_ends_at_half_day_close(self):
        half = date(2025, 7, 3)
        client = NS(quote=NS(trading_days=lambda *args: NS(trading_days=[], half_trading_days=[half])))
        history = market_data.MarketHistory(client, Path("."))
        stamp = pd.DatetimeIndex(["2025-07-03 09:30"], tz=NEW_YORK)
        assert history.ends(stamp, "4h")[0].tz_convert(NEW_YORK).hour == 13


    @unittest.skipUnless(importlib.util.find_spec("longbridge"), "Longbridge SDK not installed")
    def test_research_strategy_exports_short_signals(self):
        base, higher, _ = bullish_fixture()

        def inverse(frame):
            return frame.assign(Open=10000 / frame.Open, Close=10000 / frame.Close,
                                High=10000 / frame.Low, Low=10000 / frame.High)

        client = NS(quote=NS(trading_days=weekdays))
        history = market_data.MarketHistory(client, Path("."))
        strategy = strategy_module.ApexSignalMatrix("AAPL.US")
        data = {
            strategy.data_key: inverse(base), strategy.higher_key: inverse(higher),
            "higher_ends": history.ends(higher.index, "4h"),
        }
        frame = strategy.prepare(data)
        assert frame.signal_short.any()
        assert frame.exit_short.any()
        assert {series.side.value for series in strategy.generate_signal_series(data)} == {
            "open_long", "open_short", "close_long", "close_short"
        }
        data.pop("higher_ends")
        pd.testing.assert_series_equal(strategy.prepare(data).signal_short, frame.signal_short)

    @unittest.skipUnless(importlib.util.find_spec("longbridge"), "Longbridge SDK not installed")
    def test_scan_snapshot_and_real_order_pipeline(self):
        with TemporaryDirectory() as tmp:
            self._run_order_pipeline(Path(tmp), bullish_fixture())


    def _run_order_pipeline(self, tmp_path, bars):
        base, higher, start = bars
        now = (start + pd.Timedelta(hours=1, seconds=30)).to_pydatetime()
        symbol = "AAPL.US"
        # 选股不执行订单。这里用同一组 OHLCV 同时验证扫描、账户入场和止损重启。
        api = sdk()
        client = LongbridgeClient(LongbridgeOAuthCredential("test"), paper=True, trading_enabled=True)
        client.quote, client.trade = Mock(), Mock()
        client.quote.trading_days.side_effect = weekdays
        client.retain_subscriptions = Mock()

        def bars_at(period):
            source = base if period != "4h" else higher
            as_of = now
            if period != "4h":
                returns = source.loc[source.index + pd.Timedelta(hours=1) <= as_of]
                if len(returns) and now > start + pd.Timedelta(hours=2):
                    # 一根收盘跌破账本固定止损。出售前报价仍高于零。
                    returns = returns.copy()
                    returns.loc[returns.index[-1], ["Open", "High", "Low", "Close"]] = 10.0
            else:
                calendar_history = market_data.MarketHistory(client, tmp_path)
                ends = calendar_history.ends(source.index, "4h")
                returns = source.loc[ends <= as_of]
            return returns.iloc[-600:]

        def get_candles(_, period, **kwargs):
            period = TimeFrame.from_value(period).value
            frame = bars_at(period).iloc[-kwargs.get("count", 60):]
            return [NS(timestamp=row.Index.to_pydatetime(), open=row.Open,
                       high=row.High, low=row.Low, close=row.Close, volume=row.Volume)
                    for row in frame.itertuples()]

        client.get_candlesticks = get_candles
        client.quote.history_candlesticks_by_offset.side_effect = (
            lambda ticker, period, *args: get_candles(
                ticker, "4h" if period == api.Period.Min_240 else "1h", count=600)
        )
        market = market_data.MarketHistory(client, tmp_path)
        market.history = lambda _, period, unused: bars_at(period)

        def daily(ticker, through, unused_count):
            idx = pd.bdate_range(end=through, periods=25, tz=NEW_YORK)
            turnover = {"AAPL.US": 100_000_000, "JPM.US": 60_000_000, "LOW.US": 100_000}
            return make_bars(idx, np.linspace(100, 120, len(idx))).assign(DollarVolume=turnover[ticker])

        market.source.daily = daily
        pool = screener.scan(market, ["JPM.US", "LOW.US", symbol], now, size=1)
        assert [row["symbol"] for row in pool["selected"]] == [symbol], pool
        assert pool["selected"][0]["signal"]
        assert pool["rejected"] == {
            "LOW.US": "daily_turnover_below_minimum", "JPM.US": "below_pool_cutoff",
        }
        universe = tmp_path / "universe"
        location = screener.pool_path(universe, pool["trading_date"], "long")
        atomic_json(location, pool)
        with self.assertRaises(ValueError):
            screener.load_pool(universe, start.date(), now - timedelta(minutes=1))

        original_close = float(base.loc[start, "Close"])
        client.get_quote = lambda _: NS(timestamp=now - timedelta(seconds=1),
                                        trade_status=api.TradeStatus.Normal, last_done=original_close,
                                        volume=100)
        client.get_depth = lambda _: NS(bids=[NS(price=original_close)],
                                         asks=[NS(price=original_close + .01)])
        client.trade.account_balance.return_value = [NS(cash_infos=[
            NS(currency="USD", available_cash=Decimal(50_000))
        ])]
        orders, reports = [], {}

        def positions(symbols=None):
            amount = sum((1 if item["side"] == api.OrderSide.Buy else -1)
                         * reports[str(i)].executed_quantity for i, item in enumerate(orders, 1))
            return NS(channels=[NS(positions=[
                NS(symbol=symbol, quantity=amount, available_quantity=amount)
            ] if amount else [])])

        def submit(**args):
            orders.append(args)
            oid = str(len(orders))
            reports[oid] = NS(order_id=oid, status=api.OrderStatus.New, executed_quantity=Decimal(0),
                              executed_price=None, quantity=args["submitted_quantity"],
                              charge_detail=None, updated_at=now)
            return NS(order_id=oid)

        def fill(oid):
            order = reports[oid]
            order.status = api.OrderStatus.Filled
            order.executed_quantity = order.quantity
            order.executed_price = Decimal(str(original_close))
            order.updated_at = now

        client.trade.stock_positions.side_effect = positions
        client.trade.today_orders.side_effect = lambda: list(reports.values())
        client.trade.submit_order.side_effect = submit
        client.trade.order_detail.side_effect = reports.__getitem__
        args = NS(directory=tmp_path / "paper", universe_dir=universe, capital=20_000,
                  peer_directory=[], allow_external_positions=False)

        def session():
            return paper.PaperSession(client, args, clock=lambda: now)

        try:
            with (patch.object(execution, "datetime", wraps=datetime) as clock,
                  patch.object(strategy_module, "datetime", clock),
                  patch.object(operations, "datetime", clock)):
                clock.now.side_effect = lambda tz: now.astimezone(tz)
                runner = session()
                client.trading_enabled = False
                preflight = runner.checks()
                assert preflight["ready"], preflight
                assert not orders
                client.trading_enabled = True
                report = runner.tick()
                assert len(orders) == 1, report
                assert orders[0]["side"] == api.OrderSide.Buy
                assert orders[0]["order_type"] == api.OrderType.LO
                fill("1")
                runner.tick()
                pool["selected"] = []
                atomic_json(location, pool)
                teardown_sqlalchemy()
                now += timedelta(hours=1)
                runner = session()
                report = runner.tick()
                assert report["selected"] == []
                assert report["managed"] == [symbol]
                assert len(orders) == 2, report
                assert orders[1]["side"] == api.OrderSide.Sell
                assert orders[1]["order_type"] == api.OrderType.MO
                assert report["recent_orders"][0]["signal_source"] == "asm_stop"
                assert len(orders) == 2
                fill("2")
                assert runner.tick()["positions"] == {}
                assert len(orders) == 2
        finally:
            teardown_sqlalchemy()
