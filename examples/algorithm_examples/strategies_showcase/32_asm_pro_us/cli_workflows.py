"""命令行工作流。连接的生命周期、回放输出及本地账本由对应入口管理。"""

from datetime import datetime, timezone
import json
from time import sleep

from ..market_data import NY
from .config import STRATEGY_VERSION
from .market import _utc


def run_portfolio(config, args):
    from .strategy.scan import run

    if args.output and (args.output.suffix.lower() != ".json" or args.output.exists()):
        raise ValueError("回测输出必须为新的 .json 文件")
    for record in run(config, args):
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


def run_quotes(config, args):
    from .data.fetch import DEFAULT_CACHE, fetch
    from .data.quotes import QuoteError, Quotes, now_utc, security
    from .data.watch import build_task

    if config.variant != "enhanced":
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
            if args.iterations is not None and args.iterations < 1:
                raise ValueError("watch 只观察单个交易日，--iterations 须为正数")
            task = build_task(config, args, quotes, sink=emit)
            for step in range(args.iterations or 1):
                if step:
                    sleep(60)
                task.run(None)
                if not quotes or now_utc() >= task.session.close:
                    break
        else:
            for record in fetch(config, args, quotes, now_utc()):
                emit(record)
    finally:
        if quotes:
            try:
                quotes.close()
            except QuoteError as exc:
                emit({"close_error": str(exc)})


def run_local(config, args):
    from .engine.backtest import simulation_options
    from .engine.paper import DEFAULT_DB, locked_account, synchronize
    from .engine.replay import compare, encode
    from .strategy.scan import load_inputs

    live = args.source == "longbridge"
    paper = args.command == "paper-local"
    now = datetime.now(timezone.utc)
    through = _utc(args.at, "--at") if args.at else None
    if paper and not live and (args.env or args.iterations is not None):
        raise ValueError("授权和轮数仅供显式选择长桥的影子运行")
    if not paper and args.output and (args.output.suffix != ".json" or args.output.exists()):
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
    from .data.quotes import QuoteError, Quotes, now_utc
    from .engine.shadow import shadow_step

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
