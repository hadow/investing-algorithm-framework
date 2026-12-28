"""市场环境研究只读对照，使用可手算的 15 分钟趋势和空头预算。"""

from dataclasses import replace
from importlib import import_module
from types import SimpleNamespace

import pytest

from tests.test_asm_pro_us import PACKAGE
from tests.test_asm_pro_us_backtest import A, B, FIRST, MINUTE, T, candle, plan
from tests.test_asm_pro_us_directions import base, sample
from tests.test_asm_pro_us_short import short


study = import_module(f"{PACKAGE}.studies.spread.short_regimes")


def market(start, opening, close):
    return {start + i * MINUTE: SimpleNamespace(
        bar=candle(start + i * MINUTE, opening, min(opening, close), max(opening, close), close),
        available_at=start + (i + 1) * MINUTE) for i in range(15)}


def test_lag_and_no_future_benchmark():
    data = market(FIRST.open, 100, 99) | market(T, 99, 101)
    end = T + study.STEP
    assert study.weakness(FIRST, T, T, data) is None
    assert study.weakness(FIRST, end, end, data)
    # 改动刚闭合的 15 分钟线不影响当批的趋势。
    data.update(market(T, 99, 96))
    assert study.weakness(FIRST, end, end, data)
    data[FIRST.open].available_at = end + MINUTE
    assert study.weakness(FIRST, end, end, data) is None
    data[FIRST.open].available_at = T
    del data[T - MINUTE]
    assert study.weakness(FIRST, end, end, data) is None


@pytest.mark.parametrize("opening, close, weak", [
    (101, 100.5, False), (98, 99, False), (100, 100, False), (99, 98, True),
])
def test_weakness_needs_both_conditions(opening, close, weak):
    data = market(FIRST.open, 100, 99) | market(T, opening, close)
    end = T + 2 * study.STEP
    assert study.weakness(FIRST, end, end, data) is weak


def arm(gate="both", units=1, states=None, slip=0):
    obj = study.RegimeArm(base, slip, gate, units, states or {})
    obj.book.session(FIRST)
    return obj


def test_gates_do_not_change_long_or_cover():
    states = {T: dict(ready=True, spy=True, qqq=False, joint=False)}
    accounts = study.variants(base, states)["0"]
    assert len(accounts) == 17
    for key in ("both", "both_1r", "ready", "spy", "spy_2r", "qqq", "joint"):
        assert accounts[key].permits(T, sample(A, "long"))
        assert accounts[key].permits(T, sample(A, "short")) == (key not in ("qqq", "joint"))
    assert not base.allow_short
    obj = arm("joint", states=states)
    order = obj.book.reserve(short(), T, obj.book.equity)
    obj.execution.open_minute(T, {A: 100})
    end = T + study.STEP
    states[end] = dict(ready=False, joint=False)
    assert not accounts["ready"].permits(end, sample(B, "short", end))
    assert not accounts["spy"].permits(end, sample(B, "short", end))
    assert accounts["both"].permits(end, sample(B, "short", end))
    obj.inputs = {end: end}, {}, {}
    obj.decide(FIRST, end, end, {A: sample(A, "long", end)})
    assert obj.book.working[A].side == "buy"
    assert obj.book.working[A].entry_id == order.id
    assert not obj.book.working[A].opening


def test_short_pending_and_held_use_same_room_and_release_after_cover():
    obj = arm()
    book = obj.book
    a = book.reserve(short(), T, book.equity)
    assert 0 < book.short_room() < 2.1
    assert not book.reserve(short(B), T, book.equity)
    assert book.short_room(a) == pytest.approx(300)
    obj.execution.open_minute(T, {A: 100})
    assert 0 <= book.short_room() < 2.1
    assert book.reserve(plan(B), T, book.equity)
    book.cancel_entries(T, "test")
    book.exit(A, T, "test")
    obj.execution.open_minute(T + MINUTE, {A: 100})
    assert book.short_room() == pytest.approx(book.equity * base.risk.risk_per_trade)
    assert book.reserve(short(B, T + MINUTE), T + MINUTE, book.equity)


@pytest.mark.parametrize("units", [1, 2])
def test_caps_resize_and_recheck_quote(units):
    obj = arm(units=units)
    book = obj.book
    for i in range(8):
        candidate = short(f"X{i}.US")
        levels = replace(candidate.levels, stop=101, target=97)
        book.reserve(replace(candidate, levels=levels), T, book.equity)
    reserved = sum(o.risk for o in book.working.values())
    assert 300 * units - 2 < reserved <= 300 * units
    assert min(o.quantity for o in book.working.values()) < 149
    obj.execution.open_minute(T, {s: 99.95 for s in book.working})
    assert sum(book.position_risk(p) for p in book.positions.values()) <= 300 * units
    assert book.available >= 0


def test_cap_still_applies_to_post_slippage_review():
    obj = arm(slip=10)
    book = obj.book
    book.reserve(short(), T, book.equity)
    obj.execution.open_minute(T, {A: 100})
    assert book.position_risk(book.positions[A]) > 300
    assert book.working[A].reason == "slippage_trim"
    obj.execution.open_minute(T + MINUTE, {A: 100})
    assert book.position_risk(book.positions[A]) < 300


def test_improvement_requires_both_profit_and_drawdown():
    def row(net, dd):
        return dict(net=net, max_drawdown=dd, pnl_by_side={"long": net - 20, "short": 20})
    control = row(1000, 0.01)
    assert not study.relative(row(999, 0.009), control)["improved"]
    assert not study.relative(row(1001, 0.01), control)["improved"]
    observed = study.relative(row(1010, 0.009), control)
    assert observed["improved"]
    assert observed["long_delta"] + observed["short_net"] == observed["delta"]


def test_benchmarks_verify_source_and_synchronize_observable_windows(monkeypatch, tmp_path):
    monkeypatch.setattr(study, "OUTPUT", tmp_path)
    snapshots = {}
    for symbol, close in (("SPY.US", 99), ("QQQ.US", 101)):
        path = study.shard(tmp_path / "benchmarks", symbol, FIRST.date)
        path.parent.mkdir(parents=True)
        path.write_bytes(b"offline")
        observations = []
        for t, item in market(FIRST.open, 100, close).items():
            observations.append(SimpleNamespace(
                symbol=symbol, start=t, bar=item.bar, available_at=item.available_at,
                source="fixture", assumed_at_close=True, assumed_raw=False))
        snapshots[path] = SimpleNamespace(observations=observations)
    monkeypatch.setattr(study, "read_history", lambda paths, timestamp: snapshots[paths[0]])
    end = T + study.STEP
    data = dict(batches=[dict(end=e.isoformat(), cutoff=e.isoformat(),
                              rows={A: sample(A, "short", e)}) for e in (T, end)])
    states, audit = study.benchmarks(FIRST, data)
    assert not states[T]["ready"]
    assert states[end] == dict(ready=True, spy=True, qqq=False, joint=False, short_candidates=1)
    assert audit["spy"]["sources"] == {"fixture": 15}
    observations.append(observations[0])
    with pytest.raises(ValueError, match="重复"):
        study.benchmarks(FIRST, data)


def test_leave_one_out_does_not_link_truncated_days():
    def day(delta):
        return {"0": dict(long=dict(net=100, max_drawdown=0.02, pnl_by_side={"long": 100}),
                          spy=dict(net=100 + delta, max_drawdown=0.01,
                                   pnl_by_side={"long": 100, "short": delta}))}
    result = dict(segments=[day(2)], independent=[dict(results=day(d)) for d in (10, -5, -20)],
                  coverage=[dict(full=flag) for flag in (True, True, False)])
    study.summarize(result)
    row = result["paired"]["0"]["spy"]
    assert (row["delta"], row["full_delta"], row["worst_leave_one_out"]) == (-15, 5, -5)
    assert row["full_joint_days"] == 1
