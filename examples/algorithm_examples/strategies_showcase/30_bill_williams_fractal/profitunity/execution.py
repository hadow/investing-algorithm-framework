"""从已确认信号生成订单，再按下一根 OHLC 的盘中路径回放。"""

from dataclasses import asdict, dataclass
import math

import pandas as pd

from .risk.position_sizing import can_fund
from .risk.pyramiding import can_enter
from .risk.trailing_stop import protection_for
from .signals.aggregator import bullet_exit, entry_signal
from .state import Position
from .strategy import prepare_bars


@dataclass(frozen=True)
class Order:
    direction: int
    kind: str
    price: float
    reason: str
    fractal: pd.Timestamp | None = None
    signal_reason: str = "breakout"
    signal_bar: pd.Timestamp | None = None

    def touched(self, price):
        move = self.direction * (price - self.price)
        return move >= 0 if self.kind == "stop" else move <= 0


@dataclass(frozen=True)
class Fill:
    bar: pd.Timestamp
    action: str
    side: int
    quantity: float
    price: float
    fee: float
    reason: str
    fractal: pd.Timestamp | None = None
    net_pnl: float | None = None
    signal_bar: pd.Timestamp | None = None


def _intrabar_fills(bar, orders):
    # 跳空时，前收与今开之间没有可成交的报价，已被越过的挂单在开盘价成交。
    remaining = []
    for order in orders:
        if order.touched(bar.Open):
            yield order, bar.Open
        else:
            remaining.append(order)
    # TradingView 的历史撮合先走离开盘价更近的一端。等距时本回放采用先低后高。
    extremes = ((bar.High, bar.Low) if bar.High - bar.Open < bar.Open - bar.Low
                else (bar.Low, bar.High))
    start = bar.Open
    for end in (*extremes, bar.Close):
        hits = sorted((order for order in remaining if order.touched(end)),
                      key=lambda order: abs(order.price - start))
        for order in hits:
            yield order, order.price
            remaining.remove(order)
        start = end


def _parse_time(value):
    stamp = pd.Timestamp(value)
    if pd.isna(stamp) or stamp.tzinfo is None:
        raise ValueError("Start/end must have an explicit timezone")
    return stamp.tz_convert("UTC")


def replay(bars, settings, *, capital=100_000, commission=0.0, slip_ticks=1,
           start=None, end=None):
    """返回逐笔成交表、逐根信号与资金曲线，以及汇总统计。"""
    if not math.isfinite(capital) or capital <= 0:
        raise ValueError("capital must be positive and finite")
    if not math.isfinite(commission) or commission < 0:
        raise ValueError("commission must be nonnegative and finite")
    if not math.isfinite(slip_ticks) or slip_ticks < 0 or slip_ticks % 1:
        raise ValueError("slip_ticks must be a nonnegative integer")
    start = _parse_time(start) if start is not None else None
    end = _parse_time(end) if end is not None else None
    if start is not None and end is not None and start > end:
        raise ValueError("start must be at or before end")

    cfg = settings
    signals = prepare_bars(bars, cfg)
    cash = peak = capital
    slip = slip_ticks * cfg.tick_size
    fills, states = [], []
    position, market_exit = None, None
    orders = []
    rejected = ambiguous = 0

    def close_position(stamp, price, reason, fractal=None):
        nonlocal cash, position
        quantity = position.units * cfg.qty_per_unit
        fee = quantity * commission
        value = quantity * price
        pnl = position.side * (value - position.entry_value) - position.entry_fees - fee
        cash += position.side * value - fee
        fills.append(Fill(stamp, "exit", position.side, quantity, price, fee, reason, fractal, pnl))
        position = None

    for bar in signals.itertuples():
        stamp = bar.Index
        # 市价平仓由上一根收盘产生，等到本根开盘执行。保护单只属于原有持仓。
        if market_exit is not None and position is not None:
            close_position(stamp, bar.Open - position.side * slip, market_exit)
            orders = []
        protected_position = position
        market_exit = None
        ambiguous += sum(order.touched(bar.High) or order.touched(bar.Low) for order in orders) > 1
        for order, at in _intrabar_fills(bar, orders):
            price = at if order.kind == "limit" else at + order.direction * slip
            if order.reason != "entry":
                if protected_position is not None and position is protected_position:
                    close_position(stamp, price, order.reason)
                continue

            side = order.direction
            held_side, held_units = (position.side, position.units) if position else (0, 0)
            if not can_enter(cfg, side, held_side, held_units):
                continue
            if order.signal_reason != "breakout" and (position is not protected_position or held_side != side):
                # 原仓位先触发保护单时，同根尚未成交的加仓单不能变成一个新初仓。
                continue
            quantity = cfg.qty_per_unit
            value, fee = quantity * price, quantity * commission
            if not can_fund(cash, position, side, price, quantity, commission):
                rejected += 1
                continue
            if position is not None and position.side != side:
                close_position(stamp, price, "reverse", order.fractal)
            action = "entry" if position is None else "add"
            if position is None:
                position = Position(side)
            position.units += 1
            position.entry_value += value
            position.entry_fees += fee
            cash -= side * value + fee
            fills.append(Fill(stamp, action, side, quantity, price, fee, order.signal_reason,
                              order.fractal, signal_bar=order.signal_bar))

        # 本根收盘才允许修改保护价和候选入场。刚成交的仓位没有机会用本根更早的极值止损。
        side = 0 if position is None else position.side
        units = 0 if position is None else position.units
        orders = []
        if position is not None:
            position.stop = protection_for(bar, cfg, side, position.stop)
            if end is not None and stamp > end:
                market_exit = "outside_window"
            elif bullet_exit(bar, cfg, side):
                market_exit = "five_bullets"
            if position.stop is not None and market_exit is None:
                orders.append(Order(-side, "stop", position.stop.price, position.stop.reason))
                if cfg.target_r is not None:
                    average = position.entry_value / (units * cfg.qty_per_unit)
                    target = average + side * cfg.target_r * abs(average - position.stop.price)
                    if target > 0:
                        orders.append(Order(-side, "limit", target, "target"))

        in_window = (start is None or stamp >= start) and (end is None or stamp <= end)
        if in_window and market_exit is None:
            for entry_side in (1, -1):
                signal = entry_signal(bar, cfg, entry_side, side, units)
                if signal is not None:
                    fractal = signal.stamp if signal.reason == "breakout" else None
                    setup_bar = signal.stamp if fractal is None else None
                    orders.append(Order(entry_side, "stop", signal.price, "entry",
                                        fractal, signal.reason, setup_bar))

        equity = cash + side * units * cfg.qty_per_unit * bar.Close
        peak = max(peak, equity)
        states.append((cash, equity, 1 - equity / peak, side, units,
                       position.stop.price if position and position.stop else None, market_exit,
                       next((o.price for o in orders if o.reason == "entry" and o.direction == 1), None),
                       next((o.price for o in orders if o.reason == "entry" and o.direction == -1), None)))

    columns = ("cash", "equity", "drawdown", "position_side", "units", "protective_stop",
               "next_market_exit", "pending_buy", "pending_sell")
    trace = signals.join(pd.DataFrame(states, columns=columns, index=signals.index))
    ledger = pd.DataFrame((asdict(fill) for fill in fills), columns=list(Fill.__dataclass_fields__))
    summary = {
        "bars": len(trace), "entry_fills": sum(fill.action != "exit" for fill in fills),
        "closed_positions": sum(fill.action == "exit" for fill in fills),
        "realized_net_pnl": sum(fill.net_pnl for fill in fills if fill.net_pnl is not None),
        "ending_equity": float(trace.equity.iloc[-1]), "max_drawdown": float(trace.drawdown.max()),
        "open_units": units, "ambiguous_bars": ambiguous, "rejected_entries": rejected,
    }
    return ledger, trace, summary
