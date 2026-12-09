"""从 IVV、IJH 的日度持仓和长桥报价构建大盘及中盘候选池。"""

import csv
from datetime import date, timedelta
import io
import math
import re
import time
from urllib.request import Request, urlopen

from investing_algorithm_framework.infrastructure.longbridge import NEW_YORK, _quote_request, us_symbol


HOLDINGS = {
    "IVV": ("https://www.ishares.com/us/products/239726/ishares-core-sp-500-etf/latest-holdings.csv", 450),
    "IJH": ("https://www.ishares.com/us/products/239763/ishares-core-s-p-mid-cap-etf/latest-holdings.csv", 350),
}
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
QUOTE_BATCH_SIZE = 200


def _number(value):
    try:
        number = float(str(value).replace(",", ""))
    except ValueError:
        return 0.0
    return number if math.isfinite(number) and number > 0 else 0.0


def issuer_holdings(content, as_of):
    """解析发行人原始快照及行业，按美东截止日拒绝过期或未来持仓。"""
    rows = csv.reader(io.StringIO(content.decode("utf-8-sig")))
    holdings_day = None
    for row in rows:
        if row[:1] == ["Fund Holdings as of"] and len(row) > 1:
            month, day, year = row[1].replace(",", "").split()
            holdings_day = date(int(year), MONTHS.index(month) + 1, int(day))
        if row[:2] == ["Ticker", "Name"]:
            header = row
            break
    else:
        raise ValueError("Missing iShares holdings table")
    if holdings_day is None or not as_of - timedelta(days=7) <= holdings_day <= as_of:
        raise ValueError("Stale or future iShares holdings date")
    required = ("Ticker", "Asset Class", "Sector", "Price", "Currency", "Market Value")
    if not set(required).issubset(header):
        raise ValueError("iShares holdings table is missing required columns")
    ticker, asset, sector, price, currency, value = map(header.index, required)
    members = {}
    for row in rows:
        if len(row) <= max(ticker, asset, sector, price, currency, value):
            continue
        if row[asset] != "Equity" or row[currency] != "USD":
            continue
        name = row[ticker].strip().upper().replace(" ", ".")
        name = name.removesuffix(".US")
        if not re.fullmatch(r"[A-Z0-9]+(?:[.-][A-Z0-9]+)*", name):
            # 持仓表也会包含 /WS 等公司行动附带的权证代码，策略只交易普通行情代码。
            continue
        symbol = us_symbol(name + ".US")
        holding = _number(row[value])
        if holding > members.get(symbol, (None, None, -1))[2]:
            group = row[sector].strip().casefold()
            members[symbol] = (group if group not in ("", "-", "--") else "unclassified",
                               _number(row[price]), holding)
    return holdings_day, members


def completed_turnover(quotes, cutoff):
    # 只用上一完整常规时段的成交额。盘中补跑时，当天报价的累计成交额不会参与排序。
    start = cutoff.astimezone(NEW_YORK).replace(hour=9, minute=30)
    values = {}
    for quote in quotes:
        amount = _number(quote.turnover)
        if not amount:
            continue
        try:
            stamp = quote.timestamp.astimezone(NEW_YORK)
        except (OSError, OverflowError, ValueError):
            # 部分无有效行情的代码会返回占位时间。该标的仍可按发行人持仓市值预筛。
            continue
        if start <= stamp <= cutoff:
            values[quote.symbol] = amount
    return values


def rank_candidates(large, mid, turnover, size):
    def ranked(members):
        return sorted(members, key=lambda s: (-turnover.get(s, 0), -members[s][2], s))

    # 为中盘保留约三分之一的历史行情名额，避免合并成交额排序后只剩大盘。
    mid_size = max(1, size // 3) if size > 1 else 0
    large_order, mid_order = ranked(large), ranked(mid)
    large_keep = large_order[:size - mid_size]
    large_set = set(large_keep)
    mid_keep = [symbol for symbol in mid_order if symbol not in large_set][:mid_size]
    ordered = dict.fromkeys((*large_keep, *mid_keep, *large_order, *mid_order))
    members = {**mid, **large}
    return {symbol: members[symbol][0] for symbol in list(ordered)[:size]}


def discover_candidates(client, cutoff, *, size, min_price):
    reports, eligible = {}, {}
    all_symbols = set()
    for fund, (url, minimum) in HOLDINGS.items():
        request = Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urlopen(request, timeout=25) as response:
            day, members = issuer_holdings(response.read(), cutoff.astimezone(NEW_YORK).date())
        if len(members) < minimum:
            raise ValueError(f"Incomplete {fund} holdings: {len(members)} equity symbols")
        reports[fund] = {"as_of": day.isoformat(), "stocks": len(members)}
        all_symbols.update(members)
        eligible[fund] = {symbol: row for symbol, row in members.items() if row[1] >= min_price}

    symbols = sorted(set(eligible["IVV"]) | set(eligible["IJH"]))
    if not symbols:
        raise ValueError("No eligible US stocks in the issuer holdings")
    turnover = {}
    # 批量报价不需要逐只请求历史 K 线，历史额度只分给最终截取的候选。
    for offset in range(0, len(symbols), QUOTE_BATCH_SIZE):
        if offset:
            time.sleep(.35)
        quotes = _quote_request(client.quote.quote, symbols[offset:offset + QUOTE_BATCH_SIZE])
        turnover.update(completed_turnover(quotes, cutoff))
    candidates = rank_candidates(eligible["IVV"], eligible["IJH"], turnover, size)
    return candidates, {"funds": reports, "matched": len(all_symbols), "eligible": len(symbols),
                        "with_prior_session_turnover": len(turnover),
                        "ranking": "prior_session_turnover_then_holding_value" if turnover else "holding_value"}
