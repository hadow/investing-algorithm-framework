"""盘前股票池和同一收盘时点的离线扫描。无账户、资金分配或委托。"""

from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from itertools import takewhile
from math import isfinite

from ...market_data import buckets, xnys_sessions
from ..config import STRATEGY_VERSION
from .enhanced import Enhanced, _diagnostic
from ..data.events import CloseEvent, MarketStream
from .intraday_rank import Ranking, rank_candidates, reorder
from .market_filter import index_symbols
from ..market import History, _symbol, read_history
from .universe import freeze, read_daily, read_membership


def pool_report(config, pool, held, pending):
    return dict(
        strategy_version=STRATEGY_VERSION, config_hash=config.config_hash(),
        trading_writes_enabled=False, date=pool.day.isoformat(), cutoff=pool.cutoff.isoformat(),
        selected=[asdict(item) for item in pool.selected],
        excluded=[asdict(item) for item in pool.excluded], warnings=list(pool.warnings),
        monitor=pool.monitor(config, held, pending),
        held=sorted(held), pending=sorted(pending),
    )


def account_order(report, blocked):
    """在已冻结因子上剔除本批卖出等不可交易标的后重排名，不读取后续行情。"""
    symbols = report["candidates"]
    if not report.get("intraday") or not blocked.intersection(symbols):
        return symbols
    factors = report["intraday"]
    order = reorder([s for s in factors["base"] if s not in blocked], factors["values"],
                    factors.get("mode", "combined"))
    return order + [s for s in symbols if s in blocked]


def scan_batch(config, pool, end, rows, *, held=(), pending=(), paper_at=None, engine=None,
               session=None):
    """冻结候选和拒绝证据。监控范围大于允许开仓的名单。"""
    report = pool_report(config, pool, held, pending)
    results = []
    missing = []
    eligible = set(pool.symbols)
    for symbol in report["monitor"]:
        selected = symbol in eligible
        row = rows.get(symbol)
        if row is None or row["end"] != end or row["available_at"] > (paper_at or end):
            missing.append(symbol)
            results.append(dict(symbol=symbol, selected=selected, candidate=False,
                                rejected=["not_visible_at_close"]))
            continue
        item = {key: row[key] for key in (
            "symbol", "available_at", "windows_ready", "higher_count", "htf_end",
            "signal_long", "score_long", "score_short", "rr_long", "rvol",
            "repeated_while_held", "candidate", "rejected", "plan",
        )}
        if "dual_index" in row and "dual_index" not in report:
            report["dual_index"] = _diagnostic(row["dual_index"])
        if row.get("entry_mode") == "spread":
            if "entry_spread" in row:
                item["entry_spread"] = row["entry_spread"]
            item.update({key: row[key] for key in (
                "entry_mode", "spread", "entry_above", "exit_below", "spread_exit",
                "rr_threshold", "htf_supertrend", "htf_supertrend_bullish",
                "close", "stop_long", "target_long", "trend_long", "momentum_long",
                "structure_long", "participation", "rr_score_long",
            )})
        elif "entry_stage" in row:
            item.update({key: row[key] for key in (
                "entry_mode", "entry_stage", "min_score", "watch_bars", "watch_age", "watch_end",
                "watch_support", "watch_close", "htf_supertrend", "htf_supertrend_bullish", "rsi",
                "previous_long", "cross_long", "acceleration_long", "trend_long",
                "momentum_long", "structure_long", "participation", "rr_score_long",
                "close", "low", "open", "stop_long", "target_long", "rr_threshold",
            )})
        side = row.get("entry_side", "long")
        if "entry_side" in row:
            item.update({k: row[k] for k in ("entry_side", "rr_short", "stop_short", "target_short",
                                              "spread_below_entry", "short_entry_below", "short_exit",
                                              "short_exit_above", "signal_short")})
        # 仅在同批次、已预热且无持仓或未完成订单的普通股中排名。
        if row["candidate"] and (not selected or not row["windows_ready"]
                                 or symbol in held or symbol in pending
                                 or not all(isfinite(row[k]) for k in (f"score_{side}", f"rr_{side}", "rvol"))):
            raise ValueError("候选与冻结的股票池或账户快照不一致")
        item["selected"] = selected
        results.append(_diagnostic(item))
    simple = config.two_stage is not None and config.two_stage.mode == "simple"
    ranked = rank_candidates(results, prefer_supertrend=simple, by_spread=config.spread is not None)
    if config.combined and engine is not None:
        if not hasattr(engine, "intraday"):
            engine.intraday = Ranking(config.spread.ranking)
        visible = {s: row for s, row in rows.items()
                   if row["end"] == end and row["available_at"] <= (paper_at or end)}
        rerank = engine.intraday.prepare(session, end, visible, {}, 1, cutoff=paper_at or end,
                                         closed=engine.stream.closed)
        if ranked:
            ranked = rerank(ranked)
            batch = engine.intraday.batches.pop()
            report["intraday"] = dict(base=batch["raw"], values=batch["factors"])
            if config.spread.ranking == "quality":
                report["intraday"]["mode"] = "quality"
            base_rank = {s: i for i, s in enumerate(batch["raw"], 1)}
            for candidate in ranked:
                candidate["base_rank"] = base_rank[candidate["symbol"]]
    for rank, candidate in enumerate(ranked, 1):
        candidate["rank"] = rank
    report.update(end=end.isoformat(), results=results,
                  candidates=[item["symbol"] for item in ranked],
                  delayed=missing, late_arrivals={})
    return report


@dataclass
class Waiting:
    report: dict
    missing: set
    deadline: datetime


def replay(config, history, membership, first, last, *, daily=None, scan=True,
           held=(), pending=(), wait_seconds=0, tick_size=0.01, simulation=None,
           through=None, stepwise=False, observer=None):
    """依次发布盘前快照或 15 分钟批次。预热期间也按可见时间推进所有输入标的。"""
    if type(wait_seconds) is not int or wait_seconds < 0:
        raise ValueError("等待秒数须为非负整数")
    if first > last or first not in history.sessions or last not in history.sessions:
        raise ValueError("扫描起止日期须为顺序正确的 XNYS 交易日")
    if config.variant != "enhanced":
        raise ValueError("股票池与多股扫描要求 enhanced 配置")
    held, pending = frozenset(held), frozenset(pending)
    sessions = sorted(history.sessions.values(), key=lambda s: s.date)
    freezes, ends = {}, set()
    for i, session in enumerate(sessions):
        if not first <= session.date <= last:
            continue
        if not i:
            raise ValueError("缺少前一交易日日历")
        previous = sessions[max(0, i - config.universe.lookback_days):i]
        freezes[previous[-1].close] = session.date, previous
        if scan:
            for _, end, _ in buckets(session, 15):
                ends.add(end)
    wait = timedelta(seconds=wait_seconds)
    ticks = set(freezes) | ends | {t + wait for t in ends}
    limit = max(ticks) if through is None else min(through, max(ticks))
    inputs = history.observations
    if simulation:
        # 开盘代理以分钟起点为准。盘中截断不能把已经可见的开盘价抹掉。
        inputs = simulation.prepare(inputs, sessions, first, last, ticks)
    inputs = takewhile(lambda r: r.available_at <= limit, inputs)
    ticks = {t for t in ticks if t <= limit}
    engine = Enhanced(config, history, tick_size=tick_size) if scan else None
    stream = engine.stream if scan else MarketStream(config, history.sessions)
    pool = None
    queue = deque()
    waiting = {}
    batches = stream.steps if stepwise else stream.batches
    for batch in batches(inputs, ticks=ticks):
        now = stream.now
        if scan:
            if simulation:
                simulation.before(now, batch)
                held = frozenset(simulation.book.positions)
                pending = frozenset(simulation.book.working)
            rows = engine.evaluate_batch(batch, held=held, pending=pending,
                                         eligible=pool.symbols if pool else ())
            # 超时仅影响何时发布。迟到数据可供下一批预热，不能补发旧信号或改变排序。
            for event in batch:
                if not isinstance(event, CloseEvent) or event.minutes != 15:
                    continue
                item = waiting.get(event.raw.end)
                if item and now <= item.deadline and event.raw.symbol in item.missing:
                    item.missing.remove(event.raw.symbol)
                    item.report["late_arrivals"][event.raw.symbol] = now.isoformat()
            if now in ends:
                report = scan_batch(config, pool, now, rows, held=held, pending=pending,
                                    engine=engine, session=history.sessions[pool.day])
                if simulation:
                    simulation.capture(now, report, rows)
                report["action_coverage"] = "no_action_file" if history.actions is None else "unverified"
                waiting[now] = Waiting(report, set(report["delayed"]), now + wait)
                queue.append(now)
            while queue:
                item = waiting[queue[0]]
                if item.missing and now < item.deadline:
                    break
                end = queue.popleft()
                del waiting[end]
                item.report.update(published_at=now.isoformat(), timed_out=sorted(item.missing))
                if simulation:
                    simulation.release(now, end, item.report, engine)
                yield item.report
            if simulation:
                # 在同一 UTC 时间先结算收盘和信号，再单独消费下一分钟开盘。
                # 截在分钟边界时，恢复前不读下一分钟的任何字段。
                opening = simulation.has_opening(now)
                if observer:
                    observer(now, "close", engine, pool, waiting)
                if not opening or now < limit or simulation.observed_prices:
                    simulation.after(now)
                    if observer and opening:
                        observer(now, "open", engine, pool, waiting)

        # 若收盘同时也是下一交易日的截止时点，先完成当天的最后一个信号批次。
        if now in freezes:
            day, previous = freezes[now]
            pool = freeze(config, day, previous, membership, stream, daily)
            if not scan:
                yield pool_report(config, pool, held, pending)


def load_inputs(config, args, *, allow_empty=False):
    if not args.trade_date:
        raise ValueError("请用 --trade-date 指定首个交易日")
    scan = args.command != "universe"
    if (scan or not args.daily) and not args.bars and not allow_empty:
        raise ValueError("scan、backtest 及未提供日线的 universe 需要 --bars 分钟缓存")
    if bool(args.bars) != bool(args.timestamp):
        raise ValueError("--bars 与 --timestamp 必须同时提供")
    if not scan and (args.wait_seconds is not None or args.tick_size is not None):
        raise ValueError("等待时间和最小报价单位只适用于扫描")
    first, last = args.trade_date, args.end or args.trade_date
    if first > last or (args.start and args.start > first):
        raise ValueError("预热起日、首个交易日及结束日期顺序无效")
    members = read_membership(args.membership, args.symbols)
    held = {_symbol(s) for s in args.held_symbols or ()}
    pending = {_symbol(s) for s in args.pending_symbols or ()}
    names = members.symbols | held | pending | set(index_symbols(config))
    if args.bars or allow_empty:
        history = read_history(args.bars or (), timestamp=args.timestamp or "start", symbols=names,
                               start=args.start, end=last, actions=args.actions, empty_start=first)
    else:
        history = History({}, (), [], {}, None)
    # 即使缓存从交易当天才开始，也要保留此前交易所应有的日历，不能把缺日跳过去。
    start = min([first - timedelta(days=60), *history.sessions])
    history.sessions = xnys_sessions(start, last)
    daily = None
    if args.daily:
        prior = {d: session for d, session in history.sessions.items() if d < last}
        daily = read_daily(args.daily, prior, names)
    return history, members, first, last, daily, held, pending


def run(config, args):
    history, members, first, last, daily, held, pending = load_inputs(config, args)
    scan = args.command != "universe"
    if args.command == "backtest":
        from ..engine.backtest import run as run_backtest

        return (run_backtest(config, history, members, first, last, daily, args),)
    return replay(config, history, members, first, last, daily=daily, scan=scan,
                  held=held, pending=pending, wait_seconds=args.wait_seconds or 0,
                  tick_size=0.01 if args.tick_size is None else args.tick_size)
