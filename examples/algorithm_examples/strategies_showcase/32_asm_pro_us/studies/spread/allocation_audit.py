"""按真实决策前可用预算重放单批分配，独立核对计划股数，不推算事后收益。"""

from collections import defaultdict
from datetime import datetime
from math import fsum

from ...engine.ledger import Ledger
from ...market import MINUTE
from ...strategy.enhanced import Candidate
from ...strategy.space import Levels


class Snapshot(Ledger):
    def __init__(self, config, first):
        super().__init__(config)
        self.cash = first["portfolio_budget"] / config.risk.max_portfolio_risk
        self.budget = first

    def portfolio(self, order=None):
        return dict(entry_cash=max(0., self.budget["entry_cash"] - self.frozen),
                    remaining_risk=max(0., self.budget["remaining_risk"] -
                                       fsum(o.risk for o in self.working.values())))


def audit(ledger, reports, rules):
    by_end = {r["end"]: {v["symbol"]: v for v in r["results"] if v["candidate"]} for r in reports}
    batches = defaultdict(list)
    for e in ledger["log"]:
        if e["kind"] == "intent" or (e["kind"] == "risk_rejected"
                                     and e["reason"] in ("insufficient_cash", "portfolio_risk_limit")):
            batches[e["signal_at"]].append(e)
    profiles = {k: v for k, v in rules.items() if k == "current" or k.endswith("_0")}
    rates = {round(e["budget"] / e["equity"], 8) for e in ledger["log"] if e["kind"] == "intent"}
    if len(rates) != 1:
        raise ValueError("无法唯一识别当日历史单笔风险参数")
    rate = rates.pop()
    result = {}
    for name, cfg in profiles.items():
        config = cfg.model_copy(update={"risk": cfg.risk.model_copy(update={"risk_per_trade": rate})})
        sizes = []
        for signal, events in batches.items():
            first = events[0]
            book = Snapshot(config, first)
            candidates = []
            for event in events:
                row = by_end[signal][event["symbol"]]
                candidates.append(Candidate(row["symbol"], datetime.fromisoformat(signal),
                                            Levels(row["close"], row["stop_long"], row["target_long"])))
            placed = list(book.reserve_ranked(candidates, datetime.fromisoformat(first["at"]), book.equity))
            for (candidate, order), e in zip(placed, events, strict=True):
                qty = order.quantity if order else 0
                if name == "current" and qty != e.get("cap", 0):
                    raise ValueError(f"{signal} {candidate.symbol} 未能复现原始计划股数 {qty}/{e.get('cap')}")
                if qty:
                    sizes.append(qty * candidate.levels.entry)
        result[name] = dict(count=len(sizes), tiny=sum(x < 1000 for x in sizes),
                            small=sum(x < 2000 for x in sizes), amount=fsum(sizes),
                            minimum=min(sizes, default=0))
    # 真实时间线只用于统计触发覆盖，不能当作模拟释放后重分配的收益。
    hits = {}
    for wait in (15, 30, 45, 60):
        names = []
        for order in ledger["orders"]:
            if order["reason"] != "entry" or order["side"] != "buy":
                continue
            start = datetime.fromisoformat(order["signal_at"]) + wait * MINUTE
            stop = next((datetime.fromisoformat(e["at"]) for e in ledger["log"]
                         if e.get("order_id") == order["id"]
                         and e["kind"] in ("fill", "expired", "cancelled", "rejected")), None)
            if any(e["kind"] == "risk_rejected" and e["reason"] == "insufficient_cash"
                   and start <= datetime.fromisoformat(e["at"])
                   and (not stop or datetime.fromisoformat(e["at"]) < stop) for e in ledger["log"]):
                names.append(order["symbol"])
        hits[str(wait)] = names
    return dict(rate=rate, batches=len(batches), plans=result, pressure_overlap=hits)
