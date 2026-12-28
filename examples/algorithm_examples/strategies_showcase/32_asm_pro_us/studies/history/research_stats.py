"""研究口径。按完整持仓周期计交易，按配对交易日计收益差。"""

from collections import Counter, defaultdict
from datetime import datetime
from functools import lru_cache
from math import floor, fsum, sqrt
from statistics import fmean, stdev

import numpy as np

from ...data.actions import ActionState
from ...market import MINUTE, NY
from .research_data import SPY


def curve(initial, days, exposure, turnover, fees):
    previous = peak = initial
    drawdown = 0
    daily = []
    for day, weight in zip(days, exposure, strict=True):
        equity = day["equity"]
        peak = max(peak, equity)
        drawdown = min(drawdown, equity / peak - 1)
        daily.append(dict(date=day["date"], equity=equity, exposure=weight,
                          daily_return=equity / previous - 1, stale=day.get("stale", [])))
        previous = equity
    changes = [d["daily_return"] for d in daily]
    sigma = stdev(changes) if len(changes) > 1 else 0
    return dict(daily=daily, total_return=previous / initial - 1, max_drawdown=-drawdown,
                sharpe=fmean(changes) / sigma * sqrt(252) if sigma else None,
                turnover=turnover / initial, mean_exposure=fmean(exposure), costs=fees)


def cycles(events):
    """卖完才封账。分批只累计现金流，派息只在除息时归属，支付不重复计算。"""
    stops, current, closed = {}, {}, []
    for event in events:
        symbol = event.get("symbol")
        kind = event["kind"]
        if kind == "intent":
            stops[symbol] = event["stop"]
        if kind == "action" and symbol in current:
            trade = current[symbol]
            shares = event["account"]["positions"].get(symbol, 0)
            trade["net"] += event["fraction_cash"] + shares * event["dividend"]
        elif event.get("fill_qty"):
            side, qty = event["side"], event["fill_qty"]
            if event.get("reason") == "entry" or ("reason" not in event and side == "buy"):
                trade = current.setdefault(symbol, dict(
                    symbol=symbol, entry_id=event["entry_id"], opened=event["at"],
                    signal_at=event["signal_at"], net=0.0, fees=0.0, risk=0.0, fills=0,
                ))
                trade["risk"] += qty * abs(event["price"] - stops[symbol])
            trade = current[symbol]
            if trade["entry_id"] != event["entry_id"]:
                raise ValueError("跨订单混入不同入场周期")
            trade["fees"] += event["fee"]
            trade["fills"] += 1
            trade["net"] += qty * event["price"] * (1 if side == "sell" else -1) - event["fee"]
        else:
            continue
        if symbol not in event["account"]["positions"]:
            trade = current.pop(symbol)
            start = datetime.fromisoformat(trade["opened"]).astimezone(NY)
            end = datetime.fromisoformat(event["at"]).astimezone(NY)
            trade.update(closed=event["at"], exit_year=str(end.year),
                         exit_reason=event.get("reason", kind), overnight=start.date() != end.date(),
                         holding_minutes=(datetime.fromisoformat(event["at"])
                                          - datetime.fromisoformat(trade["opened"])) / MINUTE,
                         r_multiple=trade["net"] / trade["risk"] if trade["risk"] > 0 else None)
            closed.append(trade)
    return closed


def summary(trades):
    values = [t["net"] for t in trades]
    gains, losses = fsum(x for x in values if x > 0), -fsum(x for x in values if x < 0)
    rs = [t["r_multiple"] for t in trades if t["r_multiple"] is not None]
    return dict(trades=len(values), net=fsum(values), expectancy=fmean(values) if values else None,
                win_rate=sum(v > 0 for v in values) / len(values) if values else None,
                pf=gains / losses if losses else None,
                mean_r=fmean(rs) if rs else None,
                holding_minutes=fmean(t["holding_minutes"] for t in trades) if trades else None)


def attribution(trades, field):
    grouped = defaultdict(list)
    for trade in trades:
        grouped[trade[field]].append(trade)
    return {k: summary(v) for k, v in sorted(grouped.items())}


def without_top_three(trades):
    # 不足三笔盈利时保留所有亏损，注明实际剔除数，避免删掉亏损美化结果。
    winners = sorted((t for t in trades if t["net"] > 0), key=lambda t: -t["net"])[:3]
    removed = {t["entry_id"] for t in winners}
    return dict(removed=len(removed), **summary([t for t in trades if t["entry_id"] not in removed]))


def metrics(trial):
    book = trial.book
    fills = [e for e in book.log if e.get("fill_qty")]
    turnover = fsum(e["price"] * e["fill_qty"] for e in fills)
    report = curve(book.config.risk.initial_cash_usd, trial.days, trial.exposure, turnover, book.fees)
    durations = [(s.close - s.open) // MINUTE for s in trial.sessions.values()]
    report["mean_exposure"] = fsum(w * n for w, n in zip(trial.exposure, durations, strict=True)) / sum(durations)
    trades = cycles(book.log)
    rejects = Counter(e.get("cause") or e.get("reason") for e in book.log if e["kind"] in
                      ("risk_rejected", "rejected", "cancelled", "expired", "timeout"))
    counts = Counter(e["kind"] for e in book.log)
    targets = Counter(e["reason"] for e in fills if e["reason"] in ("tp1", "tp2"))
    report.update(
        **summary(trades), cycles=trades, open_positions=len(book.positions),
        outstanding=len(book.working), signals=dict(trial.alerts),
        candidates=trial.counts["candidates"], intents=counts["intent"], orders=counts["order"],
        entries=len({e["entry_id"] for e in fills if e["side"] == "buy"}),
        fills=len(fills), partial_fills=counts["partial"], target_fills=dict(targets),
        rejections=dict(rejects), risk_rejected=counts["risk_rejected"],
        order_rejected=counts["rejected"], cancelled=counts["cancelled"],
        expired=counts["expired"], timeouts=counts["timeout"],
        loss_locks=counts["loss_lock"], stale_events=counts["stale_mark"],
        no_warm_window=not trial.alerts["windows_ready"],
        by_symbol=attribution(trades, "symbol"), by_year=attribution(trades, "exit_year"),
        without_top_three=without_top_three(trades),
        excluding_overnight=summary([t for t in trades if not t["overnight"]]),
        filters={key: dict(observed=n, rejected=trial.failures[key], rate=trial.failures[key] / n)
                 for key, n in trial.denominators.items()},
    )
    return report


def passive(tape, sessions, initial, fee_bps, exposures=None):
    """首个可见开盘调仓。历史平均仓位对照只读取前一交易日及更早数据。"""
    state = ActionState(SPY, 0)
    cash, fees, turnover = initial, 0.0, 0.0
    days, weights = [], []
    rate = fee_bps / 10000
    for index, session in enumerate(sessions):
        for event in tape.actions.get(session.open, ()):
            if event.action.symbol == SPY:
                cash += state.apply(event)
        cash += state.settle(session.date)
        due = fsum(amount for _, amount in state.receivables.values())
        opening = tape.prices[session.open].get(SPY)
        closing = next((e.raw.close for e in tape.minutes.get(session.close, ())
                        if e.raw.symbol == SPY), None)
        if opening is None or closing is None:
            return dict(unavailable="spy_boundary_missing", day=str(session.date))
        if exposures is not None or not index:
            weight = 1 if exposures is None else fmean(exposures[:index]) if index else 0
            desired = floor(weight * (cash + due + state.shares * opening) / opening)
            quantity = min(desired - state.shares, floor(cash / (opening * (1 + rate))))
            amount = abs(quantity * opening)
            fees += amount * rate
            turnover += amount
            cash -= quantity * opening + amount * rate
            state.shares += quantity
        equity = cash + due + state.shares * closing
        days.append(dict(date=str(session.date), equity=equity))
        weights.append(state.shares * closing / equity)
    return dict(curve(initial, days, weights, turnover, fees), exposure_basis="daily_close")


@lru_cache(maxsize=16)
def block_indices(n, size=5, draws=2000, seed=20261214):
    # 重叠移动块，每次同时采样两个模型的同一组日期。
    starts = np.random.default_rng(seed).integers(0, n - size + 1, (draws, (n + size - 1) // size))
    return (starts[:, :, None] + np.arange(size)).reshape(draws, -1)[:, :n]


def paired(left, right):
    if not left.get("daily") or not right.get("daily"):
        return None
    if [x["date"] for x in left["daily"]] != [x["date"] for x in right["daily"]]:
        raise ValueError("配对收益的交易日不一致")
    diff = np.array([a["daily_return"] - b["daily_return"]
                     for a, b in zip(left["daily"], right["daily"])])
    if len(diff) < 10:
        return dict(mean=float(diff.mean()), interval=None, insufficient_blocks=True)
    means = diff[block_indices(len(diff))].mean(axis=1)
    lo, hi = np.quantile(means, [0.025, 0.975]).tolist()
    return dict(mean=float(diff.mean()), interval=[lo, hi], includes_zero=lo <= 0 <= hi)


def compare(left, right):
    result = dict(paired_daily=paired(left, right))
    if "signals" in right:
        result["delta_signals"] = left["signals"].get("signal_long", 0) - right["signals"].get("signal_long", 0)
        for field in ("entries", "fills", "trades", "expectancy", "total_return"):
            a, b = left[field], right[field]
            result["delta_" + field] = None if a is None or b is None else a - b
    return result
