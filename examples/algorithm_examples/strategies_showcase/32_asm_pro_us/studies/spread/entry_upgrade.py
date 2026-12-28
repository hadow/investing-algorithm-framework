"""只做多的入场门槛与双指数暂停对照。三组共用旧门槛下可见的全池评分。"""

from datetime import datetime
import json
from math import fsum

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ...engine.replay import encode
from ..history.research_stats import cycles
from .direction_data import OUTPUT
from .directions import SLIPPAGE, DirectionArm, simulate
from .short_regimes import benchmarks


LABELS = {"original": "原策略", "thresholds": "仅提高门槛", "combined": "新门槛及双指数暂停"}


def profiles(config):
    if not config.combined or config.allow_short or config.spy_trend_filter:
        raise ValueError("入场对照要求美股增强版组合排名、只做多且关闭 SPY 趋势过滤")

    def rule(spread, rr, pause):
        return config.model_copy(update={
            "spread": config.spread.model_copy(update={
                "entry_above": spread, "ranking": "combined", "overnight_limits": None,
            }),
            "min_rr": rr, "dual_index_pause": pause,
        })

    return dict(original=rule(12.0, 1.3, False), thresholds=rule(16.0, 1.5, False),
                combined=rule(16.0, 1.5, True))


def eligible(config, row, state):
    # 净 RR 分项不依赖门槛。新门槛只会收紧旧候选，不能复活预热不足等被拒的信号。
    return (row["candidate"] and row["entry_side"] == "long"
            and row["spread"] > config.spread.entry_above and row["rr_long"] >= config.min_rr
            and not (config.dual_index_pause and state["ready"] and state["joint"]))


class EntryArm(DirectionArm):
    def __init__(self, config, slip, states):
        super().__init__(config, "long", slip)
        self.states = states

    def permits(self, end, row):
        # 行情仍逐批进入排名、退出和冷却处理。成交复核由各组自己的账本执行。
        return eligible(self.book.config, row, self.states[end])

    def result(self):
        row = super().result()
        # 保留各自真实发生的完整持仓周期，便于核对胜率和隔夜损益。
        row["closed_trades"] = cycles(self.book.log)
        if row["entries"].get("long", 0) != row["closed"]["trades"] + len(row["open_positions"]):
            raise ValueError("开仓次数与已平仓、未平仓周期不符")
        return row


def paired(independent, coverage):
    """剔除断流日，按独立日检查收益差是否依赖某一天。"""
    days = [d["results"] for d, c in zip(independent, coverage, strict=True) if c["full"]]
    result = {}
    for cost in SLIPPAGE:
        slip = str(cost)
        result[slip] = {}
        for after, before in (("thresholds", "original"), ("combined", "thresholds"),
                              ("combined", "original")):
            deltas = [d[slip][after]["net"] - d[slip][before]["net"] for d in days]
            result[slip][f"{after}_vs_{before}"] = dict(
                days=len(days), higher_net=sum(x > 0 for x in deltas),
                lower_drawdown=sum(d[slip][after]["max_drawdown"] < d[slip][before]["max_drawdown"]
                                   for d in days),
                net_delta=fsum(deltas) if days else None,
                worst_leave_one_out=fsum(deltas) - max(deltas) if len(days) > 1 else None)
    return result


def compare(config, days):
    rules = profiles(config)
    states, sources = {}, {}
    for session, data in days:
        values, sources[data["day"]] = benchmarks(session, data)
        for batch in data["batches"]:
            state = values[datetime.fromisoformat(batch["end"])]
            state["candidates"] = {name: sum(eligible(rule, row, state) for row in batch["rows"].values())
                                   for name, rule in rules.items()}
        states.update(values)

    def accounts(_):
        return {str(slip): {name: EntryArm(rule, slip, states) for name, rule in rules.items()}
                for slip in SLIPPAGE}

    result = simulate(rules["original"], days, factory=accounts, pairing=paired)
    result.update(benchmarks=sources, states={t.isoformat(): v for t, v in states.items()},
                  lag_minutes=15, bindings={data["day"]: data["binding"] for _, data in days},
                  profiles={name: dict(config=rule.config_hash(), entry_above=rule.spread.entry_above,
                                       min_rr=rule.min_rr, dual_index_pause=rule.dual_index_pause)
                            for name, rule in rules.items()})
    path = OUTPUT / f"{days[0][1]['day']}_{days[-1][1]['day']}_entry_upgrade.json"
    atomic_json(path, json.loads(encode(result)))
    for segment in result["segments"]:
        daily = segment["0"]["original"]["daily"]
        print(f"{daily[0]['day']} 至 {daily[-1]['day']}  净收益 / 收益率 / 最大回撤 / 开仓 / 平仓 / 胜率 / 平均资金利用率")
        for slip, arms in segment.items():
            for name, row in arms.items():
                closed = row["closed"]
                win = "—" if not closed["trades"] else f"{closed['win_rate']:.2%}"
                print(f"{slip:>2}bp {LABELS[name]}  {row['net']:+.2f} USD / {row['total_return']:+.3%}"
                      f" / {row['max_drawdown']:.3%} / {row['entries'].get('long', 0)}"
                      f" / {closed['trades']} / {win} / {row['mean_capital_used']:.2%}")
    print(f"入场调整对照报告 {path}")
    return result
