"""用长桥只读行情导出回放所需的正盘 1m CSV 和交易日历。"""

import argparse
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
from dotenv import load_dotenv

from investing_algorithm_framework import LongbridgeClient, LongbridgeOAuthCredential
from investing_algorithm_framework.infrastructure.data_providers.longbridge import candle_frame
from investing_algorithm_framework.infrastructure.longbridge import (
    _quote_request, sdk, us_calendar, us_session_close, us_trading_dates,
)

if __package__:
    from .backtest import regular_minutes
    from .session_vwap import NY
else:
    from backtest import regular_minutes
    from session_vwap import NY


def export(client, start, end, directory):
    if start > end or end >= datetime.now(NY).date():
        raise ValueError("Use an ordered interval of completed trading days")
    schedule = []
    cursor = start
    while cursor <= end:
        last = min(end, cursor + timedelta(days=30))
        calendar = us_calendar(client, cursor, last)
        for day in sorted(us_trading_dates(calendar)):
            schedule.append((day, us_session_close(calendar, day).strftime("%H:%M")))
        cursor = last + timedelta(days=1)
    sessions = pd.DataFrame(schedule, columns=["Date", "Close"])
    if sessions.empty:
        raise ValueError("No US trading sessions in the date range")
    directory.mkdir(parents=True, exist_ok=True)
    for symbol in ("SPY.US", "QQQ.US"):
        chunks = []
        for day, _ in schedule:
            # 逐日请求避免 1m 条数上限；不复权，与模拟盘订阅使用相同口径。
            candles = _quote_request(client.quote.history_candlesticks_by_date, symbol,
                                     sdk().Period.Min_1, sdk().AdjustType.NoAdjust,
                                     day, day, sdk().TradeSessions.Intraday)
            chunks.append(candle_frame(candles, pandas=True))
        frame = regular_minutes(pd.concat(chunks), sessions)
        frame.to_csv(directory / f"{symbol}-1m.csv", index_label="Datetime")
    sessions.to_csv(directory / "sessions.csv", index=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    load_dotenv(Path(__file__).with_name(".env"), encoding="utf-8-sig")
    client = LongbridgeClient(LongbridgeOAuthCredential(), paper=True, trading_enabled=False,
                              quote_transport="http")
    try:
        export(client, args.start, args.end, args.directory)
    finally:
        client.close()


if __name__ == "__main__":
    main()
