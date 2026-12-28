"""长桥模拟盘的预热与分批确认。保留行情接收时间，禁止使用决策前的报价成交。"""

from collections import defaultdict, deque
from datetime import date, datetime, timedelta, timezone
from itertools import groupby
import json

from ...market_data import DAY, buckets, read_actions
from .history import MISSING_HISTORY, cache_rows, hour_slots
from ..strategy.enhanced import Enhanced
from ..data.events import CloseEvent, _aggregate, trading_ends, trading_windows
from ..market import Bar, CacheKey, History, MINUTE, NY
from ..data.quotes import QuoteError, security
from ..strategy.scan import scan_batch
from ..strategy.universe import Pool, Selection


GRACE = timedelta(seconds=10)


class SelectionError(ValueError):
    """盘前快照校验失败。仅使用固定提示，不包含文件原文。"""


def _hourly_windows(session, hourly):
    """按交易所开盘对齐，缺小时则跳过对应窗口。禁止把小时线拆成信号线。"""
    complete = defaultdict(list)
    slots = list(buckets(session, 60))
    for symbol, raw in hourly.items():
        book = {}
        for start, end, short in slots:
            if start in raw:
                values = raw[start]
                book[start] = Bar(symbol, start, end, *values[:5], short,
                                  turnover=None, available_at=end)
        for span in (240, DAY):
            for begin, end, short in buckets(session, span):
                parts = [book.get(t) for t, _, _ in slots if begin <= t < end]
                if parts and all(parts) and parts[-1].end == end:
                    complete[end].append((span, _aggregate(parts, begin, end, short)))
    return complete


def prewarm(engine, sessions, bars, hourly=None):
    """将原生历史信号周期按收盘顺序送入原有指标，不合成执行分钟或历史委托。"""
    for _, batch in native_batches(engine, sessions, bars, hourly):
        engine.evaluate_batch(batch, eligible=())


def native_batches(engine, sessions, bars, hourly=None, *, until=None):
    """预热和单股诊断共享原生 15 分钟批次。查询截止后不再推进事件时钟。"""
    stream = engine.stream
    for session in sessions:
        higher = _hourly_windows(session, (hourly or {}).get(session.date, {}))
        windows = defaultdict(list)
        for span in (240, DAY):
            for start, end, short in trading_windows(session, span):
                windows[end].append((span, start, short, trading_ends(session, start, end, 15 * MINUTE)))
        for start, end, _ in buckets(session, 15):
            if until is not None and end > until:
                return
            batch = stream.advance(end)
            # 仅在实际窗口收盘时写入。后续信号仍只引用开始前已完成的高周期。
            for span, bar in higher.get(end, ()):
                stream.closed[bar.symbol][span][end] = bar
            ready = bars.get(start, {})
            for symbol, bar in ready.items():
                if bar.start != start or bar.end != end or bar.available_at > end:
                    raise ValueError("预热行情不在可见窗口内")
                book = stream.closed[symbol]
                book[15][end] = bar
                for span, begin, short, ends in windows[end]:
                    parts = [book[15].get(t) for t in ends]
                    if all(parts):
                        book[span][end] = _aggregate(parts, begin, end, short)
                batch.append(CloseEvent(15, bar, stream._decision(bar)))
            yield end, batch


def load_bars(symbol, spec, folder, expected, quotes=None, *, hourly=None, hourly_gaps=None,
              progress=None):
    valid = {}
    hourly_days = set()
    for first, last in spec["ranges"]:
        path = folder / "Min_15" / f"{symbol}-{first}-{last}.json"
        cached = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(cached, dict):
            if "hourly" in cached:
                begin = date.fromisoformat(str(first))
                until = date.fromisoformat(cached["hourly_through"])
                hourly_days.update(begin + timedelta(days=i) for i in range((until - begin).days + 1))
                if hourly_gaps is not None:
                    missing = hour_slots(begin, until).keys() - {r[0] for r in cached["hourly"]}
                    if missing:
                        hourly_gaps.setdefault(symbol, []).extend(
                            datetime.fromtimestamp(t, timezone.utc).isoformat() for t in sorted(missing))
                for stamp, *values in cached["hourly"]:
                    start = datetime.fromtimestamp(stamp, timezone.utc)
                    day = start.astimezone(NY).date()
                    if hourly is not None and start in expected and begin <= day <= until:
                        parts = hourly[day].setdefault(symbol, {})
                        if parts.setdefault(start, values) != values:
                            raise ValueError("小时预热行情冲突")
            cached = cached["rows"]
        for stamp, *values in cached:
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
    gaps = expected.difference(valid)
    bad = {t for t in gaps if t.astimezone(NY).date() not in hourly_days}
    for day in sorted({t.astimezone(NY).date() for t in bad}):
        path = folder / "Min_1" / f"{symbol}-{day}-{day}.json"
        if not quotes and not path.exists():
            continue
        parts = {}
        try:
            minutes = cache_rows(quotes, folder, symbol, "Min_1", day, day, progress=progress)
        except QuoteError as exc:
            # 补洞失败保留缺口，不用过期或更粗的行情代替分钟。
            if str(exc) not in MISSING_HISTORY:
                raise
            continue
        for stamp, *values in minutes:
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
    return valid, len(gaps)


def build(config, sessions, folder, actions=None, *, managed=()):
    try:
        spec = json.loads((folder / "selection.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SelectionError("无法读取当天的 selection.json") from exc
    day = max(sessions)
    previous = [sessions[d] for d in sorted(sessions) if d < day][-110:]
    if (spec["day"] != str(day) or spec["config"] != config.config_hash()
            or spec["cutoff"] != previous[-1].close.isoformat()
            or spec["benchmark"] != config.universe.benchmark):
        raise SelectionError("冻结股票池与当前交易日或配置不符")
    symbols = [security(s) for s in spec["symbols"]]
    if "universe" in spec:
        qualified = spec.get("qualified")
        if (spec["universe"] != config.universe.model_dump() or type(qualified) is not int
                or spec.get("limit") != config.universe.max_symbols
                or len(symbols) != min(qualified, config.universe.max_symbols)
                or len(spec.get("selected", [])) != len(symbols)):
            raise SelectionError("冻结股票池的选股参数或入选数量不一致")
    if (not 0 < len(symbols) <= config.universe.max_symbols or len(set(symbols)) != len(symbols)
            or set(symbols).intersection((config.universe.benchmark, config.universe.comparison))):
        raise SelectionError("冻结股票池无效")
    # 新快照保留盘前排名依据。旧快照不根据盘后行情补写选股指标。
    if "selected" in spec:
        selected = tuple(Selection.from_record(row) for row in spec["selected"])
        if [r.symbol for r in selected] != symbols:
            raise SelectionError("冻结股票池与选股排名不一致")
    else:
        selected = tuple(Selection(s, None, None, 0, "") for s in symbols)
    pool = Pool(day, previous[-1].close, selected, (), tuple(spec["warnings"]))
    monitor = pool.monitor(config, managed, ())
    if set(managed) - set(symbols) - set(spec.get("retained", ())):
        raise SelectionError("盘前快照缺少待接管标的，请重新准备")
    keys = tuple(CacheKey(s, "raw", NY.key, "XNYS.regular", "start", "15m") for s in monitor)
    events = read_actions(actions) if actions else {}
    events = {d: {s: a for s, a in rows.items() if s in monitor} for d, rows in events.items()}
    engine = Enhanced(config, History(sessions, keys, [], {}, events))
    bars = defaultdict(dict)
    hourly = defaultdict(dict)
    expected = {start for session in previous for start, _, _ in buckets(session, 15)}
    for symbol in monitor:
        valid, _ = load_bars(symbol, spec, folder, expected, hourly=hourly)
        for start, bar in valid.items():
            bars[start][symbol] = bar
    prewarm(engine, previous, bars, hourly)
    return Signals(engine, pool, sessions[day], managed=managed)


class Signals:
    def __init__(self, engine, pool, session, *, managed=()):
        self.engine = engine
        self.pool = pool
        self.session = session
        self.monitor = pool.monitor(engine.config, managed, ())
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
                                held=held, pending=pending, paper_at=cutoff,
                                engine=self.engine, session=self.session)
            report.update(paper_cutoff=cutoff.isoformat(), received_at=now.isoformat())
            yield end, report, values
        consume(now)
