"""聚合策略方向、持仓限制和不同来源的交易信号。"""

from ..regime.trend_filter import trend_allows
from ..risk.pyramiding import can_enter
from .balance_trade import balance_trade
from .fractal_breakout import fractal_breakout
from .zone_trade import zone_trade


def entry_signal(bar, cfg, side, position_side, units):
    if not can_enter(cfg, side, position_side, units):
        return None
    if cfg.momentum_lookback and not (side * bar.price_change > 0):
        # 预热未完成时差值为 NaN，两个方向均不得开仓或加仓。
        return None
    filters = ((cfg.use_balance_filter, bar.balance_bull),
               (cfg.use_momentum_filter, bar.momentum_bull),
               (cfg.use_slope_filter, bar.slope_bull), (cfg.use_accel_filter, bar.accel_bull))
    if any(active and bool(bull) != (side == 1) for active, bull in filters):
        return None
    if cfg.profile == "pine":
        return fractal_breakout(bar, side)
    # 首仓用结构突破。扩展模式同根只允许一个加仓信号，Saucer 回调优先于 Zone。
    signal = (balance_trade(bar, cfg, side) or zone_trade(bar, cfg, side)) if position_side == side else (
        fractal_breakout(bar, side)
    )
    return signal if signal is not None and trend_allows(bar, side, signal.price) else None


def entry_level(bar, cfg, side, position_side, units):
    signal = entry_signal(bar, cfg, side, position_side, units)
    if signal is not None:
        return signal.price, signal.stamp


def bullet_exit(bar, cfg, side):
    return cfg.use_bullet_exit and (bar.bear_dims if side == 1 else bar.bull_dims) >= cfg.bullets_required
