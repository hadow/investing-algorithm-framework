"""共享组合账簿、风险预留以及幂等订单成交事件。"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from math import floor, isfinite

from .config import ExitMode, FillMode


@dataclass
class Order:
    id: int
    symbol: str
    side: str
    quantity: int
    created: datetime
    reason: str
    signal: object = None
    reserve_price: float = 0
    reserved_risk: float = 0
    filled: int = 0
    eligible_events: int = 0

    @property
    def remaining(self):
        return self.quantity - self.filled


@dataclass(frozen=True)
class OrderEvent:
    id: str
    order_id: int
    timestamp: datetime
    status: str
    quantity: int = 0
    price: float = 0
    reference: float | None = None


@dataclass
class Position:
    order_id: int
    sector: str
    opened: datetime
    signal: object
    stop: float
    mark: float
    initial_stop: float
    shares: int = 0
    bought: int = 0
    buy_value: float = 0
    sold: int = 0
    sell_value: float = 0
    basis: float = 0
    risk_paid: float = 0
    fees: float = 0
    distributions: float = 0
    execution_cost: float = 0
    dividend_per_share: float = 0
    trimmed: bool = False
    adverse: float = 0
    favorable: float = 0

    @property
    def entry(self):
        return self.buy_value / self.bought

    def excursion(self, low, high):
        self.adverse = min(self.adverse, low - self.basis)
        self.favorable = max(self.favorable, high - self.basis)


class Portfolio:
    def __init__(self, config, sectors, lots=None):
        self.config = config
        self.sectors = sectors
        self.lots = lots or {}
        self.cash = self.day_equity = config.risk.capital
        self.positions = {}
        self.orders = {}
        self.working = {}
        self.receivables = defaultdict(float)
        self.events = set()
        self.fills = []
        self.trades = []
        self.order_log = []
        self.losses = 0
        self.halted = False
        self.daily_loss_halted = False
        self.fees = self.turnover = 0.0
        self.execution_cost = 0.0
        self.next_id = 1

    @property
    def equity(self):
        return (self.cash + sum(self.receivables.values())
                + sum(p.mark * p.shares for p in self.positions.values()))

    @property
    def notional(self):
        return sum(p.mark * p.shares for p in self.positions.values())

    @property
    def fee(self):
        return self.config.execution.fee_bps / 10_000

    @property
    def slip(self):
        execution = self.config.execution
        extra = execution.spread_bps / 2 + execution.impact_bps if (
            execution.fill_model == FillMode.SPREAD_PROXY
        ) else 0
        return (execution.slippage_bps + extra) / 10_000

    def new_session(self):
        self.day_equity = self.equity
        self.daily_loss_halted = False
        self.halted = False
        self.losses = 0

    def update_halt(self):
        risk = self.config.risk
        if self.equity <= self.day_equity * (1 - risk.max_daily_loss):
            self.daily_loss_halted = True
        self.halted = self.halted or self.daily_loss_halted or (
            risk.max_consecutive_losses > 0 and self.losses >= risk.max_consecutive_losses
        )

    def side_price(self, price, side, quote=None):
        # OHLC 模型对参考价施加成本；盘口适配器可显式传入已观察到的 bid/ask。
        if quote is not None:
            bid, ask = quote
            if not 0 < bid <= ask:
                raise ValueError("Invalid quote")
            price = ask if side == "buy" else bid
            execution = self.config.execution
            slip = (execution.slippage_bps + execution.impact_bps) / 10_000
        else:
            slip = self.slip
        return price * (1 + slip if side == "buy" else 1 - slip)

    def size(self, signal, price, own_order=None):
        risk = self.config.risk
        equity = self.equity
        distance = price - signal.stop
        if equity <= 0 or self.halted or not (
            self.config.exit.min_stop_distance_atr * signal.atr <= distance
            <= self.config.exit.max_stop_distance_atr * signal.atr
        ):
            return 0
        entry_cost = price * (1 + self.fee)
        stop_proceeds = self.side_price(signal.stop, "sell") * (1 - self.fee)
        unit_risk = entry_cost - stop_proceeds
        sector = self.sectors.get(signal.symbol, "Unclassified")
        pending = [o for o in self.working.values() if o.side == "buy" and o is not own_order]
        occupied = set(self.positions) | {o.symbol for o in pending}
        if signal.symbol not in occupied and len(occupied) >= risk.max_open_positions:
            return 0
        current_risk = sum(p.shares * max(
            0, p.basis * (1 + self.fee) - self.side_price(p.stop, "sell") * (1 - self.fee)
        ) for p in self.positions.values())
        remaining_heat = equity * risk.max_portfolio_heat - current_risk - sum(
            o.remaining * o.reserved_risk for o in pending
        )
        reserved = sum(o.remaining * o.reserve_price for o in pending)
        sector_value = sum(
            p.shares * p.mark for p in self.positions.values() if p.sector == sector
        ) + sum(o.remaining * o.reserve_price for o in pending
                if self.sectors.get(o.symbol, "Unclassified") == sector)
        position = self.positions.get(signal.symbol)
        position_value = position.shares * position.mark if position else 0
        position_risk = position.risk_paid if position else 0
        buying_power = self.cash + (equity if risk.allow_leverage else 0)
        available = min(
            (equity * risk.risk_per_trade - position_risk) / unit_risk,
            remaining_heat / unit_risk,
            (buying_power - reserved) / entry_cost,
            (equity * risk.max_position_weight - position_value) / entry_cost,
            (equity * risk.max_sector_weight - sector_value) / entry_cost,
        )
        lot = self.lot_size(signal.symbol)
        return max(0, floor(available / lot) * lot)

    def lot_size(self, symbol):
        return self.lots.get(symbol, self.config.risk.lot_size)

    def submit(self, symbol, side, quantity, stamp, reason, signal=None, price=0):
        if quantity <= 0 or symbol in self.working:
            raise ValueError(f"Invalid working order for {symbol}")
        order = Order(self.next_id, symbol, side, quantity, stamp, reason, signal)
        self.next_id += 1
        if side == "buy":
            order.reserve_price = price * (1 + self.fee)
            order.reserved_risk = order.reserve_price - self.side_price(
                signal.stop, "sell"
            ) * (1 - self.fee)
        self.orders[order.id] = order
        self.working[symbol] = order
        self.order_log.append(self._log(order, stamp, "submitted"))
        return order

    @staticmethod
    def _log(order, stamp, status):
        return {
            "order_id": order.id, "symbol": order.symbol, "side": order.side,
            "timestamp": stamp, "status": status, "reason": order.reason,
            "order_quantity": order.quantity, "cumulative_fill": order.filled,
        }

    def update(self, event):
        if event.id in self.events:
            return False
        order = self.orders[event.order_id]
        if self.working.get(order.symbol) is not order:
            return False
        if event.timestamp < order.created:
            raise ValueError("Order event predates order")
        if event.status == "fill":
            if not 0 < event.quantity <= order.remaining or not (isfinite(event.price) and event.price > 0):
                raise ValueError("Fill exceeds working order or has invalid price")
            self._fill(order, event)
            order.filled += event.quantity
            status = "filled" if not order.remaining else "partially_filled"
        elif event.status in {"cancelled", "rejected", "expired"}:
            status = event.status
        else:
            raise ValueError(f"Unknown order status {event.status}")
        self.events.add(event.id)
        self.order_log.append(self._log(order, event.timestamp, status))
        if status != "partially_filled":
            self.working.pop(order.symbol)
        return True

    def _fill(self, order, event):
        symbol = order.symbol
        value = event.quantity * event.price
        fee = value * self.fee
        cost = 0.0 if event.reference is None else event.quantity * (
            event.price - event.reference if order.side == "buy" else event.reference - event.price
        )
        if order.side == "buy":
            position = self.positions.get(symbol)
            if position is None:
                position = Position(
                    order.id, self.sectors.get(symbol, "Unclassified"),
                    event.timestamp, order.signal, order.signal.stop, event.price, order.signal.stop,
                )
                self.positions[symbol] = position
            self.cash -= value + fee
            weight = position.shares * position.basis + value
            position.shares += event.quantity
            position.basis = weight / position.shares
            position.bought += event.quantity
            position.buy_value += value
            position.risk_paid += value + fee - (
                self.side_price(order.signal.stop, "sell") * (1 - self.fee) * event.quantity
            )
        else:
            position = self.positions[symbol]
            if event.quantity > position.shares:
                raise ValueError("Exit exceeds held shares")
            self.cash += value - fee
            position.shares -= event.quantity
            position.sold += event.quantity
            position.sell_value += value
            if order.reason in {"partial_target", "rsi_divergence"}:
                position.trimmed = True
        self.fees += fee
        self.execution_cost += cost
        self.turnover += value
        position.fees += fee
        position.execution_cost += cost
        position.mark = event.price
        self.fills.append({
            "order_id": order.id, "timestamp": event.timestamp, "symbol": symbol,
            "side": order.side, "shares": event.quantity, "price": event.price,
            "fee": fee, "execution_cost": cost, "reference_price": event.reference,
            "reason": order.reason, "position_shares": position.shares,
            "protective_stop": position.stop if position.shares else None,
        })
        if not position.shares:
            self._close(symbol, position, event.timestamp, order.reason)

    def _close(self, symbol, p, stamp, reason):
        pnl = p.sell_value + p.distributions - p.buy_value - p.fees
        self.trades.append({
            "symbol": symbol, "sector": p.sector, "signal_time": p.signal.timestamp,
            "entry_time": p.opened, "exit_time": stamp, "shares": p.bought, "entry": p.entry,
            "exit": p.sell_value / p.sold, "initial_stop": p.signal.stop, "final_stop": p.stop,
            "exit_reason": reason, "regime": p.signal.regime.value,
            "fees": p.fees, "execution_cost": p.execution_cost,
            "distributions": p.distributions, "initial_risk": p.risk_paid, "net_pnl": pnl,
            "r_multiple": pnl / p.risk_paid if p.risk_paid else 0,
            "mae": p.adverse, "mfe": p.favorable, "setup_start": p.signal.setup_start,
            "setup_low": p.signal.setup_low, "setup_high": p.signal.setup_high,
            "setup_min_rsi": p.signal.setup_min_rsi, "setup_bars": p.signal.setup_bars,
        })
        self.losses = self.losses + 1 if pnl < 0 else 0
        self.positions.pop(symbol)
        self.update_halt()

    def sector_exposure(self):
        exposures = defaultdict(float)
        for position in self.positions.values():
            exposures[position.sector] += position.mark * position.shares
        return dict(exposures)

    def target(self, position):
        exits = self.config.exit
        if exits.mode == ExitMode.FIXED_R or (
            exits.mode == ExitMode.PARTIAL and not position.trimmed
        ):
            return (position.basis + exits.target_r * (position.basis - position.initial_stop)
                    - position.dividend_per_share)
        return None

    def corporate_action(self, action, stamp):
        position = self.positions.get(action.symbol)
        if position is None:
            return
        if action.split_ratio != 1:
            new_shares = position.shares * action.split_ratio
            rounded = floor(new_shares + 1e-9)
            fractional = new_shares - rounded
            if fractional > 1e-9 and action.cash_in_lieu_price is None:
                raise ValueError(f"Cash-in-lieu price required for {action.symbol} on {action.day}")
            position.shares = rounded
            position.bought *= action.split_ratio
            position.sold *= action.split_ratio
            position.basis /= action.split_ratio
            position.stop /= action.split_ratio
            position.initial_stop /= action.split_ratio
            position.mark /= action.split_ratio
            position.adverse /= action.split_ratio
            position.favorable /= action.split_ratio
            position.dividend_per_share /= action.split_ratio
            if fractional > 1e-9:
                proceeds = fractional * action.cash_in_lieu_price
                self.cash += proceeds
                position.sell_value += proceeds
                position.sold += fractional
            if not position.shares:
                self._close(action.symbol, position, stamp, "cash_in_lieu")
                return
        if action.cash_dividend:
            dividend = position.shares * action.cash_dividend
            position.distributions += dividend
            position.dividend_per_share += action.cash_dividend
            self.receivables[action.pay_date or action.day] += dividend
            position.mark = max(0, position.mark - action.cash_dividend)
            position.stop = max(0, position.stop - action.cash_dividend)

    def settle_distributions(self, day):
        for payable in [payable for payable in self.receivables if payable <= day]:
            self.cash += self.receivables.pop(payable)
