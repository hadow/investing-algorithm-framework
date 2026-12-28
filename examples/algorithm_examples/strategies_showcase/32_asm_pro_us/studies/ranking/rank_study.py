"""日内候选排名的离线对照。账户回放与事后首选比较分开。"""

import argparse
from collections import defaultdict
from datetime import date, datetime
import json
from statistics import fmean

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ..entry import entry_quotes, entry_timing
from ...config import load_config
from ..entry.entry_execution import Arm, replay_day, visible_minutes
from ...engine.execution import Execution
from ...strategy.intraday_rank import Ranking
from ...market import xnys_sessions
from ...paths import DEFAULT_CONFIG, DIRECTORY, ROOT
from .phase_data import archive
from ..entry.probe_execution import CappedTrial
from ..entry.probe_study import attribution
from ...engine.replay import encode
from .trend_phase import outcome


OUTPUT = ROOT / "resources" / "intraday-rank"
# 保留原排名研究的四组口径，新增优先级在 entry_risk 中独立验证。
MODES = ("close", "price", "trend", "combined")


def remember(plans, end, rows):
    for symbol, row in rows.items():
        if row["candidate"]:
            plans[end, symbol] = dict(close=row["close"], stop=row["stop_long"],
                                      target=row["target_long"])


def diagnostic(arm, bars, source, batch, symbol):
    """成交价位置和一小时表现分别标注，尾盘缺标签不能抹去已收到的报价。"""
    end = batch["end"]
    status, data = outcome(arm.book.config, arm.plans[end, symbol], end, symbol,
                           bars, source, arm.observations)
    item = dict(symbol=symbol, status=status, **(data or {}))
    price = data["price"] if data else arm.observations.get((end, symbol))
    if status in ("observed", "incomplete") and price:
        item["price"] = price
        for key in ("opening", "vwap"):
            value = batch["factors"][symbol][key]
            if value:
                item[key + "_bps"] = (price / value - 1) * 10000
    return item


def first_choice(arm, bars, source):
    """不受账户占用影响的第一名比较。无论事后结果如何都保留原选中对象。"""
    pairs = []
    for batch in arm.rank.batches:
        before, after = batch["raw"][0], batch["proposed"][0]
        if before == after:
            continue
        pairs.append(dict(end=batch["end"], base=diagnostic(arm, bars, source, batch, before),
                          new=diagnostic(arm, bars, source, batch, after)))
    result = dict(changes=len(pairs), pairs=pairs)
    for key in ("net_bps", "mae_bps", "opening_bps", "vwap_bps"):
        differences = [p["new"][key] - p["base"][key] for p in pairs
                       if key in p["base"] and key in p["new"]]
        result[key] = dict(n=len(differences), mean=fmean(differences) if differences else None)
    return result


def audit(arm):
    """分别统计名次变化、实际预留、名额竞争和报价复核后的成交。"""
    intents, rejects, fills = (defaultdict(dict) for _ in range(3))
    peak_held, peak_plan = 0, 0.0
    for e in arm.book.log:
        if e.get("fill_qty"):
            peak_held = max(peak_held, len(e["account"]["positions"]))
        if "signal_at" not in e:
            continue
        end = datetime.fromisoformat(e["signal_at"])
        symbol = e["symbol"]
        if e["kind"] == "intent":
            intents[end][symbol] = e["cap"]
            if "remaining_risk" in e:
                if (e["planned_risk"] > e["remaining_risk"] + 1e-8
                        or e["planned_cash"] > e["entry_cash"] + 1e-8):
                    raise ValueError("计划超出组合风险或现金上限")
                peak_plan = max(peak_plan, e["position_risk"] + e["pending_risk"] + e["planned_risk"])
        elif e["kind"] == "risk_rejected":
            rejects[end][symbol] = e["reason"]
        elif e.get("fill_qty") and e["side"] == "buy":
            fills[end][symbol] = fills[end].get(symbol, 0) + e["fill_qty"]
    batches = []
    for b in arm.rank.batches:
        end = b["end"]
        limited = any(v in ("position_limit", "no_capacity", "insufficient_cash",
                            "portfolio_risk_limit") for v in rejects[end].values())
        batches.append(dict(b, reserved=intents[end], rejected=rejects[end], filled=fills[end],
                            contested=bool(intents[end] and limited)))
    return dict(batches=batches, peak_held=peak_held, peak_planned_risk=peak_plan,
                raw_multi=sum(len(b["raw"]) > 1 for b in batches),
                raw_changed=sum(b["raw"] != b["proposed"] for b in batches),
                eligible_multi=sum(len(b["eligible"]) > 1 for b in batches),
                eligible_changed=sum(b["eligible"] != b["order"] for b in batches),
                contested=sum(b["contested"] for b in batches))


def differences(group, *, baseline="close"):
    base = group[baseline]["audit"]["batches"]
    for report in group.values():
        checks = list(zip(base, report["audit"]["batches"], strict=True))
        if any(b["end"] != v["end"] or b["raw"] != v["raw"] for b, v in checks):
            raise ValueError("各组的原始候选不一致")
        for field in ("reserved", "filled"):
            report["audit"][field + "_changed"] = sum(b[field] != v[field] for b, v in checks)


class HistoryArm(CappedTrial):
    source = "close"

    def __init__(self, config, slip, mode):
        super().__init__(config, slip)
        self.rank = Ranking(mode)
        self.bars, self.plans, self.observations = {}, {}, {}

    def match(self, bars):
        super().match(bars)
        self.bars[next(iter(bars.values())).end] = bars

    def decide(self, at, rows, session, formal):
        if not formal:
            raise ValueError("排名仅适用于正式决策")
        rerank = self.rank.prepare(session, at, rows, self.bars, 5)
        remember(self.plans, at, rows)
        super().decide(at, rows, session, formal, rerank=rerank)

    def report(self):
        return dict(super().report(), audit=audit(self),
                    first_choice=first_choice(self, self.bars, "history"))


def trials(config, slip):
    return {mode: HistoryArm(config, slip, mode) for mode in MODES}


def history():
    root = ROOT.parent / "28_anchored_session_vwap"
    report = entry_timing.run(root / "resources/three-month-2026-12-04",
                              ROOT.parent / "31_supertrend_rsi_adaptive",
                              root / "universe_candidates.csv", skip_final=True, factory=trials)
    for window in report["results"].values():
        for group in window.values():
            differences(group)
    return report


class RankedArm(Arm):
    def __init__(self, config, slip, mode):
        super().__init__(config, False)
        self.rank = Ranking(mode)
        self.execution = Execution(self.book, slippage_bps=slip)
        self.plans, self.observations = {}, {}
        self.missing = 0

    def decide(self, session, end, at, rows):
        cutoffs, bars, revisions = self.inputs
        rerank = self.rank.prepare(session, end, rows, bars, 1, revisions, cutoffs[end])
        remember(self.plans, end, rows)
        super().decide(session, end, at, rows, rerank=rerank)

    def minute(self, end, at, bars):
        self.missing += len(self.book.positions.keys() - bars.keys())
        super().minute(end, at, bars)

    def observe(self, end, offset, symbol, at, price, size=None):
        if offset == 0:
            self.observations[end, symbol] = price
        super().observe(end, offset, symbol, at, price, size)


def compare(arms, bars, source):
    result = {}
    base = entry_timing.entries(arms["close"])
    for mode, arm in arms.items():
        detail = audit(arm)
        for batch in detail["batches"]:
            if batch["contested"]:
                batch["observations"] = [diagnostic(arm, bars, source, batch, s)
                                         for s in batch["order"]]
        result[mode] = dict(arm.report(), audit=detail, trades=attribution(arm, base),
                            missing_position_minutes=arm.missing,
                            first_choice=first_choice(arm, bars, source))
    differences(result)
    return result


def pool(start, end, sources, workers, refresh, *, dynamic=False):
    active = load_config(DEFAULT_CONFIG)
    baseline = active.fixed_baseline()
    config = active if dynamic else baseline
    groups = {src: {slip: {mode: RankedArm(config, slip, mode) for mode in MODES}
                    for slip in (0, 5)} for src in sources}
    days, minutes = defaultdict(list), {}
    for session in xnys_sessions(start, end).values():
        day = str(session.date)
        folder = DIRECTORY / day
        official = archive(session, baseline, workers, refresh)
        published = {datetime.fromisoformat(b["end"]): datetime.fromisoformat(b["published_at"])
                     for b in official["batches"]}
        reports = [entry_quotes.load(p) for p in sorted((folder / "decisions").glob("*.json"))]
        cutoffs = {datetime.fromisoformat(b["end"]): datetime.fromisoformat(b["paper_cutoff"])
                   for b in reports}
        # 排名在收盘决策截止时冻结。成交和保护沿用此前的实际发布时钟。
        revisions = {}
        visible = visible_minutes(folder, entry_quotes.load, cutoffs, revisions)
        bars = visible_minutes(folder, entry_quotes.load, published, {})
        if not bars:
            raise ValueError("缺少分钟归档")
        minutes.update(bars)
        for src, group in groups.items():
            depth = (entry_quotes.depth_records(entry_quotes.OUTPUT / day / "depth", official)
                     if src == "depth" else None)
            for slip, arms in group.items():
                for arm in arms.values():
                    arm.inputs = cutoffs, visible, revisions
                report = replay_day(session, official, bars, list(arms.values()), depth)
                if not slip:
                    days[src].append(report)
    result = {src: dict(days=days[src], results={slip: compare(arms, minutes, src)
                                                 for slip, arms in group.items()})
              for src, group in groups.items()}
    return dict(config=config.config_hash(), sources=result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sample", choices=("history", "pool", "depth", "latest"))
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--dynamic", action="store_true", help="在全池回放中使用当前组合风险预算")
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("并行数必须为正")
    if args.sample == "history":
        if args.dynamic:
            parser.error("动态持仓对照需要全池行情")
        report = history()
    else:
        first, last, sources = {
            "pool": (15, 16, ("minute",)), "depth": (17, 18, ("depth",)),
            "latest": (18, 18, ("minute", "depth")),
        }[args.sample]
        report = pool(date(2026, 12, first), date(2026, 12, last),
                      sources, args.workers, args.refresh, dynamic=args.dynamic)
    suffix = "-dynamic" if args.dynamic else ""
    path = OUTPUT / f"{args.sample}{suffix}.json"
    atomic_json(path, json.loads(encode(report)))
    print(path)


if __name__ == "__main__":
    main()
