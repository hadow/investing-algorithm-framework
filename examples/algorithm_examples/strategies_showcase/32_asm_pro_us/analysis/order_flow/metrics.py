"""逐笔按接收顺序处理，只用成交发生前已经收到的盘口。"""

from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from functools import lru_cache

from ...market import MINUTE, NY, xnys_sessions


GRACE = timedelta(seconds=10)
BOOK_TTL = timedelta(seconds=3)
TICK = {"Up": 1, "Down": -1, "Neutral": 0}
WINDOWS = (1, 5, 15)


def utc(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError("事件时间必须带时区")
    return stamp.astimezone(timezone.utc)


@lru_cache(maxsize=32)
def session(day):
    return xnys_sessions(day, day).get(day)


def price(value):
    result = Decimal(str(value))
    if not result.is_finite() or result <= 0:
        raise ValueError("价格无效")
    return result


def ratio(a, b):
    return round(a / b, 8) if b else None


def classify(books, stamp, value, tick, opened):
    # SDK 盘口没有交易所时间。成交可能只精确到秒，同秒盘口也不能倒推。
    for received, bid, ask in reversed(books):
        if received >= stamp:
            continue
        if received < opened:
            break
        if stamp - received > BOOK_TTL:
            return tick, "stale"
        if bid is None:
            return tick, "invalid"
        if value >= ask:
            return 1, "ask"
        if value <= bid:
            return -1, "bid"
        distance = 2 * value - bid - ask
        if distance:
            return (1 if distance > 0 else -1), "midpoint"
        return tick, "at_mid"
    return tick, "missing"


@dataclass
class Bucket:
    volume: int = 0
    buy: int = 0
    sell: int = 0
    tick_delta: int = 0
    book_volume: int = 0
    count: int = 0
    last: datetime | None = None
    close: Decimal | None = None
    reference: int | None = None
    flags: set = field(default_factory=set)

    def add(self, stamp, value, size, tick, sign, method):
        self.count += 1
        self.volume += size
        self.tick_delta += tick * size
        if sign > 0:
            self.buy += size
        elif sign < 0:
            self.sell += size
        if method in ("ask", "bid", "midpoint"):
            self.book_volume += size
        if self.last is None or stamp >= self.last:
            self.last, self.close = stamp, value


class Flow:
    def __init__(self, symbol, start, tick_sink=None):
        self.symbol = symbol
        self.start = start
        self.ready = start
        self.books = deque(maxlen=20000)
        self.minutes = defaultdict(Bucket)
        self.stats = Counter()
        self.methods = Counter()
        self.previous = None
        self.sequences = {}
        self.samples = Counter()
        self.tick_sink = tick_sink
        self.totals = defaultdict(Counter)
        self.last_received = {}

    def health(self, now):
        """行情静默时仍显示接收间隔。实时累计遵循到达顺序，分钟封账遵循成交时间。"""
        today = now.astimezone(NY).date()
        totals = self.totals.get(today, {})
        hours = session(today)
        return dict(
            regular_session=bool(hours and hours.trading_at(now)),
            last_received_seconds={k: round((now - v).total_seconds(), 2)
                                   for k, v in self.last_received.items()},
            cvd=totals.get("cvd"), tick_cvd=totals.get("tick_cvd"),
            imbalance=ratio(totals.get("cvd", 0), totals.get("directed", 0)),
            book_share=ratio(totals.get("book", 0), totals.get("volume", 0)),
            stats=dict(self.stats),
        )

    def receive(self, event, at):
        kind = event["kind"]
        if kind == "sample":
            # 拉取样本没有逐笔唯一键，单独核验字段和方向，绝不拼入推送。
            for row in event["rows"]:
                self.samples["count"] += 1
                self.samples["volume"] += row["volume"]
                self.samples["tick_delta"] += TICK.get(row["direction"], 0) * row["volume"]
            return
        if kind in ("loss", "malformed"):
            self.stats[kind] += event["count"]
            self.books.clear()
            lost_at = utc(event["first_at"])
            first = (lost_at - GRACE).replace(second=0, microsecond=0)
            # 丢失的批次可能含上一分钟的迟到成交，不能污染已封账的窗口。
            while first <= at:
                self.minutes[first].flags.add(kind)
                first += MINUTE
            return
        self.last_received[kind] = at
        seq = event.get("sequence")
        if seq is not None:
            key = kind, at.astimezone(NY).date()
            previous = self.sequences.get(key)
            if previous is not None and seq <= previous:
                self.stats["duplicate_or_old_batch"] += 1
                return
            if previous is not None and seq > previous + 1:
                self.stats["sequence_gap"] += 1
                self.minutes[at.replace(second=0, microsecond=0)].flags.add("sequence_gap")
                self.books.clear()
            self.sequences[key] = seq
        elif kind == "trades":
            self.stats["unsequenced_batches"] += 1
        if kind == "depth":
            self.depth(event, at)
        elif kind == "trades":
            self.stats["trade_batches"] += 1
            for row in event["rows"]:
                self.trade(row, at)
        elif kind == "candle":
            self.candle(event, at)
        else:
            raise ValueError("未知事件类型")

    def depth(self, event, at):
        self.stats["depth_updates"] += 1
        try:
            bid, ask = price(event["bid"]), price(event["ask"])
            if bid >= ask or min(event["bid_size"], event["ask_size"]) <= 0:
                raise ValueError("无有效价差")
        except (InvalidOperation, ValueError, TypeError):
            self.stats["invalid_depth"] += 1
            bid = ask = None
        self.books.append((at, bid, ask))
        while self.books and at - self.books[0][0] > MINUTE + GRACE + BOOK_TTL:
            self.books.popleft()

    def trade(self, row, at):
        stamp = utc(row["time"])
        day = session(stamp.astimezone(NY).date())
        if row["session"] != "Intraday" or not day or not day.trading_at(stamp):
            self.stats["outside_session"] += 1
            return
        start = stamp.replace(second=0, microsecond=0)
        if stamp > at:
            self.stats["future_trade"] += 1
            return
        if stamp < self.start:
            self.stats["before_capture"] += 1
            return
        if at > start + MINUTE + GRACE:
            self.stats["late_trade"] += 1
            return
        bucket = self.minutes[start]
        try:
            size, value = row["volume"], price(row["price"])
            if type(size) is not int or size <= 0 or row["direction"] not in TICK:
                raise ValueError("无效成交")
        except (InvalidOperation, ValueError, TypeError):
            self.stats["invalid_trade"] += 1
            bucket.flags.add("invalid_trade")
            return
        if self.previous and stamp < self.previous:
            self.stats["out_of_order"] += 1
        self.previous = max(self.previous or stamp, stamp)
        tick = TICK[row["direction"]]
        sign, method = classify(self.books, stamp, value, tick, day.open)
        if tick == 0:
            self.stats["neutral_volume"] += size
        if tick * sign < 0:
            self.stats["direction_conflicts"] += 1
        self.methods[method] += size
        self.stats["trades"] += 1
        self.stats["volume"] += size
        self.stats["unknown_volume"] += (sign == 0) * size
        bucket.add(stamp, value, size, tick, sign, method)
        totals = self.totals[day.date]
        totals["cvd"] += sign * size
        totals["tick_cvd"] += tick * size
        totals["directed"] += abs(sign) * size
        totals["volume"] += size
        if method in ("ask", "bid", "midpoint"):
            totals["book"] += size
        if self.tick_sink:
            self.tick_sink(dict(
                symbol=self.symbol, received_at=at.isoformat(), **row, method=method, side=sign,
                delta=sign * size, cvd=totals["cvd"], tick_cvd=totals["tick_cvd"],
            ))

    def candle(self, event, at):
        start = utc(event["time"])
        if start + MINUTE > at or start.second or start.microsecond:
            self.stats["premature_candle"] += 1
            return
        if at > start + MINUTE + GRACE:
            self.stats["late_candle"] += 1
            return
        bucket = self.minutes[start]
        volume = event["volume"]
        if type(volume) is not int or volume < 0:
            bucket.flags.add("invalid_candle")
        elif bucket.reference is not None and bucket.reference != volume:
            bucket.flags.add("candle_conflict")
        else:
            bucket.reference = volume

    def report(self, stop):
        bars = []
        day = self.start.astimezone(NY).date()
        while day <= stop.astimezone(NY).date():
            hours = session(day)
            if hours:
                for width in WINDOWS:
                    bars.extend(self.series(hours, stop, width))
            day += timedelta(days=1)
        minutes = [bar for bar in bars if bar["minutes"] == 1]
        reasons = Counter(flag for bar in minutes for flag in bar["flags"])
        good = sum(not bar["flags"] for bar in minutes)
        volume = self.stats["volume"]
        matched = sum(self.methods[key] for key in ("ask", "bid", "midpoint"))
        return dict(
            symbol=self.symbol, stats=dict(self.stats), method_volume=dict(self.methods),
            book_share=ratio(matched, volume),
            classified_share=ratio(volume - self.stats["unknown_volume"], volume),
            sample_only=dict(self.samples), minute_flags=dict(reasons),
            verified_minutes=good, observed_minutes=len(minutes),
            status=("no_regular_trades" if not volume else
                    "unverified" if not good else "partial" if reasons else "matched"),
            bars=bars,
        )

    def series(self, hours, stop, width):
        # 每个交易日重新累计，保留采集中途开始、缺失和尚未封账的区间。
        start = hours.open
        cvd = tick_cvd = 0
        history = deque(maxlen=21)
        while start + width * MINUTE <= hours.close:
            end = start + width * MINUTE
            if end <= self.start or start >= stop:
                start = end
                continue
            parts = [self.minutes[start + i * MINUTE] for i in range(width)]
            flags = set().union(*(part.flags for part in parts))
            if start < self.ready:
                flags.add("partial_start")
            if end + GRACE > stop:
                flags.add("unsealed")
            if any(not p.count for p in parts):
                flags.add("missing_trades")
            if any(p.reference is None for p in parts):
                flags.add("missing_candle")
            if any(p.reference is not None and p.volume != p.reference for p in parts):
                flags.add("volume_mismatch")
            if any(not p.book_volume for p in parts):
                flags.add("no_book_evidence")
            buy, sell = sum(p.buy for p in parts), sum(p.sell for p in parts)
            volume = sum(p.volume for p in parts)
            if not buy + sell:
                flags.add("undirected")
            delta = buy - sell
            tick_delta = sum(p.tick_delta for p in parts)
            cvd += delta
            tick_cvd += tick_delta
            close = parts[-1].close
            divergence = deviation = None
            if flags:
                history.clear()
            else:
                # 只比较连续四个已核量区间的两个端点，不等待未来摆动高低点。
                if len(history) >= 3:
                    previous, baseline = history[-3]
                    if close > previous and cvd < baseline:
                        divergence = "bearish"
                    elif close < previous and cvd > baseline:
                        divergence = "bullish"
                history.append((close, cvd))
                if len(history) == 21:
                    deviation = cvd - sum(v for _, v in history) / 21
            yield dict(
                start=start.isoformat(), minutes=width, available_at=(end + GRACE).isoformat(),
                close=str(close) if close is not None else None,
                volume=volume, reference_volume=(None if "missing_candle" in flags
                                               else sum(p.reference for p in parts)),
                buy=buy, sell=sell, unknown=volume - buy - sell,
                book_share=ratio(sum(p.book_volume for p in parts), volume),
                imbalance=ratio(delta, buy + sell), tick_delta=tick_delta, tick_cvd=tick_cvd,
                delta=delta, cvd=cvd, deviation_21=deviation,
                divergence=divergence, flags=sorted(flags),
            )
            start = end
