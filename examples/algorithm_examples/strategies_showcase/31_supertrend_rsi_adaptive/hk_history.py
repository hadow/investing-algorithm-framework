"""下载港股正盘研究数据及每手股数，使用只读 OAuth 行情。"""

import argparse
from datetime import date, datetime, timezone
from pathlib import Path
import time

from dotenv import load_dotenv

from investing_algorithm_framework import LongbridgeClient, LongbridgeOAuthCredential
from investing_algorithm_framework.infrastructure.longbridge import _quote_request, sdk
from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

if not __package__:
    import sys

    script = Path(__file__).resolve()
    sys.path.insert(0, str(script.parents[4]))
    __package__ = f"examples.algorithm_examples.strategies_showcase.{script.parent.name}"

from .backtest import hk_symbol
from .hk_broker import board_lots, candles_to_bars
from .hk_paper import DEFAULT_SYMBOLS, no_browser
from .market import HK, exchange_sessions


def main():
    import pandas as pd

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", required=True, type=date.fromisoformat)
    parser.add_argument("--end", required=True, type=date.fromisoformat)
    parser.add_argument("--source-minutes", type=int, choices=(1, 5), default=5)
    parser.add_argument("--symbols", nargs="+", type=hk_symbol, default=DEFAULT_SYMBOLS)
    parser.add_argument("--env", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not args.start <= args.end < datetime.now(HK).date():
        parser.error("Select an ordered interval of completed Hong Kong sessions")
    sessions = exchange_sessions(args.start, args.end, HK)
    if not sessions:
        parser.error("No Hong Kong trading sessions in interval")
    load_dotenv(args.env, encoding="utf-8-sig", override=True)
    client = LongbridgeClient(LongbridgeOAuthCredential(), paper=True, trading_enabled=False,
                              on_open_url=no_browser, quote_transport="http")
    api = sdk()
    try:
        lots = board_lots(client.quote, args.symbols)
        days = list(sessions)
        size = 1 if args.source_minutes == 1 else 10
        rows = []
        for symbol in args.symbols:
            for i in range(0, len(days), size):
                chunk = days[i:i + size]
                raw = _quote_request(client.quote.history_candlesticks_by_date,
                                     symbol, getattr(api.Period, f"Min_{args.source_minutes}"),
                                     api.AdjustType.NoAdjust, chunk[0], chunk[-1], api.TradeSessions.Intraday)
                bars = candles_to_bars(raw, symbol, {day: sessions[day] for day in chunk},
                                       args.source_minutes, datetime.now(timezone.utc))
                print(f"{symbol} {chunk[0]} to {chunk[-1]}: {len(bars)} bars", flush=True)
                rows.extend({"Symbol": bar.symbol, "Datetime": bar.start, "Open": bar.open,
                             "High": bar.high, "Low": bar.low, "Close": bar.close, "Volume": bar.volume}
                            for bar in bars)
                time.sleep(0.55)
        if not rows:
            raise ValueError("Longbridge returned no regular-session candles")
        args.output.mkdir(parents=True, exist_ok=True)
        pd.DataFrame(rows).to_parquet(args.output / "bars.parquet", index=False)
        atomic_json(args.output / "lots.json", lots)
    finally:
        client.close()


if __name__ == "__main__":
    main()
