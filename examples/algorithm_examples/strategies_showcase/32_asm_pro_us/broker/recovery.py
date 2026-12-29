"""长桥模拟盘只读对账与隔夜交接。只使用本策略已有的提交标记。"""

from copy import deepcopy
from datetime import date
from hashlib import sha256
import json
import os

from investing_algorithm_framework.infrastructure.longbridge.runner import single_runner

from ...market_data import read_actions
from ..data.actions import ActionEvent
from .data import RecoveryError, account_state, failure_details, paper_client, read_broker
from .orders import BrokerBook, Router
from ..config import load_config
from ..market import NY, xnys_sessions
from ..paths import DEFAULT_CONFIG, DIRECTORY
from ..data.quotes import now_utc, security


def latest(root):
    """不跨过缺失账本的提交记录，也不从未来的账本回滚。"""
    for folder in sorted(root.glob("????-??-??"), reverse=True):
        if (folder / "asm-account.json").exists():
            return date.fromisoformat(folder.name)
        if next(folder.glob("orders/*/longbridge_submissions/*.json"), None):
            raise RecoveryError("存在无账本的委托标记，请先核对原账本")
    return None


def retained(folder, day):
    """预热覆盖可能增加持股的未决买单。只有对账通过后才接管。"""
    source = latest(folder.parent)
    if not source:
        return ()
    if source > day:
        raise RecoveryError("禁止回退到旧交易日")
    path = folder.parent / str(source) / "asm-account.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    binding = data["binding"]
    if (binding["paper"] is not True or binding["strategy"] != "asm_pro_us_paper"
            or binding["day"] != str(source)):
        raise RecoveryError("来源账本与模拟策略不符")
    names = set(data["positions"])
    names.update(o["symbol"] for o in data["orders"] if o["status"] in ("working", "partial"))
    return sorted(security(s) for s in names)


def check_account(client, book, symbols=()):
    if client.paper is not True or client.trading_enabled is not False:
        raise RecoveryError("对账只允许关闭写入的模拟账户连接")
    cash, positions, working = read_broker(lambda: account_state(client), "recovery_account")
    owned = set(symbols) | book.occupied
    for s in owned:
        expected = book.positions[s].signed_shares if s in book.positions else 0
        if positions.get(s, 0) != expected:
            raise RecoveryError("模拟持仓数量不一致，禁止自动接管或按差额补单")
    known = {book.remote[o.id]["external"]: o.symbol for o in book.working.values()
             if o.id in book.remote and book.remote[o.id].get("external")}
    if any(s in owned and known.get(key) != s for key, s in working.items()):
        raise RecoveryError("自有标的存在未核对的模拟委托")
    return cash


def save_recovery(book, before):
    """保存可逐字节还原的原件。写入过程中断时仍可重复执行同一恢复。"""
    if book.path.read_bytes() != before:
        raise RecoveryError("对账期间原账本已变化")
    backup = book.path.parent / "recovery" / (sha256(before).hexdigest() + ".json")
    backup.parent.mkdir(exist_ok=True)
    if not backup.exists():
        with backup.open("xb") as out:
            out.write(before)
            out.flush()
            os.fsync(out.fileno())
    if backup.read_bytes() != before:
        raise RecoveryError("账本备份校验失败")
    book.save()
    return str(backup.relative_to(book.path.parent))


def reconcile_book(client, book, session, *, apply, closed, check=True):
    """在独立载入的账本中核对整批回报。任一明细冲突时不写入原件。"""
    if client.paper is not True or client.trading_enabled is not False:
        raise RecoveryError("回补期间禁止开启交易写入")
    if apply and not check:
        raise RecoveryError("持仓核对前禁止写入恢复结果")
    before = book.path.read_bytes() if book.path.exists() else None
    router = Router(client, book, session)
    changes = []
    symbols = book.occupied
    # 重启的行情尚未刷新。只读核对时不以旧市价触发撤单或追发退出。
    book.stale = set()
    try:
        for order in list(book.working.values()):
            filled, status = order.filled, order.status
            if order.id in book.remote:
                router.reconcile(order, recovery=True)
            elif router._marker(order).exists():
                raise RecoveryError("委托标记与账本不一致，禁止重发")
            elif closed:
                book.cancel(order, now_utc(), "session_end", "expired")
            if closed and order.symbol in book.working:
                raise RecoveryError("前日委托尚未终结，请核实后重试")
            if order.filled != filled or order.status != status:
                changes.append(dict(symbol=order.symbol, side=order.side,
                                    added=order.filled - filled, filled=order.filled,
                                    status=order.status, average=order.value / order.filled
                                    if order.filled else None))
    finally:
        book.stale = set(book.positions)
    if check:
        check_account(client, book, symbols)
    report = dict(day=str(session.date), paper=True, trading_enabled=False, changes=changes,
                  positions={s: p.signed_shares for s, p in book.positions.items()},
                  working=len(book.working), applied=False)
    if apply and before is not None and book.payload() != book._saved:
        report.update(backup=save_recovery(book, before), applied=True)
    return report


def historical_parameters(config, saved):
    """仅还原可跨日调整的两项参数。无快照的旧版使用当时发布的固定值。"""
    params = saved.get("strategy_parameters", {"risk_per_trade": .003, "exit_below": -4.0})
    if not isinstance(params, dict) or set(params) != {"risk_per_trade", "exit_below"}:
        raise RecoveryError("旧账本的单笔风险和退出分差记录不完整")
    values = config.model_dump()
    values["risk"]["risk_per_trade"] = params["risk_per_trade"]
    values["spread"]["exit_below"] = params["exit_below"]
    try:
        return type(config).model_validate(values)
    except ValueError:
        raise RecoveryError("无法核对旧账本的单笔风险和退出分差") from None


def historical_book(config, folder, session):
    """仅供旧账本核对与跨日交接。按原参数读取，禁止给旧订单改绑新配置。"""
    path = folder / "asm-account.json"
    if path.exists():
        saved = json.loads(path.read_text(encoding="utf-8"))
        binding = saved["binding"]
        if binding["config"] != config.config_hash():
            if config.risk.allocation or saved.get("allocation"):
                # 先还原原账本的分配规则，再组合历史排名、隔夜和风控参数。
                # 否则跨越多个版本时，旧排名会错误地继承今天的分配方案。
                values = config.model_dump()
                values["risk"]["allocation"] = saved.get("allocation")
                try:
                    config = type(config).model_validate(values)
                except ValueError:
                    raise RecoveryError("无法核对旧账本资金分配规则") from None
            profiles = [config]
            if config.overnight_limits:
                # 只为旧账本重建原绑定。切换周期不放松同日恢复或已生效止损。
                profiles.extend(config.with_trail(mode) for mode in ("signal", "hourly", "runner")
                                if mode != config.overnight_limits.trail)
            if config.spread:
                # 按明确的历史参数恢复，不放宽同日启动所需的完整哈希校验。
                for threshold, rr, pause in ((12.0, 1.3, False), (16.0, 1.5, True)):
                    profiles.append(config.model_copy(update={
                        "dual_index_pause": pause, "min_rr": rr,
                        "spread": config.spread.model_copy(update={
                            "entry_above": threshold, "ranking": "combined", "overnight_limits": None,
                        }),
                    }))
            if config.spread:
                # 还原参数后继续核对动量版本，支持同一交易日边界同时变更多项。
                prior = [historical_parameters(p, saved) for p in profiles]
                if "strategy_parameters" in saved:
                    profiles = prior
                else:
                    profiles.extend(p for p in prior if p not in profiles)
                other = "original" if config.spread.entry_momentum == "rsi65" else "rsi65"
                profiles += [p.model_copy(update={
                    "spread": p.spread.model_copy(update={"entry_momentum": other}),
                }) for p in profiles]
            variants = (c.model_copy(update={"allow_short": short})
                        for profile in profiles for pool in (profile, profile.legacy_universe())
                        for c in (pool, pool.fixed_baseline())
                        for short in (False, True))
            baseline = next((c for c in variants if binding["config"] == c.config_hash()), None)
            if not baseline:
                raise RecoveryError(f"{session.date} 旧账本的策略参数与已知配置不一致，"
                                    "请核对该日原始配置，勿改写账本绑定")
            config = baseline
    return BrokerBook(config, folder, session)


def recover(args):
    """不依赖当天盘前快照，收盘后仍允许按原交易日只读核对。"""
    with single_runner(DIRECTORY):
        try:
            day = args.day
            now = now_utc()
            if day > now.astimezone(NY).date() or latest(DIRECTORY) != day:
                raise RecoveryError("仅允许核对最新的已有 ASM 模拟账本")
            session = xnys_sessions(day, day).get(day)
            if not session:
                raise RecoveryError("原账本日期不是 XNYS 交易日")
            config = load_config(DEFAULT_CONFIG)
            book = historical_book(config, DIRECTORY / str(day), session)
            client = paper_client(args.env)
            try:
                result = reconcile_book(client, book, session, apply=args.apply, closed=now >= session.close)
            finally:
                client.close()
            print(json.dumps(result, ensure_ascii=False))
        except Exception as exc:
            print(json.dumps(dict(paper=True, trading_enabled=False, **failure_details(exc)),
                             ensure_ascii=False))
            raise SystemExit(2) from None


def rollover(previous, book, sessions, signals, actions):
    """以最近正盘收盘净值为次日风控基准。只传递账户状态，不复制旧日委托。"""
    if previous.working or previous.day >= book.day or book.path.exists():
        raise RecoveryError("旧委托尚未终结或目标账本已存在")
    if previous.positions and not book.config.allow_overnight:
        raise RecoveryError("当前配置不允许隔夜，禁止忽略旧持仓")
    stream = signals.engine.stream
    book.carried_from = str(previous.day)
    book.positions = deepcopy(previous.positions)
    book.cash, book.fees = previous.cash, previous.fees
    book.actions = deepcopy(previous.actions)
    book.realized, book.dividends = previous.realized, previous.dividends
    book.day = previous.day
    book.log.clear()
    for day, session in sorted(sessions.items()):
        if not previous.day < day <= signals.session.date:
            continue
        for symbol, p in book.positions.items():
            bar = stream.closed[symbol][15].get(sessions[book.day].close)
            if not bar or bar.available_at > session.open:
                raise RecoveryError("缺少隔夜持仓上一交易日收盘价，不能重置风险基准")
            p.mark = bar.close
        events = [ActionEvent(session.open, a) for s, a in actions.get(day, {}).items()
                  if s in book.positions]
        book.session(session, events)
    # 当日首次有效报价之前不得按昨收开新仓。已触发的保护退出保留，止盈单重新等触价。
    book.stale = set(book.positions)
    for symbol, p in book.positions.items():
        reason = previous.deferred.get(symbol, [None])[0]
        if not reason:
            last = next((o for o in reversed(previous.orders.values())
                         if o.entry_id == p.entry_id and not o.opening), None)
            if last and last.status == "expired":
                reason = last.reason
        # 前日未完成的尾盘减仓不能在次日被升级成全平。
        if reason and reason not in ("tp1", "tp2", "overnight_reduce"):
            book.deferred[symbol] = [reason, None]
    # 两个交易日各自预热 110 日，绝对下标不能沿用，按已闭合信号根数换算。
    for order in previous.orders.values():
        s = order.symbol
        if not order.opening or s not in signals.engine.gates:
            continue
        ends = stream.closed[s][15]
        elapsed = sum(t > order.signal_at for t in ends)
        if elapsed < 6:
            book.cooldown[s] = signals.engine.gates[s].index - elapsed
    book.record(signals.session.open, "carry", source=book.carried_from,
                positions={s: p.signed_shares for s, p in book.positions.items()}, reference=book.reference)


def open_book(client, config, folder, sessions, signals, actions, *, apply):
    """同日恢复或从最新旧账本交接。核验模式只操作内存副本。"""
    session = signals.session
    source = latest(folder.parent)
    book = BrokerBook(config, folder, session)
    if source == session.date:
        reconcile_book(client, book, session, apply=apply, closed=False)
    elif source:
        if source >= session.date or source not in sessions:
            raise RecoveryError("旧账本日期超出可核对范围")
        prev_folder = folder.parent / str(source)
        prior = historical_book(config, prev_folder, sessions[source])
        before = prior.path.read_bytes()
        symbols = prior.occupied
        reconcile_book(client, prior, sessions[source], apply=False, closed=True, check=False)
        rollover(prior, book, sessions, signals, read_actions(actions) if actions else {})
        check_account(client, book, symbols)
        if apply and prior.payload() != prior._saved:
            save_recovery(prior, before)
    if apply:
        book.save()
    return book
