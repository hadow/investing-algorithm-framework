"""长桥模拟账户只读预检和隔离的历史预热缓存。"""

import argparse
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
from math import isfinite
import time
from threading import Lock

from pydantic import ValidationError

from investing_algorithm_framework import LongbridgeClient
from investing_algorithm_framework.infrastructure.longbridge import sdk
from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ...market_data import buckets
from . import signals as broker_signals
from .history import MISSING_HISTORY, cache_rows
from .progress import PrepareProgress
from ..config import load_config
from ..strategy.market_filter import index_symbols
from ..market import MINUTE, NY, _observation, xnys_sessions
from ..paths import DEFAULT_CONFIG, DEFAULT_MEMBERSHIP, DIRECTORY, ROOT
from ..data.quotes import QuoteError, Quotes, category, client_options, now_utc, require_cache
from ..strategy.universe import Daily, rank_pool, read_membership


class PaperClient(LongbridgeClient):
    """保留框架订阅与重连缓存，额外保存已确认分钟的真实到达时间。"""

    def __init__(self, env):
        super().__init__(**client_options(env), paper=True, trading_enabled=False,
                         on_open_url=require_cache, yahoo_warmup=False)
        self.received = []
        self.receive_lock = Lock()
        self.recovered = set()
        self.cache_versions = {}

    def _on_candlestick(self, symbol, event):
        if event.is_confirmed and event.period == sdk().Period.Min_1:
            with self.receive_lock:
                now = now_utc()
                item = event.candlestick
                start = item.timestamp.astimezone(timezone.utc)
                if start + MINUTE <= now:
                    self.received.append(_observation(
                        item, symbol, start, now, False, source="confirmed_push",
                    ))
        super()._on_candlestick(symbol, event)

    def drain(self):
        with self.receive_lock:
            rows, self.received = self.received, []
            return rows, now_utc()


def paper_client(env):
    # 只在专用入口创建模拟账户连接，所有检查期间保持写开关关闭。
    return PaperClient(env)


class StartupError(QuoteError):
    """启动检查只带出固定阶段和脱敏后的错误类别。"""

    def __init__(self, stage, reason):
        self.stage = stage
        super().__init__(reason)


class BrokerReadError(StartupError):
    """明确区分读取失败与提交结果未知，不重试交易写入。"""


def read_broker(operation, stage):
    """仅限无写入的券商读取。未分类的 SDK 中断也只作有界重试。"""
    for attempt in range(3):
        try:
            return operation()
        except Exception as exc:
            reason = category(exc)
            temporary = reason in ("network", "dns", "rate_limit", "service_unavailable")
            if reason == "provider_error" and type(exc).__name__ == "OpenApiException":
                temporary = True
            if not temporary or attempt == 2:
                if isinstance(exc, (ValueError, AssertionError)):
                    raise
                raise BrokerReadError(stage, reason) from None
            time.sleep(2 ** attempt)


def startup_check(client, session, read_account):
    # 仅在写开关关闭时复用只读请求的有界重试，绝不包裹订单方法或盘中对账。
    if client.paper is not True or client.trading_enabled is not False:
        raise ValueError("启动检查仅允许只读模拟账户")
    quotes = Quotes(live=True, client=client)
    try:
        result = quotes._call(read_account, pace=False)
    except QuoteError as exc:
        raise StartupError("account", str(exc)) from None
    try:
        quotes.check(session)
    except QuoteError as exc:
        raise StartupError("calendar", str(exc)) from None
    return result


def account_state(client):
    if client.paper is not True:
        raise ValueError("仅允许长桥模拟环境")
    trade = client.trade
    cash = sum(float(info.available_cash) for balance in trade.account_balance()
               for info in balance.cash_infos if info.currency == "USD")
    if not isfinite(cash):
        raise ValueError("模拟账户现金无效")
    positions = {}
    for channel in trade.stock_positions().channels:
        for item in channel.positions:
            if item.quantity:
                positions[item.symbol] = positions.get(item.symbol, 0) + float(item.quantity)
    status = sdk().OrderStatus
    terminal = (status.Filled, status.Rejected, status.Expired,
                status.Canceled, status.PartialWithdrawal)
    working = {str(item.order_id): item.symbol for item in trade.today_orders()
               if item.status not in terminal}
    return cash, positions, working


class RecoveryError(ValueError):
    """只允许固定诊断信息，不包含账户或原始 SDK 错误。"""


class SessionDateError(ValueError):
    """只包含已解析的日期和本地日历信息，可直接向操作者显示。"""


def calendar(day, now):
    # 跨日保留的 PowerShell 变量可能已经过期，禁止把旧日期授权自动改绑到今天。
    today = now.astimezone(NY).date()
    if day != today:
        raise SessionDateError(
            f"传入 --day {day}，当前美东日期为 {today}。请核对交易日并重新设置 $day"
        )
    sessions = xnys_sessions(day - timedelta(days=185), day)
    if day not in sessions:
        raise SessionDateError(f"美东 {day} 为 XNYS 休市日")
    if now >= sessions[day].close:
        close = sessions[day].close.astimezone(NY)
        raise SessionDateError(f"美东 {day} 已于 {close:%H:%M} 收盘")
    return sessions


def missing_history(exc, symbol, period, first, last, required, failures, progress):
    """仅隔离可识别的单股缺数，不吞掉供应商故障或关键标的错误。"""
    if str(exc) not in MISSING_HISTORY:
        raise exc
    detail = f"{symbol} {period} {first} 至 {last} | {exc}"
    if symbol in required:
        progress.show(f"必需标的缺少历史行情，停止准备 | {detail}")
        raise exc
    failures[symbol] = dict(period=period, first=str(first), last=str(last), error=str(exc))
    progress.skipped = True
    progress.show(f"跳过缺数标的 | {detail}")


def warm_pool(quotes, config, folder, ranked, managed, ranges, expected, failures, progress):
    """先处理入选股和必需标的，只为实际出现的缺额按冻结名次补取历史。"""
    required = set(managed) | set(index_symbols(config))
    limit = config.universe.max_symbols
    pool = ranked.take(limit)
    initial = set(pool.symbols)
    checked = set()
    failed = set()
    spec = dict(ranges=[[str(a), str(b)] for a, b in ranges])
    hourly_gaps = {}
    bad = missing = 0
    while True:
        monitor = pool.monitor(config, managed, ())
        pending = [s for s in monitor if s not in checked]
        if not pending:
            break
        if failed:
            progress.show(f"按原排名递补 {len(pending)} 只 | {', '.join(pending)}")
        ready = []
        for symbol in progress.track("历史预热", pending):
            for start, end in ranges:
                try:
                    cache_rows(quotes, folder, symbol, "Min_15", start, end, progress=progress)
                except QuoteError as exc:
                    missing_history(exc, symbol, "Min_15", start, end, required, failures, progress)
                    failed.add(symbol)
                    break
            else:
                ready.append(symbol)
                if len(ready) % 5 == 0 or len(ready) == len(pending):
                    print(json.dumps(dict(warmed_files_for=len(checked) + len(ready),
                                          total=len(monitor))), flush=True)
        for symbol in progress.track("校验与分钟补缺", ready):
            try:
                valid, invalid = broker_signals.load_bars(
                    symbol, spec, folder, expected, quotes, hourly_gaps=hourly_gaps, progress=progress,
                )
                if not valid:
                    raise QuoteError("empty_history")
            except QuoteError as exc:
                missing_history(exc, symbol, "Min_15", ranges[0][0], ranges[-1][1],
                                required, failures, progress)
                failed.add(symbol)
                hourly_gaps.pop(symbol, None)
                continue
            checked.add(symbol)
            bad += invalid
            missing += len(expected) - len(valid)
        pool = ranked.take(limit, failed)
        if not pool.selected:
            raise broker_signals.SelectionError("所有候选均缺少预热行情，未写入盘前快照")
    replacements = [s for s in pool.symbols if s not in initial]
    spec.update(missing_hourly=hourly_gaps, history_failures=failures, replacements=replacements,
                daily_qualified=len(ranked.selected), qualified=len(ranked.selected) - len(failed))
    return pool, spec, bad, missing


def prepare(quotes, config, sessions, membership, folder, *, progress=None):
    from types import SimpleNamespace
    from .recovery import retained

    progress = progress or PrepareProgress(quiet=True)
    day = max(sessions)
    account = folder / "asm-account.json"
    if account.is_file():
        binding = json.loads(account.read_text(encoding="utf-8"))["binding"]
        if binding["config"] != config.config_hash():
            raise RecoveryError("当日已有不同配置的模拟账本，禁止覆盖盘前快照")
    prior = sorted(sessions)[:-1]
    days = prior[-config.universe.lookback_days:]
    cutoff = sessions[days[-1]].close
    members = read_membership(membership)
    managed = retained(folder, day)
    failures = {}
    daily = {}
    names = [s for s, member in members.visible(day, cutoff).items()
             if member.security_type == "common_stock" and s.endswith(".US")
             and s not in (config.universe.benchmark, config.universe.comparison)]
    progress.show(f"交易日 {day} | 普通股 {len(names)} 只 | 日线 {days[0]} 至 {days[-1]} | "
                  f"最多选取 {config.universe.max_symbols} 只 | "
                  f"净 RR ≥ {config.min_rr} | SPY 多头过滤{'开启' if config.spy_trend_filter else '关闭'}")
    if config.universe.ranking == "quality":
        progress.show("盘前质量排名 | 20 日平均成交额、近 5 日持续放量、10 日价格趋势稳定性等权")
    if config.dual_index_pause:
        progress.show("双指数过滤 | SPY 和 QQQ 上一根 15 分钟线同步走弱时暂停新增多仓")
    if config.spread:
        if config.spread.entry_momentum == "rsi65" and not config.allow_short:
            progress.show("入场动量 | RSI 65 封顶，持仓退出沿用原始评分")
        progress.show(f"多空分差 | 入场 > {config.spread.entry_above:g} | "
                      f"退出 < {config.spread.exit_below:g} | 4 小时 Supertrend 仅排序")
        if config.spread.ranking == "quality":
            progress.show("资金优先级 | 分差和净 RR 的同批百分位等权，并列沿用综合排名")
        elif config.combined:
            progress.show("综合排名 | 原排名、日内价格位置、趋势持续性等权")
        if limits := config.overnight_limits:
            progress.show(f"收盘前 15 分钟停止新增多仓 | 隔夜目标单股 ≤ {limits.single:.1%}，"
                          f"组合 ≤ {limits.portfolio:.1%}")
            if limits.trail == "hourly":
                progress.show("隔夜盈利多仓 | 首次止盈后使用已闭合小时低点保护，保留原止损及保本")
            elif limits.trail == "runner":
                progress.show("波段尾仓 | 新多仓按 1R、2R 分批止盈，两批成交后按完整小时低点保护余仓")
    if config.risk.max_portfolio_risk is not None:
        progress.show(f"动态持仓 | 组合计划风险 ≤ {config.risk.max_portfolio_risk:.2%} | "
                      f"单笔 ≤ {config.risk.risk_per_trade:.2%} | 按可用现金逐笔分配")
    if config.two_stage:
        mode = ("简化入场 | 4 小时 Supertrend 仅排序" if config.two_stage.mode == "simple"
                else "回踩入场 | 4 小时 Supertrend 看多")
        progress.show(f"{mode} | 15 分钟 RSI > 50 | "
                      f"评分 ≥ {config.two_stage.min_score:g} | 观察 {config.two_stage.watch_bars} 根")
    for symbol in progress.track("日线采集", sorted(names)):
        try:
            rows = cache_rows(quotes, folder, symbol, "Day", days[0], days[-1], progress=progress)
        except QuoteError as exc:
            missing_history(exc, symbol, "Day", days[0], days[-1], managed, failures, progress)
            continue
        for stamp, _, _, _, close, volume, turnover in rows:
            d = datetime.fromtimestamp(stamp, NY).date()
            if d in days:
                if (not isfinite(close) or close <= 0 or not isfinite(volume) or volume < 0
                        or (turnover is not None and (not isfinite(turnover) or turnover < 0))):
                    raise ValueError("日线数据无效")
                daily.setdefault((symbol, d), []).append(
                    Daily(close, volume, turnover, sessions[d].close)
                )
    ranked = rank_pool(config, day, [sessions[d] for d in days], members,
                       SimpleNamespace(now=cutoff), daily)
    pool = ranked.take(config.universe.max_symbols)
    if not pool.symbols or any(r.reason == "daily_conflict" for r in pool.excluded):
        raise ValueError("普通股日线冲突或无合格标的")
    # 上市不足 20 个交易日等缺口由 freeze 逐股排除，不用较早日线补足。
    incomplete = [r.symbol for r in pool.excluded if r.reason == "incomplete_daily_window"]
    qualified = len(ranked.selected)
    if config.universe.ranking == "quality":
        progress.show(f"合格 {qualified} 只 | 入选末位质量分 {pool.selected[-1].quality_score:.4f} | "
                      f"前五 {', '.join(pool.symbols[:5])}")
    print(json.dumps(dict(ordinary=len(names), selected=len(pool.symbols),
                          ranking=config.universe.ranking, qualified=qualified,
                          limit=config.universe.max_symbols, incomplete=incomplete,
                          cutoff=cutoff.isoformat())), flush=True)
    # 老仓即使离开母池也要预热保护与退出指标，不占用新选股名额。
    monitor = pool.monitor(config, managed, ())
    warm = prior[-110:]
    ranges = [(warm[i], warm[i:i + 30][-1]) for i in range(0, len(warm), 30)]
    progress.show(f"选股完成 | 入选 {len(pool.symbols)} 只，排除 {len(pool.excluded)} 只 | "
                  f"含持仓、待核对委托及基准 {', '.join(index_symbols(config))} 共预热 {len(monitor)} 只，"
                  f"每只 {len(warm)} 个交易日、{len(ranges)} 个分片")
    expected = {start for d in warm for start, _, _ in buckets(sessions[d], 15)}
    pool, history, bad, missing = warm_pool(
        quotes, config, folder, ranked, managed, ranges, expected, failures, progress)
    manifest = dict(day=str(day), symbols=list(pool.symbols), benchmark=config.universe.benchmark,
                    dual_index_pause=config.dual_index_pause, indices=list(index_symbols(config)),
                    min_rr=config.min_rr, spy_trend_filter=config.spy_trend_filter,
                    two_stage=config.two_stage.model_dump() if config.two_stage else None,
                    spread=config.spread.model_dump() if config.spread else None,
                    risk=config.risk.model_dump(),
                    ordinary=len(names), limit=config.universe.max_symbols, retained=managed,
                    universe=config.universe.model_dump(), **history,
                    selected=[asdict(r) for r in pool.selected],
                    excluded=[asdict(r) for r in pool.excluded],
                    cutoff=cutoff.isoformat(), config=config.config_hash(),
                    warnings=list(pool.warnings))
    if failures:
        manifest["warnings"].append("symbol_history_unavailable")
        progress.show(f"缺数跳过 {len(failures)} 只 | 递补 {len(history['replacements'])} 只 | "
                      f"最终入选 {len(pool.selected)} 只")
    fallback = sorted(getattr(quotes, "yahoo_sources", ()))
    manifest["yfinance_history"] = fallback
    if fallback:
        manifest["warnings"].append("yfinance_history_price_basis_unverified")
    snapshot = folder / "selection.json"
    if account.is_file() and snapshot.is_file():
        existing = json.loads(snapshot.read_text(encoding="utf-8"))
        if existing["config"] != manifest["config"] or existing["symbols"] != manifest["symbols"]:
            raise RecoveryError("当日已有模拟账本，禁止更换已冻结的标的")
    atomic_json(snapshot, manifest)
    hourly_missing = sum(map(len, history["missing_hourly"].values()))
    yahoo_count = len({symbol for symbol, _ in fallback})
    print(json.dumps(dict(invalid_or_missing=bad, restored=bad - missing, unresolved=missing,
                          final_selected=len(pool.selected), history_failures=failures,
                          replacements=history["replacements"],
                          missing_hourly=hourly_missing, yfinance_symbols=yahoo_count)), flush=True)
    progress.show(f"已写入 selection.json | 15分钟线修复 {bad - missing} 根，仍缺 {missing} 根 | "
                  f"小时线缺口 {hourly_missing} 根 | 涉及 yfinance {yahoo_count} 只（含缓存）")


def run(args):
    now = now_utc()
    day = now.astimezone(NY).date()
    config = load_config(DEFAULT_CONFIG)
    sessions = calendar(day, now)
    if args.command == "prepare":
        # 盘前预热只使用行情连接，不创建模拟账户客户端。
        progress = PrepareProgress(quiet=args.quiet)
        progress.show(f"正在核对 {day} 美东交易日历及长桥行情连接")
        quotes = Quotes(env=args.env)
        try:
            quotes.check(sessions[day])
            prepare(quotes, config, sessions, args.membership, DIRECTORY / str(day), progress=progress)
        except Exception:
            # 只输出阶段与标的上下文，异常原文仍由统一入口脱敏。
            progress.show(f"准备失败 | {progress.stage} {progress.item}".rstrip(" |"))
            raise
        finally:
            quotes.close()
        progress.show("盘前准备完成")
        return

    client = paper_client(args.env)
    try:
        cash, positions, working = startup_check(client, sessions[day], lambda: account_state(client))
        print(json.dumps(dict(day=str(day), paper=True, trading_enabled=False,
                              push_candlestick_mode=client.push_candlestick_mode,
                              usd_positive=cash > 0, covers_budget=cash >= config.risk.initial_cash_usd,
                              positions=len(positions), working=len(working))), flush=True)
        print(json.dumps(dict(calendar="matched", open=sessions[day].open.isoformat(),
                              close=sessions[day].close.isoformat())), flush=True)
    finally:
        client.close()


def failure_details(exc):
    """区分本地配置、盘前快照和外部服务异常，禁止回显输入值或 SDK 原文。"""
    details = {"kind": type(exc).__name__}
    if isinstance(exc, ValidationError) and exc.title == "Config":
        errors = exc.errors(include_input=False, include_context=False, include_url=False)
        issues = []
        for item in errors:
            # 未知键也可能包含敏感内容，不能直接输出。
            field = "" if item["type"] == "extra_forbidden" else ".".join(map(str, item["loc"]))
            issues.append({"field": field or "config", "message": item["msg"]})
        details.update(error="invalid_config", issues=issues, hint="请运行 Invoke-AsmPro doctor")
    elif isinstance(exc, RecoveryError):
        details.update(error="recovery_blocked", message=str(exc))
    elif isinstance(exc, SessionDateError):
        details.update(error="invalid_session_date", message=str(exc))
    elif isinstance(exc, broker_signals.SelectionError):
        details.update(error="invalid_selection", message=str(exc),
                       hint="请核对当天账本及配置，再运行 Invoke-AsmPro broker prepare")
    elif isinstance(exc, StartupError):
        details.update(error=str(exc), stage=exc.stage, hint="请用 Invoke-AsmPro broker check 复测连接")
    else:
        details["error"] = str(exc) if isinstance(exc, QuoteError) else category(exc)
    return details


def execute(args):
    try:
        run(args)
    except Exception as exc:
        print(json.dumps(dict(trading_enabled=False, **failure_details(exc)), ensure_ascii=False))
        raise SystemExit(2) from None


def main(argv=None):
    from .cli import data_options

    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("command", choices=("check", "prepare"))
    data_options(parser)
    execute(parser.parse_args(argv))


if __name__ == "__main__":
    main()
