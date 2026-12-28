"""ASM 专用长桥模拟盘。单日运行，不提供实盘开关。"""

import argparse
from dataclasses import replace
from datetime import datetime, timezone
import json
from math import isfinite
import os
import time

from investing_algorithm_framework.infrastructure.longbridge.runner import single_runner
from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from .data import (
    BrokerReadError, StartupError, calendar, failure_details, paper_client, read_broker, startup_check,
)
from .orders import BrokerBook, Router
from .recovery import open_book, reconcile_book, retained
from .signals import build
from ..config import load_config
from ..data.events import minute_change
from ..market import MINUTE, _observation
from ..paths import DEFAULT_CONFIG, DIRECTORY
from ..data.quotes import QuoteError, Quotes, category, now_utc
from ..engine.replay import encode
from ..strategy.scan import account_order
from ..engine.shadow import unpack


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
            candles = read_broker(lambda: client.get_candlesticks(symbol, "1m", count=390), "cache")
            client.recovered.add(key)
            with client.receive_lock:
                received = now_utc()
                for item in candles:
                    start = item.timestamp.astimezone(timezone.utc)
                    if not session.trading_at(start) or start + MINUTE > received:
                        continue
                    row = _observation(item, symbol, start, received, False, source="cache_backfill")
                    key = symbol, start
                    # 缓存也可能修订已见分钟。相同版本不在每次补数时重复写入。
                    previous = client.cache_versions.get(key, stream.seen.get(key))
                    if previous is None or previous.payload() != row.payload():
                        client.received.append(row)
                    client.cache_versions[key] = row
            break
    rows, now = client.drain()
    return [r for r in rows if r.symbol in signals.monitor and session.trading_at(r.start)], now


def reserve_batch(router, signals, end, report, values, now):
    book = router.book
    if book.last_end and end <= datetime.fromisoformat(book.last_end):
        return
    # 重启只恢复历史指标。上一批已过或当前分钟已过就不能追发入场。
    book.last_end = end.isoformat()
    if (getattr(router.session, "break_start", None) and end == router.session.break_start
            and end <= now < end + MINUTE):
        # 午休前最后一根只更新保护和退出意图，下午恢复后用新报价处理。
        router.execution.signal_close(now, values, router.session)
    if not router.session.trading_at(now) or now >= end + MINUTE:
        book.save()
        return
    router.execution.signal_close(now, values, router.session)
    equity = min(book.equity, book.config.risk.capital)
    blocked = set(book.sold) | set(book.deferred) | router.forbidden | book.occupied
    batch = []
    for symbol in account_order(report, blocked):
        if ((book.path.parent / "STOP").exists() or symbol in router.forbidden
                or any(r.get("uncertain") for r in book.remote.values())
                or symbol in book.sold or symbol in book.deferred):
            book.record(now, "risk_rejected", symbol=symbol, reason="blocked_or_sold")
            continue
        gate = signals.engine.gates[symbol]
        candidate = gate.candidate
        if (candidate and getattr(book.config, "overnight_limits", None)
                and candidate.levels.direction == 1 and now >= router.session.close - 15 * MINUTE):
            book.record(now, "risk_rejected", symbol=symbol, reason="overnight_cutoff")
            continue
        if candidate and candidate.end == end:
            batch.append(candidate)
    for candidate, order in book.reserve_ranked(batch, now, equity):
        if order:
            symbol = candidate.symbol
            gate = signals.engine.gates[symbol]
            gate.record_intent(candidate)
            book.cooldown[symbol] = gate.index
    book.sold.clear()
    book.save()


def feed_record(stream, rows, sampled, mode):
    """保留原始载荷，按接收顺序记录来源及与首条观测的关系。"""
    record = dict(at=sampled, push_candlestick_mode=mode, rows=[], audit=[])
    first = {}
    for row in sorted(rows, key=lambda r: r.available_at):
        key = row.symbol, row.start
        reference = first.get(key) or stream.seen.get(key)
        change = minute_change(reference, row)
        info = dict(source=row.source, change=change)
        if reference is not None:
            info.update(first_source=reference.source, first_at=reference.available_at)
            if reference.bar and row.bar:
                names = ("open", "high", "low", "close", "volume", "turnover")
                info["changed_fields"] = [name for name in names
                                          if getattr(reference.bar, name) != getattr(row.bar, name)]
        else:
            first[key] = row
        record["rows"].append((row.symbol, row.start, row.available_at, row.payload()))
        record["audit"].append(info)
    return record


def restore_observations(folder, engine, end):
    """历史回放没有逐批的账户状态，只有已发布且与重算相符的观察可以保留。"""
    path = folder / "decisions" / end.strftime("%H%M.json")
    published = {}
    if path.exists():
        report = json.loads(path.read_text(encoding="utf-8"))
        if report["end"] == end.isoformat() and report["config_hash"] == engine.config.config_hash():
            published = {r["symbol"]: r for r in report["results"]}
    for symbol, gate in engine.gates.items():
        gate.candidate = None
        watch = gate.observation
        row = published.get(symbol, {})
        if watch and (row.get("entry_stage") not in ("armed", "watching")
                      or row.get("watch_end") != watch.end.isoformat()
                      or row.get("watch_close") != watch.close
                      or row.get("watch_support") != watch.support):
            gate.observation = None


def restore_feed(folder, signals, book):
    for path in sorted((folder / "feed").glob("*.json")):
        item = json.loads(path.read_text(encoding="utf-8"))
        rows = [unpack(r) for r in item["rows"]]
        if "audit" in item:
            rows = [replace(row, source=info["source"])
                    for row, info in zip(rows, item["audit"], strict=True)]
        for end, _, _ in signals.advance(rows, datetime.fromisoformat(item["at"])):
            if signals.engine.config.two_stage:
                restore_observations(folder, signals.engine, end)
    for symbol, index in book.cooldown.items():
        if symbol in signals.engine.gates:
            signals.engine.gates[symbol].signals.last_signal = index


def protection_rows(stream, rows):
    """同次取出的冲突分钟不参与保护触发，重传只检查一次。独立报价仍可触发保护。"""
    first = {}
    conflicts = set()
    for row in rows:
        key = row.symbol, row.start
        if key in stream.seen:
            continue
        reference = first.setdefault(key, row)
        if minute_change(reference, row) == "revision":
            conflicts.add(key)
    return [row for key, row in first.items() if key not in conflicts]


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
    if book.deferred:
        router.release_deferred(now_utc())
        book.save()
    if (folder / "STOP").exists():
        book.cancel_entries(now_utc(), "operator_stop")
    snapshots = {}
    for symbol in sorted(book.occupied):
        try:
            stamp, price = quotes.latest(symbol)
        except QuoteError as exc:
            if str(exc) == "provider_error":
                raise BrokerReadError("quote", "provider_error") from None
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
        record = feed_record(signals.engine.stream, rows, sampled,
                             getattr(client, "push_candlestick_mode", "unknown"))
        atomic_json(folder / "feed" / sampled.strftime("%H%M%S%f.json"), json.loads(encode(record)))
    # 成交前或保护价生效前的盘中高低点不可触发事后退出。
    for row in protection_rows(signals.engine.stream, rows):
        p = book.positions.get(row.symbol)
        if (p and row.bar and row.start >= p.opened and row.bar.end <= sampled < row.bar.end + MINUTE
                and (not p.first_at or row.start >= p.first_at)):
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
    # 同一批只用决策后新收到的报价。平仓先于开仓，未获确认不做本地成交。
    for order in sorted(list(book.working.values()), key=lambda o: o.opening):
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
    if isinstance(exc, BrokerReadError) and reason == "provider_error":
        return True
    return reason in ("network", "dns", "rate_limit", "service_unavailable")


def connect_session(args, folder, signals, meta):
    """每次重建长桥连接后，先恢复订阅并从落盘标记复核成交，再允许进入交易循环。"""
    session = signals.session
    while True:
        client = None
        try:
            client = paper_client(args.env)
            quotes = subscribe(client, signals)
            book = BrokerBook(signals.engine.config, folder, session)
            if not book.path.exists():
                raise ValueError("重连时缺少原账本")
            reconcile_book(client, book, session, apply=True, closed=False)
            router = Router(client, book, session)
            router.refresh()
            meta.update(push_candlestick_mode=client.push_candlestick_mode,
                        excluded_external=len(set(signals.pool.symbols) & router.forbidden))
            return router, quotes
        except Exception as exc:
            if client is not None:
                client.close()
            retry_subscription = isinstance(exc, QuoteError) and str(exc) == "provider_error"
            if (not transient(exc) and not retry_subscription) or now_utc() >= session.close:
                raise
            status(folder, "subscription_retry", trading_enabled=False, **failure_details(exc), **meta)
            time.sleep(10)


def run(args, folder, sessions):
    config = load_config(DEFAULT_CONFIG)
    session = sessions[args.day]
    status(folder, "warming", trading_enabled=False, min_rr=config.min_rr, allow_short=config.allow_short,
           dual_index_pause=config.dual_index_pause,
           ranking=config.spread.ranking if config.spread else None, risk=config.risk.model_dump(),
           spy_trend_filter=config.spy_trend_filter, open=session.open.isoformat(),
           close=session.close.isoformat())
    signals = build(config, sessions, folder, args.actions, managed=retained(folder, session.date))
    client = paper_client(args.env)
    try:
        status(folder, "reconciling", trading_enabled=False)
        book = open_book(client, config, folder, sessions, signals, args.actions,
                         apply=args.authorize_asm_paper)
        restore_feed(folder, signals, book)
        router = Router(client, book, session)
        coverage = signals.coverage()
        status(folder, "checking", trading_enabled=False, monitor=len(signals.monitor),
               min_higher=min(c[240] for c in coverage.values()),
               min_rr=config.min_rr, spy_trend_filter=config.spy_trend_filter)
        cash = startup_check(client, session, router.refresh)
        meta = dict(push_candlestick_mode=client.push_candlestick_mode,
                    dual_index_pause=config.dual_index_pause,
                    two_stage=config.two_stage.model_dump() if config.two_stage else None,
                    spread=config.spread.model_dump() if config.spread else None,
                    min_rr=config.min_rr, spy_trend_filter=config.spy_trend_filter, allow_short=config.allow_short,
                    selected=len(signals.pool.symbols), monitor=len(signals.monitor),
                    carried_from=book.carried_from, restored_positions=len(book.positions),
                    reference=book.reference,
                    excluded_external=len(set(signals.pool.symbols) & router.forbidden),
                    min_higher=min(c[240] for c in coverage.values()),
                    usd_positive=cash > 0, covers_budget=cash >= config.risk.initial_cash_usd,
                    open=session.open.isoformat(), close=session.close.isoformat(),
                    action_coverage="unverified" if args.actions else "no_action_file")
        if not args.authorize_asm_paper:
            status(folder, "subscribing", trading_enabled=False, **meta)
            try:
                subscribe(client, signals)
            except QuoteError as exc:
                raise StartupError("subscription", str(exc)) from None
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
        client = None
        router, quotes = connect_session(args, folder, signals, meta)
        client, book = router.client, router.book
        while now_utc() < session.open:
            status(folder, "subscribed", trading_enabled=False, **meta)
            time.sleep(min(15, max(0, (session.open - now_utc()).total_seconds())))
        next_status = 0
        client.trading_enabled = session.trading_at(now_utc())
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
                client.trading_enabled = False
                book.cancel_entries(now_utc(), "connection_interrupted")
                book.save()
                status(folder, "reconnecting", trading_enabled=False, **failure_details(exc), **meta)
                client.close()
                client = None
                time.sleep(5)
                router, quotes = connect_session(args, folder, signals, meta)
                client, book = router.client, router.book
                client.trading_enabled = session.trading_at(now_utc())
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
        book.save()
        reconcile_book(client, book, session, apply=True, closed=False)
        status(folder, "closed", trading_enabled=False, positions=len(book.positions),
               push_candlestick_mode=client.push_candlestick_mode,
               conflicting_minutes=len(signals.engine.stream.conflicts),
               working=len(book.working),
               submitted=sum(bool(r.get("external")) for r in book.remote.values()))
    finally:
        if client is not None:
            client.trading_enabled = False
            client.close()


def start(args):
    folder = DIRECTORY / str(args.day)
    sessions = calendar(args.day, now_utc())
    with single_runner(DIRECTORY):
        try:
            run(args, folder, sessions)
        except Exception as exc:
            status(folder, "failed", trading_enabled=False, **failure_details(exc))
            raise SystemExit(2) from None


def main(argv=None):
    from .cli import session_options

    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    session_options(parser)
    start(parser.parse_args(argv))


if __name__ == "__main__":
    main()
