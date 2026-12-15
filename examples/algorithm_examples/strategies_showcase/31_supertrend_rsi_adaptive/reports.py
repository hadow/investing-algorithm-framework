"""可审计的日频绩效、交易明细和图表。"""

import csv
from dataclasses import asdict
import json
from math import sqrt
from pathlib import Path
from statistics import mean, stdev


COMPARISON_FIELDS = (
    "total_return", "sharpe", "max_drawdown", "profit_factor", "trades", "expectancy",
    "market_exposure", "turnover",
)


def ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def metrics(curve, trades, starting_equity):
    if not curve:
        raise ValueError("Metrics require at least one session")
    equities = [starting_equity, *(r["equity"] for r in curve)]
    daily = [b / a - 1 if a else 0 for a, b in zip(equities, equities[1:])]
    sd = stdev(daily) if len(daily) > 1 else 0
    downside = sqrt(mean(min(0, change) ** 2 for change in daily))
    result, peak, duration, dd_duration = [], starting_equity, 0, 0
    for row in curve:
        equity = row["equity"]
        peak = max(peak, equity)
        duration = duration + 1 if equity < peak else 0
        dd_duration = max(dd_duration, duration)
        result.append({"date": row["date"], "equity": equity,
                       "drawdown": equity / peak - 1, "drawdown_sessions": duration})
    total = equities[-1] / starting_equity - 1
    annual = (1 + total) ** (252 / len(daily)) - 1 if total > -1 else -1
    max_drawdown = abs(min(r["drawdown"] for r in result))
    pnl = [r["net_pnl"] for r in trades]
    wins, losses = [x for x in pnl if x > 0], [x for x in pnl if x < 0]
    avg_win, avg_loss = mean(wins) if wins else 0, mean(losses) if losses else 0
    streak = max_streak = 0
    for cash in pnl:
        streak = streak + 1 if cash < 0 else 0
        max_streak = max(streak, max_streak)
    exposure = ratio(sum(r["exposure_seconds"] for r in curve), sum(r["market_seconds"] for r in curve))
    summary = {
        "total_return": total, "annual_return": annual, "annual_volatility": sd * sqrt(252),
        "sharpe": ratio(mean(daily) * sqrt(252), sd),
        "sortino": ratio(mean(daily) * sqrt(252), downside),
        "calmar": ratio(annual, max_drawdown), "max_drawdown": max_drawdown,
        "drawdown_duration_sessions": dd_duration, "profit_factor": ratio(sum(wins), -sum(losses)),
        "win_rate": ratio(len(wins), len(trades)), "average_win": avg_win, "average_loss": avg_loss,
        "payoff_ratio": ratio(avg_win, -avg_loss), "expectancy": ratio(sum(pnl), len(trades)),
        "expectancy_r": mean(r["r_multiple"] for r in trades) if trades else None,
        "trades": len(trades), "mean_holding_minutes": mean(
            (r["exit_time"] - r["entry_time"]).total_seconds() / 60 for r in trades
        ) if trades else None,
        "market_exposure": exposure, "return_per_market_exposure": ratio(total, exposure),
        "average_gross_exposure": ratio(sum(r["invested_seconds"] for r in curve),
                                        sum(r["market_seconds"] for r in curve)),
        "turnover": curve[-1]["turnover"] / starting_equity,
        "transaction_costs": curve[-1]["transaction_costs"],
        "consecutive_losses": max_streak, "average_mae": mean(r["mae"] for r in trades) if trades else None,
        "average_mfe": mean(r["mfe"] for r in trades) if trades else None,
        "largest_win_share": ratio(max(wins, default=0), sum(wins)),
    }
    return summary, result


def write_csv(directory, name, rows, empty_fields=()):
    rows = list(rows)
    names = list(dict.fromkeys(key for row in rows for key in row)) or empty_fields
    with (directory / f"{name}.csv").open("w", encoding="utf-8", newline="") as stream:
        out = csv.DictWriter(stream, names)
        out.writeheader()
        out.writerows(rows)


def write_json(directory, name, value):
    (directory / f"{name}.json").write_text(
        json.dumps(value, ensure_ascii=False, indent=2, default=str, allow_nan=False) + "\n",
        encoding="utf-8",
    )


def export(directory, engine):
    directory.mkdir(parents=True, exist_ok=True)
    book = engine.portfolio
    equity = engine.equity
    starting = engine.config.risk.capital
    summary, drawdown = metrics(equity, book.trades, starting)
    write_csv(directory, "trades", book.trades, ("symbol", "entry_time", "exit_time", "net_pnl"))
    write_csv(directory, "equity_curve", equity)
    write_csv(directory, "drawdown_curve", drawdown)
    write_csv(directory, "fills", book.fills, ("order_id", "timestamp", "symbol", "shares", "price"))
    write_csv(directory, "orders", book.order_log, ("order_id", "symbol", "timestamp", "status"))
    write_csv(directory, "signals", [asdict(s) for s in engine.signals], ("symbol", "timestamp", "stop"))
    write_csv(directory, "universe", engine.universe.daily_log, ("date", "symbol", "score", "selected"))
    write_json(directory, "metrics", summary)
    write_json(directory, "config", engine.config.to_dict())
    write_json(directory, "audit", {"counters": dict(engine.audit), "open_positions": {
        symbol: asdict(position) for symbol, position in book.positions.items()
    }})
    for field in ("symbol", "sector", "regime"):
        rows = []
        for value in sorted({r[field] for r in book.trades}):
            pnl = [r["net_pnl"] for r in book.trades if r[field] == value]
            rows.append({field: value, "trades": len(pnl), "pnl": sum(pnl), "expectancy": mean(pnl)})
        write_csv(directory, f"by_{field}", rows, (field, "trades", "pnl", "expectancy"))
    for fmt, name in (("%Y-%m", "monthly_returns"), ("%Y", "annual_returns")):
        ends = {}
        for row in equity:
            ends[row["date"].strftime(fmt)] = row["equity"]
        periods = []
        prior = starting
        for period, closing in ends.items():
            periods.append({"period": period, "return": closing / prior - 1})
            prior = closing
        write_csv(directory, name, periods)
    currency = "HKD" if engine.config.session.timezone == "Asia/Hong_Kong" else "USD"
    _charts(directory, equity, drawdown, book.trades, currency)
    return summary


def _charts(directory, equity, drawdown, trades, currency):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.ticker import PercentFormatter

    fig, (upper, lower) = plt.subplots(2, 1, sharex=True, figsize=(9, 5), layout="constrained")
    dates = [r["date"] for r in equity]
    upper.plot(dates, [r["equity"] for r in equity], color="#123f6d")
    upper.set_ylabel(f"Equity ({currency})")
    lower.fill_between(dates, [r["drawdown"] for r in drawdown], color="#a63a4e", alpha=0.65)
    lower.set_ylabel("Drawdown")
    lower.yaxis.set_major_formatter(PercentFormatter(1))
    fig.autofmt_xdate()
    fig.savefig(directory / "equity_drawdown.png", dpi=150)
    plt.close(fig)
    if trades:
        fig, axis = plt.subplots(figsize=(8, 4), layout="constrained")
        axis.hist([r["net_pnl"] for r in trades], bins="auto", color="#123f6d")
        axis.axvline(0, color="#a63a4e", linewidth=1)
        axis.set(xlabel=f"Closed trade net P&L ({currency})", ylabel="Trades")
        fig.savefig(directory / "trade_distribution.png", dpi=150)
        plt.close(fig)
