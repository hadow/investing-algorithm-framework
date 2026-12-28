"""按可见时间重放行情。历史开盘代理和真实收到的影子报价使用不同的输入通道。"""

from collections import Counter
from dataclasses import asdict, replace
from datetime import date
from hashlib import sha256
from itertools import zip_longest
import json

from .backtest import Simulation
from ..config import STRATEGY_VERSION
from ..strategy.scan import replay


def encode(value):
    def convert(item):
        if isinstance(item, date):
            return item.isoformat()
        if isinstance(item, set):
            return sorted(item)
        raise TypeError(type(item).__name__)

    return json.dumps(value, default=convert, ensure_ascii=False, sort_keys=True,
                      allow_nan=False, separators=(",", ":"))


def digest(value):
    return sha256(encode(value).encode()).hexdigest()


def distinct(observations):
    """同一分钟的相同重传只消费一次，保留首个可见时间与后续冲突证据。"""
    seen = set()
    previous = None
    for row in observations:
        if previous and row.available_at < previous:
            raise ValueError("输入须按可见时间排序")
        previous = row.available_at
        key = row.symbol, row.start, row.payload()
        if key not in seen:
            seen.add(key)
            yield row


def order_keys(book, account):
    """同一分批可能撤单后重挂，按已确认的本地委托顺序分配序号。"""
    counters = Counter()
    for order in book.orders.values():
        base = (book.strategy, account, order.symbol, order.signal_at.isoformat(), order.reason)
        counters[base] += 1
        yield (*base, counters[base]), order


def first_difference(left, right):
    for index, (a, b) in enumerate(zip_longest(left, right)):
        if a != b:
            return dict(index=index, expected=a, actual=b)
    return None


class LocalSimulation(Simulation):
    def __init__(self, config, *, prices=None, **options):
        super().__init__(config, **options)
        self.live_prices = prices
        self.observed_prices = prices is not None
        self.decisions = []

    def prepare(self, inputs, sessions, first, last, ticks):
        source = super().prepare(inputs, sessions, first, last, ticks)
        if self.live_prices is not None:
            ticks.update(self.live_prices)
        return source

    def before(self, now, batch):
        super().before(now, batch)
        if self.observed_prices and self.current:
            self.execution.expire_entries(now)

    def capture(self, now, report, rows):
        super().capture(now, report, rows)
        self.decisions.append(report)

    def has_opening(self, now):
        if self.live_prices is None:
            return super().has_opening(now)
        return now in self.live_prices

    def after(self, now):
        if self.live_prices is None:
            return super().after(now)
        # 断线补回的旧 K 线不产生开盘报价。只按当时已收到的真实报价撮合。
        if now in self.live_prices:
            self.last_prices = self.live_prices[now]
            orders = self.book.working
            prices = {s: value for s, (at, value) in self.last_prices.items()
                      if s not in orders or at > orders[s].created
                      or at == orders[s].created and orders[s].reason != "overnight_reduce"}
            self.execution.open_minute(now, prices)
        elif self.current and now == self.current.close:
            self.days.append(dict(date=self.current.date.isoformat(), **self.book.snapshot()))


class Trace:
    """增量核对已消费行情、决策、订单流水及账户，不把未来数据纳入检查点。"""

    def __init__(self, simulation, history, members, daily, first, on_step):
        self.sim = simulation
        self.history = history
        self.members = members
        self.daily = daily
        self.start = history.sessions[first].open
        self.on_step = on_step
        self.history_hash = sha256()
        self.cursor = self.logged = 0
        self.steps = []
        self.chain = ""
        self.last = None

    def consume(self, now, pool):
        observations = self.history.observations
        while self.cursor < len(observations):
            row = observations[self.cursor]
            if row.available_at > now:
                break
            if row.assumed_at_close:
                self.sim.warnings.add("assumed_at_close")
            if row.assumed_raw:
                self.sim.warnings.add("assumed_raw")
            self.history_hash.update(encode((row.symbol, row.start, row.available_at,
                                             row.payload(), row.assumed_at_close,
                                             row.assumed_raw)).encode())
            self.cursor += 1
        session = self.sim.current
        if session and now == session.open:
            # 只核对冻结日以前已可见的成员及日线，允许追加未来生效的快照。
            members = self.members.visible(pool.day, pool.cutoff)
            daily = []
            if self.daily is not None:
                days = sorted(d for d in self.history.sessions if d < session.date)
                for d in days[-self.sim.book.config.universe.lookback_days:]:
                    for name in sorted(members):
                        for r in self.daily.get((name, d), ()):
                            if r.available_at <= pool.cutoff:
                                daily.append((name, d, asdict(r)))
            self.history_hash.update(encode((asdict(session), asdict(pool),
                                             [asdict(members[s]) for s in sorted(members)], daily)).encode())

    def __call__(self, now, phase, engine, pool, waiting):
        if now < self.start:
            return
        sim = self.sim
        book = sim.book
        if phase == "close":
            self.consume(now, pool)
            if not self.steps or sim.current and now == sim.current.open:
                effective = [asdict(event) for _, group in sorted(engine.stream.effective.items())
                             for event in group]
                self.history_hash.update(encode(effective).encode())
        else:
            self.history_hash.update(encode((now, sim.last_prices)).encode())
        changes = book.log[self.logged:]
        self.logged = len(book.log)
        self.last = (engine, waiting)
        decision = sim.decisions[-1] if sim.decisions and sim.decisions[-1]["end"] == now.isoformat() else None
        step = dict(at=now.isoformat(), phase=phase, history=self.history_hash.hexdigest(),
                    account=digest(book.snapshot()), events=digest(changes),
                    decision=digest(decision) if decision else None)
        self.chain = digest((self.chain, step))
        step["digest"] = self.chain
        self.steps.append(step)
        if self.on_step:
            self.on_step(self)

    def snapshot(self):
        engine, waiting = self.last
        book = self.sim.book
        execution = self.sim.execution
        return dict(
            strategy=book.strategy, strategy_version=STRATEGY_VERSION,
            config_hash=book.config.config_hash(), last_event=self.steps[-1],
            history_sha256=self.history_hash.hexdigest(), consumed=self.cursor,
            day=book.day, account=book.snapshot(),
            holdings={s: p.payload() for s, p in book.positions.items()},
            orders=[order.payload() for order in book.orders.values()],
            reports=[asdict(report) for report in book.reports.values()],
            working={s: order.id for s, order in book.working.items()},
            cooldown={s: dict(index=gate.index, last_intent=gate.signals.last_signal,
                              missed=gate.missed) for s, gate in engine.gates.items() if gate.index >= 0},
            receivables={s: {str(day): value for day, value in state.receivables.items()}
                         for s, state in book.actions.items()},
            pending_batches=[asdict(item) for item in waiting.values()],
            sold=execution.sold, volume=execution.volume, used=execution.used,
        )


def run(config, history, members, first, last, *, daily=None, through=None, stepwise=True,
        on_step=None, wait_seconds=0, tick_size=0.01, prices=None, **options):
    history = replace(history, observations=list(distinct(history.observations)))
    if through is not None and through < history.sessions[first].open:
        raise ValueError("截止时间不能早于首日开盘")
    simulation = LocalSimulation(config, prices=prices, **options)
    simulation.warnings.add("idealized_open_proxy" if prices is None else "observed_quotes_only")
    simulation.warnings.add("no_action_file" if history.actions is None else "action_coverage_unverified")
    trace = Trace(simulation, history, members, daily, first, on_step)
    for _ in replay(config, history, members, first, last, daily=daily, wait_seconds=wait_seconds,
                    tick_size=tick_size, simulation=simulation, through=through, stepwise=stepwise,
                    observer=trace):
        pass
    if not trace.steps:
        raise ValueError("区间没有可消费的交易时钟")
    return trace


def compare(config, history, members, first, last, **options):
    history = replace(history, observations=list(history.observations))
    batch = run(config, history, members, first, last, stepwise=False, **options)
    streamed = run(config, history, members, first, last, stepwise=True, **options)
    diff = first_difference(batch.steps, streamed.steps)
    if diff is None and encode(batch.snapshot()) != encode(streamed.snapshot()):
        diff = dict(index=len(batch.steps), reason="final_state")
    report = streamed.sim.result()
    report.update(mode="historical_replay", first_difference=diff, matched=diff is None,
                  trace=streamed.steps, event_count=len(streamed.steps), digest=streamed.chain,
                  batch_digest=batch.chain, last_event=streamed.steps[-1],
                  decisions=streamed.sim.decisions)
    return report
