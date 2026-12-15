"""把 VWAP 触带信号接入框架，长桥委托与账户记账仍由既有服务负责。"""

from datetime import datetime, timedelta, timezone
import logging
import math
import pandas as pd

from investing_algorithm_framework import (
    ConflictPolicy, DataSource, DataType, PositionSize, Schedule, Signal,
    SignalSide, TimeUnit, TradingStrategy, signal_series_from_column,
)
from investing_algorithm_framework.infrastructure.longbridge import (
    _quote_request, sdk, us_calendar, us_session_close, us_symbol, us_trading_dates,
)
from investing_algorithm_framework.infrastructure.data_providers.longbridge import candle_frame
from investing_algorithm_framework.infrastructure.longbridge.execution import is_tradable_quote
from investing_algorithm_framework.infrastructure.longbridge.portfolio import PortfolioLimitExecutor
from investing_algorithm_framework.infrastructure.longbridge.runtime import WORKING, RuntimeControls, utc

if __package__:
    from .session_vwap import NY, prepare_bars, trend_allows
else:
    from session_vwap import NY, prepare_bars, trend_allows

logger = logging.getLogger(__name__)
ENTRY_MAX_DELAY_SECONDS = 90


class VWAPExecutor(PortfolioLimitExecutor):
    def __init__(self, client, *, ranked=False, fee_bps=2.5, exit_slip_bps=2, **kwargs):
        super().__init__(client, **kwargs)
        if not all(math.isfinite(x) and 0 <= x < 10000 for x in (fee_bps, exit_slip_bps)):
            raise ValueError("Ranking costs must be finite and between 0 and 10000 bps")
        self.ranked = ranked
        self.fee = fee_bps / 10000
        self.exit_slip = exit_slip_bps / 10000

    def _entry_score(self, metadata, depth):
        if not depth.bids or not depth.asks:
            raise ValueError("missing_order_book")
        try:
            bid, ask = float(depth.bids[0].price), float(depth.asks[0].price)
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid_order_book_price") from exc
        if not (math.isfinite(bid) and math.isfinite(ask) and 0 < bid <= ask):
            raise ValueError("invalid_order_book_price")
        if (ask - bid) / ((ask + bid) / 2) > self.max_spread_fraction:
            raise ValueError("spread_above_limit")
        stop, target = metadata["initial_stop_price"], metadata["target_price"]
        if not (math.isfinite(stop) and math.isfinite(target) and 0 < stop < ask < target):
            raise ValueError("ask_outside_entry_bracket")
        if bid <= stop:
            raise ValueError("bid_at_or_below_initial_stop")
        # 入场已按卖一计价。退出在目标价基础上扣滑点及半边当前价差，并计双边手续费。
        estimated_exit = target * (1 - self.exit_slip) - (ask - bid) / 2
        reward = estimated_exit - ask - self.fee * (ask + estimated_exit)
        if reward <= 0:
            raise ValueError("nonpositive_net_target_space")
        return reward / (ask - stop)

    def rank_entry(self, signal):
        if vars(self.client).get("entry_blockers"):
            raise ValueError("account_entry_blocked")
        if signal.symbol in vars(self.client).get("external_positions", {}):
            raise ValueError("external_position_on_symbol")
        quote = self.client.get_quote(signal.symbol)
        if not is_tradable_quote(quote, datetime.now(timezone.utc)):
            raise ValueError("quote_stale_or_suspended")
        return self._entry_score(signal.metadata, self.client.get_depth(signal.symbol))

    def cap_entry_amount(self, intent, context, metadata, amount, depth):
        if vars(self.client).get("entry_blockers"):
            return self.decline(intent, "account_entry_blocked")
        if us_symbol(intent.full_symbol) in vars(self.client).get("external_positions", {}):
            return self.decline(intent, "external_position_on_symbol")
        # 和父类共用同一份盘口。下界由父类 initial_stop_price 校验，上界在这里检查；
        # 等待信号确认时若价格已反弹到目标，直接跳过，不能把目标跟随价格上移。
        if float(depth.asks[0].price) >= metadata["target_price"]:
            return self.decline(intent, "ask_at_or_above_vwap_target")
        try:
            self._entry_score(metadata, depth)
        except ValueError as exc:
            return self.decline(intent, str(exc))
        bar_close = utc(datetime.fromisoformat(metadata["signal_bar"])) + timedelta(minutes=5)
        signal_age = (datetime.now(timezone.utc) - bar_close).total_seconds()
        if not 0 <= signal_age < ENTRY_MAX_DELAY_SECONDS:
            return self.decline(intent, "entry_signal_expired")
        if self.ranked:
            # 排序后盘口可能已变化。实际下单前重算空间，并用成交或工作买单占用风险组。
            group = metadata["risk_group"]
            exposure = [t.buy_order for t in context.get_open_trades(market="LONGBRIDGE")]
            exposure.extend(
                order for order in context.get_orders(market="LONGBRIDGE", order_side="BUY")
                if order.status in WORKING
            )
            if any(order.metadata.get("risk_group") == group for order in exposure):
                return self.decline(intent, "risk_group_occupied")
        return super().cap_entry_amount(intent, context, metadata, amount, depth)


class SessionControls(RuntimeControls):
    def _maintain_limits(self, strategy, context, state, now, orders):
        if not strategy.entry_enabled:
            for order in orders:
                if order.order_side == "BUY":
                    self._cancel(context, order)
            orders = self._orders(strategy, context)
        super()._maintain_limits(strategy, context, state, now, orders)

    def generate(self, strategy, context, data):
        # 日终退出独立于 5m 信号和成交量。先持久化退出意图，再由公共运行控制
        # 撤单、等待券商确认并重查数量；部分成交或重启都继续同一 exit_id。
        now = self.clock()
        day = now.astimezone(NY).date()
        state = self._load(strategy)
        orders = self._orders(strategy, context)
        close = us_session_close(us_calendar(self.client, day, day), day)
        cutoff = close is not None and now >= close - timedelta(minutes=5)
        trades = context.get_open_trades(target_symbol=strategy.symbols[0],
                                         market=strategy.market)
        carried = (any(utc(t.opened_at).astimezone(NY).date() < day for t in trades)
                   or any(utc(o.created_at).astimezone(NY).date() < day for o in orders))
        if cutoff or carried or state["exit"]:
            self.status = {"reason": "entry_window_closed", "last_bar": state["last_bar"]}
            self._cancelled_this_tick = set()
            if not state["exit"] and (orders or trades or self._quantity(strategy, context)):
                self._latch(state, {"market_exit": True}, "session_end")
            if state["exit"]:
                if any(str(o.id) in getattr(self.client, "order_issues", {}) for o in orders):
                    self.status["reason"] = "order_sync_pending"
                    return
                yield from self._exit_signal(strategy, context, state)
            return
        yield from super().generate(strategy, context, data)


class AnchoredSessionVWAP(TradingStrategy):
    time_frame = "5m"
    market = "LONGBRIDGE"
    # 公共控制先确认最新一根；计算层会从开盘补齐历史，再检查前 20 根量均线。
    minimum_bars = 1
    entry_max_delay_seconds = ENTRY_MAX_DELAY_SECONDS

    def __init__(self, symbol="SPY.US", spy_filter=False, runtime=None, executor=None,
                 *, entry_enabled=True, risk_group=None):
        target = us_symbol(symbol)
        self.symbol = f"{target}/USD"
        self.runtime = runtime
        self.entry_enabled = entry_enabled
        self.risk_group = risk_group
        self._collected_signals = None
        self.spy_filter = spy_filter
        self._history = {}
        self.data_key = f"{target}-vwap-5m"
        self.spy_key = "SPY.US-vwap-5m"
        sources = []
        for ticker in dict.fromkeys([target] + (["SPY.US"] if spy_filter else [])):
            sources.append(DataSource(identifier=f"{ticker}-vwap-5m", market=self.market,
                                      symbol=f"{ticker}/USD", time_frame="5m",
                                      data_type=DataType.OHLCV, pandas=True, warmup_window=300))
        if runtime:
            sources.extend([
                DataSource(identifier=f"{target}-risk-1m", market=self.market,
                           symbol=self.symbol, time_frame="1m", data_type=DataType.OHLCV,
                           pandas=True, warmup_window=2),
                DataSource(identifier=f"{target}-ticker", market=self.market,
                           symbol=self.symbol, data_type=DataType.TICKER),
            ])
        super().__init__(algorithm_id="anchored-session-vwap",
                         strategy_id=f"session-vwap-{target}", symbols=[target],
                         data_sources=sources, position_sizes=[PositionSize(percentage_of_portfolio=5)],
                         schedule=Schedule.every(1 if runtime else 5, TimeUnit.MINUTE),
                         conflict_policy=ConflictPolicy.long_only(), executor=executor)
        self.set_parameters({"symbol": target, "spy_filter": spy_filter})

    def _bars(self, data, key):
        bars = data[key]
        if self.runtime is None or bars.empty:
            return bars
        # SDK 订阅快照可能仅有最近几十根。午间冷启动时回补当日和前两场，
        # 当前仍形成的 K 线绝不能混入；同一时间戳以推送确认的数据为准。
        last = bars.index[-1]
        day = last.tz_convert(NY).date()
        cache = self._history.get(key)
        if cache is None or cache[0] != day:
            client = self.runtime.client
            sessions = sorted(us_trading_dates(us_calendar(client, day - timedelta(days=14), day)))
            # 订阅已覆盖所需区间时直接用推送缓存，避免扩池后每个标的重复请求整日历史。
            if len(sessions) >= 3:
                start = pd.Timestamp(sessions[-3], tz=NY) + pd.Timedelta(hours=9, minutes=30)
                if bars.index[0] <= start:
                    return bars
            history = []
            for session in sessions[-3:]:
                candles = _quote_request(
                    client.quote.history_candlesticks_by_date, key.removesuffix("-vwap-5m"),
                    sdk().Period.Min_5, sdk().AdjustType.NoAdjust,
                    session, session, sdk().TradeSessions.Intraday,
                )
                history.extend(candles)
            snapshot = candle_frame(history, pandas=True).loc[:last]
            self._history[key] = day, snapshot
        merged = pd.concat([self._history[key][1], bars.loc[:last]])
        return merged.loc[~merged.index.duplicated(keep="last")].sort_index()

    def prepare(self, data):
        frame = prepare_bars(self._bars(data, self.data_key))
        if self.spy_filter:
            spy = frame if self.spy_key == self.data_key else prepare_bars(self._bars(data, self.spy_key))
            frame["entry"] &= trend_allows(spy, frame.index)
        return frame

    def generate_signal_series(self, data):
        """仅输出历史开仓候选；冻结价格、分钟退出和真实收益使用 backtest.py。"""
        yield signal_series_from_column(self.prepare(data), "entry", symbol=self.symbols[0],
                                        side=SignalSide.OPEN_LONG, source="session_vwap")

    def _generate_core_signals(self, context, data):
        if not self.entry_enabled:
            return
        frame = self.prepare(data)
        if frame.empty or not frame.entry.iloc[-1]:
            return
        row = frame.iloc[-1]
        yield Signal(self.symbols[0], SignalSide.OPEN_LONG, source="session_vwap",
                     metadata={"signal_bar": row.name.isoformat(), "signal_close": float(row.Close),
                               "initial_stop_price": float(row.stop), "target_price": float(row.vwap),
                               "risk_fraction": 0.005, "risk_group": self.risk_group})

    def generate_risk_signals(self, context):
        trades = [
            trade for trade in context.get_open_trades(target_symbol=self.symbols[0], market=self.market)
            if trade.strategy_id == self.strategy_id
        ]
        if not trades:
            return
        # 使用本地原买单上的绝对价，信号后 VWAP 漂移、分笔成交或重启都不能改变它。
        bid = context.get_latest_price(self.symbol, market=self.market)
        if bid is None or not math.isfinite(bid) or bid <= 0:
            if self.runtime is not None:
                self.runtime.status["risk_check"] = "missing_bid"
            return
        for trade in trades:
            meta = trade.buy_order.metadata
            stop, target = meta["initial_stop_price"], meta["target_price"]
            if not (math.isfinite(stop) and math.isfinite(target) and 0 < stop < target):
                raise ValueError(f"Invalid frozen exit prices for trade {trade.id}")
            if bid <= stop or bid >= target:
                reason = "vwap_stop" if bid <= stop else "vwap_target"
                yield Signal(self.symbols[0], SignalSide.CLOSE_LONG, source=reason,
                             metadata={"risk_exit": True, "trigger_trade_id": trade.id,
                                       "trigger_bid": bid, "initial_stop_price": stop,
                                       "target_price": target})
                return

    def generate_signals(self, context, data):
        if self._collected_signals is not None:
            yield from self._collected_signals
        elif self.runtime is None:
            if context is not None:
                raise RuntimeError("Use paper_app.py for orders or backtest.py for minute replay")
            yield from self._generate_core_signals(context, data)
        else:
            yield from self.runtime.generate(self, context, data)

    def run_collected_signals(self, context, data, signals):
        self._collected_signals = signals
        try:
            self.run_strategy(context, data)
        finally:
            self._collected_signals = None

    def run_strategy(self, context, data):
        if self.runtime is None:
            return super().run_strategy(context, data)
        try:
            return super().run_strategy(context, data)
        except Exception as exc:
            # 单标的历史回补失败不能阻塞另一只 ETF 的平仓；错误写入同轮 health.json。
            logger.exception("VWAP strategy failed for %s", self.symbol)
            self.runtime.status = {"reason": "strategy_error", "error": str(exc)}
            self.traces = [("runtime.error", str(exc))]


class RankedVWAPPortfolio(TradingStrategy):
    """先收齐本轮各标的信号，再按退出优先、入场净空间降序走原有下单阶段。"""

    def __init__(self, members, executor):
        self.members = members
        history = {}
        for member in members:
            member._history = history
        sources = {
            source.get_identifier(): source
            for member in members for source in member.data_sources
        }
        super().__init__(algorithm_id="anchored-session-vwap", strategy_id="ranked-vwap",
                         symbols=[member.symbols[0] for member in members],
                         schedule=Schedule.every(1, TimeUnit.MINUTE),
                         data_sources=list(sources.values()), executor=executor)

    def run_strategy(self, context, data):
        self.context = context
        self.last_signals, self.traces = [], []
        exits, candidates = [], []
        previous = context._current_strategy_id
        # 子策略先消费自己的 K 线和退出水位；下单阶段复用这份信号，避免生成两次。
        try:
            for member in self.members:
                member.traces, member.last_signals = [], []
                context._current_strategy_id = member.strategy_id
                try:
                    signals = list(member.generate_signals(context, data))
                except Exception as exc:
                    logger.exception("VWAP signal failed for %s", member.symbol)
                    member.runtime.status = {"reason": "strategy_error", "error": str(exc)}
                    continue
                self.last_signals.extend(signals)
                for signal in signals:
                    (exits if signal.side.is_close else candidates).append((member, signal))

            for member, signal in exits:
                context._current_strategy_id = member.strategy_id
                member.run_collected_signals(context, data, (signal,))
                self.traces.extend(member.traces)

            entries = []
            for member, signal in candidates:
                try:
                    score = self.executor.rank_entry(signal)
                except ValueError as exc:
                    member.runtime.status["entry_decline"] = str(exc)
                    continue
                except Exception as exc:
                    logger.exception("VWAP entry quote failed for %s", signal.symbol)
                    member.runtime.status["error"] = str(exc)
                    continue
                entries.append((score, signal.symbol, member,
                                signal.with_metadata(entry_rank_score=score)))

            entries.sort(key=lambda item: (-item[0], item[1]))
            for rank, (score, _, member, signal) in enumerate(entries, start=1):
                member.runtime.status.update(entry_rank=rank, entry_rank_score=score)
                context._current_strategy_id = member.strategy_id
                member.run_collected_signals(context, data, (signal,))
                self.traces.extend(member.traces)
                if any(tag == "emit_orders.error" for tag, _ in member.traces):
                    # 提交异常可能已经发往券商。下一轮先对账，再处理新的开仓候选。
                    break
        finally:
            context._current_strategy_id = previous
