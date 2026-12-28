"""15 分钟确认后的报价择时研究。使用临时文件和内存行情，不连接券商。"""

from datetime import timedelta
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from tests.test_asm_pro_us import PACKAGE
from tests.test_asm_pro_us_backtest import FIRST, MINUTE, T
from tests.test_asm_pro_us_entry_timing import A, profile, signal


quotes = import_module(f"{PACKAGE}.studies.entry.entry_quotes")
capture = import_module(f"{PACKAGE}.studies.entry.entry_capture")
engine = import_module(f"{PACKAGE}.studies.entry.entry_execution")
SECOND = timedelta(seconds=1)


def sample(at, price, size=50):
    return dict(ask=price, ask_size=size, bid=price - 0.01,
                quote_at=(at + 2 * SECOND).isoformat(),
                requested_at=(at + SECOND).isoformat(),
                depth_requested_at=(at + 3 * SECOND).isoformat(),
                received_at=(at + 4 * SECOND).isoformat())


def simulate(prices, missing=(), low=None, revisions=None, publish=11, minutes=14):
    row = dict(signal(), trail_long=97)
    archive = dict(day=str(FIRST.date), pool=[A], expected=25, batches=[
        dict(end=T.isoformat(), published_at=(T + publish * SECOND).isoformat(), rows=[row])])
    bars = {}
    for i in range(minutes + 1):
        if i in missing:
            continue
        end = T + i * MINUTE
        bars[end] = {A: NS(start=end - MINUTE, end=end, low=low if i == 3 and low else 99,
                          high=100.1, close=100, open=100, volume=500)}
    arms = [engine.Arm(profile, wait) for wait in (False, True)]
    engine.replay_day(FIRST, archive, bars, arms, prices, revisions)
    return arms


def snapshots(a=100, b=99.9, c=99.5):
    return {(T, A, lag): sample(T + lag * MINUTE + 11 * SECOND, price)
            for lag, price in zip(engine.OFFSETS, (a, b, c)) if price is not None}


class TestWait(unittest.TestCase):
    def test_first_improvement_not_best_future_price(self):
        base, wait = simulate(snapshots())
        self.assertEqual(wait.buys[T, A]["offset"], 5)
        self.assertEqual(wait.buys[T, A]["price"], 99.9)
        self.assertEqual(base.buys[T, A]["price"], 100)
        self.assertEqual(wait.buys[T, A]["shares"], 50)
        self.assertGreater(wait.book.fees, 0)
        self.assertEqual(wait.book.positions[A].stop, 98)
        self.assertEqual(wait.book.positions[A].target, 104)
        self.assertEqual(engine.compare([base, wait])["matched"], 1)

    def test_never_chase_and_do_not_relax_rr(self):
        _, wait = simulate(snapshots(b=100, c=99.8))
        self.assertEqual(wait.buys[T, A]["offset"], 10)
        base, wait = simulate(snapshots(a=102, b=101.9, c=101.5))
        self.assertFalse(base.buys or wait.buys)
        _, wait = simulate(snapshots(b=100.1, c=100))
        self.assertFalse(wait.buys)
        self.assertEqual(wait.book.frozen, 0)

    def test_no_proxy_substitution_and_no_backdating_after_feed_stops(self):
        for data in ({}, snapshots(a=None)):
            base, wait = simulate(data)
            self.assertFalse(base.buys or wait.buys)
        base, wait = simulate(None, minutes=0)
        self.assertFalse(base.buys or wait.buys)
        self.assertGreaterEqual(base.book.last_report, T + 11 * SECOND)

    def test_missing_touched_or_already_revised_path_invalidates_wait(self):
        for options in (dict(missing=[3]), dict(low=97.9),
                        dict(revisions={(T + MINUTE, A): T + 4 * MINUTE})):
            base, wait = simulate(snapshots(), **options)
            self.assertTrue(base.buys)
            self.assertFalse(wait.buys)
        _, wait = simulate(snapshots(), revisions={(T + MINUTE, A): T + 7 * MINUTE})
        self.assertTrue(wait.buys)

    def test_future_crossed_or_stale_quotes_rejected(self):
        for field, value in (("quote_at", T.isoformat()), ("ask_size", 0), ("bid", 101),
                             ("received_at", (T + MINUTE).isoformat())):
            data = snapshots()
            data[T, A, 0][field] = value
            with self.assertRaises(ValueError):
                simulate(data)

    def test_net_rr_risk_cap_and_cooldown_still_apply(self):
        arm = engine.Arm(profile, True)
        arm.book.session(FIRST)
        for i in range(7):
            at = T + 15 * i * MINUTE
            arm.decide(FIRST, at, at, {A: signal(at)})
            self.assertEqual(bool(arm.pending), i in (0, 6))
            if arm.pending:
                order = arm.pending[A]
                self.assertLessEqual(order.risk, profile.risk.risk_per_trade * arm.book.equity)
                self.assertLessEqual(order.quantity * 100, 15000)
            arm.finish(at + MINUTE)


class TestCapture(unittest.TestCase):
    def test_first_valid_ask_survives_restart_and_replays(self):
        at = T + 11 * SECOND
        row = dict(signal(), selected=True, rejected=[], entry_mode="spread", windows_ready=True,
                   available_at=T.isoformat(), htf_end=FIRST.open.isoformat())
        report = dict(config_hash=profile.config_hash(), end=T.isoformat(),
                      published_at=at.isoformat(), paper_cutoff=(T + 10 * SECOND).isoformat(),
                      results=[row])
        record = dict(sample(at, 100), source="longbridge_depth")
        with TemporaryDirectory() as tmp, patch.object(capture, "now_utc", return_value=at + SECOND), \
                patch.object(capture, "snapshot", return_value=(record, "")) as read:
            root = Path(tmp)
            for _ in range(2):
                capture.collect_slot(NS(blocked=None), root, report, {A}, profile, T, 0, root / "STOP")
            read.assert_called_once()
            archive = dict(pool=[A], config=profile.config_hash(), batches=[report])
            data = quotes.depth_records(root, archive)
            base, wait = simulate(data)
            self.assertEqual(base.buys[T, A]["price"], 100)
            self.assertFalse(wait.buys)

    def test_fresh_direct_snapshot_and_missing_depth(self):
        client = Mock(paper=True, trading_enabled=False)
        wrapper = NS(client=client, _call=lambda fn: fn())
        item = NS(symbol=A, trade_status="ok", last_done=100, timestamp=T + 2 * SECOND)
        client.quote.quote.return_value = [item]
        depth = NS(bids=[NS(position=1, volume=50, price=99.9)],
                   asks=[NS(position=1, volume=8, price=100.1)])
        client.quote.depth.return_value = depth

        def read():
            stamps = iter(T + n * SECOND for n in (1, 3, 4))
            with patch.object(capture, "sdk", return_value=NS(TradeStatus=NS(Normal="ok"))):
                return capture.snapshot(wrapper, A, T, T + MINUTE, lambda: next(stamps))

        record, reason = read()
        self.assertFalse(reason)
        self.assertEqual((record["ask"], record["ask_size"]), (100.1, 8))
        client.subscribe_quotes.assert_not_called()
        client.trade.assert_not_called()
        depth.asks = []
        self.assertEqual(read(), (None, "missing_depth"))
        item.timestamp = T
        self.assertEqual(read(), (None, "not_fresh"))
        client.trading_enabled = True
        with self.assertRaises(ValueError):
            read()

    def test_full_pool_and_confirmed_cutoff_required(self):
        names = [f"S{i}.US" for i in range(150)]
        spec = dict(symbols=names, day=str(FIRST.date), benchmark="SPY.US",
                    cutoff=(FIRST.open - MINUTE).isoformat())
        self.assertEqual(len(quotes.validate(spec, FIRST, profile)), 150)
        with self.assertRaises(ValueError):
            quotes.validate(dict(spec, symbols=names[:-1]), FIRST, profile)
        pool = [f"S{i}.US" for i in range(250)]
        full = dict(spec, symbols=pool, selected=[dict(symbol=s) for s in pool],
                    excluded=[dict(reason="outside_top_n")], qualified=251, limit=250,
                    universe=dict(max_symbols=250))
        self.assertEqual(quotes.validate(full, FIRST, profile), set(pool))
        with self.assertRaises(ValueError):
            quotes.validate(dict(full, symbols=pool[:-1]), FIRST, profile)
        smaller = dict(full, symbols=pool[:-1], selected=full["selected"][:-1], qualified=249, excluded=[])
        self.assertEqual(quotes.validate(smaller, FIRST, profile), set(pool[:-1]))
        report = dict(config_hash=profile.config_hash(), end=T.isoformat(),
                      published_at=(T + 12 * SECOND).isoformat(), paper_cutoff=(T + 11 * SECOND).isoformat(),
                      results=[])
        with self.assertRaises(ValueError):
            capture.candidates(report, set(names), T, profile)

    def test_stop_does_not_open_quote_client_or_broker(self):
        with TemporaryDirectory() as tmp, patch.object(capture, "Quotes") as factory:
            root = Path(tmp)
            (root / "STOP").touch()
            with patch.object(capture, "now_utc", return_value=FIRST.open):
                capture.watch(root, FIRST.date, 1)
            self.assertEqual(quotes.load(root / "watch.json")["phase"], "stopped")
            factory.return_value._call.assert_not_called()
