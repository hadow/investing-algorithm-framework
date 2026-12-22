"""公司行动的生效事件和单位转换。这里只处理已有数量，不创建或撮合订单。"""

from dataclasses import dataclass, field, replace
from datetime import date, datetime
from math import floor

from ...market_data import CorporateAction


@dataclass(frozen=True)
class ActionEvent:
    at: datetime
    action: CorporateAction

    def price(self, value):
        # 现金股息按拆分后每股计。日历事件只在除权日开盘后生效。
        return value / self.action.split_ratio - self.action.cash_dividend

    def adjust(self, bar):
        if bar.symbol != self.action.symbol or bar.end > self.at:
            return bar
        return replace(
            bar, open=self.price(bar.open), high=self.price(bar.high),
            low=self.price(bar.low), close=self.price(bar.close),
            volume=None if bar.volume is None else bar.volume * self.action.split_ratio,
            available_at=max(bar.available_at, self.at),
        )


@dataclass(frozen=True)
class Pending:
    remaining: int
    price: float


@dataclass
class ActionState:
    """单标的公司行动快照。应收按除息日分开，交给后续共享账本消费。"""

    symbol: str
    shares: int
    stop: float | None = None
    pending: tuple[Pending, ...] = ()
    receivables: dict[date, tuple[date | None, float]] = field(default_factory=dict)
    applied: set[date] = field(default_factory=set)

    def apply(self, event):
        """返回待入账的碎股现金，重复事件不产生任何现金流。"""
        action = event.action
        if action.symbol != self.symbol:
            raise ValueError("公司行动标的不符")
        if action.day in self.applied:
            return 0.0
        ratio = action.split_ratio
        total = self.shares * ratio
        shares = floor(total + 1e-9)
        fraction = max(0.0, total - shares)
        if fraction > 1e-9 and action.cash_in_lieu_price is None:
            raise ValueError("缺少碎股现金补偿价格")
        self.shares = shares
        if self.stop is not None:
            self.stop = event.price(self.stop)
        self.pending = tuple(
            Pending(quantity, event.price(order.price))
            for order in self.pending
            if (quantity := floor(order.remaining * ratio + 1e-9)) > 0
        )
        if shares and action.cash_dividend:
            self.receivables[action.day] = (action.pay_date, shares * action.cash_dividend)
        self.applied.add(action.day)
        return fraction * (action.cash_in_lieu_price or 0.0)

    def settle(self, day):
        """只返回本次到期的现金增量。支付日不明的应收保留，不提前入账。"""
        due = [key for key, (pay, _) in self.receivables.items()
               if pay is not None and pay <= day]
        return sum(self.receivables.pop(key)[1] for key in due)
