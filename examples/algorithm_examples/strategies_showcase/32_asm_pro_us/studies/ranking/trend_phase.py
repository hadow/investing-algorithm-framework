"""15 分钟正式候选的趋势阶段。过滤只使用当前及过去数据，事后标签单独计算。"""

from collections import Counter, defaultdict, deque
from datetime import datetime
from math import isfinite
from statistics import fmean, median

from ...market import MINUTE
from ...strategy.space import Levels


MODES = ("close", "extended", "fading", "depleted", "late")
SPAN = 15 * MINUTE


def finite(value):
    return value is not None and isfinite(value)


class Phase:
    def __init__(self, config, mode):
        if mode not in MODES or not config.spread:
            raise ValueError("仅支持分差配置和预先定义的研究组")
        self.threshold = config.spread.entry_above
        self.mode = mode
        self.previous = defaultdict(lambda: deque(maxlen=4))
        self.candidates = {}

    def apply(self, end, rows):
        """缺失、隔夜或收盘中断后重新积累。每次均以未过滤的正式候选更新历史。"""
        result = dict(rows)
        for symbol, row in rows.items():
            stamp = row["end"]
            if isinstance(stamp, str):
                stamp = datetime.fromisoformat(stamp)
            past = self.previous[symbol]
            if (stamp != end or symbol != row["symbol"] or (past and past[-1][0] >= end)):
                raise ValueError("信号与正式时钟不一致或出现重复")
            if past and (past[-1][0] + SPAN != end or past[-1][0].date() != end.date()):
                past.clear()
            if row["candidate"]:
                sample = self.classify(row, past)
                self.candidates[symbol, end] = sample
                if self.mode != "close" and sample[self.mode]:
                    # 保留持仓退出及移动止损所需的分数与价格。
                    result[symbol] = dict(row, candidate=False)
            past.append((end, row["spread"], row["close"], row["candidate"]))
        return result

    def classify(self, row, past):
        atr = row["atr"] if "atr" in row else row["atr_safe"]
        room = row["room"] if "room" in row else row["net_long"]["room"]
        close, spread, ema = row["close"], row["spread"], row["ema21"]
        if not all(map(finite, (atr, room, close, spread, ema))) or min(atr, room) <= 0:
            raise ValueError("候选缺少有效趋势因子")
        prev = past[-1][1] if past else None
        delta = spread - prev if finite(prev) else None
        advance = close - past[0][2] if len(past) == 4 else None
        distance = (close - ema) / atr
        extended = distance > 1.5
        fading = delta < 0 if delta is not None else None
        depleted = advance > room if advance is not None else None
        late = extended and (fading is True or depleted is True)
        return dict(close=close, spread=spread, rr=row["rr_long"], stop=row["stop_long"],
                    target=row["target_long"], distance=distance, delta=delta, room=room,
                    advance=advance, extended=extended, fading=fading, depleted=depleted,
                    late=late, start=finite(prev) and prev <= self.threshold < spread and not extended,
                    first=not past or not past[-1][3])


def outcome(config, sample, end, symbol, bars, source, quotes):
    """只在回放后标注。终点为正式信号后 60 分钟，不允许使用入场前高低点。"""
    finish = end + 60 * MINUTE
    if source == "history":
        first = bars.get(end + 5 * MINUTE, {}).get(symbol)
        if not first or first.start != end:
            return "missing_quote", None
        price = first.open
        offsets = range(5, 61, 5)
    elif source == "minute":
        first = bars.get(end + MINUTE, {}).get(symbol)
        if not first:
            return "missing_quote", None
        price = first.close
        offsets = range(2, 61)
    elif source == "depth":
        # 只使用经过 replay_day 时间、盘口数量和来源检查的报价。
        if (end, symbol) not in quotes:
            return "missing_quote", None
        price = quotes[end, symbol]
        offsets = range(2, 61)
    else:
        raise ValueError("未知报价来源")
    levels = Levels(sample["close"], sample["stop"], sample["target"])
    budget = config.risk.initial_cash_usd
    if not levels.review(config, budget, budget, quote=price).shares:
        return "quote_rejected", None
    window = [bars.get(end + i * MINUTE, {}).get(symbol) for i in offsets]
    if (end.date() != finish.date() or any(not bar or bar.end != end + i * MINUTE
                                          for i, bar in zip(offsets, window))):
        return "incomplete", None
    fee = config.fee_bps / 10000
    net = (window[-1].close * (1 - fee) / (price * (1 + fee)) - 1) * 10000
    return "observed", dict(price=price, net_bps=net,
                            mfe_bps=max(0, max(b.high for b in window) / price - 1) * 10000,
                            mae_bps=min(0, min(b.low for b in window) / price - 1) * 10000)


def stats(records):
    if not records:
        return dict(n=0)
    values = [r["net_bps"] for r in records]
    return dict(n=len(values), mean_bps=fmean(values), median_bps=median(values),
                win_rate=fmean(v > 0 for v in values),
                mfe_bps=fmean(r["mfe_bps"] for r in records),
                mae_bps=fmean(r["mae_bps"] for r in records))


def labels(config, candidates, bars, source, quotes=None):
    counts = Counter()
    events = []
    for (symbol, end), sample in candidates.items():
        record = dict(symbol=symbol, end=end, **sample)
        if sample["first"]:
            status, data = outcome(config, sample, end, symbol, bars, source, quotes)
            counts[status] += 1
            record.update(status=status, **(data or {}))
        events.append(record)
    observed = [r for r in events if r.get("status") == "observed"]
    groups = {"all": stats(observed)}
    for field in ("start", *MODES[1:]):
        groups[field] = stats([r for r in observed if r[field] is True])
        groups["without_" + field] = stats([r for r in observed if r[field] is False])
    return dict(total=len(events), first=dict(counts), groups=groups, events=events)
