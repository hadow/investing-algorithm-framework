"""离线数据质量报告、原版信号导出和单标的时点解释。"""

from collections import Counter, defaultdict
from dataclasses import asdict
import json
from shutil import copyfileobj
import sys
from tempfile import TemporaryFile

from ..market_data import DAY, NY, buckets
from .config import STRATEGY_VERSION
from .strategy.enhanced import Switches, explain
from .strategy.market_filter import index_symbols
from .data.events import CloseEvent, MarketStream
from .market import MINUTE, _symbol, _utc, read_history


def audit(config, history):
    stream = MarketStream(config, history.sessions, history.actions)
    decisions = defaultdict(Counter)
    for event in stream.feed(history.observations):
        if isinstance(event, CloseEvent) and event.decision is not None:
            counts = decisions[event.raw.symbol]
            counts["on_time"] += 1
            counts["higher_available"] += int(event.decision.higher is not None)
            counts["windows_ready"] += int(event.decision.windows_ready)
    expected = {day: (session.close - session.open) // MINUTE
                for day, session in history.sessions.items()}
    planned_short = sum(short for session in history.sessions.values()
                        for _, _, short in buckets(session, 240))
    reports = {}
    for key in history.keys:
        symbol = key.symbol
        book = stream.closed[symbol]
        stats = history.quality[symbol] + stream.quality[symbol]
        days = Counter(b.start.astimezone(NY).date() for b in book[1].values())
        missing = {str(d): n - days[d] for d, n in expected.items() if n != days[d]}
        actions = [a for day in expected
                   if (a := (history.actions or {}).get(day, {}).get(symbol))]
        risks = ["action_coverage_unverified" if actions else "no_action_records"]
        if stats["assumed_raw"]:
            risks.append("raw_price_assumed")
        if stats["assumed_at_close"]:
            risks.append("availability_assumed_at_close")
        if any(a.cash_dividend and a.pay_date is None for a in actions):
            risks.append("unknown_dividend_pay_date")
        if stats["conflicts"]:
            risks.append("conflicting_history")
        reports[symbol] = {
            "cache_key": asdict(key),
            **{name: stats[name] for name in (
                "duplicates", "conflicts", "out_of_order", "outside_session",
                "off_grid", "invalid", "halted", "zero_volume", "delayed",
                "assumed_at_close", "assumed_raw",
            )},
            "expected_minutes": sum(expected.values()),
            "missing_minutes": sum(missing.values()),
            "incomplete_days": missing,
            "bars": {str(span): len(book[span]) for span in (1, 15, 240, DAY)},
            "scheduled_short_240m": planned_short,
            "short_240m": sum(b.shortened for b in book[240].values()),
            "decisions": {name: decisions[symbol][name] for name in (
                "on_time", "higher_available", "windows_ready",
            )},
            "actions": len(actions),
            "splits": sum(a.split_ratio != 1 for a in actions),
            "risks": risks,
        }
    return {
        "strategy_version": STRATEGY_VERSION, "variant": config.variant,
        "config_hash": config.config_hash(), "data_mode": config.data_mode,
        "trading_writes_enabled": False, "sessions": len(expected),
        "symbols": reports,
    }


def run(config, args):
    dump = args.command == "signal-dump"
    diagnostic = args.command == "explain"
    tick = 0.01 if args.tick_size is None else args.tick_size
    if dump and config.variant != "original":
        raise ValueError("signal-dump 只接受 original 配置")
    if diagnostic:
        if not args.at or not args.symbol or config.variant != "enhanced":
            raise ValueError("explain 要求 enhanced 配置、--symbol 和 --at")
        at = _utc(args.at, "--at")
        symbol = _symbol(args.symbol)
        args.symbols = [symbol, *index_symbols(config)]
        day = at.astimezone(NY).date()
        if (args.start and args.start > day) or (args.end and args.end < day):
            raise ValueError("--at 不在指定日期范围内")
        args.end = day
    history = read_history(
        args.bars, timestamp=args.timestamp, symbols=args.symbols,
        start=args.start, end=args.end, actions=args.actions, allow_missing_volume=dump,
    )
    if dump:
        from .strategy.original import signal_rows, write_dump

        rows = signal_rows(config, history, tick)
        if args.output is None:
            write_dump(rows, sys.stdout)
            return
        if args.output.suffix.lower() != ".csv":
            raise ValueError("--output 必须为新的 .csv 文件")
        # 所有行计算成功后才创建目标文件，拒绝覆盖已有结果。
        with TemporaryFile(mode="w+", encoding="utf-8", newline="") as buffered:
            count = write_dump(rows, buffered)
            buffered.seek(0)
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open("x", encoding="utf-8", newline="") as output:
                copyfileobj(buffered, output)
        print(json.dumps({"rows": count, "variant": config.variant,
                          "config_hash": config.config_hash(),
                          "trading_writes_enabled": False}))
        return
    if diagnostic:
        switches = Switches(**{name: False for name in args.disable or ()})
        report = explain(config, history, symbol, at, switches=switches, tick_size=tick,
                         held=args.held, pending=args.pending_entry)
    else:
        report = audit(config, history)
    print(json.dumps(report, sort_keys=True, ensure_ascii=False, allow_nan=False))
