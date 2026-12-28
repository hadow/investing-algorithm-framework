"""仅供离线研究的美股仓位对照。预留和收到报价时均走正式的整股、净 RR 与组合预算复核。"""

from collections import Counter
from dataclasses import dataclass, replace
from math import fsum, isclose, isfinite
from statistics import median

from ...strategy.intraday_rank import percentile
from ...engine.ledger import Ledger
from ..spread.opportunity import OpportunityArm
from .sizing_attribution import attribute, trades
from ...strategy.space import Levels


MODES = ("baseline", "equal_cash", "uniform", "quality", "volatility", "staged", "released_atr")


@dataclass(frozen=True)
class SizedLevels(Levels):
    scale: float
    cash_cap: float | None

    def review(self, config, equity, cash, *, risk_budget=None, **options):
        # 只收紧上限。实际报价不允许突破预留数量，也不因后续同批资金释放而放大。
        if not 0 < self.scale <= 1:
            raise ValueError("单笔风险缩放越界")
        if self.scale < 1:
            limit = equity * config.risk.risk_per_trade * self.scale
            risk_budget = limit if risk_budget is None else min(limit, risk_budget)
        if self.cash_cap is not None:
            cash = min(cash, self.cash_cap)
        return super().review(config, equity, cash, risk_budget=risk_budget, **options)


def factors(rows):
    """在账户检查前冻结全批技术候选，避免各组持仓差异反过来改变同一信号的质量。"""
    candidates = [r for r in rows.values() if r["candidate"]]
    if not candidates:
        return {}
    strength = percentile([r["spread"] for r in candidates], True)
    speed = percentile([r["cycle"]["speed"] for r in candidates], True)
    persistence = percentile([r["cycle"]["opportunity"]["spread_delta"] for r in candidates], True)
    vol = [r["atr"] / r["close"] for r in candidates]
    if any(not isfinite(v) or v <= 0 for v in vol):
        raise ValueError("波动率不可用")
    reference = median(vol)
    return {r["symbol"]: dict(
        quality=float((strength[i] + speed[i] + persistence[i]) / 3),
        volatility=min(1.0, reference / vol[i]), atr_pct=vol[i], median_atr_pct=reference,
    ) for i, r in enumerate(candidates)}


def allocation(mode, values, capital):
    if mode not in MODES:
        raise ValueError("未知仓位对照")
    if mode == "quality":
        return .5 + .5 * values["quality"], None
    if mode == "uniform":
        return .75, None
    if mode == "volatility":
        return values["volatility"], None
    if mode == "equal_cash":
        return 1.0, .10 * capital
    return 1.0, None


def stage(session, end):
    if not session.open <= end < session.close:
        raise ValueError("风险分段时钟越界")
    # 按交易日实际长度等分，半日市不借用普通交易日的收盘时刻。
    third = (end - session.open) * 3 // (session.close - session.open)
    return (.50, .75, 1.0)[third]


class SizingLedger(Ledger):
    release = 1.0

    def portfolio(self, order=None):
        state = super().portfolio(order)
        if self.release < 1:
            state["portfolio_budget"] *= self.release
            state["remaining_risk"] = max(0, state["portfolio_budget"] -
                                          state["position_risk"] - state["pending_risk"])
        return state

    def reserve(self, candidate, at, equity, *, plan=None):
        values = self.batch[candidate.symbol]
        scale, cash_cap = allocation(self.mode, values, self.config.risk.capital)
        original = candidate.levels
        levels = SizedLevels(original.entry, original.stop, original.target, scale, cash_cap)
        # 预算随候选冻结在订单上，后续批次的质量分不会重写已有订单。
        return super().reserve(replace(candidate, levels=levels), at, equity, plan=plan)


class SizingArm(OpportunityArm):
    ledger_class = SizingLedger

    def __init__(self, config, slip, mode):
        super().__init__(config, slip, "released_atr" if mode == "released_atr" else "baseline")
        self.book.mode = mode
        self.plans_by_signal = {}
        self.exposure = []
        self.decisions = []

    def decide(self, session, end, at, rows):
        book = self.book
        book.batch = factors(rows)
        book.release = stage(session, end) if book.mode == "staged" else 1.0
        for symbol, values in book.batch.items():
            self.plans_by_signal[end, symbol] = values
        start = len(book.log)
        super().decide(session, end, at, rows)
        for e in book.log[start:]:
            if e["kind"] not in ("risk_rejected", "intent"):
                continue
            values = book.batch[e["symbol"]]
            scale, cap = allocation(book.mode, values, book.config.risk.capital)
            if e["kind"] == "intent":
                if (e["planned_risk"] > e["budget"] * scale + 1e-7
                        or cap is not None and e["planned_cash"] > cap + 1e-7
                        or e["planned_risk"] > e["remaining_risk"] + 1e-7
                        or e["planned_cash"] > e["entry_cash"] + 1e-7):
                    raise ValueError("研究组预留超出预算")
            self.decisions.append(dict(e, scale=scale, cash_cap=cap, release=book.release, **values))

    def minute(self, end, at, bars):
        super().minute(end, at, bars)
        # 每个实际推进的正盘分钟只记一次，先处理已闭合分钟的退出再估值。
        book = self.book
        capital = book.config.risk.capital
        deployed = fsum(p.average * p.shares for p in book.positions.values())
        used = fsum(book.position_risk(p) for p in book.positions.values())
        self.exposure.append((deployed / capital, used / (capital * book.config.risk.max_portfolio_risk)))

    def utilization(self):
        count = len(self.exposure)
        if not count:
            raise ValueError("缺少正盘估值")
        cash, risk = (fsum(v[i] for v in self.exposure) / count for i in range(2))
        return dict(minutes=count, mean_capital=cash, mean_risk=risk,
                    peak_capital=max(v[0] for v in self.exposure),
                    rejected=dict(Counter(e["reason"] for e in self.decisions if e["kind"] == "risk_rejected")))


def make_trials(config, slip):
    if config.risk.max_portfolio_risk is None:
        raise ValueError("仓位研究须使用动态组合风险配置")
    return {mode: SizingArm(config, slip, mode) for mode in MODES}


def review(reports, arms, records):
    episodes = {(r["end"], r["symbol"]): r["episode"] for r in records}
    ledger = {mode: trades(arm.book, episodes) for mode, arm in arms.items()}
    for mode, arm in arms.items():
        if arm.plans_by_signal != arms["baseline"].plans_by_signal:
            raise ValueError("研究组的原始信号质量不一致")
        closed = [t for t in ledger[mode].values() if t["closed"]]
        expected = reports[mode]["closed"]
        if len(closed) != expected["trades"] or not isclose(
                fsum(t["net"] for t in closed), expected["net"], abs_tol=1e-6):
            raise ValueError("已平仓归因与持仓周期统计不符")
        reports[mode].update(utilization=arm.utilization(), decisions=arm.decisions,
                             trades=list(ledger[mode].values()),
                             attribution=attribute(ledger["baseline"], ledger[mode]))
    # 风险缩放均值相同的对照，单独识别横截面倾斜与普遍缩仓的差别。
    if "quality" in reports:
        reports["quality"]["vs_uniform"] = attribute(ledger["uniform"], ledger["quality"])
