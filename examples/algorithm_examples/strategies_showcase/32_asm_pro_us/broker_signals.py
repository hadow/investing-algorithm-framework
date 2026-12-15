"""长桥模拟盘的预热与分批确认。保留行情接收时间，禁止使用决策前的报价成交。"""

from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from itertools import groupby
import json

from ..market_data import DAY, buckets, read_actions
from .enhanced import Enhanced
from .events import CloseEvent, _aggregate
from .market import Bar, CacheKey, History, MINUTE, NY
from .quotes import security
from .scan import scan_batch
from .universe import Pool, Selection


GRACE = timedelta(seconds=10)


def prewarm(engine, sessions, bars):
    """将原生历史信号周期按收盘顺序送入原有指标，不合成执行分钟或历史委托。"""
    stream = engine.stream
    for session in sessions:
        windows = defaultdict(list)
        for span in (240, DAY):
            for start, end, short in buckets(session, span):
                windows[end].append((span, start, short))
        for start, end, _ in buckets(session, 15):
            batch = stream.advance(end)
            ready = bars.get(start, {})
            for symbol, bar in ready.items():
                if bar.start != start or bar.end != end or bar.available_at > end:
                    raise ValueError("预热行情不在可见窗口内")
                book = stream.closed[symbol]
                book[15][end] = bar
                for span, begin, short in windows[end]:
                    count = (end - begin) // (15 * MINUTE)
                    parts = [book[15].get(begin + (i + 1) * 15 * MINUTE) for i in range(count)]
                    if all(parts):
                        book[span][end] = _aggregate(parts, begin, end, short)
                batch.append(CloseEvent(15, bar, stream._decision(bar)))
            engine.evaluate_batch(batch, eligible=())


def load_bars(symbol, spec, folder, expected, quotes=None):
    from .broker_data import cache_rows

    valid = {}
    for first, last in spec["ranges"]:
        path = folder / "Min_15" / f"{symbol}-{first}-{last}.json"
        for stamp, *values in json.loads(path.read_text(encoding="utf-8")):
            start = datetime.fromtimestamp(stamp, timezone.utc)
            if start not in expected:
                continue
            try:
                bar = Bar(symbol, start, start + 15 * MINUTE, *values[:5],
                          turnover=values[5], available_at=start + 15 * MINUTE)
            except ValueError:
                continue
            if valid.setdefault(start, bar) != bar:
                raise ValueError("预热行情冲突")
    # 部分原生开盘 K 线的开盘价超出高低区间。只接受完整的真实分钟重聚合。
    bad = expected.difference(valid)
    for day in sorted({t.astimezone(NY).date() for t in bad}):
        path = folder / "Min_1" / f"{symbol}-{day}-{day}.json"
        if not quotes and not path.exists():
            continue
        parts = {}
        for stamp, *values in cache_rows(quotes, folder, symbol, "Min_1", day, day):
            start = datetime.fromtimestamp(stamp, timezone.utc)
            try:
                bar = Bar(symbol, start, start + MINUTE, *values[:5],
                          turnover=values[5], available_at=start + MINUTE)
            except ValueError:
                continue
            if parts.setdefault(start, bar) != bar:
                raise ValueError("补充分钟行情冲突")
        for start in bad:
            rows = [parts.get(start + i * MINUTE) for i in range(15)]
            if all(rows):
                valid[start] = _aggregate(rows, start, start + 15 * MINUTE, False)
    return valid, len(bad)


def build(config, sessions, folder, actions=None):
    spec = json.loads((folder / "selection.json").read_text(encoding="utf-8"))
    day = max(sessions)
    previous = [sessions[d] for d in sorted(sessions) if d < day][-110:]
    if (spec["day"] != str(day) or spec["config"] != config.config_hash()
            or spec["cutoff"] != previous[-1].close.isoformat()
            or spec["benchmark"] != config.universe.benchmark):
        raise ValueError("冻结股票池与当前交易日或配置不符")
    symbols = [security(s) for s in spec["symbols"]]
    if (not 0 < len(symbols) <= config.universe.max_symbols or len(set(symbols)) != len(symbols)
            or set(symbols).intersection((config.universe.benchmark, config.universe.comparison))):
        raise ValueError("冻结股票池无效")
    pool = Pool(day, previous[-1].close, tuple(Selection(s, None, None, 0, "") for s in symbols),
                (), tuple(spec["warnings"]))
    monitor = pool.monitor(config.universe.benchmark, (), ())
    keys = tuple(CacheKey(s, "raw", NY.key, "XNYS.regular", "start", "15m") for s in monitor)
    events = read_actions(actions) if actions else {}
    events = {d: {s: a for s, a in rows.items() if s in monitor} for d, rows in events.items()}
    engine = Enhanced(config, History(sessions, keys, [], {}, events))
    bars = defaultdict(dict)
    expected = {start for session in previous for start, _, _ in buckets(session, 15)}
    for symbol in monitor:
        valid, _ = load_bars(symbol, spec, folder, expected)
        for start, bar in valid.items():
            bars[start][symbol] = bar
    prewarm(engine, previous, bars)
    return Signals(engine, pool, sessions[day])


class Signals:
    def __init__(self, engine, pool, session):
        self.engine = engine
        self.pool = pool
        self.session = session
        self.monitor = pool.monitor(engine.config.universe.benchmark, (), ())
        self.ends = deque(end for _, end, _ in buckets(session, 15))

    def coverage(self):
        return {s: {span: len(self.engine.stream.closed[s][span]) for span in (15, 240, DAY)}
                for s in self.monitor}

    def advance(self, rows, now, held=(), pending=()):
        """按真实接收时间批处理。超时后的补数只能影响未来窗口。"""
        stream = self.engine.stream
        if (stream.now and now < stream.now) or any(r.available_at > now for r in rows):
            raise ValueError("模拟盘时钟回退或提前消费")
        groups = deque((t, list(group)) for t, group in
                       groupby(sorted(rows, key=lambda r: r.available_at), key=lambda r: r.available_at))

        def consume(limit):
            while groups and groups[0][0] <= limit:
                stamp, items = groups.popleft()
                for event in stream.advance(stamp, items):
                    if isinstance(event, CloseEvent):
                        if event.minutes == 15 and (not self.ends or event.raw.end < self.ends[0]):
                            self.engine.inputs[event.raw.symbol].dirty = True
                    else:
                        self.engine.evaluate_batch([event], eligible=())

        while self.ends and self.ends[0] <= now:
            end = self.ends[0]
            cutoff = min(now, end + GRACE)
            consume(cutoff)
            visible = [stream.closed[s][15][end] for s in self.monitor if end in stream.closed[s][15]]
            if len(visible) < len(self.monitor) and now < end + GRACE:
                return
            self.ends.popleft()
            if stream.now < cutoff:
                self.engine.evaluate_batch(stream.advance(cutoff), eligible=())
            # 使用汇总后的真实 available_at，绝不把迟到推送改写成按时数据。
            batch = [CloseEvent(15, bar, stream._decision(bar)) for bar in visible]
            values = self.engine.evaluate_batch(batch, eligible=self.pool.symbols,
                                                held=held, pending=pending, paper_at=cutoff)
            report = scan_batch(self.engine.config, self.pool, end, values,
                                held=held, pending=pending, paper_at=cutoff)
            report.update(paper_cutoff=cutoff.isoformat(), received_at=now.isoformat())
            yield end, report, values
        consume(now)
