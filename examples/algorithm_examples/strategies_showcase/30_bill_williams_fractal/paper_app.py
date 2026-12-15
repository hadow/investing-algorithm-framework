"""以长桥模拟账户运行多头分形突破，默认执行只读检查。"""

import argparse
from decimal import Decimal
import json
import math
from pathlib import Path

from dotenv import load_dotenv

from investing_algorithm_framework import (
    DataSource, DataType, LongbridgeClient, LongbridgeOAuthCredential,
    LongbridgeOrderExecutor, OrderSide, OrderType, Schedule, TimeUnit, TradingStrategy,
)
from investing_algorithm_framework.infrastructure.data_providers.longbridge import is_us_regular_session
from investing_algorithm_framework.infrastructure.longbridge import latest_completed_us_bar, us_symbol
from investing_algorithm_framework.infrastructure.longbridge.execution import is_tradable_quote
from investing_algorithm_framework.infrastructure.longbridge.operations import (
    preflight, reconcile_account, runtime_report,
)
from investing_algorithm_framework.infrastructure.longbridge.runner import (
    configure_app, run_iterations, single_runner,
)
from investing_algorithm_framework.infrastructure.longbridge.runtime import (
    WORKING, RuntimeControls, atomic_json,
)

if __package__:
    from .profitunity import bullet_exit, entry_signal, prepare_bars, ratchet_stop
    from .profitunity.config import PROFILES, load_settings, settings_payload
    from .profitunity.indicators.ohlc import round_trigger
    from .profitunity.risk.trailing_stop import protection_for
    from .profitunity.state import Protection
else:
    from profitunity import bullet_exit, entry_signal, prepare_bars, ratchet_stop
    from profitunity.config import PROFILES, load_settings, settings_payload
    from profitunity.indicators.ohlc import round_trigger
    from profitunity.risk.trailing_stop import protection_for
    from profitunity.state import Protection


DIRECTORY = Path(__file__).resolve().parent
TIME_FRAMES = ("5m", "15m", "30m", "1h", "2h", "4h")


def _round_trigger(price, tick_size, side):
    return round_trigger(price, tick_size, buy=side == OrderSide.BUY)


def _same_order(order, price, amount, center=None, setup_id=None):
    return (order is not None and order.order_type == OrderType.STOP.value
            and order.amount == amount and order.get_stop_price() == price
            and order.metadata.get("fractal_center") == center
            and order.metadata.get("setup_id") == setup_id
            and not order.metadata.get("longbridge_cancel_pending"))


class FractalPaperControls(RuntimeControls):
    """重用框架的未知提交保护、终态确认和持久化全平逻辑。"""

    def __init__(self, client, directory, clock=None, *, entry_budget=None):
        super().__init__(client, directory, clock=clock)
        self._bar = None
        self.entry_budget = entry_budget

    def _submit_stop(self, strategy, context, side, price, amount, center=None, stop_distance=None,
                     *, setup_id=None, protection_reason=None):
        metadata = {"signal_source": "bill_williams_fractal"}
        if center is not None:
            metadata["fractal_center"] = center
        if setup_id is not None:
            metadata["setup_id"] = setup_id
            metadata["signal_source"] = setup_id.split(":", 1)[0]
        if protection_reason == "zone_stop":
            metadata["signal_source"] = protection_reason
        if stop_distance is not None:
            metadata["stop_distance"] = stop_distance
        return context.create_order(
            # 本地账本用触发价作资金预留及未成交订单的记账价，MIT 提交只传 trigger_price。
            target_symbol=strategy.symbols[0], price=price, stop_price=price,
            order_type=OrderType.STOP.value, order_side=side.value, amount=amount,
            market=strategy.market, metadata=metadata,
        )

    def _flatten(self, strategy, context, state, regular):
        for signal in self._exit_signal(strategy, context, state):
            if not regular:
                self.status["reason"] = "exit_waiting_for_regular_session"
                continue
            context.create_market_order(
                target_symbol=strategy.symbols[0], order_side=OrderSide.SELL,
                amount=self._quantity(strategy, context), market=strategy.market,
                metadata={**signal.metadata, "signal_source": signal.source},
            )

    def _position_units(self, strategy, context, quantity):
        if quantity == 0:
            return 0
        if self.entry_budget is None:
            return math.ceil(quantity / strategy.settings.qty_per_unit)
        # 每笔分批成交会产生一条交易记录。同一买单只算一个加仓单位，兼容旧账本的一股买单。
        try:
            trades = context.get_open_trades(target_symbol=strategy.symbols[0], market=strategy.market)
            order_ids = {trade.buy_order.id for trade in trades}
            if order_ids and None not in order_ids:
                return len(order_ids)
        except (AttributeError, IndexError, TypeError):
            pass
        self.status["reason"] = "entry_units_unavailable"
        return None

    def step(self, strategy, context, data):
        if not self.client.trading_enabled:
            return
        now = self.clock()
        symbol = strategy.symbols[0]
        cfg = strategy.settings
        state = self._load(strategy)
        self.status = {"last_bar": state["last_bar"], "reason": "waiting_for_confirmed_bar"}
        self._cancelled_this_tick = set()
        history = context.get_orders(target_symbol=symbol, market=strategy.market)
        working = [order for order in history if order.status in WORKING]
        if self._unknown_submission(strategy, working):
            self.status["reason"] = "needs_reconciliation"
            return
        issues = getattr(self.client, "order_issues", {})
        if any(str(order.id) in issues for order in working):
            self.status["reason"] = "order_sync_pending"
            return

        buys = [order for order in working if order.order_side == OrderSide.BUY.value]
        sells = [order for order in working if order.order_side == OrderSide.SELL.value]
        # 框架仓位的 amount 已扣除卖单预留。计算实际持仓需加回尚未成交的卖单数量。
        quantity = self._quantity(strategy, context) + sum(order.remaining for order in sells)
        if len(buys) > 1 or len(sells) > 1 or quantity < 0:
            self.status["reason"] = "needs_reconciliation"
            return
        buy = buys[0] if buys else None
        sell = sells[0] if sells else None
        paused = bool(not getattr(strategy, "entry_enabled", True)
                      or getattr(self.client, "entry_blockers", ()) or issues
                      or (self.directory / "pause_entries").exists())
        if paused and buy is not None:
            # 掉池或对账阻断时先撤买单，即使新行情尚未就绪，已有保护卖单继续有效。
            self._cancel(context, buy)
            self.status["reason"] = "waiting_entry_cancel"
        regular = is_us_regular_session(self.client, now, for_entry=False)

        # 保护卖单出现分笔成交时先锁定退出，撤掉剩余买单并按对账后的股数全平。
        # 这能处理券商已触发止损而同向加仓尚在路上的竞态。
        stop_fill = max((order for order in history if order.order_type == OrderType.STOP.value
                         and order.order_side == OrderSide.SELL.value and order.filled),
                        key=lambda order: order.id, default=None)
        if stop_fill is not None and stop_fill.id > state.get("handled_stop_fill", 0):
            state.update(handled_stop_fill=stop_fill.id, stop=None)
            state.pop("stop_reason", None)
            if quantity > 0 or buy is not None:
                reason = "zone_stop" if stop_fill.metadata.get("signal_source") == "zone_stop" else "protective_stop"
                self._latch(state, {"market_exit": True}, reason)
            else:
                atomic_json(self.path, state)
        if state["exit"] is not None:
            state["stop"] = None
            self._flatten(strategy, context, state, regular)
            return

        frame = data.get(strategy.data_key)
        expected = latest_completed_us_bar(self.client, strategy.time_frame, now)
        fresh = frame is not None and len(frame) >= strategy.minimum_bars and frame.index[-1] == expected
        bar = None
        stop = state.get("stop") if quantity > 0 else None
        stop_reason = state.get("stop_reason", "protective_stop")
        if fresh:
            if self._bar is None or self._bar.Index != expected:
                self._bar = next(prepare_bars(frame, cfg).tail(1).itertuples())
            bar = self._bar
            new_bar = state["last_bar"] != bar.Index.isoformat()
            state["last_bar"] = bar.Index.isoformat()
            self.status["last_bar"] = state["last_bar"]
            if cfg.profile == "profitunity":
                self.status.update(regime=int(bar.regime), zone=int(bar.zone), zone_count=int(bar.zone_count))
            if quantity > 0:
                previous = Protection(stop, stop_reason) if stop is not None else None
                # 分钟轮询不能在同一根 K 线上先设初始保护、再切换为 ATR 跟踪。
                protection = previous
                if previous is None or new_bar or cfg.close_trail_atr is None:
                    protection = protection_for(bar, cfg, 1, previous)
                if protection is not None:
                    stop, stop_reason = protection.price, protection.reason
                if bullet_exit(bar, cfg, 1):
                    self._latch(state, {"market_exit": True}, "five_bullets")
                    self._flatten(strategy, context, state, regular)
                    return
        if stop is not None:
            stop = _round_trigger(stop, cfg.tick_size, OrderSide.SELL)
            if stop <= 0:
                stop = None
        state["stop"] = stop
        if cfg.profile == "profitunity" and stop is not None:
            state["stop_reason"] = stop_reason
            self.status["protection_source"] = stop_reason
        else:
            state.pop("stop_reason", None)
        atomic_json(self.path, state)
        self.status["protective_stop"] = stop

        # 组合买单分批成交后继续等待余量，同时照常维护保护单；掉池或退出仍会撤买单。
        partial_buy = self.entry_budget is not None and buy is not None and not paused and buy.filled > 0
        signal = None
        if bar is not None and not paused and not partial_buy and (quantity == 0 or stop is not None):
            units = self._position_units(strategy, context, quantity)
            if units is not None:
                signal = entry_signal(bar, cfg, 1, int(quantity > 0), units)
        entry = None
        if signal is not None:
            if cfg.profile == "profitunity":
                self.status["entry_signal"] = signal.reason
            setup_id = signal.setup_id
            center = signal.stamp.isoformat() if setup_id is None else None
            key, value = ("setup_id", setup_id) if setup_id else ("fractal_center", center)
            # 已成交的信号在同一根确认 K 线上只消费一次，重启也会从订单账本恢复。
            if not any(order.filled and order.metadata.get(key) == value for order in history):
                entry = (_round_trigger(signal.price, cfg.tick_size, OrderSide.BUY), center, setup_id)

        # 股数只在创建订单时计算。原有挂单仍按已预留的数量匹配，避免因余额变化反复撤单。
        if buy is not None and not paused and not partial_buy and fresh:
            working_amount = buy.amount if self.entry_budget is not None else cfg.qty_per_unit
            if entry is None or not _same_order(buy, entry[0], working_amount, entry[1], entry[2]):
                self._cancel(context, buy)
                self.status["reason"] = "waiting_entry_cancel"
                # 撤单后留一轮给成交同步。当前保护单可以继续在券商端工作。
                buy = None
                entry = None

        if regular and (stop is not None or entry is not None):
            quote = self.client.get_quote(symbol)
            latest = float(quote.last_done or 0)
            if not is_tradable_quote(quote, now) or not math.isfinite(latest) or latest <= 0:
                self.status["reason"] = "quote_stale_or_suspended"
                return
        else:
            latest = None

        if stop is not None and latest is not None and latest <= stop:
            if _same_order(sell, stop, quantity):
                if buy is not None:
                    self._cancel(context, buy)
                self.status["reason"] = "waiting_protection_fill"
                return
            # 缺少匹配保护单且触发价已被跌穿。此时继续挂 MIT 会选错方向，改走市价退出。
            self._latch(state, {"market_exit": True}, f"{stop_reason}_crossed")
            self._flatten(strategy, context, state, regular)
            return
        if sell is not None and sell.order_type != OrderType.STOP.value:
            self.status["reason"] = "exit_order_working"
            return
        if sell is not None and (quantity == 0 or (latest is not None and stop is not None
                                                   and not _same_order(sell, stop, quantity))):
            self._cancel(context, sell)
            self.status["reason"] = "waiting_protection_cancel"
            return
        if quantity > 0 and sell is None and latest is not None and stop is not None:
            self._submit_stop(strategy, context, OrderSide.SELL, stop, quantity, protection_reason=stop_reason)
            self.status["reason"] = "protection_submitted"
            return
        if entry is not None and buy is None and latest is not None:
            price, center, setup_id = entry
            if latest >= price:
                self.status["reason"] = "breakout_already_crossed"
                return
            amount, distance = cfg.qty_per_unit, None
            if self.entry_budget is not None:
                # 加仓按当前生效的保护价计算风险，避免在同一根信号上重复推进止损。
                protection = stop if stop is not None else ratchet_stop(bar, cfg, 1)
                if protection is not None:
                    protection = _round_trigger(protection, cfg.tick_size, OrderSide.SELL)
                if protection is None or not 0 < protection < price:
                    self.status["reason"] = "missing_entry_protection"
                    return
                distance = float(Decimal(str(price)) - Decimal(str(protection)))
                amount, blocked = self.entry_budget.shares(context, symbol, price, quantity, distance, amount)
                if blocked:
                    self.status["reason"] = blocked
                    return
            elif not context.has_balance("USD", price * amount, market=strategy.market):
                self.status["reason"] = "insufficient_entry_cash"
                return
            self._submit_stop(strategy, context, OrderSide.BUY, price, amount, center, distance, setup_id=setup_id)
            self.status.update(reason="entry_submitted", entry_shares=amount)


class BillWilliamsFractalStrategy(TradingStrategy):
    market = "LONGBRIDGE"

    def __init__(self, symbol, time_frame, settings, runtime, *, entry_enabled=True):
        self.settings, self.runtime, self.time_frame = settings, runtime, time_frame
        self.entry_enabled = entry_enabled
        self.data_key = f"{symbol}-bw-fractal-{time_frame}"
        self.minimum_bars = settings.minimum_bars
        sources = [DataSource(identifier=self.data_key, market=self.market, symbol=f"{symbol}/USD",
                              time_frame=time_frame, data_type=DataType.OHLCV, pandas=True,
                              warmup_window=max(300, self.minimum_bars))]
        # 1m 行情给事件循环提供撮合与对账心跳。分形只读取上方的主周期数据源。
        sources.append(DataSource(identifier=f"{symbol}-bw-heartbeat", market=self.market,
                                  symbol=f"{symbol}/USD", time_frame="1m", data_type=DataType.OHLCV,
                                  pandas=True, warmup_window=2))
        sources.append(DataSource(identifier=f"{symbol}-bw-ticker", market=self.market,
                                  symbol=f"{symbol}/USD", data_type=DataType.TICKER))
        super().__init__(algorithm_id="bill-williams-fractal", strategy_id=self.data_key,
                         symbols=[symbol], data_sources=sources, schedule=Schedule.every(1, TimeUnit.MINUTE))
        self.set_parameters(settings_payload(settings))

    def run_strategy(self, context, data):
        self.runtime.step(self, context, data)


def paper_settings(path, tick_size, profile=None):
    settings = load_settings(path, tick_size, profile=profile, allow_shorts=False)
    if (not settings.allow_longs or settings.allow_shorts or settings.allow_reverse
            or settings.target_r is not None or settings.qty_per_unit % 1):
        raise ValueError("Paper trading requires long-only whole shares and the fractal stop/bullet exits")
    return settings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("check", "paper"), default="check")
    parser.add_argument("--symbol", default="SPY.US")
    parser.add_argument("--time-frame", choices=TIME_FRAMES, default="1h")
    parser.add_argument("--tick-size", type=float, default=0.01)
    parser.add_argument("--settings", type=Path)
    parser.add_argument("--profile", choices=PROFILES)
    parser.add_argument("--capital", type=float, default=100_000)
    parser.add_argument("--iterations", type=int, default=0, help="0 = continue until interrupted")
    parser.add_argument("--directory", type=Path)
    parser.add_argument("--env-file", type=Path, default=DIRECTORY / ".env")
    parser.add_argument("--peer-directory", type=Path, action="append", default=[])
    args = parser.parse_args()
    if args.iterations < 0:
        parser.error("--iterations must be nonnegative")
    if not math.isfinite(args.capital) or args.capital <= 0:
        parser.error("--capital must be positive and finite")
    symbol = us_symbol(args.symbol)
    try:
        settings = paper_settings(args.settings, args.tick_size, args.profile)
    except (OSError, TypeError, ValueError) as exc:
        parser.error(str(exc))
    label = f"{symbol}-{args.time_frame}"
    if settings.profile == "profitunity":
        label += "-profitunity"
    directory = args.directory or DIRECTORY / "resources" / "paper" / label
    load_dotenv(args.env_file, encoding="utf-8-sig")
    client = LongbridgeClient(LongbridgeOAuthCredential(), paper=True, trading_enabled=False, yahoo_warmup=True)
    try:
        with single_runner(directory):
            app = configure_app(client, directory, args.capital,
                                order_executor=LongbridgeOrderExecutor(client, paper_stop_orders=True))
            app.container.portfolio_sync_service.add_kwargs(check_initialized_cash=False)
            binding = directory / "strategy.json"
            identity = {"symbol": symbol, "time_frame": args.time_frame, "settings": settings_payload(settings)}
            if binding.exists() and json.loads(binding.read_text()) != identity:
                parser.error("Strategy settings differ from this paper ledger; choose another directory")
            atomic_json(binding, identity)
            strategy = BillWilliamsFractalStrategy(symbol, args.time_frame, settings,
                                                   FractalPaperControls(client, directory))
            app.add_strategy(strategy)
            checks = preflight(client, app, (symbol,), args.capital, time_frame=args.time_frame,
                               minimum_bars=strategy.minimum_bars, peer_directories=args.peer_directory,
                               allow_external_positions=True, exclusive_symbols=(symbol,),
                               order_book_required=False)
            atomic_json(directory / "preflight.json", checks)
            print(json.dumps(checks, indent=2), flush=True)
            if args.mode == "check":
                return 0 if checks["ready"] else 2
            client.trading_enabled = True

            def tick():
                # 每轮在框架同步完订单后对账。对账故障阻止新买单，已有保护和退出仍可执行。
                return runtime_report(client, app, directory, app.run(number_of_iterations=1),
                                      recent_order_limit=10)

            def check_account(_strategy, _context, _data):
                try:
                    account = reconcile_account(client, app, args.capital, args.peer_directory,
                                                allow_external_positions=True, exclusive_symbols=(symbol,))
                    client.entry_blockers = account["entry_blockers"]
                except Exception as exc:
                    client.entry_blockers = [f"Account reconciliation failed: {exc}"]

            class Reconciliation:
                execute = staticmethod(check_account)

            app.on_strategy_run(Reconciliation())
            run_iterations(tick, args.iterations, directory, "paper")
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
