"""阶段 02。全部使用确定性工程夹具，不把合成数据用于收益分析。"""

from dataclasses import replace
from datetime import date, timedelta
from importlib import import_module
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import pandas as pd

from tests.test_asm_pro_us import ENHANCED, ORIGINAL, PACKAGE, config


market = import_module(f"{PACKAGE}.market")
events = import_module(f"{PACKAGE}.data.events")
actions = import_module(f"{PACKAGE}.data.actions")
cli = import_module(f"{PACKAGE}.cli")
# 手算基准固定为 R1，避免本机运行配置改变历史回归样本的预期。
enhanced = config.load_config(ENHANCED).legacy_universe().model_copy(
    update={"min_rr": 1.8, "spy_trend_filter": True, "dual_index_pause": False,
            "two_stage": None, "spread": None})
original = config.load_config(ORIGINAL)
MINUTE = market.MINUTE
SYMBOL = "SPY.US"
DAY = date(2024, 7, 2)
SESSIONS = market.xnys_sessions(date(2024, 7, 1), date(2024, 7, 4))
FIRST, NORMAL, HALF = SESSIONS.values()


def minute(start, price=100, symbol=SYMBOL, delay=0):
    available = start + (delay + 1) * MINUTE
    bar = market.Bar(symbol, start, start + MINUTE, price, price + 1, price - 1,
                     price, 10, available_at=available, turnover=price * 10)
    return market.Observation(symbol, start, available, bar)


def source(session, price=100):
    return [minute(session.open + i * MINUTE, price)
            for i in range((session.close - session.open) // MINUTE)]


def decisions(stream, rows):
    return {e.raw.end: e.decision for e in stream.feed(rows)
            if isinstance(e, events.CloseEvent) and e.decision is not None}


def frame(session):
    return pd.DataFrame([
        dict(Symbol=r.symbol, Datetime=r.start, Open=r.bar.open, High=r.bar.high,
             Low=r.bar.low, Close=r.bar.close, Volume=r.bar.volume)
        for r in source(session)
    ])


class TestMarket(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name)
        self.csv = self.directory / "bars.csv"

    def test_csv_close_and_indexed_parquet_open(self):
        table = frame(NORMAL)
        path = self.directory / "bars.parquet"
        table.set_index(["Symbol", "Datetime"]).to_parquet(path)
        table["Datetime"] = (table.Datetime + MINUTE).dt.tz_convert(market.NY)
        table.to_csv(self.csv, index=False)
        parquet = market.read_history([path], timestamp="start")
        csv = market.read_history([self.csv], timestamp="end")
        self.assertEqual(csv.observations, parquet.observations)
        first = csv.observations[0].bar
        self.assertEqual(first.start, NORMAL.open)
        self.assertEqual(first.available_at, first.end)
        self.assertEqual(first.start.utcoffset(), timedelta(0))
        self.assertEqual(csv.quality[SYMBOL]["assumed_at_close"], 390)
        self.assertEqual(csv.quality[SYMBOL]["assumed_raw"], 390)
        key = csv.keys[0]
        self.assertEqual(len({key, parquet.keys[0], replace(key, timezone="UTC"),
                              replace(key, session="extended"),
                              replace(key, adjustment="forward")}), 5)

    def test_bad_time_and_adjustment(self):
        table = frame(NORMAL).head(1)
        for column, value in (
            ("Datetime", "2024-07-02 09:30:00"),
            ("available_at", "2024-07-02T13:31:00"),
            ("available_at", NORMAL.open),
            ("adjustment", "forward"),
        ):
            with self.subTest(column=column), self.assertRaises(ValueError):
                table.assign(**{column: value}).to_csv(self.csv, index=False)
                market.read_history([self.csv], timestamp="start")
        with self.assertRaises(ValueError):
            market.read_history([self.csv], timestamp="guess")

    def test_quality_and_no_fabricated_bars(self):
        table = frame(NORMAL).assign(Halted=False)
        table.loc[7, "Halted"] = True
        table.loc[21, "Low"] = 200
        table.loc[50, "Volume"] = 0
        table = pd.concat([
            table.drop(33), table.iloc[[8]], table.iloc[[9]].assign(Close=101),
            table.iloc[[0]].assign(Datetime=NORMAL.open - MINUTE),
            table.iloc[[1]].assign(Datetime=NORMAL.open + timedelta(seconds=1)),
            table.iloc[[2]].assign(Datetime="2024-07-06T14:00:00Z"),
        ])
        table.to_csv(self.csv, index=False)
        data = market.read_history([self.csv], timestamp="start", symbols=[SYMBOL, "XYZ.US"],
                                   start=DAY, end=date(2024, 7, 6))
        report = cli.audit(enhanced, data)["symbols"]
        stats = report[SYMBOL]
        self.assertEqual(stats["duplicates"], 2)
        self.assertEqual(stats["conflicts"], 1)
        self.assertGreater(stats["out_of_order"], 0)
        self.assertEqual(stats["outside_session"], 2)
        self.assertEqual(stats["off_grid"], 1)
        self.assertEqual(stats["invalid"], 1)
        self.assertEqual(stats["zero_volume"], 1)
        self.assertEqual(stats["halted"], 1)
        self.assertEqual(stats["incomplete_days"], {
            "2024-07-02": 4, "2024-07-03": 210, "2024-07-05": 390,
        })
        self.assertEqual(stats["bars"], {"1": 386, "15": 23, "240": 1, "1440": 0})
        self.assertIn("no_action_records", stats["risks"])
        self.assertEqual(report["XYZ.US"]["missing_minutes"], 990)

    def test_cli_with_actions_and_delay(self):
        table = frame(HALF)
        table["available_at"] = table.Datetime + MINUTE
        table.loc[1, "available_at"] = HALF.open + 16 * MINUTE
        table.to_csv(self.csv, index=False)
        path = self.directory / "actions.csv"
        path.write_text("symbol,ex_date,split_ratio\nSPY.US,2024-07-03,2\n", encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-B", str(Path(cli.__file__)), "data-audit",
             "--timestamp", "start", "--bars", str(self.csv), "--actions", str(path),
             "--config", str(ORIGINAL)],
            cwd=self.directory, capture_output=True, timeout=40,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertFalse(report["trading_writes_enabled"])
        self.assertEqual(report["variant"], "original")
        stats = report["symbols"][SYMBOL]
        self.assertEqual(stats["delayed"], 1)
        self.assertEqual(stats["assumed_at_close"], 0)
        self.assertEqual(stats["decisions"]["on_time"], 13)
        self.assertEqual(stats["splits"], 1)
        self.assertEqual(stats["short_240m"], 1)


class TestCausality(unittest.TestCase):
    def test_calendar_dst_and_weekend(self):
        spring = market.xnys_sessions(date(2024, 3, 8), date(2024, 3, 11))
        fall = market.xnys_sessions(date(2024, 11, 1), date(2024, 11, 4))
        self.assertEqual([s.open.hour for s in spring.values()], [14, 13])
        self.assertEqual([s.open.hour for s in fall.values()], [13, 14])
        self.assertEqual(market.xnys_sessions(date(2024, 7, 6), date(2024, 7, 7)), {})
        self.assertNotIn(date(2024, 7, 4), SESSIONS)

    def test_full_and_short_sessions(self):
        for session, expected in ((NORMAL, [390, 26, 2, 1]), (HALF, [210, 14, 1, 1])):
            stream = events.MarketStream(enhanced, SESSIONS)
            data = source(session)
            data[-1] = minute(data[-1].start, 107)
            closed = list(stream.feed(data))
            book = stream.closed[SYMBOL]
            self.assertEqual([len(book[t]) for t in (1, 15, 240, 1440)], expected)
            self.assertEqual(len(closed), sum(expected))
            self.assertEqual([e.minutes for e in closed[-4:]], [1, 1440, 240, 15])
            tail = book[240][session.close]
            self.assertTrue(tail.shortened)
            self.assertEqual(tail.end - tail.start, (150 if session == NORMAL else 210) * MINUTE)
            self.assertEqual((tail.open, tail.high, tail.low, tail.close), (100, 108, 99, 107))
            self.assertEqual(tail.volume, (tail.end - tail.start) // MINUTE * 10)
            self.assertEqual(book[1440][session.close].turnover, expected[0] * 1000 + 70)

    def test_both_alignment_modes(self):
        data = source(FIRST, 90) + source(NORMAL, 100) + source(HALF, 110)
        a = decisions(events.MarketStream(enhanced, SESSIONS), data)
        b = decisions(events.MarketStream(original, SESSIONS), data)
        boundary = NORMAL.open + 240 * MINUTE
        self.assertEqual(a[boundary].higher.end, FIRST.close)
        self.assertEqual(a[boundary + 15 * MINUTE].higher.end, boundary)
        self.assertEqual(b[boundary - 15 * MINUTE].higher.end, FIRST.open + 240 * MINUTE)
        self.assertEqual(b[boundary].higher.end, FIRST.close)
        self.assertEqual(b[boundary + 15 * MINUTE].higher.end, FIRST.close)
        self.assertEqual(b[NORMAL.close].higher.end, boundary)
        self.assertEqual(b[HALF.close].higher.end, NORMAL.close)
        self.assertEqual(a[HALF.open + 15 * MINUTE].higher.end, NORMAL.close)
        for inputs in (a, b):
            for item in inputs.values():
                if item.higher:
                    self.assertLessEqual(item.higher.end, item.signal.start)
                    self.assertLessEqual(item.higher.available_at, item.signal.end)

    def test_missing_minute_does_not_advance_reference(self):
        data = source(NORMAL)
        del data[2]
        stream = events.MarketStream(enhanced, SESSIONS)
        inputs = decisions(stream, source(FIRST) + data)
        self.assertNotIn(NORMAL.open + 15 * MINUTE, inputs)
        self.assertIsNone(inputs[NORMAL.open + 255 * MINUTE].higher)
        self.assertNotIn(NORMAL.close, stream.closed[SYMBOL][1440])

    def test_higher_arrives_exactly_at_decision(self):
        rows = source(NORMAL)
        delayed = minute(rows.pop(0).start, delay=254)
        rows.insert(254, delayed)
        inputs = decisions(events.MarketStream(enhanced, SESSIONS), rows)
        item = inputs[NORMAL.open + 255 * MINUTE]
        self.assertEqual(item.higher.end, item.signal.start)
        self.assertEqual(item.higher.available_at, item.signal.end)

    def test_single_gap_invalidates_only_dependent_windows(self):
        rows = source(NORMAL)
        del rows[5]
        stream = events.MarketStream(enhanced, SESSIONS)
        decisions(stream, rows)
        self.assertEqual([len(stream.closed[SYMBOL][span]) for span in (1, 15, 240, 1440)],
                         [389, 25, 1, 0])
        self.assertTrue(stream.closed[SYMBOL][240][NORMAL.close].shortened)

    def test_delayed_minute_and_watermark(self):
        data = source(NORMAL)
        delayed = minute(data.pop(0).start, 110, delay=255)
        data.insert(255, delayed)
        stream = events.MarketStream(enhanced, SESSIONS)
        inputs = decisions(stream, data)
        self.assertNotIn(NORMAL.open + 15 * MINUTE, inputs)
        self.assertIsNone(inputs[NORMAL.open + 255 * MINUTE].higher)
        higher = inputs[NORMAL.open + 270 * MINUTE].higher
        self.assertEqual(higher.available_at, delayed.available_at)
        self.assertEqual(higher.open, 110)
        with self.assertRaises(ValueError):
            stream.advance(NORMAL.open)
        with self.assertRaises(ValueError):
            events.MarketStream(enhanced, SESSIONS).advance(NORMAL.open, [data[0]])

    def test_prefix_stream_and_future_conflict(self):
        data = source(NORMAL)
        cut = 255
        for cfg in (original, enhanced):
            prefix = list(events.MarketStream(cfg, SESSIONS).feed(data[:cut]))
            one = events.MarketStream(cfg, SESSIONS)
            incremental = [e for row in data[:cut] for e in one.advance(row.available_at, [row])]
            self.assertEqual(incremental, prefix)
            # 将未来行情改为极端价格，另追加一条过去分钟的迟到修订。
            changed = [minute(row.start, 999) for row in data[cut:]]
            changed.insert(1, minute(NORMAL.open, 110, delay=cut))
            stream = events.MarketStream(cfg, SESSIONS)
            complete = list(stream.feed(data[:cut] + changed))
            self.assertEqual(complete[:len(prefix)], prefix)
            self.assertEqual(stream.quality[SYMBOL]["conflicts"], 1)
            self.assertNotIn(NORMAL.open + 240 * MINUTE, stream.closed[SYMBOL][240])

    def test_symbol_order_independent(self):
        data = [minute(r.start, price, symbol) for r in source(NORMAL)[:15]
                for price, symbol in ((10, "QQQ.US"), (20, SYMBOL))]
        other = [r for i in range(0, len(data), 2) for r in reversed(data[i:i + 2])]
        a = list(events.MarketStream(enhanced, SESSIONS).feed(data))
        b = list(events.MarketStream(enhanced, SESSIONS).feed(other))
        self.assertEqual(a, b)
        self.assertEqual([e.decision.signal.close for e in a if e.decision], [10, 20])

    def test_conflict_in_same_batch_as_late_completion(self):
        data = source(NORMAL)[1:15]
        stream = events.MarketStream(enhanced, SESSIONS)
        list(stream.feed(data))
        batch = stream.advance(NORMAL.open + 16 * MINUTE, [
            minute(NORMAL.open, delay=15),
            minute(NORMAL.open + MINUTE, price=120, delay=14),
        ])
        self.assertTrue(any(isinstance(e, events.Conflict) for e in batch))
        self.assertFalse(any(isinstance(e, events.CloseEvent) and e.minutes == 15
                             for e in batch))
        self.assertEqual(stream.closed[SYMBOL][15], {})

    def test_warm_from_cache_stops_before_future_action_and_delay(self):
        action = actions.CorporateAction(SYMBOL, DAY, split_ratio=2)
        rows = source(FIRST) + source(NORMAL, 50)
        history = market.History(SESSIONS, (), rows, {}, {DAY: {SYMBOL: action}})
        stream = events.MarketStream.warm_from_cache(enhanced, history, FIRST.close)
        before = stream.signal_history(SYMBOL, 240, FIRST.close)
        self.assertEqual([bar.close for bar in before], [100, 100])
        with self.assertRaises(ValueError):
            stream.signal_history(SYMBOL, 15, NORMAL.close)
        feed = stream.feed(rows[390:])
        self.assertIsInstance(next(feed), actions.ActionEvent)
        self.assertEqual(stream.now, NORMAL.open)
        self.assertEqual(len(stream.closed[SYMBOL][1]), 390)
        after = stream.signal_history(SYMBOL, 240, FIRST.close)
        self.assertEqual([bar.close for bar in after], [50, 50])
        self.assertTrue(after[-1].shortened)
        self.assertEqual(before[-1].close, 100)

    def test_warmup_across_dst_and_half_days(self):
        sessions = market.xnys_sessions(date(2024, 6, 3), date(2024, 12, 3))
        stream = events.MarketStream(enhanced, sessions)
        rows = (r for session in sessions.values() for r in source(session))
        inputs = list(decisions(stream, rows).values())
        first = next(i for i, item in enumerate(inputs) if item.windows_ready)
        self.assertEqual(inputs[first - 1].higher_count, 199)
        self.assertEqual(inputs[first].higher_count, 200)
        self.assertEqual(inputs[-1].slot_count, 20)
        self.assertEqual(inputs[-1].daily_count, 20)
        self.assertGreater(inputs[first].signal_count, 200)


class TestActions(unittest.TestCase):
    def test_split_effective_not_retroactive(self):
        action = actions.CorporateAction(SYMBOL, DAY, split_ratio=2)
        stream = events.MarketStream(enhanced, SESSIONS, {DAY: {SYMBOL: action}})
        before = decisions(stream, source(FIRST))[FIRST.close].signal
        self.assertEqual(stream.signal_view(before).close, 100)
        event, = stream.advance(NORMAL.open)
        self.assertEqual(event.at, NORMAL.open)
        after = decisions(stream, source(NORMAL, 50)[:15])[NORMAL.open + 15 * MINUTE]
        self.assertEqual(after.higher.close, 50)
        self.assertEqual(after.higher.volume, 150 * 10 * 2)
        self.assertEqual(after.signal.close, 50)
        self.assertEqual(before.close, 100)
        self.assertEqual(stream.closed[SYMBOL][240][FIRST.close].close, 100)
        self.assertEqual(stream.closed[SYMBOL][1][NORMAL.open + MINUTE].volume, 10)

    def test_quantities_dividends_and_idempotence(self):
        state = actions.ActionState(SYMBOL, 10, 96, (actions.Pending(4, 100),))
        action = actions.CorporateAction(SYMBOL, DAY, 2, 0.5, pay_date=HALF.date)
        event = actions.ActionEvent(NORMAL.open, action)
        self.assertEqual(state.apply(event), 0)
        self.assertEqual(state.apply(event), 0)
        self.assertEqual((state.shares, state.stop), (20, 47.5))
        self.assertEqual(state.pending, (actions.Pending(8, 49.5),))
        self.assertEqual(state.receivables[DAY], (HALF.date, 10))
        self.assertEqual(state.settle(DAY), 0)
        self.assertEqual(state.settle(HALF.date), 10)
        self.assertEqual(state.settle(HALF.date), 0)

    def test_reverse_split_with_fraction_and_unknown_payment(self):
        state = actions.ActionState(SYMBOL, 11, 50, (actions.Pending(1, 49),))
        action = actions.CorporateAction(SYMBOL, DAY, 0.5, 1)
        with self.assertRaises(ValueError):
            state.apply(actions.ActionEvent(NORMAL.open, action))
        self.assertEqual(state.shares, 11)
        event = actions.ActionEvent(NORMAL.open, replace(action, cash_in_lieu_price=100))
        self.assertEqual(state.apply(event), 50)
        self.assertEqual(state.shares, 5)
        self.assertFalse(state.pending)
        self.assertEqual(state.settle(HALF.date), 0)
        self.assertIn(DAY, state.receivables)
