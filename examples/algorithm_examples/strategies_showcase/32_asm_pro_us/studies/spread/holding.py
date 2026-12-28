"""美股增强版五组持仓管理对照。仅修改退出政策，账户和撮合沿用正式组件。"""

from datetime import datetime
import json
from math import fsum

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ...engine.overnight import hourly_support as support_from_minutes
from ...engine.overnight import uses_hourly
from ...engine.replay import encode
from ...market import MINUTE
from ...paths import DIRECTORY
from ...strategy.intraday_rank import Ranking
from ..entry.entry_quotes import load
from .direction_data import OUTPUT
from .directions import SLIPPAGE, simulate
from .entry_upgrade import EntryArm
from .holding_data import prepare
from .holding_metrics import enrich


MODES = ("current", "flat", "grace", "hourly", "runner")


def hourly_support(session, end, symbol, inputs):
    """仅扣除在本次决策前已知的修订。后来的修订不能重写旧信号。"""
    cutoffs, bars, revisions = inputs
    cutoff = cutoffs.get(end, end)

    def visible(stamp):
        revised = revisions.get((stamp, symbol))
        if revised is not None and revised <= cutoff:
            return None
        return bars.get(stamp, {}).get(symbol)

    return support_from_minutes(session, end, cutoff, visible)


def protection(mode, position, symbol, session, end, row, inputs):
    """只替换新增的移动止损。原止损、保本、分差反转和账户风控均不撤销。"""
    if not position.first_at:
        return row
    carried = position.opened < session.open
    if mode == "grace" and carried and end == session.open + 15 * MINUTE:
        return dict(row, trail_long=position.stop)
    if not uses_hourly(mode, position, session, row):
        return row
    return dict(row, hourly_support=hourly_support(session, end, symbol, inputs))


class HoldingArm(EntryArm):
    def __init__(self, config, slip, states, mode):
        if mode in ("hourly", "runner"):
            config = config.with_trail(mode)
        super().__init__(config, slip, states)
        self.policy = mode
        self.rank = Ranking(config.spread.ranking)
        if mode == "flat":
            # 由正式 session_exit 产生退出，不能在日末直接清掉账本。
            self.book.config = config.model_copy(update={
                "allow_overnight": False, "spread": config.spread.model_copy(update={"overnight_limits": None}),
            })
        self.carry = {}
        self.log_start = 0
        self.changed = 0

    def decide(self, session, end, at, rows):
        self.session = session
        selected = dict(rows)
        for s, p in self.book.positions.items():
            if s in rows:
                selected[s] = protection(self.policy, p, s, session, end, rows[s], self.inputs)
                self.changed += int(selected[s] is not rows[s])
        if end >= session.close - 15 * MINUTE:
            selected = {s: dict(r, candidate=False) for s, r in selected.items()}
        super().decide(session, end, at, selected)

    def observe(self, end, offset, symbol, at, price, size=None):
        super().observe(end, offset, symbol, at, price, size)
        self.mark_drawdown()

    def minute(self, end, at, bars):
        if self.book.day != getattr(self, "day", None):
            self.day = self.book.day
            self.first = bars
            self.day_peak = self.book.reference
            self.day_drawdown = 0
        super().minute(end, at, bars)
        self.mark_drawdown()

    def mark_drawdown(self):
        self.day_peak = max(self.day_peak, self.book.equity)
        self.day_drawdown = max(self.day_drawdown, 1 - self.book.equity / self.day_peak)

    def finish_day(self):
        super().finish_day()
        events = self.book.log[self.log_start:]
        self.log_start = len(self.book.log)
        exits = [e for e in events if e.get("fill_qty") and e["side"] == "sell"
                 and e["entry_id"] in self.carry
                 and datetime.fromisoformat(e["at"]) < self.session.open + 60 * MINUTE]
        # 已发生交易的后验标签仅用于报告，不允许传回排名、持仓或撮合过程。
        gap = {s: (self.first[s].open - mark) * shares
               for s, mark, shares in self.carry.values() if s in self.first}
        self.daily[-1].update(
            opening_prices={s: self.first[s].open for s, _, _ in self.carry.values() if s in self.first},
            carried=len(self.carry), gap=fsum(gap.values()) if len(gap) == len(self.carry) else None,
            gap_missing=len(self.carry) - len(gap),
            opening_sales=after_sales(self.session, exits, self.inputs[1]),
            day_drawdown=self.day_drawdown, cumulative_drawdown=self.drawdown,
            trail_overrides=self.changed, missing_minutes=self.missing,
        )
        self.changed = 0
        self.carry = {p.entry_id: (s, p.mark, p.shares) for s, p in self.book.positions.items()}

    def result(self):
        result = super().result()
        for trade in result["closed_trades"]:
            trade["shares"] = self.book.orders[trade["entry_id"]].filled
        return result


def after_sales(session, events, bars):
    """正盘收盘与尾盘倒数一分钟分别记录，缺失的收盘价仅在封账后查日线。"""
    sales = []
    for e in events:
        at = datetime.fromisoformat(e["at"])
        minute = at.replace(second=0, microsecond=0)
        if minute < at:
            minute += MINUTE
        row = {k: e[k] for k in ("symbol", "at", "reason", "price", "fill_qty")}
        for label, end in (("m30", minute + 30 * MINUTE), ("m60", minute + 60 * MINUTE),
                           ("late", session.close - MINUTE), ("close", session.close)):
            bar = bars.get(end, {}).get(e["symbol"])
            row[label] = (bar.close - e["price"]) * e["fill_qty"] if bar and end > at else None
        sales.append(row)
    return sales


def paper_sales(session, bars):
    """仅统计隔夜仓开盘一小时内的模拟卖出，按原入场时间排除当天重新买入。"""
    path = DIRECTORY / str(session.date) / "asm-account.json"
    if not path.exists():
        return None
    events = [e for e in load(path)["log"] if e.get("fill_qty") and e["side"] == "sell"
              and datetime.fromisoformat(e["signal_at"]) < session.open
              and session.open <= datetime.fromisoformat(e["at"]) < session.open + 60 * MINUTE]
    return after_sales(session, events, bars)


def assess(report):
    """不跨断流拼接。连续段最后一日仅做留尾检查，累计收益与回撤须在各档成本均不劣。"""
    complete = {c["day"] for c in report["coverage"] if c["full"]}
    segments = [s for s in report["segments"] if len(s["0"]["current"]["daily"]) >= 3
                and all(d["day"] in complete for d in s["0"]["current"]["daily"])]
    if not segments:
        return []
    accepted = []
    for name in MODES[1:]:
        checks = []
        for segment in segments:
            for slip in map(str, SLIPPAGE):
                arms = segment[slip]
                base, trial = arms["current"], arms[name]
                a, b = base["daily"], trial["daily"]
                checks.append(
                    trial["net"] >= base["net"] and trial["max_drawdown"] <= base["max_drawdown"]
                    and b[-2]["equity"] >= a[-2]["equity"]
                    and b[-2]["cumulative_drawdown"] <= a[-2]["cumulative_drawdown"]
                    and b[-1]["net"] >= a[-1]["net"]
                    and not any(day["stale"] or day["gap_missing"] for day in a + b)
                    and (slip != "0" or trial["net"] > base["net"]))
        if all(checks):
            accepted.append(name)
    return accepted


def compare(config, days):
    if (not config.dual_index_pause or config.allow_short or not config.allow_overnight
            or not config.overnight_limits or config.spread.ranking != "quality"
            or config.min_rr != 1.3 or config.spread.entry_above != 12):
        raise ValueError("持仓对照要求原门槛、质量排序、双指数暂停及隔夜双限的只做多配置")
    config = config.with_trail("signal")
    # 补齐池外退出行和过滤过期批次时，不改写其他研究共享的输入归档。
    days = [(session, dict(data, batches=[dict(b, rows=dict(b["rows"])) for b in data["batches"]]))
            for session, data in days]
    states, audit = prepare(config, days)

    def accounts(cfg):
        return {str(slip): {m: HoldingArm(cfg, slip, states, m) for m in MODES} for slip in SLIPPAGE}

    paper = {}

    def collect(session, bars):
        paper[str(session.date)] = paper_sales(session, bars)

    report = simulate(config, days, factory=accounts, pairing=lambda *_: {}, after_day=collect)
    report.update(inputs=audit, paper_opening_sales=paper, accepted=assess(report))
    enrich(report)
    path = OUTPUT / f"{days[0][1]['day']}_{days[-1][1]['day']}_holding.json"
    atomic_json(path, json.loads(encode(report)))
    for segment in report["segments"]:
        daily = segment["0"]["current"]["daily"]
        print(f"{daily[0]['day']} 至 {daily[-1]['day']} 净收益 USD / 最大回撤，依次为 0、5、10 bp")
        for name in MODES:
            cells = [f"{arms[name]['net']:+.2f} / {arms[name]['max_drawdown']:.3%}"
                     for arms in segment.values()]
            print(f"{name:10}  " + "  ".join(cells))
        print("零滑点 平均盈利/平均亏损、平均持仓分钟、资金利用率、隔夜跳空美元差额和缺失数")
        for name, arm in segment["0"].items():
            gap = arm["overnight_gap"]
            ratio, minutes = arm["payoff_ratio"], arm["closed"]["holding_minutes"]
            print(f"{name:10}  {ratio and round(ratio, 3)}  {minutes and round(minutes, 1)}  "
                  f"{arm['mean_capital_used']:.2%}  {round(gap['net'], 2) if gap['observed'] else '—'}  "
                  f"{gap['missing']}")
    print(f"通过方案 {report['accepted']}，报告 {path}")
    return report
