"""下载并缓存股票池组合回测所需的长桥正盘历史行情。"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
import json
from pathlib import Path
from threading import Lock
import time

import pandas as pd
from dotenv import load_dotenv

from investing_algorithm_framework import LongbridgeClient, LongbridgeOAuthCredential
from investing_algorithm_framework.infrastructure.data_providers.longbridge import candle_frame
from investing_algorithm_framework.infrastructure.longbridge import (
    _quote_request, sdk, us_calendar, us_session_close, us_symbol, us_trading_dates,
)

if __package__:
    from .session_vwap import FIVE, NY, prepare_bars
    from .universe import DIRECTORY, LOOKBACK, liquidity_stats, rank_liquidity, read_candidates, session_open
else:
    from session_vwap import FIVE, NY, prepare_bars
    from universe import DIRECTORY, LOOKBACK, liquidity_stats, rank_liquidity, read_candidates, session_open


class History:
    def __init__(self, client, directory):
        self.client, self.directory = client, directory
        self.api = sdk()
        self.lock, self.next_request = Lock(), 0.0

    def _request(self, *args):
        # 同一行情上下文共享限速，允许请求等待网络时并行处理其他标的。
        with self.lock:
            delay = self.next_request - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            self.next_request = time.monotonic() + 0.53
        return self.client.quote.history_candlesticks_by_date(*args)

    def read(self, request):
        symbol, period, start, end = request
        cache = self.directory / "history" / period / f"{symbol}-{start}-{end}.parquet"
        if cache.exists():
            return request, pd.read_parquet(cache)
        for attempt in range(3):
            try:
                candles = _quote_request(
                    self._request, symbol, getattr(self.api.Period, period),
                    self.api.AdjustType.NoAdjust, start, end, self.api.TradeSessions.Intraday,
                )
            except Exception as exc:
                code = getattr(exc, "code", None)
                transient = isinstance(exc, (TimeoutError, ConnectionError)) or code in (
                    301602, 500, 502, 503, 504,
                )
                if not transient or attempt == 2:
                    raise RuntimeError(f"History {symbol} {period} {start}–{end}: {exc}") from exc
                time.sleep(2 ** attempt)
            else:
                break
        frame = candle_frame(candles, pandas=True)
        if period == "Day":
            turnover = {c.timestamp.astimezone(NY).date(): float(c.turnover) for c in candles}
            frame["Turnover"] = frame.index.tz_convert(NY).map(lambda stamp: turnover[stamp.date()])
        cache.parent.mkdir(parents=True, exist_ok=True)
        temporary = cache.with_suffix(".tmp")
        frame.to_parquet(temporary)
        temporary.replace(cache)
        return request, frame

    def collect(self, requests, description):
        print(f"{description}: {len(requests)} requests (including cache)", flush=True)
        result = {}
        with ThreadPoolExecutor(max_workers=5) as pool:
            for count, (request, frame) in enumerate(pool.map(self.read, requests), 1):
                result[request] = frame
                if count % 25 == 0 or count == len(requests):
                    print(f"{description}: {count}/{len(requests)}", flush=True)
        return result


def historical_sessions(client, start, end):
    closes = {}
    cursor = start - timedelta(days=45)
    while cursor <= end:
        stop = min(end, cursor + timedelta(days=29))
        calendar = us_calendar(client, cursor, stop)
        closes.update({day: us_session_close(calendar, day) for day in us_trading_dates(calendar)})
        cursor = stop + timedelta(days=1)
    days = sorted(closes)
    trial = [day for day in days if start <= day <= end]
    before = [day for day in days if day < start][-LOOKBACK:]
    if len(before) != LOOKBACK or not trial:
        raise ValueError("History requires 20 earlier sessions and at least one replay session")
    return before, trial, closes


def historical_members(history, candidates, before, days, *, size, sector_cap):
    symbols = sorted(candidates)
    records = history.collect([(s, "Day", before[0], days[-1]) for s in symbols], "Daily liquidity")
    lookup = {}
    for (symbol, _, _, _), frame in records.items():
        dates = frame.index.tz_convert(NY).date
        if len(dates) != len(set(dates)):
            raise ValueError(f"Duplicate daily bar for {symbol}")
        lookup[symbol] = dict(zip(dates, zip(frame.Close, frame.Turnover)))
    sessions = before + days
    pools, missing = {}, []
    for index, day in enumerate(days, LOOKBACK):
        previous = sessions[index - LOOKBACK:index]
        eligible, rejected = [], {}
        for symbol in symbols:
            rows = [lookup[symbol].get(date_) for date_ in previous]
            if any(row is None for row in rows):
                missing.append((day, symbol, "missing_daily_bar"))
                continue
            try:
                close, turnover = liquidity_stats(rows)
            except ValueError as exc:
                missing.append((day, symbol, str(exc)))
                continue
            if close >= 10 and turnover >= 100_000_000:
                eligible.append(dict(candidates[symbol], median_turnover_usd=turnover))
        pools[day] = {row["symbol"]: row["group"] for row in rank_liquidity(
            eligible, rejected, size=size, sector_cap=sector_cap,
        )}
    return pools, missing


def chunks(days, size):
    for offset in range(0, len(days), size):
        yield days[offset:offset + size]


def intraday(history, schedule, period, needed, description):
    step = 5 if period == "Min_5" else 1
    day_ranges = {
        day: pd.date_range(session_open(day), schedule[day], inclusive="left", freq=f"{step}min").tz_convert("UTC")
        for day in sorted(schedule)
    }
    batches = {}
    for symbol, dates in needed.items():
        for block in chunks(list(day_ranges), 12 if step == 5 else 2):
            active = sorted(set(block) & dates)
            if active:
                batches[symbol, period, active[0], active[-1]] = active
    rows, coverage, opening_adjustments = {}, [], []
    for request, frame in history.collect(list(batches), description).items():
        symbol = request[0]
        for day in batches[request]:
            stamps = day_ranges[day]
            existing = stamps.intersection(frame.index)
            day_frame = frame.loc[existing]
            opening = stamps[0]
            if opening in existing:
                candle = day_frame.loc[opening]
                if candle.Low <= candle.Close <= candle.High and (
                    candle.Open < candle.Low or candle.Open > candle.High
                ):
                    # 保留源数据报出的开盘价和收盘价，仅扩大首根 K 线的范围。
                    opening_adjustments.append((day, symbol, period, candle.Open, candle.High, candle.Low))
                    day_frame.loc[opening, "High"] = max(candle.High, candle.Open)
                    day_frame.loc[opening, "Low"] = min(candle.Low, candle.Open)
            rows[symbol, day] = day_frame
            if len(existing) != len(stamps):
                coverage.append((day, symbol, period, len(stamps), len(existing)))
    return rows, coverage, opening_adjustments


def prepare(client, args):
    if args.start > args.end or args.end >= datetime.now(NY).date():
        raise ValueError("Use an ordered interval of completed trading days")
    args.directory.mkdir(parents=True, exist_ok=True)
    history = History(client, args.directory)
    before, days, closes = historical_sessions(client, args.start, args.end)
    candidates = read_candidates(args.candidates)
    snapshot = json.loads(args.snapshot.read_text(encoding="utf-8"))
    fixed = {us_symbol(item["symbol"]): item["group"] for item in snapshot["selected"]}
    point_in_time, missing = historical_members(
        history, candidates, before, days, size=snapshot["size"], sector_cap=snapshot["sector_cap"],
    )
    print(f"Sessions: {len(days)}, {days[0]}–{days[-1]}, fixed names: {len(fixed)}, "
          f"rolling names: {len(set().union(*point_in_time.values()))}", flush=True)

    # 先用 5m 筛出信号，只为有入场候选的标的交易日下载 1m。
    study_days = before[-2:] + days
    symbol_days = {s: set(days) for s in fixed}
    for day, pool in point_in_time.items():
        for symbol in pool:
            symbol_days.setdefault(symbol, set()).add(day)
    # 指标冷却跨交易日。首次、末次入池之间也需要连续的 K 线。
    continuous = {
        symbol: set(study_days[study_days.index(min(seen)) - 2:study_days.index(max(seen)) + 1])
        for symbol, seen in symbol_days.items()
    }
    bars, coverage, opening_adjustments = intraday(
        history, {d: closes[d] for d in study_days}, "Min_5", continuous, "Five-minute bars",
    )
    signals = []
    for symbol, dates in continuous.items():
        frame = prepare_bars(pd.concat([bars[symbol, day] for day in sorted(dates)]))
        for row in frame.loc[frame.entry].itertuples():
            day = row.Index.tz_convert(NY).date()
            if day not in symbol_days[symbol] or row.Index + FIVE >= closes[day] - FIVE:
                continue
            signals.append((row.Index + FIVE, day, symbol, row.Close, row.stop, row.vwap,
                            symbol in point_in_time.get(day, {}), symbol in fixed))
    signals = pd.DataFrame(signals, columns=[
        "entry_time", "Date", "symbol", "signal_close", "stop", "target", "rolling", "fixed",
    ]).sort_values(["entry_time", "symbol"])
    need_minutes = {symbol: set(rows.Date) for symbol, rows in signals.groupby("symbol")}
    print(f"Candidate signals: {len(signals)}, symbol-days with signals: "
          f"{sum(map(len, need_minutes.values()))}", flush=True)
    minutes, minute_coverage, minute_adjustments = intraday(
        history, {d: closes[d] for d in days}, "Min_1", need_minutes, "One-minute bars",
    )
    if not minutes:
        raise ValueError("No entry signals in the requested portfolio and dates")

    signals.to_parquet(args.directory / "signals.parquet", index=False)
    pd.concat(minutes, names=["symbol", "Date", "Datetime"]).to_parquet(args.directory / "minutes.parquet")
    pd.DataFrame([(day, closes[day].strftime("%H:%M")) for day in days], columns=["Date", "Close"]).to_csv(
        args.directory / "sessions.csv", index=False,
    )
    pd.DataFrame([
        (mode, day, symbol, group)
        for day in days for mode, pool in (("rolling", point_in_time[day]), ("fixed", fixed))
        for symbol, group in pool.items()
    ], columns=["universe", "Date", "symbol", "group"]).to_csv(args.directory / "universe.csv", index=False)
    pd.DataFrame(coverage + minute_coverage, columns=["Date", "symbol", "period", "expected", "actual"]).to_csv(
        args.directory / "coverage.csv", index=False,
    )
    pd.DataFrame(missing, columns=["Date", "symbol", "reason"]).to_csv(args.directory / "daily_missing.csv", index=False)
    pd.DataFrame(opening_adjustments + minute_adjustments, columns=[
        "Date", "symbol", "period", "source_open", "source_high", "source_low",
    ]).to_csv(args.directory / "opening_range_adjustments.csv", index=False)
    study = {
        "source": "Longbridge unadjusted regular-session history",
        "requested_start": args.start.isoformat(), "requested_end": args.end.isoformat(),
        "fixed_snapshot_date": snapshot["trading_date"],
        "pool_size": snapshot["size"], "sector_cap": snapshot["sector_cap"],
        "candidate_count": len(candidates), "fixed_symbol_count": len(fixed),
        "rolling_symbol_count": len(set().union(*point_in_time.values())),
        "daily_lookback_sessions": LOOKBACK,
    }
    (args.directory / "study.json").write_text(json.dumps(study, indent=2) + "\n", encoding="utf-8")
    print(f"Prepared {args.directory} with {len(coverage)} incomplete 5m and {len(minute_coverage)} incomplete 1m sessions", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--candidates", type=Path, default=DIRECTORY / "universe_candidates.csv")
    args = parser.parse_args()
    load_dotenv(DIRECTORY / ".env", encoding="utf-8-sig")
    client = LongbridgeClient(LongbridgeOAuthCredential(), paper=True, trading_enabled=False, quote_transport="http")
    try:
        prepare(client, args)
    finally:
        client.close()


if __name__ == "__main__":
    main()
