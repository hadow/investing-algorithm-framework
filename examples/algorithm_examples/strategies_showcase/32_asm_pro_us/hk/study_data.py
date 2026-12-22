"""港股研究专用缓存。仅获取曾经入围股票和基准的执行分钟，不据此改变每日名单。"""

from collections import Counter
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ...market_data import DAY, HK, exchange_sessions
from ..data.events import _aggregate, trading_ends, trading_windows
from ..market import Bar, MINUTE
from ..data.quotes import Quotes, QuoteError
from .data import HKClient, digest, metadata
from .history import STUDY, chunk, study_days
from .pool import select


def load_rows(quotes, codes, sessions, span, manifest, *, with_source=False, optional=()):
    size = 40 if span == 15 else 3
    for i, symbol in enumerate(sorted(codes), 1):
        if quotes is None and span == 15 and symbol in manifest.get("unavailable", {}):
            yield symbol, []
            continue
        rows = []
        hashes = []
        for j in range(0, len(sessions), size):
            try:
                part = chunk(quotes, symbol, sessions[j:j + size], span)
            except QuoteError as exc:
                # 只允许在研究起点前的首个预热分片排除标的。不能用后续覆盖率倒选样本。
                if (quotes is None or span != 15 or j or symbol not in optional
                        or str(exc) != "yfinance_unavailable"):
                    raise
                manifest["unavailable"][symbol] = "301607_yfinance_unavailable"
                print(f"[15m {i}/{len(codes)}] {symbol} 额度耗尽且历史预热无法补齐", flush=True)
                break
            hashes.append(digest(part))
            if with_source:
                rows.extend((row, part["source"]) for row in part["rows"])
            else:
                rows.extend(part["rows"])
            if quotes is not None:
                manifest["sources"][part["source"]] += 1
                manifest["missing"][str(span)] += part["missing"]
        if not hashes:
            yield symbol, []
            continue
        key = f"{span}/{symbol}"
        if quotes is not None:
            manifest["hashes"][key] = hashes
            print(f"[{span}m {i}/{len(codes)}] {symbol} {len(rows)}", flush=True)
        elif manifest["hashes"][key] != hashes:
            raise ValueError("研究行情已发生变化")
        yield symbol, rows


def screen(config, lots, previous, days, rows):
    # 严格匹配盘前 15 分钟档案。各日只允许使用前一交易日及更早的数据。
    closed = {s: {DAY: {}, 240: {}} for s in lots}
    sessions = previous + days[:-1]
    windows = [(span, start, end, short, trading_ends(s, start, end, 15 * MINUTE))
               for s in sessions for span in (DAY, 240)
               for start, end, short in trading_windows(s, span)]
    for symbol, values in rows:
        bars = {}
        for stamp, o, h, low, c, volume, amount in values:
            start = datetime.fromtimestamp(stamp, timezone.utc)
            end = start + 15 * MINUTE
            if end in bars:
                raise ValueError("筛选行情重复")
            bars[end] = Bar(symbol, start, end, o, h, low, c, volume, available_at=end, turnover=amount)
        for span, start, end, short, ends in windows:
            if all(t in bars for t in ends):
                closed[symbol][span][end] = _aggregate([bars[t] for t in ends], start, end, short)
    pools = {}
    for i, session in enumerate(days):
        known = sessions[i:i + len(previous)]
        # 与单日盘前的预热窗口一致，不让早期多出的历史补足近期的高周期缺口。
        visible = {s: {span: {t: b for t, b in bars.items()
                              if known[0].open < t <= known[-1].close}
                       for span, bars in data.items()} for s, data in closed.items()}
        stream = SimpleNamespace(now=known[-1].close, closed=visible)
        pools[session.date] = select(config, session.date, known, stream, lots)
    return pools


def workflow(args, config):
    previous, days = study_days(args.start, args.end)
    suffix = "-partial" if args.allow_missing_warmup else ""
    directory = STUDY / f"study-{args.start}-{args.end}-{config.config_hash()[:12]}{suffix}"
    path = directory / "manifest.json"
    if args.command == "study":
        from .study import compare

        saved = json.loads(path.read_text(encoding="utf-8"))
        info = saved["data"]
        if (saved["digest"] != digest(info) or info["config"] != config.config_hash()
                or (info.get("unavailable") and not args.allow_missing_warmup)
                or not set(info.get("unavailable", {})) <= set(config.universe.symbols)):
            raise ValueError("港股研究清单绑定不符")
        return compare(config, previous, days, info, directory)

    client = HKClient(args.env)
    try:
        today = datetime.now(HK).date()
        session = list(exchange_sessions(today - timedelta(days=12), today, HK).values())[-1]
        lots = metadata(client, config, session)
        info = dict(config=config.config_hash(), lots=lots, lot_as_of=str(today),
                    sources=Counter(), missing=Counter(), hashes={}, unavailable={})
        quotes = Quotes(client=client, live=True)
        optional = config.universe.symbols if args.allow_missing_warmup else ()
        rows = load_rows(quotes, lots, previous + days, 15, info, optional=optional)
        pools = screen(config, lots, previous, days, rows)
        if not any(pool.symbols for pool in pools.values()):
            raise ValueError("无入选标的，无法开展对照")
        active = {s for pool in pools.values() for s in pool.symbols} | {config.universe.benchmark}
        info["active"] = sorted(active)
        info["pools"] = {str(d): p.symbols for d, p in pools.items()}
        for _ in load_rows(quotes, active, days, 1, info):
            pass
        atomic_json(path, dict(data=info, digest=digest(info)))
        print(f"已冻结 {len(days)} 个交易日，缺预热 {len(info['unavailable'])} 只，未启用交易")
    finally:
        client.close()
