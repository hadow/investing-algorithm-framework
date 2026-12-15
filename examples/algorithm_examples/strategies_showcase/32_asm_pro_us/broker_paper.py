"""ASM 专用长桥模拟盘。单日运行，不提供实盘开关。"""

import argparse
from datetime import date, datetime, timezone
import json
from math import isfinite
import os
from pathlib import Path
import sys
import time

if not __package__:
    script = Path(__file__).resolve()
    sys.path.insert(0, str(script.parents[4]))
    __package__ = f"examples.algorithm_examples.strategies_showcase.{script.parent.name}"

from investing_algorithm_framework.infrastructure.longbridge.runner import single_runner
from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from .broker_data import DIRECTORY, ROOT, calendar, paper_client
from .broker_orders import BrokerBook, Router
from .broker_signals import build
from .config import load_config
from .doctor import DEFAULT_CONFIG
from .market import MINUTE, _observation
from .quotes import QuoteError, Quotes, category, now_utc
from .replay import encode
from .shadow import unpack


def status(folder, phase, **data):
    report = dict(phase=phase, pid=os.getpid(), at=now_utc().isoformat(), paper=True, **data)
    atomic_json(folder / "health.json", report)
    print(encode(report), flush=True)


def subscribe(client, signals):
    quotes = Quotes(live=True, client=client)
    quotes.check(signals.session)
    for symbol in signals.monitor:
        quotes._call(lambda: client.subscribe_candlesticks(symbol, "1m"))
    return quotes


def receive(client, signals, now):
    # 推送断档后按框架缓存轮询补齐。收到时间保持原值，补拉不追发过时信号。
    session = signals.session
    stream = signals.engine.stream
    if now >= session.open + MINUTE and 11 <= now.second < 55:
        expected = now.replace(second=0, microsecond=0)
        for symbol in signals.monitor:
            if expected in stream.closed[symbol][1]:
                continue
            key = symbol, expected
            if key in client.recovered:
                continue
            client.recovered.add(key)
            candles = client.get_candlesticks(symbol, "1m", count=390)
            with client.receive_lock:
                received = now_utc()
                for item in candles:
                    start = item.timestamp.astimezone(timezone.utc)
                    if (session.trading_at(start) and start + MINUTE <= received
                            and (symbol, start) not in stream.seen):
                        client.received.append(_observation(item, symbol, start, received, False))
            break
    rows, now = client.drain()
    return [r for r in rows if r.symbol in signals.monitor and session.trading_at(r.start)], now


def reserve_batch(router, signals, end, report, values, now):
    book = router.book
    if book.last_end and end <= datetime.fromisoformat(book.last_end):
        return
    # 重启只恢复历史指标。上一批已过或当前分钟已过就不能追发入场。
    book.last_end = end.isoformat()
    if not router.session.trading_at(now) or now >= end + MINUTE:
        book.save()
        return
    router.execution.signal_close(now, values, router.session)
    equity = min(book.equity, book.config.risk.initial_cash_usd)
    for symbol in report["candidates"]:
        if ((book.path.parent / "STOP").exists() or symbol in router.forbidden
                or any(r.get("uncertain") for r in book.remote.values())
                or symbol in book.sold or symbol in book.deferred):
            book.record(now, "risk_rejected", symbol=symbol, reason="blocked_or_sold")
            continue
        gate = signals.engine.gates[symbol]
        candidate = gate.candidate
        if candidate and candidate.end == end and book.reserve(candidate, now, equity):
            gate.record_intent(candidate)
            book.cooldown[symbol] = gate.index
    book.sold.clear()
    book.save()


def restore_feed(folder, signals, book):
    for path in sorted((folder / "feed").glob("*.json")):
        item = json.loads(path.read_text(encoding="utf-8"))
        rows = [unpack(r) for r in item["rows"]]
        for _ in signals.advance(rows, datetime.fromisoformat(item["at"])):
            pass
    for symbol, index in book.cooldown.items():
        signals.engine.gates[symbol].signals.last_signal = index


def cycle(router, signals, quotes, folder):
    client, book = router.client, router.book
    for order in list(book.working.values()):
        if order.id in book.remote:
            try:
                router.reconcile(order)
            except ValueError:
                # 未知提交不重试，继续保护其他已核对的持仓。
                if not book.remote[order.id].get("uncertain"):
                    raise
    if (folder / "STOP").exists():
        book.cancel_entries(now_utc(), "operator_stop")
    snapshots = {}
    for symbol in sorted(book.occupied):
        try:
            stamp, price = quotes.latest(symbol)
        except QuoteError:
            continue
        now = now_utc()
        if (signals.session.trading_at(stamp) and stamp <= now < stamp + MINUTE
                and isfinite(price) and price > 0):
            snapshots[symbol] = stamp, price
    now = now_utc()
    book.mark(now, {s: p for s, (_, p) in snapshots.items()})
    rows, sampled = receive(client, signals, now)
    due = signals.ends and signals.ends[0] <= sampled
    if rows or due:
        record = dict(at=sampled, rows=[(r.symbol, r.start, r.available_at, r.payload()) for r in rows])
        atomic_json(folder / "feed" / sampled.strftime("%H%M%S%f.json"), json.loads(encode(record)))
    # 成交前或保护价生效前的盘中高低点不可触发事后退出。
    for row in rows:
        p = book.positions.get(row.symbol)
        if (p and row.bar and row.start >= p.opened and row.bar.end <= sampled < row.bar.end + MINUTE
                and (not p.first_at or row.start >= p.first_at)
                and (row.symbol, row.start) not in signals.engine.stream.seen):
            book.protect(row.symbol, sampled, row.bar.low, row.bar.high)
    for symbol, (stamp, price) in snapshots.items():
        p = book.positions.get(symbol)
        if p and stamp > p.opened and (not p.first_at or stamp > p.first_at):
            book.protect(symbol, sampled, price, price)
    for end, report, values in signals.advance(rows, sampled, set(book.positions), set(book.working)):
        decision = now_utc()
        report.update(published_at=decision.isoformat(), mode="longbridge_paper")
        atomic_json(folder / "decisions" / end.strftime("%H%M.json"), report)
        reserve_batch(router, signals, end, report, values, decision)
    if book.occupied or book.remote or book.locked:
        book.save()
    # 同一批只用决策后新收到的报价。退出先于买入，未获确认不做本地成交。
    for order in sorted(list(book.working.values()), key=lambda o: o.side == "buy"):
        if order.id in book.remote or order.symbol not in snapshots:
            continue
        if router.session.trading_at(now_utc()):
            try:
                router.send(order, *snapshots[order.symbol])
            except Exception:
                if order.id not in book.remote:
                    raise
                book.remote[order.id]["uncertain"] = True
                book.save()


def transient(exc):
    reason = str(exc) if isinstance(exc, QuoteError) else category(exc)
    return reason in ("network", "dns", "rate_limit", "service_unavailable")


def run(args, folder, sessions):
    config = load_config(DEFAULT_CONFIG)
    session = sessions[args.day]
    status(folder, "warming", trading_enabled=False, open=session.open.isoformat(),
           close=session.close.isoformat())
    signals = build(config, sessions, folder, args.actions)
    book = BrokerBook(config, folder, session)
    restore_feed(folder, signals, book)
    client = paper_client(args.env)
    client.recovered = set()
    router = Router(client, book, session)
    try:
        cash = router.refresh()
        Quotes(client=client, live=True).check(session)
        coverage = signals.coverage()
        meta = dict(selected=len(signals.pool.symbols), monitor=len(signals.monitor),
                    excluded_external=len(set(signals.pool.symbols) & router.forbidden),
                    min_higher=min(c[240] for c in coverage.values()),
                    usd_positive=cash > 0, covers_budget=cash >= config.risk.initial_cash_usd,
                    open=session.open.isoformat(), close=session.close.isoformat(),
                    action_coverage="unverified" if args.actions else "no_action_file")
        if not args.authorize_asm_paper:
            subscribe(client, signals)
            status(folder, "checked", trading_enabled=False, **meta)
            return
        # 盘前定期写入心跳。临近开盘才持续订阅，防止几小时前的缓存替代实时行情。
        while now_utc() < session.open - 5 * MINUTE:
            if (folder / "STOP").exists() and not book.occupied:
                status(folder, "stopped", trading_enabled=False)
                return
            status(folder, "waiting", trading_enabled=False, **meta)
            time.sleep(30)
        # 临近开盘重建模拟连接，避免依赖盘前闲置数小时的会话。
        client.close()
        client = paper_client(args.env)
        client.recovered = set()
        router = Router(client, book, session)
        while True:
            try:
                quotes = subscribe(client, signals)
                router.refresh()
                meta["excluded_external"] = len(set(signals.pool.symbols) & router.forbidden)
                break
            except Exception as exc:
                if not transient(exc) or now_utc() >= session.close:
                    raise
                status(folder, "subscription_retry", trading_enabled=False, **meta)
                time.sleep(10)
        while now_utc() < session.open:
            status(folder, "subscribed", trading_enabled=False, **meta)
            time.sleep(min(15, max(0, (session.open - now_utc()).total_seconds())))
        next_status = 0
        client.trading_enabled = True
        while session.trading_at(now_utc()):
            if (folder / "STOP").exists() and not book.occupied:
                status(folder, "stopped", trading_enabled=False)
                return
            try:
                cycle(router, signals, quotes, folder)
                if quotes.blocked:
                    raise QuoteError(quotes.blocked)
            except Exception as exc:
                if not transient(exc):
                    raise
                # 只重试行情与对账。已有提交标记的委托绝不再次调用提交接口。
                book.cancel_entries(now_utc(), "connection_interrupted")
                book.save()
                status(folder, "reconnecting", trading_enabled=False, **meta)
                client.trading_enabled = False
                time.sleep(5)
                quotes = Quotes(live=True, client=client)
                client.trading_enabled = True
                continue
            if time.monotonic() >= next_status:
                status(folder, "running", trading_enabled=True, locked=book.locked,
                       stale=len(book.stale), positions=len(book.positions), working=len(book.working),
                       submitted=sum(bool(r.get("external")) for r in book.remote.values()),
                       uncertain=sum(bool(r.get("uncertain")) for r in book.remote.values()),
                       stop_requested=(folder / "STOP").exists(), last_signal_end=book.last_end,
                       minutes=len(signals.engine.stream.seen), **meta)
                next_status = time.monotonic() + 15
            time.sleep(0.5)
        client.trading_enabled = False
        # 日单到收盘由券商失效。最后只读核对，尚未终结则在报告中保留。
        book.cancel_entries(now_utc(), "session_end", "expired")
        for order in list(book.working.values()):
            if order.id in book.remote:
                router.reconcile(order)
        book.save()
        status(folder, "closed", trading_enabled=False, positions=len(book.positions),
               working=len(book.working),
               submitted=sum(bool(r.get("external")) for r in book.remote.values()))
    finally:
        client.trading_enabled = False
        client.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--day", type=date.fromisoformat, required=True)
    parser.add_argument("--env", type=Path, default=ROOT / ".env")
    parser.add_argument("--actions", type=Path)
    parser.add_argument("--authorize-asm-paper", action="store_true")
    args = parser.parse_args()
    folder = DIRECTORY / str(args.day)
    sessions = calendar(args.day, now_utc())
    with single_runner(DIRECTORY):
        try:
            run(args, folder, sessions)
        except Exception as exc:
            status(folder, "failed", trading_enabled=False, kind=type(exc).__name__,
                   error=str(exc) if isinstance(exc, QuoteError) else category(exc))
            raise SystemExit(2) from None


if __name__ == "__main__":
    main()
