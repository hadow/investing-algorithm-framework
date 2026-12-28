"""日内位置和持续性的同批换序。只读正式评分与决策时已闭合的数据。"""

from collections import Counter
from datetime import datetime, timedelta
from fractions import Fraction
from math import isfinite

from ..market import MINUTE


MODES = ("close", "price", "trend", "combined", "quality")
PRICE = ("vwap_excess", "open_excess")
TREND = ("breakout", "volume_change", "spread_change")
NEUTRAL = Fraction(1, 2)


def rank_candidates(rows, *, prefer_supertrend=False, by_spread=False):
    """分差版只在分差与净 RR 相同时优先顺势，代码保证稳定顺序。"""
    candidates = [row for row in rows if row["candidate"]]
    if by_spread:
        def priority(row):
            short = row.get("entry_side") == "short"
            return (row["spread"] if short else -row.get("entry_spread", row["spread"]),
                    -row["rr_short" if short else "rr_long"],
                    row["htf_supertrend_bullish"] == short, -row["rvol"], row["symbol"])

        return sorted(candidates, key=priority)
    return sorted(candidates, key=lambda r: (
        prefer_supertrend and not r["htf_supertrend_bullish"],
        -r["score_long"], -r["rr_long"], -r["rvol"], r["symbol"],
    ))


def intraday(session, end, symbol, bars, revisions, cutoff, step):
    """只向前读取到当前信号。整日累计量缺任一分钟就不使用 VWAP。"""
    if (step not in (1, 5) or not session.open < end <= session.close
            or (end - session.open) % (15 * MINUTE) or cutoff < end):
        raise ValueError("日内排名时钟无效")
    volume = turnover = 0
    complete, proxy = True, False
    opening, high, low = None, None, None
    for i in range(step, (end - session.open) // MINUTE + 1, step):
        stamp = session.open + i * MINUTE
        if getattr(session, "break_start", None) and session.break_start < stamp <= session.break_end:
            continue
        bar = bars.get(stamp, {}).get(symbol)
        revision = revisions.get((stamp, symbol))
        if (not bar or bar.available_at > cutoff or revision and revision <= cutoff
                or bar.start != stamp - step * MINUTE or bar.end != stamp or bar.symbol != symbol):
            complete = False
            if i <= 15:
                high = low = None
            continue
        if i == step:
            opening = bar.open
            high = bar.high
            low = bar.low
        if i <= 15 and high is not None:
            high = max(high, bar.high)
            low = min(low, bar.low)
        if bar.volume is None:
            complete = False
        elif bar.volume > 0:
            volume += bar.volume
            if bar.turnover is not None and bar.turnover > 0:
                turnover += bar.turnover
            else:
                proxy = True
                turnover += bar.volume * (bar.high + bar.low + bar.close) / 3
    vwap = turnover / volume if complete and volume else None
    return dict(opening=opening, high=high, low=low, vwap=vwap, proxy=proxy if vwap else None)


def difference(now, previous):
    if all(x is not None and isfinite(x) for x in (now, previous)):
        return now - previous
    return None


def features(row, previous, market):
    close = row["close"]
    high, vwap, opening = market["high"], market["vwap"], market["opening"]
    if row.get("entry_side") == "short":
        low = market["low"]
        return dict(**market,
                    vwap_excess=max(0, 1 - close / vwap) if vwap else None,
                    open_excess=max(0, 1 - close / opening) if opening else None,
                    breakout=int(previous["close"] >= low > close) if low and previous else None,
                    volume_change=difference(row["rvol"], previous.get("rvol")),
                    spread_change=difference(previous.get("spread"), row["spread"]))
    return dict(**market,
                vwap_excess=max(0, close / vwap - 1) if vwap else None,
                open_excess=max(0, close / opening - 1) if opening else None,
                breakout=int(previous["close"] <= high < close) if high and previous else None,
                volume_change=difference(row["rvol"], previous.get("rvol")),
                spread_change=difference(row["spread"], previous.get("spread")))


def percentile(values, higher):
    """有效值内部计算平均名次，缺测不参与其他标的的分母。"""
    known = [v for v in values if v is not None]
    if len(known) < 2:
        return [NEUTRAL] * len(values)
    counts = Counter(known)
    result = {None: NEUTRAL}
    before = 0
    for value in sorted(counts, reverse=not higher):
        result[value] = Fraction(2 * before + counts[value] - 1, 2 * (len(known) - 1))
        before += counts[value]
    return [result[v] for v in values]


def prioritize(symbols, factors):
    """同批可交易标的内，方向分差与净 RR 的百分位等权，并列保留综合名次。"""
    spread = percentile([factors[s]["edge"] for s in symbols], True)
    rr = percentile([factors[s]["net_rr"] for s in symbols], True)
    order = sorted(range(len(symbols)), key=lambda i: spread[i] + rr[i], reverse=True)
    return [symbols[i] for i in order]


def reorder(symbols, factors, mode):
    """以原排名为稳定次序。分数使用有理数，避免浮点尾差改变并列结果。"""
    if mode not in MODES or len(set(symbols)) != len(symbols):
        raise ValueError("未知排名方式或重复候选")
    if len(symbols) < 2 or mode == "close":
        return list(symbols)
    if mode == "quality":
        return prioritize(reorder(symbols, factors, "combined"), factors)
    points = {s: Fraction(len(symbols) - i - 1, len(symbols) - 1)
              for i, s in enumerate(symbols)}
    for name, columns in (("price", PRICE), ("trend", TREND)):
        if mode not in (name, "combined"):
            continue
        for column in columns:
            scores = percentile([factors[s][column] for s in symbols], column in TREND)
            for s, score in zip(symbols, scores, strict=True):
                points[s] += score / len(columns)
    return sorted(symbols, key=points.get, reverse=True)


class Ranking:
    def __init__(self, mode):
        self.mode = mode
        self.previous = {}
        self.last = None
        self.batches = []

    def prepare(self, session, end, rows, bars, step, revisions=None, cutoff=None, *, closed=None):
        if self.last and self.last >= end:
            raise ValueError("批次乱序或重复")
        if self.last != end - 15 * MINUTE or self.last < session.open:
            self.previous = {}
        # 排名和相邻批次变化使用同一入场口径，原始行仍交给退出执行器。
        if any("entry_spread" in r for r in rows.values()):
            rows = {s: dict(r, spread=r.get("entry_spread", r["spread"])) for s, r in rows.items()}
        factors = {}
        for row in rank_candidates(rows.values(), by_spread=True):
            s = row["symbol"]
            stamp = row["end"]
            stamp = datetime.fromisoformat(stamp) if isinstance(stamp, str) else stamp
            if stamp != end:
                raise ValueError("候选时钟与当前批次不符")
            source = bars
            if closed is not None:
                # 正式行情只从事件流取本交易日、决策时可见的分钟，不扫描预热历史。
                minutes = closed[s][1]
                source = {}
                for i in range(1, (end - session.open) // MINUTE + 1):
                    stamp = session.open + i * MINUTE
                    bar = minutes.get(stamp)
                    if bar and bar.available_at <= stamp + timedelta(seconds=10):
                        source[stamp] = {s: bar}
            market = intraday(session, end, s, source, revisions or {}, cutoff or end, step)
            if row.get("entry_side") != "short":
                market.pop("low")
            factors[s] = features(row, self.previous.get(s, {}), market)
            if self.mode == "quality":
                side = row.get("entry_side", "long")
                factors[s].update(edge=abs(row["spread"]), net_rr=row[f"rr_{side}"])
        self.previous = {s: {k: r[k] for k in ("close", "spread", "rvol")} for s, r in rows.items()}
        self.last = end
        raw = list(factors)
        proposed = reorder(raw, factors, self.mode)
        if raw:
            self.batches.append(dict(end=end, raw=raw, proposed=proposed, factors=factors))

        def rerank(eligible):
            table = {r["symbol"]: r for r in eligible}
            if not table:
                if raw:
                    self.batches[-1].update(eligible=[], order=[])
                return []
            order = reorder(list(table), factors, self.mode)
            self.batches[-1].update(eligible=list(table), order=order)
            return [table[s] for s in order]

        return rerank
