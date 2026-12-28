"""离线比较指数走弱时的新多仓缩量、暂停及主动做空，全程不修改正式配置。"""

from collections import Counter
from datetime import datetime
import json

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ...engine.ledger import Ledger
from ...engine.replay import encode
from .direction_data import OUTPUT
from .directions import DirectionArm, accounts, simulate
from .short_regimes import STEP, RegimeArm, benchmarks, summarize


LONG_RULES = ("scale", "pause", "pause_now", "adaptive")


def multiplier(rule, state):
    """指数未齐时保持只做多基线。持续走弱须在同一天连续确认两次。"""
    if rule not in LONG_RULES:
        raise ValueError("未知的新多仓风险控制规则")
    if not state["ready"]:
        return 1.0
    if rule == "pause_now":
        return 0.0 if state["joint"] else 1.0
    if rule in ("pause", "adaptive") and state["persistent"]:
        return 0.0
    if rule == "pause":
        return 1.0
    return 1.0 - 0.25 * (int(state["spy"]) + int(state["qqq"]))


def annotate(states, data):
    # 不从未来批次推断趋势持续时间。跨午后缺口、未就绪和换日均重置。
    for batch in data["batches"]:
        end = datetime.fromisoformat(batch["end"])
        current = states[end]
        previous = states.get(end - STEP)
        current["persistent"] = bool(current["joint"] and previous and previous["joint"])
        current["long_candidates"] = sum(r["candidate"] and r["entry_side"] == "long"
                                         for r in batch["rows"].values())


class LongLedger(Ledger):
    factor = 1.0

    def reserve(self, candidate, at, equity, *, plan=None):
        # 只缩小本次新仓的单笔风险和市值上限，原组合风险、可用现金和日亏锁不变。
        # 原订单会保留该笔计算基数，成交复核与滑点减量沿用同一上限。
        if candidate.levels.direction != 1 or not 0 < self.factor <= 1:
            raise ValueError("新多仓方向或仓位系数无效")
        return super().reserve(candidate, at, equity * self.factor, plan=plan)


class LongArm(DirectionArm):
    ledger_class = LongLedger

    def __init__(self, config, slip, rule, states):
        super().__init__(config, "long", slip)
        self.rule = rule
        self.states = states
        self.actions = Counter()

    def permits(self, end, row):
        return self.book.factor > 0 and super().permits(end, row)

    def decide(self, session, end, at, rows):
        self.book.factor = multiplier(self.rule, self.states[end])
        # 即使暂停也要消费正式批次，保护已有持仓，推进冷却和排名历史。
        before = len(self.book.entries)
        super().decide(session, end, at, rows)
        key = str(self.book.factor)
        self.actions["batches_" + key] += 1
        self.actions["reserved_" + key] += len(self.book.entries) - before

    def result(self):
        return dict(super().result(), actions=dict(self.actions))


def variants(config, states):
    trials = accounts(config)
    for slip, arms in trials.items():
        for rule in LONG_RULES:
            arms[rule] = LongArm(config, int(slip), rule, states)
        # 固定上轮的两个候选方案，不使用本轮成绩选择空头参数。
        arms["spy_2r"] = RegimeArm(config, int(slip), "spy", 2, states)
        arms["joint_1r"] = RegimeArm(config, int(slip), "joint", 1, states)
    return trials


def compare(config, days):
    states, sources = {}, {}
    for session, data in days:
        values, sources[data["day"]] = benchmarks(session, data)
        annotate(values, data)
        states.update(values)
    result = simulate(config, days, factory=lambda cfg: variants(cfg, states))
    summarize(result)
    for segment in result["segments"]:
        for arms in segment.values():
            for row in arms.values():
                row["vs_long"]["capital_delta"] = row["mean_capital_used"] - arms["long"]["mean_capital_used"]
    result.update(benchmarks=sources, states={t.isoformat(): v for t, v in states.items()},
                  lag_minutes=15, persistent_bars=2, unit_risk=config.risk.risk_per_trade)
    path = OUTPUT / f"{days[0][1]['day']}_{days[-1][1]['day']}_long_risk.json"
    atomic_json(path, json.loads(encode(result)))
    for segment in result["segments"]:
        dates = segment["0"]["long"]["daily"]
        print(f"{dates[0]['day']} ~ {dates[-1]['day']} 净收益 USD / 最大回撤 / 平均资金利用率，依次为 0、5、10 bp")
        for name in segment["0"]:
            cells = [f"{arms[name]['net']:+.2f} / {arms[name]['max_drawdown']:.3%}"
                     f" / {arms[name]['mean_capital_used']:.2%}" for arms in segment.values()]
            print(f"{name:10}  " + "  ".join(cells))
    print(f"多头风险研究报告 {path}")
    return result
