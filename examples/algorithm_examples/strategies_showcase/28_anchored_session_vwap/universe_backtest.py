"""用共享现金和风险额度回放按日重建的股票池及固定快照。"""

import argparse
from collections import Counter
from dataclasses import dataclass
from datetime import date, time
import json
import math
from pathlib import Path

import pandas as pd

if __package__:
    from .session_vwap import FIVE, NY, validate_bars
    from .universe import session_open
else:
    from session_vwap import FIVE, NY, validate_bars
    from universe import session_open


@dataclass
class Holding:
    group: str
    entry_time: pd.Timestamp
    entry: float
    stop: float
    target: float
    shares: int
    entry_fee: float
    score: float
    mark: float

    @property
    def risk(self):
        return self.shares * (self.entry - self.stop)


def replay(universe, sessions, groups_by_day, signals, minute_bars, capital, fee_bps, slip_bps):
    cash = peak = capital
    drawdown = 0.0
    fee, slip = fee_bps / 10000, slip_bps / 10000
    trades, equity = [], []
    skipped, exits = Counter(), Counter()
    ambiguous = missing_held_minutes = candidate_count = 0
    holdings = {}

    def sell(symbol, stamp, quote, reason):
        nonlocal cash
        trade = holdings.pop(symbol)
        price = quote * (1 - slip)
        proceeds = trade.shares * price
        exit_fee = proceeds * fee
        cash += proceeds - exit_fee
        gross = trade.shares * (price - trade.entry)
        trades.append({
            "universe": universe, "Date": stamp.tz_convert(NY).date(), "symbol": symbol,
            "group": trade.group, "entry_time": trade.entry_time, "entry": trade.entry,
            "exit_time": stamp, "exit": price, "exit_reason": reason, "shares": trade.shares,
            "stop": trade.stop, "target": trade.target, "entry_rank_score": trade.score,
            "initial_risk_usd": trade.risk, "gross_pnl": gross,
            "fees": trade.entry_fee + exit_fee, "net_pnl": gross - trade.entry_fee - exit_fee,
        })
        exits[reason] += 1

    sessions_signals = {day: rows for day, rows in signals.groupby("Date", sort=False)}
    for day, close in sessions:
        groups = groups_by_day.get(day, {})
        day_signals = sessions_signals.get(day)
        start_equity, start_trades = cash, len(trades)
        cutoff = pd.Timestamp.combine(day, time.fromisoformat(close)).tz_localize(NY) - FIVE
        if day_signals is not None:
            entries = {
                stamp: list(rows.itertuples(index=False))
                for stamp, rows in day_signals.groupby("entry_time", sort=False)
            }
            for stamp in pd.date_range(session_open(day), cutoff + FIVE, inclusive="left", freq="min"):
                # 开盘价已知后处理跳空，分钟最高/最低价只能在入场排序之后用来退出。
                for symbol, trade in list(holdings.items()):
                    bar = minute_bars.get((symbol, day), {}).get(stamp)
                    if bar is None:
                        missing_held_minutes += 1
                        continue
                    open_price = bar.Open
                    trade.mark = open_price
                    if stamp >= cutoff:
                        sell(symbol, stamp, open_price, "session_end")
                    elif open_price <= trade.stop:
                        sell(symbol, stamp, open_price, "stop")
                    elif open_price >= trade.target:
                        sell(symbol, stamp, open_price, "target")

                ranked = []
                for signal in entries.get(stamp, ()):
                    candidate_count += 1
                    bar = minute_bars.get((signal.symbol, day), {}).get(stamp)
                    if bar is None:
                        skipped["missing_entry_minute"] += 1
                        continue
                    estimated_ask = bar.Open * (1 + slip)
                    estimated_exit = signal.target * (1 - slip)
                    if stamp >= cutoff or not signal.stop < bar.Open <= estimated_ask < signal.target:
                        skipped["price_outside_bracket"] += 1
                        continue
                    reward = estimated_exit - estimated_ask - fee * (estimated_ask + estimated_exit)
                    if reward <= 0:
                        skipped["nonpositive_net_target_space"] += 1
                        continue
                    ranked.append((reward / (estimated_ask - signal.stop), signal.symbol, signal, estimated_ask))

                for score, symbol, signal, price in sorted(ranked, key=lambda row: (-row[0], row[1])):
                    if len(holdings) >= 2 or symbol in holdings:
                        skipped["position_slots_or_held_symbol"] += 1
                        continue
                    group = groups[symbol]
                    if any(trade.group == group for trade in holdings.values()):
                        skipped["risk_group_occupied"] += 1
                        continue
                    nav = cash + sum(trade.shares * trade.mark for trade in holdings.values())
                    available_risk = nav * 0.01 - sum(trade.risk for trade in holdings.values())
                    distance = price - signal.stop
                    shares = math.floor(min(
                        nav * 0.05 / price, nav * 0.005 / distance,
                        available_risk / distance, cash * 0.98 / price, cash / (price * (1 + fee)),
                    ))
                    if shares < 1:
                        skipped["budget_below_one_share"] += 1
                        continue
                    entry_fee = price * shares * fee
                    cash -= price * shares + entry_fee
                    holdings[symbol] = Holding(
                        group, stamp, price, signal.stop, signal.target, shares,
                        entry_fee, score, price / (1 + slip),
                    )

                for symbol, trade in list(holdings.items()):
                    bar = minute_bars.get((symbol, day), {}).get(stamp)
                    if bar is None:
                        continue
                    if bar.Low <= trade.stop:
                        ambiguous += int(bar.High >= trade.target)
                        sell(symbol, stamp, trade.stop, "stop")
                    elif bar.High >= trade.target:
                        sell(symbol, stamp, trade.target, "target")
                    else:
                        trade.mark = bar.Close
                nav = cash + sum(trade.shares * trade.mark for trade in holdings.values())
                peak = max(peak, nav)
                drawdown = max(drawdown, (peak - nav) / peak)

        if holdings:
            raise ValueError(f"Missing closing prints for positions on {day}: {sorted(holdings)}")
        equity.append({
            "universe": universe, "Date": day, "equity": cash,
            "daily_pnl": cash - start_equity, "daily_return": cash / start_equity - 1,
            "cumulative_return": cash / capital - 1, "closed_trades": len(trades) - start_trades,
        })

    wins = [t["net_pnl"] for t in trades if t["net_pnl"] > 0]
    losses = [t["net_pnl"] for t in trades if t["net_pnl"] < 0]
    path = pd.DataFrame(equity)
    daily_values = pd.Series([capital, *path.equity])
    net = cash - capital
    result = {
        "universe": universe, "capital": capital, "ending_equity": cash,
        "return": cash / capital - 1, "net_pnl": net,
        "gross_pnl": sum(t["gross_pnl"] for t in trades),
        "fees": sum(t["fees"] for t in trades),
        "max_drawdown_intraday": drawdown,
        "max_drawdown_daily_close": (1 - daily_values / daily_values.cummax()).max(),
        "worst_session_pnl": path.daily_pnl.min(), "win_rate": len(wins) / len(trades) if trades else None,
        "profit_factor": sum(wins) / -sum(losses) if losses else None,
        "expectancy_per_trade": net / len(trades) if trades else None,
        "closed_trades": len(trades), "candidate_signals": candidate_count,
        "skipped": dict(skipped), "exits": dict(exits), "ambiguous_stop_first": ambiguous,
        "missing_minutes_while_held": missing_held_minutes,
    }
    return trades, equity, result


def report(directory, output, capital, fee_bps, slip_bps):
    if not math.isfinite(capital) or capital <= 0 or not all(
        math.isfinite(v) and 0 <= v < 10000 for v in (fee_bps, slip_bps)
    ):
        raise ValueError("Invalid capital or trading costs")
    sessions = [(date.fromisoformat(row.Date), row.Close) for row in pd.read_csv(
        directory / "sessions.csv"
    ).itertuples()]
    membership = pd.read_csv(directory / "universe.csv", parse_dates=["Date"])
    membership["Date"] = membership.Date.dt.date
    signals = pd.read_parquet(directory / "signals.parquet")
    minute_bars = {}
    for key, rows in pd.read_parquet(directory / "minutes.parquet").groupby(level=[0, 1], sort=False):
        rows = validate_bars(rows.droplevel([0, 1]))
        minute_bars[key] = dict(zip(rows.index, rows.itertuples(index=False)))
    trades, equity, results = [], [], []
    for mode in ("rolling", "fixed"):
        groups = {day: dict(zip(rows.symbol, rows.group)) for day, rows in membership.loc[
            membership.universe == mode
        ].groupby("Date", sort=False)}
        mode_trades, mode_equity, result = replay(
            mode, sessions, groups, signals.loc[signals[mode]], minute_bars, capital, fee_bps, slip_bps,
        )
        trades.extend(mode_trades)
        equity.extend(mode_equity)
        results.append(result)

    output.mkdir(parents=True, exist_ok=True)
    trades = pd.DataFrame(trades, columns=[
        "universe", "Date", "symbol", "group", "entry_time", "entry", "exit_time", "exit",
        "exit_reason", "shares", "stop", "target", "entry_rank_score", "initial_risk_usd",
        "gross_pnl", "fees", "net_pnl",
    ])
    trades.to_csv(output / "trades.csv", index=False)
    daily = pd.DataFrame(equity)
    daily.to_csv(output / "equity.csv", index=False)
    monthly = daily.assign(Month=pd.to_datetime(daily.Date).dt.to_period("M")).groupby(
        ["universe", "Month"], sort=False,
    ).agg(net_pnl=("daily_pnl", "sum"), trades=("closed_trades", "sum"),
          period_return=("daily_return", lambda returns: (1 + returns).prod() - 1)).reset_index()
    monthly.to_csv(output / "monthly.csv", index=False)
    by_symbol = trades.groupby(["universe", "symbol"]).agg(
        trades=("net_pnl", "size"), net_pnl=("net_pnl", "sum"), fees=("fees", "sum"),
    ).reset_index().sort_values(["universe", "net_pnl"], ascending=[True, False])
    by_symbol.to_csv(output / "by_symbol.csv", index=False)
    study_path = directory / "study.json"
    study = json.loads(study_path.read_text(encoding="utf-8")) if study_path.exists() else {}
    summary = {
        **study,
        "first_session": sessions[0][0].isoformat(), "last_session": sessions[-1][0].isoformat(),
        "sessions": len(sessions), "fee_bps_per_side": fee_bps, "slippage_bps_per_side": slip_bps,
        "results": results,
    }
    serialized = json.dumps(summary, indent=2, allow_nan=False)
    (output / "summary.json").write_text(serialized + "\n", encoding="utf-8")
    print(serialized)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--capital", type=float, default=20000)
    parser.add_argument("--fee-bps", type=float, default=2.5)
    parser.add_argument("--slip-bps", type=float, default=2)
    args = parser.parse_args()
    report(args.directory, args.output or args.directory, args.capital, args.fee_bps, args.slip_bps)


if __name__ == "__main__":
    main()
