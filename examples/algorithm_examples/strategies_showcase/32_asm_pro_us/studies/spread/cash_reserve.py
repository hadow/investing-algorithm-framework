"""仅在离线研究账本限制新开仓可动用的现金，持仓保护和风险预算沿用原规则。"""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
import json
from math import fsum, isclose

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ...engine.ledger import Ledger
from ...engine.replay import encode
from ...market import MINUTE
from ..sizing.sizing_study import stage
from .allocation import AllocationArm, profiles
from .direction_data import OUTPUT
from .directions import SLIPPAGE, simulate
from .holding_data import prepare


REFERENCES = ("current", "share15")
MODES = (*REFERENCES, "fixed", "stage50", "stage70", "dynamic", "hybrid")


@dataclass(frozen=True)
class Decision:
    session: object
    end: datetime
    state: dict


def reserve_fraction(mode, decision, demand, risk_units, weight):
    """开仓批次开始时冻结比例。仅按已知日历、上根指数、当前候选与风险余额计算。"""
    session, end, state = decision.session, decision.end, decision.state
    release = stage(session, end)
    if mode in REFERENCES:
        return 0.0
    if mode == "fixed":
        return weight
    if mode == "stage50":
        return 1 - release
    # 三等分按真实交易时长计算，最后一段全部释放。
    phase = 2 * (1 - release)
    if mode == "stage70":
        return 2 * weight * phase
    if mode not in ("dynamic", "hybrid"):
        raise ValueError("未知现金储备规则")
    # 最后一次允许开多的批次之后没有新入场机会。中断时绝不能用事后末批提前释放。
    if end >= session.close - 30 * MINUTE:
        return 0.0
    strong = state["ready"] and state.get("spy") is False and state.get("qqq") is False
    slots = 1 if strong else 2
    # 剩余可承担的标准单笔风险数低于本批有效候选数时，按比例减少现金留存。
    dynamic = slots * weight * min(1.0, risk_units / max(1, demand))
    return dynamic * phase if mode == "hybrid" else dynamic


class ReserveLedger(Ledger):
    buffer = 0.0

    def portfolio(self, order=None):
        state = super().portfolio(order)
        # 只收紧开仓可用现金，不改现金余额、净值、在险额度或已有仓位。
        state["entry_cash"] = max(0.0, state["entry_cash"] - self.buffer)
        return state

    def reserve_ranked(self, candidates, at, equity):
        candidates = list(candidates)
        self.buffer = 0.0
        if not candidates or self.locked or self.stale:
            yield from super().reserve_ranked(candidates, at, equity)
            return
        if self.decision.end > at or any(c.end != self.decision.end for c in candidates):
            raise ValueError("储备决策不得跨批次或使用未来候选")
        state = super().portfolio()
        risk = self.config.risk
        capital = max(0, min(self.equity, equity, risk.capital))
        units = state["remaining_risk"] / (capital * risk.risk_per_trade) if capital else 0
        fraction = reserve_fraction(self.mode, self.decision, len(candidates), units,
                                    risk.max_position_weight)
        self.buffer = capital * fraction
        self.record(at, "cash_budget", demand=len(candidates), fraction=fraction,
                    buffer=self.buffer, before=state["entry_cash"], risk_units=units,
                    available=max(0.0, state["entry_cash"] - self.buffer))
        yield from super().reserve_ranked(candidates, at, equity)


class ReserveArm(AllocationArm):
    ledger_class = ReserveLedger

    def __init__(self, config, slip, states, mode):
        super().__init__(config, slip, states, "current")
        self.book.mode = mode

    def decide(self, session, end, at, rows):
        self.book.decision = Decision(session, end, self.states[end])
        super().decide(session, end, at, rows)

    def result(self):
        result = super().result()
        result["budgets"] = [e for e in self.book.log if e["kind"] == "cash_budget"]
        count = len(result["fills"])
        result["small_share"] = result["small_fills"] / count if count else None
        result["cycles"] = contributions(self.book)
        if not isclose(fsum(r["net"] for r in result["cycles"]), result["net"], abs_tol=1e-6):
            raise ValueError("逐笔归因与组合净收益不一致")
        return result


def contributions(book):
    """封账后按开仓编号归集卖出和期末持仓，部分止盈不能算成额外的入场机会。"""
    totals = Counter()
    for order in book.orders.values():
        if order.filled:
            totals[order.entry_id] += (1 if order.side == "sell" else -1) * order.value - order.fees
    for p in book.positions.values():
        totals[p.entry_id] += p.mark * p.signed_shares
    return [dict(symbol=book.orders[key].symbol, signal=book.orders[key].signal_at.isoformat(),
                 shares=book.orders[key].filled, net=amount) for key, amount in totals.items()]


def opportunity(reference, trial):
    """按同一信号匹配。相同标的在其他时点重新入场属于另一笔交易。"""
    def indexed(arm):
        rows = {(r["symbol"], r["signal"]): r["net"] for r in arm["cycles"]}
        if len(rows) != len(arm["cycles"]):
            raise ValueError("同批同标的重复开仓")
        return rows

    left, right = indexed(reference), indexed(trial)
    missed = [left[k] for k in left.keys() - right.keys()]
    extra = [right[k] for k in right.keys() - left.keys()]
    common = left.keys() & right.keys()
    common_change = fsum(right[k] - left[k] for k in common)
    delta = trial["net"] - reference["net"]
    if not isclose(fsum(extra) - fsum(missed) + common_change, delta, abs_tol=1e-6):
        raise ValueError("机会归因不能解释净收益差")
    return dict(missed=len(missed), missed_profit=fsum(x for x in missed if x > 0),
                avoided_loss=-fsum(x for x in missed if x < 0), missed_net=fsum(missed),
                added=len(extra), added_net=fsum(extra), matched=len(common),
                matched_delta=common_change, net_delta=delta)


def stability(independent, coverage):
    """按完整日使用相同初始本金，检查去掉最优日之后是否仍有增益。"""
    days = [d["results"] for d, c in zip(independent, coverage, strict=True) if c["full"]]
    output = {}
    for cost in map(str, SLIPPAGE):
        output[cost] = {}
        for ref in REFERENCES:
            comparisons = output[cost][ref] = {}
            for mode in MODES:
                if mode == ref:
                    continue
                pairs = [(d[cost][ref], d[cost][mode]) for d in days]
                deltas = [b["net"] - a["net"] for a, b in pairs]
                comparisons[mode] = dict(
                    days=len(deltas), higher_net=sum(x > 0 for x in deltas),
                    lower_drawdown=sum(b["max_drawdown"] < a["max_drawdown"] for a, b in pairs),
                    net_delta=fsum(deltas) if deltas else None,
                    without_best=fsum(deltas) - max(deltas) if len(deltas) > 1 else None,
                    worst_day=min(deltas, default=None),
                )
    return output


def summarize(report):
    for segment in report["segments"]:
        for group in segment.values():
            for name, trial in group.items():
                trial["opportunity"] = {ref: opportunity(group[ref], trial)
                                        for ref in REFERENCES if name != ref}
    # 只在全部回放完成后评价，绝不把胜出条件回送给当日选股。
    accepted = []
    for name in MODES[len(REFERENCES):]:
        passed = True
        for cost, refs in report["paired"].items():
            for ref, scores in refs.items():
                check = scores[name]
                passed &= (check["days"] >= 2 and check["without_best"] > 0
                           and check["net_delta"] > 0)
                for segment in report["segments"]:
                    a, b = segment[cost][ref], segment[cost][name]
                    passed &= b["net"] >= a["net"] and b["max_drawdown"] <= a["max_drawdown"]
        if passed:
            accepted.append(name)
    report["robust_candidates"] = accepted


def compare(config, days):
    if (config.allow_short or not config.dual_index_pause or config.min_rr != 1.3
            or not config.spread or config.spread.entry_above != 12 or config.spread.ranking != "quality"
            or not config.overnight_limits or config.overnight_limits.trail != "signal"
            or config.risk.allocation or config.risk.max_position_weight != .15
            or not config.risk.max_portfolio_risk):
        raise ValueError("现金储备对照要求原美股多头顺序分配、15% 单股上限和动态风险预算")
    days = [(s, dict(d, batches=[dict(b, rows=dict(b["rows"])) for b in d["batches"]]))
            for s, d in days]
    states, audit = prepare(config, days)
    share = profiles(config)["share15"]

    def accounts(_):
        return {str(slip): {name: ReserveArm(config if name == "current" else share,
                                             slip, states, name) for name in MODES}
                for slip in SLIPPAGE}

    report = simulate(config, days, factory=accounts, pairing=stability)
    report.update(inputs=audit, share15=share.config_hash(), modes=list(MODES))
    summarize(report)
    target = OUTPUT / f"{days[0][0].date}_{days[-1][0].date}_cash_reserve.json"
    atomic_json(target, json.loads(encode(report)))
    for segment in report["segments"]:
        daily = segment["0"]["current"]["daily"]
        print(daily[0]["day"], daily[-1]["day"], "净收益 / 回撤 / 利用率 / 小额笔数 / 开仓，0、5、10 bp")
        for name in MODES:
            cells = [f"{r['net']:+.2f} / {r['max_drawdown']:.3%} / {r['mean_capital_used']:.2%}"
                     f" / {r['small_fills']} / {len(r['fills'])}"
                     for r in (group[name] for group in segment.values())]
            print(name, "  ".join(cells))
    print("通过跨段及独立日检查", report["robust_candidates"], "报告", target)
    return report
