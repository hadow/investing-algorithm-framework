"""US 正盘数据、K 线闭合事件和输入质量审计。"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import chain
from math import isfinite
from pathlib import Path
from zoneinfo import ZoneInfo


NY = ZoneInfo("America/New_York")
DAY = 1440


@dataclass(frozen=True)
class Session:
    date: date
    open: datetime
    close: datetime


@dataclass(frozen=True)
class Bar:
    symbol: str
    start: datetime
    end: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    shortened: bool = False


@dataclass(frozen=True)
class CorporateAction:
    symbol: str
    day: date
    split_ratio: float = 1.0
    cash_dividend: float = 0.0
    cash_in_lieu_price: float | None = None
    pay_date: date | None = None


def read_actions(path):
    import csv

    actions = defaultdict(dict)
    with Path(path).open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            action = CorporateAction(
                row["symbol"].upper(), date.fromisoformat(row["ex_date"]),
                float(row.get("split_ratio") or 1), float(row.get("cash_dividend") or 0),
                float(row["cash_in_lieu_price"]) if row.get("cash_in_lieu_price") else None,
                date.fromisoformat(row["pay_date"]) if row.get("pay_date") else None,
            )
            if not (isfinite(action.split_ratio) and action.split_ratio > 0
                    and isfinite(action.cash_dividend) and action.cash_dividend >= 0):
                raise ValueError(f"Invalid corporate action for {action.symbol} on {action.day}")
            if action.cash_in_lieu_price is not None and (
                not isfinite(action.cash_in_lieu_price) or action.cash_in_lieu_price <= 0
            ):
                raise ValueError("Cash-in-lieu price must be positive")
            if action.pay_date is not None and action.pay_date < action.day:
                raise ValueError("Dividend pay date predates the ex-date")
            if action.symbol in actions[action.day]:
                raise ValueError(f"Repeated corporate action for {action.symbol} on {action.day}")
            actions[action.day][action.symbol] = action
    return dict(actions)


def xnys_sessions(start, end):
    import exchange_calendars as calendars

    calendar = calendars.get_calendar(
        "XNYS", start=start - timedelta(days=7), end=end + timedelta(days=7),
    )
    return {
        stamp.date(): Session(
            stamp.date(), calendar.session_open(stamp).to_pydatetime(),
            calendar.session_close(stamp).to_pydatetime(),
        )
        for stamp in calendar.sessions_in_range(start, end)
    }


def buckets(session, span):
    if span == DAY:
        yield session.open, session.close, False
        return
    step = timedelta(minutes=span)
    start = session.open
    while start < session.close:
        end = min(start + step, session.close)
        yield start, end, end - start < step
        start = end


def read_history(paths, symbols, execution_minutes, start=None, end=None, sessions=None):
    import pandas as pd

    frames = []
    for path in map(Path, paths):
        frame = pd.read_parquet(path) if path.suffix == ".parquet" else pd.read_csv(path)
        if any(name is not None and name.lower() in {"datetime", "symbol"}
               for name in frame.index.names):
            frame = frame.reset_index()
        frame.columns = frame.columns.str.lower()
        required = {"symbol", "datetime", "open", "high", "low", "close", "volume"}
        if required - set(frame):
            raise ValueError(f"{path} missing columns {sorted(required - set(frame))}")
        frames.append(frame[list(sorted(required))])
    raw = pd.concat(frames, ignore_index=True)
    raw["symbol"] = raw.symbol.str.upper()
    raw["datetime"] = pd.to_datetime(raw.datetime, utc=True, errors="raise")
    chosen = sorted(set(symbols) if symbols else set(raw.symbol))
    raw = raw[raw.symbol.isin(chosen)]
    local_dates = raw.datetime.dt.tz_convert(NY).dt.date
    start = pd.Timestamp(start).date() if start else local_dates.min()
    end = pd.Timestamp(end).date() if end else local_dates.max()
    if pd.isna(start) or pd.isna(end) or start > end:
        raise ValueError("No history in requested selection")
    raw = raw.loc[(local_dates >= start) & (local_dates <= end)]
    sessions = xnys_sessions(start, end) if sessions is None else sessions
    expected = {stamp: (finish, short) for day, s in sessions.items() if start <= day <= end
                for stamp, finish, short in buckets(s, execution_minutes)}
    parsed = {}
    quality = []
    for symbol in chosen:
        rows = raw[raw.symbol.eq(symbol)]
        duplicates = int(rows.datetime.duplicated().sum())
        disorder = int(rows.datetime.diff().dt.total_seconds().lt(0).sum())
        seen = {}
        invalid = outside = conflicts = 0
        for row in rows.itertuples(index=False):
            stamp = row.datetime.to_pydatetime()
            bounds = expected.get(stamp)
            if bounds is None:
                outside += 1
                continue
            prices = tuple(float(getattr(row, name)) for name in ("open", "high", "low", "close"))
            opening, high, low, closing = prices
            volume = float(row.volume)
            if not all(isfinite(v) for v in (*prices, volume)) or not (
                0 < low <= min(opening, closing) <= max(opening, closing) <= high and volume >= 0
            ):
                invalid += 1
                continue
            bar = Bar(symbol, stamp, bounds[0], *prices, volume, bounds[1])
            if stamp in seen and seen[stamp] != bar:
                conflicts += 1
                seen[stamp] = None
            elif stamp not in seen:
                seen[stamp] = bar
        valid = sorted((bar for bar in seen.values() if bar is not None), key=lambda b: b.start)
        parsed[symbol] = valid
        quality.append({
            "symbol": symbol, "timeframe": f"{execution_minutes}m", "start_date": start,
            "end_date": end, "expected_bars": len(expected), "actual_bars": len(valid),
            "missing_bars": len(expected) - len(valid), "duplicate_bars": duplicates,
            "out_of_order_bars": disorder, "off_grid_bars": outside, "invalid_bars": invalid,
            "conflicting_duplicates": conflicts, "data_coverage": len(valid) / len(expected) if expected else 0,
        })
    if not any(parsed.values()):
        raise ValueError("No valid regular-hours bars")
    return parsed, sessions, quality


def aggregate(bars, session, span, source_minutes, accept_shortened=False):
    by_start = {b.start: b for b in bars}
    step = timedelta(minutes=source_minutes)
    for start, end, short in buckets(session, span):
        if short and not accept_shortened:
            continue
        count = (end - start + step - timedelta(microseconds=1)) // step
        source = [by_start.get(start + i * step) for i in range(count)]
        # 缺 K 线的周期不能在重放期间被推断为完整周期。
        if not all(source) or source[-1].end != end:
            continue
        yield Bar(source[0].symbol, start, end, source[0].open, max(b.high for b in source),
                  min(b.low for b in source), source[-1].close, sum(b.volume for b in source), short)


def aggregation_quality(bars, sessions, source_minutes, spans, accept_shortened):
    totals = {}
    for span in spans:
        expected = short = 0
        for session in sessions.values():
            for _, _, shortened in buckets(session, span):
                short += int(shortened)
                expected += int(accept_shortened or not shortened)
        totals[span] = expected, short
    for symbol, rows in sorted(bars.items()):
        by_day = defaultdict(list)
        for bar in rows:
            by_day[bar.start.astimezone(NY).date()].append(bar)
        for span, (expected, short) in totals.items():
            actual = sum(1 for day, day_bars in by_day.items() for _ in aggregate(
                day_bars, sessions[day], span, source_minutes, accept_shortened,
            ))
            yield {"symbol": symbol, "timeframe": f"{span}m", "expected_bars": expected,
                   "actual_bars": actual, "missing_bars": expected - actual,
                   "scheduled_shortened_bars": short, "accept_shortened": accept_shortened,
                   "data_coverage": actual / expected if expected else 0}


def feed(bars_by_symbol, sessions, source_minutes, spans, accept_shortened):
    opens, closes, completed = defaultdict(list), defaultdict(list), defaultdict(list)
    for symbol in sorted(bars_by_symbol):
        by_day = defaultdict(list)
        for bar in bars_by_symbol[symbol]:
            by_day[bar.start.astimezone(NY).date()].append(bar)
            opens[bar.start].append(bar)
            closes[bar.end].append(bar)
        for day, rows in by_day.items():
            for span in sorted(spans, reverse=True):
                for bar in aggregate(rows, sessions[day], span, source_minutes, accept_shortened):
                    completed[bar.end].append((span, bar))
    for stamp in sorted(set(chain(opens, closes, completed))):
        yield stamp, closes.get(stamp, ()), completed.get(stamp, ()), opens.get(stamp, ())
