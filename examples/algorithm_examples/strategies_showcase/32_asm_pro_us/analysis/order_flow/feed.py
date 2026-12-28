"""独享只读行情连接，回调线程只入队。按接收顺序保存原始逐笔和最优一档。"""

from collections import Counter
from contextlib import ExitStack
from datetime import timezone
from queue import Empty, Full, Queue
from threading import Lock
from time import monotonic

from investing_algorithm_framework.infrastructure.longbridge import _quote_request, sdk

from ...data.quotes import Quotes, now_utc


def trade_row(api, trade):
    def name(group, value, names):
        return next((key for key in names if getattr(group, key) == value), "Unknown")

    return dict(
        time=trade.timestamp.astimezone(timezone.utc).isoformat(),
        price=str(trade.price), volume=trade.volume, trade_type=trade.trade_type,
        direction=name(api.TradeDirection, trade.direction, ("Up", "Down", "Neutral")),
        session=name(api.TradeSession, trade.trade_session, ("Intraday", "Pre", "Post", "Overnight")),
    )


def payload(api, kind, push):
    if kind == "depth":
        def best(levels):
            one = next((row for row in levels if row.position == 1), None)
            return (str(one.price), one.volume) if one and one.price is not None else (None, 0)

        bid, bid_size = best(push.bids)
        ask, ask_size = best(push.asks)
        return dict(bid=bid, ask=ask, bid_size=bid_size, ask_size=ask_size)
    if kind == "trades":
        return dict(rows=[trade_row(api, trade) for trade in push.trades])
    if not push.is_confirmed or push.period != api.Period.Min_1:
        return None
    candle = push.candlestick
    return dict(time=candle.timestamp.astimezone(timezone.utc).isoformat(), volume=candle.volume)


class Inbox:
    def __init__(self, symbols, capacity=10000):
        self.symbols = symbols
        self.queue = Queue(capacity)
        self.lock = Lock()
        self.closed = False
        self.loss = Counter()
        self.first = {}

    def callback(self, kind):
        def accept(symbol, push):
            with self.lock:
                if self.closed or symbol not in self.symbols:
                    return
                at = now_utc().isoformat()
                try:
                    self.queue.put_nowait((at, symbol, kind, push, self.loss or {}, self.first or {}))
                except Full:
                    self.loss[symbol] += 1
                    self.first.setdefault(symbol, at)
                else:
                    if self.loss:
                        self.loss, self.first = Counter(), {}
        return accept

    def stop(self):
        with self.lock:
            self.closed = True
            return now_utc().isoformat()

    @staticmethod
    def gaps(loss, first, at):
        for symbol, count in loss.items():
            yield dict(kind="loss", symbol=symbol, at=at, first_at=first[symbol], count=count)

    def read(self, api, timeout):
        at, symbol, kind, push, loss, first = self.queue.get(timeout=timeout)
        yield from self.gaps(loss, first, at)
        try:
            data = payload(api, kind, push)
            if data is not None:
                yield dict(kind=kind, symbol=symbol, at=at, sequence=getattr(push, "sequence", None),
                           **data)
        except (AttributeError, ValueError, TypeError, OverflowError):
            yield dict(kind="malformed", symbol=symbol, at=at, first_at=at, count=1)


def subscribe(quotes, api, symbols, seconds, emit, progress, sample_count=0):
    ctx = quotes.client.quote
    kinds = [api.SubType.Trade, api.SubType.Depth]
    inbox = Inbox(symbols)
    with ExitStack() as cleanup:
        # 近期拉取与增量推送永不拼接。先取可选样本，再记录订阅起点。
        samples = {}
        if sample_count:
            for symbol in symbols:
                rows = quotes._call(lambda: ctx.trades(symbol, sample_count))
                samples[symbol] = [trade_row(api, trade) for trade in rows]
        start = now_utc().isoformat()
        emit(dict(kind="start", at=start, schema=1, source="longbridge_push", symbols=symbols))
        for symbol, rows in samples.items():
            emit(dict(kind="sample", symbol=symbol, at=start, rows=rows))
        ctx.set_on_trades(inbox.callback("trades"))
        ctx.set_on_depth(inbox.callback("depth"))
        ctx.set_on_candlestick(inbox.callback("candle"))
        cleanup.callback(_quote_request, ctx.unsubscribe, symbols, kinds)
        _quote_request(ctx.subscribe, symbols, kinds)
        for symbol in symbols:
            quotes._call(lambda: ctx.subscribe_candlesticks(
                symbol, api.Period.Min_1, api.TradeSessions.Intraday,
            ))
            cleanup.callback(_quote_request, ctx.unsubscribe_candlesticks, symbol, api.Period.Min_1)
        # 初始历史快照不参与核量。首个完整分钟从全部订阅成功后开始。
        ready = now_utc().isoformat()
        deadline = monotonic() + seconds
        next_update = monotonic()
        interrupted = False
        try:
            while (remaining := deadline - monotonic()) > 0:
                if monotonic() >= next_update:
                    progress()
                    next_update = monotonic() + 15
                try:
                    for event in inbox.read(api, min(remaining, 0.5)):
                        emit(event)
                except Empty:
                    pass
        except KeyboardInterrupt:
            interrupted = True
        stop = inbox.stop()
        while not inbox.queue.empty():
            for event in inbox.read(api, 0):
                emit(event)
        for event in inbox.gaps(inbox.loss, inbox.first, stop):
            emit(event)
        emit(dict(kind="stop", at=stop, ready=ready, interrupted=interrupted))


def collect(env, symbols, seconds, emit, progress, sample_count):
    quotes = Quotes(live=True, env=env)
    try:
        subscribe(quotes, sdk(), symbols, seconds, emit, progress, sample_count)
    finally:
        quotes.close()
