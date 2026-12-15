"""从逐分钟 CSV 回放同一信号的收盘成交与下一分钟成交，两种模型分别记账。"""

import argparse
from datetime import date, time
import json
import math
from pathlib import Path

import pandas as pd

if __package__:
    from .session_vwap import FIVE, NY, prepare_bars, trend_allows, validate_bars
else:
    from session_vwap import FIVE, NY, prepare_bars, trend_allows, validate_bars


def read_minutes(path):
    frame = pd.read_csv(path)
    # 显式拒绝无时区时间，防止把美东 09:30 静默当作 UTC。
    stamps = frame.pop("Datetime")
    if not stamps.str.contains(r"(?:Z|[+-]\d\d:?\d\d)$", regex=True).all():
        raise ValueError("Datetime needs Z or an explicit UTC offset")
    frame.index = pd.DatetimeIndex(pd.to_datetime(stamps, utc=True))
    return validate_bars(frame)


def regular_minutes(frame, calendar):
    days = []
    for row in calendar.itertuples(index=False):
        day = date.fromisoformat(str(row.Date))
        close = time.fromisoformat(row.Close)
        start = pd.Timestamp.combine(day, time(9, 30)).tz_localize(NY)
        end = pd.Timestamp.combine(day, close).tz_localize(NY)
        if close not in (time(13), time(16)):
            raise ValueError(f"Unexpected US session close on {day}")
        expected = pd.date_range(start, end, inclusive="left", freq="min")
        if not expected.isin(frame.index).all():
            raise ValueError(f"Incomplete 1m session: {day}")
        days.append(frame.loc[expected])
    if not days:
        raise ValueError("Empty trading calendar")
    # 日历须与研究区间一致；重复或乱序日期不能被重复计入结果。
    return validate_bars(pd.concat(days))


def signal_frame(minutes):
    grouped = minutes.resample("5min")
    return prepare_bars(grouped.agg({
        "Open": "first", "High": "max", "Low": "min", "Close": "last",
        "Volume": "sum",
    }).dropna())


def replay(minutes, signals, calendar, model, capital, fee_bps, slip_bps):
    if model not in ("close", "next_open"):
        raise ValueError("Unknown fill model")
    if not math.isfinite(capital) or capital <= 0 or not all(
        math.isfinite(v) and 0 <= v < 10000 for v in (fee_bps, slip_bps)
    ):
        raise ValueError("Invalid capital or trading costs")
    fee, slip = fee_bps / 10000, slip_bps / 10000
    equity = peak = capital
    drawdown = 0.0
    trades, position = [], None
    daily_pnl = {}
    skipped_price = 0
    signals = signals.loc[signals.entry]
    # 5m 信号在下一根 1m 的起点才可知；严禁用形成信号的高低价回填止盈止损。
    candidates = {row.Index + FIVE: row for row in signals.itertuples()}
    cutoffs = {
        date.fromisoformat(str(row.Date)): pd.Timestamp(
            f"{row.Date} {row.Close}", tz=NY
        ) - FIVE for row in calendar.itertuples(index=False)
    }
    for bar in minutes.itertuples():
        stamp = bar.Index
        cutoff = cutoffs[stamp.tz_convert(NY).date()]
        signal = candidates.get(stamp)
        if position is None and signal is not None and stamp < cutoff:
            fill = signal.Close if model == "close" else bar.Open * (1 + slip)
            if signal.stop < fill < signal.vwap:
                qty = math.floor(min(equity * 0.05 / fill,
                                     equity * 0.005 / (fill - signal.stop)))
                if qty:
                    position = dict(signal_bar=signal.Index.isoformat(),
                                    signal_close=signal.Close, entry_time=stamp.isoformat(),
                                    entry=fill, shares=qty, stop=signal.stop,
                                    target=signal.vwap)
            else:
                skipped_price += 1
        if position is None:
            continue
        stop, target = position["stop"], position["target"]
        ambiguous = False
        # 优先处理开盘跳空；若开盘在带内且一分钟两侧都触及，保守按止损先到。
        if stamp >= cutoff:
            reason, price = "session_end", bar.Open
        elif bar.Open <= stop:
            reason, price = "stop", bar.Open
        elif bar.Open >= target:
            reason, price = "target", bar.Open
        elif bar.Low <= stop:
            reason, price = "stop", stop
            ambiguous = bar.High >= target
        elif bar.High >= target:
            reason, price = "target", target
        else:
            continue
        if model == "next_open":
            price *= 1 - slip
        qty, entry = position["shares"], position["entry"]
        pnl = qty * (price - entry - fee * (entry + price))
        day = stamp.tz_convert(NY).date()
        daily_pnl[day] = daily_pnl.get(day, 0) + pnl
        equity += pnl
        peak = max(peak, equity)
        drawdown = max(drawdown, (peak - equity) / peak)
        trades.append(dict(**position, exit_minute=stamp.isoformat(), exit=price,
                           reason=reason, ambiguous=ambiguous, net_pnl=pnl))
        position = None
    net = equity - capital
    return trades, dict(trades=len(trades), net_pnl=net,
                        expectancy=net / len(trades) if trades else None,
                        win_rate=sum(t["net_pnl"] > 0 for t in trades) / len(trades) if trades else None,
                        worst_traded_day_pnl=min(daily_pnl.values(), default=None),
                        skipped_price_outside_bracket=skipped_price,
                        closed_trade_max_drawdown=drawdown,
                        ambiguous_minutes=sum(t["ambiguous"] for t in trades))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--minutes", required=True, type=Path)
    parser.add_argument("--sessions", required=True, type=Path)
    parser.add_argument("--spy-minutes", type=Path, help="Also compare the SPY 15m filter")
    parser.add_argument("--start", type=date.fromisoformat, help="First trading date after warmup")
    parser.add_argument("--capital", type=float, default=100000)
    parser.add_argument("--fee-bps", type=float, default=2.5)
    parser.add_argument("--slip-bps", type=float, default=2)
    parser.add_argument("--trades", type=Path, help="Write per-trade comparison CSV")
    args = parser.parse_args()
    calendar = pd.read_csv(args.sessions)
    minutes = regular_minutes(read_minutes(args.minutes), calendar)
    signals = signal_frame(minutes)
    variants = {"baseline": signals}
    if args.spy_minutes:
        spy = signal_frame(regular_minutes(read_minutes(args.spy_minutes), calendar))
        variants["spy_filter"] = signals.assign(
            entry=signals.entry & trend_allows(spy, signals.index)
        )
    rows, summaries = [], []
    for variant, frame in variants.items():
        if args.start:
            frame = frame.loc[frame.index.tz_convert(NY).date >= args.start]
        for model in ("close", "next_open"):
            trades, summary = replay(minutes, frame, calendar, model, args.capital,
                                     args.fee_bps, args.slip_bps)
            summaries.append(dict(variant=variant, model=model, **summary))
            rows.extend(dict(variant=variant, model=model, **t) for t in trades)
    if args.trades:
        pd.DataFrame(rows, columns=["variant", "model", "signal_bar", "signal_close",
                     "entry_time", "entry", "shares", "stop", "target", "exit_minute",
                     "exit", "reason", "ambiguous", "net_pnl"]).to_csv(args.trades, index=False)
    print(json.dumps(summaries, indent=2))


if __name__ == "__main__":
    main()
