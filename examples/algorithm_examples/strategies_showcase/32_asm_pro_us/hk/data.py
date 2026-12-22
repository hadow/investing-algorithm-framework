"""长桥港股只读行情。日历、订阅、快照与美股分开，确认推送仍走 ASM 批次时钟。"""

from collections import defaultdict
from datetime import timedelta
from hashlib import sha256
from importlib import import_module
import json
import re

from investing_algorithm_framework.infrastructure.longbridge import _quote_request, sdk
from investing_algorithm_framework.infrastructure.longbridge.history_fallback import history_quota_exhausted
from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ...market_data import HK, buckets
from ..broker.data import PaperClient
from ..broker.signals import Signals, prewarm
from ..strategy.enhanced import Enhanced
from ..market import Bar, CacheKey, History, MINUTE, _observation
from ..data.quotes import Quotes, QuoteError, now_utc
from .market import security, tick
from .pool import select


# 复用港股模拟通道、币种和整手校验。数字开头的示例包只能通过包名导入。
broker = import_module("...31_supertrend_rsi_adaptive.hk_broker", __package__)


class HKClient(PaperClient):
    def subscribe(self, symbols, session):
        self._ensure_callbacks()
        api = sdk()
        for symbol in symbols:
            # 快照只接纳请求发出之前就已结束的分钟，避免跨收盘请求误用形成中的价格。
            cutoff = now_utc()
            rows = _quote_request(self.quote.subscribe_candlesticks, security(symbol),
                                  api.Period.Min_1, api.TradeSessions.Intraday)
            self._candle_subscriptions.add((symbol, "1m"))
            with self.receive_lock:
                received = now_utc()
                for row in rows:
                    start = broker.utc(row.timestamp)
                    if session.trading_at(start) and start + MINUTE <= cutoff:
                        self.received.append(_observation(row, symbol, start, received, False,
                                                          source="cache_backfill"))

    def get_candlesticks(self, symbol, time_frame, count):
        if time_frame != "1m":
            raise ValueError("港股只订阅执行分钟")
        return self.quote.realtime_candlesticks(security(symbol), sdk().Period.Min_1, count)

    def get_quote(self, symbol):
        rows = _quote_request(self.quote.quote, [security(symbol)])
        if len(rows) != 1 or rows[0].symbol != symbol:
            raise QuoteError("quote_mismatch")
        return rows[0]


def metadata(client, config, session):
    if client.paper is not True or client.trading_enabled is not False:
        raise ValueError("预检只允许关闭写入的模拟连接")
    day = session.date
    remote = _quote_request(client.quote.trading_days, sdk().Market.HK, day, day + timedelta(days=1))
    if (day not in remote.trading_days or
            (session.break_start is None) != (day in remote.half_trading_days)):
        raise ValueError("长桥与 XHKG 交易日或半日市不一致")
    codes = config.universe.symbols + [config.universe.benchmark]
    lots = {}
    for i in range(0, len(codes), 50):
        chunk = codes[i:i + 50]
        rows = _quote_request(client.quote.static_info, chunk)
        for row in rows:
            if (row.symbol not in chunk or row.symbol in lots or row.currency != "HKD"
                    or row.exchange != "SEHK" or row.lot_size <= 0 or int(row.lot_size) != row.lot_size
                    or (row.symbol != config.universe.benchmark
                        and row.board != sdk().SecurityBoard.HKEquity)):
                raise ValueError("港股板块、币种、交易所或每手股数不符")
            lots[row.symbol] = int(row.lot_size)
    if set(lots) != set(codes):
        raise ValueError("未能核对港股静态资料 " + ", ".join(sorted(set(codes) - set(lots))))
    return lots


def digest(data):
    return sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


def history_chunk(quotes, symbol, first, last, *, span=15):
    """只在月度历史额度错误时切源，绝不用小时线拆造港股的 14:30 边界。"""
    api = sdk()
    period = {1: api.Period.Min_1, 15: api.Period.Min_15}[span]

    def request():
        try:
            return _quote_request(quotes.client.quote.history_candlesticks_by_date, symbol,
                                  period, api.AdjustType.NoAdjust, first, last,
                                  api.TradeSessions.Intraday)
        except Exception as exc:
            if history_quota_exhausted(exc) or (getattr(exc, "code", None) is None
                                                and re.search(r"\b301607\b", str(exc))):
                return None
            raise

    rows = quotes._call(request)
    if rows is not None:
        return rows, "longbridge"
    return quotes.yahoo_history(symbol, first, last, f"{span}m"), "yfinance"


def prepare(client, config, sessions, folder):
    session = list(sessions.values())[-1]
    lots = metadata(client, config, session)
    path = folder / "warmup.json"
    if (folder / "asm-account.json").exists() or (folder / "feed").exists():
        raise ValueError("已有港股运行记录，禁止覆盖当日快照")
    previous = list(sessions.values())[:-1]
    quotes = Quotes(live=True, client=client)
    history, sources = {}, {}
    for i, symbol in enumerate(lots, 1):
        print(f"[{i}/{len(lots)}] {symbol} 预热 {len(previous)} 个已收盘港股交易日", flush=True)
        raw, sources[symbol], turnover = [], [], {}
        for j in range(0, len(previous), 30):
            days = previous[j:j + 30]
            rows, source = history_chunk(quotes, symbol, days[0].date, days[-1].date)
            sources[symbol].append([str(days[0].date), str(days[-1].date), source])
            for item in rows:
                start = broker.utc(item.timestamp)
                value = getattr(item, "turnover", None) if source == "longbridge" else None
                amount = float(value) if value is not None else None
                if turnover.setdefault(start, amount) != amount:
                    raise ValueError("港股历史成交额冲突")
            raw.extend(rows)
        bars = broker.candles_to_bars(raw, symbol, sessions, 15, previous[-1].close)
        history[symbol] = [[int(b.start.timestamp()), b.open, b.high, b.low, b.close, b.volume,
                            turnover[b.start]]
                           for b in bars]
    provider = "mixed" if quotes.yahoo_sources else "longbridge"
    data = dict(day=str(session.date), config=config.config_hash(), lots=lots, history=history,
                source=provider, sources=sources, adjustment="raw", cutoff=previous[-1].close.isoformat())
    signals = build(config, sessions, data)
    atomic_json(path, dict(data=data, digest=digest(data)))
    return signals


def warmed_engine(config, sessions, previous, history):
    symbols = {*config.universe.symbols, config.universe.benchmark}
    if set(history) != symbols:
        raise ValueError("港股预热名单与配置不符")
    keys = tuple(CacheKey(s, "raw", HK.key, "XHKG.regular", "start", "15m") for s in sorted(symbols))
    engine = Enhanced(config, History(sessions, keys, [], {}, {}))
    for s in config.universe.symbols:
        engine.inputs[s].tick_size = lambda bar: tick(bar.close, bar.start.astimezone(HK).date())
    expected = {int(start.timestamp()): (start, end)
                for day in previous for start, end, _ in buckets(day, 15)}
    bars = defaultdict(dict)
    for s, rows in history.items():
        for stamp, o, h, low, c, volume, amount in rows:
            if stamp not in expected or s in bars[expected[stamp][0]]:
                raise ValueError("重复或越界的港股预热行情")
            start, end = expected[stamp]
            bars[start][s] = Bar(s, start, end, o, h, low, c, volume, available_at=end, turnover=amount)
    prewarm(engine, previous, bars)
    return engine


def build(config, sessions, data, managed=()):
    previous = list(sessions.values())[:-1]
    session = list(sessions.values())[-1]
    symbols = {*config.universe.symbols, config.universe.benchmark}
    if (data["day"] != str(session.date) or data["config"] != config.config_hash()
            or data["cutoff"] != previous[-1].close.isoformat() or data["source"] not in ("longbridge", "mixed")
            or data["adjustment"] != "raw" or set(data["lots"]) != symbols
            or not set(managed) <= set(config.universe.symbols)):
        raise ValueError("港股快照与当前配置、持仓或日期不符")
    engine = warmed_engine(config, sessions, previous, data["history"])
    pool = select(config, session.date, previous, engine.stream, data["lots"])
    signals = Signals(engine, pool, session, managed=managed)
    if any(c[240] < 200 for c in signals.coverage().values()):
        raise ValueError("港股预热不足 200 根高周期线")
    return signals


def verify_data(client, config, sessions, folder):
    wrapped = json.loads((folder / "warmup.json").read_text(encoding="utf-8"))
    data = wrapped["data"]
    if (wrapped["digest"] != digest(data)
            or metadata(client, config, list(sessions.values())[-1]) != data["lots"]):
        raise ValueError("港股快照或每手股数已变化")
    return data
