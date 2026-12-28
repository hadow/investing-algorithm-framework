"""美股方向对照。三组分别记账，双向组内多空共用资金、风险预算和冷却。"""

from collections import Counter
from copy import deepcopy
import json
from math import isclose

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ...engine.execution import Execution
from ...engine.replay import encode
from ...market import MINUTE
from ...strategy.intraday_rank import Ranking
from ..entry.entry_execution import Arm, replay_day
from ..history.research_stats import cycles, summary
from .direction_data import OUTPUT
from .spread_report import replay_inputs


MODES = ("long", "short", "both")
SLIPPAGE = (0, 5, 10)


class DirectionArm(Arm):
    def __init__(self, config, mode, slip):
        if mode not in MODES or not config.combined or not config.allow_overnight:
            raise ValueError("要求当前美股增强版组合排名、允许隔夜和有效方向")
        super().__init__(config.model_copy(update={"allow_short": mode != "long"}), False)
        self.execution = Execution(self.book, slippage_bps=slip)
        self.rank = Ranking("combined")
        self.mode = mode
        self.daily = []
        self.missing = self.minutes = self.exposure = 0
        self.capital_used = self.peak_capital_used = 0

    def permits(self, end, row):
        return self.mode in ("both", row["entry_side"])

    def decide(self, session, end, at, rows):
        # 只限制新仓。反向分差仍要交给持仓退出逻辑，上一批因子仍需保留。
        selected = {s: dict(r, candidate=r["candidate"] and self.permits(end, r))
                    for s, r in rows.items()}
        cutoffs, bars, revisions = self.inputs
        rerank = self.rank.prepare(session, end, selected, bars, 1, revisions, cutoffs[end])
        super().decide(session, end, at, selected, rerank=rerank)

    def minute(self, end, at, bars):
        self.missing += len(self.book.positions.keys() - bars.keys())
        super().minute(end, at, bars)
        self.minutes += 1
        self.exposure += sum(abs(p.mark * p.signed_shares) for p in self.book.positions.values())
        # 仅统计已成交持仓的自有资金占用。空头剔除卖出所得，并计入浮亏追加抵押。
        used = sum(p.shares * (p.average if p.direction > 0 else max(p.average, p.mark))
                   for p in self.book.positions.values())
        self.capital_used += used
        self.peak_capital_used = max(self.peak_capital_used, used)

    def observe(self, end, offset, symbol, at, price, size=None):
        # 仅第一笔决策后分钟代理。不给缺失报价的候选使用后续更有利的价格。
        if offset == 0:
            super().observe(end, offset, symbol, at, price, size)
            self.peak = max(self.peak, self.book.equity)
            self.drawdown = max(self.drawdown, 1 - self.book.equity / self.peak)

    def finish_day(self):
        book = self.book
        self.daily.append(dict(day=str(book.day), net=book.equity - book.reference,
                               equity=book.equity, locked=book.locked, stale=sorted(book.stale),
                               positions=book.snapshot()["positions"]))

    def result(self):
        book = self.book
        initial = book.config.risk.initial_cash_usd
        pnl, symbols, counts = Counter(), Counter(), Counter()
        for order in book.orders.values():
            if not order.filled:
                continue
            side = "long" if order.direction == 1 else "short"
            if order.opening:
                counts[side] += 1
            value = (1 if order.side == "sell" else -1) * order.value - order.fees
            pnl[side] += value
            symbols[order.symbol] += value
        for symbol, p in book.positions.items():
            # 未平仓按最后可见价计算，保留有符号市值，不虚构样本末平仓。
            value = p.mark * p.signed_shares
            pnl["long" if p.direction == 1 else "short"] += value
            symbols[symbol] += value
        net = book.equity - initial
        if not isclose(sum(pnl.values()), net, abs_tol=1e-6):
            raise ValueError("多空贡献与权益变动不一致")
        closed = cycles(book.log)
        return dict(net=net, total_return=net / initial, max_drawdown=self.drawdown,
                    fees=book.fees, entries=dict(counts), pnl_by_side=dict(pnl), pnl_by_symbol=dict(symbols),
                    mean_gross_exposure=self.exposure / self.minutes / initial,
                    mean_capital_used=self.capital_used / self.minutes / initial,
                    peak_capital_used=self.peak_capital_used / initial, minutes=self.minutes,
                    closed=summary(closed), overnight_closed=sum(t["overnight"] for t in closed),
                    open_positions=book.snapshot()["positions"], pending_exits=sorted(book.working),
                    missing_position_minutes=self.missing, daily=self.daily, outcomes=dict(self.outcomes))


def accounts(config):
    return {str(bps): {mode: DirectionArm(config, mode, bps) for mode in MODES}
            for bps in SLIPPAGE}


def results(accounts_by_cost):
    return {bps: {mode: arm.result() for mode, arm in arms.items()}
            for bps, arms in accounts_by_cost.items()}


def paired(independent, coverage):
    """逐日重置只统计配对差额，不把独立样本拼成虚假的连续净值。"""
    groups = {}
    for name in ("all", "full"):
        days = [item for item, status in zip(independent, coverage, strict=True)
                if name == "all" or status["full"]]
        if not days:
            continue
        groups[name] = {}
        for slip in SLIPPAGE:
            rows = [d["results"][str(slip)] for d in days]
            net = {mode: sum(r[mode]["net"] for r in rows) for mode in MODES}
            better = [r["both"]["net"] > r["long"]["net"] for r in rows]
            lower = [r["both"]["max_drawdown"] < r["long"]["max_drawdown"] for r in rows]
            groups[name][str(slip)] = dict(days=len(rows), net=net, delta=net["both"] - net["long"],
                                         higher_net=sum(better), lower_drawdown=sum(lower),
                                         both_improved=sum(a and b for a, b in zip(better, lower, strict=True)))
    return groups


def simulate(config, days, *, factory=accounts, pairing=paired, after_day=None, prepare_inputs=None,
             two_day=False):
    segments, independent, coverage = [], [], []
    active = None
    previous, windows = None, []
    for session, data in days:
        inputs, bars, _ = replay_inputs(data, "minute")
        if prepare_inputs:
            prepare_inputs(session, data, inputs)
        if active is None:
            active = factory(config)
        fresh = factory(config)
        # 前一日独立账户的首日结果已封存，继续一天可隔离每个隔夜窗口的路径影响。
        groups = (active, fresh, previous) if previous else (active, fresh)
        arms = [arm for group in groups for row in group.values() for arm in row.values()]
        for arm in arms:
            arm.inputs = inputs
        batches = [dict(b, rows=list(b["rows"].values())) for b in data["batches"]]
        stats = replay_day(session, dict(data, batches=batches), bars, arms)
        for arm in arms:
            arm.finish_day()
        if after_day:
            # 当日所有账户完成撮合后，才允许独立统计历史成交的事后表现。
            after_day(session, bars)
        stats["candidates_by_side"] = dict(Counter(
            r["entry_side"] for b in batches for r in b["rows"] if r["candidate"]))
        coverage.append(stats)
        snapshot = results(fresh)
        independent.append(dict(day=data["day"], results=deepcopy(snapshot) if two_day else snapshot))
        # 决策或行情提前断流就截断该段，下一交易日重新从空仓开始。
        stats["full"] = len(batches) == data["expected"] and max(bars) >= session.close - MINUTE
        # 中间批次迟发不等于提前断流。尾批和尾盘行情都已采到时仍保留隔夜仓。
        expired = data.get("expired_count", 0)
        closed = (len(batches) + expired == data["expected"]
                  and stats["last_decision"] == session.close - 15 * MINUTE
                  and max(bars) >= session.close - MINUTE)
        if expired:
            stats.update(expired=expired, continuous=closed)
        if two_day:
            if previous:
                windows.append(dict(start=coverage[-2]["day"], end=data["day"],
                                    full=coverage[-2]["full"] and stats["full"],
                                    results=results(previous)))
            previous = fresh if closed else None
        if not stats["full"] and not (expired and closed):
            segments.append(results(active))
            active = None
        print(f"{data['day']} 完成 {len(fresh['0'])} 组、三档滑点和独立日回放", flush=True)
    if active is not None:
        segments.append(results(active))
    report = dict(config=config.config_hash(), trading_enabled=False, source="minute",
                  coverage=coverage, segments=segments, independent=independent,
                  paired=pairing(independent, coverage))
    if two_day:
        report["windows"] = windows
    return report


def compare(config, days):
    result = simulate(config, days)
    path = OUTPUT / f"{days[0][1]['day']}_{days[-1][1]['day']}_comparison.json"
    atomic_json(path, json.loads(encode(result)))
    for segment in result["segments"]:
        for slip, arms in segment.items():
            for mode, row in arms.items():
                daily = row["daily"]
                print(f"{daily[0]['day']} ~ {daily[-1]['day']} {slip:>2}bp {mode:5}"
                      f" 净收益 {row['net']:+.2f} USD 最大回撤 {row['max_drawdown']:.3%}"
                      f" 未平仓 {len(row['open_positions'])}")
    for name, costs in result["paired"].items():
        label = "所有日期" if name == "all" else "剔除提前中断日"
        item = costs["0"]
        print(f"逐日重置 {label}，双向相对多头净收益合计 {item['delta']:+.2f} USD，"
              f"收益和回撤同时改善 {item['both_improved']}/{item['days']} 天")
    print(f"方向对照报告 {path}")
    return result
