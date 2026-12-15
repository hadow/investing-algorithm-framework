"""阶段 07。仅用确定性行情和禁止交易的假客户端，不使用授权或网络。"""

from contextlib import redirect_stderr, redirect_stdout
from datetime import timedelta
from importlib import import_module
from io import StringIO
import json
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import pandas as pd

from investing_algorithm_framework import Task
from investing_algorithm_framework.infrastructure import longbridge
from tests.test_asm_pro_us import PACKAGE
from tests.test_asm_pro_us_market import (
    HALF, MINUTE, NORMAL, SYMBOL, cli, enhanced, frame, market, minute, source,
)
from tests.test_asm_pro_us_universe import (
    A, B, C, SESSIONS, daily_cache, fixed, history, scanner,
)


quotes = import_module(f"{PACKAGE}.quotes")
fetch = import_module(f"{PACKAGE}.fetch")
watch = import_module(f"{PACKAGE}.watch")
API = SimpleNamespace(
    Market=SimpleNamespace(US="US"), Period=SimpleNamespace(Min_1="1m"),
    AdjustType=SimpleNamespace(NoAdjust="raw"), TradeSessions=SimpleNamespace(Intraday="regular"),
)


def candles(session):
    return [SimpleNamespace(timestamp=r.start, open=100, low=99, high=101,
                            close=100, volume=10, turnover=1000) for r in source(session)]


class FakeClient:
    def __init__(self):
        self.quote = self
        self.requests = []
        self.live = []
        self.days = []
        self.failures = []
        self.closed = False
        self.data = candles(HALF)
        self.half = [HALF.date]

    def forbidden(self, *args, **kwargs):
        raise AssertionError("禁止创建交易上下文、下单、撤单和改单")

    trade = property(forbidden)
    submit_order = cancel_order = replace_order = modify_order = forbidden

    def trading_days(self, market, first, last):
        self.days.append((market, first, last))
        return SimpleNamespace(trading_days=[NORMAL.date], half_trading_days=self.half)

    def history_candlesticks_by_date(self, *args):
        self.requests.append(args)
        if self.failures:
            raise self.failures.pop(0)
        return self.data

    def retain_subscriptions(self, symbols):
        self.retained = list(symbols)

    def get_candlesticks(self, symbol, time_frame, count, include_incomplete):
        self.live.append((symbol, count, include_incomplete))
        return self.data

    def close(self):
        self.closed = True


class TestReadOnly(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.client = FakeClient()
        self.sleeps = []
        self.quotes = quotes.Quotes(client=self.client, sleep=self.sleeps.append)
        for module in (quotes, longbridge):
            mock = patch.object(module, "sdk", return_value=API)
            mock.start()
            self.addCleanup(mock.stop)

    def command(self, *args):
        out = StringIO()
        with redirect_stdout(out):
            cli.main([*args, "--cache", str(self.root)])
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def get(self, local=(), symbol=SYMBOL):
        return fetch.reconcile(self.root, HALF, symbol, local, self.quotes)

    def test_readonly_oauth_lazy_and_no_browser(self):
        with patch.object(quotes, "QuoteClient", side_effect=AssertionError):
            result = self.command("fetch", "--start", "2024-07-03", "--end", "2024-07-04")
            self.assertEqual({r["symbol"] for r in result}, {SYMBOL, "QQQ.US"})
            self.assertTrue(all(r["missing"] == 210 for r in result))
            self.assertTrue(all(not r["trading_writes_enabled"] for r in result))
        client = quotes.Quotes().client
        self.assertFalse(client.trading_enabled)
        self.assertEqual(client.quote_transport, "http")
        self.assertEqual(quotes.Quotes(live=True).client.quote_transport, "ws")
        with self.assertRaises(AssertionError):
            _ = client.trade
        with self.assertRaisesRegex(quotes.QuoteError, "^credentials$"):
            client.on_open_url("secret")
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            self.command("fetch", "--env", "ignored")

    def test_pilot_and_offline_restart(self):
        args = ("fetch", "--start", "2024-07-03", "--end", "2024-07-03",
                "--symbols", SYMBOL, "QQQ.US", "AAPL.US", "MSFT.US")
        with patch.object(quotes, "Quotes", return_value=self.quotes), \
                patch.object(quotes.time, "monotonic", return_value=1):
            records = self.command(*args, "--source", "longbridge")
        self.assertEqual(len(records), 4)
        self.assertEqual(len(self.client.days), 1)
        self.assertTrue(self.client.closed)
        self.assertTrue(all(r["added"] == 210 and r["status"] == "complete" for r in records))
        for req in self.client.requests:
            self.assertEqual(req[1:], ("1m", "raw", HALF.date, HALF.date, "regular"))
        self.assertEqual(len(self.sleeps), 4)
        with patch.object(quotes, "QuoteClient", side_effect=AssertionError):
            again = self.command(*args, "--source", "longbridge")
        self.assertTrue(all(r["cached"] == 210 and not r["added"] for r in again))
        self.assertTrue(all(r["assumed_at_close"] == 210 and not r["assumed_raw"] for r in again))

    def test_verified_delivery_supersedes_historical_assumption(self):
        self.get()
        local = minute(HALF.open, delay=1)
        report = self.get([local])
        self.assertEqual(report["assumed_at_close"], 209)
        path = fetch.shard(self.root, SYMBOL, HALF.date)
        data = market.read_history([path], timestamp="start")
        self.assertIn(local, data.observations)
        self.assertEqual(data.quality[SYMBOL]["assumed_at_close"], 209)

    def test_partial_retry_preserves_arrival_and_rejects_off_grid(self):
        first = minute(HALF.open, delay=3)
        self.client.data = self.client.data[1:-1] + [candles(NORMAL)[0]]
        partial = self.get([first])
        self.assertEqual(partial["quality"]["outside"], 1)
        self.assertEqual(partial["missing"], 1)
        self.assertEqual(partial["status"], "missing_data")
        self.client.data = candles(HALF)[::-1]
        second = self.get()
        self.assertEqual((second["added"], second["valid"]), (1, 210))
        self.assertEqual(second["quality"]["duplicates"], 209)
        path = fetch.shard(self.root, SYMBOL, HALF.date)
        loaded = market.read_history([path], timestamp="start")
        self.assertIn(first, loaded.observations)
        self.assertEqual(self.get()["cached"], 210)
        self.assertEqual(len(self.client.requests), 2)

    def test_conflict_does_not_overwrite_or_publish(self):
        self.client.data = self.client.data[:1]
        self.get()
        path = fetch.shard(self.root, SYMBOL, HALF.date)
        before = path.read_bytes()
        self.client.data = candles(HALF)
        self.client.data[0].volume += 1
        result = self.get()
        self.assertEqual(result["status"], "conflict")
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.get([minute(HALF.open, price=90)])["conflicts"], 1)
        self.assertEqual(len(self.client.requests), 2)

    def test_reported_halt_is_not_a_gap_or_zero_volume(self):
        rows = source(HALF)
        rows[0] = market.Observation(SYMBOL, HALF.open, HALF.open + MINUTE, None, "halted")
        result = self.get(rows)
        self.assertEqual(result["status"], "halted")
        self.assertEqual(self.get()["valid"], 209)
        self.assertEqual(self.get()["missing"], 0)
        self.assertFalse(self.client.days)
        self.assertEqual(self.get([minute(HALF.open)])["status"], "conflict")

    def test_missing_credentials_and_cleanup_never_print_provider_text(self):
        args = ("fetch", "--start", str(HALF.date), "--end", str(HALF.date),
                "--source", "longbridge", "--symbols", A)
        record, = self.command(*args, "--env", str(self.root / "absent"))
        self.assertEqual(record["status"], "credentials")
        self.client.close = lambda: self.client.forbidden()
        with self.assertRaises(AssertionError):
            self.quotes.close()
        with patch.object(self.client, "close", side_effect=RuntimeError("secret")):
            with patch.object(quotes, "Quotes", return_value=self.quotes):
                records = self.command(*args)
        self.assertNotIn("secret", str(records))
        self.assertEqual(records[-1]["close_error"], "provider_error")

    def test_calendar_disagreement_and_future_day_fail_closed(self):
        self.client.half = []
        self.assertEqual(self.get()["status"], "calendar_mismatch")
        self.assertFalse(self.client.requests)
        with patch.object(quotes, "now_utc", return_value=HALF.close - MINUTE), \
                redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            self.command("fetch", "--start", str(HALF.date), "--end", str(HALF.date))
        with self.assertRaises(ValueError):
            quotes.security("../AAA.US")

    def test_failure_categories_and_redaction(self):
        for exc, expected in (
            (socket.gaierror(), "dns"), (TimeoutError(), "network"),
            (PermissionError("permission denied"), "network"),
            (Exception("oauth rejected"), "credentials"),
            (Exception("no permission"), "quote_permission"),
            (Exception("301607"), "quota"), (Exception("request rate limit"), "rate_limit"),
            (Exception("other"), "provider_error"),
        ):
            self.assertEqual(quotes.category(exc), expected)
        self.client.failures = [RuntimeError("quota secret")]
        result = self.get()
        self.assertNotIn("secret", str(result))
        self.assertEqual(result["status"], "quota")
        self.assertEqual(self.get(symbol=A)["status"], "quota")
        self.assertEqual(len(self.client.requests), 1)

    def test_framework_throttle_and_transient_retry(self):
        self.client.failures = [TimeoutError(), RuntimeError("too many requests")]
        with patch.object(longbridge.time, "sleep") as sleep:
            self.assertEqual(self.get()["valid"], 210)
        sleep.assert_called_once_with(1)
        self.assertIn(1, self.sleeps)
        self.assertEqual(len(self.client.requests), 3)

    def test_selected_only_with_held_pending_and_benchmark(self):
        path = self.root / "daily.csv"
        pd.DataFrame([dict(Symbol=A, Date=d, Close=10, Volume=10_000_000)
                      for d in SESSIONS if d < HALF.date]).to_csv(path, index=False)
        records = self.command("fetch", "--symbols", A, B, "--daily", str(path),
                               "--start", str(HALF.date), "--end", str(HALF.date),
                               "--held-symbols", C, "--pending-symbols", "OLD.US")
        self.assertEqual({r["symbol"] for r in records}, {SYMBOL, A, C, "OLD.US"})

    def test_task_uses_real_provider_and_receipt_time(self):
        now = HALF.open + 15 * MINUTE + timedelta(seconds=1)
        received = []
        task = watch.WatchTask(enhanced, history(), fixed(A, "OUT.US"), HALF.date,
                               daily=daily_cache([A]), held=[B], pending=[C],
                               quotes=self.quotes, clock=lambda: now, sink=received.append)
        self.assertIsInstance(task, Task)
        result = task.run(self.client)
        self.assertEqual(received, [result])
        self.assertEqual(self.client.retained, sorted([SYMBOL, A, B, C]))
        self.assertEqual(self.client.live, [(s, 390, False) for s in self.client.retained])
        self.assertEqual(result["coverage"][A]["valid"], 15)
        self.assertEqual(task.stream.seen[A, HALF.open].available_at, now)
        self.assertEqual(result["batches"][0]["delayed"], self.client.retained)
        self.assertFalse(result["batches"][0]["candidates"])
        self.assertFalse(task.run(None)["batches"])
        self.client.data[0].volume += 1
        now += timedelta(seconds=1)
        result = task.run(None)
        self.assertEqual(result["coverage"][A]["conflicts"], 1)
        self.assertEqual(result["coverage"][A]["valid"], 14)
        now = HALF.close + MINUTE
        task.run(None)
        self.assertTrue(self.client.closed)
        self.assertEqual(len(self.client.live), 8)

    def test_offline_watch_equals_scan_prefix(self):
        now = HALF.open + 15 * MINUTE
        daily = daily_cache([A])
        data = history(source(HALF))
        task = watch.WatchTask(enhanced, data, fixed(A), HALF.date, daily=daily, clock=lambda: now)
        expected = list(scanner.replay(enhanced, data, fixed(A), HALF.date, HALF.date, daily=daily))
        self.assertEqual(task.run(None)["batches"], expected[:1])
        self.assertNotIn((SYMBOL, now), task.stream.seen)
        now = HALF.close
        self.assertEqual(task.run(None)["batches"], expected[1:])

    def test_preopen_no_subscription_and_live_seed_not_backdated(self):
        now = HALF.open - MINUTE
        task = watch.WatchTask(enhanced, history(source(HALF)), fixed(A), HALF.date,
                               quotes=self.quotes, clock=lambda: now)
        before = task.run(None)
        self.assertFalse(before["live_requested"])
        self.assertFalse(self.client.days)
        self.client.data = []
        now = HALF.open + 16 * MINUTE
        observed = task.run(None)
        self.assertEqual(observed["coverage"][SYMBOL]["valid"], 0)
        self.assertEqual(observed["batches"][0]["published_at"], now.isoformat())
        self.assertEqual(observed["batches"][0]["delayed"], [SYMBOL])
        now -= MINUTE
        with self.assertRaises(ValueError):
            task.run(None)

    def test_live_source_rejects_historical_cutoff_before_connection(self):
        with patch.object(quotes, "QuoteClient", side_effect=AssertionError), \
                redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            self.command("watch", "--symbols", A, "--source", "longbridge",
                         "--at", "2024-07-03T09:45:00-04:00")

    def test_cli_seed_timestamp_and_watch_no_future(self):
        path = self.root / "local.csv"
        table = frame(HALF)
        table["Datetime"] += MINUTE
        table.to_csv(path, index=False)
        result, = self.command("fetch", "--bars", str(path), "--timestamp", "end",
                               "--start", str(HALF.date), "--end", str(HALF.date),
                               "--symbols", SYMBOL)
        self.assertEqual(result["cached"], 210)
        self.assertEqual(result["assumed_raw"], 210)
        record, = self.command("watch", "--at", "2024-07-03T09:45:00-04:00", "--symbols", A)
        self.assertEqual(record["coverage"][SYMBOL]["valid"], 15)
        self.assertEqual(len(record["batches"]), 1)
        self.assertFalse(record["live_requested"])
        self.assertFalse(record["trading_writes_enabled"])
        table["available_at"] = table.Datetime + MINUTE
        table.to_csv(path, index=False)
        delayed, = self.command("watch", "--at", "2024-07-03T09:45:00-04:00", "--symbols", A,
                                "--bars", str(path), "--timestamp", "end")
        self.assertEqual(delayed["coverage"][SYMBOL]["valid"], 14)
