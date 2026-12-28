"""长桥模拟盘回归。所有交易上下文均为内存替身，绝不连接券商。"""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from importlib import import_module
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from tests.test_asm_pro_us import PACKAGE
from tests.test_asm_pro_us_backtest import FIRST, MINUTE, ONE, T, api, plan
from tests.test_asm_pro_us_market import SYMBOL, minute
from tests.test_asm_pro_us_universe import A, B, SESSIONS, history

orders = import_module(f"{PACKAGE}.broker.orders")
live = import_module(f"{PACKAGE}.broker.signals")
driver = import_module(f"{PACKAGE}.broker.paper")
data = import_module(f"{PACKAGE}.broker.data")
cli = import_module(f"{PACKAGE}.cli")
broker_cli = import_module(f"{PACKAGE}.broker.cli")
try:
    sdk = import_module("longbridge.openapi")
except ImportError:
    sdk = None


def delayed(row, seconds):
    when = row.available_at + timedelta(seconds=seconds)
    return replace(row, available_at=when, bar=replace(row.bar, available_at=when))


class BrokerCommands(unittest.TestCase):
    def test_stale_day_explains_both_dates_before_opening_any_session(self):
        # UTC 已到次日，美东仍是 7 月 1 日。不能将过期或提前的授权自动改到今天。
        now = FIRST.close + timedelta(hours=5)
        with patch.object(driver, "now_utc", return_value=now), \
                patch.object(driver, "single_runner") as lock, patch.object(driver, "run") as run:
            for argv in (["verify", "--day", "2024-06-28"],
                         ["run", "--day", "2024-07-02", "--authorize-asm-paper"]):
                with self.subTest(command=argv[0]), redirect_stderr(StringIO()) as errors, \
                        self.assertRaises(SystemExit) as exit_code:
                    cli.main(["broker", *argv])
                self.assertEqual(exit_code.exception.code, 2)
                self.assertIn(f"--day {argv[2]}", errors.getvalue())
                self.assertIn("当前美东日期为 2024-07-01", errors.getvalue())
            lock.assert_not_called()
            run.assert_not_called()

    def test_calendar_distinguishes_premarket_holiday_and_half_day_close(self):
        half = max(SESSIONS.values(), key=lambda s: s.date)
        self.assertEqual(data.calendar(half.date, half.open - MINUTE)[half.date].close, half.close)
        with self.assertRaisesRegex(data.SessionDateError, "13:00"):
            data.calendar(half.date, half.close)
        holiday = half.open + timedelta(days=1)
        with self.assertRaisesRegex(data.SessionDateError, "2024-07-04.*休市") as error:
            data.calendar(holiday.date(), holiday)
        self.assertEqual(data.failure_details(error.exception)["error"], "invalid_session_date")

    def test_startup_retries_only_readonly_checks_and_reports_stage(self):
        client = NS(paper=True, trading_enabled=False)
        quotes = data.Quotes(live=True, client=client, sleep=Mock())
        read = Mock(side_effect=[TimeoutError(), 123])
        with patch.object(data, "Quotes", return_value=quotes), patch.object(quotes, "check") as check:
            self.assertEqual(data.startup_check(client, FIRST, read), 123)
            self.assertEqual(read.call_count, 2)
            quotes.sleep.assert_called_once_with(1)
            check.assert_called_once_with(FIRST)
            check.side_effect = data.QuoteError("calendar_mismatch")
            with self.assertRaises(data.StartupError) as error:
                data.startup_check(client, FIRST, Mock(return_value=123))
            self.assertEqual(data.failure_details(error.exception)["stage"], "calendar")
            failed = Mock(side_effect=TimeoutError("sensitive_marker"))
            with self.assertRaises(data.StartupError) as error:
                data.startup_check(client, FIRST, failed)
            self.assertEqual(failed.call_count, 3)
            report = data.failure_details(error.exception)
            self.assertEqual((report["stage"], report["error"]), ("account", "network"))
            self.assertNotIn("sensitive_marker", str(report))
            client.trading_enabled = True
            with self.assertRaises(ValueError):
                data.startup_check(client, FIRST, failed)
            self.assertEqual(failed.call_count, 3)

    def test_startup_errors_explain_invalid_config_and_stale_selection_before_connecting(self):
        with TemporaryDirectory() as tmp, patch.object(driver, "DIRECTORY", Path(tmp)), \
                patch.object(driver, "calendar", return_value=SESSIONS), \
                patch.object(driver, "paper_client") as client:
            day = max(SESSIONS)
            folder = Path(tmp) / str(day)
            path = Path(tmp) / "enhanced.json"
            values = json.loads(driver.DEFAULT_CONFIG.read_text(encoding="utf-8"))
            with patch.object(driver, "DEFAULT_CONFIG", path):
                def verify():
                    with redirect_stdout(StringIO()) as output, self.assertRaises(SystemExit) as error:
                        cli.main(["broker", "verify", "--day", str(day)])
                    self.assertEqual(error.exception.code, 2)
                    self.assertNotIn("sensitive_marker", output.getvalue())
                    report = json.loads((folder / "health.json").read_text(encoding="utf-8"))
                    self.assertEqual(report["phase"], "failed")
                    self.assertFalse(report["trading_enabled"])
                    self.assertNotIn("sensitive_marker", str(report))
                    return report

                path.write_text(json.dumps(dict(values, min_rr="sensitive_marker")), encoding="utf-8")
                report = verify()
                self.assertEqual(report["error"], "invalid_config")
                self.assertEqual(report["issues"][0]["field"], "min_rr")
                self.assertIn("doctor", report["hint"])
                path.write_text(json.dumps(dict(values, min_rr=1.3, spy_trend_filter=False)),
                                encoding="utf-8")
                snapshot = folder / "selection.json"
                snapshot.write_text(json.dumps(dict(day=str(day), config="old")), encoding="utf-8")
                report = verify()
                self.assertEqual(report["error"], "invalid_selection")
                self.assertIn("broker prepare", report["hint"])
                client.assert_not_called()

    def test_spy_trend_change_cannot_reuse_existing_broker_book(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            book = orders.BrokerBook(ONE, folder, FIRST)
            book.save()
            changed = ONE.model_copy(update={"spy_trend_filter": not ONE.spy_trend_filter})
            with self.assertRaisesRegex(ValueError, "模拟账户绑定"):
                orders.BrokerBook(changed, folder, FIRST)
            self.assertEqual(orders.BrokerBook(ONE, folder, FIRST).binding, book.binding)

    def test_status_reads_only_requested_or_latest_snapshot(self):
        with TemporaryDirectory() as tmp, patch.object(broker_cli, "DIRECTORY", Path(tmp)):
            for day in ("2024-07-02", "2024-07-03", "9999-99-99"):
                folder = Path(tmp) / day
                folder.mkdir()
                (folder / "health.json").write_text('{"phase":"closed"}', encoding="utf-8")
            for args, expected in (([], "2024-07-03"), (["--day", "2024-07-02"], "2024-07-02")):
                with redirect_stdout(StringIO()) as stream:
                    cli.main(["broker", "status", *args])
                self.assertEqual(json.loads(stream.getvalue()),
                                 {"day": expected, "health": {"phase": "closed"}})
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error:
                cli.main(["broker", "status", "--day", "2024-07-04"])
            self.assertEqual(error.exception.code, 2)
            self.assertFalse((Path(tmp) / "2024-07-04").exists())

    def test_authorization_is_required_and_cannot_leak_into_verify(self):
        day = ["--day", "2024-07-03"]
        flag = "--authorize-asm-paper"
        with patch.object(driver, "start") as start, patch.object(data, "execute") as execute:
            for args in (["run", *day], ["run", flag], ["run", *day, "--authorize"],
                         ["verify", *day, flag], ["check", flag], ["prepare", flag]):
                with self.subTest(args=args), redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                    cli.main(["broker", *args])
            start.assert_not_called()
            execute.assert_not_called()
            cli.main(["broker", "verify", *day])
            self.assertFalse(start.call_args.args[0].authorize_asm_paper)
            cli.main(["broker", "run", *day, flag])
            self.assertTrue(start.call_args.args[0].authorize_asm_paper)
            driver.main(day)
            self.assertFalse(start.call_args.args[0].authorize_asm_paper)

    def test_prepare_uses_only_quotes_and_releases_on_error(self):
        with patch.object(data, "now_utc", return_value=T), \
                patch.object(data, "calendar", return_value={FIRST.date: FIRST}), \
                patch.object(data, "paper_client") as account, patch.object(data, "Quotes") as quotes, \
                patch.object(data, "prepare", side_effect=ValueError("private")) as prepare, \
                redirect_stdout(StringIO()) as stream, redirect_stderr(StringIO()) as details, \
                self.assertRaises(SystemExit) as error:
            cli.main(["broker", "prepare"])
        self.assertEqual(error.exception.code, 2)
        self.assertNotIn("private", stream.getvalue() + details.getvalue())
        self.assertIn("准备失败", details.getvalue())
        self.assertNotIn("盘前准备完成", details.getvalue())
        self.assertEqual(prepare.call_args.args[3], data.DEFAULT_MEMBERSHIP)
        account.assert_not_called()
        quotes.return_value.close.assert_called_once_with()

    def test_prepare_progress_and_quiet_preserve_json_and_cache(self):
        day = max(SESSIONS)
        prior = sorted(SESSIONS)[:-1]
        candles = [NS(timestamp=SESSIONS[d].open, open=20, high=20, low=20, close=20,
                      volume=10_000_000, turnover=200_000_000) for d in prior[-20:]]

        def history_rows(symbol, period, first, last):
            if period == "Day":
                return None if symbol == A else candles
            return [candles[0]]

        def invoke(*options):
            with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                cli.main(["broker", "prepare", "--membership", str(members), *options])
            return [json.loads(line) for line in out.getvalue().splitlines()], err.getvalue()

        with TemporaryDirectory() as tmp, patch.object(data, "DIRECTORY", Path(tmp)), \
                patch.object(data, "now_utc", return_value=SESSIONS[day].open), \
                patch.object(data, "calendar", return_value=SESSIONS), \
                patch.object(data, "Quotes") as factory, \
                patch.object(live, "load_bars", side_effect=lambda s, spec, folder, expected, *a, **kw:
                             (expected, 0)):
            members = Path(tmp) / "members.json"
            members.write_text(json.dumps({str(day): [A, B]}), encoding="utf-8")
            quotes = factory.return_value
            quotes.yahoo_sources = set()
            quotes.broker_history.side_effect = history_rows
            quotes.yahoo_history.return_value = candles
            results, details = invoke()
            self.assertEqual(results[0]["selected"], 2)
            self.assertEqual(results[-1]["yfinance_symbols"], 1)
            for message in ("日线采集 0/2", "301607，使用 yfinance", A, "日线采集 2/2 (100.0%)",
                            "缓存 0 长桥 1 yfinance 1", "历史预热 4/4", "校验与分钟补缺 4/4",
                            "已写入 selection.json", "盘前准备完成"):
                self.assertIn(message, details)
            quotes.broker_history.reset_mock()
            quotes.yahoo_history.reset_mock()
            records, cached = invoke()
            self.assertEqual(records, results)
            self.assertIn("缓存 2 长桥 0 yfinance 0", cached)
            self.assertNotIn("301607", cached)
            self.assertEqual(invoke("--quiet"), (results, ""))
            quotes.broker_history.assert_not_called()
            quotes.yahoo_history.assert_not_called()

    def test_slow_symbol_has_progress_before_completion(self):
        progress = import_module(f"{PACKAGE}.broker.progress")
        with patch.object(progress, "monotonic", return_value=0) as clock, \
                redirect_stderr(StringIO()) as out:
            report = progress.PrepareProgress()
            items = report.track("历史预热", [A, B])
            next(items)
            clock.return_value = 65
            report.request(A, "Min_15", FIRST.date, FIRST.date)
            self.assertIn(f"[盘前 01:05] 历史预热 0/2 (0.0%) | 正在获取 {A}", out.getvalue())
            self.assertNotIn("已完成", out.getvalue())
            list(items)
            self.assertIn("2/2 (100.0%)", out.getvalue())


class CandleSources(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.env = self.folder / ".env"
        self.env.write_text("LONGBRIDGE_OAUTH_CLIENT_ID=test-id\n", encoding="utf-8")

    @unittest.skipIf(sdk is None, "需要长桥 SDK 枚举")
    def test_push_mode_reaches_oauth_without_connecting(self):
        key = "LONGBRIDGE_PUSH_CANDLESTICK_MODE"
        with patch.dict(os.environ, {key: "realtime"}), patch.object(sdk, "OAuthBuilder"), \
                patch.object(sdk, "Config") as factory:
            self.assertEqual(data.paper_client(self.env).push_candlestick_mode, "realtime")
            with self.env.open("a", encoding="utf-8") as handle:
                handle.write(f"{key}='confirmed'\n")
            for client in (data.paper_client(self.env), data.Quotes(live=True, env=self.env).client):
                self.assertIs(client.config, factory.from_oauth.return_value)
                self.assertEqual(factory.from_oauth.call_args.kwargs["push_candlestick_mode"],
                                 sdk.PushCandlestickMode.Confirmed)
            self.assertEqual(os.environ[key], "realtime")

    def test_bad_push_mode_fails_before_oauth(self):
        with self.env.open("a", encoding="utf-8") as handle:
            handle.write("LONGBRIDGE_PUSH_CANDLESTICK_MODE=typo\n")
        with self.assertRaisesRegex(data.QuoteError, "^invalid_push_candlestick_mode$"):
            data.paper_client(self.env)

    @unittest.skipIf(sdk is None, "需要长桥 SDK 枚举")
    def test_callback_cache_and_cache_revision(self):
        client = data.paper_client(self.env)
        stream = api.Enhanced(ONE, history(names=(A, SYMBOL))).stream
        signals = NS(session=FIRST, engine=NS(stream=stream), monitor=[A])
        bar = minute(FIRST.open, symbol=A).bar
        event = NS(is_confirmed=False, period=sdk.Period.Min_1,
                   candlestick=NS(timestamp=bar.start, **vars(bar)))
        client.get_candlesticks = Mock(return_value=[event.candlestick])
        now = bar.end + timedelta(seconds=12)
        with patch.object(data, "now_utc", return_value=now), \
                patch.object(driver, "now_utc", return_value=now):
            client._on_candlestick(A, event)
            self.assertFalse(client.received)
            event.is_confirmed = True
            client._on_candlestick(A, event)
            rows, _ = driver.receive(client, signals, now)
            self.assertEqual([r.source for r in rows], ["confirmed_push", "cache_backfill"])
            stream.advance(now, rows)
            self.assertFalse(stream.conflicts)
        event.candlestick.volume += 1
        later = now + MINUTE
        with patch.object(data, "now_utc", return_value=later), \
                patch.object(driver, "now_utc", return_value=later):
            rows, _ = driver.receive(client, signals, later)
            report = driver.feed_record(stream, rows, later, "confirmed")
            self.assertEqual(report["audit"][0]["changed_fields"], ["volume"])
            self.assertEqual(report["audit"][0]["first_source"], "confirmed_push")
            self.assertEqual(report["audit"][0]["change"], "revision")
            stream.advance(later, rows)
            self.assertIn((A, FIRST.open), stream.conflicts)
            self.assertFalse(driver.receive(client, signals, later + MINUTE)[0])


class Timing(unittest.TestCase):
    def setUp(self):
        self.engine = api.Enhanced(ONE, history(names=(A, SYMBOL)))
        self.engine.stream.advance(FIRST.open)
        pool = live.Pool(FIRST.date, FIRST.open, (live.Selection(A, 100, 1e9, 0, ""),), (), ())
        self.signals = live.Signals(self.engine, pool, FIRST)
        self.rows = [minute(FIRST.open + i * MINUTE, symbol=s)
                     for s in (A, SYMBOL) for i in range(15)]

    def test_wait_receipts_and_decide_only_when_complete(self):
        last = self.rows.pop()
        self.assertFalse(list(self.signals.advance(self.rows, T)))
        now = T + timedelta(seconds=7)
        end, report, values = next(self.signals.advance([delayed(last, 7)], now))
        self.assertEqual(end, T)
        self.assertEqual(values[SYMBOL]["available_at"], now)
        self.assertEqual(values[A]["paper_at"], now)
        self.assertEqual(report["delayed"], [])
        self.assertFalse(list(self.signals.advance([], now)))

    def test_ten_seconds_is_inclusive_and_later_is_not_replayed(self):
        self.rows[14] = delayed(self.rows[14], 10)
        self.rows[-1] = delayed(self.rows[-1], 11)
        result = list(self.signals.advance(self.rows, T + timedelta(seconds=12)))
        self.assertEqual(len(result), 1)
        _, report, values = result[0]
        self.assertIn(A, values)
        self.assertEqual(report["delayed"], [SYMBOL])
        self.assertIn("spy_missing", values[A]["rejected"])
        self.assertTrue(self.engine.inputs[SYMBOL].dirty)
        self.assertIn(T, self.engine.stream.closed[SYMBOL][15])

    def test_future_rejected(self):
        with self.assertRaises(ValueError):
            list(self.signals.advance(self.rows, T - MINUTE))

    def test_turnover_noise_keeps_first_minute_and_four_hour_bar(self):
        rows = [replace(minute(FIRST.open + i * MINUTE, symbol=A), source="confirmed_push")
                for i in range(240)]
        rows[0] = replace(rows[0], bar=replace(rows[0].bar, turnover=731732.107))
        other = replace(rows[0], source="cache_backfill",
                        bar=replace(rows[0].bar, turnover=731732.125))
        stream = self.engine.stream
        self.assertEqual(driver.protection_rows(stream, [rows[0], other]), rows[:1])
        rows.insert(1, delayed(other, 1))
        list(stream.feed(rows))
        self.assertFalse(stream.conflicts)
        self.assertEqual(stream.closed[A][1][rows[0].bar.end].turnover, 731732.107)
        self.assertEqual(len(stream.closed[A][15]), 16)
        self.assertEqual(len(stream.closed[A][240]), 1)

    def test_material_changes_and_unknown_sources_stay_strict(self):
        first = replace(self.rows[0], source="cache_backfill")
        first = replace(first, bar=replace(first.bar, turnover=731732.107))
        for fields in (dict(close=100.01), dict(volume=11), dict(turnover=None),
                       dict(turnover=731732.128)):
            other = replace(first, source="confirmed_push", bar=replace(first.bar, **fields))
            self.assertEqual(driver.minute_change(first, other), "revision")
            self.assertFalse(driver.protection_rows(self.engine.stream, [first, other]))
        tiny = replace(first, source="unknown", bar=replace(first.bar, turnover=731732.125))
        self.assertEqual(driver.minute_change(first, tiny), "revision")
        small = replace(self.rows[0], source="confirmed_push")
        self.assertEqual(driver.minute_change(small, replace(
            small, bar=replace(small.bar, turnover=1000.01))), "revision")

    def test_revision_after_cutoff_does_not_rewrite_published_decision(self):
        first = replace(self.rows[14], source="cache_backfill")
        self.rows[14] = first
        changed = replace(first, source="confirmed_push", bar=replace(first.bar, volume=11))
        self.rows.append(delayed(changed, 11))
        (_, report, values), = list(self.signals.advance(self.rows, T + timedelta(seconds=12)))
        self.assertIn(A, values)
        self.assertEqual(report["delayed"], [])
        self.assertNotIn(T, self.engine.stream.closed[A][15])
        self.assertIn((A, first.start), self.engine.stream.conflicts)

    def test_replay_old_and_new_feed_with_raw_turnover(self):
        first = replace(self.rows[0], source="confirmed_push")
        first = replace(first, bar=replace(first.bar, turnover=731732.107))
        other = delayed(replace(first, source="cache_backfill",
                                bar=replace(first.bar, turnover=731732.125)), 2)
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            feed = folder / "feed"
            feed.mkdir()
            legacy = self.rows[15]
            old = dict(at=legacy.available_at, rows=[
                (legacy.symbol, legacy.start, legacy.available_at, legacy.payload())])
            (feed / "1.json").write_text(driver.encode(old), encoding="utf-8")
            first = delayed(first, 1)
            record = driver.feed_record(self.engine.stream, [other, first], other.available_at,
                                        "confirmed")
            self.assertEqual(record["audit"][1]["change"], "turnover_noise")
            self.assertEqual(record["rows"][1][3][-1], 731732.125)
            (feed / "2.json").write_text(driver.encode(record), encoding="utf-8")
            driver.restore_feed(folder, self.signals, NS(cooldown={}))
            self.assertFalse(self.engine.stream.conflicts)
            self.assertEqual(self.engine.stream.seen[A, first.start].source, "confirmed_push")
            self.assertEqual(self.engine.stream.seen[SYMBOL, legacy.start].source, "unknown")

    def test_no_higher_or_daily_across_gaps(self):
        engine = api.Enhanced(ONE, history(names=(A, SYMBOL)))
        bars = {}
        for i in range(26):
            start = FIRST.open + i * 15 * MINUTE
            end = start + 15 * MINUTE
            bars[start] = {s: live.Bar(s, start, end, 100, 101, 99, 100, 10, available_at=end)
                           for s in (A, SYMBOL) if s == SYMBOL or i != 3}
        live.prewarm(engine, [FIRST], bars)
        self.assertEqual(len(engine.stream.closed[SYMBOL][240]), 2)
        self.assertEqual(len(engine.stream.closed[A][240]), 1)
        self.assertEqual(len(engine.stream.closed[A][1440]), 0)


@unittest.skipIf(sdk is None, "需要长桥 SDK 枚举")
class Routing(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.book = orders.BrokerBook(ONE, self.folder, FIRST)
        self.now = T + timedelta(seconds=5)
        self.trade = Mock()
        self.client = NS(paper=True, trading_enabled=False, trade=self.trade)
        self.trade.account_balance.return_value = [NS(cash_infos=[NS(currency="USD", available_cash=100000)])]
        self.trade.stock_positions.return_value = NS(channels=[])
        self.trade.today_orders.return_value = []
        self.trade.submit_order.return_value = NS(order_id="own")
        self.router = orders.Router(self.client, self.book, FIRST, lambda: self.now)
        self.client.trading_enabled = True
        self.buy = self.book.reserve(plan(), T, 100000)

    def send(self):
        self.router.send(self.buy, self.now, 100)

    def fill(self, amount, price, status):
        self.trade.order_detail.return_value = NS(
            order_id="own", symbol=A, side=sdk.OrderSide.Buy, status=status,
            quantity=Decimal(self.buy.quantity), executed_quantity=Decimal(amount),
            executed_price=Decimal(str(price)), charge_detail=None, updated_at=self.now,
        )
        self.router.reconcile(self.buy)

    def test_paper_only_switch_and_session_boundaries(self):
        for paper, enabled, now in ((False, True, T), (True, False, T), (True, True, FIRST.close)):
            self.client.paper, self.client.trading_enabled, self.now = paper, enabled, now
            with self.assertRaises(ValueError):
                self.send()
        self.trade.submit_order.assert_not_called()

    def test_post_decision_only_and_no_synthetic_fill(self):
        self.router.send(self.buy, T, 100)
        self.router.send(self.buy, self.now + MINUTE, 100)
        self.trade.submit_order.assert_not_called()
        self.send()
        self.send()
        self.trade.submit_order.assert_called_once()
        kwargs = self.trade.submit_order.call_args.kwargs
        self.assertEqual(kwargs["outside_rth"], sdk.OutsideRTH.RTHOnly)
        self.assertEqual(kwargs["order_type"], sdk.OrderType.LO)
        self.assertFalse(self.book.positions)
        self.assertGreater(self.book.frozen, 0)

    def test_external_position_and_remote_order_are_never_managed(self):
        self.trade.stock_positions.return_value = NS(channels=[NS(positions=[NS(symbol=A, quantity=1)])])
        self.trade.today_orders.return_value = [NS(order_id="other", symbol=B, status=sdk.OrderStatus.New)]
        self.send()
        self.assertEqual(self.router.forbidden, {A, B})
        self.assertFalse(self.book.working)
        self.trade.submit_order.assert_not_called()
        self.trade.cancel_order.assert_not_called()

    def test_cash_and_jump_cap(self):
        self.trade.account_balance.return_value[0].cash_infos[0].available_cash = 310
        self.send()
        self.assertEqual(self.buy.quantity, 3)
        other = self.book.reserve(plan(B), T, 100000)
        self.router.send(other, self.now, 105)
        self.assertEqual(other.status, "cancelled")
        self.trade.submit_order.assert_called_once()

    def test_recover_partial_reconcile_duplicate_and_vwap(self):
        self.send()
        self.fill(3, 100, sdk.OrderStatus.PartialFilled)
        book = orders.BrokerBook(ONE, self.folder, FIRST)
        self.assertEqual(book.positions[A].shares, 3)
        self.client.trading_enabled = False
        self.router = orders.Router(self.client, book, FIRST, lambda: self.now)
        self.client.trading_enabled = True
        self.buy = book.working[A]
        self.fill(3, 100, sdk.OrderStatus.PartialFilled)
        self.fill(6, 99.5, sdk.OrderStatus.PartialFilled)
        self.assertEqual(book.positions[A].shares, 6)
        self.assertEqual(book.positions[A].average, 99.5)
        self.trade.submit_order.assert_called_once()

    def test_pending_cancel_then_late_fill_only_sells_confirmed_holding(self):
        self.send()
        self.fill(5, 100, sdk.OrderStatus.PartialFilled)
        self.book.exit(A, self.now, "stop")
        self.assertIs(self.book.working[A], self.buy)
        self.fill(5, 100, sdk.OrderStatus.PartialFilled)
        self.trade.cancel_order.assert_called_once_with("own")
        self.fill(7, 100, sdk.OrderStatus.PartialWithdrawal)
        sell = self.book.working[A]
        self.assertEqual((sell.quantity, sell.side, sell.reason), (7, "sell", "stop"))
        self.assertEqual(self.book.frozen, 0)
        self.trade.submit_order.assert_called_once()

    def test_ambiguous_response_blocks_resubmit(self):
        self.trade.submit_order.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.send()
        self.send()
        with self.assertRaises(ValueError):
            self.router.reconcile(self.buy)
        self.trade.submit_order.assert_called_once()

    def test_stop_file_blocks_entries_and_rejection_is_terminal(self):
        self.send()
        self.fill(0, 0, sdk.OrderStatus.Rejected)
        self.assertEqual(self.buy.status, "rejected")
        (self.folder / "STOP").touch()
        other = self.book.reserve(plan(B), self.now, 100000)
        self.now += timedelta(seconds=1)
        self.router.send(other, self.now, 100)
        self.trade.submit_order.assert_called_once()
        self.assertFalse(self.book.working)

    def test_full_sale_only_after_owned_buy_and_remote_confirmation(self):
        self.send()
        qty = self.buy.quantity
        self.fill(qty, 100, sdk.OrderStatus.Filled)
        self.now += MINUTE
        self.book.protect(A, self.now, 97, 105)
        sell = self.book.working[A]
        self.assertEqual(sell.reason, "stop")
        self.trade.stock_positions.return_value = NS(channels=[NS(positions=[
            NS(symbol=A, quantity=qty, available_quantity=qty)])])
        self.trade.submit_order.return_value = NS(order_id="exit")
        self.now += timedelta(seconds=2)
        self.router.send(sell, self.now, 97)
        self.assertEqual(self.trade.submit_order.call_args.kwargs["order_type"], sdk.OrderType.MO)
        self.assertIn(A, self.book.positions)
        self.trade.order_detail.return_value = NS(
            order_id="exit", symbol=A, side=sdk.OrderSide.Sell, status=sdk.OrderStatus.Filled,
            quantity=Decimal(qty), executed_quantity=Decimal(qty), executed_price=Decimal("97"),
            charge_detail=None, updated_at=self.now)
        self.router.reconcile(sell)
        self.assertFalse(self.book.positions)
        self.assertIn(A, self.book.sold)
        self.assertLess(self.book.cash, 100000)

    def test_cycle_and_restart_preserve_observation_times(self):
        self.book.cancel(self.buy, T, "fixture")

        def signals():
            engine = api.Enhanced(ONE, history(names=(A, SYMBOL)))
            engine.stream.advance(FIRST.open)
            pool = live.Pool(FIRST.date, FIRST.open, (live.Selection(A, 100, 1e9, 0, ""),), (), ())
            return live.Signals(engine, pool, FIRST)

        stream = signals()
        rows = [delayed(minute(FIRST.open + i * MINUTE, symbol=s), 2)
                for s in (A, SYMBOL) for i in range(15)]
        self.client.drain = lambda: (rows, self.now)
        with patch.object(driver, "now_utc", return_value=self.now):
            driver.cycle(self.router, stream, Mock(), self.folder)
        self.assertEqual(self.book.last_end, T.isoformat())
        restored = signals()
        driver.restore_feed(self.folder, restored, self.book)
        self.assertEqual(restored.ends, stream.ends)
        self.assertEqual(restored.engine.stream.closed[A][15][T].available_at,
                         T + timedelta(seconds=2))
        self.trade.submit_order.assert_not_called()

    def test_paper_lock_during_cancel_does_not_erase_actual_fill(self):
        self.send()
        self.book.locked = True
        self.book.cancel_entries(self.now, "loss_lock")
        self.fill(5, 100, sdk.OrderStatus.PartialWithdrawal)
        self.assertTrue(self.book.locked)
        self.assertEqual(self.book.positions[A].shares, 5)
        self.assertIsNone(self.book.reserve(plan(B), self.now, 100000))
