"""港股只读历史缓存。预热用原生 15 分钟，回测区间只用真实 1 分钟。"""

from collections import Counter
from datetime import datetime, timedelta
import json

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ...market_data import HK, exchange_sessions, buckets
from ..paths import ROOT
from ..data.quotes import Quotes
from .data import HKClient, broker, digest, history_chunk, metadata


STUDY = ROOT / "resources" / "hk-research"


def study_days(start, end):
    if not start <= end < datetime.now(HK).date():
        raise ValueError("回测日期须为已结束的香港交易日")
    sessions = exchange_sessions(start - timedelta(days=200), end, HK)
    if start not in sessions or end not in sessions:
        raise ValueError("起止日期必须为香港交易日")
    previous = [s for d, s in sessions.items() if d < start][-112:]
    return previous, [s for d, s in sessions.items() if d >= start]


def chunk(quotes, symbol, days, span):
    first, last = days[0].date, days[-1].date
    name = f"{symbol}-{first}-{last}.json"
    path = STUDY / f"{span}m" / name
    key = dict(symbol=symbol, span=span, start=str(first), end=str(last), adjustment="raw")
    if path.exists():
        cached = json.loads(path.read_text(encoding="utf-8"))
        part = cached["data"]
        if (cached["digest"] != digest(part) or part["key"] != key
                or part["source"] not in ("longbridge", "yfinance")):
            raise ValueError(f"分片绑定不符 {name}")
        return part
    if quotes is None:
        raise ValueError(f"缺少 {span} 分钟分片 {name}，先运行 hk history")
    raw, source = history_chunk(quotes, symbol, first, last, span=span)
    bars = broker.candles_to_bars(raw, symbol, {s.date: s for s in days}, span, days[-1].close)
    amounts = {}
    for row in raw:
        stamp = broker.utc(row.timestamp)
        value = getattr(row, "turnover", None) if source == "longbridge" else None
        value = float(value) if value is not None else None
        if amounts.setdefault(stamp, value) != value:
            raise ValueError("历史成交额冲突")
    if not bars:
        raise ValueError(f"无可用分片 {name}")
    rows = [[int(b.start.timestamp()), b.open, b.high, b.low, b.close, b.volume,
             amounts[b.start]] for b in bars]
    part = dict(key=key, source=source, rows=rows,
                missing=sum(1 for day in days for _ in buckets(day, span)) - len(rows))
    atomic_json(path, dict(data=part, digest=digest(part)))
    return part


def parts(quotes, symbol, previous, days):
    for span, sessions, size in ((15, previous, 30), (1, days, 2)):
        for i in range(0, len(sessions), size):
            yield chunk(quotes, symbol, sessions[i:i + size], span)


def workflow(args, config):
    previous, days = study_days(args.start, args.end)
    path = STUDY / f"{args.start}_{args.end}" / "manifest.json"
    if args.command == "backtest":
        from .backtest import replay

        info = json.loads(path.read_text(encoding="utf-8"))
        if info["digest"] != digest(info["data"]) or info["data"]["config"] != config.config_hash():
            raise ValueError("研究快照与当前配置不符")
        return replay(config, previous, days, info["data"], path.parent)
    client = HKClient(args.env)
    try:
        today = datetime.now(HK).date()
        session = list(exchange_sessions(today - timedelta(days=12), today, HK).values())[-1]
        lots = metadata(client, config, session)
        quotes = Quotes(client=client, live=True)
        stats, hashes = {}, {}
        for i, symbol in enumerate([config.universe.benchmark, *config.universe.symbols], 1):
            print(f"[{i}/{len(lots)}] {symbol} 读取预热及回测行情", flush=True)
            items = list(parts(quotes, symbol, previous, days))
            hashes[symbol] = [digest(p) for p in items]
            stats[symbol] = dict(sources=dict(Counter(p["source"] for p in items)),
                                 missing={span: sum(p["missing"] for p in items if p["key"]["span"] == span)
                                          for span in (1, 15)})
        info = dict(lots=lots, config=config.config_hash(), stats=stats, hashes=hashes,
                    lot_as_of=str(today), start=str(args.start), end=str(args.end))
        atomic_json(path, dict(data=info, digest=digest(info)))
        print(f"完成 {len(days)} 日 {len(lots)} 只标的的历史行情核对，模拟交易关闭")
    finally:
        client.close()
