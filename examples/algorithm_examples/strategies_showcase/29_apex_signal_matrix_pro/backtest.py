# SPDX-License-Identifier: GPL-3.0-or-later
"""回放 ASM Pro 的信号、逐日选股和组合成交，输出净值与逐笔明细。"""

import argparse
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import date, time
import json
import math
from pathlib import Path
import re

import pandas as pd

from investing_algorithm_framework.infrastructure.longbridge import NEW_YORK
from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from .engine import Settings, evaluate, exit_reason, ohlcv, target_room
from .market import MIN_BASE, MIN_HIGHER
from .pullback import CONFIRMATIONS, PATTERNS, apply_entry_pattern
from .screener import rank_candidate, rank_key, symbols_from_arg


OHLCV = {"Open": "first", "High": "max", "Low": "min", "Close": "last",
         "Volume": lambda values: values.sum(min_count=len(values))}
TRADE_COLUMNS = [
    "symbol", "side", "shares", "signal_close_time", "entry_time", "entry_price",
    "initial_stop", "structure_target", "entry_fee", "exit_signal_close_time",
    "exit_time", "exit_price", "exit_fee", "reason", "net_pnl",
    "entry_kind",
]
POOL_COLUMNS = ["trading_date", "selected_from", "side", "rank", "symbol", "rank_score",
                "turnover_20d", "score", "directional_edge", "structure_rr",
                "observed_at", "active_from"]


@dataclass(frozen=True)
class Parameters:
    capital: float = 100_000
    fee_bps: float = 2.5
    slip_bps: float = 2
    side: str = "long"
    selection: str = "screener"
    pool_size: int = 8
    min_price: float = 10
    min_turnover: float = 25_000_000
    min_room: float = .75
    max_positions: int = 4
    risk_per_trade: float = .005
    total_risk: float = .02
    max_allocation: float = .10
    warmup_base: int = MIN_BASE
    warmup_higher: int = MIN_HIGHER
    entry_pattern: str = "score"
    pullback_score: float = 62
    pullback_confirmation: str = "score"
    trail_basis: str = "rolling"

    def __post_init__(self):
        if (self.side not in ("long", "short", "both")
                or self.selection not in ("screener", "rolling", "fixed")):
            raise ValueError("Invalid direction or selection model")
        if (self.entry_pattern not in PATTERNS or not 0 <= self.pullback_score <= 100
                or self.pullback_confirmation not in CONFIRMATIONS
                or self.trail_basis not in ("rolling", "entry", "pullback_entry")):
            raise ValueError("Invalid research entry pattern, pullback score or trail basis")
        counts = self.pool_size, self.max_positions, self.warmup_base, self.warmup_higher
        if any(type(count) is not int or count < 1 for count in counts):
            raise ValueError("Position, pool and warmup counts must be positive integers")
        if not math.isfinite(self.capital) or self.capital <= 0:
            raise ValueError("Capital must be positive and finite")
        if any(not math.isfinite(x) or not 0 <= x < 10_000 for x in (self.fee_bps, self.slip_bps)):
            raise ValueError("Fees and slippage must be in [0, 10000) bps")
        if any(not 0 < x <= 1 for x in (self.risk_per_trade, self.total_risk, self.max_allocation)):
            raise ValueError("Risk and allocation fractions must be in (0, 1]")
        if any(not math.isfinite(x) or x < 0 for x in (self.min_price, self.min_turnover, self.min_room)):
            raise ValueError("Stock selection thresholds must be finite and nonnegative")


@dataclass
class Position:
    symbol: str
    direction: int
    shares: int
    signal_close_time: pd.Timestamp
    entry_time: pd.Timestamp
    entry_price: float
    initial_stop: float
    structure_target: float
    trail: float
    entry_fee: float
    entry_kind: str
    trail_peak: float | None


@dataclass
class Result:
    summary: dict
    trades: pd.DataFrame
    equity: pd.DataFrame
    universe: pd.DataFrame
    open_positions: pd.DataFrame


def read_bars(paths, symbols=()):
    """读取长表 CSV/Parquet，也支持文件名带美股代码的单标的缓存。"""
    frames = []
    for path in map(Path, paths):
        frame = pd.read_parquet(path) if path.suffix == ".parquet" else pd.read_csv(path)
        if "Datetime" not in frame.columns and "Datetime" in frame.index.names:
            frame = frame.reset_index()
        missing = {"Datetime", *OHLCV} - set(frame.columns)
        if missing:
            raise ValueError(f"{path}: missing columns {sorted(missing)}")
        frame = frame.rename(columns={"symbol": "Symbol"})
        if "Symbol" not in frame:
            match = re.match(r"([A-Z0-9.-]+\.US)(?:-|$)", path.stem)
            if not match:
                raise ValueError(f"{path}: provide Symbol or a filename prefixed by TICKER.US")
            frame["Symbol"] = match[1]
        if not isinstance(frame.Datetime.dtype, pd.DatetimeTZDtype):
            if not frame.Datetime.astype(str).str.contains(r"(?:Z|[+-]\d{2}:?\d{2})$").all():
                raise ValueError(f"{path}: Datetime requires a UTC offset")
        frame["Datetime"] = pd.to_datetime(frame.Datetime, utc=True)
        frames.append(frame)
    grouped = pd.concat(frames, ignore_index=True).groupby("Symbol", sort=True)
    result = {symbol: group.set_index("Datetime").sort_index()
              for symbol, group in grouped if not symbols or symbol in symbols}
    if not result or set(symbols) - result.keys():
        raise ValueError(f"Missing requested symbols: {sorted(set(symbols) - result.keys())}")
    return result


def session_grid(sessions, source_minutes, signal_minutes=60):
    if source_minutes not in (1, 5, 30, 60) or signal_minutes not in (30, 60) or (
        signal_minutes % source_minutes
    ):
        raise ValueError("Source (1, 5, 30, 60) must divide the signal period (30 or 60 minutes)")
    days = []
    for row in sessions.itertuples(index=False):
        day, close = date.fromisoformat(str(row.Date)), time.fromisoformat(str(row.Close))
        if close not in (time(13), time(16)) or (days and day <= days[-1].day.iloc[-1]):
            raise ValueError(f"Invalid or unsorted US trading session: {day}")
        first = pd.Timestamp.combine(day, time(9, 30)).tz_localize(NEW_YORK).tz_convert("UTC")
        end = pd.Timestamp.combine(day, close).tz_localize(NEW_YORK).tz_convert("UTC")
        index = pd.date_range(first, end, freq=f"{source_minutes}min", inclusive="left")
        clock = pd.DataFrame({"day": day}, index=index)
        for minutes, label in ((signal_minutes, "base"), (240, "higher")):
            length = pd.Timedelta(minutes=minutes)
            starts = first + ((index - first) // length) * length
            clock[label] = starts
            clock[f"{label}_end"] = (starts + length).where(starts + length <= end, end)
        days.append(clock)
    if not days:
        raise ValueError("Empty exchange calendar")
    return pd.concat(days)


def _prepare(bars, grid, cfg):
    checked = ohlcv(bars)
    missing = grid.index.difference(checked.index)
    if len(missing):
        raise ValueError(f"{len(missing)} required bars missing, first {missing[0]}")
    regular = checked.reindex(grid.index)
    base = regular.groupby(grid.base).agg(OHLCV)
    higher = regular.groupby(grid.higher).agg(OHLCV)
    higher_ends = grid.groupby("higher").higher_end.first()
    frame = evaluate(base, higher, higher_ends=higher_ends, settings=cfg)
    workload = grid.groupby("base").agg({"day": "first", "base_end": "first"})
    frame = frame.join(workload)
    approximate_turnover = (regular.Close * regular.Volume).groupby(grid.day).sum(min_count=1)
    return frame, higher_ends, approximate_turnover


def _selections(frames, turnover, cfg, params, sides, *, start=None, end=None):
    if params.selection == "fixed":
        return {}, []
    reference = next(iter(frames.values()))
    # 所有模式的流动性都只用前一交易日及其之前的实际成交额。
    rolling = turnover.rolling(20, min_periods=20).mean().shift()
    previous = reference[["day", "base_end"]].shift()
    clock = zip(reference.index, reference.day, previous.day, previous.base_end)
    if params.selection == "screener":
        clock = (row for row in clock if row[1] != row[2])
    prior_stamp = pd.Series(reference.index, index=reference.index).shift()
    symbols = sorted(frames)
    membership, records = {}, []
    for stamp, today, observed_day, observed_at in clock:
        if (pd.isna(observed_at) or (start is not None and today < start)
                or (end is not None and today > end)):
            continue
        if pd.Timestamp(observed_at) > stamp:
            raise ValueError("Stock pool snapshot uses a bar that has not closed")
        turnover_row = rolling.loc[today]
        if not (turnover_row >= params.min_turnover).any():
            continue
        source_stamp = prior_stamp.at[stamp]
        members = {}
        for side in sides:
            score_rows = []
            for symbol in symbols:
                try:
                    score_rows.append(rank_candidate(
                        symbol, frames[symbol].loc[source_stamp], turnover_row[symbol], cfg,
                        side=side, min_price=params.min_price,
                        min_turnover=params.min_turnover, min_room=params.min_room,
                    ))
                except ValueError:
                    continue
            for rank, row in enumerate(sorted(score_rows, key=rank_key)[:params.pool_size], start=1):
                members[(row["symbol"], side)] = rank
                records.append({
                    "trading_date": today, "selected_from": observed_day, "side": side,
                    "rank": rank, "observed_at": observed_at, "active_from": stamp,
                    **{key: row[key] for key in POOL_COLUMNS[4:-2]},
                })
        membership[stamp if params.selection == "rolling" else today] = members
    return membership, records


def _entry_anchored(params, entry_kind):
    return params.trail_basis == "entry" or (
        params.trail_basis == "pullback_entry" and entry_kind == "pullback"
    )


def replay(frames, membership, start, end, cfg, params):
    """每个时点先成交待退出，再尝试待入场，最后读取当根 K 线的收盘信号。"""
    symbols = sorted(frames)
    reference = frames[symbols[0]]
    index = reference.index[(reference.day >= start) & (reference.day <= end)]
    fee, slip = params.fee_bps / 10_000, params.slip_bps / 10_000
    cash, peak = params.capital, params.capital
    positions, exits, entries = {}, {}, []
    trades, curve, skipped = [], [], Counter()
    sides = ("long", "short") if params.side == "both" else (params.side,)

    for stamp in index:
        bars = {symbol: frames[symbol].loc[stamp] for symbol in symbols}
        session = bars[symbols[0]].day
        close_time = bars[symbols[0]].base_end
        for symbol, (reason, signal_time) in exits.items():
            pos = positions.pop(symbol)
            price = float(bars[symbol].Open) * (1 - slip * pos.direction)
            exit_fee = pos.shares * price * fee
            cash += pos.direction * pos.shares * price - exit_fee
            trades.append({
                **asdict(pos),
                "side": "long" if pos.direction == 1 else "short",
                "exit_signal_close_time": signal_time, "exit_time": stamp, "exit_price": price,
                "exit_fee": exit_fee, "reason": reason,
                "net_pnl": pos.direction * pos.shares * (price - pos.entry_price)
                           - pos.entry_fee - exit_fee,
            })
        exits.clear()
        for _, symbol, side, signal, direction, kind in entries:
            # 收市信号到次日已经过期。持仓退出可以跨隔夜等第一笔可交易的开盘。
            if session != signal.day or signal.base_end != stamp:
                skipped["expired_entry"] += 1
                continue
            if len(positions) >= params.max_positions or symbol in positions:
                skipped["portfolio_slots"] += 1
                continue
            price = float(bars[symbol].Open) * (1 + slip * direction)
            stop = float(signal[f"stop_{side}"])
            target, _ = target_room(signal, cfg, side)
            distance = direction * (price - stop)
            reward = direction * (target - price)
            if stop <= 0 or distance <= 0 or reward <= 0 or reward / distance < params.min_room:
                skipped["opening_price_outside_bracket"] += 1
                continue
            net = cash + sum(p.direction * p.shares * float(bars[s].Open)
                             for s, p in positions.items())
            gross = sum(p.shares * float(bars[s].Open) for s, p in positions.items())
            risk_left = net * params.total_risk - sum(
                p.shares * abs(p.entry_price - p.initial_stop) for p in positions.values()
            )
            # 空头卖出所得留作抵押，多空共用风险和总敞口额度，不以卖空额做杠杆。
            qty = math.floor(min(net * params.risk_per_trade / distance, risk_left / distance,
                                 net * params.max_allocation / price,
                                 (net - gross) / (price * (1 + fee))))
            if qty < 1:
                skipped["below_one_share"] += 1
                continue
            entry_fee = qty * price * fee
            cash -= direction * qty * price + entry_fee
            anchored = _entry_anchored(params, kind)
            trail = (price - direction * signal.atr * cfg.trail_atr if anchored
                     else float(signal[f"trail_{side}"]))
            positions[symbol] = Position(symbol, direction, qty, signal.base_end, stamp, price,
                                         stop, target, trail, entry_fee, kind,
                                         price if anchored else None)
        entries.clear()

        for symbol, pos in positions.items():
            bar = bars[symbol]
            own, other = ("long", "short") if pos.direction == 1 else ("short", "long")
            # 每笔成交只沿用自己的初始止损和跟踪线，后续同向信号不会重置保护线。
            trail_base = float(bar[f"trail_{own}"])
            if pos.trail_peak is not None:
                # 回踩入场研究可只从成交后开始累计极值，避免将成交前的波峰当作浮盈。
                extreme = bar.High if pos.direction == 1 else bar.Low
                pos.trail_peak = (max(pos.trail_peak, extreme) if pos.direction == 1
                                  else min(pos.trail_peak, extreme))
                trail_base = pos.trail_peak - pos.direction * bar.atr * cfg.trail_atr
            pos.trail = max(pos.trail, trail_base) if pos.direction == 1 else min(pos.trail, trail_base)
            reason = exit_reason(bar.Close, pos.initial_stop, pos.trail, bar[f"score_{own}"],
                                 bar[f"score_{other}"], pos.direction, cfg.exit)
            if reason:
                exits[symbol] = (reason, close_time)

        pool_key = stamp if params.selection == "rolling" else session
        for symbol, bar in bars.items():
            for side in sides:
                if not bar[f"signal_{side}"]:
                    continue
                if stamp == index[-1]:
                    skipped["end_of_test"] += 1
                    continue
                if symbol in positions:
                    skipped["already_held"] += 1
                    continue
                kind = bar.get(f"entry_kind_{side}", "score")
                # 以成交为锚的跟踪线尚未开始，跳过信号地图基于历史滚动极值的退出。
                if bar[f"exit_{side}"] and not _entry_anchored(params, kind):
                    skipped["same_bar_exit"] += 1
                    continue
                rank = membership.get(pool_key, {}).get((symbol, side))
                if params.selection != "fixed" and rank is None:
                    skipped["not_in_stock_pool"] += 1
                    continue
                _, room = target_room(bar, cfg, side)
                if not math.isfinite(room) or room < params.min_room:
                    skipped["signal_structure_rr"] += 1
                    continue
                priority = (rank or 1, not bar[f"strong_{side}"], -bar[f"score_{side}"])
                entries.append((priority, symbol, side, bar, 1 if side == "long" else -1, kind))
        entries.sort(key=lambda item: item[:3])

        equity = cash + sum(pos.direction * pos.shares * float(bars[s].Close)
                            for s, pos in positions.items())
        peak = max(peak, equity)
        curve.append((close_time, cash, equity, 1 - equity / peak, len(positions)))
    remaining = []
    for symbol, pos in positions.items():
        last_close = float(frames[symbol].at[index[-1], "Close"])
        unrealized = pos.direction * pos.shares * (last_close - pos.entry_price) - pos.entry_fee
        remaining.append({**asdict(pos), "last_close": last_close, "marked_net_pnl": unrealized,
                          "pending_exit": exits.get(symbol, ("", None))[0]})
    return (pd.DataFrame(trades, columns=TRADE_COLUMNS),
            pd.DataFrame(curve, columns=["Datetime", "cash", "equity", "drawdown", "positions"]),
            pd.DataFrame(remaining, columns=[*Position.__dataclass_fields__, "last_close",
                                            "marked_net_pnl", "pending_exit"]),
            skipped)


def entry_funnel(frames, start, end, cfg, sides):
    totals = Counter()
    for frame in frames.values():
        window = frame.loc[(frame.day >= start) & (frame.day <= end)]
        for side in sides:
            totals["directional_bars"] += len(window)
            totals["score_threshold_bars"] += int((window[f"score_{side}"] >= cfg.entry).sum())
            totals["quality_bars"] += int(window[f"quality_{side}"].sum())
            totals["fully_qualified_bars"] += int((window[f"quality_{side}"] & window[f"filter_{side}"]).sum())
            totals["trigger_candidates"] += int(window[f"candidate_{side}"].sum())
            totals["signals_after_cooldown"] += int(window[f"signal_{side}"].sum())
            if f"pullback_candidate_{side}" in window:
                totals["pullback_setup_bars"] += int(window[f"pullback_setup_{side}"].sum())
                totals["pullback_candidates"] += int(window[f"pullback_candidate_{side}"].sum())
    return dict(totals)


def run(bars, sessions, *, source_minutes=60, signal_minutes=60, pool_signal_minutes=None,
        start=None, end=None, daily_turnover=None, settings=None, parameters=None):
    cfg, params = settings or Settings(), parameters or Parameters()
    grid = session_grid(sessions, source_minutes, signal_minutes)
    pool_signal_minutes = signal_minutes if pool_signal_minutes is None else pool_signal_minutes
    pool_grid = None
    if pool_signal_minutes != signal_minutes:
        if params.selection != "screener":
            raise ValueError("Separate stock-pool cadence requires daily screener selection")
        pool_grid = session_grid(sessions, source_minutes, pool_signal_minutes)
    pool_cfg = Settings() if pool_grid is not None else cfg
    prepared, approximate, pool_frames = {}, {}, {}
    reference = None
    for symbol, prices in bars.items():
        try:
            frame, higher_ends, approximate[symbol] = _prepare(prices, grid, cfg)
            if pool_grid is not None:
                pool_frames[symbol] = _prepare(prices, pool_grid, pool_cfg)[0]
        except ValueError as exc:
            raise ValueError(f"{symbol}: {exc}") from exc
        prepared[symbol], reference = frame, higher_ends
    if not prepared:
        raise ValueError("At least one instrument is required")
    days = pd.Index(grid.day.unique(), name="Date")
    frames = next(iter(prepared.values()))
    opening = pd.Series(frames.index, index=frames.day).groupby(level=0).first()
    warm = [day for day in days if frames.index.searchsorted(opening[day]) >= params.warmup_base
            and (not cfg.use_htf or reference.searchsorted(opening[day], side="right")
                 >= params.warmup_higher)]
    if not warm:
        raise ValueError("Insufficient completed 1h/4h warmup before a trading session")
    first, end = start or warm[0], end or days[-1]
    if first not in warm or end not in days or first > end:
        raise ValueError("Test range must use covered trading dates after warmup")
    turnover = pd.DataFrame(approximate).reindex(days)
    if daily_turnover is not None:
        daily = daily_turnover.copy()
        daily["Date"] = pd.to_datetime(daily.Date).dt.date
        turnover = daily.pivot(index="Date", columns="Symbol", values="DollarVolume").reindex(
            index=days, columns=list(prepared)).astype(float)
        if params.selection != "fixed" and (
            (turnover < 0).any().any() or turnover.isna().any().any()
            or turnover.isin([math.inf, -math.inf]).any().any()
        ):
            raise ValueError("Daily turnover must cover all input sessions and symbols")
    sides = ("long", "short") if params.side == "both" else (params.side,)
    membership, rows = _selections(pool_frames or prepared, turnover, pool_cfg, params, sides,
                                   start=first, end=end)
    if params.entry_pattern != "score":
        # 先冻结同一份股票池，再更换入场形态，便于将差异归因给入场本身。
        prepared = {
            symbol: apply_entry_pattern(frame, cfg, params.entry_pattern, params.pullback_score,
                                        params.pullback_confirmation)
            for symbol, frame in prepared.items()
        }
    trades, equity, opened, skipped = replay(prepared, membership, first, end, cfg, params)
    pnl = trades.net_pnl
    ending = float(equity.equity.iloc[-1])
    summary = {
        "start": first.isoformat(), "end": end.isoformat(), "symbols": sorted(prepared),
        "sessions": int(sum(first <= day <= end for day in days)),
        "source_minutes": source_minutes, "signal_minutes": signal_minutes,
        "pool_signal_minutes": pool_signal_minutes, "higher_minutes": 240,
        "parameters": asdict(params),
        "entry_rules": {"threshold": cfg.entry, "trigger": cfg.entry_trigger, "cooldown": cfg.cooldown},
        "turnover_source": "reported_daily_turnover" if daily_turnover is not None
                           else "sum_source_close_times_volume",
        "ending_equity": ending, "net_pnl": ending - params.capital,
        "total_return": ending / params.capital - 1,
        "max_drawdown": float(equity.drawdown.max()),
        "closed_trades": len(trades), "open_positions": len(opened),
        "filled_entries": len(trades) + len(opened),
        "realized_net_pnl": float(pnl.sum()),
        "open_marked_net_pnl": float(opened.marked_net_pnl.sum()),
        "win_rate": float((pnl > 0).mean()) if len(trades) else None,
        "expectancy_usd": float(pnl.mean()) if len(trades) else None,
        "profit_factor": float(-pnl[pnl > 0].sum() / pnl[pnl < 0].sum()) if (pnl < 0).any() else None,
        "exit_reasons": trades.reason.value_counts().to_dict(),
        "entry_funnel": entry_funnel(prepared, first, end, cfg, sides),
        "skipped_entries": dict(sorted(skipped.items())),
    }
    pool = pd.DataFrame([row for row in rows if first <= row["trading_date"] <= end],
                        columns=POOL_COLUMNS)
    return Result(summary, trades, equity, pool, opened)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bars", nargs="+", type=Path, required=True)
    parser.add_argument("--sessions", type=Path, required=True)
    parser.add_argument("--daily-turnover", type=Path)
    parser.add_argument("--symbols", nargs="+")
    parser.add_argument("--source-minutes", type=int, choices=(1, 5, 30, 60), default=60)
    parser.add_argument("--signal-minutes", type=int, choices=(30, 60), default=60)
    parser.add_argument("--pool-signal-minutes", type=int, choices=(30, 60),
                        help="Separate daily pool cadence using default ASM settings")
    parser.add_argument("--start", type=date.fromisoformat)
    parser.add_argument("--end", type=date.fromisoformat)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--profile", choices=("score_entry_trail",),
                        help="Validation preset using the original entry and a post-fill trail")
    parser.add_argument("--side", choices=("long", "short", "both"), default="long")
    parser.add_argument("--selection", choices=("screener", "rolling", "fixed"), default="screener")
    parser.add_argument("--entry-trigger", choices=("score_cross", "qualified_cross"), default="score_cross")
    parser.add_argument("--entry-threshold", type=float, default=67)
    parser.add_argument("--entry-cooldown", type=int, default=6)
    parser.add_argument("--entry-pattern", choices=PATTERNS, default="score")
    parser.add_argument("--pullback-score", type=float, default=62)
    parser.add_argument("--pullback-confirmation", choices=CONFIRMATIONS, default="score")
    parser.add_argument("--trail-basis", choices=("rolling", "entry", "pullback_entry"),
                        help="Override the default trail basis (rolling, or entry for the preset)")
    parser.add_argument("--pool-size", type=int, default=8)
    parser.add_argument("--capital", type=float, default=100_000)
    parser.add_argument("--fee-bps", type=float, default=2.5)
    parser.add_argument("--slip-bps", type=float, default=2)
    parser.add_argument("--warmup-higher", type=int, default=MIN_HIGHER)
    args = parser.parse_args()
    trail_basis = args.trail_basis or ("entry" if args.profile == "score_entry_trail" else "rolling")
    symbols = symbols_from_arg(args.symbols) if args.symbols else ()
    result = run(
        read_bars(args.bars, symbols), pd.read_csv(args.sessions), source_minutes=args.source_minutes,
        signal_minutes=args.signal_minutes, pool_signal_minutes=args.pool_signal_minutes,
        start=args.start, end=args.end,
        daily_turnover=pd.read_csv(args.daily_turnover) if args.daily_turnover else None,
        settings=Settings(entry=args.entry_threshold, cooldown=args.entry_cooldown,
                          entry_trigger=args.entry_trigger),
        parameters=Parameters(capital=args.capital, fee_bps=args.fee_bps, slip_bps=args.slip_bps,
                              selection=args.selection, side=args.side, pool_size=args.pool_size,
                              warmup_higher=args.warmup_higher, entry_pattern=args.entry_pattern,
                              pullback_score=args.pullback_score, trail_basis=trail_basis,
                              pullback_confirmation=args.pullback_confirmation),
    )
    if args.profile:
        result.summary["profile"] = args.profile
    args.output_dir.mkdir(parents=True, exist_ok=True)
    for name in ("trades", "equity", "universe", "open_positions"):
        getattr(result, name).to_csv(args.output_dir / f"{name}.csv", index=False)
    atomic_json(args.output_dir / "summary.json", result.summary)
    print(json.dumps(result.summary, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
