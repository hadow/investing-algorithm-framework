"""阶段 08 的输入隔离、预热和可复用的逐时点因子。"""

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import date, timedelta
import csv
from hashlib import sha256
from itertools import chain

from ....market_data import NY, buckets, read_actions, read_bar_frame, xnys_sessions
from ...data.actions import ActionEvent
from ...engine.backtest import OpeningQuotes
from ...strategy.enhanced import Switches, components, relative_volume
from ...data.events import CloseEvent, MarketStream, _aggregate
from ...market import Bar, History, MINUTE, _symbol, _utc, read_history
from ...strategy.original import IndicatorState, Original
from ...strategy.universe import Membership, freeze, read_daily, read_membership


SPY, QQQ = "SPY.US", "QQQ.US"
PERIODS = ((15, 240), (15, 60), (60, 240))


def digest(path):
    value = sha256()
    files = sorted(path.glob("*.parquet")) if path.is_dir() else [path]
    for file in files:
        if path.is_dir():
            value.update(file.name.encode())
        with file.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                value.update(block)
    return value.hexdigest()


def rolling_members(path, types, symbols):
    """仅使用明确标为 rolling 的逐日列表，固定母池只提供类型，保留偏差警告。"""
    catalog = read_membership(types)
    stocks = {m.symbol: m for m in catalog.fixed
              if m.security_type == "common_stock" and m.symbol in symbols}
    snapshots = defaultdict(list)
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for item in csv.DictReader(stream):
            if item["universe"] != "rolling":
                continue
            day = date.fromisoformat(item["Date"])
            symbol = _symbol(item["symbol"])
            rows = snapshots[day]
            if symbol in stocks:
                rows.append(stocks[symbol])
    return Membership({d: tuple(rows) for d, rows in snapshots.items()})


def hourly_seed(path, names, start, boundary, actions):
    """只读取分钟样本之前的完整正盘小时段，绝不分拆为低周期输入。"""
    if not path:
        return {}, {}
    sessions = xnys_sessions(start, boundary - timedelta(days=1))
    grid = {t: (end, short) for s in sessions.values() for t, end, short in buckets(s, 60)}
    hours = {}
    for item in read_bar_frame(path).itertuples(index=False):
        name = _symbol(item.symbol)
        if name not in names:
            continue
        stamp = _utc(item.datetime, "Datetime")
        if not start <= stamp.astimezone(NY).date() < boundary:
            continue
        if stamp not in grid or getattr(item, "adjustment", "raw") != "raw":
            raise ValueError("预热小时线须为 XNYS 正盘未复权起点标签")
        end, short = grid[stamp]
        visible = _utc(getattr(item, "available_at", end), "available_at")
        if visible > sessions[stamp.astimezone(NY).date()].close:
            # 延迟的预热历史不能在原收盘时刻被当成已知。
            continue
        bar = Bar(name, stamp, end, *map(float, (item.open, item.high, item.low, item.close,
                                                item.volume)), short, available_at=visible)
        if hours.setdefault((name, stamp), bar) != bar:
            raise ValueError("预热小时线冲突")
    history = {60: defaultdict(dict), 240: defaultdict(dict)}
    for (name, _), bar in hours.items():
        history[60][name][bar.end] = bar
    for session in sessions.values():
        for begin, end, short in buckets(session, 240):
            for name in names:
                parts = [hours.get((name, t)) for t, _, _ in buckets(session, 60)
                         if begin <= t < end]
                if all(parts):
                    history[240][name][end] = _aggregate(parts, begin, end, short)
    adjustments = defaultdict(list)
    for day, group in sorted(actions.items()):
        if day in sessions:
            for name, action in group.items():
                if name in names:
                    adjustments[name].append(ActionEvent(sessions[day].open, action))
    return history, adjustments


@dataclass
class Inputs:
    history: History
    seeds: dict
    adjustments: dict
    pools: dict
    windows: dict
    warnings: list


def load_inputs(args, config):
    members = None
    names = {SPY, QQQ}
    warnings = ["exploratory_not_unseen", "idealized_open_proxy", "action_coverage_unverified"]
    if args.membership:
        if not args.stocks or not args.daily:
            raise ValueError("组合需要 --stocks 和 --daily")
        if args.types:
            members = rolling_members(args.membership, args.types, set(args.symbols or ()))
            warnings.append("rolling_subset_fixed_parent_survivorship_bias")
        else:
            members = read_membership(args.membership)
        if members.fixed or not members.snapshots:
            raise ValueError("组合研究必须提供逐日名单")
        names.update(members.symbols - {SPY, QQQ})
    start, last = args.start, args.end
    history = read_history([args.bars], timestamp=args.timestamp, symbols=names,
                           start=start, end=last, actions=args.actions)
    if args.stocks and names - {SPY, QQQ}:
        stocks = read_history([args.stocks], timestamp=args.timestamp, symbols=names - {SPY, QQQ},
                              start=start, end=last)
        history.observations = [r for r in history.observations if r.symbol in (SPY, QQQ)]
        history.observations.extend(stocks.observations)
        history.observations.sort(key=lambda r: (r.available_at, r.symbol, r.start))
        history.quality.update(stocks.quality)
    calendar = history.sessions
    windows = {"train": (args.trade_date, args.train_end), "validation": (args.validation, last)}
    if not (start < args.trade_date <= args.train_end < args.validation <= last
            and all(d in calendar for d in chain.from_iterable(windows.values()))
            and any(args.train_end < d < args.validation for d in calendar)):
        raise ValueError("需要有序预热、训练、隔离交易日和时间验证区间")
    if not any(r.symbol == SPY and r.bar is not None for r in history.observations):
        raise ValueError("缺少 SPY 分钟行情，无法核对原版")
    if not args.actions:
        warnings.append("no_action_file")
    actions = read_actions(args.actions) if args.actions else {}
    if args.hourly and (not args.hourly_start or args.hourly_start >= start):
        raise ValueError("--hourly 需要更早的 --hourly-start")
    seeds, adjustments = hourly_seed(args.hourly, names, args.hourly_start, start, actions)
    if seeds:
        warnings.append("hourly_raw_and_close_availability_assumed")
    if members:
        daily = read_daily(args.daily, {d: s for d, s in calendar.items() if d < last}, names)
        previous = []
        pools = {}
        clock = MarketStream(config, calendar)
        for day, session in calendar.items():
            if any(a <= day <= b for a, b in windows.values()):
                clock.advance(previous[-1].close)
                pools[day] = freeze(config, day, previous, members, clock, daily)
            previous.append(session)
    else:
        pools = {}
    return Inputs(history, seeds, adjustments, pools, windows, warnings)


@dataclass
class Tape:
    rows: dict
    minutes: dict
    prices: dict
    actions: dict
    reference: dict
    quality: dict


def build_tape(data, config, periods):
    """在同一个可见时间时钟计算两种高周期引用。缓存不含账户、信号冷却或交易选择。"""
    history = data.history
    signal, trend = periods
    stream = MarketStream(config, history.sessions, history.actions, periods=periods, previous_htf=True)
    names = [k.symbol for k in history.keys]
    if data.seeds:
        for name in names:
            stream.closed[name][trend].update(data.seeds[trend][name])
            stream.effective[name].extend(data.adjustments.get(name, ()))
        # 首个分钟交易日开盘也可引用之前的趋势，缺失时保留日历空位。
        first = min(history.sessions)
        start = min((b.start.date() for group in data.seeds[60].values() for b in group.values()),
                    default=first)
        if start < first:
            earlier = xnys_sessions(start, first - timedelta(days=1))
            stream.higher_ends[:0] = [t for s in earlier.values() for _, t, _ in buckets(s, trend)]
    states = {(n, mode): IndicatorState(config, n) for n in names for mode in (False, True)}
    oracle = Original(config, SPY) if periods == PERIODS[0] else None
    rows, minutes, prices, actions, reference = {}, {}, {}, {}, {}
    quotes = OpeningQuotes(history.observations)
    for session in history.sessions.values():
        for start, _, _ in buckets(session, 1):
            prices[start] = quotes.at(start)
    for batch in stream.batches(history.observations):
        at = stream.now
        for event in batch:
            if isinstance(event, CloseEvent):
                if event.minutes == 1 and event.raw.end == at:
                    minutes.setdefault(at, []).append(event)
                if event.minutes != signal:
                    continue
                name = event.raw.symbol
            elif isinstance(event, ActionEvent):
                actions.setdefault(at, []).append(event)
                name = event.action.symbol
            else:
                name = event.symbol
            for previous in (False, True):
                observed = event
                if (not previous and isinstance(event, CloseEvent)
                        and event.decision is not None):
                    observed = replace(event, decision=stream._decision(event.raw, previous_htf=False))
                if oracle and name == SPY and not previous:
                    check = oracle.on_event(stream, observed)
                    if check:
                        reference[at] = {k: check[k] for k in (
                            "score_long", "score_short", "signal_long", "signal_short",
                            "htf_end", "same_bar_exit", "exit_long",
                        )}
                state = states[name, previous]
                row = state.prepare(stream, observed)
                if row is None:
                    continue
                bar = observed.decision.signal
                row.update(relative_volume(stream, bar))
                changed = row.copy()
                components(changed, bar, state.structure, config, Switches())
                # 仅保存已确认的近端阻力，不在回放交易时回查最终结构。
                row.update(slot_participation=changed["participation"],
                           simple_long=changed["momentum_long"], simple_short=changed["momentum_short"],
                           resistance_long=changed["target_long"], resistance_short=changed["target_short"])
                rows.setdefault(at, {})[name, previous] = row
    quality = {}
    expected = sum((s.close - s.open) // MINUTE for s in history.sessions.values())
    for name in names:
        stats = history.quality.get(name, Counter()) + stream.quality[name]
        available = len(stream.closed[name][1])
        quality[name] = dict(stats, expected_minutes=expected, minutes=available,
                             missing_minutes=expected - available,
                             signals=len(stream.closed[name][signal]),
                             seed_trends=len(data.seeds[trend][name]) if data.seeds else 0)
    return Tape(rows, minutes, prices, actions, reference, quality)
