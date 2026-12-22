"""阶段 06。使用手算账目和确定性的工程行情，不访问任何券商。"""

from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from importlib import import_module
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from tests.test_asm_pro_us import PACKAGE
from tests.test_asm_pro_us_market import (
    FIRST, HALF, MINUTE, NORMAL, SYMBOL, actions, cli, enhanced, frame, market, minute,
)
from tests.test_asm_pro_us_universe import A, B, C, daily_cache, fixed, history, warm_minutes


ledger = import_module(f"{PACKAGE}.engine.ledger")
execution = import_module(f"{PACKAGE}.engine.execution")
bt = import_module(f"{PACKAGE}.engine.backtest")
api = import_module(f"{PACKAGE}.strategy.enhanced")
scanner = import_module(f"{PACKAGE}.strategy.scan")
ONE = enhanced.model_copy(update={"fee_bps": 1.0})
T = FIRST.open + 15 * MINUTE


def plan(symbol=A, entry=100, stop=98, target=104, at=T):
    return api.Candidate(symbol, at, api.Levels(entry, stop, target))


def candle(at, opening, low, high, close, volume=10000, symbol=A):
    return market.Bar(symbol, at, at + MINUTE, opening, high, low, close, volume,
                      available_at=at + MINUTE)


def row(score=70, other=50, trail=99, close=101):
    return {A: dict(score_long=score, score_short=other, trail_long=trail, close=close)}


class Case(unittest.TestCase):
    def setUp(self):
        self.book = ledger.Ledger(ONE)
        self.book.session(FIRST)
        self.sim = execution.Execution(self.book)

    def buy(self, quote=100):
        order = self.book.reserve(plan(), T, 100000)
        self.sim.open_minute(T, {A: quote})
        return order

    def close(self, bar):
        self.sim.close_minute(bar.end, {bar.symbol: bar})


class TestAllocation(Case):
    def test_frozen_cash_risk_zero_lot_and_gap(self):
        order = self.book.reserve(plan(), T, 100000)
        self.assertEqual(order.quantity, 148)
        self.assertAlmostEqual(order.cash, 14801.48)
        self.assertAlmostEqual(order.risk, 298.9304)
        self.assertEqual(self.book.cash, 100000)
        self.assertAlmostEqual(self.book.available, 85198.52)
        self.assertIsNone(self.book.reserve(plan(), T, 100000))
        self.assertIsNone(self.book.reserve(plan(B, target=102), T, 100000))
        self.assertIsNone(self.book.reserve(plan(C), T, 100))
        self.sim.open_minute(T, {A: 100.50})
        self.assertEqual(order.status, "cancelled")
        self.assertEqual((self.book.available, self.book.frozen), (100000, 0))
        self.assertFalse(self.book.positions)

    def test_gap_reduces_and_does_not_move_levels(self):
        order = self.buy(100.10)
        self.assertEqual(order.filled, 141)
        p = self.book.positions[A]
        self.assertEqual((p.stop, p.target), (98, 104))
        self.assertAlmostEqual(p.first, 102.20)
        self.assertAlmostEqual(self.book.available, 100000 - 141 * 100.10 * 1.0001)

    def test_four_slots_and_one_winner_regardless_of_order(self):
        for names in ((A, B), (B, A)):
            book = ledger.Ledger(ONE.fixed_baseline())
            for i in range(4):
                order = book.reserve(plan(f"S{i}.US"), T, 100000)
                book.update(ledger.Report(str(i), order.id, T, "fill", 1, 100))
            self.assertEqual(len(book.occupied), 4)
            rows = [dict(symbol=s, score_long=80 if s == B else 70, candidate=True,
                         rr_long=2, rvol=2) for s in names]
            accepted = [r["symbol"] for r in scanner.rank_candidates(rows)
                        if book.reserve(plan(r["symbol"]), T, 100000)]
            self.assertEqual(accepted, [B])
            self.assertEqual(book.log[-1]["reason"], "position_limit")
            self.assertEqual(len(book.occupied), 5)
            self.assertGreater(book.available, 0)

    def test_cannot_spend_other_frozen_cash_or_oversell(self):
        order = self.book.reserve(plan(), T, 100000)
        self.book.reserve(plan(B), T, 100000)
        before = self.book.snapshot()
        with self.assertRaises(ValueError):
            self.book.update(ledger.Report("x", order.id, T, "fill", 100, 900))
        self.assertEqual(before, self.book.snapshot())
        self.book.update(ledger.Report("y", order.id, T, "fill", 7, 100))
        with self.assertRaises(ValueError):
            self.book.exit(A, T, "invalid", 8)
        self.assertIs(self.book.working[A], order)

    def test_minimum_fee_cumulative_partial_and_rejection(self):
        book = ledger.Ledger(ONE, order_fee=lambda side, price, qty: 3 if side == "buy" else 5)
        order = book.reserve(plan(), T, 100000)
        self.assertEqual(order.quantity, 146)
        for i in range(2):
            book.update(ledger.Report(str(i), order.id, T, "fill", 50, 100))
        self.assertEqual(book.fees, 3)
        self.assertEqual(book.cash, 89997)
        self.assertEqual(book.available, 85397)
        book.update(ledger.Report("reject", order.id, T, "rejected"))
        self.assertEqual(book.frozen, 0)
        self.assertEqual(book.positions[A].shares, 100)
        sell = book.exit(A, T, "score")
        book.update(ledger.Report("sell", sell.id, T, "fill", 100, 101))
        self.assertEqual((book.cash, book.fees), (100092, 8))

    def test_duplicate_conflict_and_strategy_isolation(self):
        order = self.book.reserve(plan(), T, 100000)
        other = ledger.Ledger(ONE, strategy="different")
        other.reserve(plan(), T, 100000)
        report = ledger.Report("r", order.id, T, "fill", 70, 100)
        self.assertTrue(self.book.update(report))
        self.assertFalse(self.book.update(report))
        with self.assertRaises(ValueError):
            self.book.update(ledger.Report("r", order.id, T, "fill", 71, 100))
        with self.assertRaises(ValueError):
            other.update(report)
        self.assertFalse(other.positions)
        self.assertEqual(self.book.positions[A].shares, 70)
        self.book.cancel(order, T, "test")
        with self.assertRaises(ValueError):
            self.book.update(ledger.Report("late", order.id, T, "fill", 1, 100))
        self.assertFalse(self.book.update(report))

    def test_cost_increase_can_reject(self):
        cfg = enhanced.model_copy(update={"fee_bps": 5.0})
        candidate = plan(target=103.70)
        self.assertIsNotNone(self.book.reserve(candidate, T, 100000))
        self.assertIsNone(ledger.Ledger(cfg).reserve(candidate, T, 100000))


class TestFills(Case):
    def test_independent_journal_thirds_and_trailing(self):
        self.buy()
        book = self.book
        # 独立按现金流逐笔计算，期末净值用最后成交或可见收盘估值。
        cash, fees = 100000, 0

        def audit(count, price, balance, mark):
            nonlocal cash, fees
            commission = abs(count) * price / 10000
            fees += commission
            cash -= count * price + commission
            self.assertAlmostEqual(book.cash, cash)
            self.assertAlmostEqual(book.fees, fees)
            self.assertAlmostEqual(book.equity, cash + balance * mark)
            snapshot = book.snapshot()
            self.assertAlmostEqual(book.equity, 100000 + snapshot["realized_gross"]
                                   + snapshot["unrealized"] - fees)
            self.assertEqual(sum(p.shares for p in book.positions.values()), balance)
            self.assertEqual(book.frozen, 0)

        audit(148, 100, 148, 100)
        self.close(candle(T, 100, 99, 102, 101))
        audit(-49, 102, 99, 101)
        p = book.positions[A]
        self.assertEqual(p.stop, 98)
        self.sim.open_minute(T + MINUTE, {A: 101})
        self.assertEqual(p.stop, 100)
        self.close(candle(T + MINUTE, 101, 100.5, 104, 103))
        audit(-49, 104, 50, 103)
        self.sim.signal_close(T + 15 * MINUTE, row(trail=102, close=103), FIRST)
        self.assertEqual(p.stop, 102)
        self.sim.signal_close(T + 30 * MINUTE, row(trail=101, close=103), FIRST)
        self.assertEqual(p.stop, 102)
        self.sim.open_minute(T + 30 * MINUTE, {A: 101.5})
        audit(-50, 101.5, 0, 0)
        records = [r for r in book.log if r.get("fill_qty")]
        self.assertEqual([r["reason"] for r in records], ["entry", "tp1", "tp2", "stop"])
        self.assertEqual(len({r["entry_id"] for r in records}), 1)
        self.assertTrue(all(r["order_id"] in book.orders and r["signal_at"] == T.isoformat()
                            for r in records))

    def test_same_minute_stop_first(self):
        self.buy()
        self.close(candle(T, 100, 97, 103, 101))
        self.assertNotIn(A, self.book.positions)
        self.assertAlmostEqual(self.book.cash, 100000 - 148 * 2.0198)
        self.assertEqual(self.book.log[-1]["reason"], "stop")

    def test_one_minute_delay_and_no_backdated_protection(self):
        self.sim = execution.Execution(self.book, delay_minutes=1)
        order = self.buy()
        self.assertFalse(self.book.positions)
        self.close(candle(T, 100, 50, 150, 99))
        self.sim.open_minute(T + MINUTE, {A: 100.10})
        self.assertEqual(self.book.positions[A].shares, 141)
        self.assertEqual(order.status, "filled")
        self.assertEqual(self.book.log[-1]["at"], (T + MINUTE).isoformat())

    def test_partial_buy_protected_without_addition(self):
        self.sim = execution.Execution(self.book, participation=0.1)
        self.sim.volume[A] = 200
        order = self.buy()
        self.assertEqual(order.status, "partial")
        self.assertEqual(self.book.positions[A].shares, 20)
        self.assertEqual(len(self.book.occupied), 1)
        self.close(candle(T, 100, 97, 103, 98, 220))
        self.assertEqual(order.status, "cancelled")
        self.assertEqual(self.book.positions[A].shares, 18)
        self.assertEqual(self.book.working[A].remaining, 18)
        self.sim.open_minute(T + MINUTE, {A: 97})
        self.assertFalse(self.book.positions)
        self.assertEqual(self.book.frozen, 0)
        self.assertAlmostEqual(self.book.cash, 100000 - 2000.2 + (2 * 98 + 18 * 97) * 0.9999)

    def test_small_position_no_zero_orders(self):
        order = self.book.reserve(plan(), T, 100000)
        self.book.update(ledger.Report("part", order.id, T, "fill", 2, 100))
        self.book.cancel(order, T, "test")
        self.close(candle(T, 100, 99, 105, 104))
        self.assertEqual(len(self.book.orders), 1)
        self.assertEqual(self.book.positions[A].shares, 2)

    def test_trade_units_and_two_targets_in_one_minute(self):
        book = ledger.Ledger(ONE, lot=10)
        sim = execution.Execution(book)
        book.reserve(plan(), T, 100000)
        sim.open_minute(T, {A: 100})
        sim.close_minute(T + MINUTE, {A: candle(T, 100, 99, 104, 103)})
        self.assertEqual([o.filled for o in book.orders.values()], [140, 40, 40])
        self.assertEqual(book.positions[A].shares, 60)

    def test_frozen_quantity_cannot_recover_after_delay(self):
        self.sim = execution.Execution(self.book, delay_minutes=1)
        order = self.buy(100.1)
        self.assertEqual(order.quantity, 141)
        self.sim.open_minute(T + MINUTE, {A: 99.5})
        self.assertEqual(order.filled, 141)
        self.assertEqual(self.book.positions[A].average, 99.5)

    def test_slippage_trims_only_value_excess_after_fill(self):
        # 低风险距离使市值先约束股数，滑点后净 RR 降低但风险仍在预算内。
        self.sim = execution.Execution(self.book, slippage_bps=1)
        order = self.book.reserve(plan(stop=99, target=101.87), T, 100000)
        self.assertEqual(order.quantity, 150)
        self.sim.open_minute(T, {A: 100})
        self.assertEqual(self.book.positions[A].shares, 150)
        self.assertEqual(self.book.working[A].quantity, 1)
        self.assertEqual(self.book.working[A].reason, "slippage_trim")

    def test_earlier_extreme_cannot_execute_new_trail(self):
        self.buy()
        self.close(candle(T, 100, 99, 102, 101))
        self.sim.open_minute(T + MINUTE, {A: 101})
        at = T + 15 * MINUTE
        self.close(candle(at - MINUTE, 101, 100.5, 103, 102.5))
        self.sim.signal_close(at, row(trail=102, close=102.5), FIRST)
        self.assertEqual(self.book.positions[A].shares, 99)
        self.assertEqual(self.book.positions[A].stop, 102)
        self.sim.open_minute(at, {A: 101.5})
        self.assertEqual(self.book.log[-1]["price"], 101.5)
        self.assertFalse(self.book.positions)

    def test_score_exit_no_early_fill_and_overnight_halt(self):
        self.buy()
        self.sim.signal_close(FIRST.close, row(score=48, other=48), FIRST)
        self.assertIn(A, self.book.positions)
        self.book.session(NORMAL)
        self.sim.open_minute(NORMAL.open, {})
        self.assertIn(A, self.book.stale)
        self.assertIn(A, self.book.positions)
        self.assertIsNone(self.book.reserve(plan(B), NORMAL.open, self.book.equity))
        self.assertGreater(self.book.equity, self.book.cash)
        self.sim.open_minute(NORMAL.open + MINUTE, {A: 101})
        self.assertFalse(self.book.positions)
        self.assertEqual(self.book.log[-1]["reason"], "score")

    def test_reverse_exit_strict_and_gap_stop(self):
        self.buy()
        self.sim.signal_close(T + 15 * MINUTE, row(other=74), FIRST)
        self.assertFalse(self.book.working)
        self.sim.signal_close(FIRST.close, row(other=74.01), FIRST)
        self.assertEqual(self.book.working[A].reason, "opposing_score")
        self.book.session(NORMAL)
        self.sim.open_minute(NORMAL.open, {A: 93})
        self.assertEqual(self.book.log[-1]["price"], 93)
        self.assertEqual(self.book.log[-1]["reason"], "stop")
        self.assertAlmostEqual(self.book.cash, 100000 - 14801.48 + 148 * 93 * 0.9999)

    def test_slippage_trim_at_next_execution(self):
        self.sim = execution.Execution(self.book, slippage_bps=10)
        self.buy()
        self.assertEqual(self.book.positions[A].shares, 148)
        self.assertEqual(self.book.working[A].reason, "slippage_trim")
        self.assertEqual(self.book.working[A].quantity, 7)
        self.sim.open_minute(T + MINUTE, {A: 100})
        self.assertEqual(self.book.positions[A].shares, 141)
        self.assertAlmostEqual(self.book.log[-1]["price"], 99.9)


class TestRiskAndActions(Case):
    def test_exact_loss_threshold_sticky_then_reset(self):
        self.buy()
        buy = self.book.reserve(plan(B), T, self.book.equity)
        self.book.mark(T, {A: (98500 - self.book.cash) / 148})
        self.assertAlmostEqual(self.book.equity, 98500)
        self.assertTrue(self.book.locked)
        self.assertEqual(buy.status, "cancelled")
        self.assertEqual(self.book.frozen, 0)
        self.book.mark(T + MINUTE, {A: (99000 - self.book.cash) / 148})
        self.assertTrue(self.book.locked)
        self.assertAlmostEqual(self.book.equity, 99000)
        self.assertIsNone(self.book.reserve(plan(C), T + MINUTE, 99000))
        self.assertEqual(self.book.positions[A].shares, 148)
        self.book.session(NORMAL)
        self.assertAlmostEqual(self.book.reference, 99000)
        self.assertFalse(self.book.locked)
        self.sim.open_minute(NORMAL.open, {A: 84})
        self.assertFalse(self.book.positions)

    def test_overnight_gap_locks_before_new_risk(self):
        self.buy()
        self.book.session(NORMAL)
        self.sim.open_minute(NORMAL.open, {A: 85})
        self.assertTrue(self.book.locked)
        self.assertFalse(self.book.positions)
        self.assertLess(self.book.cash, 98500)

    def test_fees_trigger_lock_and_do_not_cancel_exit(self):
        self.buy()
        book = self.book
        book.mark(T, {A: (98500.50 - book.cash) / 148})
        self.assertFalse(book.locked)
        book.exit(A, T, "score")
        self.sim.open_minute(T + MINUTE, {A: book.positions[A].mark})
        self.assertTrue(book.locked)
        self.assertFalse(book.positions)
        self.assertLess(book.equity, 98500)

    def test_expire_and_timeout_during_outage(self):
        self.sim = execution.Execution(self.book, timeout_minutes=1)
        buy = self.book.reserve(plan(), T, 100000)
        self.sim.open_minute(T, {})
        self.assertEqual(buy.status, "working")
        self.sim.open_minute(T + MINUTE, {})
        self.assertEqual(buy.status, "timeout")
        other = self.book.reserve(plan(B), T + MINUTE, 100000)
        self.sim.signal_close(FIRST.close, {}, FIRST)
        self.assertEqual(other.status, "expired")
        self.assertEqual(self.book.frozen, 0)
        self.assertFalse(self.book.positions)

    def test_half_day_day_only_exit_during_signal_outage(self):
        cfg = ONE.model_copy(update={"allow_overnight": False})
        book = ledger.Ledger(cfg)
        book.session(HALF)
        sim = execution.Execution(book)
        at = HALF.open + 15 * MINUTE
        book.reserve(plan(at=at), at, 100000)
        sim.open_minute(at, {A: 100})
        cutoff = HALF.close - 15 * MINUTE
        sim.signal_close(cutoff, {}, HALF)
        self.assertEqual(book.working[A].reason, "session_exit")
        sim.open_minute(cutoff, {A: 101})
        self.assertFalse(book.positions)

    def test_split_dividend_pending_exit_and_independent_equity(self):
        self.buy()
        book = self.book
        book.exit(A, FIRST.close, "score")
        event = actions.ActionEvent(NORMAL.open, actions.CorporateAction(
            A, NORMAL.date, split_ratio=2, cash_dividend=0.5, pay_date=HALF.date,
        ))
        book.session(NORMAL, [event])
        book.apply_action(event)
        self.assertAlmostEqual(book.cash, 85198.52)
        self.assertEqual(book.receivable, 148)
        p = book.positions[A]
        self.assertEqual((p.shares, p.average, p.stop, p.target), (296, 50, 48.5, 51.5))
        self.assertEqual(p.first, 50.5)
        self.assertEqual(book.dividends, 148)
        self.assertEqual(book.working[A].remaining, 296)
        self.assertAlmostEqual(book.equity, 85198.52 + 296 * 49.5 + 148)
        self.sim.open_minute(NORMAL.open, {A: 50})
        self.assertFalse(book.positions)
        self.assertAlmostEqual(book.cash, 85198.52 + 14800 - 1.48)
        self.assertAlmostEqual(book.equity, 99997.04 + 148)
        self.assertAlmostEqual(book.fees, 2.96)
        book.session(HALF)
        self.assertEqual(book.receivable, 0)
        self.assertAlmostEqual(book.cash, 100145.04)
        self.assertAlmostEqual(book.equity, 100000 + book.realized + book.dividends - book.fees)
        self.assertEqual(book.cash, book.equity)
        self.assertEqual(sum(e["kind"] == "payment" for e in book.log), 1)

    def test_partial_weighted_cost_and_frozen_targets(self):
        order = self.book.reserve(plan(), T, 100000)
        self.book.update(ledger.Report("a", order.id, T, "fill", 50, 100))
        self.book.update(ledger.Report("b", order.id, T + MINUTE, "fill", 50, 100.10))
        self.book.cancel(order, T + MINUTE, "rest")
        p = self.book.positions[A]
        self.assertEqual(p.original, 100)
        self.assertAlmostEqual(p.average, 100.05)
        self.assertAlmostEqual(p.first, 102.10)
        self.assertEqual(p.target, 104)
        self.assertAlmostEqual(self.book.cash, 100000 - 10005 * 1.0001)

    def test_stale_then_recovery_and_protection(self):
        self.buy()
        before = self.book.equity
        self.sim.close_minute(T + MINUTE, {})
        self.assertEqual(self.book.equity, before)
        self.assertIn(A, self.book.stale)
        self.assertEqual(self.book.log[-1]["kind"], "stale_mark")
        self.sim.open_minute(T + MINUTE, {A: 97})
        self.assertFalse(self.book.stale)
        self.assertFalse(self.book.positions)

    def test_same_bar_sell_cannot_reenter(self):
        sim = bt.Simulation(ONE)
        sim.sessions = {FIRST.date: FIRST}
        sim.execution.sold.add(A)
        data = history()
        engine = api.Enhanced(ONE, data)
        engine.gates[A].candidate = plan()
        report = dict(candidates=[A], sold=[], blocked="", equity=100000)
        sim.release(T, T, report, engine)
        self.assertEqual(sim.book.log[-1]["reason"], "sold_same_bar")
        self.assertIsNone(engine.gates[A].signals.last_signal)


class TestBacktest(unittest.TestCase):
    def test_halt_has_no_execution_quote_and_no_synthetic_liquidation(self):
        sim = bt.Simulation(ONE)
        halted = market.Observation(A, T + MINUTE, T + 2 * MINUTE, None, "halted")
        quotes = bt.OpeningQuotes([minute(T, symbol=A), halted])
        sim.book.session(FIRST)
        sim.book.reserve(plan(), T, 100000)
        sim.execution.open_minute(T, quotes.at(T))
        sim.book.exit(A, T + MINUTE, "score")
        sim.execution.open_minute(T + MINUTE, quotes.at(T + MINUTE))
        sim.execution.close_minute(T + 2 * MINUTE, {})
        result = sim.result()
        self.assertEqual(result["final"]["stale"], [A])
        self.assertEqual(result["holdings"][A]["shares"], 148)
        self.assertEqual(result["outstanding"][0]["reason"], "score")
        self.assertAlmostEqual(result["final"]["equity"], 99998.52)

    def test_short_signal_is_audit_only(self):
        sim = bt.Simulation(ONE)
        sim.current = FIRST
        report = dict(end=T.isoformat(), date=FIRST.date.isoformat(), candidates=[], delayed=[],
                      warnings=[], cutoff="", selected=[], excluded=[],
                      results=[dict(symbol=A, candidate=False, signal_long=False)])
        sim.capture(T, report, {A: dict(signal_short=True, signal_long=False)})
        self.assertTrue(sim.signals[0]["signal_short"])
        self.assertFalse(sim.book.orders)

    def test_quote_projection_cannot_see_minute_end_fields_or_late_open(self):
        first = minute(T, price=100, symbol=A)
        changed = market.Observation(A, T, T + MINUTE, candle(T, 100, 1, 999, 900, 0))
        for item in (first, changed):
            quotes = bt.OpeningQuotes([item, minute(T, symbol=B, delay=1)])
            self.assertEqual(quotes.at(T), {A: 100})
            self.assertEqual(quotes.at(T + MINUTE), {})

    def test_cli_output_and_reject_account_inputs(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "minutes.csv"
            frame(HALF).to_csv(path, index=False)
            output = Path(folder) / "report.json"
            args = ["backtest", "--trade-date", str(HALF.date), "--bars", str(path),
                    "--timestamp", "start", "--symbols", A, "--delay-minutes", "1",
                    "--minimum-fee", "2", "--output", str(output)]
            with redirect_stdout(StringIO()):
                cli.main(args)
            result = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(result["counts"]["batches"], 14)
            self.assertFalse(result["trading_writes_enabled"])
            self.assertEqual(result["final"]["equity"], 100000)
            self.assertEqual(result["delay_minutes"], 1)
            self.assertTrue(result["order_fee_model"])
            for command in (args, args[:-2] + ["--held-symbols", A],
                            args[:-2] + ["--participation", "2"]):
                with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                    cli.main(command)

    def test_full_warmup_rank_fill_exit_and_reconcile(self):
        sessions = market.xnys_sessions(date(2024, 1, 2), date(2024, 6, 3))
        last = list(sessions.values())[-1]
        names = (A, B, SYMBOL)
        # 复用阶段 05 的完整预热行情，保留两股同批上穿和真实时间网格。
        data = history(warm_minutes(sessions, names), names, sessions)
        result = bt.backtest(ONE, data, fixed(A, B), last.date, last.date,
                             daily=daily_cache([A, B], sessions))
        self.assertEqual(result["counts"]["batches"], 26)
        events = result["events"]
        intents = [r for r in events if r["kind"] == "intent"]
        self.assertEqual([r["symbol"] for r in intents[:2]], [B, A])
        self.assertEqual(intents[0]["equity"], intents[1]["equity"])
        self.assertEqual(intents[0]["signal_at"], intents[1]["signal_at"])
        fills = [r for r in events if r.get("fill_qty")]
        self.assertTrue(any(r["side"] == "sell" for r in fills))
        cash = 100000.0
        shares = {A: 0, B: 0}
        fees = 0
        for r in fills:
            symbol = r["symbol"]
            quantity = r["fill_qty"] * (1 if r["side"] == "buy" else -1)
            cost = quantity * r["price"]
            shares[symbol] += quantity
            fees += abs(cost) / 10000
            cash -= cost + abs(cost) / 10000
            self.assertGreaterEqual(shares[symbol], 0)
            self.assertGreaterEqual(r["at"], r["signal_at"])
            self.assertAlmostEqual(cash, r["account"]["cash"])
            self.assertAlmostEqual(fees, r["account"]["fees"])
            self.assertEqual(r["account"]["positions"].get(symbol, 0), shares[symbol])
        self.assertAlmostEqual(cash, result["final"]["cash"])
        self.assertAlmostEqual(fees, result["final"]["fees"])
        self.assertEqual(result["final"]["frozen"], 0)
        self.assertFalse(result["outstanding"])
