"""只读重放美股同批分配。每组从相同本金独立起算，盘中不读取后验收益。"""

from collections import Counter, defaultdict
import json
from math import fsum
from statistics import median

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ...config import Config
from ...engine.replay import encode
from ...paths import DIRECTORY
from ..entry.entry_quotes import load
from .direction_data import OUTPUT
from .directions import SLIPPAGE, simulate
from .holding import HoldingArm
from .holding_data import prepare


def profiles(config):
    profiles = {"current": config}
    for name, method, target, minimum in (
        ("floor", "ranked", .15, .02),
        ("cap10", "ranked", .10, 0.0),
        ("share15", "proportional", .15, .02),
        ("share10", "proportional", .10, .02),
        ("share75", "proportional", .075, .02),
    ):
        values = config.model_dump()
        values["risk"]["allocation"] = dict(method=method, target_weight=target, min_weight=minimum)
        profiles[name] = Config.model_validate(values)
    return profiles


def audit_intents(events):
    intents = [e for e in events if e["kind"] == "intent" and "planned_cash" in e]
    small = [e for e in intents if e["entry"] * e["cap"] < .02 * e["equity"]]
    # 小单若连下一股的现金都不够则标为现金受限，可同时触及风险约束。
    cash = sum(e["entry_cash"] < e["planned_cash"] * (1 + 1 / e["cap"]) for e in small)
    risk = sum(e["remaining_risk"] < e["planned_risk"] * (1 + 1 / e["cap"]) for e in small)
    return dict(intents=len(intents), small=len(small), cash_bound=cash, risk_bound=risk,
                rejected=dict(Counter(e["reason"] for e in events if e["kind"] == "risk_rejected")))


def paper_fills(accounts, cutoff):
    """按原开仓编号核对实际模拟成交。只归因于可核对余股的周期，含期末盯市。"""
    sales, sold = defaultdict(list), Counter()
    entries, marks = {}, {}
    for account in accounts:
        # 旧五仓账户没有动态剩余风险字段，不混入新机制的样本。
        for row in account["log"]:
            if row["kind"] == "fill" and row["side"] == "sell":
                key = row["entry_id"]
                sales[key].append(row["fill_qty"] * row["price"] - row["fee"])
                sold[key] += row["fill_qty"]
        if any(e["kind"] == "intent" and "remaining_risk" in e for e in account["log"]):
            for order in account["orders"]:
                if order["reason"] == "entry" and order["side"] == "buy" and order["filled"]:
                    entries[order["id"]] = order
        marks = {p["entry_id"]: p for p in account["positions"].values()}
    result = {"small": [], "other": [], "unmatched": 0, "cutoff_usd": cutoff}
    for key, order in entries.items():
        position = marks.get(key, {})
        remaining = position.get("shares", 0)
        if remaining + sold[key] != order["filled"] or (remaining and not position.get("mark")):
            result["unmatched"] += 1
            continue
        net = (fsum(sales[key]) + remaining * position.get("mark", 0)
               - order["value"] - order["fees"])
        group = "small" if order["value"] < cutoff else "other"
        result[group].append(dict(symbol=order["symbol"], shares=order["filled"], net=net,
                                  value=order["value"], remaining=remaining))
    return result


def paired(independent, coverage):
    """仅对当日完整且同日起算的独立账户做配对，不把断流前后拼成净值曲线。"""
    days = [d["results"] for d, c in zip(independent, coverage, strict=True) if c["full"]]
    if not days:
        return {}
    result = {}
    for slip, group in days[0].items():
        result[slip] = {}
        for name in group:
            if name == "current":
                continue
            deltas = [d[slip][name]["net"] - d[slip]["current"]["net"] for d in days]
            result[slip][name] = dict(
                days=len(days), higher_net=sum(x > 0 for x in deltas),
                lower_drawdown=sum(d[slip][name]["max_drawdown"] < d[slip]["current"]["max_drawdown"]
                                   for d in days),
                net_delta=fsum(deltas), without_best=fsum(deltas) - max(deltas) if len(days) > 1 else None,
            )
    return result


class AllocationArm(HoldingArm):
    def result(self):
        result = super().result()
        orders = [o for o in self.book.orders.values() if o.opening and o.filled]
        amounts = [o.value for o in orders]
        result.update(
            allocation=audit_intents(self.book.log),
            small_fills=sum(o.value < .02 * o.equity for o in orders),
            median_fill=median(amounts) if amounts else None,
            fills=[dict(symbol=o.symbol, signal_at=o.signal_at.isoformat(), value=o.value,
                        shares=o.filled) for o in orders],
        )
        return result


def compare(config, days):
    if (config.allow_short or not config.dual_index_pause or config.min_rr != 1.3
            or config.spread.entry_above != 12 or config.spread.ranking != "quality"
            or not config.overnight_limits or config.overnight_limits.trail != "signal"):
        raise ValueError("分配对照要求现行美股多头门槛、质量排名、双指数暂停和原隔夜保护")
    days = [(s, dict(d, batches=[dict(b, rows=dict(b["rows"])) for b in d["batches"]]))
            for s, d in days]
    states, audit = prepare(config, days)
    variants = profiles(config)

    def accounts(_):
        return {str(slip): {name: AllocationArm(cfg, slip, states, "current")
                            for name, cfg in variants.items()} for slip in SLIPPAGE}

    report = simulate(config, days, factory=accounts, pairing=paired)
    report["inputs"] = audit
    report["rules"] = {name: cfg.risk.model_dump() for name, cfg in variants.items()}
    report["paper"] = {}
    books = []
    for session, _ in days:
        path = DIRECTORY / str(session.date) / "asm-account.json"
        if path.is_file():
            books.append(load(path))
            summary = audit_intents(books[-1]["log"])
            if summary["intents"]:
                report["paper"][str(session.date)] = summary
    report["paper_fills"] = paper_fills(books, .02 * config.risk.capital)
    target = OUTPUT / f"{days[0][0].date}_{days[-1][0].date}_allocation.json"
    atomic_json(target, json.loads(encode(report)))
    for segment in report["segments"]:
        days_in_segment = segment["0"]["current"]["daily"]
        print(days_in_segment[0]["day"], days_in_segment[-1]["day"],
              "净收益 / 最大回撤 / 小额开仓数 / 开仓数 / 资金利用率，依次为 0、5、10 bp")
        for name in variants:
            cells = [f"{r['net']:+.2f} / {r['max_drawdown']:.3%} / {r['small_fills']} / "
                     f"{len(r['fills'])} / {r['mean_capital_used']:.2%}"
                     for r in (group[name] for group in segment.values())]
            print(name, "  ".join(cells))
    print("报告", target)
    return report
