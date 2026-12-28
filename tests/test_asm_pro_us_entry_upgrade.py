"""三组入场规则的配对回放，只用合成行情和独立账本。"""

from importlib import import_module

import pytest

from tests.test_asm_pro_us import PACKAGE
from tests.test_asm_pro_us_directions import (
    A, B, FIRST, MINUTE, T, archive, base, batch, candle, cli, inputs, sample,
)


study = import_module(f"{PACKAGE}.studies.spread.entry_upgrade")
rules = study.profiles(base.legacy_universe())
normal = dict(ready=True, joint=False)
weak = dict(ready=True, joint=True)


def test_only_entry_parameters_change():
    assert rules["original"].config_hash().startswith("e4432f2c")
    assert rules["combined"].config_hash().startswith("0c981ca4")
    assert rules["thresholds"].model_copy(update={"dual_index_pause": True}) == rules["combined"]
    assert all(not rule.allow_short and rule.risk == base.risk for rule in rules.values())


@pytest.mark.parametrize("spread,rr,state,expected", [
    (12, 1.5, normal, (False, False, False)),
    (16, 1.3, normal, (True, False, False)),
    (16, 1.5, normal, (True, False, False)),
    (17, 1.4999, normal, (True, False, False)),
    (17, 1.5, normal, (True, True, True)),
    (17, 1.5, weak, (True, True, False)),
    (17, 1.5, dict(ready=False, joint=False), (True, True, True)),
])
def test_strict_spread_inclusive_rr_and_pause(spread, rr, state, expected):
    row = dict(sample(A, "long"), spread=spread, rr_long=rr)
    assert tuple(study.eligible(rule, row, state) for rule in rules.values()) == expected
    assert not any(study.eligible(rule, dict(row, candidate=False), state) for rule in rules.values())
    assert not any(study.eligible(rule, sample(B, "short"), state) for rule in rules.values())


def test_reprice_with_each_accounts_own_rr_rule():
    for name, rule in rules.items():
        arm = study.EntryArm(rule, 0, {T: normal})
        arm.book.session(FIRST)
        arm.inputs = {T: T}, {}, {}
        arm.decide(FIRST, T, T, {A: sample(A, "long")})
        assert A in arm.pending
        # 100.40 对应净 RR 约 1.43，决策合格但新门槛在成交前拒绝。
        arm.observe(T, 0, A, T + MINUTE, 100.4)
        assert (A in arm.book.positions) == (name == "original")


def test_three_accounts_use_next_minute_and_keep_exits_during_pause(monkeypatch, tmp_path):
    later = T + 15 * MINUTE
    bars = {}
    for i in range(17):
        at = T + i * MINUTE
        price = 100 if i < 15 else 101
        bars[at + MINUTE] = {A: candle(at, price, price, price, price, symbol=A),
                             B: candle(at, 100, 100, 100, 100, symbol=B)}
    inputs(monkeypatch, bars)
    monkeypatch.setattr(study, "OUTPUT", tmp_path)
    monkeypatch.setattr(study, "benchmarks", lambda *_: ({T: dict(normal), later: dict(weak)}, {}))
    day = archive(batch(T, sample(A, "long")),
                  batch(later, dict(sample(A, "short", later), candidate=False), sample(B, "long", later)))
    day[1]["binding"] = "test"
    report = study.compare(base, [day])
    result = report["segments"][0]["0"]
    assert result["original"]["entries"] == result["thresholds"]["entries"] == {"long": 2}
    assert result["combined"]["entries"] == {"long": 1}
    for row in result.values():
        assert row["closed"]["trades"] == 1
        assert row["closed_trades"][0]["symbol"] == A
        assert row["closed"]["win_rate"] == 1
        assert row["mean_capital_used"] > 0
    assert report["paired"]["0"]["combined_vs_original"]["days"] == 0
    assert day[1]["batches"][1]["rows"][B]["candidate"]


def test_paired_comparison_excludes_interrupted_day():
    def day(net):
        arms = {name: dict(net=value, max_drawdown=0.01)
                for name, value in zip(rules, (0, 1, net), strict=True)}
        return dict(results={str(cost): arms for cost in study.SLIPPAGE})

    rows = study.paired([day(100), day(3), day(-2)],
                        [dict(full=False), dict(full=True), dict(full=True)])
    assert rows["0"]["combined_vs_original"] == dict(
        days=2, higher_net=1, lower_drawdown=0, net_delta=1, worst_leave_one_out=-2)
    assert rows["0"]["combined_vs_thresholds"]["net_delta"] == -1


def test_upgrade_rejects_incomplete_depth():
    with pytest.raises(SystemExit):
        cli.main(["--entry-upgrade", "--source", "depth", "--start", "2026-12-15", "--end", "2026-12-15"])
