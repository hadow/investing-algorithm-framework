"""合成 15 分钟信号及分钟报价，只验证数学、可见性、冷却与退出隔离。"""

from importlib import import_module
from math import nan

import pytest

from tests.test_asm_pro_us import PACKAGE, ENHANCED, config
from tests.test_asm_pro_us_backtest import FIRST, MINUTE, T, execution
from tests.test_asm_pro_us_entry_timing import A, prefix, signal
from tests.test_asm_pro_us_spread_study import inputs
from tests.test_asm_pro_us_universe import history


model = import_module(f"{PACKAGE}.strategy.entry_momentum")
study = import_module(f"{PACKAGE}.studies.spread.momentum")
base = config.load_config(ENHANCED)
enhanced = import_module(f"{PACKAGE}.strategy.enhanced")
rank = import_module(f"{PACKAGE}.strategy.intraday_rank")
recovery = import_module(f"{PACKAGE}.broker.recovery")


def bar(i, rsi, hist=1):
    return dict(inputs(), end=T + 15 * i * MINUTE, rsi=rsi, hist_z=hist, body_pct=40,
                high=101 + i, close=100 + i, volume=100 + i, atr_safe=1)


def test_saturation_and_symmetric_speed():
    row = bar(0, 65)
    assert model.momentum(row, 1, None, None, "B") == pytest.approx(
        model.momentum(bar(0, 80), 1, None, None, "B"))
    for mode in "CD":
        assert model.momentum(row, 1, 10, 1, mode) > model.momentum(row, 1, -10, -1, mode)
        mirror = dict(row, rsi=35, hist_z=-1, body_pct=-40)
        assert model.momentum(row, 1, 10, 1, mode) == model.momentum(mirror, -1, -10, -1, mode)
    assert model.momentum(row, 1, 0, 1, "C") == model.momentum(row, 1, 0, -1, "C")
    assert model.momentum(row, 1, 0, 1, "D") - model.momentum(row, 1, 0, -1, "D") == pytest.approx(15)


def test_exhaustion_requires_past_only_and_resets_after_gap():
    scores = model.EntryScores(base.weights)
    rows = [bar(i, 83 - 2*i, 1 - i*.2) for i in range(4)]
    for row in rows:
        scores.update(row)
    assert rows[2]["exhaustion"] == []
    assert set(rows[-1]["exhaustion"]) == {"rsi_fade", "macd_fade", "divergence"}
    before = rows[-1]["entry_spreads"].copy()
    late = bar(5, 60)
    scores.update(late)
    assert not late["exhaustion"] and len(scores.history) == 1
    assert before == rows[-1]["entry_spreads"]


def test_raw_ema_and_exit_decisions_unchanged():
    trial, ref = model.EntryScores(base.weights), model.Scores(base.weights)
    for i in range(10):
        row = bar(i, 80-i)
        if i == 3:
            row["participation"] = nan
        if i >= 5:
            row.update(trend_long=0, trend_short=100, momentum_long=0, momentum_short=100)
        old = row.copy()
        ref.update(old)
        trial.update(row)
        for key in ("score_long", "score_short", "momentum_long", "momentum_short"):
            assert row[key] == pytest.approx(old[key], nan_ok=True)
        assert execution.score_exit(base, row) == execution.score_exit(base, old)
    assert execution.score_exit(base, row) == "spread_exit"


def test_new_candidates_receive_quotes_without_leaking_to_other_arms():
    raw = dict(signal(), entry_side="short", spread=-2, candidate=False, long_ready=True,
               entry_spreads=dict(B=12, C=None, D=12.01))
    row = study.candidates(raw, 12)
    assert row["candidate"] and row["entry_side"] == "long"
    assert [k for k in study.MODES if study.select(row, k)["candidate"]] == ["D", "F"]
    assert study.select(row, "B")["spread"] == 12
    assert study.select(row, "D")["score_short"] == raw["score_short"]
    assert not study.candidates(dict(raw, long_ready=False), 12)["candidate"]
    assert not study.candidates(dict(signal(), candidate=False), 12)["candidate"]


def test_exhaustion_rank_only_never_vetoes_single_candidate():
    row = dict(signal(), exhaustion=["rsi_fade"], entry_atr=1)
    assert not study.penalty(row, {"vwap": None})
    assert study.penalty(row, {"vwap": 98}) == pytest.approx(.4)
    row["exhaustion"].append("macd_fade")
    other = dict(row, symbol="ZZZ.US", exhaustion=[])
    rank = study.ExhaustionRanking("quality")
    rerank = rank.prepare(FIRST, T, {A: row, "ZZZ.US": other}, {}, 1)
    assert rerank([row, other]) == [other, row]
    assert rerank([row]) == [row]


def test_forward_labels_exclude_signal_and_entry_wicks_and_reject_gaps():
    batch = dict(end=T.isoformat(), published_at=(T + study.GRACE).isoformat(), rows={A: signal()})
    bars = {T + i*MINUTE: {A: prefix(T + (i-1)*MINUTE, 1, 999 if i == 1 else 101)}
            for i in range(1, 62)}
    labels = study.forward(FIRST, [batch], bars)
    fills = [dict(signal_at=T.isoformat(), symbol=A, shares=10, value=1000)]
    stats = study.entry_stats(fills, labels)
    assert stats["15"]["mean_bp"] == pytest.approx(100)
    assert stats["60"]["mfe_bp"] == pytest.approx(110)
    del bars[T + 20*MINUTE]
    assert set(study.forward(FIRST, [batch], bars)[T.isoformat(), A]) == {15}
    batch["published_at"] = (T + MINUTE).isoformat()
    with pytest.raises(ValueError):
        study.forward(FIRST, [batch], bars)


def test_complete_days_paired_without_best():
    days = [dict(results={str(s): {m: dict(net=0 if m == "A" else x) for m in study.MODES}
                          for s in study.SLIPPAGE}) for x in (100, -3, 999)]
    pairs = study.paired(days, [dict(full=True), dict(full=True), dict(full=False)])
    assert pairs["0"]["D"] == dict(days=2, wins=1, delta=97, without_best=-3)


def test_timing_pairs_ignore_switches_and_repeat_entries():
    def fill(n, price, symbol=A):
        return dict(signal_at=(T + n*15*MINUTE).isoformat(), symbol=symbol, shares=2, value=2*price)

    fills = [fill(1, 100), fill(4, 105), fill(0, 99, "B.US")]
    alt = [fill(0, 98), fill(4, 105), fill(0, 98, "C.US")]
    groups = {m: dict(fills=alt if m == "D" else fills) for m in study.MODES}
    labels = {(f["signal_at"], f["symbol"]): {} for f in fills + alt}
    result = study.compare_entries([{"0": groups}], labels)
    assert result["D"]["changed_time"] == result["D"]["earlier"] == result["D"]["cheaper"] == 1
    assert result["D"]["mean_saving_bp"] == pytest.approx(200)
    assert result["D"]["common"] == 1 and result["E"]["changed_time"] == 0
    assert result["D"]["missed"]["60"]["missing"] == 2


def test_replay_separates_cash_and_respects_index_pause_and_original_exit():
    states = {T: {"ready": True, "joint": False}}
    group = {m: study.MomentumArm(base, 0, states, m) for m in "AD"}
    raw = dict(signal(), entry_side="long", spread=10, score_long=60, candidate=False,
               long_ready=True, entry_spreads=dict(B=12, C=9, D=15), trail_long=98)
    rows = {A: study.candidates(raw, 12)}
    for arm in group.values():
        arm.book.session(FIRST)
        arm.inputs = ({T: T}, {}, {})
        arm.minute(T, T, {})
        arm.decide(FIRST, T, T, rows)
        arm.observe(T, 0, A, T + MINUTE, 100)
    assert not group["A"].book.positions and A in group["D"].book.positions
    held = group["D"]
    end = T + 15 * MINUTE
    states[end] = {"ready": True, "joint": True}
    held.inputs[0][end] = end
    new = dict(rows[A], end=end, score_long=45, spread=-5)
    held.decide(FIRST, end, end, {A: new, "B.US": dict(new, symbol="B.US")})
    assert held.book.working[A].reason == "spread_exit"
    assert "B.US" not in held.pending


def test_formal_and_b_agree_through_warmup_and_missing_scores():
    assert base.spread.entry_momentum == "rsi65"
    active = enhanced.Enhanced(base, history()).scores[A]
    baseline = enhanced.Enhanced(base.original_momentum(), history()).scores[A]
    trial = model.EntryScores(base.weights)
    for i, rsi in enumerate([46, 55, 65, 76, 89, 60, 33, 23, 71]):
        raw = bar(i, rsi)
        if i == 3:
            raw["participation"] = nan
        live, test = raw.copy(), raw.copy()
        baseline.update(raw)
        active.update(live)
        trial.update(test)
        expected = test["entry_spreads"]["B"]
        assert live["entry_spread"] == pytest.approx(expected if expected is not None else nan, nan_ok=True)
        for key in ("score_long", "score_short"):
            assert live[key] == pytest.approx(raw[key], nan_ok=True)
    assert "entry_spread" not in raw
    assert base.fixed_baseline().spread.entry_momentum == "original"
    both = base.model_copy(update={"allow_short": True})
    assert type(enhanced.Enhanced(both, history()).scores[A]) is model.Scores


def test_entry_threshold_and_quality_rank_use_new_ema_exit_uses_original():
    signals = enhanced.Signals(base.min_rr, spread=base.spread)
    first = dict(signal(), entry_spread=12)
    second = dict(signal(), symbol="BBB.US", score_long=60, spread=10, entry_spread=13)
    assert signals.update(first, 0) == 0
    assert signals.update(second, 1) == 1
    assert second["spread"] == 10 and not second["spread_exit"]
    first["entry_spread"] = 12.5
    ranking = rank.Ranking("quality")
    rows = {A: first, "BBB.US": second}
    raw = rank.rank_candidates(rows.values(), by_spread=True)
    assert raw == [second, first]
    assert ranking.prepare(FIRST, T, rows, {}, 1)(raw) == raw
    assert ranking.batches[-1]["factors"][A]["edge"] == 12.5
    assert ranking.previous[A]["spread"] == 12.5 and first["spread"] == 17
    held = dict(signal(), score_long=45, entry_spread=1)
    signals.update(held, 2)
    assert held["spread_exit"] and execution.score_exit(base, held) == "spread_exit"


def test_original_ledger_recovery_and_invalid_momentum(tmp_path):
    old = base.original_momentum()
    assert old.config_hash().startswith("c41d9530")
    assert "entry_momentum" not in old.model_dump()["spread"]
    assert old.config_hash() != base.config_hash()
    recovery.BrokerBook(old, tmp_path, FIRST).save()
    assert recovery.historical_book(base, tmp_path, FIRST).binding["config"] == old.config_hash()
    with pytest.raises(recovery.RecoveryError):
        recovery.BrokerBook(base, tmp_path, FIRST)
    rollback = tmp_path / "rollback"
    rollback.mkdir()
    recovery.BrokerBook(base, rollback, FIRST).save()
    assert recovery.historical_book(old, rollback, FIRST).binding["config"] == base.config_hash()
    values = base.model_dump()
    values["spread"]["entry_momentum"] = "D"
    with pytest.raises(ValueError):
        config.Config.model_validate(values)
