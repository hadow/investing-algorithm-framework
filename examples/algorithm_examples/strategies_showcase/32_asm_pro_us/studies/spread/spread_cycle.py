"""美股分差生命周期。只读当前及此前已发布的评分，不读取成交与事后标签。"""

from datetime import datetime
from math import isclose, isfinite

from ...strategy.intraday_rank import Ranking, reorder
from ...market import MINUTE


MODES = ("baseline", "acceleration", "long_gain", "short_relief", "freshness")
STEP = 15 * MINUTE


def forces(long_gain, short_relief):
    """空头分下降记作正贡献，同时保存两侧的原始变化方向。"""
    if long_gain is None:
        return "unknown"
    if long_gain > 0 and short_relief < 0:
        return "both_rising"
    if long_gain < 0 and short_relief > 0:
        return "both_falling"
    if long_gain >= 0 and short_relief >= 0:
        return "bullish" if long_gain or short_relief else "flat"
    return "bearish"


def phase(age, speed, acceleration):
    if age == 1:
        return "start"
    if speed is None:
        return "unknown"
    if speed < 0:
        return "fading"
    if speed == 0:
        return "steady"
    if acceleration is None:
        return "rising_unknown"
    return "accelerating" if acceleration > 0 else "steady"


def driver(speed, gain, relief):
    if speed is None:
        return "unknown"
    if speed <= 0:
        return "not_rising"
    if gain == relief:
        return "equal"
    return "long_gain" if gain > relief else "short_relief"


def annotate(data, threshold):
    """分差连续超线定义一段。净 RR 暂不合格不重置方向，股票缺批则切断。"""
    prior, batches = {}, []
    last = None
    for batch in data["batches"]:
        end = datetime.fromisoformat(batch["end"])
        if last is not None:
            if end <= last:
                raise ValueError("分差批次重复或倒序")
            if end - last != STEP or last.date() != end.date():
                prior = {}
        current, rows = {}, []
        for r in batch["rows"]:
            symbol, spread = r["symbol"], r["spread"]
            if spread is None:
                if r["candidate"]:
                    raise ValueError("缺失分差不能成为候选")
                rows.append(r)
                continue
            if not all(isfinite(r[k]) for k in ("spread", "score_long", "score_short")):
                raise ValueError("非有限分差")
            old = prior.get(symbol)
            speed = accel = gain = relief = None
            if old is not None:
                speed = spread - old["spread"]
                gain = r["score_long"] - old["score_long"]
                relief = old["score_short"] - r["score_short"]
                if not isclose(gain + relief, speed, abs_tol=1e-9):
                    raise ValueError("多空变化无法复原分差速度")
                if old["speed"] is not None:
                    accel = speed - old["speed"]
            state = dict(spread=spread, score_long=r["score_long"], score_short=r["score_short"],
                         speed=speed, episode=None, age=None, count=0, streak=0)
            if spread > threshold:
                if old and old["episode"]:
                    state.update(episode=old["episode"], age=old["age"] + 1 if old["age"] else None,
                                 count=old["count"], streak=old["streak"])
                else:
                    # 首批已在阈值上方时，无法推断真正的启动时间。
                    state.update(episode=f"{symbol}@{batch['end']}", age=1 if old else None)
            if r["candidate"]:
                if not state["episode"] or not r["ready"]:
                    raise ValueError("生命周期不能放宽入场条件")
                state["count"] += 1
                state["streak"] += 1
                age = state["age"]
                cycle = dict(episode=state["episode"], age=age, ordinal=state["count"],
                             driver=driver(speed, gain, relief),
                             streak=state["streak"], freshness=-age if age else None,
                             speed=speed, acceleration=accel, long_gain=gain, short_relief=relief,
                             phase=phase(age, speed, accel), forces=forces(gain, relief))
                rows.append(dict(r, cycle=cycle))
            else:
                state["streak"] = 0
                rows.append(r)
            current[symbol] = state
        prior, last = current, end
        batches.append(dict(batch, rows=rows))
    return dict(data, batches=batches)


class CycleRanking(Ranking):
    """研究组仅替换综合排名持续性中的分差变化项，保留其余因子和权重。"""

    def __init__(self, metric):
        super().__init__("combined")
        if metric not in MODES:
            raise ValueError("未知分差排名对照")
        self.metric = metric

    def prepare(self, session, end, rows, bars, step, revisions=None, cutoff=None):
        original = super().prepare(session, end, rows, bars, step, revisions, cutoff)
        if not self.batches or self.batches[-1]["end"] != end:
            return original
        batch = self.batches[-1]
        for symbol, factors in batch["factors"].items():
            cycle = rows[symbol]["cycle"]
            if cycle["speed"] != factors["spread_change"]:
                raise ValueError("生命周期与正式排名使用的前值不一致")
            if self.metric != "baseline":
                factors["spread_change"] = cycle[self.metric]
        if self.metric == "baseline":
            return original
        batch["proposed"] = reorder(batch["raw"], batch["factors"], self.mode)

        def rerank(eligible):
            table = {r["symbol"]: r for r in eligible}
            order = reorder(list(table), batch["factors"], self.mode)
            batch.update(eligible=list(table), order=order)
            return [table[s] for s in order]

        return rerank
