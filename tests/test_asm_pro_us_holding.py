"""美股持仓管理研究。仅使用合成行情，覆盖时间边界、硬保护和独立账户。"""

from datetime import timedelta
from importlib import import_module
import json

import pytest

from tests.test_asm_pro_us import PACKAGE
from tests.test_asm_pro_us_backtest import HALF, NORMAL, api, execution, ledger, plan
from tests.test_asm_pro_us_broker import live
from tests.test_asm_pro_us_directions import (
    A, FIRST, MINUTE, T, archive, base, batch, candle, inputs, sample,
)
from tests.test_asm_pro_us_market import minute
from tests.test_asm_pro_us_universe import history


study = import_module(f"{PACKAGE}.studies.spread.holding")
data = import_module(f"{PACKAGE}.studies.spread.holding_data")
metrics = import_module(f"{PACKAGE}.studies.spread.holding_metrics")
recovery = import_module(f"{PACKAGE}.broker.recovery")


def arm_with_position(mode):
    arm = study.HoldingArm(base, 0, {}, mode)
    arm.book.session(FIRST)
    arm.book.reserve(plan(target=106), T, 100000)
    arm.execution.open_minute(T, {A: 100})
    arm.execution.open_minute(T + MINUTE, {A: 102})
    arm.book.session(NORMAL)
    return arm


def test_opening_grace_only_suppresses_new_trail_not_existing_protection():
    arm = arm_with_position("grace")
    p = arm.book.positions[A]
    p.stop = 101
    end = NORMAL.open + 15 * MINUTE
    row = dict(sample(A, "long", end), trail_long=103, close=104, candidate=False)
    arm.states[end] = dict(ready=False)
    arm.inputs = {end: end}, {}, {}
    arm.decide(NORMAL, end, end, {A: row})
    assert p.stop == 101 and row["trail_long"] == 103
    assert study.protection("grace", p, A, NORMAL, end + 15 * MINUTE, row, None) is row
    assert study.protection("grace", p, A, FIRST, T, row, None) is row
    arm.execution.close_minute(end + MINUTE, {A: candle(end, 99, 98, 102, 101)})
    assert A not in arm.book.positions
    assert arm.book.log[-1]["price"] == 99


def test_spread_exit_overrides_grace():
    arm = arm_with_position("grace")
    end = NORMAL.open + 15 * MINUTE
    arm.inputs = {end: end}, {}, {}
    arm.states[end] = dict(ready=False)
    row = dict(sample(A, "short", end), trail_long=109, close=104, candidate=False)
    arm.decide(NORMAL, end, end, {A: row})
    assert arm.book.working[A].reason == "spread_exit"


def test_hourly_trail_requires_complete_visible_unrevised_hour():
    end = NORMAL.open + 60 * MINUTE
    bars = {end - i * MINUTE: {A: candle(end - (i + 1) * MINUTE, 103, 102, 105, 104)}
            for i in range(60)}
    cutoff = end + timedelta(seconds=5)
    inputs = {end: cutoff}, bars, {}
    p = arm_with_position("hourly").book.positions[A]
    row = dict(trail_long=103, close=104)
    assert study.protection("hourly", p, A, NORMAL, end, row, inputs)["hourly_support"] == 102
    assert study.protection("runner", p, A, NORMAL, end, row, inputs) is row
    p.tp2_sold = p.original // 3
    assert study.protection("runner", p, A, NORMAL, end, row, inputs)["hourly_support"] == 102
    assert study.hourly_support(NORMAL, end - 15 * MINUTE, A, inputs) is None
    key = (end - MINUTE, A)
    inputs[2][key] = cutoff + MINUTE
    assert study.hourly_support(NORMAL, end, A, inputs) == 102
    inputs[2][key] = cutoff
    assert study.hourly_support(NORMAL, end, A, inputs) is None
    inputs[2].clear()
    del bars[end]
    assert study.hourly_support(NORMAL, end, A, inputs) is None


@pytest.mark.parametrize("session", [NORMAL, HALF])
def test_flat_uses_session_exit_and_requires_later_fill(session):
    arm = study.HoldingArm(base, 0, {}, "flat")
    arm.book.session(session)
    opened = session.open + 15 * MINUTE
    arm.book.reserve(plan(at=opened), opened, 100000)
    arm.execution.open_minute(opened, {A: 100})
    end = session.close - 15 * MINUTE
    arm.inputs = {end: end}, {}, {}
    arm.decide(session, end, end, {})
    assert arm.book.working[A].reason == "session_exit"
    assert A in arm.book.positions and base.allow_overnight and base.overnight_limits
    arm.minute(end + MINUTE, end + MINUTE, {A: candle(end, 100, 99, 100, 99)})
    assert A not in arm.book.positions


def test_runner_target_uses_actual_fill_not_signal_and_preserves_original_entry_review():
    for mode in study.MODES:
        arm = study.HoldingArm(base, 0, {T: dict(ready=False)}, mode)
        arm.book.session(FIRST)
        arm.inputs = {T: T}, {}, {}
        arm.minute(T, T, {})
        arm.decide(FIRST, T, T, {A: dict(sample(A, "long"), target_long=106)})
        arm.observe(T, 0, A, T + MINUTE, 100.25)
        p = arm.book.positions[A]
        assert p.target == (104.75 if mode == "runner" else 106)
        assert p.first == 102.5 and p.stop == 98


def test_published_indices_reject_future_and_wrong_interval():
    end = T + 15 * MINUTE
    b = batch(end)
    item = dict(available_at=T.isoformat(), day_open=101, previous_open=100, previous_close=99)
    state = dict(previous_end=T.isoformat(), ready=True, paused=True,
                 indices={"SPY.US": item, "QQQ.US": item})
    report = dict(b, dual_index=state, paper_cutoff=b["cutoff"])
    assert data.published_state(FIRST, b, report)["joint"]
    item["available_at"] = (end + MINUTE).isoformat()
    with pytest.raises(ValueError, match="不可见"):
        data.published_state(FIRST, b, report)
    state["previous_end"] = end.isoformat()
    with pytest.raises(ValueError, match="不一致"):
        data.published_state(FIRST, b, report)


def test_post_sale_diagnostics_do_not_fill_unknown_prices():
    event = dict(symbol=A, at=(T + timedelta(seconds=5)).isoformat(), price=100, fill_qty=3, reason="stop")
    bars = {T + 31 * MINUTE: {A: candle(T + 30 * MINUTE, 100, 99, 102, 101)}}
    row, = study.after_sales(FIRST, [event], bars)
    assert row["m30"] == 3 and row["m60"] is None and row["late"] is None


def test_assessment_requires_full_segment_and_stress_and_latest_day():
    def result(net):
        return dict(net=net, max_drawdown=.01, daily=[
            dict(day=i, equity=net, cumulative_drawdown=.01, net=net, stale=[], gap_missing=0)
            for i in range(3)])
    group = {str(slip): {m: result(int(m == "hourly")) for m in study.MODES} for slip in study.SLIPPAGE}
    report = dict(segments=[group], coverage=[dict(day=i, full=True) for i in range(3)])
    assert study.assess(report) == ["hourly"]
    group["10"]["hourly"]["daily"][-1]["net"] = -1
    assert not study.assess(report)
    group["10"]["hourly"]["daily"][-1]["net"] = 1
    report["coverage"][-1]["full"] = False
    assert not study.assess(report)


def test_late_decision_excluded_at_exact_expiry_without_changing_expected_coverage():
    first, late = batch(T), batch(T + 15 * MINUTE)
    late["published_at"] = (T + 16 * MINUTE).isoformat()
    archive = dict(expected=2, batches=[first, late])
    assert data.exclude_expired(archive) == [late["end"]]
    assert archive == dict(expected=2, batches=[first])
    assert not data.published_state(FIRST, first, dict(
        first, paper_cutoff=first["cutoff"], candidates=[]))["ready"]
    with pytest.raises(ValueError, match="指数状态"):
        data.published_state(FIRST, first, dict(first, paper_cutoff=first["cutoff"], candidates=[A]))


def test_hourly_protection_ratchets_and_preserves_breakeven_and_previous_stop():
    arm = arm_with_position("hourly")
    p = arm.book.positions[A]
    end = NORMAL.open + 60 * MINUTE
    row = dict(sample(A, "long", end), close=105, trail_long=104)
    for i, (support, expected) in enumerate(((None, 100), (102, 102), (101, 102), (None, 102))):
        at = end + i * 60 * MINUTE
        arm.execution.signal_close(at, {A: dict(row, hourly_support=support)}, NORMAL)
        assert p.stop == expected
    assert not arm.book.working
    arm.execution.signal_close(at + 15 * MINUTE, {A: dict(row, score_long=20)}, NORMAL)
    assert arm.book.working[A].reason == "spread_exit"


@pytest.mark.parametrize("trail", ["signal", "hourly", "runner"])
def test_overnight_config_compatible_only_on_next_day(tmp_path, trail):
    old = base.with_trail(trail)
    new = base.with_trail("signal" if trail == "hourly" else "hourly")
    assert new.config_hash() != old.config_hash()
    assert base.original_momentum().config_hash().startswith("c41d9530")
    assert base.config_hash() != base.original_momentum().config_hash()
    recovery.BrokerBook(old, tmp_path, FIRST).save()
    assert recovery.historical_book(new, tmp_path, FIRST).binding["config"] == old.config_hash()
    with pytest.raises(recovery.RecoveryError):
        recovery.BrokerBook(new, tmp_path, FIRST)
    with pytest.raises(ValueError):
        base.with_trail("daily")


@pytest.mark.parametrize("mode", ["hourly", "runner"])
def test_hourly_support_from_formal_backtest_and_broker_event_streams(mode):
    names = (A, base.universe.benchmark, base.universe.comparison)
    config = base.with_trail(mode)
    source = history(names=names, sessions={FIRST.date: FIRST})
    feed = [minute(FIRST.open + i * MINUTE, 100 if i else 98, symbol)
            for i in range(60) for symbol in names]
    engine = api.Enhanced(config, source)
    values = []
    for events in engine.stream.batches(feed):
        rows = engine.evaluate_batch(events, held=(A,), eligible=(A,))
        if A in rows:
            values.append(rows[A]["hourly_support"])
    assert values == [None, None, None, 97]
    pool = live.Pool(FIRST.date, FIRST.open, (live.Selection(A, 100, 1e9, 0, ""),), (), ())
    signals = live.Signals(api.Enhanced(config, source), pool, FIRST)
    for i, expected in enumerate(values):
        at = T + i * 15 * MINUTE
        (_, _, rows), = signals.advance(feed[i * 45:(i + 1) * 45], at, held=(A,))
        assert rows[A]["hourly_support"] == expected
        assert "hourly_support" not in rows[base.universe.benchmark]


def test_runner_broker_partial_fills_and_reload_switch_only_after_both_tranches(tmp_path):
    cfg = base.with_trail("runner")
    book = recovery.BrokerBook(cfg, tmp_path, FIRST)
    buy = book.reserve(plan(target=106), T, book.equity)
    book.update(ledger.Report("open1", buy.id, T + MINUTE, "fill", 30, 100))
    assert book.positions[A].target == 104
    book.update(ledger.Report("open2", buy.id, T + 2 * MINUTE, "fill", 60, 100.375))
    book.cancel(buy, T + 3 * MINUTE, "expired")
    p = book.positions[A]
    assert buy.levels.target == 106
    assert (p.average, p.first, p.target) == (100.25, 102.5, 104.75)
    book.protect(A, T + 4 * MINUTE, 102, 103)
    first = book.working[A]
    assert first.reason == "tp1" and first.quantity == 30
    book.update(ledger.Report("tp1", first.id, T + 5 * MINUTE, "fill", 30, 102.5))
    book.protect(A, T + 6 * MINUTE, 104, 105)
    second = book.working[A]
    assert second.reason == "tp2" and second.quantity == 30
    book.update(ledger.Report("partial", second.id, T + 7 * MINUTE, "fill", 29, 104.75))
    row = dict(sample(A, "long"), trail_long=102, close=106, hourly_support=103)
    assert not study.uses_hourly("runner", p, FIRST, row)
    book.save()
    restored = recovery.BrokerBook(cfg, tmp_path, FIRST)
    restored.update(ledger.Report("remainder", second.id, T + 8 * MINUTE, "fill", 1, 104.75))
    tail = restored.positions[A]
    assert tail.shares == 30 and study.uses_hourly("runner", tail, FIRST, row)
    sim = execution.Execution(restored)
    sim.signal_close(FIRST.open + 60 * MINUTE, {A: row}, FIRST)
    assert tail.stop == 103
    sim.signal_close(FIRST.open + 75 * MINUTE, {A: dict(row, hourly_support=None, trail_long=105)}, FIRST)
    assert tail.stop == 103
    restored.protect(A, FIRST.open + 76 * MINUTE, 102, 103)
    assert restored.working[A].reason == "stop" and restored.working[A].quantity == 30


def test_runner_does_not_change_short_target_or_skip_entry_rr():
    cfg = base.with_trail("runner").model_copy(update={"allow_short": True})
    book = ledger.Ledger(cfg)
    book.session(FIRST)
    assert not book.reserve(plan(target=101), T, book.equity)
    short = api.Candidate(A, T, api.Levels(100, 102, 94, direction=-1))
    order = book.reserve(short, T, book.equity)
    book.update(ledger.Report("short", order.id, T + MINUTE, "fill", order.quantity, 100))
    assert book.positions[A].target == 94


def test_post_labels_split_missed_profit_and_avoided_loss_and_ignore_missing():
    day = FIRST.close
    event = dict(symbol=A, at=T.isoformat(), price=100, fill_qty=3, reason="stop")
    bars = {day - MINUTE: {A: candle(day - 2 * MINUTE, 102, 101, 103, 102)}}
    rows = study.after_sales(FIRST, [event, dict(event, price=105)], bars)
    assert all(r["close"] is None for r in rows)
    assert rows[0]["late"] == 6
    metrics.label_sales(rows, {A: dict(close=101, snapshot="archive")})
    assert metrics.horizons(rows)["close"] == dict(
        observed=2, missing=0, positive=3, negative=-12, net=-9)
    assert metrics.horizons(rows)["m60"]["net"] is None
    assert metrics.horizons(rows)["m60"]["missing"] == 2


def test_daily_labels_only_use_later_snapshots_and_exact_day(tmp_path):
    day, next_day = str(FIRST.date), str(NORMAL.date)
    for folder, price in ((day, 999), (next_day, 103)):
        path = tmp_path / folder / "Day"
        path.mkdir(parents=True)
        values = [[FIRST.open.timestamp(), 100, 106, 98, price]]
        (path / f"{A}-{day}-{day}.json").write_text(json.dumps(values), encoding="utf-8")
    ref = metrics.daily_reference([day, next_day], {A}, tmp_path)
    assert ref[day][A]["close"] == 103
    assert not ref[next_day]
    daily = [dict(day=day, positions={A: 4, "ABSENT.US": 3}),
             dict(day=next_day, opening_prices={A: 101})]
    assert metrics.gap_labels(daily, ref) == dict(
        observed=1, missing=1, positive=0, negative=-8, net=-8)
    assert daily[-1]["gap_by_symbol"]["ABSENT.US"] is None


def test_later_exit_pairs_by_signal_and_uses_common_shares():
    before = dict(symbol=A, signal_at=T.isoformat(), closed=T.isoformat(), shares=100, net=100)
    later = dict(before, closed=(T + MINUTE).isoformat(), shares=50, net=-25)
    result = metrics.matched_delay([before], [later, dict(later, signal_at="other"), before])
    assert result == dict(observed=1, missing=0, positive=0, negative=-75, net=-75)


def test_expired_middle_batch_does_not_discard_overnight_positions(monkeypatch):
    stop = FIRST.close - 15 * MINUTE
    following = NORMAL.open + 15 * MINUTE
    first = archive(batch(T, sample(A, "long")), batch(stop), expected=3)
    first[1]["expired_count"] = 1
    second = archive(batch(following), session=NORMAL)
    bars = {stamp: {A: candle(stamp - MINUTE, 100, 99, 101, 100)}
            for stamp in (T + MINUTE, stop, FIRST.close - MINUTE, following)}
    inputs(monkeypatch, bars)
    report = study.simulate(base, [first, second],
                            factory=lambda cfg: {"0": {"current": study.HoldingArm(
                                cfg, 0, {T: dict(ready=False)}, "current")}}, pairing=lambda *_: {})
    assert len(report["segments"]) == 1
    assert report["coverage"][0]["continuous"] and not report["coverage"][0]["full"]
    assert report["segments"][0]["0"]["current"]["daily"][1]["carried"] == 1


def test_early_archive_requires_consistent_frozen_membership(tmp_path):
    path = tmp_path / "decisions"
    path.mkdir()
    names = [f"X{i}.US" for i in range(40)]
    spec = dict(day=str(FIRST.date), symbols=names, benchmark=base.universe.benchmark,
                cutoff=(FIRST.open - MINUTE).isoformat(), config="historic")
    report = dict(config_hash="historic", selected=[dict(symbol=s) for s in names])
    (path / "1.json").write_text(json.dumps(report), encoding="utf-8")
    assert data.legacy_selection(tmp_path, spec, FIRST, base)["selected"] == report["selected"]
    report["selected"].reverse()
    (path / "2.json").write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(ValueError, match="冻结池"):
        data.legacy_selection(tmp_path, spec, FIRST, base)
