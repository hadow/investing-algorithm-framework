# SPDX-License-Identifier: GPL-3.0-or-later
"""扫描候选美股并保存可供模拟账户直接读取的 ASM Pro 股票池。"""

import argparse
from datetime import date, datetime, timedelta, timezone
import json
import math
from pathlib import Path

from dotenv import load_dotenv

from investing_algorithm_framework import LongbridgeClient, LongbridgeOAuthCredential
from investing_algorithm_framework.infrastructure.longbridge import (
    NEW_YORK, latest_completed_us_bar, us_symbol,
)
from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json
from investing_algorithm_framework.infrastructure.longbridge.selection import normalize_daily

from .engine import Settings, target_room
from .market import BASE, HIGHER, MarketHistory, trading_day


DIRECTORY = Path(__file__).resolve().parent
POOL = DIRECTORY / "resources" / "universe"
DEFAULT_CANDIDATES = (
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "AVGO", "TSLA", "AMD",
    "JPM", "BAC", "GS", "V", "MA", "XOM", "CVX", "COP", "CAT", "GE", "UNP",
    "COST", "WMT", "HD", "MCD", "UNH", "LLY", "ABBV", "PG", "KO", "PEP",
)


def symbols_from_arg(values):
    candidates = (value.strip().upper() for argument in values for value in argument.split(","))
    return tuple(dict.fromkeys(us_symbol(value if value.endswith(".US") else f"{value}.US")
                               for value in candidates if value))


def rank_candidate(symbol, bar, turnover, cfg, *, side, min_price, min_turnover, min_room):
    """同一个排序函数用于实时扫描和逐日历史重建。输入行必须已经收盘。"""
    if not math.isfinite(turnover) or turnover < min_turnover:
        raise ValueError("daily_turnover_below_minimum")
    if bar.Close < min_price:
        raise ValueError("price_below_minimum")
    if cfg.use_htf and not bar[f"htf_{side}"]:
        raise ValueError("higher_timeframe_not_aligned")
    if cfg.avoid_chop and bar.regime == "chop":
        raise ValueError("choppy_regime")
    stop = float(bar[f"stop_{side}"])
    if not math.isfinite(stop) or stop <= 0:
        raise ValueError("invalid_protective_stop")
    room_target, room_rr = target_room(bar, cfg, side)
    if not math.isfinite(room_rr) or room_rr < min_room:
        raise ValueError("insufficient_structure_adjusted_room")
    spread = float(bar.spread if side == "long" else -bar.spread)
    directional_score = float(bar[f"score_{side}"])
    if not all(math.isfinite(x) for x in (directional_score, spread, bar.confidence)) or spread <= 0:
        raise ValueError("no_directional_edge")
    return {
        "symbol": symbol, "score": directional_score, "directional_edge": spread,
        "confidence": float(bar.confidence), "structure_rr": room_rr,
        "structure_target": room_target, "initial_stop": stop, "close": float(bar.Close),
        "regime": str(bar.regime), "turnover_20d": turnover, "signal": bool(bar[f"signal_{side}"]),
        "strong_signal": bool(bar[f"strong_{side}"]),
        "rank_score": .65 * directional_score + .35 * min(spread, 45) + 8 * min(room_rr, 3),
    }


def rank_key(row):
    # 排的是观察名单，尚未上穿阈值的标的也可以进入候选池。
    return (-row["strong_signal"], -row["signal"], -row["rank_score"],
            -row["turnover_20d"], row["symbol"])


def scan(market, candidates, now, *, size=8, min_price=10, min_turnover=25_000_000,
         min_room=.75, side="long", settings=None):
    if (size < 1 or side not in ("long", "short")
            or not all(math.isfinite(x) and x >= 0 for x in (min_price, min_turnover, min_room))):
        raise ValueError("Invalid screener limits or direction")
    cfg = settings or Settings()
    client = market.client
    target_day = trading_day(client, now, after_close=True)
    day = now.astimezone(NEW_YORK).date()
    daily_sessions = market.sessions(day - timedelta(days=40), day)
    daily_cutoff = max(d for d in daily_sessions if d < target_day)
    latest = latest_completed_us_bar(client, BASE, now)
    ranked, rejected = [], {}
    for symbol in dict.fromkeys(us_symbol(symbol) for symbol in candidates):
        try:
            # 日均成交额来自原始成交额，结束日期只取上一个完整交易日。
            daily = normalize_daily(market.source.daily(symbol, daily_cutoff, 25), daily_cutoff)
            if len(daily) < 20:
                raise ValueError("insufficient_completed_daily_bars")
            daily_dates = set(daily.index[-20:].tz_convert(NEW_YORK).date)
            if daily_dates != set(sorted(d for d in daily_sessions if d <= daily_cutoff)[-20:]):
                raise ValueError("daily_bars_do_not_match_trading_calendar")
            turnover = float(daily.DollarVolume.iloc[-20:].mean())
            if turnover < min_turnover:
                raise ValueError("daily_turnover_below_minimum")
            bars = market.history(symbol, BASE, now)
            if bars.empty or bars.index[-1] != latest:
                raise ValueError("latest_completed_1h_bar_missing")
            if bars.Close.iloc[-1] < min_price:
                raise ValueError("price_below_minimum")
            higher = market.history(symbol, HIGHER, now) if cfg.use_htf else None
            bar = market.evaluate(bars, higher, cfg).iloc[-1]
            ranked.append(rank_candidate(symbol, bar, turnover, cfg, side=side, min_price=min_price,
                                         min_turnover=min_turnover, min_room=min_room))
        except Exception as exc:
            rejected[symbol] = str(exc) or type(exc).__name__
    ranked.sort(key=rank_key)
    for row in ranked[size:]:
        rejected[row["symbol"]] = "below_pool_cutoff"
    return {
        "schema_version": 1,
        "strategy": "apex_signal_matrix_pro",
        "side": side,
        "base_period": BASE,
        "higher_period": HIGHER,
        "trading_date": target_day.isoformat(),
        "as_of": now.isoformat(),
        "signal_bar": latest.isoformat(),
        "daily_through": daily_cutoff.isoformat(),
        "min_structure_rr": min_room,
        "selected": ranked[:size],
        "rejected": rejected,
    }


def pool_path(directory, day, side):
    return Path(directory) / f"{day}-{side}.json"


def load_pool(directory, day, now):
    path = pool_path(directory, day, "long")
    payload = json.loads(path.read_text(encoding="utf-8"))
    as_of = datetime.fromisoformat(payload["as_of"])
    signal_bar = datetime.fromisoformat(payload["signal_bar"])
    daily_through = date.fromisoformat(payload["daily_through"])
    threshold = float(payload["min_structure_rr"])
    earliest = day - timedelta(days=7)
    if (payload["schema_version"] != 1 or payload["strategy"] != "apex_signal_matrix_pro"
            or payload["side"] != "long" or payload["trading_date"] != day.isoformat()
            or payload["base_period"] != BASE or payload["higher_period"] != HIGHER
            or as_of.tzinfo is None or signal_bar.tzinfo is None
            or not signal_bar < as_of <= now
            or not earliest <= daily_through < day
            or not earliest <= as_of.astimezone(NEW_YORK).date() <= day
            or not math.isfinite(threshold) or threshold < 0):
        raise ValueError(f"Invalid ASM selection snapshot: {path}")
    selected = tuple(us_symbol(row["symbol"]) for row in payload["selected"])
    if len(selected) != len(set(selected)):
        raise ValueError("Duplicate ticker in selection snapshot")
    return selected, threshold


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidates", nargs="+", default=DEFAULT_CANDIDATES,
                        help="US tickers, separated by spaces or commas")
    parser.add_argument("--size", type=int, default=8)
    parser.add_argument("--side", choices=("long", "short"), default="long")
    parser.add_argument("--min-price", type=float, default=10)
    parser.add_argument("--min-turnover", type=float, default=25_000_000)
    parser.add_argument("--min-room", type=float, default=.75)
    parser.add_argument("--output-dir", type=Path, default=POOL)
    args = parser.parse_args()
    candidates = symbols_from_arg(args.candidates)
    if not candidates:
        parser.error("At least one candidate is required")
    if (args.size < 1 or not all(math.isfinite(x) and x >= 0
                                 for x in (args.min_price, args.min_turnover, args.min_room))):
        parser.error("Size must be positive and thresholds must be finite and nonnegative")
    load_dotenv(DIRECTORY / ".env", encoding="utf-8-sig")
    client = LongbridgeClient(LongbridgeOAuthCredential(), paper=True, trading_enabled=False,
                              quote_transport="http")
    try:
        payload = scan(MarketHistory(client, args.output_dir), candidates, datetime.now(timezone.utc),
                       size=args.size, min_price=args.min_price, min_turnover=args.min_turnover,
                       min_room=args.min_room, side=args.side)
        path = pool_path(args.output_dir, payload["trading_date"], args.side)
        atomic_json(path, payload)
        print(f"{path}: {len(payload['selected'])} selected, {len(payload['rejected'])} rejected")
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
