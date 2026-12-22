"""按可见时间逐批推进。批量审计、历史前缀和逐根回放使用同一个时钟。"""

from bisect import bisect_right
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import groupby, takewhile
from zoneinfo import ZoneInfo

from ...market_data import DAY, NY, buckets
from .actions import ActionEvent
from ..market import Bar, MINUTE


@dataclass(frozen=True)
class DecisionInput:
    signal: Bar
    higher: Bar | None
    signal_count: int
    higher_count: int
    daily_count: int
    slot_count: int

    @property
    def windows_ready(self):
        # 只表示历史窗口已齐备。指标自身的有效性和交易放行留给后续阶段。
        return (self.higher is not None and self.signal_count >= 200
                and self.higher_count >= 200 and self.daily_count >= 20
                and self.slot_count >= 20)


@dataclass(frozen=True)
class CloseEvent:
    minutes: int
    raw: Bar
    decision: DecisionInput | None = None


@dataclass(frozen=True)
class Conflict:
    symbol: str
    start: datetime
    available_at: datetime


def minute_change(reference, row):
    """相对首条观测分类，避免多次微调累积漂移。旧档和离线数据仍严格判重。"""
    if reference is None:
        return "first"
    if reference is row or reference.payload() == row.payload():
        return "duplicate"
    sources = ("confirmed_push", "cache_backfill")
    if (reference.source in sources and row.source in sources and reference.bar and row.bar
            and reference.payload()[:5] == row.payload()[:5]
            and reference.bar.turnover is not None and row.bar.turnover is not None):
        # 美元成交额允许极小的汇总尾差，同时限制绝对值和相对值。价、量严格一致。
        a, b = Decimal(str(reference.bar.turnover)), Decimal(str(row.bar.turnover))
        if abs(a - b) <= min(Decimal("0.02"), max(a, b) * Decimal("0.0000001")):
            return "turnover_noise"
    return "revision"


def _aggregate(source, start, end, short):
    # 仅在全部分钟已到达时调用。取首尾价按交易时间，不能按到达顺序。
    turnover = (sum(b.turnover for b in source)
                if all(b.turnover is not None for b in source) else None)
    # 原版缺量分支使用缺失标志。不得把不完整区间的部分成交量当作完整总量。
    volume = (sum(b.volume for b in source)
              if all(b.volume is not None for b in source) else None)
    return Bar(
        source[0].symbol, start, end, source[0].open, max(b.high for b in source),
        min(b.low for b in source), source[-1].close, volume,
        short, available_at=max(b.available_at for b in source), turnover=turnover,
    )


def trading_windows(session, span):
    """午休不占交易分钟。高周期按当日实际交易时间累积，日线不合成午间行情。"""
    if session.break_start is None or span == DAY:
        yield from buckets(session, span)
        return
    start = session.open
    while start < session.close:
        end = start + span * MINUTE
        if start < session.break_start < end:
            end += session.break_end - session.break_start
        yield start, min(end, session.close), end > session.close
        start = session.break_end if end == session.break_start else end


def trading_ends(session, begin, end, step):
    return tuple(t for t in (begin + i * step for i in range(1, (end - begin) // step + 1))
                 if session.break_start is None or not session.break_start < t <= session.break_end)


class MarketStream:
    def __init__(self, config, sessions, actions=None, *, previous_htf=None, periods=(15, 240)):
        if periods not in ((15, 240), (15, 60), (60, 240)):
            raise ValueError("只支持主周期与登记的两组研究对照")
        self.signal_span, self.trend_span = periods
        self.variant = config.variant
        self.zone = ZoneInfo(getattr(config, "timezone", NY.key))
        self.split_windows = {}
        self.previous_htf = self.variant == "enhanced" if previous_htf is None else previous_htf
        self.now = None
        self.grid = defaultdict(list)
        self.higher_ends = []
        self.daily_ends = []
        self._actions = deque()
        self.effective = defaultdict(list)
        self.seen = {}
        self.conflicts = set()
        self.quality = defaultdict(Counter)
        self.counts = Counter()
        self.closed = defaultdict(lambda: {span: {} for span in (1, *periods, DAY)})
        for day, session in sorted(sessions.items()):
            self.daily_ends.append(session.close)
            for span in (*periods, DAY):
                for start, end, short in trading_windows(session, span):
                    if span == self.trend_span:
                        self.higher_ends.append(end)
                    window = span, start, end, short
                    if session.break_start and start < session.break_start < end:
                        ends = trading_ends(session, start, end, MINUTE)
                        self.split_windows[span, end] = ends
                        for stamp in ends:
                            self.grid[stamp - MINUTE].append(window)
                        continue
                    for i in range((end - start) // MINUTE):
                        self.grid[start + i * MINUTE].append(window)
            for _, action in sorted((actions or {}).get(day, {}).items()):
                self._actions.append(ActionEvent(session.open, action))

    @classmethod
    def warm_from_cache(cls, config, history, through):
        """按可见时间预热新标的，不对外重发历史决策。"""
        if through.utcoffset() != timedelta(0):
            raise ValueError("预热截止时间必须为 UTC")
        stream = cls(config, history.sessions, history.actions)
        prefix = takewhile(lambda r: r.available_at <= through, history.observations)
        for _ in stream.feed(prefix):
            pass
        if stream.now != through:
            stream.advance(through)
        return stream

    def signal_history(self, symbol, span, through):
        """返回截至指定 K 线结束时间、按当前已生效公司行动转换的信号序列。"""
        if self.now is None or through > self.now:
            raise ValueError("截止时间超过当前时钟")
        bars = self.closed[symbol][span]
        return tuple(self.signal_view(bars[t]) for t in sorted(bars) if t <= through)

    def signal_view(self, bar):
        """对原始闭合 K 线生成此刻的信号视图，不修改已经发出的历史对象。"""
        if self.now is None or bar.available_at > self.now:
            raise ValueError("尚不可见的行情")
        for event in self.effective[bar.symbol]:
            bar = event.adjust(bar)
        return bar

    def _accept(self, rows):
        first = rows[0]
        symbol, start = first.symbol, first.start
        key = symbol, start
        if start not in self.grid or first.available_at < start + MINUTE:
            raise ValueError("观测不在有效的正盘分钟网格内")
        stats = self.quality[symbol]
        previous = self.seen.get(key)
        stats["duplicates"] += len(rows) - int(previous is None)
        reference = self.seen.setdefault(key, first)
        if key in self.conflicts:
            return []
        book = self.closed[symbol]
        # 迟来的冲突只撤销此后的引用，不回写历史事件。
        if any(minute_change(reference, row) == "revision" for row in rows):
            self.conflicts.add(key)
            stats["conflicts"] += 1
            book[1].pop(start + MINUTE, None)
            for span, _, end, _ in self.grid[start]:
                book[span].pop(end, None)
                self.counts[symbol, span, end] = -1
            return [Conflict(symbol, start, self.now)]
        if previous is not None or first.bar is None:
            return []
        bar = first.bar
        book[1][bar.end] = bar
        result = [CloseEvent(1, bar)]
        for span, begin, end, short in self.grid[start]:
            count_key = symbol, span, end
            self.counts[count_key] += 1
            ends = self.split_windows.get((span, end))
            size = len(ends) if ends else (end - begin) // MINUTE
            if self.counts[count_key] == size:
                source = ([book[1][t] for t in ends] if ends else
                          [book[1][begin + i * MINUTE] for i in range(1, size + 1)])
                closed = _aggregate(source, begin, end, short)
                book[span][end] = closed
                result.append(CloseEvent(span, closed))
        return result

    def prior_slots(self, bar):
        """按交易所当地时段回溯。半日市无此时段可跳过，计划内缺失须显式保留。"""
        slot = bar.start.astimezone(self.zone).time()
        prior = bisect_right(self.daily_ends, bar.start)
        book = self.closed[bar.symbol][self.signal_span]
        for i in range(prior - 1, -1, -1):
            day = self.daily_ends[i].astimezone(self.zone).date()
            start = datetime.combine(day, slot, self.zone)
            end = min(start + self.signal_span * MINUTE, self.daily_ends[i])
            if start < end and end - start == bar.end - bar.start:
                yield day, book.get(end)

    def _decision(self, bar, *, previous_htf=None):
        book = self.closed[bar.symbol]
        trend = book[self.trend_span]
        if previous_htf is None:
            previous_htf = self.previous_htf
        if previous_htf:
            index = bisect_right(self.higher_ends, bar.start) - 1
        else:
            # 历史 lookahead_off 仅在高周期结束时发布表达式，再取表达式的 [1]。
            index = bisect_right(self.higher_ends, bar.end) - 2
            if index >= 0 and self.higher_ends[index + 1] not in trend:
                index = -1
        higher = trend.get(self.higher_ends[index]) if index >= 0 else None
        # 精确匹配预期交易段，缺失或延迟时绝不退回更旧的高周期冒充最新值。
        higher_count = 0
        if higher is not None:
            higher_count = len(trend) - sum(
                t in trend for t in self.higher_ends[
                    index + 1:bisect_right(self.higher_ends, bar.end)
                ]
            )
            higher = self.signal_view(higher)
        prior = bisect_right(self.daily_ends, bar.start)
        daily = sum(t in book[DAY] for t in self.daily_ends[max(0, prior - 20):prior])
        # 美东同一时段，半日市没有的时段继续向前查。只计已闭合且可见的数据。
        count = 0
        for _, past in self.prior_slots(bar):
            if past is not None:
                count += 1
                if count == 20:
                    break
        return DecisionInput(self.signal_view(bar), higher, len(book[self.signal_span]),
                             higher_count, daily, count)

    def advance(self, stamp, observations=()):
        """一次提交该可见时间的全部观测。时间一旦推进，不接受回写。"""
        if stamp.utcoffset() != timedelta(0) or (self.now and stamp <= self.now):
            raise ValueError("可见时间必须是严格递增的 UTC 时间")
        rows = sorted(observations, key=lambda r: (r.symbol, r.start))
        if any(row.available_at != stamp for row in rows):
            raise ValueError("不能提前读取未来观测")
        result = []
        while self._actions and self._actions[0].at <= stamp:
            event = self._actions.popleft()
            self.effective[event.action.symbol].append(event)
            result.append(event)
        self.now = stamp
        closed = []
        for _, group in groupby(rows, key=lambda r: (r.symbol, r.start)):
            for event in self._accept(list(group)):
                if isinstance(event, Conflict):
                    result.append(event)
                else:
                    closed.append(event)
        # 同刻先收齐所有标的的闭合数据，再冻结决策。迟到的信号只更新历史。
        # 向下游先发执行分钟，再发日线、高周期和信号输入。
        order = {1: 0, DAY: 1, self.trend_span: 2, self.signal_span: 3}
        for event in sorted(closed, key=lambda e: (e.raw.end, order[e.minutes], e.raw.symbol)):
            bar = event.raw
            # 同一批次可能先补齐窗口，随后发现其中另一分钟存在冲突。
            if bar.end not in self.closed[bar.symbol][event.minutes]:
                continue
            if event.minutes == self.signal_span and bar.end == stamp:
                event = CloseEvent(self.signal_span, bar, self._decision(bar))
            result.append(event)
        return result

    def batches(self, observations, *, ticks=()):
        """由同一个时钟产生整批数据，避免读取下一批后才评估当前批。"""
        # 无行情的收盘和超时也要推进。若与行情同刻，只在收齐该批后发布一次。
        def advance_to(stamp, rows=()):
            while self._actions and self._actions[0].at < stamp:
                yield self.advance(self._actions[0].at)
            yield self.advance(stamp, rows)

        clock = iter(sorted(set(ticks)))
        tick = next(clock, None)
        for stamp, rows in groupby(observations, key=lambda r: r.available_at):
            while tick is not None and tick < stamp:
                yield from advance_to(tick)
                tick = next(clock, None)
            if tick == stamp:
                tick = next(clock, None)
            yield from advance_to(stamp, rows)
        while tick is not None:
            yield from advance_to(tick)
            tick = next(clock, None)

    def feed(self, observations):
        for batch in self.batches(observations):
            yield from batch

    def steps(self, observations, *, ticks=()):
        """逐条接收，仅保留同刻待发布的数据。时钟越过时间戳后才释放跨标的批次。"""
        clock = iter(sorted(set(ticks)))
        tick = next(clock, None)
        stamp, pending = None, []
        for row in observations:
            if stamp is not None and row.available_at < stamp:
                raise ValueError("逐条回放不能回写已发布时点")
            if stamp != row.available_at:
                if pending:
                    yield from self.batches(pending)
                stamp, pending = row.available_at, []
                while tick is not None and tick <= stamp:
                    if tick < stamp:
                        yield from self.batches((), ticks=(tick,))
                    tick = next(clock, None)
            pending.append(row)
        if pending:
            yield from self.batches(pending)
        while tick is not None:
            yield from self.batches((), ticks=(tick,))
            tick = next(clock, None)
