"""选股复用策略结构、趋势门槛和保护距离，应用统一的候选排名。"""

from collections import Counter
from dataclasses import dataclass
import math

from ..risk.trailing_stop import ratchet_stop
from ..signals.aggregator import entry_level
from ..strategy import prepare_bars


@dataclass(frozen=True)
class ScanRules:
    size: int = 4
    max_per_group: int = 1
    min_price: float = 10.0
    min_turnover: float = 25_000_000.0
    max_trigger_atr: float = 1.5
    max_risk_atr: float = 4.0

    def __post_init__(self):
        if self.size < 1 or self.max_per_group < 1:
            raise ValueError("Pool size and group cap must be positive")
        if not all(math.isfinite(value) and value > 0 for value in (
                self.min_price, self.min_turnover, self.max_trigger_atr, self.max_risk_atr)):
            raise ValueError("Screening thresholds must be positive and finite")


class CandidateRejected(ValueError):
    """候选行情有效，但没有通过交易条件。"""


def fractal_candidate(frame, settings, rules):
    """按运行中同一套入场条件和保护价判断突破是否值得进入观察池。"""
    bar = next(prepare_bars(frame, settings).tail(1).itertuples())
    if bar.Close < rules.min_price:
        raise CandidateRejected("close_below_minimum")
    entry = entry_level(bar, settings, 1, 0, 0)
    if entry is None:
        raise CandidateRejected("no_eligible_buy_stop")
    price, center = entry
    stop = ratchet_stop(bar, settings, 1)
    if stop is None or not 0 < stop < price or not math.isfinite(bar.atr) or bar.atr <= 0:
        raise CandidateRejected("missing_protective_stop_or_atr")
    distance, risk = (price - bar.Close) / bar.atr, (price - stop) / bar.atr
    if distance > rules.max_trigger_atr:
        raise CandidateRejected("buy_stop_too_far")
    if risk > rules.max_risk_atr:
        raise CandidateRejected("stop_risk_above_limit")
    return {"close": float(bar.Close), "buy_stop": float(price), "fractal_center": center.isoformat(),
            "protective_stop": float(stop), "atr": float(bar.atr), "bull_dims": int(bar.bull_dims),
            "trigger_atr": float(distance), "risk_atr": float(risk)}


def rank_pool(passed, rules):
    # 将五维一致度放在前面，再比较触发距离、预计止损距离与流动性，排序完全确定。
    ranked = sorted(passed, key=lambda row: (-row["bull_dims"], row["trigger_atr"],
                                            row["risk_atr"], -row["turnover"], row["symbol"]))
    groups = Counter()
    selected, filtered = [], {}
    for row in ranked:
        group = row["group"]
        if len(selected) >= rules.size:
            filtered[row["symbol"]] = "below_pool_cutoff"
        elif groups[group] >= rules.max_per_group:
            filtered[row["symbol"]] = "group_cap"
        else:
            selected.append({**row, "rank": len(selected) + 1})
            groups[group] += 1
    return selected, filtered
