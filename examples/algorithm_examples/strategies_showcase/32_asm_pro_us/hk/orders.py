"""仅处理本策略港股模拟委托。委托编号、资金、持仓和撤单归属均在此边界核验。"""

from decimal import Decimal
from math import isfinite
from types import SimpleNamespace
from uuid import uuid4

from investing_algorithm_framework.infrastructure.longbridge import sdk

from ..broker.data import RecoveryError
from ..broker.orders import BrokerBook, Router
from ..broker.recovery import latest, rollover
from ..engine.execution import Execution
from ..market import MINUTE
from ..data.quotes import now_utc
from .data import broker, build, digest
from .market import check_price, security


class HKBook(BrokerBook):
    strategy_name = "asm_pro_hk_paper"

    def __init__(self, config, folder, session, lots, account):
        self.lots = lots
        if (config.calendar != "XHKG" or set(lots) != {*config.universe.symbols, config.universe.benchmark}
                or not account or any(type(q) is not int or q < 1 for q in lots.values())):
            raise RecoveryError("港股账本参数不符")
        super().__init__(config, folder, session, binding=dict(
            calendar="XHKG", currency="HKD", lots=lots, account=account))
        self.order_fee = config.order_fee
        for symbol in self.occupied | set(self.deferred):
            self.lot_for(symbol)
        for order in self.orders.values():
            if not order.id.startswith(self.strategy + "/") or order.quantity % self.lot_for(order.symbol):
                raise RecoveryError("港股历史委托归属或股数无效")

    def lot_for(self, symbol):
        if security(symbol) not in self.config.universe.symbols:
            raise RecoveryError("港股代码不在指定普通股名单内")
        return self.lots[symbol]


class HKRouter(Router):
    def __init__(self, client, book, session, clock=now_utc):
        if (client.paper is not True or client.trading_enabled is not False
                or not isinstance(book, HKBook) or book.day != session.date):
            raise RecoveryError("港股只允许从关闭写入的模拟环境启动")
        self.client, self.book, self.session, self.clock = client, book, session, clock
        self.broker = broker.HKPaperBroker(client)
        self.portfolio = SimpleNamespace(id="asm-hk-paper", trading_symbol="HKD")
        self.execution = Execution(book)
        self.forbidden = set()

    def refresh(self):
        positions = self.broker.positions()
        known = {r.get("external"): self.book.orders[k].symbol for k, r in self.book.remote.items()
                 if r.get("external") and self.book.orders[k].status in ("working", "partial")}
        self.forbidden = {s for s, p in positions.items() if s.endswith(".HK") and p.quantity
                          and s not in self.book.positions}
        for s, p in self.book.positions.items():
            if s not in positions or positions[s].quantity != p.shares:
                self.forbidden.add(s)
        for row in self.broker.orders():
            if (broker.order_status(row.status) not in broker.TERMINAL
                    and known.get(str(row.order_id)) != row.symbol):
                self.forbidden.add(row.symbol)
        if self.forbidden & self.book.occupied:
            raise RecoveryError("港股自有标的持仓或活动委托无法核对")
        return self.broker.cash()

    def _verify_detail(self, detail, rec):
        if (detail.currency != "HKD" or not rec["tag"].startswith("ASMHK-")
                or detail.remark != rec["tag"]):
            raise RecoveryError("港股委托币种或归属标记不符")

    def _cancel_remote(self, updated):
        self.broker.cancel(updated.external_id)

    def reconcile(self, order, *, recovery=False):
        rec = self.book.remote[order.id]
        if self.client.paper is not True or (recovery and self.client.trading_enabled):
            raise RecoveryError("恢复必须关闭交易写入")
        self.book.lot_for(order.symbol)
        if not rec.get("external"):
            # 请求响应丢失时只按唯一标识查找。禁止重新提交，禁止猜测成交。
            rows = self.client.trade.history_orders(market=sdk().Market.HK, symbol=order.symbol,
                                                    start_at=self.session.open, end_at=self.clock())
            matches = {str(r.order_id) for r in [*rows, *self.broker.orders()]
                       if r.symbol == order.symbol and r.remark == rec["tag"]}
            if len(matches) != 1:
                raise RecoveryError("港股提交结果未知，禁止重复提交")
            rec["external"] = matches.pop()
        self._apply_detail(order, recovery)

    def expire_orders(self, now):
        """临近休市撤余买单。止损限价久未成交时先撤旧单，确认后再用新盘口。"""
        end = next(end for start, end in self.session.segments() if start <= now < end)
        for order in list(self.book.working.values()):
            if order.side == "buy" and now >= min(order.signal_at + 15 * MINUTE, end - MINUTE):
                self.book.cancel(order, now, "entry_expired")
            elif (order.side == "sell" and order.id in self.book.remote
                  and order.reason not in ("tp1", "tp2") and now >= order.created + MINUTE):
                self.book.cancel(order, now, "refresh_exit")
                self.book.deferred.setdefault(order.symbol, [order.reason, None])

    def send(self, order, stamp, price):
        self._writable()
        book, symbol = self.book, order.symbol
        if book.working.get(symbol) is not order or order.id in book.remote:
            return
        lot = book.lot_for(symbol)
        if order.quantity % lot or order.filled or not order.id.startswith(book.strategy + "/"):
            raise RecoveryError("碎股或状态异常，禁止自动提交")
        if stamp <= order.created or not self.session.trading_at(stamp):
            return
        cash = self.refresh()
        buying = order.side == "buy"
        depth = self.client.quote.depth(symbol)
        bid = next((float(x.price) for x in depth.bids if x.price), 0)
        ask = next((float(x.price) for x in depth.asks if x.price), 0)
        now = self.clock()
        if (not 0 < bid <= ask or not isfinite(ask) or not 0 < price < float("inf")
                or not stamp <= now < stamp + MINUTE):
            return
        limit = check_price(ask if buying else bid, self.session.date)
        if buying:
            if (book.locked or book.stale or now >= order.signal_at + 15 * MINUTE
                    or not self.session.trading_at(now + MINUTE)
                    or any(r.get("uncertain") for r in book.remote.values())
                    or (book.path.parent / "STOP").exists()):
                book.cancel(order, now, "entry_blocked")
                return
            review = book.entry_review(order.levels, order.equity, order=order, quote=limit, cash=cash)
            book.record(now, "quote", order, quote=limit, cap=review.shares,
                        rejection=review.reason, **book.portfolio(order))
            if not review.shares:
                book.cancel(order, now, review.reason or "no_capacity")
                return
            order.quantity = review.shares
            order.cash, order.risk = review.space.entry_cost, review.space.order_risk
        else:
            position = book.positions[symbol]
            if ((order.reason == "tp1" and bid < position.first)
                    or (order.reason == "tp2" and bid < position.target)):
                book.cancel(order, now, "target_unfilled")
                return
        positions = self.broker.active_account()
        position = positions.get(symbol)
        if ((buying and position and position.quantity)
                or (not buying and (not position or position.quantity != book.positions[symbol].shares
                                    or position.available_quantity < order.quantity))):
            raise RecoveryError("持仓或可卖股数已变化")
        now = self.clock()
        if (not self.session.trading_at(now) or now >= stamp + MINUTE
                or (buying and ((book.path.parent / "STOP").exists()
                                or not self.session.trading_at(now + MINUTE)
                                or now >= order.signal_at + 15 * MINUTE))):
            return
        # 先落盘唯一标记。即使 SDK 超时或进程退出，重启后也只查原单。
        rec = book.remote[order.id] = dict(tag="ASMHK-" + uuid4().hex, price=limit, uncertain=True)
        book.save()
        self._writable()
        api = sdk()
        result = self.client.trade.submit_order(
            symbol=symbol, order_type=api.OrderType.ELO,
            side=api.OrderSide.Buy if buying else api.OrderSide.Sell,
            submitted_quantity=Decimal(order.quantity), submitted_price=Decimal(str(limit)),
            time_in_force=api.TimeInForceType.Day, remark=rec["tag"], client_request_id=rec["tag"])
        rec.update(external=str(result.order_id), uncertain=False)
        book.save()


def open_account(client, config, sessions, data, folder, *, apply):
    if client.paper is not True or client.trading_enabled is not False:
        raise RecoveryError("港股接管前必须关闭交易")
    client.credential.initialize()
    account = digest(client.credential.client_id)
    current = list(sessions.values())[-1]
    source = latest(folder.parent)
    if source and source not in sessions:
        raise RecoveryError("港股旧账本日期不在预热区间")
    book = HKBook(config, folder, current, data["lots"], account)
    previous = None
    if source and source < current.date:
        previous = HKBook(config, folder.parent / str(source), sessions[source], data["lots"], account)
    prior = previous or book
    router = HKRouter(client, prior, sessions[prior.day])
    for order in list(prior.working.values()):
        if order.id in prior.remote:
            router.reconcile(order, recovery=True)
        elif previous:
            prior.cancel(order, now_utc(), "session_end", "expired")
    if previous and previous.working:
        raise RecoveryError("前日港股委托未终结")
    cash = router.refresh()
    signals = build(config, sessions, data, managed=prior.occupied)
    if previous:
        rollover(previous, book, sessions, signals, {})
        router = HKRouter(client, book, current)
        cash = router.refresh()
    if apply and previous:
        previous.save()
    return router, signals, cash
