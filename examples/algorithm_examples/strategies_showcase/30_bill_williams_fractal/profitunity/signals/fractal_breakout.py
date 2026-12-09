"""把尚未突破的分形价位转成待挂单。"""

import math

from ..state import EntrySignal


def fractal_breakout(bar, side):
    level, center = (bar.next_buy, bar.buy_center) if side == 1 else (bar.next_sell, bar.sell_center)
    if math.isfinite(level) and level > 0 and side * (level - bar.Close) > 0:
        return EntrySignal(level, center)
