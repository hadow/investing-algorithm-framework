"""港股模拟券商接口。每次写委托前核实账户归属和可卖数量。"""

from datetime import timezone
from decimal import Decimal
from math import isfinite

from investing_algorithm_framework.infrastructure.longbridge import sdk

from .market import Bar, HK, buckets


PAPER_CHANNEL = "lb_papertrading"
TERMINAL = {"Filled", "Rejected", "Canceled", "Expired", "PartialWithdrawal"}


def enum_name(value):
    return str(value).rsplit(".", 1)[-1]


def order_status(value):
    return enum_name(value).removesuffix("Status")


def utc(stamp):
    # SDK 时间戳依照运行主机本地时区返回；带时区值通过相同路径转换。
    return stamp.astimezone(timezone.utc)


def board_lots(quote, symbols):
    result = {r.symbol: int(r.lot_size) for r in quote.static_info(list(symbols))
              if r.currency == "HKD" and r.exchange == "SEHK" and r.lot_size > 0}
    if result.keys() != set(symbols):
        raise ValueError("Longbridge did not return HKD board lots for every selected symbol")
    return result


def candles_to_bars(data, symbol, sessions, span, now):
    expected = {start: (end, shortened) for session in sessions.values()
                for start, end, shortened in buckets(session, span) if end <= now}
    bars = {}
    for row in data:
        start = utc(row.timestamp)
        if start not in expected:
            continue
        end, shortened = expected[start]
        prices = tuple(float(getattr(row, field)) for field in ("open", "high", "low", "close", "volume"))
        o, h, low, c, volume = prices
        if not all(isfinite(p) for p in prices) or not (0 < low <= min(o, c) <= max(o, c) <= h and volume >= 0):
            raise ValueError(f"Invalid candle for {symbol} at {start}")
        bar = Bar(symbol, start, end, *prices, shortened)
        if start in bars and bars[start] != bar:
            raise ValueError(f"Conflicting candles for {symbol} at {start}")
        bars[start] = bar
    return sorted(bars.values(), key=lambda bar: bar.start)


def cash_hkd(balances):
    cash = [float(row.available_cash) for group in balances for row in group.cash_infos
            if row.currency == "HKD"]
    if len(cash) != 1 or not isfinite(cash[0]):
        raise RuntimeError("Cannot determine unambiguous Longbridge HKD available cash")
    return max(0, cash[0])


class HKPaperBroker:
    def __init__(self, client):
        self.client = client
        self.api = sdk()

    def positions(self):
        channels = self.client.trade.stock_positions().channels
        if not channels or {r.account_channel for r in channels} != {PAPER_CHANNEL}:
            raise RuntimeError("OAuth account not verified as lb_papertrading; broker writes locked")
        positions = {}
        for channel in channels:
            for position in channel.positions:
                if position.symbol in positions:
                    raise RuntimeError("Ambiguous broker position")
                positions[position.symbol] = position
        return positions

    def cash(self):
        return cash_hkd(self.client.trade.account_balance("HKD"))

    def orders(self):
        return list(self.client.trade.today_orders(market=self.api.Market.HK))

    def active_account(self):
        if not (self.client.paper and self.client.trading_enabled):
            raise RuntimeError("Broker writes disabled")
        return self.positions()

    def submit(self, request):
        positions = self.active_account()
        symbol, shares, kind = request["symbol"], request["quantity"], request["kind"]
        if not symbol.endswith(".HK") or type(shares) is not int or shares <= 0:
            raise ValueError("Only positive whole shares of Hong Kong stocks are supported")
        position = positions.get(symbol)
        if kind == "entry" and position and position.quantity != 0:
            raise RuntimeError("Entry blocked by existing broker holding")
        if kind != "entry" and (position is None or position.available_quantity < shares):
            raise RuntimeError("Sell blocked by broker available quantity")
        if any(order.symbol == symbol and order_status(order.status) not in TERMINAL
               for order in self.orders()):
            raise RuntimeError("Broker has a working order for this symbol")
        order_type = {"entry": self.api.OrderType.ELO, "protect": self.api.OrderType.MIT,
                      "exit": self.api.OrderType.MO, "odd_exit": self.api.OrderType.ODD}[kind]
        params = {}
        if kind in {"entry", "odd_exit"}:
            params["submitted_price"] = Decimal(str(request["price"]))
        if kind == "protect":
            params["trigger_price"] = Decimal(str(request["price"]))
        return self.client.trade.submit_order(
            symbol=symbol, order_type=order_type,
            side=self.api.OrderSide.Buy if kind == "entry" else self.api.OrderSide.Sell,
            submitted_quantity=Decimal(shares), time_in_force=self.api.TimeInForceType.Day,
            remark=request["id"], client_request_id=request["id"], **params,
        )

    def cancel(self, order_id):
        self.active_account()
        self.client.trade.cancel_order(order_id)

    def history(self, order_id):
        return self.client.trade.order_detail(order_id)
