"""RSI65 分批入场研究。仅在离线账本内拆分同一笔计划的成交。"""

from functools import partial
import json
from math import fsum

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ...engine.execution import Execution
from ...engine.replay import encode
from ...market import MINUTE
from . import execution_study as single
from .direction_data import OUTPUT
from .directions import SLIPPAGE, simulate
from .momentum import forward


MODES = ("immediate", "pull70", "pull50", "breakout", "adaptive")


def plan(mode, close, vwap, atr):
    """首批比例、余量限价折让（bp）。只引用决策时已知的排名因子。"""
    if mode == "immediate":
        return 100, 0
    if mode == "breakout":
        return 50, 0
    if mode in ("pull70", "pull50"):
        return (70 if mode == "pull70" else 50), 10
    if mode != "adaptive":
        raise ValueError("未知分批入场方案")
    bp = single.discount("vwap", close, vwap, atr)
    if not bp:
        return 100, 0
    return (50 if close - vwap > 2 * atr else 70), bp


class SplitExecution(Execution):
    """先让原引擎复核整笔数量。只限制第一次的成交股数，保留余量冻结。"""

    def __init__(self, book, slip):
        super().__init__(book, slippage_bps=slip)
        self.first_pct = {}

    def _capacity(self, symbol, wanted):
        count = super()._capacity(symbol, wanted)
        order = self.book.working.get(symbol)
        if order and order.opening and not order.filled and count:
            return max(1, count * self.first_pct[symbol] // 100)
        return count

    def _review(self, order, at, quote):
        # 第二笔按含滑点价和已有均价中更不利者重审整笔。原数量只能缩减。
        price = quote * (1 + self.slip) if order.filled else quote
        return super()._review(order, at, price)


class SplitArm(single.ExecutionArm):
    def __init__(self, config, slip, states, mode):
        super().__init__(config, slip, states, "immediate")
        self.variant = mode
        self.execution = SplitExecution(self.book, slip)
        self.balance = {}

    def decide(self, session, end, at, rows):
        if self.balance:
            raise ValueError("上批剩余数量未清理")
        super().decide(session, end, at, rows)
        if not self.pending:
            return
        factors = self.rank.batches[-1]["factors"]
        for symbol in self.pending:
            row = rows[symbol]
            vwap = factors[symbol]["vwap"]
            pct, bp = plan(self.variant, row["close"], vwap, row["entry_atr"])
            self.execution.first_pct[symbol] = pct
            self.plans[symbol].update(pct=pct, bp=bp, vwap=vwap)

    def execute(self, end, symbol, at, quote, delay):
        order = self.pending[symbol]
        super().execute(end, symbol, at, quote, delay)
        if not order.filled:
            return
        item = self.records[-1]
        item.update(initial=order.filled, planned=order.quantity, added=0)
        # 全额路径可能因滑点和可用现金只成交部分股数，不能把它变成主动分批。
        if item["pct"] < 100 and order.remaining and self.book.working.get(symbol) is order:
            self.balance[symbol] = (order, item)

    def release(self, symbol, at, reason):
        order, item = self.balance.pop(symbol)
        if self.book.working.get(symbol) is order:
            self.book.cancel(order, at, reason)
        item["release"] = reason

    def finish(self, at):
        for symbol in list(self.balance):
            self.release(symbol, at, "end_of_window")
        super().finish(at)

    def minute(self, end, at, bars):
        # 先处理当前持仓的保护、止盈和风险锁。退出已撤销的余量永不复活。
        super().minute(end, at, bars)
        for symbol in sorted(self.balance):
            order, item = self.balance[symbol]
            offset = (end - order.signal_at) // MINUTE - 1
            if offset < 1:
                continue
            position = self.book.positions.get(symbol)
            bar = bars.get(symbol)
            if (self.book.working.get(symbol) is not order or not position or position.first_at
                    or position.shares != order.filled or symbol in self.execution.sold):
                self.release(symbol, at, "exit_or_risk")
            elif offset > single.WINDOW:
                self.release(symbol, at, "expired")
            elif not bar or bar.end != end or bar.available_at > at:
                self.release(symbol, at, "missing")
            elif any(self.inputs[2].get((order.signal_at + i * MINUTE, symbol), at + MINUTE) <= at
                     for i in range(1, offset + 2)):
                self.release(symbol, at, "revision")
            elif bar.low <= position.stop or bar.high >= min(position.first, position.target):
                self.release(symbol, at, "level_touched")
            elif self.trigger(item, bar.close):
                self.add(symbol, at, bar.close, offset)
            elif offset == single.WINDOW:
                self.release(symbol, at, "expired")
            else:
                item["previous"] = bar.close

    def trigger(self, item, price):
        if self.variant == "breakout":
            # 首价后先有完整分钟收盘突破 10 bp，下一份报价仍需站稳。
            threshold = item["first"] * 1.001
            return item["previous"] >= threshold and price >= threshold
        return price * (1 + self.execution.slip) <= item["limit"]

    def add(self, symbol, at, quote, offset):
        order, item = self.balance[symbol]
        price = quote * (1 + self.execution.slip)
        if price >= self.book.positions[symbol].first:
            self.release(symbol, at, "above_first_target")
            return
        self.execution._buy(order, at, quote)
        added = order.filled - item["initial"]
        if not added:
            self.release(symbol, at, "review_rejected")
            return
        if (order.filled > item["planned"] or order.remaining
                or self.variant != "breakout" and price > item["limit"] + 1e-9):
            raise ValueError("补足成交违反原计划数量或限价")
        item.update(fill=order.value / order.filled, fee=order.fees, shares=order.filled,
                    added=added, second=price, delay=offset)
        self.release(symbol, at, "added")
        self.peak = max(self.peak, self.book.equity)
        self.drawdown = max(self.drawdown, 1 - self.book.equity / self.peak)
        self.mark_drawdown()


def cohort(segments, labels, slip):
    """封账后按立即组的同一信号划分趋势。遗漏成交按零贡献计入，绝不反选赢家。"""
    usable, strong = set(), set()
    for segment in segments:
        for row in segment[slip]["immediate"]["executions"]:
            key = row["signal"], row["symbol"]
            path = labels[key]
            if 60 in path and 30 in path:
                usable.add(key)
                if path[30]["price"] > row["first"] and path[60]["price"] >= row["first"] * 1.005:
                    strong.add(key)
    result = {}
    for mode in MODES:
        trades = [r for segment in segments for r in segment[slip][mode]["cycles"]
                  if (r["signal"], r["symbol"]) in strong]
        net = fsum(t["net"] for t in trades)
        if mode == "immediate":
            base = net
        result[mode] = dict(complete=len(usable), strong=len(strong), captured=len(trades),
                            net=net, retention=net / base if base > 0 else None)
    return result


def metrics(report, labels):
    totals = single.summarize(report["segments"], MODES)
    for slip, group in totals.items():
        trends = cohort(report["segments"], labels, slip)
        for mode, result in group.items():
            records = [r for seg in report["segments"] for r in seg[slip][mode]["executions"]]
            planned = sum(r["planned"] for r in records)
            split = [r for r in records if r["pct"] < 100 and r["planned"] > r["initial"]]
            completed = [r for r in split if r["added"]]
            result.update(
                trend=trends[mode], split=len(split), added=len(completed),
                completed=sum(r["added"] + r["initial"] == r["planned"] for r in split),
                share_fill=sum(r["shares"] for r in records) / planned if planned else None,
                missing_vwap=sum(not r["vwap"] for r in records),
                second_savings=fsum((r["first"] * (1 + int(slip)/10000) - r["second"]) * r["added"]
                                    for r in completed),
            )
            if any(r["initial"] + r["added"] != r["shares"] or r["shares"] > r["planned"]
                   for r in records):
                raise ValueError("累计成交与冻结计划不一致")
    return totals


def compare(config, days, reference=None):
    days, states, audit = single.execution_inputs(config, days)
    batches = {s.date: d["batches"] for s, d in days}
    labels = {}

    def measure(session, bars):
        labels.update(forward(session, batches[session.date], bars))

    def accounts(cfg):
        return {str(slip): {m: SplitArm(cfg, slip, states, m) for m in MODES} for slip in SLIPPAGE}

    report = simulate(config, days, factory=accounts, pairing=partial(single.paired, modes=MODES),
                      after_day=measure)
    report.update(inputs=audit, totals=metrics(report, labels),
                  verified_accounts=single.verify_baseline(report, reference) if reference else 0,
                  depth=single.depth_audit(days, report))
    target = OUTPUT / f"{days[0][0].date}_{days[-1][0].date}_split_entry.json"
    atomic_json(target, json.loads(encode(report)))
    for slip, group in report["totals"].items():
        print(f"{slip} bp  净额 USD / 最大回撤 / 利用率 / 补足笔数 / 强趋势净额 USD")
        for mode, r in group.items():
            print(f"{mode:>10}  {r['net']:+.2f} / {r['drawdown']:.3%} / {r['utilization']:.2%}"
                  f" / {r['added']} / {r['trend']['net']:+.2f}")
    print("分批入场研究报告", target)
    return report
