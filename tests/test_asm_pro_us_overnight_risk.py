"""合成日线、尾盘时钟、跨日持仓和后验标签。全部离线，禁止访问券商。"""

from datetime import datetime, timedelta, timezone
from importlib import import_module
from types import SimpleNamespace

import pytest

from tests.test_asm_pro_us import FORMAL, PACKAGE, config
from tests.test_asm_pro_us_backtest import HALF, NORMAL, plan
from tests.test_asm_pro_us_directions import (
    A, B, FIRST, MINUTE, T, archive, base, batch, candle, cli, sample,
)


study = import_module(f"{PACKAGE}.studies.spread.overnight_risk")
factors = import_module(f"{PACKAGE}.studies.spread.overnight_factors")
metrics = import_module(f"{PACKAGE}.studies.spread.overnight_metrics")
limits = import_module(f"{PACKAGE}.engine.overnight")
directions = import_module(f"{PACKAGE}.studies.spread.directions")


def daily():
    start = datetime(2026, 9, 1, 14, tzinfo=timezone.utc)
    stamps = [start + timedelta(days=i) for i in range(20)]
    return [s.date() for s in stamps], [[s.timestamp(), 100, 102, 98, 100] for s in stamps]


def test_daily_window_and_downside_quantile():
    dates, rows = daily()
    value = factors.factors(rows[::-1], dates)
    assert value.atr == .04 and value.gap == 0 and value.returns == (0,) * 19
    rows[0][1:4] = [40, 101, 39]  # 首日没有更早的收盘，不能补造跳空。
    rows[1][1:4] = [110, 112, 99]
    rows[2][1:4] = [90, 101, 89]
    rows[3][1:4] = [95, 101, 94]
    assert factors.factors(rows, dates).gap == pytest.approx(.055)
    assert factors.factors(rows[:-1], dates) is None
    assert factors.factors(rows + rows[-1:], dates) is None
    rows[3][1] = 200
    assert factors.factors(rows, dates) is None
    with pytest.raises(ValueError, match="未来"):
        factors.factors(rows + [[rows[-1][0] + 86400, 80, 120, 79, 100]], dates)


def test_snapshot_only_uses_its_own_calendar_window(tmp_path, monkeypatch):
    import json

    dates, rows = daily()
    day = dates[-1] + timedelta(days=1)
    session = SimpleNamespace(date=day, open=datetime(2026, 9, 21, 14, tzinfo=timezone.utc))
    folder = tmp_path / str(day)
    (folder / "Day").mkdir(parents=True)
    spec = dict(day=str(day), cutoff=(session.open - MINUTE).isoformat())
    (folder / "selection.json").write_text(json.dumps(spec))
    path = folder / "Day" / f"{A}-{dates[0]}-{dates[-1]}.json"
    path.write_text(json.dumps(dict(rows=rows, source="yfinance")))
    (folder / "Day" / f"{B}-{dates[1]}-{day}.json").write_text(json.dumps(rows))
    monkeypatch.setattr(factors, "xnys_sessions", lambda *_: dates + [day])
    days = [(session, dict(day=str(day), pool=[A, B]))]
    series, audit = factors.histories(days, tmp_path)
    assert set(series[day]) == {A}
    assert audit[str(day)]["sources"] == {"yfinance": 1}
    assert audit[str(day)]["missing_pool"] == [B]
    (folder / "selection.json").write_text(json.dumps(dict(spec, cutoff=session.open.isoformat())))
    with pytest.raises(ValueError, match="盘前"):
        factors.histories(days, tmp_path)


def account():
    return SimpleNamespace(config=base, equity=105000, stale=set(), working={},
                           positions={s: SimpleNamespace(shares=150, mark=100., average=99., direction=1)
                                      for s in (A, B)})


@pytest.mark.parametrize("method,expected", [("fixed", 75), ("atr", 50), ("gap", 25)])
def test_stress_uses_capped_capital_and_missing_keeps_fixed(method, expected):
    book = account()
    history = {A: factors.History(.04, .08, ())}
    keep = limits.retained(book, .075, .5)
    result, _, missing = factors.targets(method, book, keep, history, {}, T, T)
    assert result == {A: expected, B: 75} and keep[A] == 75
    assert missing == ([] if method == "fixed" else [B])
    book.equity = 80_000
    assert factors.targets("atr", book, keep, history, {}, T, T)[0][A] == 40
    with pytest.raises(ValueError, match="时间"):
        factors.targets(method, book, keep, history, {}, T, T + MINUTE)


def test_trend_uses_original_spread_and_unrealized_pnl_only():
    book = account()
    row = dict(sample(A, "long"), spread=500, score_long=62, score_short=50)

    def resize():
        return factors.targets("trend", book, {A: 75}, {}, {A: row}, T, T + timedelta(seconds=12))

    assert resize()[0][A] == 37
    book.positions[A].average = 100
    assert resize()[0][A] == 18
    row["score_long"] += 1
    book.positions[A].average = 99
    assert resize()[0][A] == 75
    row.update(end=T, available_at=T)
    assert resize()[0][A] == 75
    row["available_at"] = (T + timedelta(seconds=11)).isoformat()
    with pytest.raises(ValueError, match="迟到"):
        resize()
    book.stale.add(A)
    assert resize()[2] == [A]


def test_correlation_budget_is_symmetric_and_does_not_group_hedges_or_constants():
    keep = {s: 75 for s in "ABCDEF"}
    positions = {s: SimpleNamespace(mark=100.) for s in keep}
    hist = {s: factors.History(0, 0, (1, 2, 3, 4)) for s in "ABC"}
    hist.update(D=factors.History(0, 0, (4, 3, 2, 1)), E=factors.History(0, 0, (0,) * 4))
    first = factors.correlated(keep, positions, hist, 100000)
    assert first == factors.correlated(dict(reversed(list(keep.items()))), positions, hist, 100000)
    assert first[0] == dict(A=50, B=50, C=50, D=75, E=75, F=75)
    assert first[2] == ["E", "F"]


@pytest.mark.parametrize("bad", [{A: 76, B: 1}, {A: 10}, {A: -1, B: 20}, {A: 1, B: 1.5}])
def test_resize_rejects_invalid_batch_before_creating_orders(bad):
    with pytest.raises(ValueError, match="隔夜调整"):
        limits.reduce_positions(account(), T, .075, .5, resize=lambda _: bad)


def arm_with_position(session, method):
    arm = study.OvernightArm(base, 0, {}, method, {session.date: {A: factors.History(.04, .08, ())}})
    arm.book.session(session)
    opened = session.open + 15 * MINUTE
    arm.book.reserve(plan(at=opened), opened, 100000)
    arm.execution.open_minute(opened, {A: 100})
    return arm


@pytest.mark.parametrize("session", [NORMAL, HALF])
@pytest.mark.parametrize("method", ["fixed", "atr", "gap"])
def test_review_only_at_cutoff_and_fills_later(session, method):
    arm = arm_with_position(session, method)
    initial = arm.book.positions[A].shares
    end = session.close - 15 * MINUTE
    arm.execution.signal_close(end - MINUTE, {}, session)
    assert not arm.book.working
    arm.execution.signal_close(end + timedelta(seconds=10), {}, session)
    assert arm.book.working[A].reason == "overnight_reduce"
    assert arm.book.positions[A].shares == initial
    arm.minute(end + MINUTE, end + MINUTE, {A: candle(end, 100, 100, 100, 100)})
    assert arm.book.positions[A].shares == {"fixed": 74, "atr": 49, "gap": 24}[method]


def test_exit_priority_before_secondary_limits():
    arm = arm_with_position(NORMAL, "gap")
    end = NORMAL.close - 15 * MINUTE
    arm.execution.signal_close(end, {A: sample(A, "short", end)}, NORMAL)
    assert arm.book.working[A].reason == "spread_exit"
    assert arm.execution.reviews[0]["target"] == {}


def test_rolling_windows_do_not_mutate_first_day_or_bridge_interruption(monkeypatch):
    def data(session, full):
        end = session.close - 15 * MINUTE if full else session.open + 15 * MINUTE
        return archive(batch(end), session=session, expected=1 if full else 2)

    def replay(day, _):
        session = next(s for s in sessions if day["day"] == str(s.date))
        at = session.close - 2 * MINUTE
        bars = {at + MINUTE: {A: candle(at, 100, 99, 101, 100)}}
        end = datetime.fromisoformat(day["batches"][0]["end"])
        return ({end: end}, bars, {}), bars, None

    sessions = sorted([FIRST, NORMAL, HALF], key=lambda s: s.date)
    monkeypatch.setattr(directions, "replay_inputs", replay)
    days = [data(s, i != 1) for i, s in enumerate(sessions)]
    report = directions.simulate(base, days, two_day=True)
    assert len(report["segments"]) == 2 and len(report["windows"]) == 1
    assert len(report["windows"][0]["results"]["0"]["long"]["daily"]) == 2
    assert all(len(d["results"]["0"]["long"]["daily"]) == 1 for d in report["independent"])


def test_next_day_label_and_matching_never_use_future_reference_as_a_trade():
    row = dict(day="d2", previous="d1", symbol=A, signal="entry", shares=10, value=1040, stale=False)
    arm = dict(nights=[row], daily=[dict(day="d1", positions={A: 10}), dict(day="d2", opening_prices={})])
    prices = {"d1": {A: dict(close=100)}, "d2": {A: dict(open=99)}}
    metrics.label(arm, prices, {"d2": {30: {A: 101}, 60: {A: 101}}})
    assert row["gap"] == -10 and row["pnl"] == 40 and row["strong"]
    assert metrics.retention([row], [dict(row, pnl=15)])["ratio"] == .375
    assert metrics.retention([row], [dict(row, pnl=500)])["ratio"] == 1
    assert metrics.retention([row], [dict(row, signal="reentry")])["ratio"] == 0
    assert metrics.retention([row], [dict(row, pnl=None)])["ratio"] is None
    metrics.label(arm, {"d1": {}, "d2": {}}, {"d2": {30: {}, 60: {}}})
    assert row["gap"] is None and arm["gap"]["missing"] == 1
    assert metrics.retention([row], [row])["ratio"] is None


def test_stability_checks_all_costs_and_removes_best_complete_night():
    def entry(net):
        return dict(net=net, drawdown=.01, stale_days=[], retention=dict(ratio=.90),
                    gap=dict(observed=4, missing=0, negative=-100))

    table = {str(c): dict(fixed=entry(0), atr=entry(10)) for c in study.SLIPPAGE}
    windows = [dict(start=i, end=i + 1, full=i < 3, results=table) for i in range(4)]

    def assess():
        return metrics.stability(table, windows, "atr")

    assert assess()["qualified"] and assess()["without_best"] == 20
    table["10"]["atr"]["net"] = -1
    assert not assess()["qualified"]
    table["10"]["atr"]["net"] = 10
    table["5"]["atr"]["retention"]["ratio"] = .89
    assert not assess()["qualified"]
    table["5"]["atr"]["retention"]["ratio"] = 1
    table["0"]["atr"]["gap"]["missing"] = 1
    assert not assess()["qualified"]
    table["0"]["atr"]["gap"]["missing"] = 0
    table["10"]["fixed"]["stale_days"] = ["d"]
    assert not assess()["qualified"]
    table["10"]["fixed"]["stale_days"] = []
    windows[0]["results"] = {s: dict(fixed=entry(0), atr=entry(-20)) for s in table}
    assert assess()["without_best"] == -10 and not assess()["qualified"]
    windows[1]["full"] = False
    assert not assess()["qualified"]


@pytest.mark.parametrize("frozen", [True, False])
def test_cli_uses_current_profile_with_isolated_inputs(monkeypatch, frozen):
    data = import_module(f"{PACKAGE}.studies.spread.direction_data")
    execution = import_module(f"{PACKAGE}.studies.spread.execution_study")
    monkeypatch.setattr(cli, "xnys_sessions", lambda *_: {s.date: s for s in (FIRST, NORMAL)})
    monkeypatch.setattr(execution, "frozen", lambda *_: (["one", "two"], "ref"))

    def rebuild(*args, **kwargs):
        assert kwargs["cache"] == data.OUTPUT / "overnight-risk" / "pool"
        assert kwargs["momentum"] and kwargs["allow_expired"]
        return dict(batches=[], expected=25)

    monkeypatch.setattr(data, "rebuild", rebuild)
    monkeypatch.setattr(study, "compare", lambda profile, days, reference=None: (profile, days, reference))
    args = ["--overnight-risk", "--start", str(FIRST.date), "--end", str(NORMAL.date)]
    profile, days, reference = cli.main(args + (["--frozen-momentum"] if frozen else []))
    assert profile == config.load_config(FORMAL)
    assert len(days) == 2 and reference == ("ref" if frozen else None)
    with pytest.raises(SystemExit):
        cli.main(args + ["--source", "depth"])
