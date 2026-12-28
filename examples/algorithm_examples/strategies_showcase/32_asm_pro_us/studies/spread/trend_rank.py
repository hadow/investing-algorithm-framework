"""固定美股 RSI65 正式候选，只在账户可买集合中比较单个趋势因子的排序价值。"""

from collections import Counter
from datetime import datetime
from functools import partial
import json
from math import fsum, isclose

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ...engine.replay import encode
from ...market import MINUTE
from ...strategy.intraday_rank import Ranking, percentile
from . import momentum
from .allocation import AllocationArm
from .cash_reserve import contributions, opportunity
from .direction_data import OUTPUT
from .directions import SLIPPAGE, simulate
from .execution_study import execution_inputs, verify_baseline
from .rank_inputs import FACTORS
from .trend_study import measure_day, stability


MODES = ("A", *FACTORS)
CAPACITY = ("insufficient_cash", "portfolio_risk_limit")


def prioritize(ranked, factor):
    """按分差、净 RR、单个趋势因子的等权百分位排序。同分保留正式顺序。"""
    if factor == "A" or len(ranked) < 2:
        return ranked
    if factor not in FACTORS:
        raise ValueError("未知候选排名因子")
    return weighted_order(ranked, [r["rank_inputs"][factor] for r in ranked], 1, 3)


def weighted_order(ranked, values, numerator, denominator):
    """趋势权重为分数，分差和净 RR 均分剩余权重。并列沿用正式次序。"""
    if len(values) != len(ranked) or not 0 < numerator < denominator:
        raise ValueError("排名因子或权重无效")
    if len({v for v in values if v is not None}) < 2:
        return ranked
    trend = percentile(values, True)
    spread = percentile([r.get("entry_spread", r["spread"]) for r in ranked], True)
    rr = percentile([r["rr_long"] for r in ranked], True)
    scores = [(denominator - numerator) * (a + b) + 2 * numerator * c
              for a, b, c in zip(spread, rr, trend, strict=True)]
    order = sorted(range(len(ranked)), key=scores.__getitem__, reverse=True)
    return [ranked[i] for i in order]


class TrendRanking(Ranking):
    def __init__(self, mode, ranker=prioritize):
        super().__init__("quality")
        self.factor = mode
        self.ranker = ranker

    def prepare(self, session, end, rows, *args, **kwargs):
        formal = super().prepare(session, end, rows, *args, **kwargs)

        def order(eligible):
            original = formal(eligible)
            if len(original) < 2:
                return original
            ranked = self.ranker(original, self.factor)
            batch = self.batches[-1]
            batch["formal_order"] = batch["order"]
            batch["order"] = [r["symbol"] for r in ranked]
            batch["changed"] = batch["formal_order"] != batch["order"]
            return ranked

        return order


class RankArm(AllocationArm):
    def __init__(self, config, slip, states, mode, ranker=prioritize):
        super().__init__(config, slip, states, "current")
        self.rank = TrendRanking(mode, ranker)

    def result(self):
        result = super().result()
        trades = contributions(self.book)
        if not isclose(fsum(t["net"] for t in trades), result["net"], abs_tol=1e-6):
            raise ValueError("逐笔持仓贡献与组合净收益不符")
        # 只有账本明确以资金或总风险额度拒绝时，才计入预算不足的子集。
        blocked = [dict(signal=e["signal_at"], symbol=e["symbol"], reason=e["reason"])
                   for e in self.book.log if e["kind"] == "risk_rejected" and e["reason"] in CAPACITY]
        batches = self.rank.batches
        result.update(cycles=trades, blocked=blocked, signals=sum(len(b["raw"]) for b in batches),
                      contests=sum(len(b["eligible"]) >= 2 for b in batches),
                      changed_batches=sum(b.get("changed", False) for b in batches))
        return result


def budget_cost(base, trial):
    """只计算对照中实际成交的周期。错过盈利、避开亏损分别统计，不能推测未成交回报。"""
    rejected = {(r["signal"], r["symbol"]): r["reason"] for r in trial["blocked"]}
    missed = [t for t in base["cycles"] if (t["signal"], t["symbol"]) in rejected]
    return dict(count=len(missed), profit=fsum(t["net"] for t in missed if t["net"] > 0),
                avoided_loss=-fsum(t["net"] for t in missed if t["net"] < 0),
                net=fsum(t["net"] for t in missed),
                reasons=dict(Counter(rejected[t["signal"], t["symbol"]] for t in missed)))


def aggregate(segments, anchors, labels, capital, *, modes=MODES):
    totals = momentum.aggregate(segments, labels, modes=modes)
    strong = {k for k, r in anchors.items() if r["strong"]}
    for slip, group in totals.items():
        base = None
        for mode in modes:
            arms = [seg[slip][mode] for seg in segments]
            row = group[mode]
            if row["signals"] != group["A"]["signals"]:
                raise ValueError("排名改变了正式信号数量")
            cycles = [t for a in arms for t in a["cycles"]]
            blocked = [r for a in arms for r in a["blocked"]]
            trial = dict(net=row["net"], cycles=cycles, blocked=blocked)
            if mode == "A":
                base = trial
            captured = [t for t in cycles if (t["signal"], t["symbol"]) in strong]
            used = capital * fsum(a["mean_capital_used"] * a["minutes"] for a in arms)
            row.update(
                contests=sum(a["contests"] for a in arms), blocked=len(blocked),
                small=sum(a["small_fills"] for a in arms),
                # 按实际占用的美元分钟归一至 390 分钟，便于比较资金效率，不作年化推断。
                capital_day_bp=390 * 10000 * row["net"] / used if used else None,
                captured=len(captured), capture_rate=len(captured) / len(strong) if strong else None,
                strong_net=fsum(t["net"] for t in captured),
                opportunity=opportunity(base, trial), budget_missed=budget_cost(base, trial),
                budget_added=budget_cost(trial, base))
    return totals


def compare(config, days, reference=None):
    days, states, audit = execution_inputs(config, days)
    batches, labels, anchors = {}, {}, {}
    availability = Counter()
    for session, data in days:
        audit[data["day"]]["rank_binding"] = data.get("rank_binding")
        batches[session.date] = data["batches"]
        for batch in data["batches"]:
            end = datetime.fromisoformat(batch["end"])
            state = states[end]
            if end >= session.close - 15 * MINUTE or state["ready"] and state["joint"]:
                continue
            for row in batch["rows"].values():
                if row["candidate"]:
                    availability.update(k for k in FACTORS if row["rank_inputs"][k] is not None)

    def measure(session, bars):
        # 固定 A 组资格，所有组共用每个股票日的首个机会。后验标签仅在封账后生成。
        measure_day(session, batches[session.date], bars, states, labels, anchors)

    def accounts(cfg):
        return {str(s): {m: RankArm(cfg, s, states, m) for m in MODES} for s in SLIPPAGE}

    report = simulate(config, days, factory=accounts, pairing=partial(momentum.paired, modes=MODES),
                      after_day=measure)
    totals = aggregate(report["segments"], anchors, labels, config.risk.initial_cash_usd)
    report.update(inputs=audit, totals=totals, availability=dict(availability),
                  cohort=dict(first=len(anchors), complete=sum(r["strong"] is not None for r in anchors.values()),
                              strong=sum(bool(r["strong"]) for r in anchors.values())),
                  verified_accounts=verify_baseline(report, reference, baseline="A") if reference else 0)
    report["stability"] = stability(report, modes=MODES)
    target = OUTPUT / f"{days[0][0].date}_{days[-1][0].date}_trend_rank.json"
    atomic_json(target, json.loads(encode(report)))
    print("0、5、10 bp 分段净收益 / 最差段回撤 / 强趋势捕获数 / 利用率，稳定性筛选")
    for mode in MODES:
        print(mode, "  ".join(f"{r['net']:+.2f} / {r['worst_drawdown']:.3%} / {r['captured']}"
                              f" / {r['utilization']:.2%}" for r in (g[mode] for g in totals.values())),
              report["stability"][mode]["qualified"])
    print("候选排名报告", target)
    return report
