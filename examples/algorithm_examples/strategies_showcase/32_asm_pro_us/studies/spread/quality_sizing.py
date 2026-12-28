"""仅离线研究五维候选质量与仓位。因子在账户筛选前冻结，后验收益不回流。"""

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime
import json
from math import isclose, isfinite, fsum
from statistics import fmean, median

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ...engine.ledger import Ledger
from ...engine.replay import encode
from ...market import MINUTE
from ...strategy.intraday_rank import Ranking, percentile
from ...strategy.space import Levels
from ..entry.entry_execution import GRACE
from .allocation import AllocationArm, profiles
from .cash_reserve import contributions, opportunity
from .direction_data import OUTPUT
from .directions import SLIPPAGE, simulate
from .holding_data import prepare


MODES = ("current", "share15", "uniform", "graded", "continuous", "reverse")
GRADES = {"S": 15, "A": 12, "M": 10, "B": 8, "C": 5}
DIMENSIONS = {
    "spread": ("edge",), "rr": ("net_rr",), "price": ("vwap_excess", "open_excess"),
    "persistence": ("breakout", "spread_change"), "volume": ("rvol", "volume_change"),
}


def grade(p):
    if p == .5:
        return "M"
    if p >= .75:
        return "S"
    if p <= .25:
        return "C"
    return "A" if p > .5 else "B"


def quality(factors):
    """各维等权。并列取平均名次，缺测和单候选中性，不利用代码打破质量平局。"""
    symbols = list(factors)
    values = {s: {} for s in symbols}
    for name, columns in DIMENSIONS.items():
        parts = []
        for column in columns:
            data = [factors[s].get(column) for s in symbols]
            clean = [x if x is not None and isfinite(x) else None for x in data]
            parts.append(percentile(clean, name != "price"))
        for idx, symbol in enumerate(symbols):
            values[symbol][name] = sum(p[idx] for p in parts) / len(parts)
    scores = [sum(values[s].values()) / len(DIMENSIONS) for s in symbols]
    return {s: dict(score=float(score), rank=float(p), grade=grade(p),
                    dimensions={k: float(v) for k, v in values[s].items()})
            for s, score, p in zip(symbols, scores, percentile(scores, True), strict=True)}


def weight(mode, point):
    """百分数。每 1% 目标市值对应最多 0.02% 预算风险。"""
    if mode in ("current", "share15"):
        return 15
    if mode == "uniform":
        return 10
    if mode == "graded":
        return GRADES[point["grade"]]
    if mode in ("continuous", "reverse"):
        p = point["rank"]
        return 5 + 10 * (p if mode == "continuous" else 1 - p)
    raise ValueError("未知质量分配模式")


@dataclass(frozen=True)
class WeightedLevels(Levels):
    weight_pct: float = 15

    def review(self, config, equity, cash, **options):
        # 仅本次单股计算使用更小的上限。账本仍按完整净值、原组合风险和最低规模复核。
        if not 5 <= self.weight_pct <= 15:
            raise ValueError("目标仓位越界")
        risk = config.risk
        local = risk.model_copy(update=dict(
            max_position_weight=min(risk.max_position_weight, self.weight_pct / 100),
            risk_per_trade=min(risk.risk_per_trade, self.weight_pct / 5000),
        ))
        return super().review(config.model_copy(update={"risk": local}), equity, cash, **options)


class QualityRanking(Ranking):
    def __init__(self, book):
        super().__init__("quality")
        self.book = book

    def prepare(self, session, end, rows, bars, step, revisions=None, cutoff=None, **kwargs):
        rerank = super().prepare(session, end, rows, bars, step, revisions, cutoff, **kwargs)
        factors = self.batches[-1]["factors"] if self.batches and self.batches[-1]["end"] == end else {}
        points = quality({s: dict(f, rvol=rows[s]["rvol"]) for s, f in factors.items()})
        # 技术候选集在持仓、冷却、同期卖出等账户过滤前确定。保留正式排名函数。
        self.book.points[end] = points
        return rerank


class QualityLedger(Ledger):
    def reserve_ranked(self, candidates, at, equity):
        weighted = []
        for candidate in candidates:
            point = self.points[candidate.end][candidate.symbol]
            if self.mode not in ("current", "share15"):
                levels = candidate.levels
                adjusted = WeightedLevels(levels.entry, levels.stop, levels.target,
                                          weight(self.mode, point), direction=levels.direction)
                candidate = replace(candidate, levels=adjusted)
            weighted.append(candidate)
        yield from super().reserve_ranked(weighted, at, equity)


def by_grade(rows):
    result = {}
    for name in GRADES:
        group = [r for r in rows if r["grade"] == name]
        values = [r["net"] / r["value"] for r in group]
        total = fsum(r["value"] for r in group)
        net = fsum(r["net"] for r in group)
        result[name] = dict(n=len(group), capital=total, net=net,
                            weighted=net / total if total else None,
                            mean=fmean(values) if values else None,
                            median=median(values) if values else None,
                            win_rate=sum(v > 0 for v in values) / len(values) if values else None)
    return result


class QualityArm(AllocationArm):
    ledger_class = QualityLedger

    def __init__(self, config, slip, states, mode):
        super().__init__(config, slip, states, "current")
        self.book.points = {}
        self.book.mode = mode
        self.rank = QualityRanking(self.book)

    def result(self):
        result = super().result()
        trades = contributions(self.book)
        fills = {(f["symbol"], f["signal_at"]): f for f in result["fills"]}
        for row in trades:
            s, stamp = row["symbol"], row["signal"]
            point = self.book.points[datetime.fromisoformat(stamp)][s]
            row.update(grade=point["grade"], rank=point["rank"], weight=weight(self.book.mode, point),
                       value=fills[s, stamp]["value"])
        if not isclose(fsum(t["net"] for t in trades), result["net"], abs_tol=1e-6):
            raise ValueError("分级盈亏与组合不符")
        result.update(cycles=trades, grades=by_grade(trades),
                      small_share=result["small_fills"] / len(trades) if trades else None)
        # 仅保留一份全候选快照供回放后检验。后续测量不读取账户交易结果。
        if self.book.mode == "share15" and not self.execution.slip:
            result["points"] = {end.isoformat(): v for end, v in self.book.points.items() if v}
        return result


def forward(session, batches, bars):
    """当日所有账户封账后才读未来标签。只比较正盘同日且端点完整的批次。"""
    result = {}
    for batch in batches:
        end = datetime.fromisoformat(batch["end"])
        first = end + MINUTE
        if datetime.fromisoformat(batch["published_at"]) >= first:
            raise ValueError("决策迟于首个价格代理")
        outcomes = result[batch["end"]] = {}
        for s, row in batch["rows"].items():
            if not row["candidate"]:
                continue
            def visible(stamp):
                bar = bars.get(stamp, {}).get(s)
                if (bar and stamp <= session.close and bar.end == stamp
                        and bar.available_at <= stamp + GRACE):
                    return bar.close
                return None

            entry = visible(first)
            observations = outcomes[s] = {}
            for minutes in (30, 60):
                exit_price = visible(first + minutes * MINUTE)
                if entry and exit_price:
                    observations[str(minutes)] = exit_price / entry - 1
    return result


def diagnostics(independent, labels):
    """逐信号等权及同批首尾组配对。候选可能重复出现，不能当作独立持仓。"""
    result = {}
    for horizon in ("30", "60"):
        returns = defaultdict(list)
        gaps = defaultdict(list)
        total = 0
        for day in independent:
            points = day["results"]["0"]["share15"]["points"]
            for end, batch in points.items():
                total += len(batch)
                groups = defaultdict(list)
                for symbol, point in batch.items():
                    value = labels[end][symbol].get(horizon)
                    if value is not None:
                        groups[point["grade"]].append(value)
                        returns[point["grade"]].append(value)
                if groups["S"] and groups["C"]:
                    gaps[day["day"]].append(fmean(groups["S"]) - fmean(groups["C"]))
        pairs = [x for group in gaps.values() for x in group]
        result[horizon] = dict(
            candidates=total, measured=sum(map(len, returns.values())),
            grades={g: dict(n=len(returns[g]), mean=fmean(returns[g]) if returns[g] else None,
                            median=median(returns[g]) if returns[g] else None) for g in GRADES},
            paired_batches=len(pairs), top_minus_bottom=fmean(pairs) if pairs else None,
            top_wins=sum(x > 0 for x in pairs), daily={k: fmean(v) for k, v in gaps.items()},
        )
    return result


def paired(independent, coverage):
    complete = [day["results"] for day, c in zip(independent, coverage, strict=True) if c["full"]]
    output = {}
    for cost in map(str, SLIPPAGE):
        refs = output[cost] = {}
        for ref in ("current", "share15", "uniform", "reverse"):
            refs[ref] = {}
            for mode in ("graded", "continuous"):
                pairs = [(d[cost][mode], d[cost][ref]) for d in complete]
                diffs = [a["net"] - b["net"] for a, b in pairs]
                refs[ref][mode] = dict(
                    days=len(diffs), higher_net=sum(x > 0 for x in diffs),
                    lower_drawdown=sum(a["max_drawdown"] < b["max_drawdown"] for a, b in pairs),
                    delta=fsum(diffs) if diffs else None,
                    without_best=fsum(diffs) - max(diffs) if len(diffs) > 1 else None,
                )
    return output


def compare(config, days):
    if (config.allow_short or not config.dual_index_pause or not config.spread
            or config.min_rr != 1.3 or config.spread.entry_above != 12 or config.spread.ranking != "quality"
            or not config.overnight_limits or config.overnight_limits.trail != "signal"
            or config.risk.allocation or config.risk.max_position_weight != .15
            or config.risk.risk_per_trade != .003 or not config.risk.max_portfolio_risk):
        raise ValueError("质量仓位研究要求现行美股多头基准、单股 15% 和单笔风险 0.3%")
    days = [(s, dict(d, batches=[dict(b, rows=dict(b["rows"])) for b in d["batches"]]))
            for s, d in days]
    states, audit = prepare(config, days)
    share = profiles(config)["share15"]
    labels = {}
    inputs = {s.date: d["batches"] for s, d in days}

    def accounts(_):
        return {str(slip): {mode: QualityArm(config if mode == "current" else share, slip, states, mode)
                            for mode in MODES} for slip in SLIPPAGE}

    def measure(session, bars):
        labels.update(forward(session, inputs[session.date], bars))

    report = simulate(config, days, factory=accounts, pairing=paired, after_day=measure)
    report.update(inputs=audit, share15=share.config_hash(), rules=GRADES,
                  diagnostics=diagnostics(report["independent"], labels))
    for segment in report["segments"]:
        for group in segment.values():
            for mode in ("graded", "continuous"):
                trial = group[mode]
                trial["opportunity"] = {ref: opportunity(group[ref], trial)
                                        for ref in ("current", "share15", "uniform")}
    target = OUTPUT / f"{days[0][0].date}_{days[-1][0].date}_quality_sizing.json"
    atomic_json(target, json.loads(encode(report)))
    for segment in report["segments"]:
        daily = segment["0"]["current"]["daily"]
        print(daily[0]["day"], daily[-1]["day"], "净收益 / 回撤 / 利用率 / 开仓，0、5、10 bp")
        for name in MODES:
            cells = [f"{r['net']:+.2f} / {r['max_drawdown']:.3%} / {r['mean_capital_used']:.2%}"
                     f" / {len(r['cycles'])}" for r in (group[name] for group in segment.values())]
            print(name, "  ".join(cells))
    for minutes, row in report["diagnostics"].items():
        print(minutes, "分钟同批首尾收益差", row["top_minus_bottom"], "有效批次", row["paired_batches"])
    print("报告", target)
    return report
