"""离线模拟券商与订单账户，验证真实框架策略和退出状态机。"""

import importlib
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import pandas as pd

from investing_algorithm_framework import LongbridgeClient, LongbridgeOAuthCredential
from investing_algorithm_framework.infrastructure.database import teardown_sqlalchemy
from investing_algorithm_framework.infrastructure.longbridge import execution, operations, sdk
from investing_algorithm_framework.infrastructure.longbridge.runner import single_runner
from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

vwap = importlib.import_module(
    "examples.algorithm_examples.strategies_showcase.28_anchored_session_vwap.strategy"
)
paper = importlib.import_module(
    "examples.algorithm_examples.strategies_showcase.28_anchored_session_vwap.paper_app"
)
universe = importlib.import_module(
    "examples.algorithm_examples.strategies_showcase.28_anchored_session_vwap.universe"
)


class TestVWAPPaper(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec("longbridge"), "Longbridge SDK not installed")
    def test_paper_app_books_entry_and_both_exits(self):
        api = sdk()
        bars = pd.date_range("2025-03-10 09:30", periods=22, freq="5min", tz=vwap.NY)
        signal_bar = bars[-1]
        start = (signal_bar + pd.Timedelta(minutes=5, seconds=30)).to_pydatetime()

        def candles(symbol):
            for i, stamp in enumerate(bars):
                price = 100 if symbol == "QQQ.US" or i >= 20 else (97 if i % 2 else 103)
                low, close, volume = price, price, 10
                if symbol == "SPY.US" and i == 21:
                    low, close, volume = 90, 98, 30
                yield NS(timestamp=stamp.to_pydatetime(), open=price, high=price,
                         low=low, close=close, volume=volume)

        for reason, trigger in (("vwap_target", "target_price"), ("vwap_stop", "initial_stop_price")):
            with self.subTest(reason=reason), TemporaryDirectory() as directory:
                try:
                    self._run_paper_trade(api, Path(directory), start, candles, reason, trigger)
                finally:
                    teardown_sqlalchemy()

    def _run_paper_trade(self, api, directory, start, candles, reason, trigger):
        args = NS(universe_dir=None, directory=directory, capital=10000, spy_filter=False,
                  fee_bps=2.5, exit_slip_bps=2, peer_directory=[], allow_external_positions=True)
        client = LongbridgeClient(LongbridgeOAuthCredential("test"), paper=True, trading_enabled=True)
        client.quote, client.trade = Mock(), Mock()
        client.quote.trading_days.return_value = NS(trading_days=[start.date()], half_trading_days=[])
        client.quote.history_candlesticks_by_date.return_value = []
        snapshot = {symbol: list(candles(symbol)) for symbol in paper.SYMBOLS}
        client.get_candlesticks = lambda symbol, *args, **kwargs: snapshot[vwap.us_symbol(symbol)]
        now, bid, cash = start, 98.49, Decimal(10000)
        client.get_quote = lambda symbol: NS(timestamp=now - timedelta(seconds=1),
                                             trade_status=api.TradeStatus.Normal,
                                             last_done=bid, volume=100)
        client.get_depth = lambda symbol: NS(bids=[NS(price=bid)], asks=[NS(price=bid + 0.01)])
        submitted, reports = [], {}

        def positions(symbols=None):
            quantity = sum((1 if order["side"] == api.OrderSide.Buy else -1)
                           * reports[str(i)].executed_quantity
                           for i, order in enumerate(submitted, 1))
            own = [NS(symbol="SPY.US", quantity=quantity, available_quantity=quantity)] if quantity else []
            if symbols is None:
                own.append(NS(symbol="HIMS.US", quantity=17, available_quantity=17))
            return NS(channels=[NS(positions=own)])

        def submit(**kwargs):
            submitted.append(kwargs)
            order_id = str(len(submitted))
            reports[order_id] = NS(order_id=order_id, status=api.OrderStatus.New,
                                   executed_quantity=Decimal(0), executed_price=None,
                                   quantity=kwargs["submitted_quantity"], charge_detail=None,
                                   updated_at=now)
            return NS(order_id=order_id)

        def fill(order_id, quantity, price):
            report = reports[order_id]
            report.status = (api.OrderStatus.Filled if quantity == report.quantity
                             else api.OrderStatus.PartialFilled)
            report.executed_quantity, report.executed_price = quantity, Decimal(price)
            report.updated_at = now

        client.trade.account_balance.side_effect = lambda: [
            NS(cash_infos=[NS(currency="USD", available_cash=cash)])
        ]
        client.trade.stock_positions.side_effect = positions
        client.trade.today_orders.side_effect = lambda: list(reports.values())
        client.trade.submit_order.side_effect = submit
        client.trade.order_detail.side_effect = reports.__getitem__

        def restart():
            session = paper.PaperSession(client, args)
            session.refresh(now)
            for strategy in session.members:
                strategy.runtime.clock = lambda: now
            return session

        with patch.object(execution, "datetime", wraps=datetime) as clock, patch.object(vwap, "datetime", clock):
            clock.now.side_effect = lambda tz: now.astimezone(tz)
            session = restart()
            report = session.tick()
            self.assertEqual(len(submitted), 1, report)
            self.assertEqual(report["external_positions"], {"HIMS.US": 17.0})
            self.assertEqual(submitted[0]["order_type"], api.OrderType.LO)
            self.assertEqual(submitted[0]["side"], api.OrderSide.Buy)
            buy, = session.app.container.order_service().get_all()
            self.assertEqual(buy.metadata["signal_source"], "session_vwap")
            self.assertEqual(buy.strategy_id, "session-vwap-SPY.US")
            signal_time = start - timedelta(minutes=5, seconds=30)
            self.assertEqual(buy.metadata["signal_bar"], signal_time.astimezone(timezone.utc).isoformat())
            quantity = reports["1"].quantity
            self.assertGreater(quantity, 1)
            self.assertEqual(report["working_orders"][0]["side"], "BUY")

            now += timedelta(minutes=1)
            fill("1", quantity, "98.50")
            self.assertEqual(session.tick()["positions"], {"SPY.US": float(quantity)})
            bid = buy.metadata[trigger]
            now += timedelta(minutes=1)
            if reason == "vwap_stop":
                cash = Decimal(0)
            report = session.tick()
            self.assertEqual(len(submitted), 2, report)
            if reason == "vwap_stop":
                self.assertIn("Broker USD available cash does not cover the local cash budget",
                              report["entry_blockers"])
            self.assertEqual(submitted[1]["order_type"], api.OrderType.MO)
            self.assertEqual(submitted[1]["side"], api.OrderSide.Sell)
            self.assertEqual(submitted[1]["submitted_quantity"], quantity)
            sell, = [o for o in session.app.container.order_service().get_all() if o.order_side == "SELL"]
            self.assertEqual(sell.metadata["signal_source"], reason)
            self.assertEqual(sell.metadata["trigger_bid"], bid)
            self.assertEqual(sell.metadata[trigger], bid)

            now += timedelta(minutes=1)
            fill("2", Decimal(1), str(bid))
            teardown_sqlalchemy()
            session = restart()
            report = session.tick()
            self.assertEqual(report["positions"], {"SPY.US": float(quantity - 1)})
            self.assertEqual(report["working_orders"][0]["filled"], 1)
            self.assertNotIn("Broker/local positions differ; reconcile before new entries",
                             report["entry_blockers"])
            self.assertAlmostEqual(report["risk_used_usd"],
                                   float(quantity - 1) * buy.metadata["stop_distance"])
            self.assertEqual(len(submitted), 2)

            now += timedelta(minutes=1)
            fill("2", quantity, str(bid))
            report = session.tick()
            self.assertEqual(report["positions"], {})
            self.assertEqual(report["working_orders"], [])
            self.assertEqual(len(submitted), 2)
            self.assertEqual(report["strategies"]["SPY.US"]["reason"], "exit_complete")
            sell_receipt, buy_receipt = report["recent_orders"]
            self.assertEqual([sell_receipt["broker_id"], buy_receipt["broker_id"]], ["2", "1"])
            self.assertEqual(sell_receipt["signal_source"], reason)
            self.assertEqual(sell_receipt["status"], "CLOSED")
            self.assertEqual(sell_receipt["filled"], float(quantity))
            self.assertAlmostEqual(sell_receipt["average_fill_price"], bid)

    def test_liquidity_snapshot_uses_exact_days_and_caps_individual_stocks(self):
        target = datetime.now(vwap.NY).date() + timedelta(days=1)
        days = list(pd.bdate_range(end=target - timedelta(days=1), periods=20).date)
        api = NS(Period=NS(Day=1), AdjustType=NS(NoAdjust=1), TradeSessions=NS(Intraday=1),
                 OpenApiException=RuntimeError)
        histories = {}
        definitions = [
            ("AAPL.US", "stock", "tech", 200e6, 50),
            ("MSFT.US", "stock", "tech", 190e6, 50),
            ("QQQ.US", "etf", "tech", 180e6, 50),
            ("XOM.US", "stock", "energy", 170e6, 50),
            ("LOW.US", "stock", "consumer", 90e6, 50),
            ("BAC.US", "stock", "financial", 200e6, 5),
            ("AMD.US", "stock", "tech", 300e6, 50),
        ]
        candidates = {}
        for symbol, asset, group, turnover, close in definitions:
            candidates[symbol] = dict(symbol=symbol, asset=asset, group=group)
            available = days[1:] if symbol == "AMD.US" else days
            histories[symbol] = [
                NS(timestamp=universe.session_open(day), turnover=turnover, close=close)
                for day in available
            ]
            histories[symbol].append(NS(timestamp=universe.session_open(target),
                                        turnover=900e6, close=999))
        source = NS(history=lambda symbol, *args: histories[symbol])
        with patch.object(universe, "sdk", return_value=api):
            snapshot = universe.scan(source, candidates, target, days, size=3,
                                     sector_cap=1, events={"XOM.US": ["earnings"]})
        self.assertEqual([r["symbol"] for r in snapshot["selected"]],
                         ["AAPL.US", "QQQ.US", "XOM.US"])
        self.assertEqual(snapshot["selected"][0]["previous_close"], 50)
        self.assertEqual(snapshot["selected"][-1]["events"], ["earnings"])
        self.assertEqual(snapshot["rejected"]["MSFT.US"], "sector_cap")
        self.assertEqual(snapshot["rejected"]["AMD.US"], "missing_daily_bar")
        self.assertEqual(snapshot["rejected"]["LOW.US"], "below_minimum_price_or_turnover")
        self.assertEqual(snapshot["rejected"]["BAC.US"], "below_minimum_price_or_turnover")
        with TemporaryDirectory() as directory:
            path = Path(directory)
            dated = path / f"{target}.json"
            atomic_json(dated, snapshot)
            self.assertEqual(tuple(universe.load_universe(path, universe.session_open(target))),
                             ("AAPL.US", "QQQ.US", "XOM.US"))
            snapshot["generated_at"] = universe.session_open(target).isoformat()
            atomic_json(dated, snapshot)
            with self.assertRaises(ValueError):
                universe.load_universe(path, universe.session_open(target))

    def test_ranked_cycle_runs_exits_first_and_preserves_order_attribution(self):
        context = NS(_current_strategy_id="ranked-vwap")
        executor = Mock()
        members, executed = [], []

        def rank(signal):
            self.assertEqual(executed[0][:2], ("session-vwap-AMD.US", "AMD.US"))
            return {"SPY.US": 1, "QQQ.US": 3}[signal.symbol]

        executor.rank_entry.side_effect = rank
        for ticker, side in (("SPY.US", vwap.SignalSide.OPEN_LONG),
                             ("QQQ.US", vwap.SignalSide.OPEN_LONG),
                             ("AMD.US", vwap.SignalSide.CLOSE_LONG)):
            member = vwap.AnchoredSessionVWAP(symbol=ticker, runtime=NS(status={}))
            member.generate_signals = Mock(return_value=[vwap.Signal(ticker, side)])
            member.run_collected_signals = Mock(side_effect=lambda ctx, _, signals: executed.append(
                (ctx._current_strategy_id, signals[0].symbol, signals[0].metadata.get("entry_rank_score"))
            ))
            members.append(member)
        portfolio = vwap.RankedVWAPPortfolio(members, executor)
        portfolio.run_strategy(context, {})
        self.assertEqual(executed, [
            ("session-vwap-AMD.US", "AMD.US", None),
            ("session-vwap-QQQ.US", "QQQ.US", 3),
            ("session-vwap-SPY.US", "SPY.US", 1),
        ])
        self.assertEqual(context._current_strategy_id, "ranked-vwap")
        self.assertTrue(all(member.generate_signals.call_count == 1 for member in members))

    def test_ranker_rechecks_cost_and_blocks_group_with_open_buy(self):
        client = NS()
        executor = vwap.VWAPExecutor(client, ranked=True)
        book = NS(asks=[NS(price=100)], bids=[NS(price=99.99)])
        metadata = {"initial_stop_price": 99, "target_price": 101, "risk_group": "tech",
                    "signal_bar": (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()}
        self.assertGreater(executor._entry_score(metadata, book), 0)
        intent = NS(full_symbol="QQQ.US/USD")
        context = Mock()
        context.get_open_trades.return_value = []
        context.get_orders.return_value = [
            NS(status="OPEN", metadata={"risk_group": "tech"}),
        ]
        self.assertIsNone(executor.cap_entry_amount(intent, context, metadata, 5, book))
        self.assertEqual(client.execution_issues["QQQ.US"], "risk_group_occupied")
        metadata["target_price"] = 100.01
        self.assertIsNone(executor.cap_entry_amount(intent, context, metadata, 5, book))
        self.assertEqual(client.execution_issues["QQQ.US"], "nonpositive_net_target_space")

    def test_missing_pool_registers_existing_symbols_for_exit_only(self):
        client = LongbridgeClient(LongbridgeOAuthCredential("test"), paper=True)
        with TemporaryDirectory() as directory:
            path = Path(directory)
            args = NS(universe_dir=path / "snapshots", directory=path / "account",
                      capital=100000, spy_filter=True, fee_bps=2.5, exit_slip_bps=2,
                      peer_directory=[], allow_external_positions=False)
            session = paper.PaperSession(client, args)
            try:
                with patch.object(paper, "retained_symbols", return_value={"NVDA.US"}):
                    session.refresh(datetime.now(timezone.utc))
                self.assertEqual(session.selected, ())
                self.assertEqual(session.tracked, ("NVDA.US",))
                self.assertFalse(session.members[0].entry_enabled)
                self.assertFalse(session.members[0].spy_filter)
                self.assertIsNotNone(session.selection_issue)
            finally:
                teardown_sqlalchemy()

    def test_fixed_pool_keeps_dropped_symbols_for_exit_only(self):
        client = LongbridgeClient(LongbridgeOAuthCredential("test"), paper=True)
        with TemporaryDirectory() as directory:
            args = NS(universe_dir=None, directory=Path(directory), capital=100000,
                      spy_filter=True, fee_bps=2.5, exit_slip_bps=2,
                      peer_directory=[], allow_external_positions=False)
            session = paper.PaperSession(client, args)
            marker = args.directory / "longbridge_submissions" / "NVDA.US.json"
            atomic_json(marker, {"order_id": "42"})
            try:
                session.refresh(datetime.now(timezone.utc))
                self.assertEqual(session.selected, paper.SYMBOLS)
                self.assertEqual(session.tracked, (*paper.SYMBOLS, "NVDA.US"))
                self.assertFalse(session.members[-1].entry_enabled)
                marker.unlink()
                session.refresh(datetime.now(timezone.utc))
                self.assertEqual(session.tracked, paper.SYMBOLS)
            finally:
                teardown_sqlalchemy()

    def test_real_app_registers_two_strategies_without_broker_access(self):
        client = LongbridgeClient(LongbridgeOAuthCredential("test"), paper=True)
        with TemporaryDirectory() as directory:
            try:
                app = paper.build_app(client, Path(directory), 100000, spy_filter=True)
                algorithm = app.get_algorithm()
                self.assertEqual({s.symbol for s in algorithm.strategies},
                                 {"SPY.US/USD", "QQQ.US/USD"})
                self.assertEqual({s.schedule.step().total_seconds()
                                  for s in algorithm.strategies}, {60})
                self.assertFalse(client.trading_enabled)
                self.assertNotIn("trade", vars(client))
                self.assertNotIn("quote", vars(client))
            finally:
                teardown_sqlalchemy()

    def test_history_backfill_excludes_unconfirmed_bars(self):
        date_index = pd.date_range("2025-11-28 09:30", periods=9, freq="5min", tz=vwap.NY)
        raw = pd.DataFrame({
            "Open": 100.0, "High": 100.0, "Low": 100.0, "Close": 100.0, "Volume": 50.0,
        }, index=date_index)
        recent = raw.iloc[4:8].copy()
        recent.loc[date_index[4], "Volume"] = 100
        client = NS(quote=Mock())
        client.quote.history_candlesticks_by_date.return_value = []
        strategy = vwap.AnchoredSessionVWAP(runtime=NS(client=client))
        api = NS(Period=NS(Min_5="5m"), AdjustType=NS(NoAdjust="raw"),
                 TradeSessions=NS(Intraday="rth"))
        with (
            patch.object(vwap, "sdk", return_value=api),
            patch.object(vwap, "us_calendar", return_value=NS(
                trading_days=[], half_trading_days=[date_index[0].date()],
            )),
            patch.object(vwap, "candle_frame", return_value=raw),
        ):
            data = {strategy.data_key: recent}
            merged = strategy._bars(data, strategy.data_key)
            self.assertTrue(merged.index.equals(date_index[:8]))
            self.assertEqual(merged.loc[date_index[4], "Volume"], 100)
            self.assertTrue(strategy.prepare(data).vwap.notna().all())
            client.quote.history_candlesticks_by_date.assert_called_once()

    def test_account_snapshot_detects_orders_and_combines_channels(self):
        statuses = NS(Filled="filled", Canceled="canceled",
                      PartialWithdrawal="partial_withdrawal",
                      Expired="expired", Rejected="rejected")
        client = NS(paper=True, trade=Mock())
        client.trade.account_balance.return_value = [
            NS(cash_infos=[NS(currency="USD", available_cash=100000)])
        ]
        client.trade.stock_positions.return_value = NS(channels=[
            NS(positions=[NS(symbol="SPY.US", quantity=2)]),
            NS(positions=[NS(symbol="SPY.US", quantity=3)]),
        ])
        client.trade.today_orders.return_value = [
            NS(status="open", order_id="12"), NS(status="filled", order_id="13"),
        ]
        app = Mock()
        app.container.order_service.return_value.get_all.return_value = []
        app.container.position_service.return_value.get_all.return_value = [
            NS(symbol="SPY.US", amount=5),
        ]
        app.container.portfolio_service.return_value.get_all.return_value = []
        with TemporaryDirectory() as directory, patch.object(
            operations, "sdk", return_value=NS(OrderStatus=statuses),
        ):
            app.config = {"RESOURCE_DIRECTORY": str(Path(directory))}
            result = operations.reconcile_account(client, app, 100000)
            self.assertEqual(result["broker_positions"], {"SPY.US": 5.0})
            self.assertEqual(result["entry_blockers"], [
                "Unknown working broker orders; reconcile before new entries",
            ])
            client.trade.today_orders.return_value.pop(0)
            result = operations.reconcile_account(client, app, 100000)
            self.assertEqual(result["entry_blockers"], [])
            client.trade.stock_positions.return_value.channels[0].positions.append(
                NS(symbol="HIMS.US", quantity=8)
            )
            result = operations.reconcile_account(client, app, 100000, allow_external_positions=True)
            self.assertEqual(result["external_positions"], {"HIMS.US": 8.0})
            self.assertEqual(result["entry_blockers"], [])
            client.trade.stock_positions.return_value.channels[1].positions[0].quantity = 2
            result = operations.reconcile_account(client, app, 100000, allow_external_positions=True)
            self.assertIn("Broker/local positions differ; reconcile before new entries",
                          result["entry_blockers"])

    def test_reconciliation_is_shared_per_tick_and_recovers(self):
        client, app = NS(), Mock()
        reconciliation = paper.PaperReconciliation(client, app, 100000)
        with patch.object(paper, "reconcile_account", side_effect=[
            {"entry_blockers": ["Unknown working broker orders"], "external_positions": {}},
            RuntimeError("broker unavailable"),
            {"entry_blockers": [], "external_positions": {}},
        ]) as read:
            reconciliation.execute(None, None, None)
            reconciliation.execute(None, None, None)
            self.assertEqual(read.call_count, 1)
            self.assertEqual(client.entry_blockers, ["Unknown working broker orders"])
            reconciliation.checked = False
            reconciliation.execute(None, None, None)
            self.assertIn("broker unavailable", client.entry_blockers[0])
            reconciliation.checked = False
            reconciliation.execute(None, None, None)
            self.assertEqual(client.entry_blockers, [])

    def test_windows_or_posix_lock_releases(self):
        with TemporaryDirectory() as directory:
            with single_runner(directory), self.assertRaises(RuntimeError):
                with single_runner(directory):
                    self.fail("Second runner acquired the same directory")
            with single_runner(directory):
                pass

    def test_freezes_stop_target_and_guards_ask(self):
        strategy = vwap.AnchoredSessionVWAP(runtime=NS(status={}))
        trade = NS(id=1, strategy_id=strategy.strategy_id,
                   buy_order=NS(metadata={"initial_stop_price": 97, "target_price": 100}))
        context = Mock()
        context.get_open_trades.return_value = [trade]
        for bid, source in [(98, None), (97, "vwap_stop"), (101, "vwap_target")]:
            context.get_latest_price.return_value = bid
            signals = list(strategy.generate_risk_signals(context))
            self.assertEqual([s.source for s in signals], [source] if source else [])
        context.get_latest_price.return_value = None
        self.assertEqual(list(strategy.generate_risk_signals(context)), [])
        self.assertEqual(strategy.runtime.status["risk_check"], "missing_bid")
        executor = vwap.VWAPExecutor(NS())
        result = executor.cap_entry_amount(NS(full_symbol="SPY.US/USD"), context,
                                           trade.buy_order.metadata, 5, NS(asks=[NS(price=100)]))
        self.assertIsNone(result)
        self.assertEqual(executor.client.execution_issues["SPY.US"], "ask_at_or_above_vwap_target")
        executor.client.external_positions = {"SPY.US": 2}
        result = executor.cap_entry_amount(NS(full_symbol="SPY.US/USD"), context,
                                           trade.buy_order.metadata, 5, NS(asks=[NS(price=98)]))
        self.assertIsNone(result)
        self.assertEqual(executor.client.execution_issues["SPY.US"], "external_position_on_symbol")

    def test_fixed_pool_rejects_entry_already_at_stop_or_without_net_reward(self):
        client = NS()
        executor = vwap.VWAPExecutor(client)
        intent = NS(full_symbol="SPY.US/USD")
        meta = {"initial_stop_price": 99.99, "target_price": 101.0}
        book = NS(asks=[NS(price=100.0)], bids=[NS(price=99.99)])
        self.assertIsNone(executor.cap_entry_amount(intent, Mock(), meta, 2, book))
        self.assertEqual(client.execution_issues["SPY.US"], "bid_at_or_below_initial_stop")
        meta.update(initial_stop_price=99, target_price=100.01)
        self.assertIsNone(executor.cap_entry_amount(intent, Mock(), meta, 2, book))
        self.assertEqual(client.execution_issues["SPY.US"], "nonpositive_net_target_space")
        client.entry_blockers = ["Unreconciled Longbridge submission for QQQ.US"]
        meta["target_price"] = 101
        self.assertIsNone(executor.cap_entry_amount(intent, Mock(), meta, 2, book))
        self.assertEqual(client.execution_issues["SPY.US"], "account_entry_blocked")
        client.entry_blockers = []
        meta["signal_bar"] = (datetime.now(timezone.utc) - timedelta(minutes=7)).isoformat()
        self.assertIsNone(executor.cap_entry_amount(intent, Mock(), meta, 2, book))
        self.assertEqual(client.execution_issues["SPY.US"], "entry_signal_expired")

    def test_half_day_cancel_fill_race_and_restart_without_bars(self):
        now = datetime(2025, 11, 28, 12, 55, tzinfo=ZoneInfo("America/New_York"))
        client = NS(trading_enabled=True)
        context = Mock()
        orders = [NS(id=1, order_side="BUY", status="OPEN", external_id="42",
                     metadata={}, created_at=now)]
        context.get_orders.side_effect = lambda **kwargs: list(orders)
        context.get_position.return_value = NS(amount=0)
        context.get_open_trades.return_value = []
        calendar = NS(trading_days=[], half_trading_days=[now.date()])
        with TemporaryDirectory() as directory, patch.object(vwap, "us_calendar", return_value=calendar):
            def restart():
                controls = vwap.SessionControls(client, directory, clock=lambda: now)
                return vwap.AnchoredSessionVWAP(runtime=controls)

            strategy = restart()
            self.assertEqual(list(strategy.generate_signals(context, {})), [])
            context.order_service.cancel_order.assert_called_once_with(orders[0])
            latch = json.loads(strategy.runtime.path.read_text())["exit"]
            self.assertEqual(latch["source"], "session_end")
            # 等待撤单期间又成交 3 股；重启时必须按已同步的持仓处理，不能再提交买单。
            orders.clear()
            context.get_position.return_value = NS(amount=3)
            strategy = restart()
            exit_signal, = strategy.generate_signals(context, {})
            self.assertEqual(exit_signal.metadata["exit_id"], latch["exit_id"])
            orders.append(NS(id=2, status="OPEN", external_id="43", created_at=now,
                             order_type="MARKET", order_side="SELL",
                             metadata={"exit_id": latch["exit_id"]}))
            self.assertEqual(list(strategy.generate_signals(context, {})), [])
            orders.clear()
            context.get_position.return_value = NS(amount=0)
            self.assertEqual(list(strategy.generate_signals(context, {})), [])
            self.assertIsNone(json.loads(strategy.runtime.path.read_text())["exit"])
