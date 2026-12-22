"""连续分差的离线回放、同一段内的配对比较和排名审计。"""

from collections import Counter, defaultdict
from datetime import datetime
import json

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ..entry.entry_execution import replay_day
from ...market import MINUTE
from ..ranking.rank_study import RankedArm, audit, differences
from ...engine.replay import encode
from ..history.research_stats import attribution, cycles
from .spread_cycle import CycleRanking, MODES, annotate
from .spread_factors import OUTPUT
from .spread_report import distribution, replay_inputs, summarize
from ..ranking.trend_phase import outcome


def label(config, data, bars, source, quotes):
    """整日回放结束后才接触后续行情。保留未通过报价复核及尾盘缺标签的原始顺序。"""
    for batch in data["batches"]:
        end = datetime.fromisoformat(batch["end"])
        for row in batch["rows"]:
            if not row["candidate"]:
                continue
            s = row["symbol"]
            plan = dict(close=row["close"], stop=row["stop_long"], target=row["target_long"])
            status, result = outcome(config, plan, end, s, bars, source, quotes)
            quote = quotes.get((end, s))
            if result and quote != result["price"]:
                raise ValueError("诊断报价与回放时价格不符")
            yield dict(day=data["day"], end=end, published=datetime.fromisoformat(batch["published_at"]),
                       symbol=s, spread=row["spread"],
                       rr=row["rr_long"], quote=quote, status=status, **row["cycle"], **(result or {}))


def paired(pairs):
    """同标的同一段内固定先后两次。不得跳过缺报价的第一次再寻找更有利的配对。"""
    prices, returns, adverse = [], [], []
    for first, later in pairs:
        if first["episode"] != later["episode"] or first["end"] >= later["end"]:
            raise ValueError("配对跨段或时间倒序")
        if first["quote"] and later["quote"]:
            prices.append((later["quote"] / first["quote"] - 1) * 10000)
        if first["status"] == later["status"] == "observed":
            returns.append(later["net_bps"] - first["net_bps"])
            adverse.append(later["mae_bps"] - first["mae_bps"])
    return dict(pairs=len(pairs), later_price_bps=distribution(prices),
                later_net_delta_bps=distribution(returns), later_mae_delta_bps=distribution(adverse))


def grouped(records, key):
    groups = defaultdict(list)
    for row in records:
        groups[key(row)].append(row)
    return {k: summarize(v) for k, v in groups.items()}


def diagnostics(records):
    episodes = defaultdict(list)
    stages = {}
    for row in records:
        episodes[row["episode"]].append(row)
        stages.setdefault((row["episode"], row["phase"]), row)
    first = [group[0] for group in episodes.values()]
    repeat = [(g[0], g[1]) for g in episodes.values() if len(g) > 1]
    fading = [(g[0], stages[g[0]["episode"], "fading"]) for g in episodes.values()
              if g[0]["phase"] != "fading" and (g[0]["episode"], "fading") in stages]
    return dict(candidates=summarize(records), first=summarize(first), repeats=len(records) - len(first),
                streaks=sum(r["streak"] == 1 for r in records),
                first_by_day=grouped(first, lambda r: r["day"]),
                first_by_phase=grouped(first, lambda r: r["phase"]),
                first_by_force=grouped(first, lambda r: r["forces"]),
                first_by_driver=grouped(first, lambda r: r["driver"]),
                first_by_age=grouped(first, lambda r: "unknown" if r["age"] is None else
                                     "start" if r["age"] == 1 else "later"),
                first_per_stage=grouped(stages.values(), lambda r: r["phase"]),
                first_vs_second=paired(repeat), first_vs_fading=paired(fading))


def make_arms(config, slip):
    arms = {}
    for mode in MODES:
        arm = RankedArm(config, slip, "combined")
        arm.rank = CycleRanking(mode)
        arms[mode] = arm
    return arms


def first_outcome(batch, symbol):
    """区分首次候选的账户约束和报价结果，不把同段卖出后重入误作错失机会。"""
    if symbol in batch["filled"]:
        return "already_filled"
    if symbol in batch["rejected"]:
        return batch["rejected"][symbol]
    if symbol not in batch["eligible"]:
        return "held_sold_or_cooldown"
    if symbol in batch["reserved"]:
        return "reserved_unfilled"
    raise ValueError("无法核对首次候选的资金记录")


def results(arms, rows):
    by_signal = {(r["end"], r["symbol"]): r for r in rows}
    first = {r["episode"]: r for r in rows if r["ordinal"] == 1}
    reports = {}
    for mode, arm in arms.items():
        buys = []
        checks = audit(arm)
        batches = {b["end"]: b for b in checks["batches"]}
        for (end, s), fill in arm.buys.items():
            row = by_signal[end, s]
            if fill["at"] <= row["published"]:
                raise ValueError("买入时序不合法")
            initial = first[row["episode"]]
            reference = initial["quote"]
            buys.append(dict(end=end, symbol=s, phase=row["phase"], age=row["age"],
                             first_signal=initial["end"], first_quote=reference,
                             first_outcome=first_outcome(batches[initial["end"]], s),
                             premium_bps=(fill["price"] / reference - 1) * 10000 if reference else None,
                             ordinal=row["ordinal"], **fill))
        # 成交均价与首个报价分开。额外滑点组的 fill.price 仍为送入回放的报价。
        closed = cycles(arm.book.log)
        for trade in closed:
            signal = by_signal[datetime.fromisoformat(trade["signal_at"]), trade["symbol"]]
            trade.update(phase=signal["phase"], attempt="first" if signal["ordinal"] == 1 else "later")
        reports[mode] = dict(arm.report(), buys=buys, audit=checks,
                             later_reasons=dict(Counter(b["first_outcome"] for b in buys if b["ordinal"] > 1)),
                             realized_by_phase=attribution(closed, "phase"),
                             realized_by_attempt=attribution(closed, "attempt"),
                             later_quote_bps=distribution([b["premium_bps"] for b in buys
                                                           if b["ordinal"] > 1 and b["premium_bps"] is not None]),
                             first_entries=sum(b["ordinal"] == 1 for b in buys),
                             entry_phases=dict(Counter(b["phase"] for b in buys)),
                             missing_position_minutes=arm.missing)
    # 使用既有排名研究的对账规则，核对每一批的原始候选、资金预留及成交。
    differences(reports, baseline="baseline")
    base = reports["baseline"]["audit"]["batches"]
    for report in reports.values():
        batches = report["audit"]["batches"]
        report["audit"]["top_changed"] = sum(a["proposed"][0] != b["proposed"][0]
                                               for a, b in zip(base, batches, strict=True))
    return reports


def replay_groups(config, days, source, groups, anchor=None, *, complete=False):
    """所有滑点组依次消费同一事件流，跨日保留各自的仓位及资金。"""
    if complete and any(len(data["batches"]) != data["expected"] for _, data in days):
        raise ValueError("样本外窗口存在未完整采集的交易日")
    arms = [arm for group in groups.values() for arm in group.values()]
    daily, records = [], []
    for session, archive in days:
        data = annotate(archive, config.spread.entry_above)
        if anchor:
            anchor(data)
        inputs, bars, depth = replay_inputs(data, source)
        if complete and max(bars) < session.close - MINUTE:
            raise ValueError("分钟归档未到收盘前最后一分钟")
        for arm in arms:
            arm.inputs = inputs
        report = replay_day(session, data, bars, arms, depth)
        if depth is not None and report["samples"].get(0, 0) != report["candidates"]:
            raise ValueError("存在不可用的卖一报价")
        report["equity"] = {slip: {mode: arm.book.equity for mode, arm in group.items()}
                            for slip, group in groups.items()}
        daily.append(report)
        observed = groups[0]["baseline"].observations
        records.extend(label(config, data, bars, source, observed))
        print(f"{data['day']} 已核验 {report['candidates']} 条候选", flush=True)
    return daily, records


def compare(config, days, source="minute", *, opportunity=False, sizing=False):
    if any(len(data["batches"]) != data["expected"] for _, data in days[:-1]):
        raise ValueError("禁止跨断流日接续账户")
    factory, prefix, anchor = make_arms, "cycle", None
    if sizing:
        from .opportunity import anchor
        from ..sizing.sizing_study import make_trials, review

        factory, prefix = make_trials, "sizing"
    elif opportunity:
        from .opportunity import anchor, make_trials, review

        factory, prefix = make_trials, "opportunity"
    base, stress = (factory(config, slip) for slip in (0, 5))
    daily, records = replay_groups(config, days, source, {0: base, 5: stress}, anchor)
    for day in daily:
        day["equity"] = day["equity"][0]
    report = dict(config=config.config_hash(), source=source, trading_enabled=False, daily=daily,
                  results=results(base, records), stress=results(stress, records),
                  diagnostic=diagnostics(records), observations=records)
    if opportunity or sizing:
        for key, trials in (("results", base), ("stress", stress)):
            review(report[key], trials, records)
    path = OUTPUT / f"{prefix}_{daily[0]['day']}_{daily[-1]['day']}_{source}.json"
    atomic_json(path, json.loads(encode(report)))
    for mode, result in report["results"].items():
        print(mode, result["entries"], round(result["equity_change"], 2),
              round(result["closed"]["net"], 2), round(report["stress"][mode]["equity_change"], 2),
              result["audit"]["filled_changed"])
    return report
