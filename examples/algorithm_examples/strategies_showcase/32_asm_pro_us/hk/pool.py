"""香港普通股盘前筛选。整手与波幅约束先于名额截取，成交额中位数衡量常态流动性。"""

from dataclasses import dataclass, replace
from math import fsum
from statistics import median

from ...market_data import DAY
from ..strategy.universe import Pool, Selection, freeze, read_membership


@dataclass(frozen=True)
class HKSelection(Selection):
    lot: int
    lot_value: float | None
    atr_pct: float | None
    median_turnover: float | None


def select(config, day, previous, stream, lots):
    rules = config.universe
    previous = previous[-rules.lookback_days:]
    if len(previous) != rules.lookback_days or previous[-1].date >= day:
        raise ValueError("港股选股须使用交易日前完整窗口")
    # 原有价格、连续日线、成交额和普通股校验保持一致。先评估完整名单。
    full = config.model_copy(update={"universe": rules.model_copy(update={"max_symbols": len(rules.symbols)})})
    pool = freeze(full, day, previous, read_membership(symbols=rules.symbols), stream)
    eligible, excluded = [], []
    for item in (*pool.selected, *pool.excluded):
        symbol, reason = item.symbol, item.reason
        lot = lots[symbol]
        if type(lot) is not int or lot <= 0:
            raise ValueError("每手股数无效")
        value = lot * item.previous_close if item.previous_close else None
        volatility = liquidity = None
        if not reason:
            rows = [stream.closed[symbol][DAY][s.close] for s in previous]
            # 用最近 14 个完整交易日的真实波幅简单均值，除以昨收。前收来自更早一天。
            ranges = [max(b.high, a.close) - min(b.low, a.close)
                      for a, b in zip(rows[-15:-1], rows[-14:])]
            volatility = fsum(ranges) / 14 / item.previous_close
            liquidity = median(b.turnover if b.turnover is not None else b.close * b.volume for b in rows)
            if value > config.risk.capital * config.risk.max_position_weight:
                reason = "lot_over_position_limit"
            elif not rules.min_atr_pct <= volatility <= rules.max_atr_pct:
                reason = "volatility_out_of_range"
            elif any(not b.volume for b in rows):
                reason = "inactive_session"
            elif sum(t <= pool.cutoff for t in stream.closed[symbol][240]) < 200:
                reason = "insufficient_trend_history"
        row = HKSelection(symbol, item.previous_close, item.average_turnover, item.estimated_days,
                          reason, lot, value, volatility, liquidity)
        (excluded if reason else eligible).append(row)
    eligible.sort(key=lambda r: (-r.median_turnover, -r.average_turnover, r.symbol))
    excluded.extend(replace(r, reason="outside_top_n") for r in eligible[rules.max_symbols:])
    return Pool(day, pool.cutoff, tuple(eligible[:rules.max_symbols]),
                tuple(sorted(excluded, key=lambda r: r.symbol)), pool.warnings)
