"""美股双指数暂停。真实事件时钟配合离线行情，禁止向券商发单。"""

from dataclasses import replace
from datetime import timedelta
from importlib import import_module

import pytest

from tests.test_asm_pro_us import PACKAGE, ENHANCED, config
from tests.test_asm_pro_us_backtest import A, FIRST, MINUTE, T, api, execution, plan
from tests.test_asm_pro_us_broker import live, delayed
from tests.test_asm_pro_us_market import SYMBOL, minute
from tests.test_asm_pro_us_staged import EntryCase
from tests.test_asm_pro_us_universe import history


market_filter = import_module(f"{PACKAGE}.strategy.market_filter")
recovery = import_module(f"{PACKAGE}.broker.recovery")
profile = config.load_config(ENHANCED)
QQQ = profile.universe.comparison
STEP = 15 * MINUTE
NAMES = (A, SYMBOL, QQQ)


def engine():
    return api.Enhanced(profile, history(names=NAMES, sessions={FIRST.date: FIRST}))


def candles(symbols=NAMES):
    # 第一根双跌，第二根反弹，第三根急跌。改变本根不应反向影响当前判断。
    for i in range(45):
        price = (100, 96, 99)[i // 15] if i % 15 == 0 else (96, 99, 85)[i // 15]
        for symbol in symbols:
            yield minute(FIRST.open + i * MINUTE, price if symbol != A else 100, symbol)


def test_broker_and_offline_replay_use_previous_closed_interval():
    offline = engine()
    observed = []
    for batch in offline.stream.batches(candles()):
        rows = offline.evaluate_batch(batch, eligible=(A,))
        if A in rows:
            observed.append(rows[A]["dual_index"])
    assert [v["paused"] for v in observed] == [False, True, False]
    assert observed[0]["reason"] == "first_batch"
    assert observed[1]["previous_end"] == T
    assert observed[1]["indices"][QQQ]["previous_close"] == 96
    assert observed[2]["indices"][SYMBOL]["previous_close"] == 99
    pool = live.Pool(FIRST.date, FIRST.open, (live.Selection(A, 100, 1e9, 0, ""),), (), ())
    signals = live.Signals(engine(), pool, FIRST)
    assert set(signals.monitor) == set(NAMES)
    assert signals.pool.symbols == (A,)
    rows = list(candles())
    for i in range(3):
        at = T + i * STEP
        (_, report, values), = signals.advance(rows[i * 45:(i + 1) * 45], at)
        assert values[A]["dual_index"] == observed[i]
        assert report["dual_index"]["paused"] == (i == 1)
        assert ("dual_index_pause" in values[A]["rejected"]) == (i == 1)
        assert not set(report["candidates"]).intersection((SYMBOL, QQQ))


def test_conflict_discards_prior_window_without_rewriting_published_evidence():
    stream = engine().stream
    list(stream.batches(list(candles())[:45]))
    end = T + STEP
    before = market_filter.dual_index_state(profile, stream, FIRST, end, end)
    assert before["paused"]
    conflict = delayed(minute(T - MINUTE, 94, QQQ), 30)
    stream.advance(conflict.available_at, [conflict])
    after = market_filter.dual_index_state(profile, stream, FIRST, end, end)
    assert not after["ready"] and not after["paused"]
    assert after["indices"][QQQ] is None
    assert before["indices"][QQQ]["previous_close"] == 96


def test_late_data_and_equality_do_not_trigger_pause():
    stream = engine().stream
    list(stream.batches(list(candles())[:45]))
    end = T + STEP
    bars = stream.closed[QQQ][15]
    original = bars[T]
    bars[T] = replace(original, close=original.open)
    assert not market_filter.dual_index_state(profile, stream, FIRST, end, end)["paused"]
    bars[T] = replace(original, available_at=end + timedelta(seconds=10))
    assert not market_filter.dual_index_state(profile, stream, FIRST, end, end)["ready"]
    delayed_state = market_filter.dual_index_state(profile, stream, FIRST, end, bars[T].available_at)
    assert delayed_state["paused"]


class TestPauseGate(EntryCase):
    profile = profile

    def test_pause_blocks_plan_without_consuming_cooldown_and_does_not_affect_exit(self):
        pause = dict(paused=True)
        blocked = self.step(1, 60, dual_index=pause)
        assert blocked["signal_long"] and blocked["rejected"] == ["dual_index_pause"]
        assert self.gate.candidate is None and blocked["plan"] is None
        assert self.step(2, 46.01, dual_index=dict(paused=False))["candidate"]
        exit_row = self.step(3, 25, dual_index=pause, held=True)
        assert execution.score_exit(profile, exit_row) == "spread_exit"

    def test_disabled_gate_ignores_external_environment(self):
        gate = api.EntryGate(profile.model_copy(update={"dual_index_pause": False}), api.Switches())
        assert self.step(1, 60, gate=gate, dual_index=dict(paused=True))["candidate"]

    def test_does_not_block_short_when_explicitly_enabled(self):
        gate = api.EntryGate(profile.model_copy(update={"allow_short": True}), api.Switches())
        row = self.step(1, 13, gate=gate, dual_index=dict(paused=True), rr_short=1.5,
                        net_short={"reason": ""}, target_short=96)
        assert row["candidate"] and gate.candidate.levels.direction == -1


def test_config_and_previous_account_binding(tmp_path):
    assert profile.dual_index_pause and not profile.allow_short and not profile.spy_trend_filter
    assert profile.spread.entry_above == 12 and profile.min_rr == 1.3
    for bad in (1, "true", None):
        with pytest.raises(ValueError):
            config.Config.model_validate(profile.model_dump() | {"dual_index_pause": bad})
    old = profile.model_dump(exclude={"dual_index_pause"})
    old["min_rr"] = 1.3
    old["spread"].update(entry_above=12, ranking="combined", overnight_limits=None)
    prior = config.Config.model_validate(old).legacy_universe()
    assert market_filter.index_symbols(prior) == (SYMBOL,)
    assert prior.config_hash().startswith("e4432f2c")
    previous = recovery.BrokerBook(prior, tmp_path, FIRST)
    previous.save()
    saved = previous.path.read_bytes()
    with pytest.raises(recovery.RecoveryError):
        recovery.BrokerBook(profile, tmp_path, FIRST)
    assert recovery.historical_book(profile, tmp_path, FIRST).binding == previous.binding
    assert previous.path.read_bytes() == saved


def test_new_rr_rechecked_at_fill():
    book = import_module(f"{PACKAGE}.engine.ledger").Ledger(profile)
    book.session(FIRST)
    order = book.reserve(plan(), T, book.equity)
    # 报价抬高后净 RR 降至 1.3 以下，不能沿用信号时的净空间。
    execution.Execution(book).open_minute(T + MINUTE, {A: 100.6})
    assert order.status == "cancelled" and not book.positions
