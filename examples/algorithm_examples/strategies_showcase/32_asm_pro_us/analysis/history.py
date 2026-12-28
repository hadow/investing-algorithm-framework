"""只读评分的数据入口。只接受交易所正盘网格内、请求前已闭合的未复权线。"""

from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import re
import time

from ...market_data import HK, NY, buckets, exchange_sessions
from ..broker.history import _fallback, _rows
from ..broker.signals import GRACE, load_bars
from ..data.quotes import QuoteError, Quotes, security
from ..hk.market import DIRECTORY as HK_DIRECTORY, security as hk_security
from ..market import Bar
from ..paths import DIRECTORY, ROOT


def normalize(raw):
    symbol = raw.strip().upper()
    if re.fullmatch(r"[0-9]{1,5}\.HK", symbol):
        return hk_security(f"{int(symbol[:-3])}.HK")
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9.-]*\.US", symbol):
        raise ValueError("请指定股票代码，例如 0981.HK 或 AAPL.US")
    return security(symbol)


def calendar(zone, now):
    today = now.astimezone(zone).date()
    sessions = exchange_sessions(today - timedelta(days=200), today, zone)
    # 预热长度沿用各市场盘前流程。开盘首根尚未闭合时仍分析上一个交易日。
    closed = [s for s in sessions.values() if any(end <= now for _, end, _ in buckets(s, 15))]
    count = 113 if zone == HK else 111
    return {s.date: s for s in closed[-count:]}


def merge(rows, symbol, grid, book):
    for stamp, o, high, low, close, volume, turnover in rows:
        start = datetime.fromtimestamp(stamp, timezone.utc)
        if start not in grid:
            continue
        end = grid[start]
        bar = Bar(symbol, start, end, o, high, low, close, volume, available_at=end, turnover=turnover)
        if book.setdefault(start, bar) != bar:
            raise ValueError(f"{symbol} 的 15 分钟行情冲突，时间 {start.isoformat()}")


def hk_cache(symbol, grid):
    from ..hk.data import digest
    from ..hk.history import STUDY

    def checked(path):
        wrapped = json.loads(path.read_text(encoding="utf-8"))
        if wrapped["digest"] != digest(wrapped["data"]):
            raise ValueError("港股行情校验失败")
        return wrapped["data"]

    for path in sorted(HK_DIRECTORY.glob("????-??-??/warmup.json"), reverse=True):
        data = checked(path)
        if symbol in data["history"] and data["adjustment"] == "raw":
            book = {}
            merge(data["history"][symbol], symbol, grid, book)
            if book:
                return book, {data["source"]}
    book, sources = {}, set()
    for path in sorted((STUDY / "15m").glob(f"{symbol}-*.json")):
        data = checked(path)
        key = data["key"]
        if (key["symbol"] != symbol or key["span"] != 15 or key["adjustment"] != "raw"
                or data["source"] not in ("longbridge", "yfinance")):
            raise ValueError("港股行情绑定错误")
        merge(data["rows"], symbol, grid, book)
        sources.add(data["source"])
    return book, sources


def us_cache(symbol, grid, hourly):
    for path in sorted(DIRECTORY.glob("????-??-??/selection.json"), reverse=True):
        spec = json.loads(path.read_text(encoding="utf-8"))
        parts = [path.parent / "Min_15" / f"{symbol}-{a}-{b}.json" for a, b in spec["ranges"]]
        if not parts or not all(p.is_file() for p in parts):
            continue
        book, _ = load_bars(symbol, spec, path.parent, set(grid), hourly=hourly)
        if book:
            return book, {"broker_warmup"}
    return {}, set()


def refresh(quotes, symbol, sessions, grid, book, hourly):
    """只补没有预热数据的交易日，最后一日重新只读查询，禁止借用下一根 K 线。"""
    zone = HK if symbol.endswith(".HK") else NY
    covered = {t.astimezone(zone).date() for t in book}
    covered.update(day for day, items in hourly.items() if symbol in items)
    latest = max(sessions)
    sources, refreshed = set(), set()
    # 分开不连续的缺口，避免一次请求越过长段缓存或超过长桥条数限制。
    groups = []
    group = None
    for day in sessions:
        if day in covered and day != latest:
            group = None
            continue
        if group is None or len(group) >= 30:
            group = []
            groups.append(group)
        group.append(day)
    for group in groups:
        first, last = group[0], group[-1]
        valid = {t: end for t, end in grid.items() if t.astimezone(zone).date() in group}
        if zone == HK:
            from ..hk.data import history_chunk

            raw, provider = history_chunk(quotes, symbol, first, last)
            rows = _rows(raw, yahoo=provider == "yfinance")
        else:
            raw = quotes.broker_history(symbol, "Min_15", first, last)
            provider = "longbridge"
            if raw is None:
                # 美股月度额度用尽后，仅用旧小时线预热高周期，不拆造信号线。
                fallback = _fallback(quotes, symbol, "Min_15", first, last)
                rows = fallback["rows"]
                for stamp, *values in fallback.get("hourly", []):
                    t = datetime.fromtimestamp(stamp, timezone.utc)
                    if t in valid:
                        hourly[t.astimezone(NY).date()].setdefault(symbol, {})[t] = values
                provider = "yfinance"
            else:
                rows = _rows(raw)
        received = {}
        merge(rows, symbol, valid, received)
        if received:
            sources.add(provider)
            refreshed.update(received)
            for start, bar in received.items():
                if start in book and book[start] != bar:
                    raise ValueError(f"{symbol} 新旧行情冲突，时间 {start.isoformat()}")
                book[start] = bar
    return sources, len(refreshed)


def _load(name, sessions, grid, memory, quotes):
    latest = max(sessions)
    reuse = quotes is not None and memory is not None
    hourly = defaultdict(dict)
    reused, sources = 0, set()
    if reuse and name in memory:
        prior, providers, hours, reused, sources = memory[name]
        book = prior.copy()
        for day, values in hours.items():
            hourly[day][name] = values.copy()
    elif name.endswith(".HK"):
        book, providers = hk_cache(name, grid)
    else:
        book, providers = us_cache(name, grid, hourly)
    cached = len(book) - reused
    if reuse:
        local_today = {t: bar for t, bar in book.items() if t >= sessions[latest].open}
    online, count = refresh(quotes, name, sessions, grid, book, hourly) if quotes else (set(), 0)
    if reuse:
        prior = {t: bar for t, bar in book.items() if t < sessions[latest].open}
        hours = {d: items[name] for d, items in hourly.items() if d < latest and name in items}
        kept = prior | local_today
        added = len(kept) - cached - reused
        memory[name] = (kept, providers, hours, reused + added,
                        sources | online if added else sources)
    info = dict(cached=cached, cached_sources=sorted(providers),
                online_sources=sorted(online), online_bars=count, bars=len(book),
                latest=max((bar.end for bar in book.values()), default=None))
    if reuse:
        info.update(reused=reused, reused_sources=sorted(sources))
    return book, hourly, info


def read(symbol, benchmark, sessions, now, env, *, memory=None, extra=()):
    return read_many([symbol], benchmark, sessions, now, env, memory=memory, strict=True, extra=extra)


def read_many(symbols, benchmark, sessions, now, env, *, memory=None, strict=False, clock=None, extra=()):
    """先固定同一市场的截止时刻。自选股按代码隔离缺数和坏缓存，单股保持原有报错。"""
    grid = {start: end for session in sessions.values()
            for start, end, _ in buckets(session, 15) if end <= now}
    bars, hourly, coverage = defaultdict(dict), defaultdict(dict), {}
    latest = max(sessions)
    # 联网监控只在同一交易日内复用预热部分。当日数据每轮重新查询，离线模式重读磁盘。
    if memory is not None and memory.get("day") != latest:
        memory.clear()
        memory["day"] = latest
    quotes = Quotes(live=True, env=env) if env is not None else None
    expected = max(grid.values())
    pending = list(dict.fromkeys((*symbols, benchmark, *extra)))
    loaded = {}
    deadline = expected + timedelta(minutes=1)
    try:
        for attempt in range(3):
            missing = []
            for name in pending:
                if attempt and clock() > deadline:
                    break
                try:
                    book, hours, info = _load(name, sessions, grid, memory, quotes)
                except QuoteError as exc:
                    if strict or str(exc) in ("credentials", "invalid_push_candlestick_mode"):
                        raise
                    loaded.pop(name, None)
                    coverage[name] = dict(error=str(exc))
                    continue
                except (KeyError, ValueError, OSError):
                    if strict:
                        raise
                    loaded.pop(name, None)
                    coverage[name] = dict(error="invalid_data")
                    continue
                if not book and strict and name in symbols:
                    raise ValueError(f"{name} 暂无已闭合的 15 分钟行情，可使用 --source longbridge")
                coverage[name] = info
                loaded[name] = book, hours
                if info["latest"] != expected:
                    missing.append(name)
            if not missing or not clock or attempt == 2 or clock() + GRACE > deadline:
                break
            # 只重取尚未到齐的标的，已到齐的同批数据不重复查询。
            pending = missing
            time.sleep(GRACE.total_seconds())
    finally:
        if quotes:
            quotes.close()
    for name, (book, hours) in loaded.items():
        for start, bar in book.items():
            bars[start][name] = bar
        for day, items in hours.items():
            hourly[day].update(items)
    return bars, hourly, coverage, expected
