"""所有账户封账后计算跳空与强趋势收益。后续日线严格隔离于交易输入。"""

from math import fsum
from statistics import fmean

from ...paths import DIRECTORY
from .directions import SLIPPAGE
from .holding_metrics import changes, daily_reference, gap_labels
from .overnight_factors import MODES


def label(arm, prices, opening):
    """同一隔夜持仓匹配次日开盘、30/60 分钟与实际卖出或日终估值。"""
    daily = {row["day"]: row for row in arm["daily"]}
    arm["gap"] = gap_labels(arm["daily"], prices)
    for item in arm["nights"]:
        day, symbol = item["day"], item["symbol"]
        close = prices[item["previous"]].get(symbol, {}).get("close")
        m30, m60 = (opening[day][n].get(symbol) for n in (30, 60))
        complete = close and m30 and m60
        item.update(gap=daily[day]["gap_by_symbol"][symbol], close=close, m30=m30, m60=m60,
                    strong=(m30 > close and m60 >= 1.005 * close) if complete else None,
                    pnl=item["value"] - close * item["shares"] if close and not item["stale"] else None)


def retention(reference, trial):
    """固定 A 的强趋势盈利仓为分母。同一信号实际保留的正贡献逐笔封顶，不能跨股抵补。"""
    def key(row):
        return row["day"], row["symbol"], row["signal"]

    base = [r for r in reference if r["strong"] and r["pnl"] is not None and r["pnl"] > 0]
    matched = {key(r): r["pnl"] for r in trial}
    profits = [matched.get(key(r), 0.0) for r in base]
    total = fsum(r["pnl"] for r in base)
    missing = profits.count(None)
    retained = None if missing else fsum(
        min(r["pnl"], max(p, 0.0)) for r, p in zip(base, profits, strict=True))
    return dict(count=len(base), missing=missing, baseline=total, retained=retained,
                ratio=retained / total if total and not missing else None,
                unlabelled=sum(r["strong"] is None or r["pnl"] is None for r in reference))


def totals(segments, prices, opening):
    result = {}
    for slip in map(str, SLIPPAGE):
        group = result[slip] = {}
        for mode in MODES:
            arms = [segment[slip][mode] for segment in segments]
            for arm in arms:
                label(arm, prices, opening)
            nights = [item for arm in arms for item in arm["nights"]]
            if mode == "fixed":
                reference = nights
            reviews = [r for a in arms for r in a["reviews"]]
            group[mode] = dict(
                net=fsum(a["net"] for a in arms), fees=fsum(a["fees"] for a in arms),
                drawdown=max(a["max_drawdown"] for a in arms),
                utilization=fsum(a["mean_capital_used"] * a["minutes"] for a in arms)
                / sum(a["minutes"] for a in arms),
                gap=changes([r["gap"] for r in nights]), retention=retention(reference, nights),
                carried=len(nights), overnight_pnl=changes([r["pnl"] for r in nights]),
                stale_days=[d["day"] for a in arms for d in a["daily"] if d["stale"]],
                fallback=sum(len(r["missing"]) for r in reviews),
                adjusted=sum(n < r["fixed"][s] for r in reviews for s, n in r["target"].items()),
                reduced=sum(a["reduced"] for a in arms),
                reduction_value=fsum(a["reduction_value"] for a in arms),
                pending_reductions=sum(a["reduction_unfilled"] for a in arms))
    return result


def stability(table, windows, mode):
    """事先锁定各成本约束。留一晚只统计两个交易日均完整的独立窗口。"""
    pairs = []
    for window in windows:
        deltas = {slip: group[mode]["net"] - group["fixed"]["net"]
                  for slip, group in window["results"].items()}
        pairs.append(dict(start=window["start"], end=window["end"], full=window["full"],
                          deltas=deltas, mean=fmean(deltas.values())))
    complete = [p["mean"] for p in pairs if p["full"]]
    without_best = fsum(complete) - max(complete) if len(complete) > 1 else None
    checks = {}
    for slip, group in table.items():
        base, arm = group["fixed"], group[mode]
        ratio = arm["retention"]["ratio"]
        checks[slip] = dict(
            net=arm["net"] > base["net"],
            drawdown=arm["drawdown"] <= base["drawdown"],
            downside=all(t["gap"]["observed"] and not t["gap"]["missing"] for t in (base, arm))
            and arm["gap"]["negative"] >= base["gap"]["negative"],
            retention=ratio is not None and ratio >= .90,
            marks=not (arm["stale_days"] or base["stale_days"]))
    passed = (len(complete) >= 3 and without_best > 0
              and all(all(flags.values()) for flags in checks.values()))
    return dict(qualified=passed, checks=checks, pairs=pairs, complete=len(complete),
                improved=sum(v > 0 for v in complete), without_best=without_best,
                mean_delta=fmean(group[mode]["net"] - group["fixed"]["net"] for group in table.values()))


def evaluate(report, opening, directory=DIRECTORY):
    days = [c["day"] for c in report["coverage"]]
    symbols = {r["symbol"] for seg in report["segments"] for group in seg.values()
               for arm in group.values() for r in arm["nights"]}
    prices = daily_reference(days, symbols, directory)
    table = totals(report["segments"], prices, opening)
    checks = {m: stability(table, report["windows"], m) for m in MODES[1:]}
    report.update(daily_reference=prices, totals=table, stability=checks,
                  accepted=[m for m, row in checks.items() if row["qualified"]])
