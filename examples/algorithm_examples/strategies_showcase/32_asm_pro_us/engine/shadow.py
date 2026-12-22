"""长桥只读影子输入。持久化原始可见时间，重启不使用后补文件覆盖盘中记录。"""

from dataclasses import replace
from datetime import datetime
import json
from math import isfinite

from ..market import Bar, MINUTE, NY, Observation
from .paper import saved, synchronize
from ..data.quotes import QuoteError, now_utc, poll, security
from .replay import encode
from ..strategy.scan import replay


def unpack(item):
    symbol, start, received, payload = item
    start = datetime.fromisoformat(start)
    received = datetime.fromisoformat(received)
    if isinstance(payload, str):
        return Observation(symbol, start, received, None, payload)
    bar = Bar(symbol, start, start + MINUTE, *payload[:5], available_at=received,
              turnover=payload[5])
    return Observation(symbol, start, received, bar)


def recorded(db, account):
    rows, prices = [], {}
    for stamp, kind, payload in db.execute(
        "SELECT at,kind,payload FROM asm_feed WHERE account=? ORDER BY at", (account,)
    ):
        values = json.loads(payload)
        if kind == "bars":
            rows.extend(map(unpack, values))
        elif kind == "quotes":
            prices[datetime.fromisoformat(stamp)] = {
                s: (datetime.fromisoformat(t), p) for s, (t, p) in values.items()
            }
    return rows, prices


def shadow_step(db, account, config, history, members, first, last, daily, quotes,
                *, clock=now_utc, **options):
    now = clock()
    session = history.sessions[last]
    if now.astimezone(NY).date() != last or now < session.open:
        raise ValueError("影子运行需要当前美东交易日且已开盘")
    prior = saved(db, account)
    held = prior["holdings"] if prior else ()
    pending = prior["working"] if prior else ()
    rows, prices = recorded(db, account)
    # 模拟起点以后的所有行情只能来自已记录的只读接收流。
    prefix = [r for r in history.observations if r.start < history.sessions[first].open]
    history = replace(history, observations=prefix + rows)
    history.observations.sort(key=lambda r: (r.available_at, r.symbol, r.start))
    report = next(replay(config, history, members, last, last, daily=daily, scan=False,
                         held=held, pending=pending))
    monitor = [security(s) for s in report["monitor"]]
    errors = {}
    if session.trading_at(now) and (not prior or now > datetime.fromisoformat(prior["last_event"]["at"])):
        seen = {(r.symbol, r.start): r for r in rows}
        fresh = list(poll(quotes, session, monitor, clock, seen, errors))
        latest = {}
        if "calendar_or_subscription" not in errors:
            for name in monitor:
                try:
                    stamp, price = quotes.latest(name)
                except QuoteError as exc:
                    errors[name + "/quote"] = str(exc)
                    continue
                if not isfinite(price) or price <= 0 or stamp > clock():
                    errors[name + "/quote"] = "invalid_quote"
                    continue
                latest[name] = stamp, price
        now = clock()
        if fresh:
            records = [(r.symbol, r.start, r.available_at, r.payload()) for r in fresh]
            db.execute("INSERT INTO asm_feed VALUES(?,?,?,?)",
                       (account, now.isoformat(), "bars", encode(records)))
            history.observations.extend(fresh)
            history.observations.sort(key=lambda r: (r.available_at, r.symbol, r.start))
        # 整批取完才可用，不用上个分钟的报价成交，不重复使用同一分钟的容量。
        minute = now.replace(second=0, microsecond=0)
        for name, (stamp, _) in list(latest.items()):
            if stamp < minute:
                errors[name + "/quote"] = "stale_quote"
                del latest[name]
        if latest and session.trading_at(now) and (not prices or max(prices) < minute):
            prices[now] = latest
            db.execute("INSERT INTO asm_feed VALUES(?,?,?,?)",
                       (account, now.isoformat(), "quotes", encode(latest)))
    result = synchronize(db, account, config, history, members, first, last, daily=daily,
                         through=now, prices=prices, **options)
    result.update(monitor=monitor, errors=errors, received_minutes=len(history.observations) - len(prefix),
                  quote_batches=len(prices))
    return result
