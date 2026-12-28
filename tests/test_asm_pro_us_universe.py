"""阶段 05。日历、成交额和行情夹具均为确定性工程测试，不评价收益。"""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import date, timedelta
from importlib import import_module
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import pandas as pd

from tests.test_asm_pro_us import ENHANCED, PACKAGE, config
from tests.test_asm_pro_us_market import (
    HALF, MINUTE, NORMAL, SYMBOL, actions, cli, enhanced, frame, market, minute, source,
)


universe = import_module(f"{PACKAGE}.strategy.universe")
active = config.load_config(ENHANCED)
scanner = import_module(f"{PACKAGE}.strategy.scan")
SESSIONS = market.xnys_sessions(date(2024, 5, 1), date(2024, 7, 3))
A, B, C = "AAA.US", "BBB.US", "CCC.US"
AMOUNT = 100_000_000


def history(rows=(), names=(A, B, C, SYMBOL), sessions=SESSIONS):
    keys = tuple(market.CacheKey(s, "raw", market.NY.key, "XNYS.regular", "start")
                 for s in names)
    return market.History(sessions, keys, rows, {}, None)


def daily_cache(names, sessions=SESSIONS):
    return {(symbol, day): [universe.Daily(10, 1, AMOUNT, session.close)]
            for symbol in names for day, session in sessions.items()}


def fixed(*names):
    return universe.read_membership(symbols=names)


def select(names, daily, config=enhanced):
    return next(scanner.replay(config, history(), fixed(*names), HALF.date, HALF.date,
                               daily=daily, scan=False))


def symbols(report):
    return [item["symbol"] for item in report["selected"]]


class TestUniverse(unittest.TestCase):
    def test_fifty_choose_forty_and_configured_limit(self):
        names = [f"S{i:02}.US" for i in range(50)]
        daily = daily_cache(names)
        # 最后一个代码以成交额胜出，其余平局按代码升序，不能依赖输入顺序。
        daily[names[-1], NORMAL.date][0] = universe.Daily(10, 1, AMOUNT + 20, NORMAL.close)
        settings = enhanced.universe.model_copy(update={"max_symbols": 40})
        old = enhanced.model_copy(update={"universe": settings})
        report = select(names[::-1], daily, old)
        self.assertEqual(symbols(report), [names[-1], *names[:39]])
        self.assertEqual(report["selected"][0]["average_turnover"], AMOUNT + 1)
        self.assertEqual(len(report["excluded"]), 10)
        self.assertEqual({r["reason"] for r in report["excluded"]}, {"outside_top_n"})
        self.assertIn("fixed_list_survivorship_bias", report["warnings"])
        self.assertEqual(select(names, daily, old), report)
        for limit in (30, 50):
            settings = enhanced.universe.model_copy(update={"max_symbols": limit})
            cfg = enhanced.model_copy(update={"universe": settings})
            self.assertEqual(len(select(names, daily, cfg)["selected"]), limit)

    def test_asm_membership_and_daily_limit(self):
        broker = import_module(f"{PACKAGE}.broker.data")
        members = universe.read_membership(broker.DEFAULT_MEMBERSHIP)
        stocks = members.visible(HALF.date, NORMAL.close)
        self.assertEqual(len(stocks), 800)
        self.assertTrue(all(m.security_type == "common_stock" and s.endswith(".US")
                            for s, m in stocks.items()))
        self.assertFalse({"SPY.US", "QQQ.US"} & stocks.keys())
        legacy = universe.read_membership(
            broker.ROOT.parent / "28_anchored_session_vwap" / "universe_candidates.csv")
        self.assertFalse({m.symbol for m in legacy.fixed if m.security_type == "common_stock"}
                         - stocks.keys())
        names = sorted(stocks)
        daily = daily_cache(names)
        daily[names[-1], NORMAL.date] = [universe.Daily(10, 1, AMOUNT + 20, NORMAL.close)]
        daily[names[-2], HALF.date] = [universe.Daily(10, 1, AMOUNT * 100, HALF.close)]
        result = select(names[::-1], daily, active)
        self.assertEqual(symbols(result), [names[-1], *names[:249]])
        self.assertEqual(len(result["monitor"]), 252)
        self.assertIn("QQQ.US", result["monitor"])
        self.assertIn(SYMBOL, result["monitor"])

    def test_prepare_warms_only_selected_and_benchmark(self):
        broker = import_module(f"{PACKAGE}.broker.data")
        signals = import_module(f"{PACKAGE}.broker.signals")
        warmed = set()
        requested = set()
        sessions = market.xnys_sessions(date(2026, 6, 1), date(2026, 12, 15))
        prior = sorted(sessions)[:-1]

        def cache(quotes, folder, symbol, period, first, last, *, progress=None):
            self.assertLessEqual(last, prior[-1])
            if period == "Day":
                requested.add(symbol)
                days = prior[-19:] if symbol == "AAPL.US" else prior[-20:]
                return [[sessions[d].open.timestamp(), 10, 10, 10, 10, 1, AMOUNT] for d in days]
            self.assertEqual(period, "Min_15")
            warmed.add(symbol)

        def loaded(name, spec, folder, expected, *args, **kwargs):
            # prepare 检查覆盖率，build 从磁盘恢复时只消费有效 K 线。
            return (expected if "progress" in kwargs else {}), 0

        with TemporaryDirectory() as tmp, patch.object(broker, "cache_rows", cache), \
                patch.object(signals, "load_bars", side_effect=loaded), \
                patch.object(signals, "prewarm"), redirect_stdout(StringIO()):
            folder = Path(tmp)
            broker.prepare(None, active, sessions, broker.DEFAULT_MEMBERSHIP, folder)
            spec = json.loads((folder / "selection.json").read_text(encoding="utf-8"))
            self.assertEqual(len(requested), 800)
            self.assertEqual(spec["qualified"], 799)
            self.assertEqual(spec["universe"], active.universe.model_dump())
            self.assertEqual(spec["symbols"], sorted(requested - {"AAPL.US"})[:250])
            self.assertEqual(warmed, set(spec["symbols"]) | {SYMBOL, "QQQ.US"})
            self.assertEqual(spec["excluded"][0]["reason"], "incomplete_daily_window")
            restored = signals.build(active, sessions, folder)
            self.assertEqual(restored.pool.selected[0].quality_score, .5)
            self.assertEqual(restored.pool.selected[0].average_turnover, AMOUNT)
            self.assertEqual(restored.monitor, sorted(warmed))
            (folder / "selection.json").write_text(json.dumps(dict(spec, qualified=249)), encoding="utf-8")
            with self.assertRaisesRegex(signals.SelectionError, "数量不一致"):
                signals.build(active, sessions, folder)
            changed = active.model_copy(update={"spy_trend_filter": not active.spy_trend_filter})
            with self.assertRaisesRegex(ValueError, "配置不符"):
                signals.build(changed, sessions, folder)
            broker.prepare(None, changed, sessions, broker.DEFAULT_MEMBERSHIP, folder)
            refreshed = signals.build(changed, sessions, folder)
            self.assertEqual(refreshed.monitor, restored.monitor)
            self.assertEqual(refreshed.engine.gates[spec["symbols"][0]].spy_trend_filter,
                             changed.spy_trend_filter)

    def test_expansion_cannot_replace_existing_session_or_read_today(self):
        broker = import_module(f"{PACKAGE}.broker.data")
        with TemporaryDirectory() as tmp, patch.object(broker, "cache_rows") as cache:
            folder = Path(tmp)
            binding = dict(config=active.legacy_universe().config_hash())
            (folder / "asm-account.json").write_text(json.dumps(dict(binding=binding)), encoding="utf-8")
            path = folder / "selection.json"
            path.write_bytes(b"original")
            with self.assertRaisesRegex(broker.RecoveryError, "禁止覆盖"):
                broker.prepare(None, active, SESSIONS, broker.DEFAULT_MEMBERSHIP, folder)
            cache.assert_not_called()
            self.assertEqual(path.read_bytes(), b"original")
        for bad in ([HALF], [NORMAL, NORMAL], [NORMAL, list(SESSIONS.values())[0]]):
            with self.assertRaisesRegex(ValueError, "窗口"):
                universe.freeze(active, HALF.date, bad, fixed(A), None)

    def test_inclusive_thresholds_and_approximation(self):
        daily = daily_cache([A, B, C])
        daily[A, NORMAL.date] = [universe.Daily(10, AMOUNT / 10, None, NORMAL.close)]
        daily[B, NORMAL.date] = [universe.Daily(9.99, AMOUNT, AMOUNT, NORMAL.close)]
        daily[C, NORMAL.date] = [universe.Daily(11, AMOUNT, AMOUNT - 1, NORMAL.close)]
        report = select([A, B, C], daily)
        self.assertEqual(symbols(report), [A])
        self.assertEqual(report["selected"][0]["estimated_days"], 1)
        self.assertEqual([r["reason"] for r in report["excluded"]],
                         ["below_min_price", "below_min_turnover"])

    def test_quality_rewards_sustained_volume_and_consistency_without_lookahead(self):
        names = [A, B, C]
        daily = daily_cache(names)
        for i, d in enumerate(list(SESSIONS)[-21:-1]):
            # A 流动性最佳但仅末日放量，B 持续放量且稳定上涨，C 稳定下跌。
            for name, price, volume, amount in (
                (A, 40 if i == 19 else 20, 30 if i == 19 else 1, AMOUNT * 3),
                (B, 20 * 1.01**i, 2 if i >= 15 else 1, AMOUNT * 2),
                (C, 20 * .99**i, 1, AMOUNT),
            ):
                daily[name, d] = [universe.Daily(price, volume, amount, SESSIONS[d].close)]
        report = select(names, daily, active)
        self.assertEqual(symbols(report), [B, A, C])
        first, spike, falling = report["selected"]
        self.assertEqual((first["volume_ratio_5_15"], spike["volume_ratio_5_15"]), (2, 1))
        self.assertAlmostEqual(first["trend_consistency_10"], 1)
        self.assertAlmostEqual(spike["trend_consistency_10"], 1 / 10**.5)
        self.assertAlmostEqual(falling["trend_consistency_10"], -1)
        self.assertAlmostEqual(first["quality_score"], (0.5 + 1 + 1) / 3)
        both = active.model_copy(update={"allow_short": True})
        dual = select(names, daily, both)
        self.assertAlmostEqual(next(r for r in dual["selected"] if r["symbol"] == C)["trend_consistency_10"], 1)
        daily[B, HALF.date] = [universe.Daily(2, 1e9, 1e10, HALF.close)]
        daily[A, NORMAL.date].append(universe.Daily(1, 2, 3, NORMAL.close + MINUTE))
        self.assertEqual(select(names[::-1], daily, active), report)
        self.assertEqual(symbols(select(names, daily)), [A, B, C])

    def test_quality_excludes_ineligible_before_percentiles_and_handles_zero_baseline(self):
        names = [A, B, C]
        daily = daily_cache(names)
        for d in list(SESSIONS)[-21:-6]:
            daily[A, d] = [universe.Daily(20, 0, 0, SESSIONS[d].close)]
        for d in list(SESSIONS)[-6:-1]:
            daily[A, d] = [universe.Daily(20, 100, 4 * AMOUNT, SESSIONS[d].close)]
        daily[B, NORMAL.date] = [universe.Daily(20, 1, 2 * AMOUNT, NORMAL.close)]
        daily[C, NORMAL.date] = [universe.Daily(9, 300, 1e12, NORMAL.close)]
        report = select(names, daily, active)
        self.assertEqual(symbols(report), [B, A])
        self.assertEqual(report["selected"][0]["turnover_percentile"], 1)
        self.assertIsNone(report["selected"][1]["volume_ratio_5_15"])
        self.assertEqual(report["selected"][1]["volume_percentile"], 0)
        self.assertEqual(report["excluded"][0]["reason"], "below_min_price")
        del daily[B, NORMAL.date]
        self.assertEqual(symbols(select(names, daily, active)), [A])

    def test_missing_day_late_daily_and_conflict(self):
        daily = daily_cache([A, B, C])
        del daily[A, list(SESSIONS)[-4]]
        daily[B, NORMAL.date] = [universe.Daily(10, 5, AMOUNT, NORMAL.close + MINUTE)]
        daily[C, NORMAL.date].append(universe.Daily(10, 1, 2 * AMOUNT, NORMAL.close))
        report = select([A, B, C], daily)
        self.assertEqual(symbols(report), [])
        self.assertEqual([r["reason"] for r in report["excluded"]],
                         ["incomplete_daily_window", "incomplete_daily_window", "daily_conflict"])

    def test_future_close_and_revision_do_not_change_pool(self):
        daily = daily_cache([A, B])
        pool = select([A, B], daily)
        daily[B, HALF.date] = [universe.Daily(900, 1, 10000 * AMOUNT, HALF.close)]
        daily[A, NORMAL.date].append(universe.Daily(1, 1, 5, NORMAL.close + MINUTE))
        self.assertEqual(select([A, B], daily), pool)
        self.assertEqual(pool["cutoff"], NORMAL.close.isoformat())

    def test_exact_day_members_and_known_time(self):
        members = universe.Membership({HALF.date: (
            universe.Member(A, "common_stock", NORMAL.close),
            universe.Member(B, "common_stock", NORMAL.close + MINUTE),
            universe.Member(C, "etf", NORMAL.close),
            universe.Member("OTHER.HK", "common_stock", NORMAL.close),
        )})
        reports = list(scanner.replay(enhanced, history(), members, NORMAL.date, HALF.date,
                                      daily=daily_cache([A, B, C]), scan=False))
        self.assertEqual(symbols(reports[0]), [])
        self.assertIn("no_visible_members", reports[0]["warnings"])
        self.assertEqual(symbols(reports[1]), [A])
        self.assertNotIn(B, json.dumps(reports))
        self.assertEqual({r["symbol"] for r in reports[1]["excluded"]}, {C, "OTHER.HK"})
        self.assertEqual(reports[1]["warnings"], [])

    def test_benchmarks_are_never_entry_stocks(self):
        names = [A, SYMBOL, "QQQ.US"]
        result = select(names, daily_cache(names))
        self.assertEqual(symbols(result), [A])
        self.assertEqual(result["monitor"], [A, SYMBOL])

    def test_full_minutes_turnover_and_unadjusted_price(self):
        dates = list(SESSIONS.values())[-21:]
        rows = []
        for session in dates:
            for obs in source(session, price=12):
                rows.append(replace(obs, bar=replace(obs.bar, turnover=500_000)))
        # 窗口内拆股不能改变未复权日线成交额和收盘价。
        data = history()
        data.observations = [replace(r, symbol=A, bar=replace(r.bar, symbol=A)) for r in rows]
        data.actions = {NORMAL.date: {A: actions.CorporateAction(A, NORMAL.date, split_ratio=2)}}

        def result():
            return next(scanner.replay(enhanced, data, fixed(A), HALF.date, HALF.date, scan=False))

        report = result()
        self.assertEqual(report["selected"][0]["average_turnover"], 390 * 500_000)
        self.assertEqual(report["selected"][0]["previous_close"], 12)
        self.assertEqual(report["selected"][0]["estimated_days"], 0)
        data.observations.pop(100)
        self.assertEqual(symbols(result()), [])


def minutes(session, names, count=15):
    return [minute(session.open + i * MINUTE, symbol=s)
            for i in range(count) for s in names]


def warm_minutes(sessions, order):
    last = list(sessions.values())[-1]
    # 前 100 多个交易日均未入池，进入当天的已确认枢轴才可用作目标。
    price = 100
    for session in sessions.values():
        for i in range((session.close - session.open) // MINUTE):
            spike = session == last and i == 0
            surge = session == last and i >= 60
            price += 0.08 if surge else 0.005
            for symbol in order:
                obs = minute(session.open + i * MINUTE, price, symbol)
                yield replace(obs, bar=replace(
                    obs.bar, high=price + (12 if spike else 0.005), low=price - 0.005,
                    volume=(50 if symbol == B else 40) if surge else 10,
                ))


class TestScan(unittest.TestCase):
    def test_rank_all_ties(self):
        rows = [dict(symbol=s, candidate=True, score_long=score, rr_long=rr, rvol=rv)
                for s, score, rr, rv in (
                    ("E.US", 80, 2, 1), ("D.US", 80, 2, 1),
                    ("C.US", 80, 2, 2), ("B.US", 80, 3, 1), ("A.US", 81, 1.9, 1),
                )]
        rows.append(dict(symbol="OUT.US", candidate=False))
        for inputs in (rows, rows[::-1]):
            self.assertEqual([r["symbol"] for r in scanner.rank_candidates(inputs)],
                             ["A.US", "B.US", "C.US", "D.US", "E.US"])

    def test_dropped_positions_and_pending_remain_monitored(self):
        members = universe.Membership({
            NORMAL.date: fixed(A, B).fixed, HALF.date: fixed(C).fixed,
        })
        rows = minutes(NORMAL, [A, B, SYMBOL]) + minutes(HALF, [C, A, B, SYMBOL])
        reports = list(scanner.replay(enhanced, history(rows), members, NORMAL.date, HALF.date,
                                      daily=daily_cache([A, B, C]), held=[A], pending=[B]))
        self.assertEqual(len(reports), 26 + 14)
        self.assertEqual(symbols(reports[0]), [A, B])
        self.assertTrue(all(symbols(r) == [C] for r in reports[26:]))
        after = reports[26]
        self.assertEqual(after["monitor"], [A, B, C, SYMBOL])
        self.assertEqual(after["candidates"], [])
        results = {r["symbol"]: r for r in after["results"]}
        self.assertIn("flat", results[A]["rejected"])
        self.assertIn("no_pending_entry", results[B]["rejected"])
        self.assertIn("outside_universe", results[A]["rejected"])
        self.assertIn("windows_ready", results[C]["rejected"])
        self.assertIsNone(results[C]["plan"])

    def test_no_ticks_still_reports_all_missing_and_timeouts(self):
        reports = list(scanner.replay(enhanced, history(), fixed(A), HALF.date, HALF.date,
                                      daily=daily_cache([A]), wait_seconds=10))
        self.assertEqual(len(reports), 14)
        first = reports[0]
        self.assertEqual(first["timed_out"], [A, SYMBOL])
        self.assertEqual(first["published_at"], (HALF.open + 15 * MINUTE + timedelta(seconds=10)).isoformat())
        self.assertEqual(reports[-1]["end"], HALF.close.isoformat())

    def test_late_never_becomes_candidate_and_no_future_leak(self):
        rows = minutes(HALF, [A, SYMBOL], 30)
        end = HALF.open + 15 * MINUTE
        rows.remove(minute(end - MINUTE, symbol=A))
        rows.append(minute(end - MINUTE, symbol=A, delay=1))
        rows.sort(key=lambda r: r.available_at)

        def run(observations, wait):
            return list(scanner.replay(enhanced, history(observations), fixed(A), HALF.date,
                                       HALF.date, daily=daily_cache([A]), wait_seconds=wait))

        early = run(rows, 10)
        self.assertEqual(early[0], run([r for r in rows if r.available_at <= end], 10)[0])
        self.assertEqual(early[0]["timed_out"], [A])
        self.assertEqual(early[0]["late_arrivals"], {})
        waited = run(rows, 90)
        self.assertEqual(waited[0]["published_at"], (end + MINUTE).isoformat())
        self.assertEqual(waited[0]["late_arrivals"], {A: (end + MINUTE).isoformat()})
        self.assertEqual(waited[0]["results"], early[0]["results"])
        self.assertEqual(waited[0]["candidates"], [])
        self.assertEqual(waited[1]["delayed"], [])
        self.assertEqual(waited[1]["published_at"], waited[1]["end"])

    def test_new_members_use_cached_history_and_order_is_independent(self):
        sessions = market.xnys_sessions(date(2024, 1, 2), date(2024, 6, 3))
        last = list(sessions.values())[-1]
        members = universe.Membership({last.date: fixed(B, A).fixed})
        daily = daily_cache([A, B], sessions)
        names = (A, B, SYMBOL)

        def first_candidate(order):
            data = history(warm_minutes(sessions, order), names, sessions)
            for result in scanner.replay(enhanced, data, members, last.date, last.date, daily=daily):
                if result["candidates"]:
                    return result
            self.fail("完整预热后应有候选")

        report = first_candidate(names)
        self.assertEqual(report, first_candidate(names[::-1]))
        self.assertEqual(report["candidates"], [B, A])
        self.assertEqual([r["rank"] for r in report["results"] if r["candidate"]], [2, 1])
        self.assertGreaterEqual(report["end"], (last.open + 75 * MINUTE).isoformat())
        self.assertTrue(all(r["windows_ready"] for r in report["results"]))


class TestCommands(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.csv = self.directory / "daily.csv"
        self.members = self.directory / "members.json"
        self.members.write_text(json.dumps({str(HALF.date): [A]}), encoding="utf-8")
        self.table = pd.DataFrame([dict(Date=day, Close=10, Volume=AMOUNT / 10, Symbol=A)
                                   for day in SESSIONS if day < HALF.date])
        self.table.to_csv(self.csv, index=False)
        self.args = ["--trade-date", str(HALF.date), "--membership", str(self.members),
                     "--daily", str(self.csv)]

    @staticmethod
    def invoke(args):
        output = StringIO()
        with redirect_stdout(output):
            cli.main(args)
        return [json.loads(line) for line in output.getvalue().splitlines()]

    def test_universe_json_and_daily_csv(self):
        report, = self.invoke(["universe", *self.args])
        self.assertEqual(symbols(report), [A])
        self.assertEqual(report["selected"][0]["estimated_days"], 20)
        self.assertIn("membership_assumed_known_at_previous_close", report["warnings"])
        self.assertFalse(report["trading_writes_enabled"])

    def test_existing_classified_fixed_list(self):
        path = self.directory / "fixed.csv"
        path.write_text("symbol,asset,group\nAAA.US,stock,tech\nBBB.US,etf,tech\n",
                        encoding="utf-8")
        report, = self.invoke(["universe", "--daily", str(self.csv), "--membership",
                               str(path), "--trade-date", str(HALF.date)])
        self.assertEqual(symbols(report), [A])
        self.assertEqual(report["excluded"][0]["reason"], "not_us_common_stock")
        self.assertIn("fixed_list_survivorship_bias", report["warnings"])

    def test_entire_feed_missing_for_selected_symbols(self):
        bars = self.directory / "other.csv"
        frame(HALF).assign(Symbol=C).to_csv(bars, index=False)
        rows = self.invoke(["scan", *self.args, "--bars", str(bars), "--timestamp", "start"])
        self.assertEqual(len(rows), 14)
        self.assertTrue(all(r["timed_out"] == [A, "QQQ.US", SYMBOL] for r in rows))

    def test_next_day_uses_only_previous_session_close(self):
        path = self.directory / "day.csv"
        self.table.loc[self.table.Date == NORMAL.date, "Close"] = 1
        self.table.to_csv(path, index=False)
        reports = self.invoke(["universe", "--symbols", A, "--daily", str(path),
                               "--trade-date", str(NORMAL.date), "--end", str(HALF.date)])
        self.assertEqual([symbols(report) for report in reports], [[A], []])
        self.assertEqual(reports[1]["excluded"][0]["reason"], "below_min_price")

    def test_daily_directory_and_typed_members(self):
        path = self.directory / "members.csv"
        path.write_text("Date,Symbol,Security_Type,Available_at\n"
                        f"{HALF.date},{A},common_stock,{NORMAL.close.isoformat()}\n"
                        f"{HALF.date},{B},etf,{NORMAL.close.isoformat()}\n", encoding="utf-8")
        table = self.table.drop(columns=["Symbol", "Date"])
        table.index = pd.DatetimeIndex(self.table.Date, tz=market.NY, name="Datetime")
        table["Turnover"] = 2 * AMOUNT
        table.to_parquet(self.directory / "AAA.US-2024-05-01-2024-07-02.parquet")
        report, = self.invoke(["universe", "--daily", str(self.directory), "--membership",
                               str(path), "--trade-date", str(HALF.date)])
        self.assertEqual(symbols(report), [A])
        self.assertEqual(report["selected"][0]["average_turnover"], 2 * AMOUNT)
        self.assertEqual(report["excluded"][0]["reason"], "not_us_common_stock")

    def test_scan_with_shuffled_minutes_and_held_snapshot(self):
        bars = self.directory / "minutes.csv"
        table = pd.concat([frame(HALF), frame(HALF).assign(Symbol=A)])
        args = ["scan", *self.args, "--bars", str(bars), "--timestamp", "start",
                "--held-symbols", A, "--pending-symbols", B]
        table.to_csv(bars, index=False)
        reports = self.invoke(args)
        table.iloc[::-1].to_csv(bars, index=False)
        self.assertEqual(self.invoke(args), reports)
        self.assertEqual(len(reports), 14)
        self.assertEqual(reports[0]["monitor"], [A, B, "QQQ.US", SYMBOL])
        self.assertEqual(reports[0]["timed_out"], [B, "QQQ.US"])
        self.assertFalse(reports[0]["trading_writes_enabled"])

    def test_invalid_input_rejected(self):
        for args in (["scan", *self.args], ["universe", *self.args, "--symbols", B],
                     ["universe", "--daily", str(self.csv)], ["scan", "--symbol", A]):
            with self.subTest(args=args), redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                cli.main(args)
        for bad in (dict(Adjustment="adjusted"), dict(Available_at="2024-01-01T00:00:00Z")):
            self.table.assign(**bad).to_csv(self.csv, index=False)
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                cli.main(["universe", *self.args])
        self.members.write_text('{"2024-07-03":["AAA.US","aaa.us"]}', encoding="utf-8")
        with self.assertRaises(ValueError):
            universe.read_membership(self.members).visible(HALF.date, NORMAL.close)
