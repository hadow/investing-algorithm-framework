"""冻结美股波动率仓位方案，只用收盘后归档核验，不接入券商。"""

import argparse
from datetime import date
import json
from math import fsum, isclose
from statistics import median

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ...config import load_config
from ..entry.entry_quotes import OUTPUT as QUOTES, load
from ...market import xnys_sessions
from ..spread.opportunity import anchor, attach_atr
from ...paths import DEFAULT_CONFIG
from ...data.quotes import now_utc
from ...engine.replay import encode
from .sizing_study import SizingArm, review
from ..spread.spread_cycle_report import replay_groups, results
from ..spread.spread_factors import OUTPUT, archive


# 冻结上阶段研究配置和原有只读采集计划中尚未观察的三天，避免事后选择起止日。
FROZEN = "e4432f2c0d9b1c510d56c7ef688cbfee52c90122bb64a8514320c614bbe8e38a"
HISTORY = (date(2026, 12, 17), date(2026, 12, 18))
HOLDOUT = (date(2026, 12, 21), date(2026, 12, 23))
SLIPS = (0, 2, 5, 10)
MODES = ("baseline", "volatility")
FOLDER = OUTPUT / "volatility"


def sessions_for(calibration):
    return list(xnys_sessions(*(HISTORY if calibration else HOLDOUT)).values())


def available(sessions, now):
    """只取连续完成的前缀。不能跳过缺失日再沿用此前的账户。"""
    ready = []
    for session in sessions:
        if now <= session.close:
            return ready, "waiting_close"
        path = QUOTES / str(session.date) / "coverage.json"
        if not path.is_file():
            return ready, "waiting_archive"
        info = load(path)
        if info["day"] != str(session.date) or not info["checks"].get("checked"):
            raise ValueError(f"{session.date} 采集未取得正式决策")
        ready.append(session)
    return ready, "complete"


def metrics(daily, slip, arms, initial):
    # 逐日盯市包含隔夜仓位，当日超额以各自前一日权益作差，不能每天重置资金。
    last = dict.fromkeys(MODES, initial)
    changes = []
    for day in daily:
        current = day["equity"][slip]
        pnl = {key: current[key] - last[key] for key in MODES}
        changes.append(dict(day=day["day"], **pnl, delta=pnl["volatility"] - pnl["baseline"]))
        last = current
    values = [row["delta"] for row in changes]
    detail = arms["volatility"]["attribution"]
    total = detail["total"]["delta"]
    symbols = detail["by_symbol"]
    if (not isclose(fsum(values), total, abs_tol=1e-6)
            or not isclose(fsum(symbols.values()), total, abs_tol=1e-6)):
        raise ValueError("逐日或个股贡献与账户权益不一致")
    # 集中度分母用全部正贡献，避免正负相抵使占比超过 100%。
    gainers = sorted(((s, v) for s, v in symbols.items() if v > 0), key=lambda p: (-p[1], p[0]))
    gains = fsum(v for _, v in gainers)
    top = fsum(v for _, v in gainers[:2])
    return dict(days=changes, positive_days=sum(v > 0 for v in values),
                median_day=median(values), excluding_best_day=total - max(0, max(values)),
                equity_delta=total, closed_delta=detail["closed"]["delta"],
                top_two=dict(gainers[:2]), top_two_share=top / gains if gains else None,
                excluding_best=detail["excluding_best"], excluding_top_two=total - top,
                drawdown_delta=arms["volatility"]["drawdown"] - arms["baseline"]["drawdown"])


def evaluate(config, days):
    groups = {slip: {mode: SizingArm(config, slip, mode) for mode in MODES} for slip in SLIPS}
    daily, records = replay_groups(config, days, "depth", groups, anchor, complete=True)
    scenarios = {}
    for slip, arms in groups.items():
        reports = results(arms, records)
        review(reports, arms, records)
        summary = metrics(daily, slip, reports, config.risk.capital)
        scenarios[slip] = dict(summary=summary, results=reports)
        print(f"每边 {slip} bp，权益差 {summary['equity_delta']:+.2f}，"
              f"已平仓差 {summary['closed_delta']:+.2f}，"
              f"剔除前两只 {summary['excluding_top_two']:+.2f}", flush=True)
    return dict(daily=daily, scenarios=scenarios, observations=records)


def run(calibration=False, workers=4):
    config = load_config(DEFAULT_CONFIG)
    if config.config_hash() != FROZEN:
        raise ValueError("正式配置与冻结基线不符，不得混用")
    sessions = sessions_for(calibration)
    ready, state = available(sessions, now_utc())
    kind = "calibration" if calibration else "holdout"
    report = dict(config=FROZEN, kind=kind, state=state, source="depth", trading_enabled=False,
                  window=[str(s.date) for s in sessions], covered=[str(s.date) for s in ready],
                  positive_excess=None)
    if ready:
        baseline = config.fixed_baseline()
        days = []
        for session in ready:
            data = archive(session, baseline, workers, False)
            allowed = (FROZEN, baseline.config_hash()) if calibration else (FROZEN,)
            if data["capture_config"] not in allowed:
                raise ValueError(f"{session.date} 采集配置不匹配")
            attach_atr(data, session, baseline, workers)
            days.append((session, data))
        report.update(evaluate(config, days))
        if not calibration and state == "complete":
            # 仅标记样本外相对净收益方向。研究进程无权写入交易配置或操作账户。
            report["positive_excess"] = report["scenarios"][0]["summary"]["equity_delta"] > 1e-6
        path = FOLDER / f"{kind}_{ready[0].date}_{ready[-1].date}.json"
        atomic_json(path, json.loads(encode(report)))
        report["file"] = path.name
    print(f"{kind} {state}，完整交易日 {len(ready)}/{len(sessions)}", flush=True)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(prog="cli.py volatility-study", description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--calibration", action="store_true", help="仅核验旧样本，不计入样本外")
    mode.add_argument("--watch", action="store_true", help="等候既有采集器收盘归档后自动复核")
    parser.add_argument("--workers", type=int, choices=range(1, 9), default=4)
    args = parser.parse_args(argv)
    try:
        if args.watch:
            from .volatility_watch import watch

            return watch(args.workers)
        return run(args.calibration, args.workers)
    except (OSError, ValueError, KeyError) as exc:
        parser.error(str(exc))
