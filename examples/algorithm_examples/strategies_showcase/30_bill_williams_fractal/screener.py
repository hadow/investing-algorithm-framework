"""用前一美股交易日的已完成行情构建分形突破候选池。"""

import argparse
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import time

from dotenv import load_dotenv
import pandas as pd

from investing_algorithm_framework import LongbridgeClient, LongbridgeOAuthCredential
from investing_algorithm_framework.infrastructure.data_providers.longbridge import candle_frame
from investing_algorithm_framework.infrastructure.longbridge import (
    NEW_YORK, us_calendar, us_session_close, us_symbol, us_trading_dates,
)
from investing_algorithm_framework.infrastructure.longbridge.history_fallback import yahoo_us_intraday
from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json
from investing_algorithm_framework.infrastructure.longbridge.selection import SelectionSource, normalize_daily

if __package__:
    from .candidate_universe import discover_candidates
    from .paper_app import DIRECTORY, paper_settings
    from .profitunity.config import PROFILES, settings_payload
    from .profitunity.indicators.ohlc import OHLC_BOUNDS_ERROR, OHLCBoundsError
    from .profitunity.universe.screener import CandidateRejected, ScanRules, fractal_candidate, rank_pool
else:
    from candidate_universe import discover_candidates
    from paper_app import DIRECTORY, paper_settings
    from profitunity.config import PROFILES, settings_payload
    from profitunity.indicators.ohlc import OHLC_BOUNDS_ERROR, OHLCBoundsError
    from profitunity.universe.screener import CandidateRejected, ScanRules, fractal_candidate, rank_pool


BASE = "1h"
POOL_DIRECTORY = DIRECTORY / "resources" / "universe"
DEFAULT_BASE_SIZE = 90
SESSION_GRACE = timedelta(minutes=2)


def pool_directory(profile):
    return POOL_DIRECTORY if profile == "pine" else POOL_DIRECTORY.with_name("universe-profitunity")


def read_candidates(path):
    frame = pd.read_csv(path, encoding="utf-8-sig", dtype="string")
    frame.columns = frame.columns.str.strip().str.lower()
    if not frame.columns.is_unique or frame.empty or "symbol" not in frame or frame.symbol.isna().any():
        raise ValueError("Provide a nonempty candidate CSV with a symbol column")
    groups = frame["group"].fillna("") if "group" in frame else [""] * len(frame)
    candidates = {us_symbol(symbol.strip()): group.strip().lower() or us_symbol(symbol.strip())
                  for symbol, group in zip(frame.symbol, groups)}
    if len(candidates) != len(frame):
        raise ValueError("Candidate symbols must be unique")
    return candidates


def pool_window(client, now):
    """返回运行应使用的目标交易日及其前一交易日实际收市时刻。"""
    today = now.astimezone(NEW_YORK).date()
    calendar = us_calendar(client, today - timedelta(days=13), today + timedelta(days=13))
    days = sorted(us_trading_dates(calendar))
    target = next((day for day in days if day > today or (
        day == today and now < us_session_close(calendar, day) + SESSION_GRACE)), None)
    previous = max((day for day in days if target and day < target), default=None)
    if previous is None:
        raise ValueError("US calendar has no eligible session pair")
    return target, us_session_close(calendar, previous)


def history_grid(client, cutoff, count):
    """按交易日历构建小时线开盘网格，保留常规和半日市的尾根。"""
    day = cutoff.astimezone(NEW_YORK).date()
    day_count = max(50, (count // 7) * 2 + 14)
    cursor = day - timedelta(days=day_count)
    closes = {}
    while cursor <= day:
        end = min(day, cursor + timedelta(days=27))
        calendar = us_calendar(client, cursor, end)
        closes.update((session, us_session_close(calendar, session)) for session in us_trading_dates(calendar))
        cursor = end + timedelta(days=1)
    days = sorted(closes)
    stamps = [stamp for session in days for stamp in pd.date_range(
        closes[session].replace(hour=9, minute=30), closes[session], freq="1h", inclusive="left",
    )]
    if len(stamps) < count or len(days) < 20:
        raise ValueError("Insufficient candles in the US trading calendar")
    grid = pd.DatetimeIndex(stamps[-count:]).tz_convert("UTC").as_unit("us")
    return grid, days[-20:]


def _confirmed_hourly_frame(candles, grid):
    # 固定使用目标日前的最后一根小时 K 线，盘中补跑也使用同一历史窗口。
    bars = candle_frame(candles, pandas=True).loc[:grid[-1]]
    if not bars.index.equals(grid):
        raise ValueError("confirmed_hourly_grid_mismatch")
    return bars


def _hourly_candidate(source, symbol, cutoff, grid, settings, rules):
    bars = _confirmed_hourly_frame(source.signal_candlesticks(symbol, BASE, cutoff, len(grid)), grid)
    try:
        return fractal_candidate(bars, settings, rules)
    except OHLCBoundsError as primary_error:
        if (symbol, BASE) in source.yahoo_sources:
            raise
        try:
            candles = yahoo_us_intraday(source.client, symbol, BASE, cutoff, len(grid))
            bars = _confirmed_hourly_frame(candles, grid)
            source.yahoo_sources.add((symbol, BASE))
            return fractal_candidate(bars, settings, rules)
        except CandidateRejected:
            raise
        except Exception as fallback_error:
            detail = str(fallback_error) or type(fallback_error).__name__
            raise ValueError(f"{primary_error} | yfinance {BASE}: {detail}") from fallback_error


def scan(source, candidates, settings, rules, now, window=None):
    target, cutoff = window or pool_window(source.client, now)
    grid, days = history_grid(source.client, cutoff, max(300, settings.minimum_bars))
    passed, rejected, errors = [], {}, {}
    for symbol, group in candidates.items():
        try:
            row = _hourly_candidate(source, symbol, cutoff, grid, settings, rules)
            daily = normalize_daily(source.daily(symbol, days[-1], 25), days[-1])
            if list(daily.index[-20:].tz_convert(NEW_YORK).date) != days:
                raise ValueError("completed_daily_grid_mismatch")
            turnover = float(daily.DollarVolume.tail(20).mean())
            if turnover < rules.min_turnover:
                raise CandidateRejected("average_turnover_below_minimum")
            if "TurnoverSource" in daily:
                row["turnover_source"] = daily.TurnoverSource.iloc[-1]
            passed.append({**row, "symbol": symbol, "group": group, "turnover": turnover})
        except CandidateRejected as exc:
            rejected[symbol] = str(exc)
        except Exception as exc:
            errors[symbol] = str(exc) or type(exc).__name__
    selected, filtered = rank_pool(passed, rules)
    return {
        "schema_version": 1, "strategy": "bill_williams_fractal", "time_frame": BASE,
        "trading_date": target.isoformat(), "data_through": cutoff.isoformat(),
        "generated_at": now.isoformat(), "signal_bar": grid[-1].isoformat(),
        "settings": settings_payload(settings), "rules": asdict(rules), "candidates": dict(candidates),
        "ready": bool(selected or not errors), "selected": selected,
        "rejected": {**rejected, **filtered}, "data_errors": errors,
    }


def load_pool(directory, target, cutoff, now, settings):
    path = Path(directory) / f"{target}.json"
    report = json.loads(path.read_text(encoding="utf-8"))
    generated = datetime.fromisoformat(report["generated_at"])
    snapshot_settings = {"close_trail_atr": None, "momentum_lookback": 0, **report["settings"]}
    if (report["schema_version"] != 1 or report["strategy"] != "bill_williams_fractal"
            or report["time_frame"] != BASE or report["trading_date"] != target.isoformat()
            or report["data_through"] != cutoff.isoformat()
            or (report["settings"] != settings_payload(settings) and snapshot_settings != asdict(settings))
            or generated.tzinfo is None or not cutoff <= generated <= now or report["ready"] is not True):
        raise ValueError(f"Unusable fractal pool: {path}")
    symbols = tuple(us_symbol(row["symbol"]) for row in report["selected"])
    if len(symbols) != len(set(symbols)):
        raise ValueError(f"Duplicate symbol in fractal pool: {path}")
    return report, symbols


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidates", type=Path, help="Use a fixed CSV in place of the dynamic US universe")
    parser.add_argument("--symbols", nargs="+", help="Explicit US symbols, or a subset of --candidates")
    parser.add_argument("--base-size", type=int, default=DEFAULT_BASE_SIZE,
                        help="Maximum number of dynamic candidates sent to the history scan")
    parser.add_argument("--size", type=int, default=4)
    parser.add_argument("--max-per-group", type=int, default=1)
    parser.add_argument("--min-price", type=float, default=10)
    parser.add_argument("--min-turnover", type=float, default=25_000_000)
    parser.add_argument("--max-trigger-atr", type=float, default=1.5)
    parser.add_argument("--max-risk-atr", type=float, default=4)
    parser.add_argument("--tick-size", type=float, default=0.01)
    parser.add_argument("--settings", type=Path)
    parser.add_argument("--profile", choices=PROFILES)
    parser.add_argument("--directory", type=Path)
    parser.add_argument("--env-file", type=Path, default=DIRECTORY / ".env")
    parser.add_argument("--watch", action="store_true", help="Refresh each trading date; retry failures")
    args = parser.parse_args()
    try:
        cfg = paper_settings(args.settings, args.tick_size, args.profile)
        rules = ScanRules(args.size, args.max_per_group, args.min_price, args.min_turnover,
                          args.max_trigger_atr, args.max_risk_atr)
        candidates = read_candidates(args.candidates) if args.candidates else None
        if args.symbols:
            selected = tuple(dict.fromkeys(us_symbol(symbol) for symbol in args.symbols))
            if candidates is None:
                candidates = {symbol: symbol for symbol in selected}
            else:
                missing = set(selected) - candidates.keys()
                if missing:
                    raise ValueError(f"Symbols absent from the candidate CSV: {sorted(missing)}")
                candidates = {symbol: candidates[symbol] for symbol in selected}
        if candidates is None:
            if args.base_size < rules.size:
                raise ValueError("Dynamic base size must cover pool size")
            universe_spec = {"mode": "ivv_ijh_holdings", "base_size": args.base_size}
        else:
            universe_spec = {"mode": "csv" if args.candidates else "explicit"}
    except (OSError, TypeError, ValueError) as exc:
        parser.error(str(exc))
    args.directory = args.directory or pool_directory(cfg.profile)
    load_dotenv(args.env_file, encoding="utf-8-sig")
    client = LongbridgeClient(LongbridgeOAuthCredential(), paper=True, trading_enabled=False, quote_transport="http")
    source = SelectionSource(client, args.directory, yahoo_on_quota=True)
    try:
        while True:
            now = datetime.now(timezone.utc)
            try:
                target, cutoff = pool_window(client, now)
                try:
                    report, _ = load_pool(args.directory, target, cutoff, now, cfg)
                except (OSError, KeyError, TypeError, ValueError):
                    report = None
                if (report is None or report["rules"] != asdict(rules)
                        or report.get("candidate_source", {}).get("config") != universe_spec
                        or OHLC_BOUNDS_ERROR in report.get("data_errors", {}).values()
                        or (candidates is not None and report["candidates"] != candidates)):
                    base, discovery = candidates, {}
                    if base is None:
                        base, discovery = discover_candidates(client, cutoff, size=args.base_size,
                                                              min_price=rules.min_price)
                    print(f"{target}: {len(base)} candidates from {universe_spec['mode']}", flush=True)
                    report = scan(source, base, cfg, rules, now, (target, cutoff))
                    report["yfinance_history"] = sorted(source.yahoo_sources)
                    source.yahoo_sources.clear()
                    report["candidate_source"] = {"config": universe_spec, **discovery}
                    path = args.directory / f"{target}.json"
                    # 请求故障单独落盘，保留当天已有的有效快照。
                    atomic_json(path if report["ready"] else args.directory / f"{target}.failed.json", report)
                    print(f"{target}: {len(report['selected'])} selected, "
                          f"{len(report['data_errors'])} data errors", flush=True)
                if not args.watch:
                    return 0 if report["ready"] else 2
                time.sleep(60 if report["ready"] else 300)
            except Exception as exc:
                if not args.watch:
                    raise
                print(f"Selection failed: {exc}", flush=True)
                time.sleep(300)
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
