"""验证美股波动率研究的样本隔离、归因、缺档和自动收盘复核。"""

import json
from datetime import timedelta
from importlib import import_module

import pytest

from tests.test_asm_pro_us import PACKAGE


study = import_module(f"{PACKAGE}.studies.sizing.volatility_study")
watcher = import_module(f"{PACKAGE}.studies.sizing.volatility_watch")
cycle = import_module(f"{PACKAGE}.studies.spread.spread_cycle_report")


@pytest.fixture
def frozen_config(monkeypatch, tmp_path):
    # 样本外研究绑定原参数，不能把新正式配置当作历史基线。
    values = json.loads(study.DEFAULT_CONFIG.read_text(encoding="utf-8"))
    values.pop("dual_index_pause")
    values["universe"].update(max_symbols=150, ranking="turnover")
    values["min_rr"] = 1.3
    values["spread"].pop("overnight_limits")
    values["spread"].pop("entry_momentum", None)
    values["spread"].update(entry_above=12, ranking="combined")
    path = tmp_path / "frozen.json"
    path.write_text(json.dumps(values), encoding="utf-8")
    monkeypatch.setattr(study, "DEFAULT_CONFIG", path)


def test_holdout_rejects_new_strategy_config():
    with pytest.raises(ValueError, match="冻结基线"):
        study.run()


def test_holdout_starts_after_calibration_and_binds_profile(frozen_config):
    assert study.load_config(study.DEFAULT_CONFIG).config_hash() == study.FROZEN
    history = study.sessions_for(True)
    trial = study.sessions_for(False)
    assert history[-1].close < trial[0].open
    assert [str(s.date) for s in trial] == ["2026-12-21", "2026-12-22", "2026-12-23"]


def test_only_contiguous_closed_sessions_can_enter(tmp_path, monkeypatch):
    monkeypatch.setattr(study, "QUOTES", tmp_path)
    sessions = study.sessions_for(False)
    for session in sessions[::2]:
        study.atomic_json(tmp_path / str(session.date) / "coverage.json",
                          dict(day=str(session.date), checks={"checked": 75}))
    assert study.available(sessions, sessions[0].close) == ([], "waiting_close")
    after = sessions[-1].close + timedelta(hours=1)
    assert study.available(sessions, after) == (sessions[:1], "waiting_archive")
    study.atomic_json(tmp_path / str(sessions[1].date) / "coverage.json",
                      dict(day=str(sessions[1].date), checks={"missing_decision": 75}))
    with pytest.raises(ValueError, match="正式决策"):
        study.available(sessions, after)


def test_incomplete_last_day_rejected_before_any_fill():
    with pytest.raises(ValueError, match="未完整"):
        cycle.replay_groups(None, [(None, dict(batches=[{}], expected=2))], "depth", {}, complete=True)


def test_no_partial_or_historical_result_can_trigger_strategy_change(tmp_path, monkeypatch, frozen_config):
    monkeypatch.setattr(study, "FOLDER", tmp_path)
    monkeypatch.setattr(study, "archive", lambda *args: dict(capture_config=study.FROZEN))
    monkeypatch.setattr(study, "attach_atr", lambda *args: None)
    monkeypatch.setattr(study, "evaluate", lambda *args: dict(scenarios={0: dict(summary=dict(equity_delta=1))}))
    monkeypatch.setattr(study, "available", lambda sessions, now: (sessions[:1], "waiting_close"))
    assert study.run()["positive_excess"] is None
    monkeypatch.setattr(study, "available", lambda sessions, now: (sessions, "complete"))
    assert study.run(calibration=True)["positive_excess"] is None
    assert study.run()["positive_excess"] is True
    monkeypatch.setattr(study, "evaluate", lambda *args: dict(scenarios={0: dict(summary=dict(equity_delta=-1))}))
    assert study.run()["positive_excess"] is False


def test_holdout_rejects_old_capture_config(monkeypatch, frozen_config):
    monkeypatch.setattr(study, "available", lambda sessions, now: (sessions, "complete"))
    monkeypatch.setattr(study, "archive", lambda s, config, *args: dict(capture_config=config.config_hash()))
    with pytest.raises(ValueError, match="采集配置"):
        study.run()


def test_daily_excess_and_concentration_include_losses_and_overnight():
    days = [dict(day="a", equity={5: dict(baseline=101, volatility=105)}),
            dict(day="b", equity={5: dict(baseline=103, volatility=106)})]
    detail = dict(total=dict(delta=3), closed=dict(delta=-1), excluding_best=-3,
                  by_symbol=dict(A=6, B=3, C=1, D=-7))
    reports = dict(baseline=dict(drawdown=.02), volatility=dict(drawdown=.03, attribution=detail))
    m = study.metrics(days, 5, reports, 100)
    assert [d["delta"] for d in m["days"]] == [4, -1]
    assert m["positive_days"] == 1 and m["median_day"] == 1.5
    assert m["excluding_best_day"] == -1 and m["closed_delta"] == -1
    assert m["top_two_share"] == .9 and m["excluding_top_two"] == -6
    detail["by_symbol"]["A"] += 1
    with pytest.raises(ValueError, match="不一致"):
        study.metrics(days, 5, reports, 100)


def test_watch_evaluates_each_prefix_once_and_finishes(tmp_path, monkeypatch):
    monkeypatch.setattr(watcher, "FOLDER", tmp_path)
    sessions = study.sessions_for(False)
    counts = iter([0, 1, 1, 3])
    calls = []
    monkeypatch.setattr(watcher, "now_utc", lambda: sessions[0].open)
    monkeypatch.setattr(watcher, "available", lambda items, now: (items[:next(counts)], "waiting_close"))
    monkeypatch.setattr(watcher.time, "sleep", lambda _: None)

    def run(workers):
        calls.append(workers)
        return dict(covered=[], file="local.json", positive_excess=None,
                    state="complete" if len(calls) == 2 else "waiting_close")

    monkeypatch.setattr(watcher, "run", run)
    watcher.watch(2)
    state = study.load(tmp_path / "watch.json")
    assert state["phase"] == "complete" and not state["trading_enabled"]
    assert calls == [2, 2]


def test_watch_expires_without_manufacturing_returns(tmp_path, monkeypatch):
    monkeypatch.setattr(watcher, "FOLDER", tmp_path)
    monkeypatch.setattr(watcher, "now_utc", lambda: study.sessions_for(False)[-1].close + timedelta(hours=3))
    monkeypatch.setattr(watcher, "available", lambda *args: ([], "waiting_archive"))
    watcher.watch(1)
    state = study.load(tmp_path / "watch.json")
    assert state["phase"] == "incomplete" and "positive_excess" not in state
