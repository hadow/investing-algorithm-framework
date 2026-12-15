"""示例共用的交易日历、时段分桶、公司行动与本地行情文件接口。"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from math import isfinite
from pathlib import Path
from zoneinfo import ZoneInfo


NY = ZoneInfo("America/New_York")
HK = ZoneInfo("Asia/Hong_Kong")
DAY = 1440
BAR_COLUMNS = ("close", "datetime", "high", "low", "open", "symbol", "volume")


@dataclass(frozen=True)
class Session:
    date: date
    open: datetime
    close: datetime
    break_start: datetime | None = None
    break_end: datetime | None = None

    def segments(self):
        if self.break_start is None:
            return ((self.open, self.close),)
        return ((self.open, self.break_start), (self.break_end, self.close))

    def trading_at(self, stamp):
        return any(start <= stamp < end for start, end in self.segments())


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
    return exchange_sessions(start, end, NY)


def exchange_sessions(start, end, zone):
    import exchange_calendars as calendars

    calendar = calendars.get_calendar(
        {NY: "XNYS", HK: "XHKG"}[zone], start=start - timedelta(days=7), end=end + timedelta(days=7),
    )
    sessions = {}
    for stamp in calendar.sessions_in_range(start, end):
        has_break = calendar.session_has_break(stamp)
        day = stamp.date()
        sessions[day] = Session(
            day, calendar.session_open(stamp).to_pydatetime(), calendar.session_close(stamp).to_pydatetime(),
            calendar.session_break_start(stamp).to_pydatetime() if has_break else None,
            calendar.session_break_end(stamp).to_pydatetime() if has_break else None,
        )
    return sessions


def buckets(session, span):
    if span == DAY:
        yield session.open, session.close, False
        return
    step = timedelta(minutes=span)
    for start, close in session.segments():
        while start < close:
            end = min(start + step, close)
            yield start, end, end - start < step
            start = end


def read_bar_frame(path):
    """仅统一文件格式、索引和列名，保留原始时间戳及可选的可见时间等字段。"""
    import pandas as pd

    path = Path(path)
    frame = pd.read_parquet(path) if path.suffix == ".parquet" else pd.read_csv(path)
    if any(name is not None and name.lower() in {"datetime", "symbol"}
           for name in frame.index.names):
        frame = frame.reset_index()
    frame.columns = frame.columns.str.lower()
    missing = set(BAR_COLUMNS) - set(frame)
    if missing:
        raise ValueError(f"{path} missing columns {sorted(missing)}")
    return frame
