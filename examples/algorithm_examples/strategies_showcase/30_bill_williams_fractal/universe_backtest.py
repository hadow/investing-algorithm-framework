"""在相同交易窗口和成本口径下回放一批候选标的。"""

import argparse
from dataclasses import dataclass, replace
import json
import math
from pathlib import Path

import pandas as pd

if __package__:
    from .backtest import Fill, _parse_time, read_bar_table, replay
    from .profitunity.config import PROFILES, load_settings, settings_payload
    from .strategy import Settings, normalize_bars
else:
    from backtest import Fill, _parse_time, read_bar_table, replay
    from profitunity.config import PROFILES, load_settings, settings_payload
    from strategy import Settings, normalize_bars


SUMMARY_COLUMNS = (
    "symbol", "rank", "status", "reason", "tick_size", "qty_per_unit",
    "start", "end", "bars", "warmup_bars", "ending_equity", "net_pnl", "return_pct",
    "max_drawdown_pct", "buy_hold_pct", "excess_return_pct", "realized_pnl", "unrealized_pnl",
    "fees", "exposure_pct", "closed_win_rate_pct", "profit_factor", "entry_fills",
    "closed_positions", "open_units", "ambiguous_bars", "rejected_entries",
)
FILL_COLUMNS = ("symbol", *Fill.__dataclass_fields__)
EQUITY_COLUMNS = ("symbol", "Datetime", "cash", "equity", "drawdown", "position_side", "units")


@dataclass(frozen=True)
class Result:
    summary: pd.DataFrame
    fills: pd.DataFrame
    equity: pd.DataFrame
    start: pd.Timestamp | None
    end: pd.Timestamp | None


def _symbols(values):
    symbols = values.astype("string").str.strip().str.upper()
    if symbols.isna().any() or (symbols == "").any():
        raise ValueError("Symbol cannot be empty")
    return symbols


def read_universe(paths, input_timezone=None):
    """读入长表行情。多个文件可覆盖不同时段或标的，重复时间由各标的数据检查识别。"""
    tables = []
    for path in paths:
        table = read_bar_table(path, input_timezone).rename(columns={"symbol": "Symbol"})
        if "Symbol" not in table or not table.columns.is_unique:
            raise ValueError(f"{path}: provide exactly one Symbol or symbol column")
        table["Symbol"] = _symbols(table["Symbol"])
        tables.append(table)
    merged = pd.concat(tables)
    return {symbol: frame.drop(columns="Symbol").sort_index(kind="stable")
            for symbol, frame in merged.groupby("Symbol", sort=False)}


def read_candidates(path):
    """兼容仓库已有股票池的 symbol 列，可额外指定每个标的的 tick_size。"""
    table = pd.read_csv(path, encoding="utf-8-sig")
    table.columns = table.columns.str.strip().str.lower()
    if "symbol" not in table or not table.columns.is_unique:
        raise ValueError("Candidates CSV requires one symbol column")
    symbols = _symbols(table["symbol"])
    if symbols.empty or symbols.duplicated().any():
        raise ValueError("Candidates CSV requires nonempty, unique symbols")
    ticks = table["tick_size"] if "tick_size" in table else [None] * len(symbols)
    return {symbol: None if pd.isna(tick) else float(tick) for symbol, tick in zip(symbols, ticks)}


def _summarize(fills, trace, stats, cfg, capital, warmup):
    closed = fills.loc[fills.action == "exit", "net_pnl"]
    gross_loss = -closed[closed < 0].sum()
    ending = stats["ending_equity"]
    net_pnl = ending - capital
    strategy_return = 100 * net_pnl / capital
    buy_hold = 100 * (trace.Close.iloc[-1] / trace.Open.iloc[0] - 1)
    return {
        "status": "ok", "tick_size": cfg.tick_size, "qty_per_unit": cfg.qty_per_unit,
        "start": trace.index[0], "end": trace.index[-1], "bars": len(trace), "warmup_bars": warmup,
        "ending_equity": ending, "net_pnl": net_pnl, "return_pct": strategy_return,
        "max_drawdown_pct": 100 * trace.drawdown.max(), "buy_hold_pct": buy_hold,
        "excess_return_pct": strategy_return - buy_hold, "realized_pnl": stats["realized_net_pnl"],
        "unrealized_pnl": net_pnl - stats["realized_net_pnl"], "fees": fills.fee.sum(),
        "exposure_pct": 100 * trace.units.gt(0).mean(),
        "closed_win_rate_pct": 100 * closed.gt(0).mean() if len(closed) else None,
        "profit_factor": closed[closed > 0].sum() / gross_loss if gross_loss else None,
        **{key: stats[key] for key in ("entry_fills", "closed_positions", "open_units",
                                       "ambiguous_bars", "rejected_entries")},
    }


def evaluate_candidates(bars, candidates, settings, *, start=None, end=None,
                        capital=100_000, commission=0.0, slip_ticks=1,
                        unit_notional=None, warmup_bars=None):
    """分别回放每个候选。候选映射的值为该标的 tick_size 或 None（使用默认）。"""
    start = _parse_time(start) if start is not None else None
    end = _parse_time(end) if end is not None else None
    if start is not None and end is not None and start > end:
        raise ValueError("start must be at or before end")
    if not math.isfinite(capital) or capital <= 0 or not math.isfinite(commission) or commission < 0:
        raise ValueError("capital must be positive and commission nonnegative")
    if isinstance(slip_ticks, bool) or not isinstance(slip_ticks, int) or slip_ticks < 0:
        raise ValueError("slip_ticks must be a nonnegative integer")
    if unit_notional is not None and (not math.isfinite(unit_notional) or not 0 < unit_notional <= capital):
        raise ValueError("unit_notional must be positive and no greater than capital")
    if warmup_bars is not None and (isinstance(warmup_bars, bool) or not isinstance(warmup_bars, int)
                                   or warmup_bars < settings.minimum_bars):
        raise ValueError(f"warmup_bars must be at least {settings.minimum_bars}")
    warmup = settings.minimum_bars if warmup_bars is None else warmup_bars
    if not candidates:
        raise ValueError("Provide at least one candidate symbol")

    rows, valid = {}, {}
    for symbol, tick in candidates.items():
        row = rows[symbol] = {"symbol": symbol, "status": "excluded", "tick_size": tick}
        if symbol not in bars:
            row["reason"] = "missing symbol in OHLCV"
            continue
        try:
            cfg = settings if tick is None else replace(settings, tick_size=tick)
            frame = normalize_bars(bars[symbol])
        except (TypeError, ValueError) as exc:
            row["reason"] = str(exc)
            continue
        row["tick_size"] = cfg.tick_size
        if len(frame) < warmup + 2:
            row["reason"] = f"requires {warmup} warmup bars and at least 2 evaluation bars"
            continue
        valid[symbol] = (frame, cfg)

    # 默认使用共同覆盖区间。显式日期保留原限制，覆盖不足的候选单独记录原因。
    if valid:
        start = start if start is not None else max(frame.index[warmup] for frame, _ in valid.values())
        end = end if end is not None else min(frame.index[-1] for frame, _ in valid.values())
    windows = {}
    grid = pd.DatetimeIndex([], tz="UTC")
    for symbol, (frame, _) in valid.items():
        window = frame.loc[start:end].index
        if len(window) < 2:
            rows[symbol]["reason"] = "fewer than 2 bars in the evaluation window"
            continue
        preceding = frame.index.searchsorted(window[0])
        if preceding < warmup:
            rows[symbol]["reason"] = f"only {preceding} warmup bars before the evaluation window"
            continue
        windows[symbol] = window
        # 取并集校验，不能取交集后悄悄删除其他标的本来可成交的 K 线。
        grid = grid.union(window)

    first, last = (grid[0], grid[-1]) if len(grid) else (None, None)
    fills, curves = [], []
    for symbol, window in windows.items():
        missing = grid.difference(window)
        if len(missing):
            rows[symbol]["reason"] = f"missing {len(missing)} bars on comparison grid; first {missing[0]}"
            continue
        frame, cfg = valid[symbol]
        preceding = frame.index.searchsorted(first)
        if unit_notional is not None:
            # 只用研究开始前收盘价固定每单位股数，之后所有加仓用同一个数量。
            cfg = replace(cfg, qty_per_unit=unit_notional / frame.Close.iloc[preceding - 1])
        ledger, trace, stats = replay(frame.loc[:last], cfg, capital=capital,
                                      commission=commission, slip_ticks=slip_ticks, start=first)
        trace = trace.loc[first:last]
        rows[symbol].update(_summarize(ledger, trace, stats, cfg, capital, preceding))
        if not ledger.empty:
            fills.append(ledger.assign(symbol=symbol))
        curves.append(trace.loc[:, list(EQUITY_COLUMNS[2:])].rename_axis("Datetime")
                      .reset_index().assign(symbol=symbol))

    summary = pd.DataFrame(rows.values(), columns=list(SUMMARY_COLUMNS))
    summary = summary.sort_values(["return_pct", "max_drawdown_pct", "symbol"],
                                  ascending=[False, True, True], na_position="last").reset_index(drop=True)
    summary["rank"] = pd.array([i + 1 if status == "ok" else None
                                for i, status in enumerate(summary.status)], dtype="Int64")
    ledger = (pd.concat(fills, ignore_index=True).loc[:, list(FILL_COLUMNS)]
              if fills else pd.DataFrame(columns=FILL_COLUMNS))
    equity = (pd.concat(curves, ignore_index=True).loc[:, list(EQUITY_COLUMNS)]
              if curves else pd.DataFrame(columns=EQUITY_COLUMNS))
    return Result(summary, ledger, equity, first, last)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bars", nargs="+", required=True, type=Path, help="OHLCV CSV/Parquet with Symbol")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--symbols", nargs="+", help="Evaluate only the selected symbols")
    group.add_argument("--candidates", type=Path, help="Candidate CSV with symbol and optional tick_size")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--tick-size", type=float, default=0.01)
    parser.add_argument("--settings", type=Path)
    parser.add_argument("--profile", choices=PROFILES)
    parser.add_argument("--side", choices=("long", "short", "both"), help="Override directions in the settings")
    parser.add_argument("--input-timezone", help="Timezone for timestamps without offsets")
    parser.add_argument("--start", help="First eligible decision timestamp, ISO 8601 with timezone")
    parser.add_argument("--end", help="Final valuation timestamp, ISO 8601 with timezone")
    parser.add_argument("--capital", type=float, default=100_000)
    parser.add_argument("--commission", type=float, default=0.0, help="Cash commission per unit per side")
    parser.add_argument("--slip-ticks", type=int, default=1)
    parser.add_argument("--unit-notional", type=float, help="Optional per-unit notional at pre-window close")
    parser.add_argument("--warmup-bars", type=int, help="Minimum number of earlier bars per symbol")
    args = parser.parse_args()

    try:
        cfg = load_settings(args.settings, args.tick_size, profile=args.profile)
        if args.side:
            cfg = replace(cfg, allow_longs=args.side != "short", allow_shorts=args.side != "long")
        bars = read_universe(args.bars, args.input_timezone)
        if args.candidates:
            candidates = read_candidates(args.candidates)
        else:
            symbols = _symbols(pd.Series(args.symbols or list(bars), dtype="string"))
            if symbols.duplicated().any():
                raise ValueError("Candidate symbols must be unique")
            candidates = dict.fromkeys(symbols)
        result = evaluate_candidates(bars, candidates, cfg, start=args.start, end=args.end,
                                     capital=args.capital, commission=args.commission,
                                     slip_ticks=args.slip_ticks, unit_notional=args.unit_notional,
                                     warmup_bars=args.warmup_bars)
    except (OSError, TypeError, ValueError) as exc:
        parser.error(str(exc))

    args.output.mkdir(parents=True, exist_ok=True)
    result.summary.to_csv(args.output / "summary.csv", index=False)
    result.fills.to_csv(args.output / "fills.csv", index=False)
    result.equity.to_csv(args.output / "equity.csv", index=False)
    metadata = {
        "inputs": [str(path.resolve()) for path in args.bars],
        "input_timezone": args.input_timezone, "requested_start": args.start, "requested_end": args.end,
        "start": result.start.isoformat() if result.start is not None else None,
        "end": result.end.isoformat() if result.end is not None else None,
        "profile": cfg.profile, "settings": settings_payload(cfg), "capital_per_symbol": args.capital,
        "unit_notional": args.unit_notional, "commission_per_unit_per_side": args.commission,
        "slip_ticks": args.slip_ticks, "minimum_warmup_bars": args.warmup_bars or cfg.minimum_bars,
        "candidates": len(candidates), "evaluated": int(result.summary.status.eq("ok").sum()),
    }
    args.output.joinpath("run.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    print(result.summary.loc[:, ["rank", "symbol", "status", "return_pct", "max_drawdown_pct",
                                 "closed_positions", "reason"]].to_string(index=False, float_format="%.4f"))
    return 0 if metadata["evaluated"] == len(candidates) else 2


if __name__ == "__main__":
    raise SystemExit(main())
