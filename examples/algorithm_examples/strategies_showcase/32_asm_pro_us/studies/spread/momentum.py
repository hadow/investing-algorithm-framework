"""六组动量入场对照。只读已发布的本地行情，成交与保护沿用正式账本。"""

from datetime import datetime
from fractions import Fraction
import json
from math import fsum
from statistics import fmean, median

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ...engine.replay import encode
from ...market import MINUTE
from ...strategy.intraday_rank import Ranking, percentile
from ..entry.entry_execution import GRACE
from ..history.research_stats import summary
from .allocation import AllocationArm
from .direction_data import OUTPUT
from .directions import SLIPPAGE, simulate
from .holding_data import prepare


MODES = "ABCDEF"
HORIZONS = (15, 30, 60)


def candidates(row, threshold):
    """报价事件按各组候选的并集调度。池外续管行无入场资格。"""
    result = {}
    if row.get("candidate") and row["entry_side"] == "long":
        result["A"] = result["E"] = row["spread"]
    if row.get("long_ready"):
        for key, value in row["entry_spreads"].items():
            if value is not None and value > threshold:
                result[key] = value
        if "D" in result:
            result["F"] = result["D"]
    return dict(row, candidate=bool(result), entry_side="long", variants=result)


def select(row, mode):
    # 排名的变化量也要使用同一模型的上一根分差，即使它当时没有入选。
    key = "D" if mode == "F" else mode
    spread = row.get("entry_spreads", {}).get(key, row["spread"])
    return dict(row, candidate=mode in row["variants"], spread=spread)


def penalty(row, factors):
    count = len(row["exhaustion"])
    vwap = factors["vwap"]
    if vwap and row["entry_atr"] and row["close"] - vwap >= 2 * row["entry_atr"]:
        count += 1
    return Fraction(count, 5) if count >= 2 else Fraction(0)


class ExhaustionRanking(Ranking):
    def prepare(self, session, end, rows, *args, **kwargs):
        original = super().prepare(session, end, rows, *args, **kwargs)

        def order(eligible):
            ranked = original(eligible)
            if len(ranked) < 2:
                return ranked
            factors = self.batches[-1]["factors"]
            edge = percentile([factors[r["symbol"]]["edge"] for r in ranked], True)
            rr = percentile([factors[r["symbol"]]["net_rr"] for r in ranked], True)
            scores = [edge[i] + rr[i] - penalty(rows[r["symbol"]], factors[r["symbol"]])
                      for i, r in enumerate(ranked)]
            result = [ranked[i] for i in sorted(range(len(ranked)), key=scores.__getitem__, reverse=True)]
            self.batches[-1]["changed"] = result != ranked
            self.batches[-1]["order"] = [r["symbol"] for r in result]
            return result

        return order


class EntryScoreArm(AllocationArm):
    """各研究组按独立分差筛选和排序，成交和退出仍走共享账本。"""

    select_row = staticmethod(select)

    def __init__(self, config, slip, states, mode):
        super().__init__(config, slip, states, "current")
        self.variant = mode
        self.signals = 0

    def decide(self, session, end, at, rows):
        selected = {s: self.select_row(r, self.variant) for s, r in rows.items()}
        if end < session.close - 15 * MINUTE:
            self.signals += sum(r["candidate"] and self.permits(end, r) for r in selected.values())
        super().decide(session, end, at, selected)

    def result(self):
        result = super().result()
        result["signals"] = self.signals
        result["changed_batches"] = sum(b.get("changed", False) for b in self.rank.batches)
        return result


class MomentumArm(EntryScoreArm):
    def __init__(self, config, slip, states, mode):
        super().__init__(config, slip, states, mode)
        if mode in "EF":
            self.rank = ExhaustionRanking("quality")


def forward(session, batches, bars):
    """全部账户当日封账后才读结果。只用入场分钟之后的完整正盘窗口。"""
    labels = {}
    for batch in batches:
        first = datetime.fromisoformat(batch["end"]) + MINUTE
        if datetime.fromisoformat(batch["published_at"]) >= first:
            raise ValueError("发布时已经超过首笔代理报价")
        for symbol, row in batch["rows"].items():
            if not row["candidate"]:
                continue
            record = labels[batch["end"], symbol] = {}
            path = []
            for i in range(61):
                stamp = first + i * MINUTE
                bar = bars.get(stamp, {}).get(symbol)
                if (stamp > session.close or not bar or bar.end != stamp
                        or bar.available_at > stamp + GRACE):
                    break
                if i:
                    path.append(bar)
                if i in HORIZONS:
                    record[i] = dict(price=bar.close, low=min(b.low for b in path),
                                     high=max(b.high for b in path))
    return labels


def entry_stats(fills, labels):
    stats = {}
    for minutes in HORIZONS:
        pairs = [(labels[f["signal_at"], f["symbol"]].get(minutes), f["value"] / f["shares"])
                 for f in fills]
        valid = [(r, price) for r, price in pairs if r]
        returns = [10000 * (r["price"] / price - 1) for r, price in valid]
        cell = stats[str(minutes)] = dict(n=len(valid), missing=len(fills) - len(valid))
        if valid:
            cell.update(mean_bp=fmean(returns), median_bp=median(returns),
                        mae_bp=fmean(10000 * min(0, r["low"] / price - 1) for r, price in valid),
                        mfe_bp=fmean(10000 * max(0, r["high"] / price - 1) for r, price in valid))
    return stats


def paired(independent, coverage, *, modes=MODES):
    complete = [r["results"] for r, c in zip(independent, coverage, strict=True) if c["full"]]
    result = {}
    for slip in map(str, SLIPPAGE):
        result[slip] = {}
        for mode in modes:
            diffs = [d[slip][mode]["net"] - d[slip]["A"]["net"] for d in complete]
            result[slip][mode] = dict(days=len(diffs), wins=sum(x > 0 for x in diffs),
                                      delta=fsum(diffs),
                                      without_best=fsum(diffs) - max(diffs) if len(diffs) > 1 else None)
    return result


def aggregate(segments, labels, *, modes=MODES):
    result = {}
    for slip in map(str, SLIPPAGE):
        group = result[slip] = {}
        for mode in modes:
            arms = [seg[slip][mode] for seg in segments]
            fills = [f for arm in arms for f in arm["fills"]]
            symbols = {s for arm in arms for s in arm["pnl_by_symbol"]}
            group[mode] = dict(
                net=fsum(a["net"] for a in arms), worst_drawdown=max(a["max_drawdown"] for a in arms),
                closed=summary([trade for a in arms for trade in a["closed_trades"]]),
                changed_batches=sum(a["changed_batches"] for a in arms),
                utilization=fsum(a["mean_capital_used"] * a["minutes"] for a in arms)
                / sum(a["minutes"] for a in arms),
                entries=len(fills), signals=sum(a["signals"] for a in arms),
                forward=entry_stats(fills, labels),
                by_symbol={s: fsum(a["pnl_by_symbol"].get(s, 0) for a in arms) for s in sorted(symbols)})
        for mode, record in group.items():
            base = group["A"]["by_symbol"]
            pnl = record["by_symbol"]
            delta = {s: pnl.get(s, 0) - base.get(s, 0) for s in sorted(pnl.keys() | base.keys())}
            record["delta_without_best_symbol"] = fsum(delta.values()) - max(delta.values(), default=0)
            record["best_delta_symbol"] = max(delta, key=delta.get) if any(delta.values()) else None
    return result


def compare_entries(segments, labels, *, modes=MODES):
    """成交集合的变化和同标的首次成交价对照，不能把换股效果当作择时改善。"""
    def trades(mode):
        return {(f["signal_at"], f["symbol"]): f for seg in segments for f in seg["0"][mode]["fills"]}

    def first(fills):
        selected = {}
        for stamp, symbol in sorted(fills):
            selected.setdefault((stamp[:10], symbol), fills[stamp, symbol])
        return selected

    result = {}
    base = trades("A")
    original = first(base)
    for mode in modes[1:]:
        trial = trades(mode)
        actual = first(trial)
        pairs = [(original[k], actual[k]) for k in sorted(original.keys() & actual.keys())
                 if actual[k]["signal_at"] != original[k]["signal_at"]]
        savings = [10000 * (1 - b["value"] / b["shares"] / (a["value"] / a["shares"])) for a, b in pairs]
        result[mode] = dict(
            common=len(base.keys() & trial.keys()), changed_time=len(pairs),
            earlier=sum(b["signal_at"] < a["signal_at"] for a, b in pairs),
            cheaper=sum(x > 0 for x in savings), mean_saving_bp=fmean(savings) if pairs else None,
            missed=entry_stats([base[k] for k in sorted(base.keys() - trial.keys())], labels),
            added=entry_stats([trial[k] for k in sorted(trial.keys() - base.keys())], labels))
    return result


def compare(config, days):
    if (config.allow_short or not config.dual_index_pause or config.min_rr != 1.3
            or config.spread.entry_above != 12 or config.spread.ranking != "quality"
            or not config.overnight_limits or config.overnight_limits.trail != "signal"):
        raise ValueError("动量对照要求正式美股多头分差、净 RR、双指数暂停与原移动保护")
    days = [(s, dict(d, batches=[dict(b, rows=dict(b["rows"])) for b in d["batches"]]))
            for s, d in days]
    states, audit = prepare(config, days)
    batches = {}
    for session, data in days:
        batches[session.date] = data["batches"]
        for batch in data["batches"]:
            batch["rows"] = {s: candidates(r, config.spread.entry_above) for s, r in batch["rows"].items()}

    def accounts(cfg):
        return {str(slip): {m: MomentumArm(cfg, slip, states, m) for m in MODES} for slip in SLIPPAGE}

    labels = {}

    def measure(session, bars):
        labels.update(forward(session, batches[session.date], bars))

    report = simulate(config, days, factory=accounts, pairing=paired, after_day=measure)
    report.update(inputs=audit, totals=aggregate(report["segments"], labels),
                  entry_changes=compare_entries(report["segments"], labels))
    target = OUTPUT / f"{days[0][0].date}_{days[-1][0].date}_momentum.json"
    atomic_json(target, json.loads(encode(report)))
    print("分段净收益之和 / 最差段回撤 / 开仓 / 利用率，0、5、10 bp")
    for mode in MODES:
        print(mode, "  ".join(f"{r['net']:+.2f} / {r['worst_drawdown']:.3%} / {r['entries']}"
                              f" / {r['utilization']:.2%}" for r in
                              (v[mode] for v in report["totals"].values())))
    print("零额外滑点，成交后 15、30、60 分钟均值 bp（样本数）及最大不利波动均值 bp")
    for mode, row in report["totals"]["0"].items():
        print(mode, "  ".join(f"{d['mean_bp']:+.2f} ({d['n']}) / {d['mae_bp']:.2f}"
                              if d["n"] else "无完整窗口" for d in row["forward"].values()))
    print("动量对照报告", target)
    return report
