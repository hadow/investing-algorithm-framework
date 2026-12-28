"""美股双指数环境。仅限制新多仓，使用本批开始前已经闭合的正盘区间。"""

from ..market import MINUTE


STEP = 15 * MINUTE


def index_symbols(config):
    universe = config.universe
    if getattr(config, "dual_index_pause", False):
        return universe.benchmark, universe.comparison
    return (universe.benchmark,)


def weak(day_open, previous_open, previous_close):
    return previous_close < min(day_open, previous_open)


def index_state(stream, session, symbol, previous_end, cutoff):
    book = stream.closed.get(symbol, {})
    bars = book.get(15, {})
    previous = bars.get(previous_end)
    # 分钟流精确取第一分钟开盘，原生 15 分钟诊断没有分钟数据时取首根开盘。
    opening = book.get(1, {}).get(session.open + MINUTE) or bars.get(session.open + STEP)
    if (not opening or not previous or opening.start != session.open
            or previous.start != previous_end - STEP or previous.end != previous_end
            or max(opening.available_at, previous.available_at) > cutoff):
        return None
    return dict(day_open=opening.open, previous_open=previous.open, previous_close=previous.close,
                available_at=max(opening.available_at, previous.available_at),
                weak=weak(opening.open, previous.open, previous.close))


def dual_index_state(config, stream, session, end, cutoff):
    previous_end = end - STEP
    first = previous_end < session.open + STEP
    indices = {s: None if first else index_state(stream, session, s, previous_end, cutoff)
               for s in index_symbols(config)}
    ready = all(v is not None for v in indices.values())
    # 与研究一致，首批或缺线不推定同步走弱，不跨日、不沿用更早窗口。
    return dict(previous_end=None if first else previous_end, indices=indices,
                ready=ready, reason="first_batch" if first else "" if ready else "missing_index",
                paused=ready and all(v["weak"] for v in indices.values()))
