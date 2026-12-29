"""只向 Longbridge 模拟账户路由 ASM 自有订单。现金和持股只采信券商成交回报。"""

from datetime import date, datetime
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import json
from math import isfinite
from types import SimpleNamespace

from investing_algorithm_framework import LongbridgeOrderExecutor, Order as FrameworkOrder, RESOURCE_DIRECTORY
from investing_algorithm_framework.infrastructure.longbridge import sdk, submission_marker
from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json
from investing_algorithm_framework.infrastructure.order_executors.longbridge_order_executor import update_order

from ..data.actions import ActionState
from .data import RecoveryError, account_state, read_broker
from ..config import STRATEGY_VERSION
from ..engine.execution import Execution
from ..engine.ledger import Ledger, Order, Position, Report
from ..market import MINUTE
from ..data.quotes import now_utc
from ..engine.replay import encode
from ..strategy.space import Levels


class BrokerBook(Ledger):
    strategy_name = "asm_pro_us_paper"

    def strategy_parameters(self):
        if self.config.calendar == "XNYS" and self.config.spread:
            return dict(risk_per_trade=self.config.risk.risk_per_trade,
                        exit_below=self.config.spread.exit_below)

    def __init__(self, config, folder, session, *, binding=None):
        # 新订单按交易日区分内部编号，兼容历史账本和原有券商提交标记。
        strategy = self.strategy_name
        super().__init__(config, strategy=f"{strategy}/{session.date}")
        self.path = folder / "asm-account.json"
        self.binding = dict(strategy=strategy, version=STRATEGY_VERSION, paper=True,
                            config=config.config_hash(), day=str(session.date))
        if binding:
            self.binding["market"] = binding
        self.remote = {}
        self.deferred = {}
        self.cooldown = {}
        self.last_end = None
        self.sold = set()
        self.carried_from = None
        self.session(session)
        if self.path.exists():
            self.restore()
        elif list(folder.glob("orders/*/longbridge_submissions/*.json")):
            raise ValueError("缺少对应的本地账本，禁止接管旧单")

    def payload(self):
        actions = {s: dict(applied=a.applied, receivables={str(k): v for k, v in a.receivables.items()})
                   for s, a in self.actions.items()}
        data = dict(binding=self.binding, remote=self.remote, deferred=self.deferred,
                    reference=self.reference, carried_from=self.carried_from,
                    actions=actions, dividends=self.dividends, last_report=self.last_report,
                    orders=[o.payload() for o in self.orders.values()],
                    positions={s: p.payload() for s, p in self.positions.items()},
                    cash=self.cash, fees=self.fees, realized=self.realized, locked=self.locked,
                    cooldown=self.cooldown, last_end=self.last_end, sold=self.sold, log=self.log)
        rule = getattr(self.config.risk, "allocation", None)
        if rule:
            # 供跨日切换时重建旧配置，最终仍须通过原账本的完整哈希核对。
            data["allocation"] = rule.model_dump()
        parameters = self.strategy_parameters()
        if parameters:
            data["strategy_parameters"] = parameters
        return encode(data)

    def save(self):
        payload = self.payload()
        if payload != getattr(self, "_saved", None):
            atomic_json(self.path, json.loads(payload))
            self._saved = payload

    def restore(self):
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if data["binding"] != self.binding:
            raise RecoveryError("模拟账户绑定与日期、配置或策略版本不符")
        rule = getattr(self.config.risk, "allocation", None)
        if data.get("allocation") != (rule.model_dump() if rule else None):
            raise RecoveryError("账本保存的资金分配规则与原配置不符")
        if "strategy_parameters" in data and data["strategy_parameters"] != self.strategy_parameters():
            raise RecoveryError("账本保存的单笔风险或退出分差与原配置不符")
        self.reference = data.get("reference", self.reference)
        self.carried_from = data.get("carried_from")
        self.dividends = data.get("dividends", 0.0)
        if data.get("last_report"):
            self.last_report = datetime.fromisoformat(data["last_report"])
        for s, a in data.get("actions", {}).items():
            self.actions[s] = ActionState(
                s, 0, applied={date.fromisoformat(d) for d in a["applied"]},
                receivables={date.fromisoformat(d): (date.fromisoformat(pay) if pay else None, amount)
                             for d, (pay, amount) in a["receivables"].items()})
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
            if order.opening:
                self.entries.add((order.symbol, order.signal_at))
            if order.status in ("working", "partial"):
                if order.symbol in self.working:
                    raise ValueError("同标的存在重复未结订单")
                self.working[order.symbol] = order
        self._saved = self.payload()

    def cancel(self, order, at, reason, status="cancelled"):
        if order.id in self.remote:
            # 请求撤单不释放资金，必须等券商终态，期间仍可能部分成交。
            self.remote[order.id].setdefault("cancel", reason)
        else:
            super().cancel(order, at, reason, status)

    def exit(self, symbol, at, reason, quantity=None):
        old = self.working.get(symbol)
        if old and old.id in self.remote:
            if not old.opening and (old.reason == reason or old.remaining == self.positions[symbol].shares):
                return old
            self.cancel(old, at, "exit_pending")
            if symbol not in self.deferred or quantity is None:
                self.deferred[symbol] = [reason, quantity]
            return None
        return super().exit(symbol, at, reason, quantity)

    def _fill(self, order, report, fee):
        # 真实回报可能在风险锁或撤单请求之后到达。先记已发生成交，再继续撤余量。
        super()._fill(order, report, fee, confirmed=True)
        if not order.opening:
            self.sold.add(order.symbol)

    def protect(self, symbol, at, low, high):
        p = self.positions.get(symbol)
        if not p:
            return
        if p.first_at and at > p.first_at:
            p.stop = (max if p.direction == 1 else min)(p.stop, p.average)
        if (low <= p.stop if p.direction == 1 else high >= p.stop):
            self.exit(symbol, at, "stop")
            return
        if symbol in self.deferred:
            return
        old = self.working.get(symbol)
        if old and not old.opening:
            return
        for reason, target, sold in (("tp1", p.first, p.tp1_sold), ("tp2", p.target, p.tp2_sold)):
            count = min(self.tranche(symbol, p) - sold, p.shares)
            if (high >= target if p.direction == 1 else low <= target) and count > 0:
                self.exit(symbol, at, reason, count)
                return

    def tranche(self, symbol, position):
        lot = self.lot_for(symbol)
        return position.original // (3 * lot) * lot


def cents(price, buying):
    return float(Decimal(str(price)).quantize(Decimal("0.01"),
                 rounding=ROUND_FLOOR if buying else ROUND_CEILING))


class Router:
    def __init__(self, client, book, session, clock=now_utc):
        if client.paper is not True or client.trading_enabled:
            raise ValueError("必须从关闭写入的模拟环境启动")
        self.client, self.book, self.session, self.clock = client, book, session, clock
        self.executor = LongbridgeOrderExecutor(
            client, paper_short_orders=getattr(book.config, "allow_short", False)
            or any(p.direction < 0 for p in book.positions.values()))
        self.portfolio = SimpleNamespace(id="asm-us-paper", trading_symbol="USD")
        self.execution = Execution(book)
        self.forbidden = set()

    def refresh(self):
        cash, positions, working = read_broker(lambda: account_state(self.client), "account")
        known = {r["external"] for r in self.book.remote.values() if r.get("external")}
        self.forbidden = {s for s in positions if s not in self.book.positions}
        self.forbidden.update(s for key, s in working.items() if key not in known)
        for symbol, position in self.book.positions.items():
            if positions.get(symbol) != position.signed_shares:
                self.forbidden.add(symbol)
        return cash

    def _marker(self, order):
        index = int(order.id.split("/")[-1])
        folder = self.book.path.parent / "orders" / str(index)
        self.executor.config = {RESOURCE_DIRECTORY: str(folder)}
        return submission_marker(self.executor.config, order.symbol)

    def _request(self, order):
        rec = self.book.remote[order.id]
        metadata = {"longbridge_executed_notional": rec.get("notional", "0")}
        if order.direction < 0:
            metadata["paper_short_effect"] = "open" if order.opening else "cover"
        return FrameworkOrder(
            id=int(order.id.split("/")[-1]), target_symbol=order.symbol,
            trading_symbol=self.portfolio.trading_symbol,
            order_type="LIMIT" if rec["price"] else "MARKET", order_side=order.side.upper(),
            price=rec["price"], amount=order.quantity, created_at=order.created,
            external_id=rec.get("external"), filled=order.filled, remaining=order.remaining,
            metadata=metadata,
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
            if order.opening:
                book.cancel(order, now, "external_activity")
            return
        if (stamp <= order.created or not self.session.trading_at(stamp) or stamp > now
                or now - stamp >= MINUTE or not isfinite(price) or price <= 0):
            return
        limit = None
        if order.opening:
            if (book.locked or book.stale or now >= order.signal_at + 15 * MINUTE
                    or (buying and getattr(book.config, "overnight_limits", None)
                        and now >= self.session.close - 15 * MINUTE)
                    or any(r.get("uncertain") for r in book.remote.values())
                    or (book.path.parent / "STOP").exists()):
                book.cancel(order, now, "entry_blocked")
                return
            limit = cents(price, buying)
            if not buying:
                if (not book.config.allow_short or order.symbol in book.positions
                        or not 0 < limit < order.levels.stop):
                    book.cancel(order, now, "short_blocked")
                    return
                # 仅在确认无持仓后查询 Sell 额度，不能把已有多仓的可售数量当作可借券量。
                try:
                    api = sdk()
                    estimate = self.client.trade.estimate_max_purchase_quantity(
                        symbol=order.symbol, order_type=api.OrderType.LO, side=api.OrderSide.Sell,
                        price=Decimal(str(limit)), currency="USD")
                    capacity = Decimal(str(estimate.margin_max_qty))
                    if not capacity.is_finite() or capacity < 1:
                        raise ValueError("无可卖空数量")
                    order.quantity = min(order.quantity, int(capacity))
                except AssertionError:
                    raise
                except Exception:
                    book.cancel(order, now, "short_unavailable")
                    return
                now = self.clock()
                if (now - stamp >= MINUTE or now >= order.signal_at + 15 * MINUTE
                        or not self.session.trading_at(now) or (book.path.parent / "STOP").exists()):
                    book.cancel(order, now, "expired_short_quote")
                    return
            review = book.entry_review(order.levels, order.equity, order=order,
                                       quote=limit if not buying else price, cash=cash)
            rule = getattr(book.config.risk, "allocation", None)
            if (buying and rule and rule.strict_minimum and review.shares
                    and review.shares * limit + 1e-8 < order.equity * rule.min_weight):
                book.cancel(order, now, "allocation_minimum")
                return
            book.record(now, "quote", order, quote=price, cap=review.shares,
                        rejection=review.reason, **book.portfolio(order))
            if not review.shares or order.direction * (limit - order.levels.stop) <= 0:
                book.cancel(order, now, review.reason or "invalid_limit")
                return
            order.quantity = review.shares
            order.cash, order.risk = review.space.entry_cost, review.space.order_risk
        elif order.reason in ("tp1", "tp2"):
            p = book.positions[order.symbol]
            limit = cents(p.first if order.reason == "tp1" else p.target, buying)
        if not order.opening:
            p = book.positions.get(order.symbol)
            if (not p or p.direction != order.direction or order.quantity > p.shares
                    or p.entry_id != order.entry_id):
                raise RecoveryError("平仓单与策略持仓不符")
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

    def reconcile(self, order, *, recovery=False):
        book = self.book
        rec = book.remote[order.id]
        if self.client.paper is not True or (recovery and self.client.trading_enabled):
            raise ValueError("仅支持模拟账户，恢复时必须关闭写入")
        marker = self._marker(order)
        info = json.loads(marker.read_text(encoding="utf-8")) if marker.exists() else {}
        if not info.get("order_id"):
            rec["uncertain"] = True
            if not recovery:
                book.save()
            raise RecoveryError("提交结果未知，停止自动重试")
        if (info.get("broker_environment") != "paper" or info.get("symbol") != order.symbol
                or info.get("local_order_id") != int(order.id.split("/")[-1])
                or info.get("portfolio_id") != self.portfolio.id
                or info.get("created_at") != order.created.isoformat()
                or str(info["order_id"]) !=
                rec.setdefault("external", str(info["order_id"]))):
            raise RecoveryError("提交标记与模拟委托不符")
        self._apply_detail(order, recovery)

    def _apply_detail(self, order, recovery):
        book = self.book
        rec = book.remote[order.id]
        detail = read_broker(lambda: self.client.trade.order_detail(rec["external"]), "order_detail")
        self._verify_detail(detail, rec)
        expected = sdk().OrderSide.Buy if order.side == "buy" else sdk().OrderSide.Sell
        if (str(detail.order_id) != rec["external"] or detail.symbol != order.symbol
                or detail.side != expected or detail.quantity != order.quantity
                or int(detail.executed_quantity) != detail.executed_quantity
                or not order.filled <= detail.executed_quantity <= order.quantity):
            raise RecoveryError("券商订单明细无法核对")
        if order.filled and "notional" not in rec:
            raise RecoveryError("缺少已入账的累计成交金额")
        updated = update_order(self._request(order), detail)
        rec.pop("uncertain", None)
        now = self.clock()
        delta = int(updated.filled) - order.filled
        if delta:
            book.update(Report(f"{order.id}/fill/{int(updated.filled)}", order.id, now,
                               "fill", delta, updated.price))
            rec["notional"] = updated.metadata["longbridge_executed_notional"]
            # 按获知回报的时间入账。券商更新时间单独留存，禁止倒填历史信号。
            if detail.updated_at:
                rec["broker_updated_at"] = detail.updated_at.isoformat()
        if order.remaining:
            terminal = {"CANCELED": "cancelled", "REJECTED": "rejected", "EXPIRED": "expired"}
            if updated.status in terminal:
                book.update(Report(order.id + "/end", order.id, now, terminal[updated.status]))
            elif updated.status != "OPEN":
                raise ValueError("券商终态与股数不符")
            elif (not recovery and rec.get("cancel") and not rec.get("cancel_sent")
                  and not updated.metadata.get("longbridge_cancel_pending")
                  and self.session.trading_at(now)):
                self._writable()
                rec["cancel_sent"] = True
                book.save()
                self._cancel_remote(updated)
        if recovery:
            return
        self.release_deferred(now)
        book.save()

    def _verify_detail(self, detail, rec):
        pass

    def _cancel_remote(self, updated):
        self.executor.cancel_order(self.portfolio, updated, None)

    def release_deferred(self, now):
        book = self.book
        for symbol in list(book.deferred):
            if symbol in book.working:
                continue
            reason, qty = book.deferred.pop(symbol)
            p = book.positions.get(symbol)
            if p:
                if reason in ("tp1", "tp2"):
                    tranche = book.tranche(symbol, p)
                    qty = min(p.shares, tranche - (p.tp1_sold if reason == "tp1" else p.tp2_sold))
                if qty is None or qty > 0:
                    book.exit(symbol, now, reason, qty)
