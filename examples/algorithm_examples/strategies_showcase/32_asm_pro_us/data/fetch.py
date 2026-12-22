"""按标的、交易日增量补齐未复权正盘分钟线。"""

from collections import Counter, defaultdict
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd

from ...market_data import NY, buckets, xnys_sessions
from ..market import History, read_history
from ..paths import ROOT
from .quotes import QuoteError, security
from ..strategy.scan import replay
from ..strategy.universe import read_daily, read_membership


DEFAULT_CACHE = ROOT / "resources" / "raw" / "XNYS.regular" / "1m-start"


def shard(cache, symbol, day):
    return cache / security(symbol) / f"{day}.parquet"


def save(path, rows):
    records = []
    for row in rows:
        b = row.bar
        records.append(dict(
            Symbol=row.symbol, Datetime=row.start, available_at=row.available_at, source=row.source,
            assumed_at_close=row.assumed_at_close, assumed_raw=row.assumed_raw,
            Open=b.open if b else None, High=b.high if b else None, Low=b.low if b else None,
            Close=b.close if b else None, Volume=b.volume if b else None,
            Turnover=b.turnover if b else None, adjustment="raw", Halted=row.reason == "halted",
        ))
    path.parent.mkdir(parents=True, exist_ok=True)
    # 每日单独原子替换。中断后仍按时间戳复核已有分片，不依赖文件存在性。
    with TemporaryDirectory(dir=path.parent) as folder:
        temp = Path(folder) / "day.parquet"
        pd.DataFrame(records).to_parquet(temp, index=False)
        temp.replace(path)


def reconcile(cache, session, symbol, local, quotes):
    path = shard(cache, symbol, session.date)
    expected = {start for start, _, _ in buckets(session, 1)}
    book = {}
    conflicts = set()
    stats = Counter()

    def merge(rows):
        for row in rows:
            if row.start not in expected:
                stats["outside"] += 1
            elif row.reason == "invalid":
                stats[row.reason] += 1
            elif row.start not in book:
                book[row.start] = row
            elif row.reason or book[row.start].reason:
                # 明示停牌与正常成交不能互相替换。
                if row.reason != book[row.start].reason:
                    conflicts.add(row.start)
            else:
                # 不用刚收到的历史重传覆盖本地真实到达时间。缺成交额不等于成交额为零。
                old = book[row.start].payload()
                new = row.payload()
                if old[:5] != new[:5] or (None not in (old[5], new[5]) and old[5] != new[5]):
                    conflicts.add(row.start)
                else:
                    stats["duplicates"] += 1
                    if book[row.start].assumed_at_close and not row.assumed_at_close:
                        book[row.start] = row
                        stats["verified_time"] += 1

    if path.exists():
        stored = read_history([path], timestamp="start")
        if any(r.symbol != symbol or r.start not in expected for r in stored.observations):
            raise ValueError("分片标的或日期不匹配")
        merge(stored.observations)
    saved = len(book)
    merge(local)
    cached = len(book)
    error = None
    if cached < len(expected) and quotes and not conflicts:
        try:
            # Yahoo 只补空缺，不让不同供应商的重叠报价改写已有分钟。
            existing = set(book)
            merge(r for r in quotes.history(symbol, session)
                  if r.source != "yfinance" or r.start not in existing)
        except QuoteError as exc:
            error = str(exc)
    if conflicts:
        error = "conflict"
    elif len(book) > saved or stats["verified_time"]:
        save(path, (book[t] for t in sorted(book)))
    missing = expected.difference(book)
    halted = sum(r.reason == "halted" and t not in conflicts for t, r in book.items())
    return dict(
        symbol=symbol, day=str(session.date), expected=len(expected), cached=cached,
        sources=dict(Counter(r.source for r in book.values())),
        added=0 if conflicts else len(book) - cached, halted=halted,
        valid=len(book) - len(conflicts) - halted,
        assumed_at_close=sum(r.assumed_at_close for r in book.values()),
        assumed_raw=sum(r.assumed_raw for r in book.values()),
        missing=len(missing), first_missing=min(missing).isoformat() if missing else None,
        conflicts=len(conflicts), quality=dict(stats),
        status=error or ("missing_data" if missing else "halted" if halted else "complete"),
    )


def plan(config, args, sessions):
    if args.daily or args.membership:
        if not args.daily:
            raise ValueError("按成员选股补数需要 --daily")
        members = read_membership(args.membership, args.symbols)
        first, last = min(sessions), max(sessions)
        calendar = xnys_sessions(first - timedelta(days=60), last)
        daily = read_daily(args.daily, {d: s for d, s in calendar.items() if d < last},
                           members.symbols)
        reports = replay(config, History(calendar, (), [], {}, None), members, first, last,
                         daily=daily, scan=False, held=args.held_symbols, pending=args.pending_symbols)
        return {day: sorted({security(s) for s in report["monitor"]})
                for day, report in zip(sorted(sessions), reports, strict=True)}
    symbols = {security(s) for s in (args.symbols or ["SPY.US", "QQQ.US"])}
    symbols.update(args.held_symbols, args.pending_symbols)
    return dict.fromkeys(sessions, sorted(symbols))


def fetch(config, args, quotes, now):
    if not args.start or not args.end or args.start > args.end:
        raise ValueError("fetch 需要顺序正确的 --start 和 --end")
    sessions = xnys_sessions(args.start, args.end)
    if not sessions or any(s.close > now for s in sessions.values()):
        raise ValueError("fetch 只接受含已收盘交易日且无未来或未收盘交易日的区间")
    names = plan(config, args, sessions)
    local = defaultdict(list)
    if args.bars:
        seed = read_history(args.bars, timestamp=args.timestamp,
                            symbols=set().union(*names.values()), start=args.start, end=args.end)
        for row in seed.observations:
            local[row.start.astimezone(NY).date(), row.symbol].append(row)
    for day, session in sessions.items():
        for symbol in names[day]:
            yield reconcile(args.cache, session, symbol, local[day, symbol], quotes)
