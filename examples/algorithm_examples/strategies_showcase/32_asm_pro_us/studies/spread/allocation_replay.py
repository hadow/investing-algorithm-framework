"""按真实日初持仓、发布时刻和可见分钟，比较限价挂单与同批仓位分配。"""

from collections import Counter
from datetime import datetime
from decimal import Decimal, ROUND_FLOOR
from math import fsum, isclose, isfinite
from types import SimpleNamespace

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ...config import load_config
from ...engine.execution import Execution
from ...engine.ledger import Ledger, Position
from ...market import MINUTE
from ...paths import DEFAULT_CONFIG
from ...strategy.enhanced import Candidate
from ...strategy.scan import account_order
from ...strategy.space import Levels
from ..entry.entry_execution import GRACE
from .allocation_audit import audit
from .allocation_inputs import arguments, inputs
from .direction_data import OUTPUT


def variants(config):
    """同一批预定义对照，0 分钟表示不主动处理超龄买单。"""
    if config.allow_short or not config.overnight_limits:
        raise ValueError("要求美股多头且启用隔夜风控的基准")
    # 历史报告的 current 始终是切换前的顺序预留，不能随正式配置切换。
    config = config.model_copy(update={"risk": config.risk.model_copy(update={"allocation": None})})
    rules = {"current": config}
    for method, floors in (("ranked", (0,)), ("minimum", (1, 2)),
                           ("proportional", (2,)), ("balanced", (0, 1, 2)),
                           ("strict_proportional", (1, 1.5, 2, 2.5, 3))):
        for floor in floors:
            for wait in (0, 15, 30, 45, 60):
                if method == "ranked" and not wait:
                    continue
                values = config.model_dump()
                values["risk"]["allocation"] = dict(method=method, target_weight=config.risk.max_position_weight,
                                                   min_weight=floor / 100, review_minutes=wait or None)
                rules[f"{method}_{floor}_{wait}"] = type(config).model_validate(values)
    return rules


class ReplayLedger(Ledger):
    """模拟撤单回报延迟。发出请求后冻结仍在，下一分钟先处理可能在途的成交。"""

    def __init__(self, config):
        super().__init__(config)
        self.requests = {}

    def cancel(self, order, at, reason, status="cancelled"):
        if reason == "cash_timeout":
            self.requests[order.id] = order
        else:
            super().cancel(order, at, reason, status)

    def confirm(self, at):
        for order in self.requests.values():
            if self.working.get(order.symbol) is order:
                super().cancel(order, at, "cash_timeout", "timeout")
        self.requests.clear()


def opening_book(config, previous, account, session):
    book = ReplayLedger(config)
    book.cash = account["cash"]
    for s, entry in previous["positions"].items():
        values = dict(entry, mark=account["marks"][s])
        for key in ("opened", "signal_at", "first_at"):
            if values[key]:
                values[key] = datetime.fromisoformat(values[key])
        book.positions[s] = Position(**values)
    book.session(session)
    if not isclose(book.reference, account["equity"], abs_tol=1e-6):
        raise ValueError("日初净值未对齐")
    return book


class Replay:
    def __init__(self, config, previous, account, session, bp, pricing="signal"):
        self.book = opening_book(config, previous, account, session)
        self.session = session
        self.engine = Execution(self.book, slippage_bps=bp)
        self.peak = self.book.reference
        self.drawdown = self.frozen = self.used = 0.
        self.missing = self.trail_missing = self.minutes = 0
        self.last = {}
        self.pricing = pricing
        self.limits = {}

    def decide(self, report, trails, at):
        book = self.book
        end = datetime.fromisoformat(report["end"])
        rows = {}
        for row in report["results"]:
            s = row["symbol"]
            if not row.get("available_at") or s not in book.occupied:
                continue
            if datetime.fromisoformat(row["available_at"]) > at:
                raise ValueError("决策引用未来信号")
            trail = trails.get(s)
            if trail is None:
                self.trail_missing += int(s in book.positions and bool(book.positions[s].first_at))
                trail = float("nan")
            rows[s] = dict(row, trail_long=trail)
            for key in ("score_long", "score_short"):
                if rows[s][key] is None:
                    rows[s][key] = float("nan")
        self.engine.signal_close(at, rows, self.session)
        blocked = self.engine.sold | book.occupied
        self.engine.sold.clear()
        if end >= self.session.close - 15 * MINUTE:
            return
        candidates = []
        signals = {r["symbol"]: r for r in report["results"] if r["candidate"]}
        for s in account_order(report, blocked):
            if s in blocked or (s in self.last and end - self.last[s] < 90 * MINUTE):
                continue
            r = signals[s]
            if not r["selected"] or datetime.fromisoformat(r["available_at"]) > at:
                raise ValueError("候选不在可见选股范围内")
            candidates.append(Candidate(s, end, Levels(r["close"], r["stop_long"], r["target_long"])))
        for c, order in book.reserve_ranked(candidates, at, min(book.equity, book.config.risk.capital)):
            if order:
                self.last[c.symbol] = end

    def mark(self):
        self.peak = max(self.peak, self.book.equity)
        self.drawdown = max(self.drawdown, 1 - self.book.equity / self.peak)

    def minute(self, at, bars):
        b, engine = self.book, self.engine
        self.missing += len(b.positions.keys() - bars.keys())
        for s, p in b.positions.items():
            if p.first_at and s in bars and bars[s].start >= p.first_at:
                p.stop = max(p.stop, p.average)
        engine.close_minute(at, bars)
        for s, order in list(b.working.items()):
            if not order.opening and s in bars and order.created < at:
                engine._sell(order, at, bars[s].close)
        for s, order in list(b.working.items()):
            bar = bars.get(s)
            if not order.opening or b.working.get(s) is not order:
                continue
            if self.pricing == "next" and order.id not in self.limits:
                # 下一分钟收盘代理首次报价，报价前的高低价不得用于撮合。
                if not bar or bar.start != order.signal_at or not bar.volume:
                    b.cancel(order, at, "missing_quote")
                    continue
                price = float(Decimal(str(bar.close)).quantize(Decimal(".01"), rounding=ROUND_FLOOR))
                if engine._review(order, at, price):
                    self.limits[order.id] = price
                continue
            # 决策发布所在分钟的低点可能早于委托，整根跳过。限价必须被穿透。
            if not bar or bar.start < order.created or not bar.volume:
                continue
            limit = self.limits.get(order.id)
            if limit is None:
                limit = float(Decimal(str(order.levels.entry)).quantize(Decimal(".01"), rounding=ROUND_FLOOR))
            if bar.low * (1 + engine.slip) > limit or not engine._review(order, at, limit):
                continue
            engine._fill(order, at, order.remaining, limit)
            # 同分钟触及保护价按不利顺序处理，不在该分钟追认止盈。
            p = b.positions[s]
            p.mark = bar.close
            if bar.low <= p.stop:
                engine._sell(b.exit(s, at, "stop"), at, min(bar.open, p.stop))
            b.guard(at)
        b.confirm(at)
        self.mark()

    def sample(self):
        b = self.book
        self.minutes += 1
        self.frozen += b.frozen
        self.used += fsum(p.shares * p.mark for p in b.positions.values())
        if b.available < -1e-6 or not isfinite(b.equity):
            raise ValueError("资金账不平或估值异常")

    def result(self):
        b = self.book
        buys = [o for o in b.orders.values() if o.opening and o.filled]
        rejected = Counter(e["reason"] for e in b.log if e["kind"] == "risk_rejected")
        rule = b.config.risk.allocation
        if rule and rule.strict_minimum:
            if any(o.value + 1e-6 < o.equity * rule.min_weight for o in buys):
                raise ValueError("完整成交低于最低开仓规模")
        return dict(net=b.equity - b.reference, fees=b.fees, drawdown=self.drawdown, entries=len(buys),
                    tiny=sum(o.value < 1000 for o in buys), small=sum(o.value < 2000 for o in buys),
                    frozen=self.frozen / self.minutes, utilization=self.used / self.minutes / b.reference,
                    attempts=sum(e["kind"] == "cash_timeout" for e in b.log),
                    cancelled=[o.symbol for o in b.orders.values() if o.status == "timeout"],
                    missing=self.missing, trail_missing=self.trail_missing, stale=sorted(b.stale),
                    locked=b.locked, rejected=dict(rejected), ending=len(b.positions),
                    fills=[dict(symbol=o.symbol, signal=o.signal_at.isoformat(), value=o.value,
                                shares=o.filled) for o in buys])


def replay(session, rules, pricing="signal"):
    ledger, previous, account, reports, frozen = inputs(str(session.date))
    checked = audit(ledger, reports, rules)
    groups = {str(bp): {k: Replay(c, previous, account, session, bp, pricing) for k, c in rules.items()}
              for bp in (0, 5, 10)}
    arms = [arm for group in groups.values() for arm in group.values()]
    events = {}
    for r in reports:
        end = datetime.fromisoformat(r["end"])
        published = datetime.fromisoformat(r["published_at"])
        if not session.open < end <= published or end in events:
            raise ValueError("决策时间或批次重复")
        if published < end + MINUTE:
            events[end] = (published, r)
    end = session.open
    until = min(session.close, datetime.fromisoformat(max(frozen["minutes"])))
    if not events or max(events) > until:
        raise ValueError("分钟行情未覆盖最后的发布决策")
    while end < until:
        end += MINUTE
        event = events.get(end)
        at = event[0] if event else end + GRACE
        bars = {s: SimpleNamespace(start=end - MINUTE, open=o, high=h, low=l, close=c, volume=v)
                for s, (o, h, l, c, v) in frozen["minutes"].get(end.isoformat(), {}).items()}
        for arm in arms:
            arm.minute(at, bars)
            if event:
                arm.decide(event[1], frozen["trails"][event[1]["end"]], at)
            arm.sample()
    return dict(day=str(session.date), reference=account["equity"], binding=frozen["binding"],
                audit=checked, through=until.isoformat(), observed=len(frozen["minutes"]),
                source_config=ledger["binding"]["config"], batches=len(events), expired=len(reports)-len(events),
                results={s: {k: arm.result() for k, arm in g.items()} for s, g in groups.items()})


def summarize(days):
    result = {}
    for s, group in days[0]["results"].items():
        result[s] = {}
        for key in group:
            rows = [d["results"][s][key] for d in days]
            diff = [row["net"] - d["results"][s]["current"]["net"]
                    for row, d in zip(rows, days, strict=True)]
            values = {k: sum(r[k] for r in rows)
                      for k in ("net", "entries", "fees", "tiny", "small", "attempts", "missing")}
            result[s][key] = dict(**values, delta=fsum(diff), without_best=fsum(diff)-max(diff),
                                  better=sum(x > 1e-6 for x in diff), worse=sum(x < -1e-6 for x in diff),
                                  drawdown=max(r["drawdown"] for r in rows), worst=min(r["net"] for r in rows),
                                  frozen=fsum(r["frozen"] for r in rows)/len(rows),
                                  utilization=fsum(r["utilization"] for r in rows)/len(rows),
                                  cancelled=sum(len(r["cancelled"]) for r in rows))
    return result


def main():
    args, sessions = arguments(__doc__)
    config = load_config(DEFAULT_CONFIG)
    rules = variants(config)
    days = []
    for session in sessions:
        days.append(replay(session, rules, args.pricing))
        print(session.date, len(rules), "种方案、三档成交条件回放完成", flush=True)
    result = dict(config=rules["current"].config_hash(), formal_config=config.config_hash(),
                  pricing=args.pricing, trading_enabled=False, days=days, totals=summarize(days),
                  profiles={k: r.risk.model_dump() for k, r in rules.items()})
    path = OUTPUT / f"{args.start}_{args.end}_allocation_replay_{args.pricing}.json"
    atomic_json(path, result)
    print(path)


if __name__ == "__main__":
    main()
