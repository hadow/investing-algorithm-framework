"""Cash US equity orders through Longbridge's official SDK."""

from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from uuid import NAMESPACE_URL, uuid5

from investing_algorithm_framework.domain import (
    OperationalException,
    Order,
    OrderExecutor,
    OrderSide,
    OrderStatus,
    OrderType,
)
from investing_algorithm_framework.infrastructure.longbridge import (
    sdk,
    submission_marker,
    us_symbol,
)
from investing_algorithm_framework.infrastructure.longbridge.runtime import (
    atomic_json,
)


def update_order(order, detail):
    """Keep non-terminal broker states OPEN, including pending cancellation."""
    api = sdk()
    statuses = [
        (api.OrderStatus.Filled, OrderStatus.CLOSED.value),
        (api.OrderStatus.Canceled, OrderStatus.CANCELED.value),
        (api.OrderStatus.PartialWithdrawal, OrderStatus.CANCELED.value),
        (api.OrderStatus.Expired, OrderStatus.EXPIRED.value),
        (api.OrderStatus.Rejected, OrderStatus.REJECTED.value),
    ]
    if detail.status == api.OrderStatus.Unknown:
        raise OperationalException(
            "Longbridge returned an unknown order status"
        )
    if (
        order.external_id is not None
        and str(detail.order_id) != str(order.external_id)
    ):
        raise OperationalException("Longbridge returned another order ID")
    data = order.to_dict()
    data["metadata"] = dict(order.metadata or {})
    order = Order.from_dict(data)
    if detail.status in (
        api.OrderStatus.WaitToCancel, api.OrderStatus.PendingCancel,
    ):
        order.metadata["longbridge_cancel_pending"] = True
    else:
        order.metadata.pop("longbridge_cancel_pending", None)
    previous_filled = Decimal(str(order.filled or 0))
    filled = detail.executed_quantity
    if filled < previous_filled:
        raise OperationalException("Longbridge fill quantity moved backwards")
    if filled > previous_filled:
        if detail.executed_price is None:
            raise OperationalException(
                "Longbridge fill has no execution price"
            )
        notional = filled * detail.executed_price
        previous_notional = Decimal(
            order.metadata.get("longbridge_executed_notional", "0")
        )
        # IAF books each fill delta; the broker reports a cumulative VWAP.
        order.price = float(
            (notional - previous_notional) / (filled - previous_filled)
        )
        order.metadata["longbridge_executed_notional"] = str(notional)
    order.external_id = detail.order_id
    order.status = next(
        (status for external, status in statuses if detail.status == external),
        OrderStatus.OPEN.value,
    )
    order.filled = float(detail.executed_quantity)
    order.remaining = float(detail.quantity - detail.executed_quantity)
    charges = detail.charge_detail
    if charges is not None:
        if charges.currency != order.trading_symbol:
            raise OperationalException("Unexpected Longbridge fee currency")
        order.order_fee = float(charges.total_amount)
        order.order_fee_currency = charges.currency
    order.updated_at = detail.updated_at or order.updated_at
    return order


class LongbridgeOrderExecutor(OrderExecutor):
    def __init__(
        self, client, priority=1, *, paper_stop_orders=False,
        paper_stop_buy_day_only=False, paper_short_orders=False,
    ):
        super().__init__(priority=priority)
        self.client = client
        self.paper_stop_orders = paper_stop_orders
        self.paper_stop_buy_day_only = paper_stop_buy_day_only
        self.paper_short_orders = paper_short_orders

    def supports_market(self, market):
        return market.upper() == "LONGBRIDGE"

    def execute_order(self, portfolio, order, market_credential):
        if not self.client.trading_enabled:
            raise OperationalException("Longbridge trading is disabled")
        if portfolio.trading_symbol != "USD":
            raise OperationalException("Phase one requires a USD portfolio")
        symbol = us_symbol(order.get_symbol())
        side = OrderSide.from_value(order.order_side)
        kind = OrderType.from_value(order.order_type)
        if side not in (OrderSide.BUY, OrderSide.SELL):
            raise OperationalException("Phase one supports long-only BUY/SELL")
        conditional = (
            kind == OrderType.STOP and self.paper_stop_orders
            and self.client.paper
        )
        if kind not in (OrderType.LIMIT, OrderType.MARKET) and not conditional:
            raise OperationalException(
                "Phase one supports LIMIT/MARKET orders"
            )
        quantity = Decimal(str(order.amount))
        if (
            not quantity.is_finite()
            or quantity <= 0
            or quantity != quantity.to_integral_value()
        ):
            raise OperationalException(
                "Longbridge requires positive whole shares"
            )
        api = sdk()
        kwargs = {}
        broker_type = api.OrderType.MO
        time_in_force = api.TimeInForceType.Day
        if kind == OrderType.LIMIT:
            broker_type = api.OrderType.LO
            price = Decimal(str(order.price))
            if not price.is_finite() or price <= 0:
                raise OperationalException(
                    "A positive limit price is required"
                )
            kwargs["submitted_price"] = price
        effect = (order.metadata or {}).get("paper_short_effect")
        if effect is not None:
            # 只允许显式启用的模拟盘美股卖空或回补。普通卖出仍走原有可售股数检查。
            if (self.client.paper is not True or self.paper_short_orders is not True
                    or effect not in ("open", "cover")
                    or (effect == "open" and (side != OrderSide.SELL or kind != OrderType.LIMIT))
                    or (effect == "cover" and (side != OrderSide.BUY or conditional))):
                raise OperationalException("Invalid paper short order")
            positions = self.client.trade.stock_positions([symbol])
            holdings = [p.quantity for c in positions.channels
                        for p in c.positions if p.symbol == symbol and p.quantity]
            if effect == "open" and holdings:
                raise OperationalException("Short entry requires a flat position")
            if effect == "cover" and (len(holdings) != 1 or holdings[0] > -quantity):
                raise OperationalException("Insufficient short position")
        elif side == OrderSide.SELL:
            positions = self.client.trade.stock_positions([symbol])
            available = sum(
                p.available_quantity
                for channel in positions.channels
                for p in channel.positions
                if p.symbol == symbol
            )
            if available < quantity:
                raise OperationalException("Insufficient sellable shares")
        if conditional:
            from ..longbridge.execution import is_tradable_quote

            trigger = Decimal(str(order.get_stop_price() or 0))
            if not trigger.is_finite() or trigger <= 0:
                raise OperationalException(
                    "A positive stop trigger price is required"
                )
            quote = self.client.get_quote(symbol)
            latest = Decimal(str(quote.last_done or 0))
            # MIT 按提交时触发价相对最新成交价的位置决定方向。越过后再挂，
            # 会把突破买单变成回落买单，或把保护卖单变成反弹卖单。
            if (
                not is_tradable_quote(quote, datetime.now(timezone.utc))
                or not latest.is_finite() or latest <= 0
                or (side == OrderSide.BUY and trigger <= latest)
                or (side == OrderSide.SELL and trigger >= latest)
            ):
                raise OperationalException(
                    "Longbridge STOP requires a fresh quote on the correct side"
                )
            kwargs["trigger_price"] = trigger
            broker_type = api.OrderType.MIT
            # 轮动组合的买单当天有效。保护卖单需跨日保留，避免程序离线时仓位失去保护。
            if side == OrderSide.SELL or not self.paper_stop_buy_day_only:
                time_in_force = api.TimeInForceType.GoodTilCanceled
        marker = submission_marker(self.config, symbol)
        request_id = str(
            uuid5(
                NAMESPACE_URL,
                f"iaf:{portfolio.id}:{order.id}:"
                f"{order.created_at.isoformat()}",
            )
        )
        try:
            handle = marker.open("x")
        except FileExistsError as exc:
            raise OperationalException(
                f"Unreconciled Longbridge submission: {marker}. "
                "Check broker orders before recovering this marker."
            ) from exc
        record = {
            "symbol": symbol,
            "request_id": request_id,
            "side": side.value,
            "quantity": str(quantity),
            "created_at": order.created_at.isoformat(),
            "local_order_id": order.id,
            "portfolio_id": portfolio.id,
            "broker_environment": "paper" if self.client.paper else "live",
        }
        with handle:
            json.dump(record, handle)
            handle.flush()
            os.fsync(handle.fileno())
        broker_side = (
            api.OrderSide.Buy if side == OrderSide.BUY else api.OrderSide.Sell
        )
        try:
            response = self.client.trade.submit_order(
                symbol=symbol,
                order_type=broker_type,
                side=broker_side,
                submitted_quantity=quantity,
                time_in_force=time_in_force,
                outside_rth=api.OutsideRTH.RTHOnly,
                remark="IAF strategy",
                client_request_id=request_id,
                **kwargs,
            )
            if not response.order_id:
                raise OperationalException("Longbridge returned no order ID")
            record["order_id"] = response.order_id
            atomic_json(marker, record)
        except Exception:
            self.client.__dict__.setdefault("entry_blockers", []).append(
                f"Unreconciled Longbridge submission for {symbol}"
            )
            raise

        # Preserve acceptance independently of subsequent order-detail calls.
        order.external_id = record["order_id"]
        order.status = OrderStatus.OPEN.value
        order.filled = 0
        order.remaining = order.amount
        return order

    def cancel_order(self, portfolio, order, market_credential):
        if not self.client.trading_enabled:
            raise OperationalException("Longbridge trading is disabled")
        if order.metadata.get("longbridge_cancel_pending"):
            return order
        self.client.trade.cancel_order(str(order.external_id))
        # Cancel API acknowledges a request; only order_detail confirms it.
        return update_order(
            order, self.client.trade.order_detail(str(order.external_id))
        )
