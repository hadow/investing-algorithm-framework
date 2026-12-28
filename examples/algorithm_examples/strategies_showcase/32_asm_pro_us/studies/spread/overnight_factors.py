"""美股隔夜限仓研究。只读取当日盘前日线，独立计算四种额外减仓目标。"""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import floor, fsum, isfinite
from statistics import correlation
from types import SimpleNamespace

from ...engine.replay import digest
from ...market import MINUTE, NY, xnys_sessions
from ...paths import DIRECTORY
from ...strategy.indicators import Trend
from ..entry.entry_execution import GRACE
from ..entry.entry_quotes import load


MODES = ("fixed", "atr", "gap", "trend", "correlation")
LOOKBACK = 20
STRESS_BUDGET = 0.002
CORRELATION = 0.70
GROUP_LIMIT = 0.15


@dataclass(frozen=True)
class History:
    atr: float
    gap: float
    returns: tuple


def factors(rows, dates):
    """连续 20 个交易日产生 19 个相邻跳空和收盘收益。重复、缺日均不拼接。"""
    series, invalid = {}, False
    for stamp, opening, high, low, close, *_ in rows:
        day = datetime.fromtimestamp(stamp, NY).date()
        if day > dates[-1]:
            raise ValueError("隔夜因子日线含当日或未来数据")
        if day < dates[0]:
            continue
        if (day in series or not all(isfinite(v) for v in (opening, high, low, close))
                or not 0 < low <= min(opening, close) <= max(opening, close) <= high):
            invalid = True
            continue
        series[day] = SimpleNamespace(open=opening, high=high, low=low, close=close)
    if invalid or len(dates) != LOOKBACK or set(series) != set(dates):
        return None
    trend, gaps, returns = Trend(), [], []
    previous = None
    for day in dates:
        bar = series[day]
        atr = trend.update(bar)["atr"]
        if previous is not None:
            gaps.append(max(0.0, 1 - bar.open / previous))
            returns.append(bar.close / previous - 1)
        previous = bar.close
    # 单侧不利跳空的经验 95% 分位，按相邻顺序统计量线性插值。
    gaps.sort()
    index = (len(gaps) - 1) * .95
    i = floor(index)
    stress = gaps[i] + (gaps[i + 1] - gaps[i]) * (index - i)
    return History(atr / previous, stress, tuple(returns))


def histories(days, directory=DIRECTORY):
    """按每个盘前快照单独读取，不借用其他交易日后来补齐的分片。"""
    calendar = list(xnys_sessions(days[0][0].date - timedelta(days=60), days[-1][0].date))
    result, audits = {}, {}
    for session, data in days:
        day = str(session.date)
        folder = directory / day
        spec = load(folder / "selection.json")
        i = calendar.index(session.date)
        dates = calendar[i - LOOKBACK:i]
        if (day != spec["day"] or day != data["day"] or len(dates) != LOOKBACK
                or datetime.fromisoformat(spec["cutoff"]) >= session.open):
            raise ValueError("隔夜日线快照与盘前交易日不符")
        current, sources, hashes = {}, Counter(), {}
        # 也覆盖已出池但可能仍在持有的标的。已离开母池者没有历史时沿用固定上限。
        for path in sorted((folder / "Day").glob(f"*-{dates[0]}-{dates[-1]}.json")):
            symbol = path.name.rsplit("-", 6)[0]
            packet = load(path)
            rows = packet["rows"] if isinstance(packet, dict) else packet
            hashes[symbol] = digest(packet)
            item = factors(rows, dates)
            if item is not None:
                current[symbol] = item
                sources[packet.get("source", "unknown") if isinstance(packet, dict) else "longbridge"] += 1
        result[session.date] = current
        audits[day] = dict(start=str(dates[0]), end=str(dates[-1]), files=len(hashes),
                           valid=len(current), sources=dict(sources), digest=digest(hashes),
                           missing_pool=sorted(set(data["pool"]) - current.keys()))
    return result, audits


def correlated(keep, positions, history, capital):
    """同步限制每个高正相关邻域。重叠时取各目标最小值，避免按遍历顺序重复打折。"""
    result = keep.copy()
    active = sorted(s for s, n in keep.items() if n and s in history
                    and len(set(history[s].returns)) > 1)
    groups = {s: {s} for s in active}
    for i, s in enumerate(active):
        for other in active[i + 1:]:
            if correlation(history[s].returns, history[other].returns) >= CORRELATION:
                groups[s].add(other)
                groups[other].add(s)
    for group in groups.values():
        value = fsum(positions[s].mark * keep[s] for s in group)
        if value > capital * GROUP_LIMIT:
            for s in group:
                result[s] = min(result[s], floor(keep[s] * (capital * GROUP_LIMIT / value)))
    return result, {s: sorted(g) for s, g in groups.items() if len(g) > 1}, sorted(keep.keys() - groups.keys())


def targets(mode, book, keep, history, rows, end, at):
    """按本账户持仓计算，先应用正式双限。缺测回退到该仓位的固定目标。"""
    if mode not in MODES or not end <= at < end + MINUTE:
        raise ValueError("无效的隔夜方案或决策时间")
    capital = max(0.0, min(book.equity, book.config.risk.capital))
    if mode == "correlation":
        return correlated(keep, book.positions, history, capital)
    result, inputs, missing = keep.copy(), {}, []
    for s, n in keep.items():
        p = book.positions[s]
        if mode in ("atr", "gap"):
            if s not in history:
                missing.append(s)
                continue
            stress = getattr(history[s], mode)
            inputs[s] = stress
            if stress > 0:
                result[s] = min(n, floor(capital * STRESS_BUDGET / (p.mark * stress)))
        elif mode == "trend":
            row = rows.get(s)
            if row is None or s in book.stale:
                missing.append(s)
                continue
            # 冻结池缓存存 ISO 字符串，池外持仓重新计算后保留原始 datetime。
            stamp, available = (datetime.fromisoformat(v) if isinstance(v, str) else v
                                for v in (row["end"], row["available_at"]))
            if stamp != end or not end <= available <= min(at, end + GRACE):
                raise ValueError("尾盘趋势引用了错误批次或迟到数据")
            # 沿用持仓管理的原始分差，入场专用 RSI65 不参与退出。
            spread = row["score_long"] - row["score_short"]
            if not isfinite(spread):
                missing.append(s)
                continue
            hits = int(spread > book.config.spread.entry_above) + int(p.mark > p.average)
            result[s] = n // (4, 2, 1)[hits]
            inputs[s] = dict(spread=spread, floating=p.mark / p.average - 1)
    return result, inputs, missing
