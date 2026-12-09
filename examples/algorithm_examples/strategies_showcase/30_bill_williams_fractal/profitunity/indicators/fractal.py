"""确认分形、维护未突破价位和反向分形止损候选。"""

from collections import deque
from decimal import Decimal
import math

import pandas as pd

from ..state import Fractal


def _pivot(values, center, length, direction, ties):
    # 两侧都要出现严格低点（上分形）或高点（下分形），因此全平窗口不成立。
    price = direction * values[center]
    left = direction * values[center - length:center]
    right = direction * values[center + 1:center + length + 1]
    if ties:
        return (left <= price).all() and (right <= price).all() \
            and (left < price).any() and (right < price).any()
    return (left < price).all() and (right < price).all()


def _remember(history, price, center, stamp, length, buffer):
    # 同一平台上的等价分形只保留第一次确认，历史其余价位保留作保护止损参考。
    if history and price == history[-1].price and center - history[-1].bar <= length:
        return None
    # 以十进制加 tick，避免例如 100.07 + 0.01 的浮点误差改变恰好触及的判断。
    trigger = float(Decimal(str(price)) + buffer)
    history.append(Fractal(price, trigger, center, stamp))
    return stamp


def _unbroken(history):
    return next((item for item in reversed(history) if not item.broken), None)


def _protective_level(history, close, side):
    if not history:
        return math.nan
    candidate = history[-1].price
    if len(history) > 1:
        candidate = side * min(side * candidate, side * history[-2].price)
    if side * (close - candidate) > 0:
        return candidate
    # 回退按确认时间倒序选第一个有效分形，已突破的分形也参与保护价计算。
    return next((f.price for f in reversed(history) if side * (close - f.price) > 0), math.nan)


def fractal_structure(frame, cfg):
    high, low = (frame[column].to_numpy() for column in ("High", "Low"))
    top, bottom = deque(maxlen=cfg.max_stored), deque(maxlen=cfg.max_stored)
    buy_level = sell_level = math.nan
    direction = 0
    buffer = cfg.entry_ticks * Decimal(str(cfg.tick_size))
    length = cfg.fractal_len
    rows = []
    for n, bar in enumerate(frame.itertuples()):
        # 用上一根收盘留下的候选价判断本根突破。这里记录的是市场结构，
        # 即使过滤器、仓位限制或缺少挂单阻止成交，分形仍会被价格突破。
        broke_up, broke_down = bar.High >= buy_level, bar.Low <= sell_level
        if broke_up and broke_down:
            direction = 1 if bar.Close >= bar.Open else -1
        elif broke_up or broke_down:
            direction = 1 if broke_up else -1
        prev_buy, prev_sell = buy_level, sell_level
        for fractal in top:
            if not fractal.broken and bar.High >= fractal.trigger:
                fractal.broken = True
        for fractal in bottom:
            if not fractal.broken and bar.Low <= fractal.trigger:
                fractal.broken = True

        # 中心位于 n-length。右侧最后一根到本次收盘才完整，确认只能记在 n。
        center = n - length
        new_up = new_down = None
        if center >= length:
            stamp = frame.index[center]
            if _pivot(high, center, length, 1, cfg.allow_ties):
                new_up = _remember(top, high[center], center, stamp, length, buffer)
            if _pivot(low, center, length, -1, cfg.allow_ties):
                new_down = _remember(bottom, low[center], center, stamp, length, -buffer)
        up, down = _unbroken(top), _unbroken(bottom)
        buy_level = up.trigger if up is not None else math.nan
        sell_level = down.trigger if down is not None else math.nan
        rows.append((new_up, new_down, prev_buy, prev_sell, broke_up, broke_down, direction,
                     up.time if up else None, down.time if down else None, buy_level, sell_level,
                     _protective_level(bottom, bar.Close, 1), _protective_level(top, bar.Close, -1)))

    columns = ("new_up_center", "new_down_center", "resting_buy", "resting_sell", "broke_up",
               "broke_down", "break_direction", "buy_center", "sell_center", "next_buy",
               "next_sell", "raw_long_stop", "raw_short_stop")
    structure = pd.DataFrame(rows, index=frame.index, columns=columns)
    for column in ("new_up_center", "new_down_center", "buy_center", "sell_center"):
        structure[column] = pd.to_datetime(structure[column], utc=True)
    return structure
