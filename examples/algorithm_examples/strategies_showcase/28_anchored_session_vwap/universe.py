"""盘前按 20 个已结束交易日的美元成交额生成 VWAP 股票池。"""

import argparse
import csv
from datetime import datetime, time, timedelta, timezone
import json
import math
from pathlib import Path
from statistics import median

from dotenv import load_dotenv

from investing_algorithm_framework import LongbridgeClient, LongbridgeOAuthCredential
from investing_algorithm_framework.infrastructure.longbridge import (
    NEW_YORK, sdk, us_calendar, us_session_close, us_symbol, us_trading_dates,
)
from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json
from investing_algorithm_framework.infrastructure.longbridge.selection import SelectionSource


DIRECTORY = Path(__file__).parent
POOL_DIRECTORY = DIRECTORY / "resources" / "universes"
LOOKBACK = 20


def session_open(day):
    return datetime.combine(day, time(9, 30), NEW_YORK)


def screening_window(client, now):
    today = now.astimezone(NEW_YORK).date()
    # 各次请求覆盖 30 个自然日。以交易所日历区分休市与单只标的缺日线。
    older = us_calendar(client, today - timedelta(days=45), today - timedelta(days=16))
    recent = us_calendar(client, today - timedelta(days=15), today + timedelta(days=14))
    dates = sorted(us_trading_dates(older) | us_trading_dates(recent))
    target = next((day for day in dates if now < session_open(day)), None)
    previous = [day for day in dates if target is not None and day < target][-LOOKBACK:]
    if len(previous) != LOOKBACK:
        raise ValueError("Next session requires 20 completed trading days")
    last_close = us_session_close(recent, previous[-1]) or us_session_close(older, previous[-1])
    if now < last_close:
        raise ValueError("Next session requires 20 completed trading days; retry after today's close")
    return target, previous


def read_candidates(path):
    candidates = {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            symbol = us_symbol(row["symbol"].strip())
            asset, group = row["asset"].strip(), row["group"].strip()
            if symbol in candidates or asset not in ("stock", "etf") or not group:
                raise ValueError(f"Invalid or duplicate candidate: {symbol}")
            candidates[symbol] = {"symbol": symbol, "asset": asset, "group": group}
    if not candidates:
        raise ValueError("Candidate CSV is empty")
    return candidates


def read_events(path, target):
    events = {}
    if path is not None:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                if row["trading_date"].strip() == target.isoformat() and row["event"].strip():
                    events.setdefault(us_symbol(row["symbol"].strip()), []).append(row["event"].strip())
    return events


def measure_liquidity(candles, sessions):
    # 日线价格和 turnover 同取未复权数据。对齐每个官方交易日后才比较中位数。
    by_date = {}
    for candle in candles:
        day = candle.timestamp.astimezone(NEW_YORK).date()
        if day not in sessions:
            continue
        if day in by_date:
            raise ValueError("duplicate_daily_bar")
        by_date[day] = (float(candle.close), float(candle.turnover))
    if set(by_date) != set(sessions):
        raise ValueError("missing_daily_bar")
    return liquidity_stats([by_date[day] for day in sessions])


def liquidity_stats(rows):
    if not all(math.isfinite(value) and value > 0 for row in rows for value in row):
        raise ValueError("invalid_daily_bar")
    return rows[-1][0], median(row[1] for row in rows)


def scan(source, candidates, target, sessions, *, size, sector_cap, events):
    eligible, rejected = [], {}
    api = sdk()
    cutoff = datetime.combine(sessions[-1], time.max, NEW_YORK)
    for symbol, row in candidates.items():
        try:
            history = source.history(symbol, api.Period.Day, api.AdjustType.NoAdjust,
                                     False, LOOKBACK + 1, cutoff, api.TradeSessions.Intraday)
            close, turnover = measure_liquidity(history, sessions)
        except (api.OpenApiException, ValueError, TypeError, OSError) as exc:
            rejected[symbol] = str(exc)
            continue
        if close < 10 or turnover < 100_000_000:
            rejected[symbol] = "below_minimum_price_or_turnover"
            continue
        eligible.append(dict(row, previous_close=close, median_turnover_usd=turnover,
                             events=events.get(symbol, [])))

    selected = rank_liquidity(eligible, rejected, size=size, sector_cap=sector_cap)
    if not selected:
        raise ValueError(f"No eligible securities; first rejections: {list(rejected.items())[:5]}")
    now = datetime.now(timezone.utc)
    if now >= session_open(target):
        raise ValueError("Scan completed after the target session opened")
    return {
        "schema_version": 1,
        "trading_date": target.isoformat(),
        "generated_at": now.isoformat(),
        "daily_through": sessions[-1].isoformat(),
        "size": size,
        "sector_cap": sector_cap,
        "selected": selected,
        "rejected": rejected,
    }


def rank_liquidity(eligible, rejected, *, size, sector_cap):
    """对盘前和历史股票池应用同一成交额排序与行业上限。"""
    selected, counts = [], {}
    for row in sorted(eligible, key=lambda item: (-item["median_turnover_usd"], item["symbol"])):
        group, symbol = row["group"], row["symbol"]
        if row["asset"] == "stock" and counts.get(group, 0) >= sector_cap:
            rejected[symbol] = "sector_cap"
        elif len(selected) >= size:
            rejected[symbol] = "size_cap"
        else:
            selected.append(row)
            if row["asset"] == "stock":
                counts[group] = counts.get(group, 0) + 1
    return selected


def load_universe(directory, now):
    """仅接受本交易日开盘前、已发布的快照；失效由模拟盘降为只管理敞口。"""
    day = now.astimezone(NEW_YORK).date()
    path = directory / f"{day}.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    stamp = datetime.fromisoformat(payload["generated_at"])
    if (payload["schema_version"] != 1 or payload["trading_date"] != day.isoformat()
            or stamp.tzinfo is None or stamp > now or stamp >= session_open(day)
            or datetime.fromisoformat(payload["daily_through"]).date() >= day):
        raise ValueError("Invalid universe date or publication time")
    groups = {}
    for row in payload["selected"]:
        symbol, group = us_symbol(row["symbol"]), row["group"]
        if symbol in groups or not isinstance(group, str) or not group:
            raise ValueError(f"Invalid or duplicate universe member: {symbol}")
        groups[symbol] = group
    if not groups:
        raise ValueError("Universe has no eligible members")
    return groups


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidates", type=Path, default=DIRECTORY / "universe_candidates.csv")
    parser.add_argument("--events", type=Path, help="Optional CSV: trading_date,symbol,event")
    parser.add_argument("--output-dir", type=Path, default=POOL_DIRECTORY)
    parser.add_argument("--size", type=int, default=30)
    parser.add_argument("--sector-cap", type=int, default=5)
    args = parser.parse_args()
    if args.size < 1 or args.sector_cap < 1:
        parser.error("size and sector-cap must be positive")
    candidates = read_candidates(args.candidates)
    load_dotenv(DIRECTORY / ".env", encoding="utf-8-sig")
    client = LongbridgeClient(LongbridgeOAuthCredential(), paper=True,
                              trading_enabled=False, quote_transport="http")
    try:
        target, sessions = screening_window(client, datetime.now(timezone.utc))
        result = scan(SelectionSource(client, args.output_dir), candidates, target, sessions,
                      size=args.size, sector_cap=args.sector_cap,
                      events=read_events(args.events, target))
        path = args.output_dir / f"{target}.json"
        atomic_json(path, result)
        print(f"{path}: {len(result['selected'])} selected, {len(result['rejected'])} rejected")
    finally:
        client.close()


if __name__ == "__main__":
    main()
