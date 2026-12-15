"""Yahoo Finance candles for Longbridge history fallbacks."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from math import ceil, isfinite
import re
from zoneinfo import ZoneInfo

from investing_algorithm_framework.infrastructure.data_providers.yahoo import _ensure_yfinance


class YahooHistoryError(RuntimeError):
    """Yahoo could not provide a usable candle series."""


@dataclass(frozen=True)
class YahooCandle:
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    turnover: float
    reference_close: float


def history_quota_exhausted(exc):
    return str(getattr(exc, "code", "")) == "301607"


def yahoo_symbol(symbol):
    security, _, currency = symbol.upper().partition("/")
    code, _, market = security.rpartition(".")
    if market == "HK" and re.fullmatch(r"[0-9]{1,5}", code) and currency in {"", "HKD"}:
        return f"{int(code):04d}.HK"
    if market == "US" and re.fullmatch(r"[A-Z0-9]+(?:[.-][A-Z0-9]+)*", code) and currency in {"", "USD"}:
        return code.replace(".", "-")
    raise ValueError(f"Unsupported Longbridge symbol for Yahoo Finance: {symbol}")


def yahoo_candles(symbol, start, end, interval, *, adjusted=False):
    """Read inclusive exchange-local dates and estimate turnover from close and volume."""
    ticker_code = yahoo_symbol(symbol)
    hong_kong = ticker_code.endswith(".HK")
    zone = ZoneInfo("Asia/Hong_Kong" if hong_kong else "America/New_York")
    currency = "HKD" if hong_kong else "USD"
    try:
        ticker = _ensure_yfinance().Ticker(ticker_code)
        frame = ticker.history(
            start=start.isoformat(), end=(end + timedelta(days=1)).isoformat(),
            interval=interval, prepost=False, actions=False, auto_adjust=False,
            raise_errors=True, timeout=10,
        )
        if frame.empty:
            raise ValueError("empty history")
        if ticker.history_metadata.get("currency") != currency:
            raise ValueError(f"expected {currency} history")
    except Exception as exc:
        raise YahooHistoryError(f"{ticker_code} {interval}: {exc}") from exc

    columns = ["Open", "High", "Low", "Close", "Volume"]
    if adjusted:
        columns.append("Adj Close")
    if not set(columns).issubset(frame.columns):
        raise YahooHistoryError(f"{ticker_code} {interval}: incomplete OHLCV columns")
    result = []
    ratios = []
    for index, *values in frame[columns].itertuples(name=None):
        timestamp = index.to_pydatetime()
        timestamp = timestamp.astimezone(zone) if timestamp.tzinfo else timestamp.replace(tzinfo=zone)
        if not start <= timestamp.date() <= end:
            continue
        o, high, low, close, volume = map(float, values[:5])
        if not all(isfinite(x) for x in (o, high, low, close, volume)) or not (
            0 < low <= min(o, close) <= max(o, close) <= high and volume >= 0
        ):
            continue
        result.append(YahooCandle(timestamp, o, high, low, close, volume, close * volume, close))
        if adjusted:
            ratios.append(float(values[5]) / close)
    if adjusted and result:
        # Apply dividend adjustment while keeping the requested last bar on its raw price basis.
        anchor = ratios[-1]
        if not isfinite(anchor) or anchor <= 0:
            raise YahooHistoryError(f"{ticker_code} {interval}: invalid final adjustment")
        adjusted_rows = []
        for bar, ratio in zip(result, ratios):
            scale = ratio / anchor
            if isfinite(scale) and scale > 0:
                adjusted_rows.append(YahooCandle(
                    bar.timestamp, bar.open * scale, bar.high * scale, bar.low * scale,
                    bar.close * scale, bar.volume, bar.turnover, bar.reference_close,
                ))
        result = adjusted_rows
    if not result:
        raise YahooHistoryError(f"{ticker_code} {interval}: no valid OHLCV in the requested window")
    return result


def yahoo_us_intraday(client, symbol, timeframe, now, count):
    """Return completed US regular-session bars, aligned to the 09:30 grid."""
    from . import NEW_YORK, _intraday_duration, us_calendar, us_session_close, us_trading_dates

    duration = _intraday_duration(timeframe)
    span = int(duration.total_seconds() // 60)
    limit = 6 if span == 1 else 59 if span < 60 else 729
    bars_per_day = ceil(390 / span)
    days = min(limit, max(10, ceil(count * 1.8 / bars_per_day) + 14))
    end = now.astimezone(NEW_YORK).date()
    provider_day = datetime.now(NEW_YORK).date()
    begin = max(end - timedelta(days=days), provider_day - timedelta(days=limit))
    if begin > end:
        raise YahooHistoryError(f"{symbol} {timeframe}: Yahoo intraday history is outside its retention window")
    interval = "1h" if span >= 60 else timeframe
    if interval == "30m":
        interval = "15m"
    raw = {bar.timestamp: bar for bar in yahoo_candles(symbol, begin, end, interval)}
    base = timedelta(minutes=60 if interval == "1h" else int(interval[:-1]))
    output = []
    while begin <= end:
        upper = min(end, begin + timedelta(days=27))
        calendar = us_calendar(client, begin, upper)
        for day in sorted(us_trading_dates(calendar)):
            close = us_session_close(calendar, day)
            start = close.replace(hour=9, minute=30)
            while start < close:
                end_bar = min(start + duration, close)
                if end_bar > now:
                    break
                stamps = (start + i * base for i in range(ceil((end_bar - start) / base)))
                parts = [raw.get(stamp) for stamp in stamps]
                # Yahoo's hourly feed can omit the closing half hour on early-close days.
                if (span == 60 and parts == [None] and day in calendar.half_trading_days
                        and end_bar - start == timedelta(minutes=30)
                        and day >= provider_day - timedelta(days=59)):
                    try:
                        tail = {bar.timestamp: bar for bar in yahoo_candles(symbol, day, day, "15m")}
                    except YahooHistoryError:
                        pass
                    else:
                        parts = [tail.get(start), tail.get(start + timedelta(minutes=15))]
                if all(parts):
                    output.append(YahooCandle(
                        start, parts[0].open, max(b.high for b in parts), min(b.low for b in parts),
                        parts[-1].close, sum(b.volume for b in parts),
                        sum(b.turnover for b in parts), parts[-1].reference_close,
                    ))
                start += duration
        begin = upper + timedelta(days=1)
    return output[-count:]
