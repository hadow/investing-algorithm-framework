# SPDX-License-Identifier: GPL-3.0-or-later
"""美股 1 小时及 4 小时行情入口，选股和模拟账户共用收盘时钟。"""

from datetime import timedelta

import pandas as pd

from investing_algorithm_framework.infrastructure.data_providers.longbridge import candle_frame
from investing_algorithm_framework.infrastructure.longbridge import (
    NEW_YORK, latest_completed_us_bar, us_calendar, us_session_close, us_trading_dates,
)
from investing_algorithm_framework.infrastructure.longbridge.selection import SelectionSource

from .engine import evaluate


BASE = "1h"
HIGHER = "4h"
HISTORY = {BASE: 600, HIGHER: 450}
MIN_BASE = 250
MIN_HIGHER = 250


def trading_day(client, now, *, after_close=False):
    """运行中的盘后仍管理当日池，盘后扫描则可为下个交易日准备股票池。"""
    today = now.astimezone(NEW_YORK).date()
    calendar = us_calendar(client, today, today + timedelta(days=14))
    for day in sorted(us_trading_dates(calendar)):
        if day > today or not after_close or now < us_session_close(calendar, day):
            return day
    raise ValueError("No upcoming US trading session")


class MarketHistory:
    def __init__(self, client, cache_dir):
        self.client = client
        self.source = SelectionSource(client, cache_dir)
        self._seed = {}
        self._closes = {}
        self._loaded_through = {}

    def history(self, symbol, period, now):
        return candle_frame(self.source.signal_candlesticks(symbol, period, now, HISTORY[period]),
                            pandas=True)

    def warm(self, symbol, period, frame, now):
        """订阅初始快照可能只有几十根。首轮用已收盘历史预热，推送优先。"""
        if frame.empty:
            return frame
        key = symbol, period
        seed = self._seed.get(key)
        minimum = MIN_BASE if period == BASE else MIN_HIGHER
        # 停机重连后，旧 seed 与新推送如果完全断开，重新补当前窗口。
        size = HISTORY[period]
        if len(frame) >= size:
            self._seed.pop(key, None)
            return frame.iloc[-size:]
        if seed is None or seed.empty or seed.index[-1] < frame.index[0]:
            seed = self.history(symbol, period, now)
            if len(seed) >= minimum:
                self._seed[key] = seed
        merged = pd.concat([seed.loc[:frame.index[-1]], frame])
        merged = merged[~merged.index.duplicated(keep="last")].sort_index().iloc[-size:]
        # 补入当前订阅窗口，下一次断点判断以合并后的时间水位为准。
        if len(merged) >= minimum:
            self._seed[key] = merged
        return merged

    def sessions(self, first, last):
        """长桥单次交易日历只能覆盖一个月。缓存每月已确认的日程和半日市。"""
        start = first.replace(day=1)
        while start <= last:
            boundary = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
            covered = min(boundary - timedelta(days=1), last)
            if self._loaded_through.get(start, start - timedelta(days=1)) < covered:
                calendar = us_calendar(self.client, start, covered)
                for day in us_trading_dates(calendar):
                    self._closes[day] = pd.Timestamp(us_session_close(calendar, day))
                self._loaded_through[start] = covered
            start = boundary
        return {day for day in self._closes if first <= day <= last}

    def ends(self, index, period):
        if not len(index):
            return pd.DatetimeIndex([], tz="UTC")
        local = index.tz_convert(NEW_YORK)
        days = local.date
        self.sessions(min(days), max(days))
        hours = pd.Timedelta(hours=1 if period == BASE else 4)
        try:
            return pd.DatetimeIndex([
                min(stamp + hours, self._closes[day])
                for stamp, day in zip(local, days)
            ]).tz_convert("UTC")
        except KeyError as exc:
            raise ValueError(f"Candle timestamp outside the US exchange calendar: {exc}") from exc

    def evaluate(self, bars, higher, settings):
        if len(bars) < MIN_BASE or (settings.use_htf and len(higher) < MIN_HIGHER):
            raise ValueError("Insufficient 1h/4h history to warm ASM Pro")
        if settings.use_htf:
            expected = latest_completed_us_bar(self.client, HIGHER, bars.index[-1].to_pydatetime())
            if expected not in higher.index:
                raise ValueError("Latest confirmed 4h candle is missing")
            return evaluate(bars, higher, higher_ends=self.ends(higher.index, HIGHER), settings=settings)
        return evaluate(bars, settings=settings)

    def retain(self, symbols):
        for key in tuple(self._seed):
            if key[0] not in symbols:
                del self._seed[key]
