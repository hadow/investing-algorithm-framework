"""阶段 09，全部使用离线工程夹具，模拟成交只写临时数据库。"""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict, replace
from datetime import date, timedelta
from importlib import import_module
from io import StringIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests.test_asm_pro_us import PACKAGE
from tests.test_asm_pro_us_backtest import ONE, T, api, bt, execution, ledger, plan
from tests.test_asm_pro_us_market import (
    FIRST, HALF, MINUTE, NORMAL, SYMBOL, cli, enhanced, frame, market, minute, source,
)
from tests.test_asm_pro_us_universe import A, B, daily_cache, fixed, history, warm_minutes


paper = import_module(f"{PACKAGE}.engine.paper")
play = import_module(f"{PACKAGE}.engine.replay")
shadow = import_module(f"{PACKAGE}.engine.shadow")
quotes = import_module(f"{PACKAGE}.data.quotes")


def rows(session):
    return [minute(session.open + i * MINUTE, symbol=s)
            for i in range((session.close - session.open) // MINUTE) for s in (A, SYMBOL)]


def injected(end):
    # 只隔离持久化边界。账户、冷却、执行器和成交均走生产路径。
    original = api.Enhanced.evaluate_batch

    def evaluate(engine, batch, **kwargs):
        values = original(engine, batch, **kwargs)
        if engine.stream.now == end and A in values:
            candidate = plan(at=end)
            engine.gates[A].candidate = candidate
            values[A].update(windows_ready=True, signal_long=True, score_long=75,
                             score_short=40, rr_long=1.97, rvol=2, candidate=True,
                             plan=asdict(candidate), rejected=[])
        return values

    return patch.object(api.Enhanced, "evaluate_batch", evaluate)


class LocalCase(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "account.sqlite3"
        self.members = fixed(A)
        self.daily = daily_cache([A])
        self.data = history(rows(HALF), (A, SYMBOL))
        self.at = HALF.open + 15 * MINUTE

    def sync(self, *, account="test", data=None, first=HALF, last=HALF, **options):
        with paper.locked_account(self.path) as db:
            return paper.synchronize(db, account, ONE, data or self.data, self.members,
                                     first.date, last.date, daily=self.daily, **options)

    def read(self):
        with paper.locked_account(self.path) as db:
            return paper.saved(db, "test")

    def compare(self, **options):
        return play.compare(ONE, self.data, self.members, HALF.date, HALF.date,
                            daily=self.daily, **options)


class TestReplay(LocalCase):
    def test_half_day_and_exact_duplicate_delivery(self):
        baseline = self.compare()
        self.assertTrue(baseline["matched"])
        self.assertEqual(baseline["event_count"], 421)
        self.assertEqual(baseline["counts"]["batches"], 14)
        self.data.observations.insert(0, self.data.observations[0])
        self.assertEqual(self.compare()["digest"], baseline["digest"])
        self.assertFalse(baseline["trading_writes_enabled"])

    def test_prefix_stops_before_next_open_and_ignores_future_high_low(self):
        with injected(self.at):
            before = self.compare(through=self.at)
            self.assertEqual(before["last_event"]["phase"], "close")
            self.assertFalse(before["holdings"])
            self.assertTrue(before["outstanding"])
            full = self.compare()
            batch = bt.backtest(ONE, self.data, self.members, HALF.date, HALF.date, daily=self.daily)
            self.assertEqual(full["events"], batch["events"])
            self.assertEqual(full["final"], batch["final"])
            partial = self.compare(through=self.at + timedelta(seconds=10))
            self.assertEqual(partial["trace"], full["trace"][:len(partial["trace"])])
            self.assertIn(A, partial["holdings"])
            self.assertEqual(before["trace"], full["trace"][:len(before["trace"])])
            self.assertEqual(full["events"][3]["kind"], "quote")
            index = 2 * 15
            old = self.data.observations[index]
            self.data.observations[index] = replace(old, bar=replace(old.bar, low=1, high=500))
            changed = self.compare()
            diff = play.first_difference(full["trace"], changed["trace"])
            self.assertEqual(diff["actual"]["at"], (self.at + MINUTE).isoformat())
            self.assertEqual(diff["actual"]["phase"], "close")
            self.assertEqual(play.first_difference([1], [1, 2])["index"], 1)

    def test_waiting_batch_late_recovery_never_releases_old_signal(self):
        row = self.data.observations.pop(28)
        late = self.at + timedelta(seconds=5)
        self.data.observations.insert(29, replace(row, available_at=late,
                                                 bar=replace(row.bar, available_at=late)))
        self.sync(through=self.at, wait_seconds=10)
        state = self.read()
        self.assertEqual(state["pending_batches"][0]["missing"], [A])
        done = self.sync(wait_seconds=10)
        result = self.compare(wait_seconds=10)
        self.assertEqual(done["digest"], result["digest"])
        self.assertEqual(result["decisions"][0]["late_arrivals"], {A: late.isoformat()})
        self.assertFalse(result["decisions"][0]["candidates"])

    def test_full_warmup_no_injected_signals_matches_batch(self):
        sessions = market.xnys_sessions(date(2024, 1, 2), date(2024, 6, 3))
        last = max(sessions)
        names = (A, B, SYMBOL)
        data = history(list(warm_minutes(sessions, names)), names, sessions)
        members, daily = fixed(A, B), daily_cache([A, B], sessions)
        result = play.compare(ONE, data, members, last, last, daily=daily)
        self.assertTrue(result["matched"])
        self.assertIsNone(result["first_difference"])
        intents = [e["symbol"] for e in result["events"] if e["kind"] == "intent"]
        self.assertEqual(intents[:2], [B, A])
        self.assertTrue(any(e.get("side") == "sell" and e.get("fill_qty") for e in result["events"]))


class TestPaper(LocalCase):
    def test_restart_partial_and_repeated_order_identity(self):
        with injected(self.at):
            args = dict(participation=0.5)
            part = self.sync(through=self.at + MINUTE, **args)
            state = self.read()
            self.assertEqual(state["holdings"][A]["shares"], 5)
            self.assertEqual(state["holdings"][A]["stop"], 98)
            self.assertEqual(state["orders"][0]["status"], "partial")
            self.assertEqual(state["cooldown"][A]["last_intent"], 0)
            self.assertGreater(state["account"]["frozen"], 0)
            self.assertEqual(part["new_orders"], 1)
            repeat = self.sync(through=self.at + MINUTE, **args)
            self.assertEqual((repeat["new_orders"], repeat["new_events"]), (0, 0))
            full = self.sync(**args)
            self.assertEqual(full["digest"], self.compare(**args)["digest"])
            self.assertEqual(self.sync(**args)["new_orders"], 0)
            self.assertEqual(self.sync(account="other", **args)["new_orders"], full["local_orders"])
        with paper.locked_account(self.path) as db:
            keys = list(db.execute("SELECT * FROM asm_orders WHERE account='test' ORDER BY rowid"))
            self.assertEqual(keys[0][:6], ("asm_pro_us", "test", A, self.at.isoformat(), "entry", 1))
            self.assertEqual(len(keys), full["local_orders"])

    def test_crash_rolls_back_orders_and_restores_hourly_checkpoint(self):
        write = paper.checkpoint

        def crash(*args):
            write(*args)
            raise KeyboardInterrupt

        with injected(self.at):
            self.sync(through=self.at)
            before = self.read()
            with patch.object(paper, "checkpoint", crash), self.assertRaises(KeyboardInterrupt):
                self.sync()
            self.assertEqual(self.read(), before)
            recovered = self.sync()
            self.assertEqual(recovered["digest"], self.compare()["digest"])
            self.assertEqual(self.sync()["new_orders"], 0)

    def test_old_cache_daily_and_config_changes_fail_closed(self):
        self.sync(through=self.at)
        prior = self.read()
        revised = list(self.data.observations)
        revised[0] = minute(HALF.open, price=123, symbol=A)
        with self.assertRaisesRegex(ValueError, "首处差异"):
            self.sync(data=replace(self.data, observations=revised))
        with self.assertRaisesRegex(ValueError, "参数"):
            self.sync(delay_minutes=1)
        with self.assertRaisesRegex(ValueError, "回退"):
            self.sync(through=self.at - MINUTE)
        item = self.daily[A, NORMAL.date][0]
        self.daily[A, NORMAL.date][0] = replace(item, close=item.close + 1)
        with self.assertRaisesRegex(ValueError, "首处差异"):
            self.sync()
        self.assertEqual(self.read(), prior)

    def test_order_table_tampering_and_concurrent_writer(self):
        with injected(self.at):
            self.sync(through=self.at)
            with paper.locked_account(self.path) as db:
                with self.assertRaises(sqlite3.OperationalError), paper.locked_account(self.path):
                    self.fail("同一账本不能有两个写入者")
                db.execute("UPDATE asm_orders SET order_id='bad'")
            with self.assertRaisesRegex(ValueError, "被改写"):
                self.sync()

    def test_close_then_next_session_resets_lock_only_once(self):
        at = NORMAL.open + 15 * MINUTE
        values = rows(NORMAL) + rows(HALF)
        values[32] = minute(at + MINUTE, 80, A)
        both = history(values, (A, SYMBOL))
        with injected(at):
            self.sync(first=NORMAL, last=NORMAL, data=both)
            self.assertTrue(self.read()["account"]["locked"])
            result = self.sync(first=NORMAL, data=both)
            self.assertFalse(result["final"]["locked"])
            self.assertEqual(result["new_orders"], 0)
            self.assertEqual(result["final"]["reference"], result["final"]["equity"])

    def test_timeout_and_rejection_do_not_reissue(self):
        with injected(self.at):
            timeout = self.sync(through=self.at + 2 * MINUTE, participation=0.01, timeout_minutes=1)
            self.assertEqual(self.read()["orders"][0]["status"], "timeout")
            self.assertFalse(timeout["outstanding"])
            self.assertEqual(self.sync(participation=0.01, timeout_minutes=1)["new_orders"], 0)
            self.data.observations[30] = minute(self.at, 100.5, A)
            result = self.sync(account="gap")
            self.assertEqual(result["local_orders"], 1)
            self.assertFalse(result["final"]["positions"])
            self.assertEqual(self.sync(account="gap")["new_orders"], 0)

    def test_cli_replay_paper_local_no_broker_or_overwrite(self):
        bars = self.path.with_suffix(".csv")
        output = self.path.with_suffix(".json")
        frame(HALF).to_csv(bars, index=False)
        args = ["--bars", str(bars), "--timestamp", "start", "--trade-date", str(HALF.date),
                "--symbols", A]
        out = StringIO()
        with patch.object(quotes, "QuoteClient", side_effect=AssertionError), redirect_stdout(out):
            cli.main(["replay", *args, "--output", str(output)])
            cli.main(["paper-local", *args, "--db", str(self.path)])
        replay, local = map(json.loads, out.getvalue().splitlines())
        self.assertEqual(replay["digest"], local["digest"])
        self.assertTrue(json.loads(output.read_text(encoding="utf-8"))["matched"])
        for options in (["replay", *args, "--output", str(output)],
                        ["replay", *args, "--source", "longbridge"],
                        ["paper-local", *args, "--env", "invalid"]):
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                cli.main(options)


class TestReconciliation(unittest.TestCase):
    def test_partial_buy_exit_reconciles_remaining_and_duplicate_reports(self):
        book = ledger.Ledger(ONE)
        book.session(FIRST)
        buy = book.reserve(plan(), T, 100000)
        partial = ledger.Report("a", buy.id, T, "fill", 7, 100)
        book.update(partial)
        sell = book.exit(A, T, "score")
        self.assertEqual((buy.status, sell.quantity), ("cancelled", 7))
        self.assertIs(book.exit(A, T, "score"), sell)
        self.assertFalse(book.update(partial))
        book.update(ledger.Report("b", sell.id, T, "fill", 7, 100))
        self.assertIsNone(book.reserve(plan(), T, 100000))
        self.assertFalse(book.working)

    def test_unfilled_buy_reversal_and_rejected_report(self):
        book = ledger.Ledger(ONE)
        book.session(FIRST)
        order = book.reserve(plan(), T, 100000)
        execution.Execution(book).signal_close(T, {A: dict(score_long=46, score_short=50)}, FIRST)
        self.assertEqual(order.status, "cancelled")
        self.assertFalse(book.working)
        another = book.reserve(plan(B), T, 100000)
        reject = ledger.Report("reject", another.id, T, "rejected")
        self.assertTrue(book.update(reject))
        self.assertFalse(book.update(reject))
        self.assertFalse(book.frozen)
        self.assertIsNone(book.reserve(plan(B), T, 100000))


class TestShadow(LocalCase):
    def test_halted_quote_never_fills_or_blocks_other_symbols(self):
        def read(symbol):
            return SimpleNamespace(timestamp=T, last_done=100, trade_status=symbol != A)

        source = quotes.Quotes(live=True, client=SimpleNamespace(get_quote=read))
        with patch.object(quotes, "sdk", return_value=SimpleNamespace(
            TradeStatus=SimpleNamespace(Normal=True)
        )):
            with self.assertRaisesRegex(quotes.QuoteError, "not_trading"):
                source.latest(A)
            self.assertEqual(source.latest(B), (T, 100))

    def test_no_quotes_still_expires_pending_entry_and_releases_cash(self):
        with injected(self.at):
            options = dict(prices={}, timeout_minutes=1)
            before = self.sync(through=self.at, **options)
            self.assertGreater(before["final"]["frozen"], 0)
            expired = self.sync(through=self.at + MINUTE, **options)
            self.assertEqual(self.read()["orders"][0]["status"], "timeout")
            self.assertEqual(expired["final"]["frozen"], 0)
            self.assertEqual(self.sync(**options)["new_orders"], 0)

    def test_disconnect_reconnect_late_bars_and_no_trading(self):
        now = self.at + timedelta(seconds=2)

        class Source:
            connected = False

            def check(self, session):
                if not self.connected:
                    raise quotes.QuoteError("network")

            def retain(self, symbols):
                self.subscriptions = symbols

            def current(self, symbol):
                return frame(HALF).drop(columns="Symbol").set_index("Datetime")

            def latest(self, symbol):
                return (now if symbol == A else now - MINUTE), 100

            def forbidden(self, *args):
                raise AssertionError("禁止访问交易接口")

            trade = property(forbidden)
            submit_order = cancel_order = replace_order = modify_order = forbidden

        feed = Source()

        def run():
            with paper.locked_account(self.path) as db:
                return shadow.shadow_step(db, "test", ONE, self.data, self.members, HALF.date,
                                          HALF.date, self.daily, feed, clock=lambda: now)

        offline = run()
        self.assertEqual(offline["received_minutes"], 0)
        self.assertEqual(offline["errors"]["calendar_or_subscription"], "network")
        feed.connected = True
        now += MINUTE
        live = run()
        self.assertEqual(feed.subscriptions, [A, SYMBOL])
        self.assertEqual(live["received_minutes"], 32)
        self.assertEqual(live["errors"][SYMBOL + "/quote"], "stale_quote")
        self.assertEqual(live["quote_batches"], 1)
        self.assertEqual(live["new_orders"], 0)
        self.assertEqual(run()["new_events"], 0)
        now += MINUTE
        self.assertEqual(run()["quote_batches"], 2)
        with paper.locked_account(self.path) as db:
            restored, prices = shadow.recorded(db, "test")
        self.assertEqual(len(restored), 34)
        self.assertEqual(restored[0].available_at, self.at + MINUTE + timedelta(seconds=2))
        self.assertEqual(set(prices[restored[0].available_at]), {A})

    def test_shadow_quote_time_must_not_precede_order(self):
        sim = play.LocalSimulation(ONE, prices={T: {A: (T - MINUTE, 100)}})
        sim.book.session(FIRST)
        order = sim.book.reserve(plan(), T, 100000)
        sim.after(T)
        self.assertEqual(order.filled, 0)
        self.assertFalse(sim.book.positions)
