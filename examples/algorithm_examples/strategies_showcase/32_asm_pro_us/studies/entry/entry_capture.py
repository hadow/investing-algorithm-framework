"""独立只读记录正式决策后的盘口。只读取 ASM 文件，不创建交易上下文。"""

from collections import Counter
from datetime import datetime, timedelta, timezone
from math import isfinite
import json
import os
import time

from investing_algorithm_framework.infrastructure.longbridge import _quote_request, sdk
from investing_algorithm_framework.infrastructure.longbridge.runner import single_runner
from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ....market_data import buckets, xnys_sessions
from ...config import load_config
from .entry_execution import GRACE, OFFSETS
from ...market import MINUTE
from ...paths import DEFAULT_CONFIG, DIRECTORY, ROOT
from ...data.quotes import Quotes, category, now_utc
from ...engine.replay import encode


def snapshot(quotes, symbol, after, deadline, clock=now_utc):
    """主动请求一档深度。SDK 深度没有交易所时间戳，单列行情时间与本地收发时间。"""
    requested = clock()
    if not after < requested < deadline:
        return None, "outside_window"
    client = quotes.client
    if client.trading_enabled is not False or client.paper is not True:
        raise ValueError("研究连接必须关闭交易写入")
    item, = quotes._call(lambda: _quote_request(client.quote.quote, [symbol]))
    stamp = item.timestamp.astimezone(timezone.utc)
    if item.symbol != symbol or item.trade_status != sdk().TradeStatus.Normal:
        return None, "not_trading"
    depth_request = clock()
    if not after < stamp <= depth_request < deadline:
        return None, "not_fresh"
    depth = quotes._call(lambda: _quote_request(client.quote.depth, symbol))
    at = clock()
    if not depth_request <= at < deadline:
        return None, "late_depth"
    if not depth.bids or not depth.asks:
        return None, "missing_depth"
    b, a = depth.bids[0], depth.asks[0]
    bid, ask = float(b.price or 0), float(a.price or 0)
    if (not isfinite(ask) or not 0 < bid <= ask or min(a.volume, b.volume) <= 0
            or not isfinite(float(item.last_done)) or float(item.last_done) <= 0
            or b.position != 1 or a.position != 1):
        return None, "invalid_depth"
    return dict(source="longbridge_depth", requested_at=requested, quote_at=stamp,
                depth_requested_at=depth_request, received_at=at, last=float(item.last_done),
                bid=bid, bid_size=b.volume, ask=ask, ask_size=a.volume), ""


def candidates(report, names, end, config):
    """过滤仅由生产账户占用与冷却造成的拒绝，研究账户独立执行这些约束。"""
    published = datetime.fromisoformat(report["published_at"])
    cutoff = datetime.fromisoformat(report["paper_cutoff"])
    if (report["config_hash"] != config.config_hash() or report["end"] != end.isoformat()
            or not end <= cutoff <= end + GRACE or not cutoff <= published < end + MINUTE
            or {r["symbol"] for r in report["results"] if r["selected"]} != names):
        raise ValueError("正式决策的日期、参数或股票池不符")
    selected = []
    for row in report["results"]:
        if not row.get("selected") or set(row["rejected"]) - {
                "flat", "no_pending_entry", "cooldown_ready"}:
            continue
        if (row["entry_mode"] != "spread" or not row["windows_ready"]
                or datetime.fromisoformat(row["available_at"]) > cutoff
                or datetime.fromisoformat(row["htf_end"]) > end - 15 * MINUTE
                or not row["spread"] > config.spread.entry_above
                or not row["rr_long"] >= config.min_rr):
            raise ValueError("正式候选的时序或门槛不符")
        selected.append(row["symbol"])
    return published, sorted(set(selected))


def collect_slot(quotes, target, report, names, config, end, offset, stop):
    """每次只接受首个有效盘口。重启不覆盖已采样的数据，不回填过去的检查点。"""
    published, symbols = candidates(report, names, end, config)
    slot = end + offset * MINUTE
    after = slot + GRACE if offset else published
    deadline = slot + MINUTE
    pending = {s: target / f"{end:%H%M}-{s}-{offset}.json" for s in symbols}
    pending = {s: path for s, path in pending.items() if not path.exists()}
    errors = {s: Counter() for s in pending}

    def save(s, observation):
        payload = dict(symbol=s, end=end, offset=offset, published_at=published,
                       config=config.config_hash(), after=after, errors=dict(errors[s]),
                       observation=observation)
        atomic_json(pending.pop(s), json.loads(encode(payload)))

    while pending and now_utc() < deadline and not stop.exists():
        if now_utc() <= after:
            time.sleep(0.2)
            continue
        for s in list(pending):
            if now_utc() >= deadline or stop.exists():
                break
            try:
                observation, reason = snapshot(quotes, s, after, deadline)
            except Exception as exc:
                observation, reason = None, quotes.blocked or category(exc)
            if observation:
                save(s, observation)
            else:
                errors[s][reason] += 1
            if quotes.blocked:
                for missing in list(pending):
                    save(missing, None)
                return len(symbols)
        if pending:
            time.sleep(0.5)
    if not stop.exists():
        for s in list(pending):
            save(s, None)
    return len(symbols)


def watch(output, start, count):
    """按 XNYS 日历等候各日快照与正式决策，不启动或控制模拟进程。"""
    from .entry_quotes import evaluate, load, validate

    config = load_config(DEFAULT_CONFIG)
    sessions = list(xnys_sessions(start, start + timedelta(days=3 * count + 10)).values())[:count]
    stop = output / "STOP"
    with single_runner(output):
        def status(phase, **fields):
            atomic_json(output / "watch.json", dict(
                phase=phase, pid=os.getpid(), at=now_utc().isoformat(), trading_enabled=False,
                config=config.config_hash(), days=[str(s.date) for s in sessions], **fields))

        for session in sessions:
            day = str(session.date)
            # 跨版本续接时保留已完成的历史归档和原采集绑定。
            if now_utc() > session.close and (output / day / "coverage.json").exists():
                continue
            folder = DIRECTORY / day
            quotes = Quotes(live=True, env=ROOT / ".env")
            checks = output / day / "checks"
            try:
                for _, end, _ in buckets(session, 15):
                    if end >= session.close:
                        break
                    path = folder / "decisions" / f"{end:%H%M}.json"
                    for offset in OFFSETS:
                        slot = end + offset * MINUTE
                        check = checks / f"{end:%H%M}-{offset}.json"
                        if check.exists():
                            continue
                        heartbeat = 0
                        while now_utc() < slot or (now_utc() < slot + MINUTE and not path.exists()):
                            if stop.exists():
                                status("stopped")
                                return
                            if time.monotonic() >= heartbeat:
                                status("waiting", day=day, next_check=slot.isoformat())
                                heartbeat = time.monotonic() + 30
                            time.sleep(max(0.2, min(30, (slot - now_utc()).total_seconds())))
                        if stop.exists():
                            status("stopped")
                            return
                        if now_utc() >= slot + MINUTE or not path.exists():
                            reason = "missed_window" if path.exists() else "missing_decision"
                            atomic_json(check, dict(state=reason))
                            continue
                        status("observing", day=day, offset=offset, end=end.isoformat())
                        try:
                            spec = load(folder / "selection.json")
                            names = validate(spec, session, config)
                            if spec["config"] != config.config_hash():
                                raise ValueError("配置变化")
                            n = collect_slot(quotes, output / day / "depth", load(path), names,
                                             config, end, offset, stop)
                            if not stop.exists():
                                atomic_json(check, dict(state=quotes.blocked or "checked", candidates=n))
                        except (ValueError, KeyError, TypeError, OSError):
                            atomic_json(check, dict(state="invalid_input"))
                            status("skipped", day=day, reason="invalid_input")
                        if quotes.blocked:
                            status("blocked", day=day, reason=quotes.blocked)
                            quotes.close()
                            quotes = Quotes(live=True, env=ROOT / ".env")
            finally:
                quotes.close()
            while now_utc() < session.close + timedelta(seconds=30):
                if stop.exists():
                    status("stopped")
                    return
                status("waiting_close", day=day)
                time.sleep(10)
            # 复盘失败不能中断下一交易日采集。缺日不以零收益冒充已观察样本。
            outcome = Counter(load(p)["state"] for p in checks.glob("*.json"))
            metrics = dict(checks=dict(outcome), day=day, report="no_decisions")
            if outcome["checked"]:
                status("reporting", day=day)
                try:
                    evaluate(session.date, session.date, "depth", refresh=True)
                    metrics["report"] = "daily"
                    if session != sessions[0]:
                        evaluate(sessions[0].date, session.date, "depth")
                        metrics["report"] = "daily_and_cumulative"
                except Exception as exc:
                    metrics["report_error"] = type(exc).__name__
            atomic_json(output / day / "coverage.json", metrics)
        status("finished")
