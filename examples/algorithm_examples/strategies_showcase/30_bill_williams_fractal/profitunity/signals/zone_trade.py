"""从连续加速区段产生加仓信号。"""

from ..indicators.ohlc import offset_ticks
from ..state import EntrySignal


def zone_trade(bar, cfg, side):
    if (bar.zone == side and 2 <= bar.zone_count < 5
            and side * (bar.Close - bar.previous_close) > 0):
        # 收盘确认后在信号棒外挂突破单，沿用上游的下一根才可成交约定。
        extreme = bar.High if side == 1 else bar.Low
        return EntrySignal(offset_ticks(extreme, cfg.tick_size, side), bar.Index, "zone_add")
