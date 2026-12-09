"""用平衡线附近的回调和 Saucer 确认顺势加仓。"""

from ..indicators.ohlc import offset_ticks
from ..state import EntrySignal


def balance_pullback(frame, lookback):
    long_touch = (frame.Low <= frame.balance).shift(1).rolling(lookback, min_periods=1).max().eq(1)
    short_touch = (frame.High >= frame.balance).shift(1).rolling(lookback, min_periods=1).max().eq(1)
    return long_touch & (frame.Close > frame.balance), short_touch & (frame.Close < frame.balance)


def balance_trade(bar, cfg, side):
    confirmed = bar.saucer_long and bar.balance_pullback_long if side == 1 else (
        bar.saucer_short and bar.balance_pullback_short
    )
    if confirmed:
        extreme = bar.High if side == 1 else bar.Low
        return EntrySignal(offset_ticks(extreme, cfg.tick_size, side), bar.Index, "saucer_balance")
