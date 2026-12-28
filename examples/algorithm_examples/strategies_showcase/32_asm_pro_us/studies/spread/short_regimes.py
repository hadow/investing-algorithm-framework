"""只在研究账本限制新开空仓。正式配置、原始信号和多空退出保持不变。"""

from collections import Counter
from datetime import datetime
from hashlib import sha256
import json
from math import fsum

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ...data.fetch import shard
from ...engine.ledger import Ledger
from ...engine.replay import encode
from ...market import MINUTE, read_history
from ...strategy.market_filter import weak
from .direction_data import OUTPUT
from .directions import DirectionArm, accounts, simulate


STEP = 15 * MINUTE
FILTERS = ("both", "ready", "spy", "qqq", "joint")
BUDGETS = (0, 1, 2)  # 0 表示仅使用组合总上限，其他值是单笔风险的倍数。


def weakness(session, end, cutoff, minutes):
    """仅用前一根已闭合的正盘 15 分钟线，避免假定补录历史在收盘瞬间可见。"""
    start = end - 2 * STEP
    if start < session.open:
        return None
    window = [minutes.get(start + i * MINUTE) for i in range(15)]
    opening = minutes.get(session.open)
    if any(not r or not r.bar or r.available_at > cutoff for r in [opening, *window]):
        return None
    return weak(opening.bar.open, window[0].bar.open, window[-1].bar.close)


def benchmarks(session, data):
    inputs, audit = {}, {}
    for name in ("spy", "qqq"):
        symbol = name.upper() + ".US"
        path = shard(OUTPUT / "benchmarks", symbol, session.date)
        rows = read_history([path], timestamp="start").observations
        if (not rows or len({r.start for r in rows}) != len(rows)
                or any(r.symbol != symbol or not session.open <= r.start < session.close for r in rows)):
            raise ValueError(f"{symbol} 历史分片重复、错日或标的错误")
        inputs[name] = {r.start: r for r in rows}
        audit[name] = dict(sha256=sha256(path.read_bytes()).hexdigest(),
                           sources=dict(Counter(r.source for r in rows)),
                           assumed_at_close=sum(r.assumed_at_close for r in rows),
                           assumed_raw=sum(r.assumed_raw for r in rows))
    states = {}
    for batch in data["batches"]:
        end, cutoff = (datetime.fromisoformat(batch[k]) for k in ("end", "cutoff"))
        state = {key: weakness(session, end, cutoff, values) for key, values in inputs.items()}
        # 时间对照和三个过滤组共用同一可观测样本，剥离开盘首批被跳过的影响。
        state["ready"] = all(v is not None for v in state.values())
        state["joint"] = all(v is True for v in state.values())
        state["short_candidates"] = sum(r["candidate"] and r["entry_side"] == "short"
                                        for r in batch["rows"].values())
        states[end] = state
    if any(not any(s[key] is not None for s in states.values()) for key in inputs):
        raise ValueError("基准缺少可用的已闭合窗口，不能把无数据当作过滤有效")
    return states, audit


class ShortLedger(Ledger):
    """在全组合的现金、风险约束之内，再给持有及待成交空仓设置风险上限。"""

    units = 0

    def short_room(self, order=None):
        equity = max(0, min(self.equity, self.config.risk.capital))
        cap = self.units * self.config.risk.risk_per_trade * equity
        held = fsum(self.position_risk(p) for p in self.positions.values()
                    if p.direction < 0 and (order is None or p.entry_id != order.id))
        frozen = fsum(o.risk for o in self.working.values()
                      if o is not order and o.opening and o.direction < 0)
        return max(0, cap - held - frozen)

    def portfolio(self, order=None):
        # 报价复核和滑点成交后的减量均由原执行器调用，排除本单以免重复计提。
        state = super().portfolio(order)
        if self.units and order and order.opening and order.direction < 0:
            state["remaining_risk"] = min(state["remaining_risk"], self.short_room(order))
        return state

    def entry_review(self, levels, equity, *, order=None, quote=None, cash=None, symbol=None,
                     cap=None):
        review = super().entry_review(levels, equity, order=order, quote=quote, cash=cash,
                                      symbol=symbol, cap=cap)
        if not self.units or levels.direction > 0 or order or not review.shares:
            return review
        # 预留阶段还没有订单，额外预算只能收紧正式规则已经批准的股数。
        room = self.short_room()
        if review.space.order_risk <= room:
            return review
        return levels.review(self.config, equity, review.space.entry_cost, cap=review.shares,
                             quote=quote, risk_budget=room, lot=self.lot_for(symbol), order_fee=self.order_fee)


class RegimeArm(DirectionArm):
    ledger_class = ShortLedger

    def __init__(self, config, slip, gate, units, states):
        super().__init__(config, "both", slip)
        if gate not in FILTERS or units not in BUDGETS or config.risk.max_portfolio_risk is None:
            raise ValueError("需要有效的方向过滤和动态组合风险预算")
        self.gate = gate
        self.book.units = units
        self.states = states

    def permits(self, end, row):
        if row["entry_side"] == "long" or self.gate == "both":
            return True
        state = self.states[end]
        return state["ready"] and state[self.gate] is True


def variants(config, states):
    trials = accounts(config)
    for slip, arms in trials.items():
        for gate in FILTERS:
            for units in BUDGETS:
                if gate == "both" and units == 0:
                    continue
                key = f"{gate}_{units}r" if units else gate
                arms[key] = RegimeArm(config, int(slip), gate, units, states)
    return trials


def relative(row, base):
    delta = row["net"] - base["net"]
    drawdown = row["max_drawdown"] - base["max_drawdown"]
    return dict(delta=delta, drawdown_delta=drawdown, improved=delta >= 0 and drawdown < 0,
                long_delta=row["pnl_by_side"].get("long", 0) - base["net"],
                short_net=row["pnl_by_side"].get("short", 0))


def summarize(result):
    """以同一段、相同滑点的只做多作为配对基准，单日重置结果独立核对。"""
    for segment in result["segments"]:
        for arms in segment.values():
            for row in arms.values():
                row["vs_long"] = relative(row, arms["long"])
    comparison = {}
    for slip, table in result["segments"][0].items():
        comparison[slip] = {}
        for name in table:
            daily = [relative(d["results"][slip][name], d["results"][slip]["long"])
                     for d in result["independent"]]
            full = [r for r, c in zip(daily, result["coverage"], strict=True) if c["full"]]
            comparison[slip][name] = dict(
                delta=fsum(r["delta"] for r in daily), full_delta=fsum(r["delta"] for r in full),
                joint_days=sum(r["improved"] for r in daily),
                full_joint_days=sum(r["improved"] for r in full),
                worst_leave_one_out=min(fsum(r["delta"] for r in full) - day["delta"]
                                        for day in full) if len(full) > 1 else None)
    result["paired"] = comparison


def compare(config, days):
    states, sources = {}, {}
    for session, data in days:
        values, sources[data["day"]] = benchmarks(session, data)
        states.update(values)
    result = simulate(config, days, factory=lambda cfg: variants(cfg, states))
    result.update(benchmarks=sources, states={t.isoformat(): v for t, v in states.items()},
                  unit_risk=config.risk.risk_per_trade, lag_minutes=15)
    summarize(result)
    path = OUTPUT / f"{days[0][1]['day']}_{days[-1][1]['day']}_short_regimes.json"
    atomic_json(path, json.loads(encode(result)))
    for segment in result["segments"]:
        dates = segment["0"]["long"]["daily"]
        print(f"{dates[0]['day']} ~ {dates[-1]['day']} 每格为净收益 USD / 最大回撤，依次为 0、5、10 bp")
        for name in segment["0"]:
            cells = [f"{arms[name]['net']:+.2f} / {arms[name]['max_drawdown']:.3%}"
                     for arms in segment.values()]
            print(f"{name:10}  " + "  ".join(cells))
    print(f"市场环境对照报告 {path}")
    return result
