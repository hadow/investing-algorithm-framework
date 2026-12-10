"""补齐 ETF 正盘分钟数据。复用长桥只读客户端，按已存在的完整交易日跳过下载。"""

import argparse
from datetime import date, datetime
from itertools import groupby
from pathlib import Path
from time import monotonic, sleep

import pandas as pd
from dotenv import load_dotenv

from investing_algorithm_framework import LongbridgeClient, LongbridgeOAuthCredential
from investing_algorithm_framework.infrastructure.data_providers.longbridge import candle_frame
from investing_algorithm_framework.infrastructure.longbridge import _quote_request, sdk

if not __package__:
    import sys

    script = Path(__file__).resolve()
    sys.path.insert(0, str(script.parents[4]))
    __package__ = f"examples.algorithm_examples.strategies_showcase.{script.parent.name}"


from .market import NY, buckets, read_history, xnys_sessions


def require_existing_oauth(_url):
    raise RuntimeError("Longbridge OAuth needs authorization. Use an authorized local credential cache.")


def available_chunks(sessions, local, source_minutes):
    def complete(day):
        expected = {start for start, _, _ in buckets(sessions[day], source_minutes)}
        return expected <= set(local.get(day, ()))

    size = {1: 1, 5: 10, 60: 30}[source_minutes]
    for ready, group in groupby(sorted(sessions), key=complete):
        days = list(group)
        for offset in range(0, len(days), size):
            yield ready, days[offset:offset + size]


def fill_history(client, sessions, existing, directory, source_minutes=1):
    api = sdk()
    last_request = 0.0
    directory.mkdir(parents=True, exist_ok=True)
    for symbol, bars in sorted(existing.items()):
        local = {}
        for bar in bars:
            local.setdefault(bar.start.astimezone(NY).date(), {})[bar.start] = bar
        rows = []
        for ready, section in available_chunks(sessions, local, source_minutes):
            day, last = section[0], section[-1]
            expected = {start for d in section for start, _, _ in buckets(sessions[d], source_minutes)}
            cache = directory / f"{symbol}-{day}-{last}.parquet"
            if source_minutes == 1 and not cache.exists():
                cache = directory / f"{symbol}-{day}.parquet"
            if ready:
                rows.extend({"Symbol": symbol, "Datetime": b.start, "Open": b.open,
                             "High": b.high, "Low": b.low, "Close": b.close, "Volume": b.volume}
                            for d in section for b in local[d].values())
                continue
            if cache.is_file():
                frame = pd.read_parquet(cache)
            else:
                for retry in range(3):
                    sleep(max(0, 0.55 - (monotonic() - last_request)))
                    last_request = monotonic()
                    try:
                        data = _quote_request(
                            client.quote.history_candlesticks_by_date,
                            symbol, getattr(api.Period, f"Min_{source_minutes}"), api.AdjustType.NoAdjust,
                            day, last, api.TradeSessions.Intraday,
                        )
                    except Exception as exc:
                        if retry == 2 or getattr(exc, "code", None) not in {429, 500, 502, 503, 504, 301602}:
                            raise
                        sleep(2 ** retry)
                    else:
                        break
                frame = candle_frame(data, pandas=True).rename_axis("Datetime").reset_index()
                frame.insert(0, "Symbol", symbol)
                print(f"{symbol} {day} to {last}: {len(frame)}/{len(expected)}", flush=True)
                if not frame.empty:
                    temp = cache.with_suffix(".tmp")
                    frame.to_parquet(temp, index=False)
                    temp.replace(cache)
            downloaded = {row["Datetime"]: row for row in frame.to_dict("records")}
            for d in section:
                for ts, b in local.get(d, {}).items():
                    downloaded.setdefault(ts, {
                        "Symbol": symbol, "Datetime": b.start, "Open": b.open,
                        "High": b.high, "Low": b.low, "Close": b.close, "Volume": b.volume,
                    })
            rows.extend(downloaded.values())
        yield pd.DataFrame(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--existing", type=Path, nargs="+")
    parser.add_argument("--source-minutes", type=int, choices=(1, 5, 60), default=1)
    parser.add_argument("--symbols", nargs="+", default=["SPY.US", "QQQ.US"])
    parser.add_argument("--env", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not args.start <= args.end < datetime.now(NY).date():
        parser.error("Date range must contain only completed US trading dates")
    if args.env:
        load_dotenv(args.env, encoding="utf-8-sig")
    sessions = xnys_sessions(args.start, args.end)
    if not sessions:
        parser.error("No US trading sessions in the requested date range")
    symbols = [s.upper() for s in args.symbols]
    cached = {symbol: [] for symbol in symbols}
    if args.existing:
        cached, _, _ = read_history(args.existing, symbols, args.source_minutes,
                                    args.start, args.end, sessions)
    client = LongbridgeClient(LongbridgeOAuthCredential(), paper=True, trading_enabled=False,
                              quote_transport="http", on_open_url=require_existing_oauth)
    try:
        cache_dir = {1: "daily", 5: "five-minute", 60: "hourly"}[args.source_minutes]
        combined = pd.concat(fill_history(
            client, sessions, cached, args.output.parent / cache_dir, args.source_minutes,
        ))
    finally:
        client.close()
    if combined.empty:
        raise ValueError(f"Longbridge returned no {args.source_minutes}m bars for this date range")
    combined.sort_values(["Symbol", "Datetime"]).to_parquet(args.output, index=False)


if __name__ == "__main__":
    main()
