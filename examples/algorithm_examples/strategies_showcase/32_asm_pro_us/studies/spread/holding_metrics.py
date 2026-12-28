"""封账后的持仓归因。日线、未来价格和其他组的成交都不能回流至交易决策。"""

from datetime import datetime
from math import fsum, isfinite
from statistics import fmean

from ...market import NY
from ...paths import DIRECTORY
from ..entry.entry_quotes import load


def daily_reference(days, symbols, directory=DIRECTORY):
    """只在回放结束后从后续盘前日线文件提取原始开收盘，优先最早归档并记录来源。"""
    result = {day: {} for day in days}
    for folder in sorted(directory.glob("????-??-??")):
        if folder.name <= min(days):
            continue
        for path in sorted((folder / "Day").glob("*.json")):
            symbol = path.name.rsplit("-", 6)[0]
            if symbol not in symbols:
                continue
            payload = load(path)
            rows = payload["rows"] if isinstance(payload, dict) else payload
            for stamp, opening, _, _, close, *_ in rows:
                day = str(datetime.fromtimestamp(stamp, NY).date())
                if day not in result or day >= folder.name or symbol in result[day]:
                    continue
                if all(isfinite(x) and x > 0 for x in (opening, close)):
                    result[day][symbol] = dict(open=opening, close=close, snapshot=folder.name,
                                               source=payload.get("source") if isinstance(payload, dict)
                                               else "longbridge")
    return result


def changes(values):
    """按对应股数统计正、负两侧美元差额，缺失不能作为零损益。"""
    valid = [v for v in values if v is not None]
    return dict(observed=len(valid), missing=len(values) - len(valid),
                positive=fsum(x for x in valid if x > 0) if valid else None,
                negative=fsum(x for x in valid if x < 0) if valid else None,
                net=fsum(valid) if valid else None)


def label_sales(sales, prices):
    for sale in sales:
        quote = prices.get(sale["symbol"])
        if quote:
            sale["close"] = (quote["close"] - sale["price"]) * sale["fill_qty"]
            sale["close_source"] = quote["snapshot"]


def horizons(sales):
    return {label: changes([row.get(label) for row in sales]) for label in ("m30", "m60", "close", "late")}


def gap_labels(daily, prices):
    """实际隔夜股数乘以次日开盘减前日收盘。缺日线时只接受正盘第一分钟的开盘价。"""
    values = []
    for prior, today in zip(daily, daily[1:]):
        before, after = prices[prior["day"]], prices[today["day"]]
        by_symbol = {}
        for symbol, qty in prior["positions"].items():
            closing = before.get(symbol, {}).get("close")
            opening = after.get(symbol, {}).get("open", today["opening_prices"].get(symbol))
            value = (opening - closing) * qty if opening and closing else None
            by_symbol[symbol] = value
            values.append(value)
        today["gap_by_symbol"] = by_symbol
    return changes(values)


def matched_delay(baseline, trial):
    """匹配同标的同一入场信号的完整周期。只比较最终退出更晚的周期，按双方较小股数归一。"""
    reference = {(t["symbol"], t["signal_at"]): t for t in baseline}
    differences = []
    for trade in trial:
        other = reference.get((trade["symbol"], trade["signal_at"]))
        if not other or datetime.fromisoformat(trade["closed"]) <= datetime.fromisoformat(other["closed"]):
            continue
        size = min(trade["shares"], other["shares"])
        differences.append(size * (trade["net"] / trade["shares"] - other["net"] / other["shares"]))
    return changes(differences)


def enrich(report, directory=DIRECTORY):
    """只处理分段和已成交回报。独立日从空仓开始，不能用其推断隔夜回报。"""
    days = [row["day"] for row in report["coverage"]]
    paper = report["paper_opening_sales"]
    symbols = {r["symbol"] for sales in paper.values() for r in sales or []}
    for segment in report["segments"]:
        for arms in segment.values():
            for arm in arms.values():
                symbols.update(arm["pnl_by_symbol"])
    prices = daily_reference(days, symbols, directory)
    report["daily_reference"] = prices
    for day, sales in paper.items():
        label_sales(sales or [], prices[day])
    report["paper_horizons"] = horizons([r for sales in paper.values() for r in sales or []])
    for segment in report["segments"]:
        for arms in segment.values():
            for arm in arms.values():
                daily = arm["daily"]
                for row in daily:
                    label_sales(row["opening_sales"], prices[row["day"]])
                arm["horizons"] = horizons([sale for d in daily for sale in d["opening_sales"]])
                arm["overnight_gap"] = gap_labels(daily, prices)
                trades = arm["closed_trades"]
                gains = [t["net"] for t in trades if t["net"] > 0]
                losses = [-t["net"] for t in trades if t["net"] < 0]
                arm["payoff_ratio"] = fmean(gains) / fmean(losses) if gains and losses else None
                arm["later_than_current"] = matched_delay(arms["current"]["closed_trades"], trades)
