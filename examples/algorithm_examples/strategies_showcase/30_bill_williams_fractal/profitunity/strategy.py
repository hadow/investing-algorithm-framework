"""计算同一份已收盘行情上的指标、趋势状态和信号。"""

from investing_algorithm_framework.domain.utils.wilder import wilder_atr

from .indicators.accelerator_oscillator import accelerator_oscillator
from .indicators.alligator import alligator_lines
from .indicators.awesome_oscillator import awesome_oscillator
from .indicators.balance_line import balance_line
from .indicators.fractal import fractal_structure
from .indicators.ohlc import normalize_bars
from .indicators.zone import zone_state
from .regime.detector import trend_regime
from .signals.acceleration import acceleration_state
from .signals.balance_trade import balance_pullback
from .signals.momentum import momentum_state, saucer_signals


DIMENSIONS = ("fractal_bull", "balance_bull", "momentum_bull", "slope_bull", "accel_bull")


def prepare_bars(bars, cfg):
    """输入已收盘 OHLC，输出该时点可知的结构及决策列。"""
    frame = normalize_bars(bars)
    frame["balance"] = balance_line(frame, cfg)
    frame["ao"] = ao = awesome_oscillator(frame, cfg)
    frame["ac"] = ac = accelerator_oscillator(ao, cfg)
    high, low, close = (frame[column].to_numpy() for column in ("High", "Low", "Close"))
    frame["atr"] = wilder_atr(high, low, close, cfg.atr_len)
    if cfg.momentum_lookback:
        frame["price_change"] = frame.Close.diff(cfg.momentum_lookback)
    frame = frame.join(fractal_structure(frame, cfg))
    frame["fractal_bull"] = frame.break_direction > 0
    frame["balance_bull"] = frame.Close > frame.balance
    frame["momentum_bull"], frame["slope_bull"] = momentum_state(ao)
    frame["accel_bull"] = acceleration_state(ac, cfg.ac_use_slope)
    frame["bull_dims"] = frame.loc[:, list(DIMENSIONS)].sum(axis=1)
    # 保留上游的五维计票。扩展模式另用 Zone 状态管理持仓。
    frame["bear_dims"] = len(DIMENSIONS) - frame.bull_dims

    if cfg.profile == "profitunity":
        lines = alligator_lines(frame)
        frame = frame.join(lines)
        frame["regime"] = trend_regime(lines, frame.atr, cfg.alligator_min_spread_atr).where(
            ac.notna() & ao.shift(3).notna(), 0,
        )
        frame["previous_close"] = frame.Close.shift()
        frame["saucer_long"], frame["saucer_short"] = saucer_signals(ao)
        frame["balance_pullback_long"], frame["balance_pullback_short"] = balance_pullback(
            frame, cfg.balance_pullback_bars,
        )
        frame["zone"], frame["zone_count"] = zone_state(ao, ac)
    return frame
