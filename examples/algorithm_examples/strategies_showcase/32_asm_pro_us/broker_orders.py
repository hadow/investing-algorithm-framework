"""只向 Longbridge 模拟账户路由 ASM 自有订单。现金和持股只采信券商成交回报。"""

from dataclasses import asdict
from datetime import datetime
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import json
from math import isfinite
from types import SimpleNamespace

from investing_algorithm_framework import LongbridgeOrderExecutor, Order as FrameworkOrder, RESOURCE_DIRECTORY
from investing_algorithm_framework.infrastructure.longbridge import sdk, submission_marker
from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json
from investing_algorithm_framework.infrastructure.order_executors.longbridge_order_executor import update_order

from .broker_data import account_state
from .config import STRATEGY_VERSION
from .execution import Execution
from .ledger import Ledger, Order, Position, Report
from .market import MINUTE
from .quotes import now_utc
from .replay import encode
from .space import Levels


class BrokerBook(Ledger):
    def __init__(self, config, folder, session):
        super().__init__(config, strategy="asm_pro_us_paper")
        self.path = folder / "asm-account.json"
        self.binding = dict(strategy=self.strategy, version=STRATEGY_VERSION, paper=True,
                            config=config.config_hash(), day=str(session.date))
        self.remote = {}
        self.deferred = {}
        self.cooldown = {}
        self.last_end = None
        self.sold = set()
        self.session(session)
        if self.path.exists():
            self.restore()
        elif list(folder.glob("orders/*/longbridge_submissions/*.json")):
            raise ValueError("缺少对应的本地账本，禁止接管旧单")

    def save(self):
        data = dict(binding=self.binding, remote=self.remote, deferred=self.deferred,
                    orders=[asdict(o) for o in self.orders.values()],
                    positions={s: asdict(p) for s, p in self.positions.items()},
                    cash=self.cash, fees=self.fees, realized=self.realized, locked=self.locked,
                    cooldown=self.cooldown, last_end=self.last_end, sold=self.sold, log=self.log)
        payload = encode(data)
        if payload != getattr(self, "_saved", None):
            atomic_json(self.path, json.loads(payload))
            self._saved = payload

    def restore(self):
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if data["binding"] != self.binding:
            raise ValueError("模拟账户绑定与日期、配置或策略版本不符")
        for key in ("remote", "deferred", "cash", "fees", "realized", "locked",
                    "cooldown", "last_end", "log"):
            setattr(self, key, data[key])
        self.sold = set(data["sold"])
        for symbol, row in data["positions"].items():
            for name in ("signal_at", "opened", "first_at"):
                if row[name]:
                    row[name] = datetime.fromisoformat(row[name])
            self.positions[symbol] = Position(**row)
        self.stale = set(self.positions)
        for row in data["orders"]:
            for name in ("created", "signal_at", "first_quote"):
                if row[name]:
                    row[name] = datetime.fromisoformat(row[name])
            if row["levels"]:
                row["levels"] = Levels(**row["levels"])
            order = Order(**row)
            self.orders[order.id] = order
            if order.side == "buy":
                self.entries.add((order.symbol, order.signal_at))
            if order.status in ("working", "partial"):
                self.working[order.symbol] = order

    def cancel(self, order, at, reason, status="cancelled"):
        if order.id in self.remote:
            # 请求撤单不释放资金，必须等券商终态，期间仍可能部分成交。
            self.remote[order.id].setdefault("cancel", reason)
        else:
            super().cancel(order, at, reason, status)

    def exit(self, symbol, at, reason, quantity=None):
        old = self.working.get(symbol)
        if old and old.id in self.remote:
            if old.side == "sell" and (old.reason == reason or old.remaining == self.positions[symbol].shares):
                return old
            self.cancel(old, at, "exit_pending")
            if symbol not in self.deferred or quantity is None:
                self.deferred[symbol] = [reason, quantity]
            return None
        return super().exit(symbol, at, reason, quantity)

    def _fill(self, order, report, fee):
        # 真实回报可能在风险锁或撤单请求之后到达。先记已发生成交，再继续撤余量。
        locked, stale = self.locked, self.stale
        self.locked, self.stale = False, set()
        try:
            super()._fill(order, report, fee)
        finally:
            self.locked, self.stale = locked, stale.intersection(self.positions)
        if order.side == "sell":
            self.sold.add(order.symbol)

    def protect(self, symbol, at, low, high):
        p = self.positions.get(symbol)
        if not p:
            return
        if p.first_at and at > p.first_at:
            p.stop = max(p.stop, p.average)
        if low <= p.stop:
            self.exit(symbol, at, "stop")
            return
        if symbol in self.deferred:
            return
        old = self.working.get(symbol)
        if old and old.side == "sell":
            return
        for reason, target, sold in (("tp1", p.first, p.tp1_sold), ("tp2", p.target, p.tp2_sold)):
            count = min(p.original // 3 - sold, p.shares)
            if high >= target and count > 0:
                self.exit(symbol, at, reason, count)
                return


def cents(price, buying):
    return float(Decimal(str(price)).quantize(Decimal("0.01"),
                 rounding=ROUND_FLOOR if buying else ROUND_CEILING))


class Router:
    def __init__(self, client, book, session, clock=now_utc):
        if client.paper is not True or client.trading_enabled:
            raise ValueError("必须从关闭写入的模拟环境启动")
        self.client, self.book, self.session, self.clock = client, book, session, clock
        self.executor = LongbridgeOrderExecutor(client)
        self.portfolio = SimpleNamespace(id="asm-us-paper", trading_symbol="USD")
        self.execution = Execution(book)
        self.forbidden = set()

    def refresh(self):
        cash, positions, working = account_state(self.client)
        known = {r["external"] for r in self.book.remote.values() if r.get("external")}
        self.forbidden = {s for s in positions if s not in self.book.positions}
        self.forbidden.update(s for key, s in working.items() if key not in known)
        for symbol, position in self.book.positions.items():
            if positions.get(symbol) != position.shares:
                self.forbidden.add(symbol)
        return cash

    def _marker(self, order):
        index = int(order.id.split("/")[-1])
        folder = self.book.path.parent / "orders" / str(index)
        self.executor.config = {RESOURCE_DIRECTORY: str(folder)}
        return submission_marker(self.executor.config, order.symbol)

    def _request(self, order):
        rec = self.book.remote[order.id]
        return FrameworkOrder(
            id=int(order.id.split("/")[-1]), target_symbol=order.symbol, trading_symbol="USD",
            order_type="LIMIT" if rec["price"] else "MARKET", order_side=order.side.upper(),
            price=rec["price"], amount=order.quantity, created_at=order.created,
            external_id=rec.get("external"), filled=order.filled, remaining=order.remaining,
            metadata={"longbridge_executed_notional": rec.get("notional", "0")},
        )

    def _writable(self):
        if (self.client.paper is not True or self.client.trading_enabled is not True
                or not self.session.trading_at(self.clock())):
            raise ValueError("未启用模拟交易或不在当日正盘")

    def send(self, order, stamp, price):
        self._writable()
        book = self.book
        if book.working.get(order.symbol) is not order or order.id in book.remote:
            return
        cash = self.refresh()
        buying = order.side == "buy"
        now = self.clock()
        if order.symbol in self.forbidden:
            if buying:
                book.cancel(order, now, "external_activity")
            return
        if (stamp <= order.created or not self.session.trading_at(stamp) or stamp > now
                or now - stamp >= MINUTE or not isfinite(price) or price <= 0):
            return
        limit = None
        if buying:
            if (book.locked or book.stale or now >= order.signal_at + 15 * MINUTE
                    or any(r.get("uncertain") for r in book.remote.values())
                    or (book.path.parent / "STOP").exists()):
                book.cancel(order, now, "entry_blocked")
                return
            limit = cents(price, True)
            available = min(book.available + order.cash, cash)
            review = order.levels.review(book.config, order.equity, available,
                                         quote=price, cap=order.quantity)
            if not review.shares or limit <= order.levels.stop:
                book.cancel(order, now, review.reason or "invalid_limit")
                return
            order.quantity = review.shares
            order.cash, order.risk = review.space.entry_cost, review.space.order_risk
        elif order.reason in ("tp1", "tp2"):
            p = book.positions[order.symbol]
            limit = cents(p.first if order.reason == "tp1" else p.target, False)
        # 先持久化提交意图。响应丢失后只能核对既有标记，不重新发送。
        marker = self._marker(order)
        if marker.exists():
            raise ValueError("已存在未核对的提交标记")
        rec = book.remote[order.id] = dict(price=limit)
        book.save()
        self._writable()
        result = self.executor.execute_order(self.portfolio, self._request(order), None)
        rec["external"] = str(result.external_id)
        book.save()

    def reconcile(self, order):
        book = self.book
        rec = book.remote[order.id]
        if self.client.paper is not True:
            raise ValueError("拒绝非模拟账户")
        marker = self._marker(order)
        info = json.loads(marker.read_text(encoding="utf-8")) if marker.exists() else {}
        if not info.get("order_id"):
            rec["uncertain"] = True
            book.save()
            raise ValueError("提交结果未知，停止自动重试")
        if (info.get("broker_environment") != "paper" or info.get("symbol") != order.symbol
                or info.get("local_order_id") != int(order.id.split("/")[-1])
                or info.get("portfolio_id") != self.portfolio.id
                or info.get("created_at") != order.created.isoformat()
                or str(info["order_id"]) !=
                rec.setdefault("external", str(info["order_id"]))):
            raise ValueError("提交标记与模拟委托不符")
        detail = self.client.trade.order_detail(rec["external"])
        expected = sdk().OrderSide.Buy if order.side == "buy" else sdk().OrderSide.Sell
        if (detail.symbol != order.symbol or detail.side != expected or detail.quantity != order.quantity
                or int(detail.executed_quantity) != detail.executed_quantity
                or not 0 <= detail.executed_quantity <= order.quantity):
            raise ValueError("券商订单明细无法核对")
        updated = update_order(self._request(order), detail)
        rec.pop("uncertain", None)
        now = self.clock()
        delta = int(updated.filled) - order.filled
        if delta:
            rec["notional"] = updated.metadata["longbridge_executed_notional"]
            book.update(Report(f"{order.id}/fill/{int(updated.filled)}", order.id, now,
                               "fill", delta, updated.price))
        if order.remaining:
            terminal = {"CANCELED": "cancelled", "REJECTED": "rejected", "EXPIRED": "expired"}
            if updated.status in terminal:
                book.update(Report(order.id + "/end", order.id, now, terminal[updated.status]))
            elif updated.status != "OPEN":
                raise ValueError("券商终态与股数不符")
            elif (rec.get("cancel") and not rec.get("cancel_sent")
                  and not updated.metadata.get("longbridge_cancel_pending")
                  and self.session.trading_at(now)):
                self._writable()
                rec["cancel_sent"] = True
                book.save()
                self.executor.cancel_order(self.portfolio, updated, None)
        if order.symbol not in book.working and order.symbol in book.deferred:
            reason, qty = book.deferred.pop(order.symbol)
            if order.symbol in book.positions:
                p = book.positions[order.symbol]
                if reason in ("tp1", "tp2"):
                    qty = min(p.shares, p.original // 3 - (p.tp1_sold if reason == "tp1" else p.tp2_sold))
                if qty is None or qty > 0:
                    book.exit(order.symbol, now, reason, qty)
        book.save()
