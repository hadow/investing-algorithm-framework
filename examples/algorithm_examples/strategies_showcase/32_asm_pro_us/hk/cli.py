"""港股单日入口。默认离线，只有 run 的港股专用授权能开启模拟交易。"""

import argparse
from dataclasses import asdict
from datetime import date, datetime
import json
from pathlib import Path
import time

from ...market_data import HK
from ..data.events import trading_windows
from ..market import MINUTE
from .market import DEFAULT_CONFIG, DIRECTORY, calendar, load


def describe(config, session):
    def local(stamp):
        return stamp.astimezone(HK).strftime("%H:%M")

    return dict(market="HK", calendar=config.calendar, currency=config.currency,
                day=str(session.date), config=config.config_hash(), trading_enabled=False,
                segments=[[local(a), local(b)] for a, b in session.segments()],
                trend_ends=[local(end) for _, end, _ in trading_windows(session, 240)],
                benchmark=config.universe.benchmark, symbols=config.universe.symbols,
                initial_cash_hkd=config.risk.capital, fee_bps=config.fee_bps)


def lot_warnings(config, selected, lots, equity, cash):
    """昨收只用于盘前提示，正式候选仍按本批信号和送单时盘口复核。"""
    cap = min(equity, config.risk.capital) * config.risk.max_position_weight
    warnings = {}
    for row in selected:
        quantity = lots[row.symbol]
        value = row.previous_close * quantity
        if value > cap or value + config.order_fee("buy", row.previous_close, quantity) > cash:
            warnings[row.symbol] = dict(lot=quantity, notional_hkd=round(value, 2))
    return warnings


def run_session(router, signals, folder):
    from ..broker.paper import cycle, status
    from ..data.quotes import Quotes, now_utc

    client, book, session = router.client, router.book, router.session
    quotes = Quotes(live=True, client=client)
    heartbeat = 0
    while (now := now_utc()) < session.close:
        regular = session.trading_at(now)
        client.trading_enabled = regular
        if (folder / "STOP").exists() and not book.occupied:
            break
        if regular:
            router.expire_orders(now)
            cycle(router, signals, quotes, folder)
        elif session.break_start and session.break_start <= now < session.break_start + MINUTE:
            # 消化午间最后一批已闭合线，不在休市时发出委托。
            cycle(router, signals, quotes, folder)
        if time.monotonic() >= heartbeat:
            phase = "running" if regular else "waiting" if now < session.open else "lunch"
            status(folder, phase, trading_enabled=regular, currency="HKD",
                   positions=len(book.positions), working=len(book.working))
            heartbeat = time.monotonic() + 15
        time.sleep(1 if regular or now >= session.open else 3)
    client.trading_enabled = False
    book.cancel_entries(now_utc(), "session_end", "expired")
    book.save()
    for order in list(book.working.values()):
        if order.id in book.remote:
            router.reconcile(order, recovery=True)
    book.save()
    status(folder, "closed", trading_enabled=False, currency="HKD",
           positions=len(book.positions), working=len(book.working))


def online(args, config, sessions, folder):
    from investing_algorithm_framework.infrastructure.longbridge.runner import single_runner
    from ..broker.paper import restore_feed, status
    from ..data.quotes import now_utc
    from .data import HKClient, prepare, verify_data
    from .orders import open_account

    session = sessions[args.day]
    if args.day != now_utc().astimezone(HK).date() or now_utc() >= session.close:
        raise ValueError("港股操作只允许当前香港交易日收盘前执行")
    running = args.command == "run"
    with single_runner(DIRECTORY):
        client = HKClient(args.env)
        try:
            result = describe(config, session)
            if args.command == "prepare":
                signals = prepare(client, config, sessions, folder)
            else:
                data = verify_data(client, config, sessions, folder)
                router, signals, cash = open_account(client, config, sessions, data, folder, apply=running)
                restore_feed(folder, signals, router.book)
                result.update(hkd_positive=cash > 0, positions=len(router.book.positions),
                              working=len(router.book.working), blocked=sorted(router.forbidden),
                              lot_warnings=lot_warnings(config, signals.pool.selected, data["lots"],
                                                       router.book.equity, min(cash, router.book.available)))
                if not signals.pool.symbols and not router.book.occupied:
                    raise ValueError("港股没有符合选股条件的标的或待管理持仓")
                client.subscribe(signals.monitor, session)
                if running:
                    router.book.save()
            result.update(selected=signals.pool.symbols, coverage=signals.coverage(),
                          screening=[asdict(r) for r in (*signals.pool.selected, *signals.pool.excluded)])
            if args.command == "prepare":
                from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

                atomic_json(folder / "screening.json", result)
            if running:
                if now_utc() >= session.close:
                    raise ValueError("港股预热完成时已收盘")
                run_session(router, signals, folder)
                return json.loads((folder / "health.json").read_text(encoding="utf-8"))
            return result
        except Exception as exc:
            if running:
                client.trading_enabled = False
                status(folder, "failed", trading_enabled=False, kind=type(exc).__name__)
            raise
        finally:
            client.trading_enabled = False
            client.close()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="cli.py hk", description=__doc__, allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("doctor", "prepare", "verify", "run", "status", "history", "backtest", "isolation",
                    "study-data", "study"):
        p = sub.add_parser(command, allow_abbrev=False)
        if command in ("history", "backtest", "study-data", "study"):
            p.add_argument("--start", required=True, type=date.fromisoformat)
            p.add_argument("--end", required=True, type=date.fromisoformat)
        else:
            p.add_argument("--day", type=date.fromisoformat, default=datetime.now(HK).date())
        if command != "status":
            default = (DEFAULT_CONFIG.with_name("hk_100.json")
                       if command in ("study-data", "study") else DEFAULT_CONFIG)
            p.add_argument("--config", type=Path, default=default)
        if command in ("study-data", "study"):
            p.add_argument("--allow-missing-warmup", action="store_true",
                           help="仅研究允许排除首段预热在长桥额度耗尽后仍补数失败的普通股")
        if command in ("prepare", "verify", "run", "history", "isolation", "study-data"):
            p.add_argument("--env", type=Path, required=True, help="显式指定港股模拟账户授权文件")
        if command == "run":
            p.add_argument("--authorize-asm-hk-paper", action="store_true", required=True)
            p.add_argument("--capital-hkd", type=float, required=True, help="须与港股配置金额一致")
    args = parser.parse_args(argv)
    try:
        if args.command in ("study-data", "study"):
            from .study_data import workflow

            return workflow(args, load(args.config))
        if args.command in ("history", "backtest"):
            from .history import workflow

            return workflow(args, load(args.config))
        folder = DIRECTORY / str(args.day)
        if args.command == "status":
            result = json.loads((folder / "health.json").read_text(encoding="utf-8"))
        else:
            config = load(args.config)
            if args.command == "run" and args.capital_hkd != config.risk.capital:
                parser.error("港币授权金额与配置不符")
            sessions = calendar(args.day)
            if args.command == "isolation":
                from .isolation import run

                return run(args, config, sessions[args.day])
            result = (describe(config, sessions[args.day]) if args.command == "doctor"
                      else online(args, config, sessions, folder))
    except FileNotFoundError:
        parser.error("缺少港股配置、快照或本地运行记录")
    except ValueError as exc:
        parser.error(str(exc) if type(exc) is ValueError else "港股配置或账户核对失败")
    except Exception as exc:
        from ..data.quotes import QuoteError

        if isinstance(exc, QuoteError):
            parser.error(f"港股行情请求失败，已关闭写入。{exc}")
        parser.error(f"港股操作失败，已关闭写入。错误类型 {type(exc).__name__}")
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return result
