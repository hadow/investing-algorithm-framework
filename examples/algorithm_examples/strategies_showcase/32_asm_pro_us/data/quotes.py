"""长桥只读行情边界。只在明确选择行情源并缺数据时才构建连接。"""

from datetime import datetime, timezone
import os
import re
import socket
import time

from investing_algorithm_framework import (
    LongbridgeClient, LongbridgeOAuthCredential, LongbridgeOHLCVDataProvider,
)
from investing_algorithm_framework.infrastructure.longbridge import (
    _quote_rate_limited, _quote_request, sdk, us_calendar, us_session_close, us_symbol,
)
from investing_algorithm_framework.infrastructure.longbridge.history_fallback import (
    YahooHistoryError, history_quota_exhausted, yahoo_candles,
)

from ..market import MINUTE, NY, _observation, _symbol, _utc


def now_utc():
    return datetime.now(timezone.utc)


def security(value):
    symbol = _symbol(value)
    try:
        if us_symbol(symbol) == symbol and symbol[0].isalnum():
            return symbol
    except Exception:
        pass
    raise ValueError("只接受带 .US 后缀的美股代码")


class QuoteError(Exception):
    """仅跨边界传递固定错误类别，禁止将 SDK 原文、授权链接或令牌写进报告。"""


def category(exc):
    code = str(getattr(exc, "code", ""))
    message = str(exc).lower()
    if isinstance(exc, socket.gaierror) or any(k in message for k in (
        "dns", "getaddrinfo", "name resolution", "failed to lookup", "no such host",
    )):
        return "dns"
    if history_quota_exhausted(exc) or "quota" in message or "301607" in message:
        return "quota"
    if _quote_rate_limited(exc) or code in ("429", "301606") or "http 429" in message:
        return "rate_limit"
    if isinstance(exc, OSError) or any(k in message for k in (
        "network", "connect", "timed out", "timeout", "proxy", "10013", "firewall",
    )):
        return "network"
    if code == "401" or any(k in message for k in (
        "oauth", "token", "credential", "unauthorized", "client_id", "http 401",
    )):
        return "credentials"
    if code == "403" or any(k in message for k in (
        "permission", "not entitled", "http 403", "行情权限", "无权限",
    )):
        return "quote_permission"
    if code in ("301603", "301604"):
        return "historical_unavailable"
    if code in ("500", "502", "503", "504", "301602"):
        return "service_unavailable"
    return "provider_error"


class QuoteClient(LongbridgeClient):
    @property
    def trade(self):
        raise AssertionError("行情入口禁止创建交易上下文")


def require_cache(_url):
    raise QuoteError("credentials")


def client_options(env):
    """仅将指定文件中的授权标识和推送模式传给当前客户端，不改进程环境。"""
    client_id = None
    settings = {}
    if env is not None:
        from dotenv import dotenv_values

        if not env.is_file():
            raise QuoteError("credentials")
        try:
            settings = dotenv_values(env, encoding="utf-8-sig", interpolate=False)
            client_id = settings.get("LONGBRIDGE_OAUTH_CLIENT_ID")
        except (OSError, UnicodeError):
            raise QuoteError("credentials") from None
        if not client_id:
            raise QuoteError("credentials")
    key = "LONGBRIDGE_PUSH_CANDLESTICK_MODE"
    mode = (settings.get(key, os.getenv(key, "realtime")) or "").strip().lower()
    if mode not in ("realtime", "confirmed"):
        raise QuoteError("invalid_push_candlestick_mode")
    return dict(credential=LongbridgeOAuthCredential(client_id), push_candlestick_mode=mode)


class Quotes:
    def __init__(self, *, live=False, env=None, client=None, sleep=time.sleep):
        self.live = live
        self.env = env
        self._client = client
        self.sleep = sleep
        self.next_request = 0
        self.checked = set()
        self.blocked = None
        self.providers = {}
        self.quota_symbols = set()
        self.yahoo_sources = set()

    @property
    def client(self):
        if self._client is None:
            self._client = QuoteClient(
                **client_options(self.env), trading_enabled=False, paper=True,
                quote_transport="ws" if self.live else "http", on_open_url=require_cache,
                yahoo_warmup=False,
            )
        return self._client

    def _call(self, operation, *, pace=True):
        if self.blocked:
            raise QuoteError(self.blocked)
        for attempt in range(3):
            if pace:
                delay = self.next_request - time.monotonic()
                if delay > 0:
                    self.sleep(delay)
                self.next_request = time.monotonic() + 0.55
            try:
                return operation()
            except AssertionError:
                raise
            except QuoteError as exc:
                self.blocked = str(exc)
                raise
            except Exception as exc:
                error = category(exc)
            # SDK 行情请求已有 429 的有界退避，外层只重试瞬态故障。
            if attempt < 2 and error in ("network", "service_unavailable"):
                self.sleep(2 ** attempt)
                continue
            if error in ("quota", "credentials", "dns", "rate_limit", "network"):
                self.blocked = error
            raise QuoteError(error)

    def check(self, session):
        day = session.date
        if day not in self.checked:
            calendar = self._call(lambda: us_calendar(self.client, day, day))
            if us_session_close(calendar, day) != session.close:
                raise QuoteError("calendar_mismatch")
            self.checked.add(day)

    def broker_history(self, symbol, period, first, last):
        """仅历史 K 线的 301607 允许改用备用源。月内已经查询过的其他股票仍可用长桥。"""
        symbol = security(symbol)
        today = now_utc().astimezone(NY).date()
        key = today.year, today.month, symbol
        if key in self.quota_symbols:
            return None

        def request():
            api = sdk()
            try:
                return _quote_request(
                    self.client.quote.history_candlesticks_by_date, symbol, getattr(api.Period, period),
                    api.AdjustType.NoAdjust, first, last, api.TradeSessions.Intraday,
                ) or []
            except Exception as exc:
                # 部分 SDK 包装异常只在消息中保留业务码。显式错误码优先。
                if history_quota_exhausted(exc) or (
                    getattr(exc, "code", None) is None and re.search(r"\b301607\b", str(exc))
                ):
                    self.quota_symbols.add(key)
                    return None
                raise

        return self._call(request)

    def yahoo_history(self, symbol, first, last, interval):
        """复用框架的美元、正盘、OHLCV 检查。仅供已触发额度错误的历史请求。"""
        def request():
            try:
                return yahoo_candles(symbol, first, last, interval, adjusted=False)
            except (YahooHistoryError, ValueError, TypeError, OverflowError):
                # Yahoo 失败只影响本次补数，不锁住其他股票的长桥客户端。
                return None

        candles = self._call(request)
        if not candles:
            raise QuoteError("yfinance_unavailable")
        self.yahoo_sources.add((symbol, interval))
        return candles

    def history(self, symbol, session):
        self.check(session)
        day = session.date
        candles = self.broker_history(symbol, "Min_1", day, day)
        yahoo = candles is None
        if yahoo:
            candles = self.yahoo_history(symbol, day, day, "1m")

        # 先保留原始重复记录，由对账处理。SDK 时间转换沿用 IAF candle_frame 约定。
        for candle in candles:
            stamp = candle.timestamp.astimezone(timezone.utc)
            yield _observation(candle, symbol, stamp, stamp + MINUTE, False, assumed_at_close=True,
                               assumed_raw=yahoo, source="yfinance" if yahoo else "longbridge")

    def retain(self, symbols):
        self._call(lambda: self.client.retain_subscriptions(symbols), pace=False)

    def latest(self, symbol):
        def read():
            item = self.client.get_quote(symbol)
            if item.trade_status != sdk().TradeStatus.Normal:
                return None
            return item.timestamp.astimezone(timezone.utc), float(item.last_done)

        result = self._call(read, pace=False)
        # 单个标的暂停交易不应阻塞其他持仓的行情。
        if result is None:
            raise QuoteError("not_trading")
        return result

    def current(self, symbol):
        def read():
            if symbol not in self.providers:
                self.providers[symbol] = LongbridgeOHLCVDataProvider(
                    self.client, symbol=symbol, time_frame="1m", window_size=390,
                    pandas=True, include_incomplete=False,
                )
            return self.providers[symbol].get_data()

        return self._call(read, pace=symbol not in self.providers)

    def close(self):
        if self._client is not None:
            try:
                self._client.close()
                self._client = None
                self.providers.clear()
                self.checked.clear()
            except AssertionError:
                raise
            except Exception as exc:
                raise QuoteError(category(exc)) from None


def poll(quotes, session, monitor, clock, seen, errors):
    """观察和影子运行共用实际接收时钟。断线补齐的旧分钟只能预热。"""
    try:
        quotes.check(session)
        quotes.retain(monitor)
    except QuoteError as exc:
        errors["calendar_or_subscription"] = str(exc)
        return
    for symbol in monitor:
        try:
            frame = quotes.current(symbol)
        except QuoteError as exc:
            errors[symbol] = str(exc)
            continue
        received = clock()
        frame.columns = frame.columns.str.lower()
        for item in frame.itertuples():
            start = _utc(item.Index, "Datetime")
            if (not session.trading_at(start) or start.second or start.microsecond
                    or start + MINUTE > received):
                continue
            row = _observation(item, symbol, start, received, False)
            old = seen.get((symbol, start))
            if old is None or old.payload() != row.payload():
                yield row
