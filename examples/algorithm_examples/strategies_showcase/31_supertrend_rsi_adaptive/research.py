"""消融、时序验证、参数敏感性及压力测试。"""

import argparse
from collections import defaultdict, deque
from dataclasses import replace
from pathlib import Path
from random import Random
from statistics import mean, median, stdev
from zoneinfo import ZoneInfo

if not __package__:
    import sys

    script = Path(__file__).resolve()
    sys.path.insert(0, str(script.parents[4]))
    __package__ = f"examples.algorithm_examples.strategies_showcase.{script.parent.name}"


from .backtest import arguments, load
from .config import ExitMode, FillMode, RegimeMode, RegimeTiming, StopMode, Variant, minutes
from .engine import Engine
from .reports import COMPARISON_FIELDS, export, metrics, write_csv, write_json


def adjust(config, section, **kwargs):
    return replace(config, **{section: replace(getattr(config, section), **kwargs)})


FILTERS = {
    "E1": RegimeMode.ADX, "E2": RegimeMode.ER, "E3": RegimeMode.FLIPS,
    "E4": RegimeMode.ER_FLIPS, "E5": RegimeMode.ADX_ER,
}


def variants(config):
    establish = adjust(config, "strategy", variant=Variant.PULLBACK, deep_pullback=False)
    baseline = adjust(establish, "strategy", variant=Variant.BASELINE)
    baseline = adjust(baseline, "exit", initial_stop_mode=StopMode.ATR)
    multi = adjust(establish, "strategy", variant=Variant.MULTI_TIMEFRAME)
    filtered = adjust(establish, "strategy", variant=Variant.REGIME)
    return {
        "A": baseline,
        "B": adjust(baseline, "strategy", variant=Variant.CONFIRMATION),
        "C": establish,
        "C_atr": adjust(establish, "exit", initial_stop_mode=StopMode.ATR),
        "D": multi,
        "D2": adjust(multi, "strategy", deep_pullback=True),
        **{key: adjust(filtered, "regime", mode=value) for key, value in FILTERS.items()},
        "E4_trend": adjust(adjust(filtered, "regime", mode=RegimeMode.ER_FLIPS),
                           "regime", timing=RegimeTiming.TREND),
        "G": adjust(establish, "strategy", variant=Variant.DUAL_SUPERTREND),
    }


class Experiments:
    def __init__(self, bars, sessions, sectors, symbols, membership, actions=None, lots=None):
        self.bars, self.sessions = bars, sessions
        self.sectors, self.symbols, self.membership = sectors, symbols, membership
        self.actions = actions or {}
        self.lots = lots or {}
        self.events = {}

    def run(self, config, start=None, end=None, groups=None):
        engine = Engine(config, self.bars, self.sectors, self.symbols if groups is None else groups,
                        self.membership, self.actions, self.lots)
        key = (engine.signal, engine.trend if engine.multi else None, engine.execution,
               config.timeframes.accept_shortened)
        if key not in self.events:
            self.events[key] = list(engine.market_events(self.bars, self.sessions))
        engine.replay(self.bars, self.sessions, start, end, self.events[key], flatten_end=end is not None)
        summary = metrics(engine.equity, engine.portfolio.trades, config.risk.capital)[0]
        summary["open_positions_at_end"] = len(engine.portfolio.positions)
        summary["closed_trade_net_pnl"] = sum(trade["net_pnl"] for trade in engine.portfolio.trades)
        summary["open_position_pnl"] = (
            engine.portfolio.equity - config.risk.capital - summary["closed_trade_net_pnl"]
        )
        return engine, summary


def score(result):
    if result["trades"] < 3 or result["sharpe"] is None:
        return -10_000.0 + result["trades"]
    return result["sharpe"] - 2 * result["max_drawdown"]


def result_rows(experiments, cases, output, baseline, chosen):
    summaries = {}
    for label, config in cases.items():
        print(f"Ablation {label}", flush=True)
        engine, summary = experiments.run(config)
        summaries[label] = summary
        if label in {"A", "C", "D", "F", "G", "H"}:
            export(output / label, engine)
    bench_dir = output / "benchmarks"
    bench_dir.mkdir(exist_ok=True)
    for mode in ("buy_hold", "cash"):
        curve = benchmark(experiments, baseline, hold=mode == "buy_hold")
        summaries[mode], _ = metrics(curve, [], baseline.risk.capital)
        write_csv(bench_dir, mode, curve)
    changes = {"B": "A", "C": "A", "C_atr": "A", "D": "C", "D2": "C",
               "F": "D", "G": "D", "H": "F"}
    changes.update({key: "C" for key in chosen})
    rows = []
    for label, summary in summaries.items():
        parent = changes.get(label, "")
        reference = summaries.get(parent, {})
        deltas = {
            f"delta_{name}": summary[name] - reference[name]
            if parent and summary[name] is not None and reference[name] is not None else None
            for name in COMPARISON_FIELDS
        }
        rows.append({"experiment": label, "comparison": parent, **summary, **deltas})
    write_csv(output, "ablation_results", rows)
    return summaries


def benchmark(experiments, config, hold):
    from collections import defaultdict

    closes = defaultdict(dict)
    first_opens = defaultdict(dict)
    for symbol in experiments.symbols:
        for bar in experiments.bars.get(symbol, ()):
            day = bar.start.astimezone(ZoneInfo(config.session.timezone)).date()
            closes[day][symbol] = bar.close
            first_opens[day].setdefault(symbol, bar.open)
    positions, marks, receivables = {}, {}, defaultdict(float)
    cash = config.risk.capital
    fee = turnover = 0.0
    days = sorted(experiments.sessions)
    slip = config.execution.slippage_bps / 10_000
    commission = config.execution.fee_bps / 10_000
    if hold:
        allocation = cash / len(experiments.symbols)
        from math import floor

        # 以共同起始交易日为基准。没有该日开盘的份额以现金计。
        for symbol, opening in first_opens[days[0]].items():
            price = opening * (1 + slip)
            lot = experiments.lots.get(symbol, 1)
            amount = floor(allocation / (price * (1 + commission)) / lot) * lot
            positions[symbol] = amount
            cash -= amount * price * (1 + commission)
            turnover += amount * price
            fee += amount * price * commission
    curve = []
    for day in days:
        marks.update(closes[day])
        for symbol, action in experiments.actions.get(day, {}).items():
            if symbol in positions and day > days[0]:
                positions[symbol] *= action.split_ratio
                receivables[action.pay_date or day] += positions[symbol] * action.cash_dividend
        for payable in [payable for payable in receivables if payable <= day]:
            cash += receivables.pop(payable)
        session = experiments.sessions[day]
        duration = sum((end - start).total_seconds() for start, end in session.segments())
        notional = sum(shares * marks[symbol] for symbol, shares in positions.items())
        equity = cash + notional + sum(receivables.values())
        curve.append({"date": day, "equity": equity, "cash": cash, "notional": notional,
                      "market_seconds": duration, "exposure_seconds": duration if positions else 0,
                      "invested_seconds": duration * notional / equity, "turnover": turnover,
                      "transaction_costs": fee})
    return curve


def sensitivity(experiments, config, output, cutoff, quick):
    rows = []

    def measure(stage, label, candidate, **params):
        _, result = experiments.run(candidate, end=cutoff)
        row = {"stage": stage, "parameter": label, **params, **result}
        rows.append(row)
        return score(result), candidate

    # 分阶段评估，ATR 与乘数的相邻点用于比较稳定区域。
    periods = [7, 10, 14] if quick else [7, 10, 14, 21]
    multiples = [2.5, 3.0, 3.5] if quick else [2.0, 2.5, 3.0, 3.5, 4.0]
    grid = {}
    for i, period in enumerate(periods):
        for j, multiple in enumerate(multiples):
            trend = replace(config.supertrend.ltf, atr_period=period, multiplier=multiple)
            candidate = adjust(config, "supertrend", ltf=trend)
            grid[i, j] = measure("supertrend", "grid", candidate, atr_period=period, multiplier=multiple)
    stability = {}
    for (i, j), (quality, _) in grid.items():
        nearby = [grid[x][0] for x in ((i - 1, j), (i + 1, j), (i, j - 1), (i, j + 1)) if x in grid]
        neighbor_mean = mean(nearby)
        stability[i, j] = (quality + neighbor_mean) / 2
        row = rows[i * len(multiples) + j]
        row.update(neighbor_mean=neighbor_mean, stability=stability[i, j])
    best = grid[max(stability, key=stability.get)][1]

    stages = [
        ("rsi", "period", [7, 14, 21]), ("rsi", "pullback_lower", [35, 40, 45]),
        ("rsi", "recovery_threshold", [50, 55, 60]),
        ("regime", "er_period", [10, 20, 30]), ("regime", "er_threshold", [0.2, 0.3, 0.4, 0.5]),
        ("regime", "max_flip_count", [1, 2, 3]),
        ("exit", "stop_atr_buffer", [0.1, 0.2, 0.5]),
        ("exit", "mode", list(ExitMode)), ("risk", "risk_per_trade", [0.0025, 0.005, 0.01]),
        ("risk", "max_open_positions", [3, 5, 8]),
        ("universe", "relative_strength_percentile", [0.60, 0.70, 0.80]),
    ]
    for section, label, values in stages:
        base = best
        if section == "regime":
            base = adjust(best, "strategy", variant=Variant.REGIME)
        elif section == "universe":
            base = adjust(best, "universe", dynamic=True)
        tested = [measure(section, label, adjust(base, section, **{label: value}), value=str(value))
                  for value in values]
        if section == "rsi":
            best = max(tested, key=lambda row: row[0])[1]
    measure("joint", "stable_grid_and_rsi", best)
    write_csv(output, "parameter_sensitivity", rows)
    _heatmap(output, periods, multiples, grid)
    return best


def _heatmap(output, periods, multiples, grid):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    values = [[grid[i, j][0] for j in range(len(multiples))] for i in range(len(periods))]
    data = [[x if x > -1000 else float("nan") for x in row] for row in values]
    fig, axis = plt.subplots(figsize=(7, 4), layout="constrained")
    image = axis.imshow(data, cmap="RdYlGn", aspect="auto")
    axis.set_xticks(range(len(multiples)), multiples)
    axis.set_yticks(range(len(periods)), periods)
    axis.set(xlabel="Supertrend multiplier", ylabel="ATR period", title="Calibration score")
    for i, row in enumerate(values):
        for j, value in enumerate(row):
            axis.text(j, i, f"{value:.2f}" if value > -1000 else "<3 trades",
                      ha="center", va="center", fontsize=8)
    fig.colorbar(image, ax=axis)
    fig.savefig(output / "parameter_heatmap.png", dpi=150)
    plt.close(fig)


def split_windows(days):
    if len(days) < 35:
        return [], []
    if len(days) >= 750:
        import pandas as pd

        holdout_start = (pd.Timestamp(days[-1]) - pd.DateOffset(months=4)).date()
        holdout = [day for day in days if day >= holdout_start]
        windows = []
        anchor = pd.Timestamp(days[0])
        while (anchor + pd.DateOffset(months=32)).date() <= holdout[0]:
            bounds = [(anchor + pd.DateOffset(months=m)).date() for m in (0, 24, 28, 32)]
            windows.append(tuple([d for d in days if a <= d < b]
                                 for a, b in zip(bounds, bounds[1:])))
            anchor += pd.DateOffset(months=4)
        if windows and all(all(window) for window in windows):
            return windows, holdout
    length = len(days)
    holdout = days[-max(7, length // 6):]
    development = days[:length - len(holdout)]
    train, window = max(14, length * 2 // 5), max(4, length // 8)
    windows = [
        (development[i:i + train], development[i + train:i + train + window],
         development[i + train + window:i + train + window * 2])
        for i in range(0, len(development) - train - 2 * window + 1, window)
    ]
    return windows, holdout


def walk_forward_candidates(cases):
    # 候选参数的选择空间提前固定，避免全样本消融或敏感性结果影响早期测试窗。
    candidates = {key: cases[key] for key in ("A", "B", "C", "C_atr", "D", "D2", "E4", "G")}
    baseline, pullback, multi = (cases[label] for label in ("A", "C", "D"))
    candidates["A_atr7_factor2_5"] = adjust(
        baseline, "supertrend", ltf=replace(baseline.supertrend.ltf, atr_period=7, multiplier=2.5),
    )
    candidates["C_atr14_factor3_5"] = adjust(
        pullback, "supertrend", ltf=replace(pullback.supertrend.ltf, atr_period=14, multiplier=3.5),
    )
    candidates["C_rsi7_recover55"] = adjust(pullback, "rsi", period=7, recovery_threshold=55)
    adaptive = adjust(multi, "strategy", variant=Variant.MULTI_TIMEFRAME_REGIME)
    candidates["F_er_and_flips"] = adjust(adaptive, "regime", mode=RegimeMode.ER_FLIPS)
    return candidates


def walk_forward(experiments, cases, output, days):
    windows, holdout = split_windows(days)
    rows, oos = [], []
    latest = None
    running = next(iter(cases.values())).risk.capital
    oos_detail, oos_trades = [], []
    turnover = commission = 0.0
    missing_terminal_exits = 0
    stressed_pnl, stressed_trades, stressed_equity = 0.0, 0, 1.0
    for index, (train, validation, test) in enumerate(windows, 1):
        print(f"Walk-forward {index}", flush=True)
        calibrated = []
        for label, config in cases.items():
            _, train_metrics = experiments.run(config, train[0], train[-1])
            calibrated.append((score(train_metrics), label, config))
        candidates = sorted(calibrated, key=lambda trial: (-trial[0], trial[1]))[:3]
        validated = []
        for _, label, config in candidates:
            _, result = experiments.run(config, validation[0], validation[-1])
            validated.append((score(result), label, config))
        validation_score, label, latest = min(validated, key=lambda trial: (-trial[0], trial[1]))
        engine, result = experiments.run(latest, test[0], test[-1])
        _, doubled = experiments.run(adjust(
            latest, "execution", fee_bps=2 * latest.execution.fee_bps,
            slippage_bps=2 * latest.execution.slippage_bps,
        ), test[0], test[-1])
        stressed_pnl += doubled["closed_trade_net_pnl"] * stressed_equity
        stressed_trades += doubled["trades"]
        stressed_equity *= 1 + doubled["total_return"]
        missing_terminal_exits += result["open_positions_at_end"]
        rows.append({
            "fold": index, "selected": label, "train_start": train[0], "train_end": train[-1],
            "validation_start": validation[0], "validation_end": validation[-1],
            "validation_score": validation_score, "test_start": test[0], "test_end": test[-1],
            **result, "double_cost_total_return": doubled["total_return"],
            "double_cost_expectancy": doubled["expectancy"],
        })
        scale = running / latest.risk.capital
        oos.extend({"date": r["date"], "equity": r["equity"] * scale, "fold": index}
                   for r in engine.equity)
        oos_detail.extend({**r, "equity": r["equity"] * scale,
                           "turnover": turnover + r["turnover"] * scale,
                           "transaction_costs": commission + r["transaction_costs"] * scale}
                          for r in engine.equity)
        oos_trades.extend({**r, "net_pnl": r["net_pnl"] * scale}
                          for r in engine.portfolio.trades)
        turnover = oos_detail[-1]["turnover"]
        commission = oos_detail[-1]["transaction_costs"]
        write_json(output, f"walk_forward_fold_{index}_config", latest.to_dict())
        running = oos[-1]["equity"]
    if holdout and latest:
        engine, result = experiments.run(latest, holdout[0], holdout[-1])
        _, doubled = experiments.run(adjust(
            latest, "execution", fee_bps=2 * latest.execution.fee_bps,
            slippage_bps=2 * latest.execution.slippage_bps,
        ), holdout[0], holdout[-1])
        rows.append({"fold": "holdout", "selected": rows[-1]["selected"],
                     "test_start": holdout[0], "test_end": holdout[-1], **result,
                     "double_cost_total_return": doubled["total_return"],
                     "double_cost_expectancy": doubled["expectancy"]})
        export(output / "holdout", engine)
    write_csv(output, "walk_forward_results", rows, ("fold", "test_start", "test_end"))
    write_csv(output, "out_of_sample_equity", oos, ("date", "equity", "fold"))
    if oos_detail:
        result, _ = metrics(oos_detail, oos_trades, next(iter(cases.values())).risk.capital)
        result["unclosed_positions_across_folds"] = missing_terminal_exits
        result["double_cost_total_return"] = stressed_equity - 1
        result["double_cost_trades"] = stressed_trades
        result["double_cost_expectancy"] = stressed_pnl / stressed_trades if stressed_trades else None
        write_json(output, "out_of_sample_metrics", result)
    return rows


def stress(experiments, config, output, quick=False):
    base = config.execution
    cases = {
        **{f"cost_{factor}x": adjust(config, "execution", fee_bps=base.fee_bps * factor,
                                     slippage_bps=base.slippage_bps * factor)
           for factor in (1, 2, 3)},
        "delayed": adjust(config, "execution", delay_bars=1),
        "spread_proxy": adjust(config, "execution", fill_model=FillMode.SPREAD_PROXY),
        "swing_4h_15m": adjust(adjust(config, "timeframes", trend="4h", signal="15m"),
                              "session", allow_overnight=True),
        "swing_4h_15m_shortened": adjust(
            adjust(config, "timeframes", trend="4h", signal="15m", accept_shortened=True),
            "session", allow_overnight=True,
        ),
        "30m_5m": adjust(config, "timeframes", trend="30m", signal="5m"),
        "60m_15m": adjust(config, "timeframes", trend="60m", signal="15m"),
        "1d_1h": adjust(adjust(config, "timeframes", trend="1d", signal="1h"),
                        "session", allow_overnight=True),
        **{f"exit_{mode.value}": adjust(config, "exit", mode=mode) for mode in ExitMode},
        **{f"stop_{mode.value}": adjust(config, "exit", initial_stop_mode=mode) for mode in StopMode},
    }
    rows = []
    for label, candidate in cases.items():
        if minutes(candidate.timeframes.execution) > minutes(candidate.timeframes.signal):
            continue
        _, result = experiments.run(candidate)
        rows.append({"stress": label, **result})
    for symbol in experiments.symbols[:2] if quick else experiments.symbols:
        _, result = experiments.run(config, groups=[symbol])
        rows.append({"stress": f"symbol_{symbol}", **result})
    if not quick:
        for sector in sorted({experiments.sectors.get(s, "Unclassified") for s in experiments.symbols}):
            groups = [s for s in experiments.symbols if experiments.sectors.get(s, "Unclassified") == sector]
            _, result = experiments.run(config, groups=groups)
            rows.append({"stress": f"sector_{sector}", **result})
    write_csv(output, "stress_results", rows)


def market_attribution(experiments, config, output):
    engine, _ = experiments.run(config)
    spy = {}
    for bar in experiments.bars.get(config.universe.benchmark, ()):
        day = bar.start.astimezone(ZoneInfo(config.session.timezone)).date()
        if bar.end == experiments.sessions[day].close:
            spy[day] = bar.close
    most_recent = deque(maxlen=21)
    prior_volatility = deque(maxlen=63)
    daily = defaultdict(list)
    prior_equity = config.risk.capital
    results = []
    for row in engine.equity:
        day, equity = row["date"], row["equity"]
        change = equity / prior_equity - 1
        prior_equity = equity
        results.append(change)
        if len(most_recent) == most_recent.maxlen:
            trend = most_recent[-1] / most_recent[0] - 1
            trend_label = "bull" if trend > 0.03 else "bear" if trend < -0.03 else "sideways"
            level = stdev([b / a - 1 for a, b in zip(most_recent, list(most_recent)[1:])])
            volatility = "unknown"
            if len(prior_volatility) >= 10:
                volatility = "high" if level > median(prior_volatility) else "low"
            daily[trend_label, volatility].append(change)
            prior_volatility.append(level)
        else:
            daily["unknown", "unknown"].append(change)
        if day in spy:
            most_recent.append(spy[day])
        else:
            most_recent.clear()
    from math import prod

    write_csv(output, "market_environment", [
        {"environment": label, "volatility": vol, "sessions": len(returns),
         "compounded_daily_returns": prod(1 + r for r in returns) - 1, "mean_return": mean(returns)}
        for (label, vol), returns in sorted(daily.items())
    ])
    block = 5
    random = Random(314159)
    distribution = []
    for _ in range(500):
        sampled = []
        while len(sampled) < len(results):
            start = random.randrange(len(results) - block + 1)
            sampled.extend(results[start:start + block])
        value = peak = 1.0
        drawdown = 0.0
        for change in sampled[:len(results)]:
            value *= 1 + change
            peak = max(peak, value)
            drawdown = max(drawdown, 1 - value / peak)
        distribution.append((value - 1, drawdown))
    write_json(output, "block_bootstrap", {
        "block_sessions": block, "replications": len(distribution),
        **{label: {level: sorted(values)[round(fraction * (len(values) - 1))]
                   for level, fraction in (("p05", 0.05), ("p50", 0.5), ("p95", 0.95))}
           for label, values in zip(("net_return", "max_drawdown"), zip(*distribution))},
    })


def main():
    parser = arguments(argparse.ArgumentParser(description=__doc__))
    parser.add_argument("--quick", action="store_true", help="Reduce only the parameter grid and stock stress cases")
    args = parser.parse_args()
    config, bars, sessions, sectors, symbols, membership, actions, lots = load(args)
    days = sorted(sessions)
    if len(days) < 10:
        raise ValueError("Research requires at least ten trading sessions")
    suite = Experiments(bars, sessions, sectors, symbols, membership, actions, lots)
    cases = variants(config)
    cutoff = days[len(days) // 3]
    calibration = {key: suite.run(cases[key], end=cutoff)[1] for key in FILTERS}
    best_filter = max(FILTERS, key=lambda key: score(calibration[key]))
    cases["F"] = adjust(adjust(cases["D"], "strategy", variant=Variant.MULTI_TIMEFRAME_REGIME),
                        "regime", mode=FILTERS[best_filter])
    cases["H"] = adjust(cases["F"], "universe", dynamic=True)
    write_json(args.output, "calibration", {"end": cutoff, "selected_filter": best_filter,
                                            "filters": calibration})
    write_json(args.output, "case_configs", {key: case.to_dict() for key, case in cases.items()})
    result_rows(suite, cases, args.output, cases["A"], {*FILTERS, "E4_trend"})
    print("Parameter sensitivity", flush=True)
    sensitivity(suite, cases["C"], args.output, cutoff, args.quick)
    sequential_cases = walk_forward_candidates(cases)
    write_json(args.output, "walk_forward_candidates", {
        key: value.to_dict() for key, value in sequential_cases.items()
    })
    walk_forward(suite, sequential_cases, args.output, days)
    print("Stress cases", flush=True)
    stress(suite, cases["F"], args.output, args.quick)
    market_attribution(suite, cases["F"], args.output)


if __name__ == "__main__":
    main()
