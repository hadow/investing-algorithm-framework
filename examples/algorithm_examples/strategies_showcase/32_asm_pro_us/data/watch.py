"""同一交易日的 IAF 只读任务。增量推进 ASM 时钟，不读取账户或生成交易指令。"""

from collections import deque
from datetime import date, timedelta

from investing_algorithm_framework import Schedule, Task, TimeUnit

from ...market_data import NY, buckets, xnys_sessions
from ..strategy.enhanced import Enhanced
from ..strategy.market_filter import index_symbols
from .fetch import shard
from ..market import MINUTE, _utc, read_history
from .quotes import QuoteError, now_utc, poll, security
from ..strategy.scan import pool_report, scan_batch
from ..strategy.universe import freeze, read_daily, read_membership


class WatchTask(Task):
    def __init__(self, config, history, members, day, *, daily=None, held=(), pending=(),
                 quotes=None, clock=now_utc, sink=None, tick_size=0.01):
        super().__init__(schedule=Schedule.every(1, TimeUnit.MINUTE))
        self.config = config
        self.session = history.sessions[day]
        self.quotes = quotes
        self.clock = clock
        self.sink = sink
        self.last_run = None
        self.held, self.pending = frozenset(held), frozenset(pending)
        self.engine = Enhanced(config, history, tick_size=tick_size)
        self.stream = self.engine.stream
        self.action_coverage = "no_action_file" if history.actions is None else "unverified"
        self.ends = {end for _, end, _ in buckets(self.session, 15)}
        previous = [history.sessions[d] for d in sorted(history.sessions) if d < day]
        cutoff = previous[-1].close
        if self.clock() < cutoff:
            raise ValueError("尚未到达盘前冻结时点")
        # 在线时本日补到的历史也按实际接收时刻处理，不能把历史文件当作准时推送。
        self.local = deque(row for row in history.observations
                           if not quotes or row.start < self.session.open)
        for batch in self.stream.batches(self._visible(cutoff), ticks=[cutoff]):
            self.engine.evaluate_batch(batch, eligible=())
        self.pool = freeze(config, day, previous, members, self.stream, daily)
        self.monitor = self.pool.monitor(config, self.held, self.pending)
        for symbol in self.monitor:
            security(symbol)

    def _visible(self, now):
        while self.local and self.local[0].available_at <= now:
            yield self.local.popleft()

    def run(self, context):
        now = self.clock()
        if now < self.stream.now or (self.last_run and now < self.last_run):
            raise ValueError("只读任务时钟回退")
        errors = {}
        active = self.quotes is not None and self.session.open <= now <= self.session.close
        fresh = []
        if active and now != self.last_run:
            fresh = list(poll(self.quotes, self.session, self.monitor, self.clock,
                              self.stream.seen, errors))
            now = self.clock()
        elif self.quotes and now > self.session.close:
            try:
                self.quotes.close()
            except QuoteError as exc:
                errors["close"] = str(exc)
        reports = []
        rows = [*self._visible(now), *fresh]
        rows.sort(key=lambda r: (r.available_at, r.symbol, r.start))
        ticks = {end for end in self.ends if self.stream.now < end <= now}
        for batch in self.stream.batches(rows, ticks=ticks):
            values = self.engine.evaluate_batch(batch, held=self.held, pending=self.pending,
                                                eligible=self.pool.symbols)
            end = self.stream.now
            if end in ticks:
                report = scan_batch(self.config, self.pool, end, values,
                                    held=self.held, pending=self.pending, engine=self.engine,
                                    session=self.session)
                published = now if self.quotes else end
                report.update(action_coverage=self.action_coverage, published_at=published.isoformat(),
                              timed_out=report["delayed"])
                reports.append(report)
        # 行情权限等失败单列。已闭合但尚未收到的分钟不能当作零量成交。
        expected = max(0, (min(now, self.session.close) - self.session.open) // MINUTE)
        coverage = {}
        for symbol in self.monitor:
            bars = self.stream.closed[symbol][1]
            visible = [b for end, b in bars.items() if self.session.open < end <= now]
            latest = max(visible, key=lambda b: b.end, default=None)
            coverage[symbol] = dict(expected=expected, valid=len(visible), missing=expected - len(visible),
                                    last_end=latest.end.isoformat() if latest else None,
                                    last_available=latest.available_at.isoformat() if latest else None,
                                    conflicts=self.stream.quality[symbol]["conflicts"])
        self.last_run = now
        result = pool_report(self.config, self.pool, self.held, self.pending)
        result.update(as_of=now.isoformat(), live_requested=active, errors=errors,
                      coverage=coverage, batches=reports)
        if self.sink:
            self.sink(result)
        return result


def build_task(config, args, quotes, *, clock=now_utc, sink=None):
    now = clock()
    if args.at:
        at = _utc(args.at, "--at")
        if quotes or at > now:
            raise ValueError("--at 只允许离线历史时点")
        now = at
        clock = lambda: at
    day = args.trade_date or now.astimezone(NY).date()
    if day > now.astimezone(NY).date() or (quotes or args.at) and day != now.astimezone(NY).date():
        raise ValueError("交易日期与观察时点不一致")
    if args.start and args.start > day:
        raise ValueError("预热起日不能晚于交易日")
    members = read_membership(args.membership, args.symbols)
    names = members.symbols | args.held_symbols | args.pending_symbols | set(index_symbols(config))
    paths = []
    # 明确传入回放文件时只使用该快照，避免本机其他缓存改变历史前缀。
    if not args.bars:
        for symbol in sorted(s for s in names if s.endswith(".US")):
            folder = shard(args.cache, symbol, day).parent
            for path in sorted(folder.glob("????-??-??.parquet")):
                d = date.fromisoformat(path.stem)
                if (not args.start or args.start <= d) and d <= day:
                    paths.append(path)
    history = read_history(args.bars or paths, timestamp=args.timestamp or "start", symbols=names,
                           start=args.start, end=day, empty_start=day, actions=args.actions)
    first = min([day - timedelta(days=60), *history.sessions])
    history.sessions = xnys_sessions(first, day)
    if day not in history.sessions:
        raise ValueError("观察日不是 XNYS 交易日")
    daily = None
    if args.daily:
        prior = {d: s for d, s in history.sessions.items() if d < day}
        daily = read_daily(args.daily, prior, names)
    return WatchTask(config, history, members, day, daily=daily, held=args.held_symbols,
                     pending=args.pending_symbols, quotes=quotes, clock=clock,
                     tick_size=0.01 if args.tick_size is None else args.tick_size, sink=sink)
