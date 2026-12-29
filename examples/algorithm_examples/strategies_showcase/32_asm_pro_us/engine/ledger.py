"""离线美元共享账本。只有已接受的本地成交回报能改变持股和交易现金。"""

from dataclasses import asdict, dataclass, replace
from datetime import datetime
from math import floor, fsum, isfinite

from ..data.actions import ActionState
from ..strategy.space import Levels


@dataclass
class Order:
    id: str
    symbol: str
    side: str
    quantity: int
    created: datetime
    signal_at: datetime
    reason: str
    entry_id: str
    levels: Levels | None = None
    equity: float = 0.0
    cash: float = 0.0
    risk: float = 0.0
    filled: int = 0
    value: float = 0.0
    fees: float = 0.0
    status: str = "working"
    first_quote: datetime | None = None
    minimum_shares: int = 0

    @property
    def remaining(self):
        return self.quantity - self.filled

    @property
    def opening(self):
        return self.id == self.entry_id

    @property
    def direction(self):
        return 1 if (self.side == "buy") == self.opening else -1

    def payload(self):
        data = asdict(self)
        if not self.minimum_shares:
            data.pop("minimum_shares")
        if self.levels and self.levels.direction == 1:
            data["levels"].pop("direction")
        return data


@dataclass(frozen=True)
class Report:
    id: str
    order_id: str
    at: datetime
    status: str
    quantity: int = 0
    price: float = 0.0


@dataclass
class Position:
    entry_id: str
    signal_at: datetime
    opened: datetime
    shares: int
    original: int
    average: float
    mark: float
    stop: float
    target: float
    first: float
    tp1_sold: int = 0
    tp2_sold: int = 0
    first_at: datetime | None = None
    direction: int = 1

    @property
    def signed_shares(self):
        return self.direction * self.shares

    def payload(self):
        data = asdict(self)
        if self.direction == 1:
            data.pop("direction")
        return data


class Ledger:
    def __init__(self, config, *, strategy="asm_pro_us", order_fee=None, lot=1):
        if not strategy or type(lot) is not int or lot < 1:
            raise ValueError("策略标识或交易单位无效")
        self.config = config
        self.strategy = strategy
        self.order_fee = order_fee
        self.lot = lot
        self.cash = self.reference = config.risk.capital
        self.fees = 0.0
        self.realized = 0.0
        self.dividends = 0.0
        self.positions = {}
        self.working = {}
        self.orders = {}
        self.reports = {}
        self.entries = set()
        self.actions = {}
        self.locked = False
        self.stale = set()
        self.day = None
        self.last_report = None
        self.log = []

    @property
    def frozen(self):
        return fsum(o.cash for o in self.working.values())

    @property
    def available(self):
        return self.cash - self.collateral - self.frozen

    @property
    def collateral(self):
        # 同时锁定卖空所得和等额自有资金，空头浮亏额外扣减可用资金。
        return fsum((p.average + max(p.mark, p.average)) * p.shares
                    for p in self.positions.values() if p.direction < 0)

    @property
    def receivable(self):
        return fsum(amount for state in self.actions.values()
                    for _, amount in state.receivables.values())

    @property
    def equity(self):
        return fsum([self.cash, self.receivable,
                     *(p.mark * p.signed_shares for p in self.positions.values())])

    @property
    def occupied(self):
        return set(self.positions) | set(self.working)

    def position_risk(self, position):
        """按剩余股数和当前保护价计算本金计划损失，不用锁定利润抵消其他仓位。"""
        p = position
        if not all(isfinite(v) and v > 0 for v in (p.average, p.stop)):
            raise ValueError("持仓缺少有效成本或保护价")
        if self.order_fee is None:
            fees = (p.average + p.stop) * p.shares * self.config.fee_bps / 10000
        else:
            fees = (self.order_fee("buy" if p.direction == 1 else "sell", p.average, p.shares)
                    + self.order_fee("sell" if p.direction == 1 else "buy", p.stop, p.shares))
        if not isfinite(fees) or fees < 0:
            raise ValueError("持仓费用无效")
        return max(0.0, (p.average - p.stop) * p.signed_shares + fees)

    def portfolio(self, order=None):
        """复核整笔买入时只剔除本单及其已成交部分，其他冻结一直保留到终态。"""
        limits = self.config.risk
        if limits.max_portfolio_risk is None:
            return {}
        held = [p for p in self.positions.values() if not order or p.entry_id != order.id]
        pending = [o for o in self.working.values() if o.opening and o is not order]
        capital = max(0.0, min(self.equity, limits.capital))
        budget = capital * limits.max_portfolio_risk
        used = fsum(self.position_risk(p) for p in held)
        frozen = fsum(o.risk for o in pending)
        principal = fsum(p.average * p.shares for p in held)
        cash = min(self.cash - self.collateral + (order.value + order.fees if order else 0),
                   limits.capital - principal) - fsum(o.cash for o in pending)
        return dict(portfolio_budget=budget, position_risk=used, pending_risk=frozen,
                    remaining_risk=max(0.0, budget - used - frozen),
                    entry_cash=max(0.0, cash))

    def lot_for(self, symbol):
        return self.lot

    def entry_review(self, levels, equity, *, order=None, quote=None, cash=None, symbol=None,
                     cap=None):
        """下单前和报价到达时共用现金、市值、单笔风险及组合风险复核。"""
        available = self.available + (order.cash + order.value + order.fees if order else 0)
        state = self.portfolio(order)
        if state:
            equity = min(equity, self.equity, self.config.risk.capital)
            available = min(available, state["entry_cash"])
        if cash is not None:
            available = min(available, cash)
        lot = self.lot_for(order.symbol if order else symbol)
        review = levels.review(self.config, equity, available, lot=lot,
                               order_fee=self.order_fee, quote=quote,
                               cap=order.quantity if order else cap,
                               risk_budget=state.get("remaining_risk"))
        # 送单前券商可用现金可能比账本更低。部分成交后不强制补齐或卖出。
        if order and not order.filled and review.shares:
            rule = getattr(self.config.risk, "allocation", None)
            if (review.shares < order.minimum_shares
                    or (rule and rule.strict_minimum
                        and review.price * review.shares + 1e-8 < order.equity * rule.min_weight)):
                return replace(review, shares=0, reason="allocation_minimum")
        return review

    def snapshot(self):
        floating = fsum((p.mark - p.average) * p.signed_shares for p in self.positions.values())
        return dict(cash=self.cash, available=self.available, frozen=self.frozen,
                    reserved_risk=fsum(o.risk for o in self.working.values()),
                    receivable=self.receivable, equity=self.equity, fees=self.fees,
                    realized_gross=self.realized, unrealized=floating, dividends=self.dividends,
                    reference=self.reference, locked=self.locked, stale=sorted(self.stale),
                    marks={s: p.mark for s, p in self.positions.items()},
                    positions={s: p.signed_shares for s, p in self.positions.items()},
                    **({"short_collateral": self.collateral} if self.collateral else {}), **self.portfolio())

    def record(self, at, kind, order=None, **data):
        if order:
            data.update(order_id=order.id, symbol=order.symbol, side=order.side,
                        signal_at=order.signal_at.isoformat(), entry_id=order.entry_id,
                        reason=order.reason, quantity=order.quantity, filled=order.filled,
                        reserved_cash=order.cash, reserved_risk=order.risk)
        self.log.append(dict(at=at.isoformat(), kind=kind, **data))

    def session(self, session, events=()):
        if self.day and session.date <= self.day:
            raise ValueError("交易日不能回退或重复开启")
        self.day, self.reference, self.locked = session.date, self.equity, False
        for event in events:
            self.apply_action(event)
        for symbol, state in self.actions.items():
            paid = state.settle(self.day)
            if paid:
                self.cash += paid
                self.record(session.open, "payment", symbol=symbol, amount=paid)
        self.record(session.open, "session", account=self.snapshot())

    def apply_action(self, event):
        action = event.action
        symbol = action.symbol
        state = self.actions.setdefault(symbol, ActionState(symbol, 0))
        if action.day in state.applied:
            return
        p = self.positions.get(symbol)
        state.shares = p.shares if p else 0
        state.stop = p.stop if p else None
        cash = state.apply(event)
        if p and p.direction == -1:
            cash = -cash
            if action.day in state.receivables:
                pay, amount = state.receivables[action.day]
                state.receivables[action.day] = (pay, -amount)
        self.cash += cash
        # 入场单仅当日有效。跨日退出先撤旧单位，再按调整后的可售数量重建。
        order = self.working.get(symbol)
        if order:
            self.cancel(order, event.at, "corporate_action")
        if p:
            ratio = action.split_ratio
            # 成本只随拆股换算。已挂出的两个目标和保护价都要按除权价同步转换。
            self.realized += cash - (p.shares - state.shares / ratio) * p.average * p.direction
            self.dividends += state.shares * action.cash_dividend * p.direction
            p.shares, p.stop = state.shares, state.stop
            p.original = floor(p.original * ratio + 1e-9)
            p.tp1_sold = floor(p.tp1_sold * ratio + 1e-9)
            p.tp2_sold = floor(p.tp2_sold * ratio + 1e-9)
            p.average /= ratio
            p.first = event.price(p.first)
            p.mark, p.target = event.price(p.mark), event.price(p.target)
            if not p.shares:
                del self.positions[symbol]
                self.stale.discard(symbol)
            elif order and not order.opening:
                count = (min(p.shares, floor(order.remaining * ratio + 1e-9))
                         if order.reason == "slippage_trim" else p.shares)
                if count:
                    self.exit(symbol, event.at, order.reason, count)
        self.record(event.at, "action", symbol=symbol, fraction_cash=cash,
                    split=action.split_ratio, dividend=action.cash_dividend, account=self.snapshot())

    def guard(self, at):
        if not self.locked and self.equity <= self.reference * (1 - self.config.risk.max_daily_loss):
            self.locked = True
            self.record(at, "loss_lock", equity=self.equity, reference=self.reference)
        if self.locked or self.stale:
            self.cancel_entries(at, "loss_lock" if self.locked else "stale_mark")

    def mark(self, at, prices):
        before = self.stale
        self.stale = set(self.positions) - prices.keys()
        for symbol, p in self.positions.items():
            if symbol in prices:
                price = prices[symbol]
                if not isfinite(price) or price <= 0:
                    raise ValueError("持仓估值无效")
                p.mark = price
        if self.stale != before:
            self.record(at, "stale_mark" if self.stale else "marks_restored",
                        symbols=sorted(self.stale))
        self.guard(at)

    def _new(self, symbol, side, quantity, at, signal_at, reason, entry_id=None, **values):
        if type(quantity) is not int or quantity <= 0 or symbol in self.working:
            raise ValueError("订单数量或未结状态无效")
        key = f"{self.strategy}/{len(self.orders) + 1}"
        order = Order(key, symbol, side, quantity, at, signal_at, reason, entry_id or key, **values)
        self.orders[key] = self.working[symbol] = order
        self.record(at, "order", order)
        return order

    def reserve_ranked(self, candidates, at, equity):
        """先冻结同批需求，再逐笔复核。旧配置和旧研究仍调用各自的 reserve。"""
        from .allocation import plan_batch, review_pending

        candidates = list(candidates)
        plans = plan_batch(self, candidates, at, equity)
        rejected = []
        for candidate in candidates:
            plan = plans.get(candidate.symbol)
            order = self.reserve(candidate, at, equity, plan=plan)
            if not order and plan and plan.minimum and plan.target >= plan.minimum:
                rejected.append((candidate, plan))
            yield candidate, order
        review_pending(self, at, rejected, equity)

    def reserve(self, candidate, at, equity, *, plan=None):
        symbol = candidate.symbol
        if (symbol, candidate.end) in self.entries:
            return None
        if candidate.end > at or (self.last_report and at < self.last_report):
            raise ValueError("不能使用未来候选或回溯入场")
        reason = ""
        if candidate.levels.direction == -1 and not getattr(self.config, "allow_short", False):
            reason = "short_disabled"
        elif self.locked or self.stale:
            reason = "loss_lock" if self.locked else "stale_mark"
        elif symbol in self.occupied:
            reason = "occupied"
        elif (self.config.risk.max_open_positions is not None
              and len(self.occupied) >= self.config.risk.max_open_positions):
            reason = "position_limit"
        else:
            if self.config.risk.max_portfolio_risk is not None:
                equity = min(equity, self.equity, self.config.risk.capital)
            if plan is None and getattr(self.config.risk, "allocation", None):
                # 单一候选入口同样遵守已配置的上限，不能绕过批量预算。
                from .allocation import plan_batch

                plan = plan_batch(self, [candidate], at, equity).get(symbol)
            options = {"cap": plan.shares} if plan else {}
            review = self.entry_review(candidate.levels, equity, symbol=symbol, **options)
            reason = review.reason
            if (plan and reason in ("", "no_capacity")
                    and (not plan.shares or review.shares < plan.minimum)):
                reason = "allocation_minimum"
            if reason == "no_capacity" and self.config.risk.max_portfolio_risk is not None:
                state = self.portfolio()
                if state["remaining_risk"] < review.space.risk * self.lot_for(symbol):
                    reason = "portfolio_risk_limit"
                elif state["entry_cash"] < review.space.entry_cost:
                    reason = "insufficient_cash"
        if reason:
            self.record(at, "risk_rejected", symbol=symbol, signal_at=candidate.end.isoformat(),
                        reason=reason, **({"allocation": asdict(plan)} if plan else {}),
                        **self.portfolio())
            return None
        self.record(at, "intent", symbol=symbol, signal_at=candidate.end.isoformat(),
                    equity=equity, budget=equity * self.config.risk.risk_per_trade,
                    entry=candidate.levels.entry, stop=candidate.levels.stop,
                    target=candidate.levels.target, cap=review.shares,
                    planned_risk=review.space.order_risk, planned_cash=review.space.entry_cost,
                    **({"allocation": asdict(plan)} if plan else {}), **self.portfolio())
        self.entries.add((symbol, candidate.end))
        side = "buy" if candidate.levels.direction == 1 else "sell"
        return self._new(symbol, side, review.shares, at, candidate.end, "entry",
                         levels=candidate.levels, equity=equity,
                         minimum_shares=plan.minimum if plan else 0,
                         cash=review.space.entry_cost, risk=review.space.order_risk)

    def exit(self, symbol, at, reason, quantity=None):
        old = self.working.get(symbol)
        p = self.positions.get(symbol)
        if p is None:
            # 旧买单尚无成交时只撤销本地余单，不能凭计划数量创建卖单。
            if old and old.opening:
                self.cancel(old, at, "replaced_by_exit")
            return None
        quantity = p.shares if quantity is None else quantity
        if type(quantity) is not int or not 0 < quantity <= p.shares:
            raise ValueError("卖出数量超过可售股数或无效")
        if old:
            if not old.opening and old.remaining == p.shares and quantity < p.shares:
                return old
            if not old.opening and old.remaining == quantity and old.reason == reason:
                return old
            self.cancel(old, at, "replaced_by_exit")
        return self._new(symbol, "sell" if p.direction == 1 else "buy", quantity, at,
                         p.signal_at, reason, p.entry_id)

    def cancel_entries(self, at, reason, status="cancelled"):
        for order in list(self.working.values()):
            if order.opening:
                self.cancel(order, at, reason, status)

    def cancel(self, order, at, reason, status="cancelled"):
        self.update(Report(f"{order.id}/{status}", order.id, at, status), cause=reason)

    def fee_increment(self, order, quantity, price):
        if self.order_fee is None:
            return price * quantity * self.config.fee_bps / 10000
        # 部分成交按整单累计金额计算费用差额，最低佣金只计一次。
        count = order.filled + quantity
        average = (order.value + price * quantity) / count
        total = self.order_fee(order.side, average, count)
        if not isfinite(total) or total < 0:
            raise ValueError("整单费用无效")
        return total - order.fees

    def update(self, report, *, cause=""):
        seen = self.reports.get(report.id)
        if seen is not None:
            if report != seen:
                raise ValueError("相同事件编号的回报冲突")
            return False
        order = self.orders.get(report.order_id)
        if order is None or self.working.get(order.symbol) is not order:
            raise ValueError("非本策略订单或订单已终结")
        if report.at < order.created or (self.last_report and report.at < self.last_report):
            raise ValueError("回报时间倒退")
        qty, price = report.quantity, report.price
        if report.status == "fill":
            if (type(qty) is not int or not 0 < qty <= order.remaining
                    or not isfinite(price) or price <= 0):
                raise ValueError("无效成交数量或价格")
            fee = self.fee_increment(order, qty, price)
            self._fill(order, report, fee)
            order.status = "partial" if order.remaining else "filled"
        elif report.status in ("cancelled", "expired", "rejected", "timeout") and not qty and not price:
            order.status = report.status
            fee = 0
        else:
            raise ValueError("未知或冲突的订单回报")
        if order.status != "partial":
            del self.working[order.symbol]
            order.cash = order.risk = 0.0
        self.last_report = report.at
        self.reports[report.id] = report
        self.record(report.at, report.status, order, event_id=report.id, cause=cause,
                    fill_qty=qty, price=price, fee=fee, account=self.snapshot())
        if qty:
            self.guard(report.at)
        return True

    def _fill(self, order, report, fee, *, confirmed=False):
        symbol, qty, price = order.symbol, report.quantity, report.price
        p = self.positions.get(symbol)
        value = qty * price
        if order.opening:
            if order.levels.direction != order.direction:
                raise ValueError("入场方向与订单不一致")
            if not confirmed and (self.locked or self.stale or value + fee > self.available + order.cash + 1e-8):
                raise ValueError("禁止透支、使用其他订单冻结资金或增加已锁风险")
            if p is None:
                p = Position(order.id, order.signal_at, report.at, 0, 0, price, price,
                             order.levels.stop, order.levels.target, 2 * price - order.levels.stop,
                             direction=order.direction)
                self.positions[symbol] = p
            if p.entry_id != order.id:
                raise ValueError("不允许同标的加仓")
            p.average = (order.value + value) / (order.filled + qty)
            p.first = 2 * p.average - order.levels.stop
            limits = getattr(self.config, "overnight_limits", None)
            if p.direction == 1 and limits and limits.trail == "runner":
                # 买入复核仍使用原结构目标。每次实际成交后用累计均价和初始止损重算 2R。
                p.target = p.average + 2 * (p.first - p.average)
            p.original += qty
            p.shares += qty
            p.mark = price
            order.cash = max(0, order.cash - value - fee)
            order.risk *= (order.remaining - qty) / order.remaining
            self.cash -= order.direction * value + fee
        else:
            if (p is None or qty > p.shares or p.direction != order.direction or p.entry_id != order.entry_id
                    or (not confirmed and p.direction == 1 and self.available + value < fee)):
                raise ValueError("平仓超过自有持仓、方向不符或费用超过可用现金")
            self.cash += p.direction * value - fee
            self.realized += p.direction * qty * (price - p.average)
            p.shares -= qty
            if order.reason == "tp1":
                p.tp1_sold += qty
                p.first_at = p.first_at or report.at
            elif order.reason == "tp2":
                p.tp2_sold += qty
            if not p.shares:
                del self.positions[symbol]
                self.stale.discard(symbol)
        order.filled += qty
        order.value += value
        order.fees += fee
        self.fees += fee
