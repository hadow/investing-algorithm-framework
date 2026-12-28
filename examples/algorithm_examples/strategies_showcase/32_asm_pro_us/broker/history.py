"""长桥模拟盘历史分片。处理缓存、301607 补数和小时预热区间。"""

from datetime import timedelta
from functools import lru_cache
import json

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ...market_data import buckets
from ..market import NY, xnys_sessions
from ..data.quotes import QuoteError, now_utc, security


# 只允许明确的单标的历史缺失降级。鉴权、网络、限流和未分类异常必须上抛。
MISSING_HISTORY = {"empty_history", "historical_unavailable", "yfinance_unavailable"}


def _rows(candles, *, yahoo=False):
    # Yahoo 的成交额是收盘价乘成交量，留空交给选股器估算并累计 estimated_days。
    return [[int(c.timestamp.timestamp()), float(c.open), float(c.high), float(c.low),
             float(c.close), float(c.volume),
             None if yahoo or c.turnover is None else float(c.turnover)] for c in candles]


@lru_cache(maxsize=16)
def hour_slots(first, last):
    # 同批标的共享日历。按实际开收盘时间计算，半日市也保留最后的短段。
    return {int(t.timestamp()): session.date for session in xnys_sessions(first, last).values()
            for t, _, _ in buckets(session, 60)}


def _hourly_history(quotes, symbol, first, last):
    expected = hour_slots(first, last)
    rows = _rows(quotes.yahoo_history(symbol, first, last, "1h"), yahoo=True)
    missing = expected.keys() - {row[0] for row in rows}
    if missing:
        # 一次缩短区间补拉，只取原来缺的小时。仍未返回时保留真实缺口。
        days = {expected[t] for t in missing}
        try:
            extra = quotes.yahoo_history(symbol, min(days), max(days), "1h")
        except QuoteError as exc:
            if str(exc) != "yfinance_unavailable":
                raise
        else:
            rows.extend(row for row in _rows(extra, yahoo=True) if row[0] in missing)
    return [r for r in rows if r[0] in expected]


def _fallback(quotes, symbol, period, first, last):
    interval = {"Day": "1d", "Min_15": "15m", "Min_1": "1m"}[period]
    result = dict(source="yfinance", reason=301607, interval=interval, rows=[])
    # 15 分钟历史约限最近 60 个自然日。更早的小时线单独存放，只供高周期预热。
    recent = now_utc().astimezone(NY).date() - timedelta(days=59)
    if period == "Min_15" and first < recent:
        until = min(last, recent - timedelta(days=1))
        hourly = _hourly_history(quotes, symbol, first, until)
        result.update(hourly=hourly, hourly_through=until.isoformat())
        first = recent
    if first <= last:
        candles = quotes.yahoo_history(symbol, first, last, interval)
        result["rows"] = _rows(candles, yahoo=True)
    return result


def cache_rows(quotes, folder, symbol, period, first, last, *, progress=None):
    path = folder / period / f"{security(symbol)}-{first}-{last}.json"
    if path.exists():
        cached = json.loads(path.read_text(encoding="utf-8"))
        source = "cache"
    else:
        if progress:
            progress.request(symbol, period, first, last)
        candles = quotes.broker_history(symbol, period, first, last)
        if candles is None:
            if progress:
                progress.request(symbol, period, first, last, fallback=True)
            cached = _fallback(quotes, symbol, period, first, last)
            source = "yfinance"
        elif candles:
            cached = _rows(candles)
            source = "longbridge"
        else:
            raise QuoteError("empty_history")
        atomic_json(path, cached)
    if progress:
        progress.counts[source] += 1
    if isinstance(cached, list):
        if not cached:
            raise QuoteError("empty_history")
        return cached
    # 旧区间允许只有小时线，不能因 15 分钟数组为空而误删有效的高周期预热。
    if not cached["rows"] and not cached.get("hourly"):
        raise QuoteError("empty_history")
    if quotes is not None:
        if cached["rows"]:
            quotes.yahoo_sources.add((symbol, cached["interval"]))
        if cached.get("hourly"):
            quotes.yahoo_sources.add((symbol, "1h"))
    return cached["rows"]
