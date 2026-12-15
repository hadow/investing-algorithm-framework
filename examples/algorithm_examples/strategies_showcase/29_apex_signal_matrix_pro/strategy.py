# SPDX-License-Identifier: GPL-3.0-or-later
"""框架策略入口：研究层输出双向信号，长桥模拟执行层管理美股多头。"""

from dataclasses import replace
from datetime import datetime, timezone
import logging
import math

import pandas as pd

from investing_algorithm_framework import (
    ConflictPolicy, DataSource, DataType, PositionSize, Schedule, Signal,
    SignalSide, TimeUnit, TradingStrategy, signal_series_from_column,
)
from investing_algorithm_framework.infrastructure.longbridge import us_symbol
from investing_algorithm_framework.infrastructure.longbridge.portfolio import PortfolioLimitExecutor
from investing_algorithm_framework.infrastructure.longbridge.runtime import RuntimeControls, WORKING

from .engine import Settings, evaluate, exit_reason, target_room
from .market import BASE, HIGHER, HISTORY


logger = logging.getLogger(__name__)
ENTRY_DELAY = 120


class ASMExecutor(PortfolioLimitExecutor):
    def cap_entry_amount(self, intent, context, metadata, amount, depth):
        symbol = us_symbol(intent.full_symbol)
        if vars(self.client).get("entry_blockers"):
            return self.decline(intent, "account_entry_blocked")
        if symbol in vars(self.client).get("external_positions", {}):
            return self.decline(intent, "external_position_on_symbol")
        close_time = datetime.fromisoformat(metadata["signal_close_time"])
        age = (datetime.now(timezone.utc) - close_time).total_seconds()
        if not 0 <= age < ENTRY_DELAY:
            return self.decline(intent, "entry_signal_expired")
        if not depth.bids or not depth.asks:
            return self.decline(intent, "missing_order_book")
        bid, ask = float(depth.bids[0].price), float(depth.asks[0].price)
        stop, target = metadata["initial_stop_price"], metadata["structure_target"]
        if not (math.isfinite(bid) and math.isfinite(ask) and 0 < stop < bid <= ask < target):
            return self.decline(intent, "book_outside_structure_bracket")
        # 信号收盘价只用于构建地图。下单时以卖一价重估剩余空间及整股风险。
        if (target - ask) / (ask - stop) < metadata["min_structure_rr"]:
            return self.decline(intent, "executable_structure_rr_below_minimum")
        return super().cap_entry_amount(intent, context, metadata, amount, depth)


class ASMRuntime(RuntimeControls):
    def _load(self, strategy):
        self.state = super()._load(strategy)
        return self.state

    def _maintain_limits(self, strategy, context, state, now, orders):
        if not strategy.entry_enabled:
            for order in orders:
                if order.order_side == "BUY":
                    self._cancel(context, order)
            orders = self._orders(strategy, context)
        super()._maintain_limits(strategy, context, state, now, orders)


class ApexSignalMatrix(TradingStrategy):
    market = "LONGBRIDGE"
    time_frame = BASE
    minimum_bars = 1  # 公共水位检查订阅窗口，策略随后独立检查补齐后的长窗。
    entry_max_delay_seconds = ENTRY_DELAY

    def __init__(self, symbol, history=None, *, settings=None, runtime=None, executor=None,
                 entry_enabled=True, min_room=.75, risk_fraction=.005):
        symbol = us_symbol(symbol)
        self.settings = settings or Settings()
        self.history, self.runtime = history, runtime
        self.entry_enabled, self.min_room, self.risk_fraction = entry_enabled, min_room, risk_fraction
        self.data_key, self.higher_key = f"asm:{symbol}:{BASE}", f"asm:{symbol}:{HIGHER}"
        sources = [
            DataSource(identifier=key, market=self.market, symbol=f"{symbol}/USD",
                       time_frame=period, data_type=DataType.OHLCV, pandas=True,
                       warmup_window=HISTORY[period])
            for key, period in ((self.data_key, BASE), (self.higher_key, HIGHER))
            if period == BASE or self.settings.use_htf
        ]
        if runtime:
            sources.extend((
                # 分钟钟源让待撤、待卖状态可以重试，决策仍只读小时 K 线。
                DataSource(identifier=f"asm:{symbol}:clock", market=self.market,
                           symbol=f"{symbol}/USD", time_frame="1m", data_type=DataType.OHLCV,
                           pandas=True, warmup_window=2),
                DataSource(identifier=f"asm:{symbol}:ticker", market=self.market,
                           symbol=f"{symbol}/USD", data_type=DataType.TICKER),
            ))
        super().__init__(
            algorithm_id="apex-signal-matrix-pro", strategy_id=f"asm-pro-{symbol}",
            symbols=[symbol], data_sources=sources,
            schedule=Schedule.every(1 if runtime else 60, TimeUnit.MINUTE),
            position_sizes=[PositionSize(percentage_of_portfolio=10)],
            conflict_policy=ConflictPolicy.long_only() if runtime else ConflictPolicy(),
            executor=executor,
        )

    def prepare(self, data):
        """返回研究及账户共同使用的分数、事件和交易地图。"""
        bars, higher = data[self.data_key], data.get(self.higher_key)
        if self.history is None:
            ends = data.get("higher_ends")
            if ends is None and higher is not None:
                # 常规时段研究可使用 4h 名义结束时点，最后一根提前收盘后没有
                # 后续基础 K 线可受影响。扩展时段研究请传入交易所实际收盘时间。
                ends = higher.index + pd.Timedelta(hours=4)
            return evaluate(bars, higher, higher_ends=ends, settings=self.settings)
        if self.runtime:
            now = self.runtime.clock()
            bars = self.history.warm(self.symbols[0], BASE, bars, now)
            if self.settings.use_htf and higher is not None and not higher.empty:
                higher = self.history.warm(self.symbols[0], HIGHER, higher, now)
        if self.settings.use_htf and higher is None:
            raise ValueError("Missing 4h candles")
        return self.history.evaluate(bars, higher, self.settings)

    def generate_signal_series(self, data):
        frame = self.prepare(data)
        for column, side in (
            ("signal_long", SignalSide.OPEN_LONG), ("signal_short", SignalSide.OPEN_SHORT),
            ("exit_long", SignalSide.CLOSE_LONG), ("exit_short", SignalSide.CLOSE_SHORT),
        ):
            yield signal_series_from_column(frame, column, symbol=self.symbols[0],
                                            side=side, source="asm_pro")

    def generate_risk_signals(self, context):
        # ASM 的保护条件由 _generate_core_signals 用已收盘 K 线统一评估。
        return ()

    def _entry(self, row, direction):
        side = "long" if direction == 1 else "short"
        stop = float(row[f"stop_{side}"])
        risk = direction * (row.Close - stop)
        signal_side = SignalSide.OPEN_LONG if direction == 1 else SignalSide.OPEN_SHORT
        metadata = {
            "signal_bar": row.name.isoformat(),
            "signal_close": float(row.Close),
            "initial_stop_price": stop,
            "initial_trail": float(row[f"trail_{side}"]),
            "score": float(row[f"score_{side}"]),
            "confidence": float(row.confidence),
            "strong": bool(row[f"strong_{side}"]),
            "risk_fraction": self.risk_fraction,
            **{f"tp{i}": float(row.Close + direction * risk * multiple)
               for i, multiple in enumerate(self.settings.targets, 1)},
        }
        if self.runtime:
            # 计算实际结束时刻，包含收市缩短的最后一根。
            close_time = self.history.ends(pd.DatetimeIndex([row.name]), BASE)[0]
            target, room = target_room(row, self.settings, side)
            if not math.isfinite(room) or room < self.min_room or stop <= 0:
                self.runtime.status["entry_decline"] = "insufficient_structure_adjusted_room"
                return None
            metadata.update(signal_close_time=close_time.isoformat(), structure_target=target,
                            structure_rr=room, min_structure_rr=self.min_room)
        return Signal(self.symbols[0], signal_side, source="asm_pro", metadata=metadata)

    def _position_entry(self, context):
        trades = context.get_open_trades(target_symbol=self.symbols[0], market=self.market)
        for trade in trades:
            if trade.strategy_id == self.strategy_id:
                return trade.buy_order
        orders = context.get_orders(target_symbol=self.symbols[0], market=self.market, order_side="BUY")
        return next((order for order in orders
                     if order.strategy_id == self.strategy_id and order.status in WORKING), None)

    def _position_exit(self, order, frame, scores_ready):
        metadata = order.metadata
        anchor = datetime.fromisoformat(metadata["signal_bar"])
        stop = float(metadata["initial_stop_price"])
        trail = float(metadata["initial_trail"])
        if not (math.isfinite(stop) and stop > 0 and math.isfinite(trail)):
            raise ValueError(f"Invalid persisted ASM protection prices for {order.id}")
        state = self.runtime.state
        tracker = state.get("asm_position")
        price_through = score_through = anchor
        # 以实际买单为锚固定初始保护价。重复买点或虚拟地图反手都不改旧仓保护价。
        # 逐根补算水位之后的退出，防止重启后漏掉已在后续 K 线收回的止损。
        if tracker and tracker["order_id"] == str(order.id):
            price_through = datetime.fromisoformat(tracker["bar"])
            score_through = datetime.fromisoformat(tracker.get("score_bar", tracker["bar"]))
            trail = float(tracker["trail"])
        last = min(price_through, score_through) if scores_ready else price_through
        for row in frame.loc[frame.index > last].itertuples():
            check_price = row.Index > price_through
            check_scores = (scores_ready and row.Index > score_through
                            and math.isfinite(row.score_long) and math.isfinite(row.score_short))
            if check_price:
                trail = max(trail, row.trail_long)
                price_through = row.Index
            if check_scores:
                score_through = row.Index
            reason = exit_reason(
                row.Close, stop if check_price else math.nan, trail if check_price else math.nan,
                row.score_long if check_scores else math.nan,
                row.score_short if check_scores else math.nan, 1, self.settings.exit,
            )
            state["asm_position"] = {
                "order_id": str(order.id), "bar": price_through.isoformat(),
                "score_bar": score_through.isoformat(), "trail": trail,
            }
            if reason:
                data = {"market_exit": True, "signal_bar": row.Index.isoformat(),
                        "signal_close": float(row.Close), "initial_stop_price": stop,
                        "trailing_stop_price": trail}
                source = f"asm_{reason}"
                # 优先落盘退出承诺，再由公共运行器推进水位和撤单／卖出。
                self.runtime._latch(state, data, source)
                return Signal(self.symbols[0], SignalSide.CLOSE_LONG, source=source, metadata=data)
        return None

    def _generate_core_signals(self, context, data):
        if not self.runtime:
            frame = self.prepare(data)
            if frame.empty:
                return
            row = frame.iloc[-1]
            for side, direction, close_side in (("long", 1, SignalSide.CLOSE_LONG),
                                                ("short", -1, SignalSide.CLOSE_SHORT)):
                if row[f"signal_{side}"]:
                    yield self._entry(row, direction)
                if row[f"exit_{side}"]:
                    yield Signal(self.symbols[0], close_side, source=f"asm_{row.exit_reason}",
                                 metadata={"signal_bar": row.name.isoformat()})
            return

        order = self._position_entry(context)
        try:
            frame = self.prepare(data)
            scores_ready = True
        except Exception as exc:
            if order is None:
                raise
            # 高周期或回补接口断开时，已确认的基础周期仍可检查持仓保护价。
            self.runtime.status["error"] = str(exc)
            frame = evaluate(data[self.data_key], settings=replace(self.settings, use_htf=False))
            scores_ready = False
        row = frame.iloc[-1]
        self.runtime.status.update(
            score_long=float(row.score_long) if math.isfinite(row.score_long) else None,
            score_short=float(row.score_short) if math.isfinite(row.score_short) else None,
            regime=str(row.regime),
        )
        if order is not None:
            signal = self._position_exit(order, frame, scores_ready)
        else:
            self.runtime.state.pop("asm_position", None)
            signal = self._entry(row, 1) if self.entry_enabled and row.signal_long and not row.exit_long else None
        if signal is not None:
            yield signal

    def generate_signals(self, context, data):
        if self.runtime:
            yield from self.runtime.generate(self, context, data)
        else:
            yield from self._generate_core_signals(context, data)

    def run_strategy(self, context, data):
        if not self.runtime:
            return super().run_strategy(context, data)
        try:
            return super().run_strategy(context, data)
        except Exception as exc:
            logger.exception("ASM strategy failed for %s", self.symbols[0])
            self.runtime.status.update(reason="strategy_error", error=str(exc))
            self.traces = [("runtime.error", str(exc))]
