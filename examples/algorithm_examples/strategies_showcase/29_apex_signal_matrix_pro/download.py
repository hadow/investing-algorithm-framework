# SPDX-License-Identifier: GPL-3.0-or-later
"""导出回测所需的长桥美股正盘 30/60 分钟线、原始日成交额和交易日历。"""

import argparse
from datetime import date, datetime, time as session_time, timedelta
from pathlib import Path
import time

import numpy as np
import pandas as pd
from dotenv import load_dotenv

from investing_algorithm_framework import LongbridgeClient, LongbridgeOAuthCredential
from investing_algorithm_framework.infrastructure.data_providers.longbridge import candle_frame
from investing_algorithm_framework.infrastructure.longbridge import (
    NEW_YORK, _quote_request, sdk, us_calendar, us_session_close, us_trading_dates,
)

from .screener import DIRECTORY, symbols_from_arg


def _repair_bars(client, symbol, bars, closes, api, minutes):
    """遇到不自洽的 OHLC 时，用同一时段完整的 5 分钟行情重建该根。"""
    bad = (bars.High < bars[["Open", "Low", "Close"]].max(axis=1)) | (
        bars.Low > bars[["Open", "Close"]].min(axis=1))
    repairs = []
    for start in bars.index[bad]:
        local = start.tz_convert(NEW_YORK)
        day = local.date()
        end = min(local + pd.Timedelta(minutes=minutes),
                  pd.Timestamp.combine(day, closes[day]).tz_localize(NEW_YORK))
        candles = _quote_request(client.quote.history_candlesticks_by_date, symbol,
                                 api.Period.Min_5, api.AdjustType.NoAdjust,
                                 day, day, api.TradeSessions.Intraday)
        fine = candle_frame(candles, pandas=True)
        expected = pd.date_range(local, end, freq="5min", inclusive="left").tz_convert("UTC")
        if not len(expected) or not expected.isin(fine.index).all():
            raise ValueError(f"{symbol}: incomplete 5-minute confirmation for {start}")
        window = fine.loc[expected]
        prices = window[["Open", "High", "Low", "Close"]]
        if not (np.isfinite(prices).all().all() and (prices > 0).all().all()
                and (window.High >= window.Low).all()
                and np.isfinite(window.Volume).all() and (window.Volume >= 0).all()):
            raise ValueError(f"{symbol}: invalid 5-minute confirmation for {start}")
        original = bars.loc[start, ["Open", "High", "Low", "Close", "Volume"]]
        # 部分集合竞价价格仅出现在 Open 字段。把源 5 分钟线已记录的开收价
        # 也纳入极值，保留可观测价位，同时确保重建后的小时 OHLC 自洽。
        replacement = {
            "Open": window.Open.iloc[0], "High": prices.max().max(), "Low": prices.min().min(),
            "Close": window.Close.iloc[-1], "Volume": window.Volume.sum(),
        }
        bars.loc[start, list(replacement)] = list(replacement.values())
        repairs.append({"Symbol": symbol, "Datetime": start,
                        **{f"original_{field}": value for field, value in original.items()},
                        **{f"reconstructed_{field}": value for field, value in replacement.items()}})
        time.sleep(.35)
    return repairs


def _sessions(client, start, end, archived):
    if archived is not None:
        rows = [(date.fromisoformat(str(row.Date)), session_time.fromisoformat(str(row.Close)))
                for row in archived.itertuples(index=False)]
        dates = [day for day, _ in rows]
        if dates != sorted(set(dates)) or any(stamp not in (session_time(13), session_time(16))
                                              for _, stamp in rows):
            raise ValueError("Archived sessions must be ordered, unique, and use US regular closes")
        return [(day, close.strftime("%H:%M")) for day, close in rows if start <= day <= end]
    sessions = []
    cursor = start
    while cursor <= end:
        last = min(cursor + timedelta(days=29), end)
        calendar = us_calendar(client, cursor, last)
        sessions.extend((day, us_session_close(calendar, day).strftime("%H:%M"))
                        for day in sorted(us_trading_dates(calendar)))
        cursor = last + timedelta(days=1)
    return sessions


def download(client, symbols, start, end, directory, minutes=60, *, archived_sessions=None):
    if not start <= end < datetime.now(NEW_YORK).date():
        raise ValueError("Use an ordered range of completed US sessions")
    directory.mkdir(parents=True, exist_ok=True)
    sessions = _sessions(client, start, end, archived_sessions)
    if not sessions:
        raise ValueError("No US sessions in range")

    api = sdk()
    period = {30: api.Period.Min_30, 60: api.Period.Min_60}[minutes]
    closes = {day: session_time.fromisoformat(close) for day, close in sessions}
    intraday, turnover, repairs = [], [], []
    for symbol in symbols:
        chunks = []
        cursor = start
        while cursor <= end:
            # 90 天的美股正盘 30 分钟线低于每次请求 1000 根的返回上限。
            last = min(cursor + timedelta(days=89), end)
            candles = _quote_request(client.quote.history_candlesticks_by_date, symbol,
                                     period, api.AdjustType.NoAdjust,
                                     cursor, last, api.TradeSessions.Intraday)
            chunks.append(candle_frame(candles, pandas=True))
            cursor = last + timedelta(days=1)
            time.sleep(.35)
        bar_frame = pd.concat(chunks).assign(Symbol=symbol)
        if bar_frame.empty:
            raise ValueError(f"No {minutes}-minute candles for {symbol}")
        repairs.extend(_repair_bars(client, symbol, bar_frame, closes, api, minutes))
        intraday.append(bar_frame.reset_index())
        daily = _quote_request(client.quote.history_candlesticks_by_date, symbol,
                               api.Period.Day, api.AdjustType.NoAdjust,
                               start, end, api.TradeSessions.Intraday)
        turnover.extend((symbol, row.timestamp.astimezone(NEW_YORK).date(), float(row.turnover))
                        for row in daily)
        print(f"{symbol}: {len(bar_frame)} {minutes}-minute bars", flush=True)
        time.sleep(.35)

    filename = "hourly.parquet" if minutes == 60 else "30m.parquet"
    pd.concat(intraday, ignore_index=True).to_parquet(directory / filename, index=False)
    pd.DataFrame(turnover, columns=["Symbol", "Date", "DollarVolume"]).to_csv(
        directory / "daily-turnover.csv", index=False)
    pd.DataFrame(sessions, columns=["Date", "Close"]).to_csv(directory / "sessions.csv", index=False)
    fields = ["Open", "High", "Low", "Close", "Volume"]
    pd.DataFrame(repairs, columns=["Symbol", "Datetime",
                                  *(f"original_{name}" for name in fields),
                                  *(f"reconstructed_{name}" for name in fields)]).to_csv(
        directory / "repairs.csv", index=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbols", nargs="+", required=True)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--minutes", type=int, choices=(30, 60), default=60)
    parser.add_argument("--sessions", type=Path, help="Archived exchange session CSV: Date,Close")
    parser.add_argument("--non-interactive", action="store_true",
                        help="Use cached OAuth only")
    args = parser.parse_args()
    symbols = symbols_from_arg(args.symbols)
    if not symbols:
        parser.error("At least one ticker is required")
    load_dotenv(DIRECTORY / ".env", encoding="utf-8-sig")

    def missing_oauth(_):
        raise RuntimeError("Cached Longbridge quote authorization is unavailable")

    options = {"on_open_url": missing_oauth} if args.non_interactive else {}
    client = LongbridgeClient(LongbridgeOAuthCredential(), trading_enabled=False,
                              quote_transport="http", **options)
    try:
        archive = pd.read_csv(args.sessions) if args.sessions else None
        download(client, symbols, args.start, args.end, args.directory, args.minutes,
                 archived_sessions=archive)
    finally:
        client.close()


if __name__ == "__main__":
    main()
