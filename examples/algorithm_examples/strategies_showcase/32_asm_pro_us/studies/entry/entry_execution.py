"""收盘确认后两套独立的研究账本。所有成交均为本地估算。"""

from collections import Counter, defaultdict
from dataclasses import replace
from datetime import datetime, timedelta
from math import isfinite
from statistics import median

from ...strategy.enhanced import Candidate
from ...data.events import minute_change
from ...engine.execution import Execution
from ...engine.ledger import Ledger
from ...market import MINUTE
from ..history.research_stats import cycles, summary
from ...strategy.scan import rank_candidates
from ...strategy.space import Levels
from ...engine.shadow import unpack


OFFSETS = (0, 5, 10)
GRACE = timedelta(seconds=10)


def visible_minutes(folder, load, cutoffs, revisions):
    """按接收批次冻结分钟。迟到的更正不能反向改变已经发生的观察。"""
    first, conflicts = {}, set()
    for path in sorted((folder / "feed").glob("*.json")):
        batch = load(path)
        received = datetime.fromisoformat(batch["at"])
        for payload, audit in zip(batch["rows"], batch["audit"], strict=True):
            obs = replace(unpack(payload), source=audit["source"])
            end = obs.start + MINUTE
            cutoff = cutoffs.get(end, end + GRACE)
            key = end, obs.symbol
            if obs.available_at > received:
                raise ValueError("接收批次含未来观测")
            if received > cutoff:
                if key in first and minute_change(first[key], obs) == "revision":
                    revisions.setdefault(key, received)
                continue
            if minute_change(first.setdefault(key, obs), obs) == "revision":
                conflicts.add(key)
    bars = defaultdict(dict)
    for key, obs in first.items():
        if key not in conflicts and obs.bar:
            bars[key[0]][obs.symbol] = obs.bar
    return bars


class Arm:
    ledger_class = Ledger

    def __init__(self, config, wait):
        self.book = self.ledger_class(config)
        self.execution = Execution(self.book)
        self.wait = wait
        self.tick = Counter()
        self.last = {}
        self.pending = {}
        self.references = {}
        self.comparisons = Counter()
        self.outcomes = Counter()
        self.buys = {}
        self.peak = self.book.equity
        self.drawdown = 0

    def decide(self, session, end, at, rows, *, formal=True, cooldown=6, rerank=None):
        """两组在同一正式批次排名并预留现金。等待期间不能挪用已冻结资金。"""
        book = self.book
        if formal:
            self.execution.signal_close(at, rows, session)
        self.tick.update(rows.keys())
        eligible = []
        for row in rank_candidates(rows.values(), by_spread=True):
            symbol = row["symbol"]
            if (symbol in self.execution.sold or symbol in book.occupied
                    or self.tick[symbol] - self.last.get(symbol, -cooldown) < cooldown):
                self.outcomes["held_sold_or_cooldown"] += 1
                continue
            eligible.append(row)
        # 离线排名对照仅调整可尝试顺序，资金与名额仍由共享账本逐笔判断。
        batch = []
        for row in (rerank(eligible) if rerank else eligible):
            symbol = row["symbol"]
            side = row.get("entry_side", "long")
            levels = Levels(row["close"], row[f"stop_{side}"], row[f"target_{side}"],
                            direction=-1 if side == "short" else 1)
            batch.append(Candidate(symbol, end, levels))
        equity = min(book.equity, book.config.risk.initial_cash_usd)
        for candidate, order in book.reserve_ranked(batch, at, equity):
            symbol = candidate.symbol
            if not order:
                self.outcomes["risk_rejected"] += 1
                continue
            self.last[symbol] = self.tick[symbol]
            self.pending[symbol] = order
        if formal:
            self.execution.sold.clear()

    def cancel(self, symbol, at, reason):
        order = self.pending.pop(symbol)
        if self.book.working.get(symbol) is order:
            self.book.cancel(order, at, reason)
        self.outcomes[reason] += 1

    def minute(self, end, at, bars):
        """卖出和保护按两组相同的分钟代理处理，不追溯入场前高低点。"""
        for s, order in list(self.pending.items()):
            if self.book.working.get(s) is not order:
                self.cancel(s, at, "risk_cancel")
                continue
            if self.wait and end > order.signal_at:
                bar = bars.get(s)
                if not bar:
                    self.cancel(s, at, "minute_missing")
                elif bar.low <= order.levels.stop or bar.high >= order.levels.target:
                    self.cancel(s, at, "level_touched")
        for s, p in self.book.positions.items():
            if p.first_at and s in bars and bars[s].start >= p.first_at:
                p.stop = (max if p.direction == 1 else min)(p.stop, p.average)
        self.execution.close_minute(at, bars)
        for s, order in list(self.book.working.items()):
            if not order.opening and s in bars and end > order.created:
                self.execution._sell(order, at, bars[s].close)
        self.peak = max(self.peak, self.book.equity)
        self.drawdown = max(self.drawdown, 1 - self.book.equity / self.peak)

    def observe(self, end, offset, symbol, at, price, size=None):
        order = self.pending.get(symbol)
        if not order or order.signal_at != end or at <= order.created:
            return
        if self.book.working.get(symbol) is not order:
            self.cancel(symbol, at, "risk_cancel")
            return
        if (order.direction * (price - order.levels.stop) <= 0
                or order.direction * (order.levels.target - price) <= 0):
            self.cancel(symbol, at, "level_touched")
            return
        if offset == 0 and self.wait:
            order.first_quote = at
            self.references[symbol] = price
            return
        if self.wait:
            self.comparisons[symbol] += 1
            if not order.first_quote or price >= self.references[symbol]:
                return
            # 第一次更便宜且仍通过净 RR 和仓位复核的报价生效，不能事后选最低价。
            if not self.book.entry_review(order.levels, order.equity, order=order, quote=price).shares:
                return
        elif offset:
            return
        if size is not None:
            order.quantity = min(size, order.quantity)
        self.execution._buy(order, at, price)
        self.pending.pop(symbol)
        if order.filled:
            self.buys[end, symbol] = dict(offset=offset, at=at, price=price, shares=order.filled)
            self.outcomes[f"entered_{offset}"] += 1
        else:
            self.outcomes["quote_rejected"] += 1

    def finish(self, at):
        for symbol in list(self.pending):
            complete = symbol in self.references and self.comparisons[symbol] == 2
            self.cancel(symbol, at, "no_improvement" if complete else "missing_quote")
        self.references.clear()
        self.comparisons.clear()

    def report(self):
        fills = [e for e in self.book.log if e.get("fill_qty")]
        return dict(outcomes=dict(self.outcomes), entries=len(self.buys),
                    equity_change=self.book.equity - self.book.config.risk.initial_cash_usd,
                    fees=self.book.fees, drawdown=self.drawdown,
                    turnover=sum(e["fill_qty"] * e["price"] for e in fills) /
                    self.book.config.risk.initial_cash_usd,
                    open_positions={s: p.shares for s, p in self.book.positions.items()},
                    stale=sorted(self.book.stale), closed=summary(cycles(self.book.log)))


def compare(arms):
    base, wait = arms
    matches = sorted(base.buys.keys() & wait.buys.keys())
    savings = [10000 * (1 - wait.buys[key]["price"] / base.buys[key]["price"]) for key in matches]
    return dict(immediate=base.report(), wait=wait.report(), matched=len(matches),
                missed=len(base.buys.keys() - wait.buys.keys()),
                wait_only=len(wait.buys.keys() - base.buys.keys()),
                median_saving_bps=median(savings) if savings else None,
                pairs=[dict(end=end, symbol=s, immediate=base.buys[end, s], wait=wait.buys[end, s])
                       for end, s in matches])

def replay_day(session, archive, bars, arms, snapshots=None, revisions=None):
    """事件顺序是已闭合分钟、正式信号、随后取得的报价。无报价时禁止混用代理。"""
    batches = {datetime.fromisoformat(b["end"]): b for b in archive["batches"]}
    if not batches:
        raise ValueError("缺少正式决策")
    for arm in arms:
        arm.book.session(session)
        arm.execution.sold.clear()
    samples, signals = Counter(), Counter()
    # 同一分钟报价必须先于下一次收盘处理，历史代理只能在下一分钟闭合后使用。
    events = []
    for end, batch in batches.items():
        published = datetime.fromisoformat(batch["published_at"])
        for row in batch["rows"]:
            if not row["candidate"]:
                continue
            s = row["symbol"]
            signals[s] += 1
            for offset in OFFSETS:
                slot = end + offset * MINUTE
                after = published if offset == 0 else slot + GRACE
                if snapshots is None:
                    bar = bars.get(slot + MINUTE, {}).get(s)
                    if not bar:
                        continue
                    price, size, at = bar.close, None, slot + MINUTE + GRACE
                else:
                    record = snapshots.get((end, s, offset))
                    if not record:
                        continue
                    price, size = record["ask"], record["ask_size"]
                    at = datetime.fromisoformat(record["received_at"])
                    stamp = datetime.fromisoformat(record["quote_at"])
                    requested = datetime.fromisoformat(record["requested_at"])
                    depth_request = datetime.fromisoformat(record["depth_requested_at"])
                    if (not after < requested <= depth_request <= at < slot + MINUTE
                            or stamp > depth_request
                            or not after < stamp <= at or not 0 < record["bid"] <= price
                            or type(size) is not int or size < 1):
                        raise ValueError("盘口不符合决策时序或数量要求")
                if not isfinite(price) or price <= 0 or not after < at < session.close:
                    continue
                events.append((at, 2, end, offset, s, price, size))
                samples[offset] += 1
    # 末批可能在发布后即断流。只推进到已观测的最后一刻，不虚构剩余交易时段。
    last_observation = max(max(bars), max(batches), *(e[2] + e[3] * MINUTE for e in events))
    until = min(session.close, max(batches) + 15 * MINUTE, last_observation)
    for i in range(1, (until - session.open) // MINUTE + 1):
        end = session.open + i * MINUTE
        at = datetime.fromisoformat(batches[end]["published_at"]) if end in batches else end + GRACE
        events.append((at, 0, end))
        if end in batches:
            events.append((at, 1, end))
    events.sort()
    for at, kind, end, *extra in events:
        for arm in arms:
            if kind == 0:
                arm.minute(end, at, bars.get(end, {}))
            elif kind == 1:
                arm.finish(at)
                rows = {r["symbol"]: dict(r, **{k: float("nan") for k in (
                    "score_long", "score_short", "trail_long", "trail_short") if k in r and r[k] is None})
                        for r in batches[end]["rows"]}
                arm.decide(session, end, at, rows)
            else:
                offset, symbol, price, size = extra
                if arm.wait and symbol in arm.pending and any(
                    (revisions or {}).get((end + i * MINUTE, symbol), at + MINUTE) <= at
                    for i in range(1, offset + 1)
                ):
                    arm.cancel(symbol, at, "minute_revision")
                    continue
                arm.observe(end, offset, symbol, at, price, size)
    for arm in arms:
        arm.finish(events[-1][0])
    return dict(day=archive["day"], pool=len(archive["pool"]), batches=len(batches),
                expected=archive["expected"], visible=sum(len(b["rows"]) for b in batches.values()),
                candidates=sum(signals.values()), symbols=len(signals), samples=dict(samples),
                last_decision=max(batches), minutes_through=max(bars, default=None))
