"""方向对照使用离线样本，检查资金、报价可见性、跨日和两侧贡献。"""

from datetime import datetime, timedelta
from importlib import import_module

import pytest

from tests.test_asm_pro_us import ENHANCED, PACKAGE, config
from tests.test_asm_pro_us_backtest import A, B, FIRST, MINUTE, NORMAL, T, candle


study = import_module(f"{PACKAGE}.studies.spread.directions")
data = import_module(f"{PACKAGE}.studies.spread.direction_data")
cli = import_module(f"{PACKAGE}.studies.spread.spread_study")
base = config.load_config(ENHANCED)


def sample(symbol, side, end=T):
    spread = 20 if side == "long" else -20
    return dict(symbol=symbol, end=end.isoformat(), available_at=end.isoformat(),
                benchmark_end=end.isoformat(), htf_end=(end - 15 * MINUTE).isoformat(),
                target_confirmed=end.isoformat(), candidate=True, entry_side=side,
                score_long=50 + spread, score_short=50, spread=spread,
                stop_long=98, stop_short=102, target_long=104, target_short=96,
                close=100, rr_short=1.8, rr_long=1.8, rvol=1, htf_supertrend_bullish=side == "long",
                trail_long=None, trail_short=None)


def batch(end, *rows):
    return dict(end=end.isoformat(), cutoff=end.isoformat(),
                published_at=(end + timedelta(seconds=5)).isoformat(),
                rows={r["symbol"]: r for r in rows})


def inputs(monkeypatch, bars):
    def replay(archive, source):
        assert source == "minute"
        cutoffs = {datetime.fromisoformat(b["end"]): datetime.fromisoformat(b["cutoff"])
                   for b in archive["batches"]}
        return (cutoffs, bars, {}), bars, None

    monkeypatch.setattr(study, "replay_inputs", replay)


def archive(*batches, session=FIRST, expected=25):
    return session, dict(day=str(session.date), batches=batches, expected=expected, pool=[A, B])


def test_matching_direction_and_mirror_exits(monkeypatch):
    later = T + 15 * MINUTE
    # 第一根分钟的区间穿越两侧保护价，买卖只能发生在其闭合后。
    bars = {T + MINUTE: {s: candle(T, 100, 95, 105, 100, symbol=s) for s in (A, B)}}
    for i in range(2, 17):
        at = T + (i - 1) * MINUTE
        bars[at + MINUTE] = {s: candle(at, p, p, p, p, symbol=s) for s, p in [(A, 101), (B, 99)]}
    inputs(monkeypatch, bars)
    day = archive(batch(T, sample(A, "long"), sample(B, "short")),
                  batch(later, dict(sample(A, "short", later), candidate=False),
                        dict(sample(B, "long", later), candidate=False)))
    report = study.simulate(base, [day])
    arms = report["segments"][0]["0"]
    assert arms["long"]["entries"] == {"long": 1}
    assert arms["short"]["entries"] == {"short": 1}
    assert arms["both"]["entries"] == {"long": 1, "short": 1}
    assert arms["both"]["closed"]["trades"] == 2
    assert not arms["both"]["open_positions"]
    for mode in ("long", "short"):
        assert arms["both"]["pnl_by_side"][mode] == pytest.approx(arms[mode]["net"])
        assert arms[mode]["net"] > 0
        assert report["segments"][0]["10"][mode]["net"] < arms[mode]["net"]
    assert arms["both"]["net"] == pytest.approx(arms["both"]["closed"]["net"])
    assert not base.allow_short


def test_no_fallback_to_same_bar_or_late_quote(monkeypatch):
    inputs(monkeypatch, {t: {A: candle(t - MINUTE, 100, 100, 100, 100)} for t in (T, T + 6 * MINUTE)})
    result = study.simulate(base, [archive(batch(T, sample(A, "short")))])
    assert result["segments"][0]["0"]["short"]["entries"] == {}


def test_shared_budget_before_fill():
    arm = study.DirectionArm(base, "both", 0)
    arm.book.session(FIRST)
    arm.inputs = {T: T}, {}, {}
    rows = {f"X{i}.US": sample(f"X{i}.US", "long" if i % 2 else "short") for i in range(14)}
    arm.decide(FIRST, T, T, rows)
    assert {o.direction for o in arm.book.working.values()} == {-1, 1}
    assert 0 < len(arm.book.working) < len(rows)
    assert arm.book.snapshot()["reserved_risk"] <= 1500
    assert arm.book.available >= 0


def test_interrupted_capture_starts_a_new_segment(monkeypatch):
    end = NORMAL.open + 15 * MINUTE
    inputs(monkeypatch, {T + MINUTE: {A: candle(T, 100, 100, 100, 100)},
                         end: {A: candle(end - MINUTE, 102, 102, 102, 102)}})
    report = study.simulate(base, [archive(batch(T, sample(A, "short"))),
                                  archive(batch(end), session=NORMAL)])
    first, second = report["segments"]
    short = first["0"]["short"]
    assert short["open_positions"][A] < 0
    assert short["net"] == pytest.approx(-short["fees"])
    assert second["0"]["short"]["net"] == 0
    assert "full" not in report["paired"]
    assert report["paired"]["all"]["0"]["days"] == 2


def test_paired_days_filter_interrupted_and_count_joint_improvement():
    def day(net, dd):
        row = dict(long=dict(net=20, max_drawdown=0.01), short=dict(net=0),
                   both=dict(net=net, max_drawdown=dd))
        return dict(results={str(slip): row for slip in study.SLIPPAGE})

    result = study.paired([day(30, 0.009), day(40, 0.012), day(-70, 0.008)],
                          [dict(full=True), dict(full=True), dict(full=False)])
    assert result["all"]["0"]["delta"] == -60
    assert result["full"]["0"]["delta"] == 30
    assert result["full"]["0"]["both_improved"] == 1


@pytest.mark.parametrize("change", [
    dict(available_at=(T + MINUTE).isoformat()), dict(htf_end=T.isoformat()),
    dict(target_confirmed=(T + MINUTE).isoformat()), dict(benchmark_end=None),
    dict(stop_short=99), dict(target_short=101), dict(rr_short=1.2999), dict(rr_short=None),
    dict(score_long=38, spread=-12),
])
def test_directional_boundaries(change):
    original = sample(A, "short")
    data.validate_row(original, T, T, base)
    with pytest.raises(ValueError):
        data.validate_row(original | change, T, T, base)


def test_depth_selected_by_long_candidates_is_not_comparable():
    with pytest.raises(SystemExit):
        cli.main(["--directions", "--source", "depth", "--start", "2026-12-15", "--end", "2026-12-15"])
