"""US 正盘数据、K 线闭合事件和输入质量审计。"""

from collections import defaultdict
from datetime import timedelta
from itertools import chain
from math import isfinite
from pathlib import Path

# 保留已有导入入口，供本目录的美股和港股脚本共同使用。
from ..market_data import (
    BAR_COLUMNS, DAY, HK, NY, Bar, CorporateAction, Session, buckets, exchange_sessions,
    read_actions, read_bar_frame, xnys_sessions,
)


def read_history(paths, symbols, execution_minutes, start=None, end=None, sessions=None, *, zone=NY):
    import pandas as pd

    frames = []
    for path in map(Path, paths):
        frame = read_bar_frame(path)
        frames.append(frame[list(BAR_COLUMNS)])
    raw = pd.concat(frames, ignore_index=True)
    raw["symbol"] = raw.symbol.str.upper()
    raw["datetime"] = pd.to_datetime(raw.datetime, utc=True, errors="raise")
    chosen = sorted(set(symbols) if symbols else set(raw.symbol))
    raw = raw[raw.symbol.isin(chosen)]
    local_dates = raw.datetime.dt.tz_convert(zone).dt.date
    start = pd.Timestamp(start).date() if start else local_dates.min()
    end = pd.Timestamp(end).date() if end else local_dates.max()
    if pd.isna(start) or pd.isna(end) or start > end:
        raise ValueError("No history in requested selection")
    raw = raw.loc[(local_dates >= start) & (local_dates <= end)]
    sessions = exchange_sessions(start, end, zone) if sessions is None else sessions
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
    for start, end, short in buckets(session, span):
        if short and not accept_shortened:
            continue
        if span == DAY:
            source = [by_start.get(a) for a, _, _ in buckets(session, source_minutes)]
        else:
            step = timedelta(minutes=source_minutes)
            count = (end - start + step - timedelta(microseconds=1)) // step
            source = [by_start.get(start + i * step) for i in range(count)]
        # 缺 K 线的周期不能在重放期间被推断为完整周期。
        if not all(source) or source[-1].end != end:
            continue
        yield Bar(source[0].symbol, start, end, source[0].open, max(b.high for b in source),
                  min(b.low for b in source), source[-1].close, sum(b.volume for b in source), short)


def aggregation_quality(bars, sessions, source_minutes, spans, accept_shortened, *, zone=NY):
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
            by_day[bar.start.astimezone(zone).date()].append(bar)
        for span, (expected, short) in totals.items():
            actual = sum(1 for day, day_bars in by_day.items() for _ in aggregate(
                day_bars, sessions[day], span, source_minutes, accept_shortened,
            ))
            yield {"symbol": symbol, "timeframe": f"{span}m", "expected_bars": expected,
                   "actual_bars": actual, "missing_bars": expected - actual,
                   "scheduled_shortened_bars": short, "accept_shortened": accept_shortened,
                   "data_coverage": actual / expected if expected else 0}


def feed(bars_by_symbol, sessions, source_minutes, spans, accept_shortened, *, zone=NY):
    opens, closes, completed = defaultdict(list), defaultdict(list), defaultdict(list)
    for symbol in sorted(bars_by_symbol):
        by_day = defaultdict(list)
        for bar in bars_by_symbol[symbol]:
            by_day[bar.start.astimezone(zone).date()].append(bar)
            opens[bar.start].append(bar)
            closes[bar.end].append(bar)
        for day, rows in by_day.items():
            for span in sorted(spans, reverse=True):
                for bar in aggregate(rows, sessions[day], span, source_minutes, accept_shortened):
                    completed[bar.end].append((span, bar))
    for stamp in sorted(set(chain(opens, closes, completed))):
        yield stamp, closes.get(stamp, ()), completed.get(stamp, ()), opens.get(stamp, ())
