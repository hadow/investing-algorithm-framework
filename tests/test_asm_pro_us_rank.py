"""日内排名的因果时序、原排序和共享名额回归。"""

from dataclasses import replace
from importlib import import_module
import unittest

from tests.test_asm_pro_us import PACKAGE
from tests.test_asm_pro_us_entry_timing import A, FIRST, MINUTE, T, prefix, profile, signal


rank = import_module(f"{PACKAGE}.strategy.intraday_rank")
study = import_module(f"{PACKAGE}.studies.ranking.rank_study")


def bars(symbol=A, opening=100):
    return {FIRST.open + i * MINUTE: {symbol: prefix(
        FIRST.open + (i - 1) * MINUTE, minutes=1, price=opening, symbol=symbol)}
        for i in range(1, 16)}


def features(value):
    return dict(vwap_excess=-value, open_excess=-value, volume_change=value,
                spread_change=value, breakout=value)


class IntradayRankTest(unittest.TestCase):
    def test_tied_percentiles_missing_neutral_and_stable(self):
        self.assertEqual(rank.percentile([1, 2, 2, None], True), [0, .75, .75, .5])
        self.assertEqual(rank.percentile([1, 2, 2, None], False), [1, .25, .25, .5])
        self.assertEqual(rank.percentile([None, 9], False), [.5, .5])
        factors = {"a": features(0), "b": features(1)}
        for mode in ("price", "trend"):
            self.assertEqual(rank.reorder(["a", "b"], factors, mode), ["a", "b"])
        self.assertEqual(rank.reorder(["a", "b"], factors, "combined"), ["b", "a"])
        with self.assertRaises(ValueError):
            rank.reorder(["a", "a"], factors, "combined")

    def test_turnover_and_volume_weighted_proxy(self):
        data = bars()
        data[T][A] = replace(data[T][A], volume=1000, turnover=100080)
        result = rank.intraday(FIRST, T, A, data, {}, T, 1)
        self.assertAlmostEqual(result["vwap"], 100.01)
        self.assertTrue(result["proxy"])
        for rows in data.values():
            rows[A] = replace(rows[A], turnover=rows[A].volume * 100.02)
        result = rank.intraday(FIRST, T, A, data, {}, T, 1)
        self.assertAlmostEqual(result["vwap"], 100.02)
        self.assertFalse(result["proxy"])

    def test_revisions_future_and_missing_open(self):
        data = bars()
        first = FIRST.open + MINUTE
        changes = {(first, A): T + MINUTE}
        result = rank.intraday(FIRST, T, A, data, changes, T, 1)
        data[T + MINUTE] = {A: prefix(T, price=999, minutes=1)}
        self.assertEqual(rank.intraday(FIRST, T, A, data, changes, T, 1), result)
        changes[first, A] = T
        missing = rank.intraday(FIRST, T, A, data, changes, T, 1)
        for key in ("high", "opening", "vwap"):
            self.assertIsNone(missing[key])
        data[T][A] = replace(data[T][A], available_at=T + MINUTE)
        late = rank.intraday(FIRST, T, A, data, {}, T, 1)
        self.assertIsNone(late["vwap"])
        self.assertIsNone(late["high"])
        self.assertEqual(late["opening"], 100)

    def test_closed_opening_range_and_previous_formal_only(self):
        engine = rank.Ranking("combined")
        data = bars()
        engine.prepare(FIRST, T, {A: signal()}, data, 1)
        self.assertIsNone(engine.batches[0]["factors"][A]["breakout"])
        at = T + 15 * MINUTE
        row = dict(signal(at), close=101, spread=19, score_long=69, rvol=1.7)
        engine.prepare(FIRST, at, {A: row}, data, 1)
        values = engine.batches[-1]["factors"][A]
        self.assertEqual(values["breakout"], 1)
        self.assertEqual(values["spread_change"], 2)
        self.assertAlmostEqual(values["volume_change"], .5)
        self.assertIsNone(values["vwap"])
        at += 30 * MINUTE
        engine.prepare(FIRST, at, {A: signal(at)}, data, 1)
        for key in rank.TREND:
            self.assertIsNone(engine.batches[-1]["factors"][A][key])
        with self.assertRaises(ValueError):
            engine.prepare(FIRST, at, {A: signal(at)}, data, 1)

    def test_falling_prices_do_not_receive_extra_credit(self):
        values = rank.features(signal(), {}, dict(high=110, opening=109, vwap=101))
        self.assertEqual((values["vwap_excess"], values["open_excess"]), (0, 0))

    def test_one_free_slot_swaps_only_eligible_candidates(self):
        # 四个已有计划占名额，余下两只里原分差第一与日内排名第一不同。
        for mode, expected in (("close", A), ("combined", "BBB.US")):
            with self.subTest(mode=mode):
                arm = study.RankedArm(profile.fixed_baseline(), 0, mode)
                arm.book.session(FIRST)
                prior = {s: dict(signal(), symbol=s, spread=14, rvol=1, candidate=False)
                         for s in (A, "BBB.US")}
                prior[A].update(spread=22, rvol=3)
                for i in range(4):
                    s = f"H{i}.US"
                    prior[s] = dict(signal(), symbol=s)
                at = T + 15 * MINUTE
                data = bars(A, 99)
                for end, group in bars("BBB.US", 100).items():
                    data[end].update(group)
                for i in range(1, 16):
                    data[T + i * MINUTE] = {s: prefix(T + (i - 1) * MINUTE, minutes=1, symbol=s)
                                            for s in (A, "BBB.US")}
                arm.inputs = {T: T, at: at}, data, {}
                arm.decide(FIRST, T, T, prior)
                for s in list(arm.pending):
                    arm.observe(T, 0, s, T + MINUTE, 100)
                self.assertEqual(len(arm.book.positions), 4)
                rows = {"BBB.US": dict(signal(at), symbol="BBB.US", rvol=2),
                        A: dict(signal(at), spread=18, score_long=68),
                        "H0.US": dict(signal(at), symbol="H0.US", spread=28)}
                arm.decide(FIRST, at, at, rows)
                self.assertEqual(set(arm.pending), {expected})
                batch = study.audit(arm)["batches"][-1]
                self.assertEqual(batch["eligible"], [A, "BBB.US"])
                self.assertTrue(batch["contested"])
                self.assertTrue(all(r["candidate"] for r in rows.values()))
                self.assertEqual(len(arm.book.occupied), 5)
                arm.observe(at, 0, expected, at + MINUTE, 103)
                self.assertEqual(len(arm.book.positions), 4)
                self.assertFalse(arm.book.working)

    def test_missing_horizon_keeps_quote_without_creating_future_return(self):
        arm = study.RankedArm(profile, 0, "combined")
        arm.book.session(FIRST)
        arm.inputs = {T: T}, bars(), {}
        arm.decide(FIRST, T, T, {A: signal()})
        arm.observe(T, 0, A, T + MINUTE, 100)
        batch = arm.rank.batches[0]
        result = study.diagnostic(arm, {}, "depth", batch, A)
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["opening_bps"], 0)
        self.assertNotIn("net_bps", result)
        arm.observations.clear()
        result = study.diagnostic(arm, bars(), "depth", batch, A)
        self.assertEqual(result["status"], "missing_quote")
        self.assertNotIn("price", result)

    def test_changed_order_is_not_necessarily_changed_allocation(self):
        arms = {}
        for mode in ("close", "combined"):
            arm = study.RankedArm(profile, 0, mode)
            arms[mode] = arm
            arm.book.session(FIRST)
            data = bars(A, 98)
            for end, group in bars("BBB.US", 100).items():
                data[end].update(group)
            other = "CCC.US"
            for end, group in bars(other, 99).items():
                data[end].update(group)
            arm.inputs = {T: T}, data, {}
            rows = {s: dict(signal(), symbol=s) for s in (A, "BBB.US", other)}
            arm.decide(FIRST, T, T, rows)
            self.assertEqual(set(arm.pending), set(rows))
        group = {m: dict(audit=study.audit(a)) for m, a in arms.items()}
        study.differences(group)
        self.assertEqual(group["combined"]["audit"]["eligible_changed"], 1)
        self.assertEqual(group["combined"]["audit"]["reserved_changed"], 0)
        self.assertEqual(group["combined"]["audit"]["contested"], 0)

    def test_default_order_and_invalid_candidate_time(self):
        engine = rank.Ranking("close")
        rows = {"BBB.US": dict(signal(), symbol="BBB.US"), A: signal()}
        rerank = engine.prepare(FIRST, T, rows, {}, 1)
        ordered = rank.rank_candidates(rows.values(), by_spread=True)
        self.assertEqual(rerank(ordered), ordered)
        self.assertEqual(engine.batches[0]["raw"], [A, "BBB.US"])
        with self.assertRaises(ValueError):
            engine.prepare(FIRST, T + 15 * MINUTE, rows, {}, 1)
