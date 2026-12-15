"""ASM Pro 离线研究、行情补齐及只读监控。默认不连接券商。"""

import argparse
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import date, datetime
import json
from pathlib import Path
from shutil import copyfileobj
import sys
from tempfile import TemporaryFile

if not __package__:
    script = Path(__file__).resolve()
    sys.path.insert(0, str(script.parents[4]))
    __package__ = f"examples.algorithm_examples.strategies_showcase.{script.parent.name}"

from ..market_data import DAY, NY, buckets
from .config import STRATEGY_VERSION, load_config
from .doctor import DEFAULT_CONFIG
from .enhanced import Switches, explain
from .events import CloseEvent, MarketStream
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


def run_quotes(config, args):
    from time import sleep

    from .fetch import DEFAULT_CACHE, fetch
    from .quotes import QuoteError, Quotes, now_utc, security
    from .watch import build_task

    if config.variant != "enhanced" or args.wait_seconds is not None:
        raise ValueError("行情入口使用 enhanced 配置和默认同刻扫描")
    if bool(args.bars) != bool(args.timestamp):
        raise ValueError("--bars 与 --timestamp 必须同时提供")
    if args.env and args.source != "longbridge":
        raise ValueError("--env 仅用于显式选择的长桥只读行情")
    args.cache = args.cache or DEFAULT_CACHE
    args.held_symbols = {security(s) for s in args.held_symbols or ()}
    args.pending_symbols = {security(s) for s in args.pending_symbols or ()}
    live = args.command == "watch"
    quotes = Quotes(live=live, env=args.env) if args.source == "longbridge" else None

    def emit(record):
        print(json.dumps(dict(strategy_version=STRATEGY_VERSION, config_hash=config.config_hash(),
                              trading_writes_enabled=False, source=args.source or "offline") | record,
                         ensure_ascii=False, allow_nan=False, sort_keys=True), flush=True)

    try:
        if live:
            if args.end or (args.iterations is not None and args.iterations < 1):
                raise ValueError("watch 只观察单个交易日，--iterations 须为正数")
            task = build_task(config, args, quotes, sink=emit)
            for step in range(args.iterations or 1):
                if step:
                    sleep(60)
                task.run(None)
                if not quotes or now_utc() >= task.session.close:
                    break
        else:
            if any((args.at, args.actions, args.trade_date)) or any(
                x is not None for x in (args.iterations, args.tick_size)
            ):
                raise ValueError("fetch 不接受观察时点、公司行动、轮数或报价参数")
            for record in fetch(config, args, quotes, now_utc()):
                emit(record)
    finally:
        if quotes:
            try:
                quotes.close()
            except QuoteError as exc:
                emit({"close_error": str(exc)})


def run_local(config, args):
    from datetime import timezone
    from time import sleep

    from .backtest import simulation_options
    from .paper import DEFAULT_DB, locked_account, synchronize
    from .replay import compare, encode
    from .scan import load_inputs

    live = args.source == "longbridge"
    paper = args.command == "paper-local"
    now = datetime.now(timezone.utc)
    through = _utc(args.at, "--at") if args.at else None
    if any((args.symbol, args.disable, args.held, args.pending_entry, args.cache)):
        raise ValueError("回放与本地模拟只使用明确指定的 --bars 快照")
    if not paper and (args.db or args.account is not None or live):
        raise ValueError("replay 仅离线核对，不能指定账本或联网")
    if not live and (args.env or args.iterations is not None):
        raise ValueError("授权和轮数仅供显式选择长桥的影子运行")
    if paper and args.output:
        raise ValueError("paper-local 使用 --db 持久化，无需 --output")
    if args.output and (args.output.suffix != ".json" or args.output.exists()):
        raise ValueError("回放输出须为新的 .json 文件")
    if live:
        today = now.astimezone(NY).date()
        if args.at or (args.end and args.end != today) or (
            args.iterations is not None and args.iterations < 1
        ):
            raise ValueError("影子运行只能推进至当前时刻，轮数须为正整数")
        args.trade_date = args.trade_date or today
        args.end = today
    history, members, first, last, daily, _, _ = load_inputs(config, args, allow_empty=live)
    if first not in history.sessions or last not in history.sessions:
        raise ValueError("起止日必须为 XNYS 交易日")
    if not live and (through or history.sessions[last].close) > now:
        raise ValueError("不能回放未来行情，盘中离线快照请显式给出 --at")
    if through and not first <= through.astimezone(NY).date() <= last:
        raise ValueError("--at 不在回放区间内")
    options = simulation_options(config, args)
    if not paper:
        result = compare(config, history, members, first, last, daily=daily,
                         through=through, **options)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open("x", encoding="utf-8") as stream:
                stream.write(encode(result) + "\n")
        print(encode({k: result[k] for k in (
            "mode", "matched", "first_difference", "event_count", "digest", "batch_digest",
            "counts", "final", "warnings", "trading_writes_enabled",
        )}))
        if not result["matched"]:
            raise SystemExit(1)
        return
    path = args.db or DEFAULT_DB
    account = "local" if args.account is None else args.account
    if not live:
        with locked_account(path) as db:
            result = synchronize(db, account, config, history, members, first, last, daily=daily,
                                 through=through, minimum_fee=args.minimum_fee, **options)
        print(encode(result))
        return
    from .quotes import QuoteError, Quotes, now_utc
    from .shadow import shadow_step

    quotes = Quotes(live=True, env=args.env)
    try:
        for index in range(args.iterations or 1):
            if index:
                sleep(60)
            with locked_account(path) as db:
                result = shadow_step(db, account, config, history, members, first, last,
                                     daily, quotes, minimum_fee=args.minimum_fee, **options)
            print(encode(result), flush=True)
            if now_utc() >= history.sessions[last].close:
                break
            if quotes.blocked in ("network", "dns", "rate_limit"):
                quotes.close()
                quotes = Quotes(live=True, env=args.env)
    except QuoteError as exc:
        raise ValueError(str(exc)) from None
    finally:
        try:
            quotes.close()
        except QuoteError as exc:
            print(encode({"close_error": str(exc), "trading_writes_enabled": False}))


def main(argv=None):
    import sqlite3

    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "research":
        from .research import main as research

        return research(argv[1:])
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("command", choices=["data-audit", "signal-dump", "explain",
                                            "universe", "scan", "backtest", "fetch", "watch", "research",
                                            "replay", "paper-local"])
    parser.add_argument("--db", type=Path, help="本地模拟 SQLite 文件")
    parser.add_argument("--account", help="本地模拟账本标识，默认 local")
    parser.add_argument("--source", choices=("offline", "longbridge"), help="行情源，默认离线")
    parser.add_argument("--cache", type=Path, help="未复权 XNYS 正盘起点分钟分片目录")
    parser.add_argument("--env", type=Path, help="只读行情 OAuth 客户端配置")
    parser.add_argument("--iterations", type=int, help="盘中观察轮数，默认一次")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--output", type=Path, help="signal-dump 输出 CSV，backtest 和 replay 输出 JSON")
    parser.add_argument("--delay-minutes", type=int, choices=(0, 1))
    parser.add_argument("--slippage-bps", type=float, help="单边不利滑点，默认 0")
    parser.add_argument("--participation", type=float, help="最大成交量参与率，默认不限制")
    parser.add_argument("--lot", type=int, help="交易单位，默认 1 股")
    parser.add_argument("--minimum-fee", type=float, help="每笔订单最低佣金（美元）")
    parser.add_argument("--timeout-minutes", type=int, help="入场单超时分钟数，默认当日有效")
    parser.add_argument("--tick-size", type=float, help="最小报价单位，默认 0.01")
    parser.add_argument("--bars", type=Path, nargs="+")
    parser.add_argument("--timestamp", choices=["start", "end"])
    parser.add_argument("--membership", type=Path, help="按交易日生效的普通股完整名单")
    parser.add_argument("--daily", type=Path, help="未复权日线文件或单股 Parquet 缓存目录")
    parser.add_argument("--trade-date", type=date.fromisoformat, help="首个盘前选股日期")
    parser.add_argument("--held-symbols", nargs="+", help="离线持仓标的快照")
    parser.add_argument("--pending-symbols", nargs="+", help="离线未完成订单标的快照")
    parser.add_argument("--wait-seconds", type=int, help="缺行情时最长等候秒数，默认 0")
    parser.add_argument("--start", type=date.fromisoformat)
    parser.add_argument("--end", type=date.fromisoformat)
    parser.add_argument("--symbols", nargs="+")
    parser.add_argument("--symbol", help="explain 的单一标的")
    parser.add_argument("--at", help="带时区的解释或离线观察时点")
    parser.add_argument("--disable", nargs="+", choices=tuple(Switches.model_fields))
    parser.add_argument("--held", action="store_true", help="本次决策时已有持仓")
    parser.add_argument("--pending-entry", action="store_true", help="本次决策时有未结入场单")
    parser.add_argument("--actions", type=Path)
    args = parser.parse_args(argv)
    if args.command == "research":
        parser.error("请使用 research --help 查看独立研究参数，research 须放在首位")
    try:
        if args.command in ("replay", "paper-local"):
            return run_local(load_config(args.config or DEFAULT_CONFIG), args)
        if args.db or args.account is not None:
            parser.error("仅 paper-local 可以使用本地账本")
        dump = args.command == "signal-dump"
        diagnostic = args.command == "explain"
        if args.command != "backtest" and any(x is not None for x in (
            args.delay_minutes, args.slippage_bps, args.participation, args.lot,
            args.minimum_fee, args.timeout_minutes,
        )):
            parser.error("撮合选项仅适用于 backtest")
        if not dump and args.command != "backtest" and args.output:
            parser.error("--output 仅适用于 signal-dump 和 backtest")
        if args.command in ("fetch", "watch"):
            if any((args.symbol, args.disable, args.held, args.pending_entry)):
                parser.error("行情命令不接受单股解释参数")
            return run_quotes(load_config(args.config or DEFAULT_CONFIG), args)
        if any(x is not None for x in (args.source, args.env, args.cache, args.iterations)):
            parser.error("行情源、授权、缓存目录和轮数仅用于 fetch 或 watch")
        if not diagnostic and any((args.at, args.symbol, args.disable, args.held, args.pending_entry)):
            parser.error("单标的时点、开关及持仓参数仅适用于 explain")
        if args.command in ("universe", "scan", "backtest"):
            from .scan import run

            if args.output and (args.output.suffix.lower() != ".json" or args.output.exists()):
                parser.error("回测输出必须为新的 .json 文件")
            for record in run(load_config(args.config or DEFAULT_CONFIG), args):
                encoded = json.dumps(record, sort_keys=True, ensure_ascii=False,
                                     allow_nan=False, default=datetime.isoformat)
                if args.output:
                    args.output.parent.mkdir(parents=True, exist_ok=True)
                    with args.output.open("x", encoding="utf-8") as output:
                        output.write(encoded + "\n")
                    print(json.dumps({"final": record["final"], "counts": record["counts"],
                                      "trading_writes_enabled": False}, allow_nan=False))
                else:
                    print(encoded)
            return
        if (any((args.membership, args.daily, args.trade_date, args.held_symbols, args.pending_symbols))
                or args.wait_seconds is not None):
            parser.error("股票池参数仅适用于 universe 和 scan")
        if not args.bars or not args.timestamp:
            parser.error("须指定 --bars 和 --timestamp")
        if not (dump or diagnostic) and args.tick_size is not None:
            parser.error("data-audit 不接受 --tick-size")
        tick = 0.01 if args.tick_size is None else args.tick_size
        default = DEFAULT_CONFIG.with_name("original.json") if dump else DEFAULT_CONFIG
        config = load_config(args.config or default)
        if dump and config.variant != "original":
            parser.error("signal-dump 只接受 original 配置")
        if diagnostic:
            if not args.at or not args.symbol or args.symbols or config.variant != "enhanced":
                parser.error("explain 要求 enhanced 配置、--symbol 和 --at，不能使用 --symbols")
            at = _utc(args.at, "--at")
            symbol = _symbol(args.symbol)
            args.symbols = [symbol, config.universe.benchmark]
            day = at.astimezone(NY).date()
            if (args.start and args.start > day) or (args.end and args.end < day):
                parser.error("--at 不在指定日期范围内")
            args.end = day
        history = read_history(
            args.bars, timestamp=args.timestamp, symbols=args.symbols,
            start=args.start, end=args.end, actions=args.actions, allow_missing_volume=dump,
        )
        if dump:
            from .original import signal_rows, write_dump

            rows = signal_rows(config, history, tick)
            if args.output is None:
                write_dump(rows, sys.stdout)
                return
            if args.output.suffix.lower() != ".csv":
                parser.error("--output 必须为新的 .csv 文件")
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
    except (ValueError, OSError, KeyError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print(json.dumps(report, sort_keys=True, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
