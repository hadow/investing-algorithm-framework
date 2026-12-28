"""单股只读监控。按交易所收盘网格调度，所有事件都来自已有评分结果。"""

from collections import deque
from datetime import datetime, timedelta
import json
from math import isclose, isfinite
import time

from ...market_data import HK, NY, buckets, exchange_sessions
from ..broker.signals import GRACE
from ..data.quotes import QuoteError


EVENTS = {
    "spread_positive": "多空分差由负转正",
    "spread_negative": "多空分差由正转负",
    "spread_entry": "分差上穿做多线",
    "spread_exit": "分差下穿退出线",
    "htf_bullish": "4 小时 Supertrend 转多",
    "htf_bearish": "4 小时 Supertrend 转空",
    "entry_opportunity": "本根新通过单股做多检查",
    "short_entry": "分差下穿开空线",
    "short_exit": "分差上穿平空线",
    "short_opportunity": "本根新通过单股做空检查",
}
INCOMPLETE = {"spy_missing", "spy_stale", "spy_warmup", "stale_bar"}
TRANSIENT = {"dns", "network", "service_unavailable", "rate_limit"}


def next_check(now, zone):
    """午休、提前收市和休市日均由交易所日历决定。"""
    day = now.astimezone(zone).date()
    sessions = exchange_sessions(day, day + timedelta(days=21), zone)
    for session in sessions.values():
        for _, end, _ in buckets(session, 15):
            if end > now:
                return end + GRACE
    raise ValueError("交易日历内未找到下一根正盘线")


def changes(rows, report):
    # 不把隔夜、午休、缺线或基准迟到造成的断点当作趋势变化。
    if len(rows) < 2 or not report["latest"]:
        return []
    prev, row = rows[-2], rows[-1]
    if prev["end"] != row["start"] or any(
        not r["windows_ready"] or not isfinite(r["spread"]) or INCOMPLETE.intersection(r["rejected"])
        for r in (prev, row)
    ):
        return []
    events = []
    if prev["spread"] < 0 < row["spread"]:
        events.append("spread_positive")
    if prev["spread"] > 0 > row["spread"]:
        events.append("spread_negative")
    if row["spread_above_entry"] and not prev["spread_above_entry"]:
        events.append("spread_entry")
    if row["spread_exit"] and not prev["spread_exit"]:
        events.append("spread_exit")
    if (prev.get("htf_supertrend") is not None and row.get("htf_supertrend") is not None
            and prev["htf_end"] != row["htf_end"]
            and prev["htf_supertrend_bullish"] != row["htf_supertrend_bullish"]):
        events.append("htf_bullish" if row["htf_supertrend_bullish"] else "htf_bearish")
    if row.get("spread_below_entry") and not prev.get("spread_below_entry"):
        events.append("short_entry")
    if row.get("short_exit") and not prev.get("short_exit"):
        events.append("short_exit")
    if report["technical_candidate"] and (not prev["candidate"] or row.get("entry_side") != prev.get("entry_side")):
        events.append("short_opportunity" if row.get("entry_side") == "short" else "entry_opportunity")
    return events


def revised(previous, rows, zone):
    """本轮重算的上一根若与已展示的结果冲突，就不据此报告新变化。"""
    if not previous or not previous.get("latest") or len(rows) < 2:
        return False
    prior = rows[-2]
    if previous["as_of"] != prior["end"].astimezone(zone).isoformat():
        return False
    bullish = prior["htf_supertrend_bullish"] if prior.get("htf_supertrend") is not None else None
    return (previous["spread"] is None or not isclose(previous["spread"], prior["spread"], abs_tol=1e-9)
            or previous["technical_candidate"] != (prior["candidate"] and "benchmark_only" not in previous["rejected"])
            or previous["htf_bullish"] != bullish
            or INCOMPLETE.intersection(previous["rejected"]) != INCOMPLETE.intersection(prior["rejected"]))


def snapshot(symbol, env, memory, zone, analyze, clock, previous=None):
    # 延迟到达只在收盘后首分钟内有限重试，重试不增加输出次数。
    for attempt in range(3):
        now = clock()
        rows = deque(maxlen=6)
        try:
            report = analyze(symbol, now, env, recent=rows, memory=memory)
        except QuoteError as exc:
            if str(exc) not in TRANSIENT:
                raise
            return dict(symbol=symbol, checked_at=now.isoformat(), trading_enabled=False,
                        error=str(exc), events=[], recent=[])
        expected = datetime.fromisoformat(report["expected_end"])
        if (attempt == 2 or (report["latest"] and "spy_missing" not in report["rejected"])
                or clock() + GRACE > expected + timedelta(minutes=1)):
            break
        time.sleep(GRACE.total_seconds())
    return annotate(report, rows, zone, previous)


def annotate(report, rows, zone, previous):
    """单股详情和排行榜共享变化提示，重复快照不再提醒。"""
    report["recent"] = [
        dict(as_of=r["end"].astimezone(zone).isoformat(),
             spread=r["spread"] if r["windows_ready"] and isfinite(r["spread"]) else None)
        for r in rows
    ]
    report["events"] = changes(rows, report)
    if previous and previous.get("as_of") == report.get("as_of"):
        report["events"] = []
    elif revised(previous, rows, zone):
        report["events"] = []
        report["comparison_revised"] = True
        report["spread_change"] = None
    return report


def emit(report, as_json, display):
    if as_json:
        print(json.dumps(report, ensure_ascii=False, allow_nan=False), flush=True)
        return
    if "error" in report:
        print(f"{report['symbol']}  行情暂不可用（{report['error']}），本轮未生成评分。")
    else:
        display(report)
        history = []
        for point in report["recent"]:
            stamp = datetime.fromisoformat(point["as_of"])
            value = point["spread"]
            history.append(f"{stamp:%m-%d %H:%M} " + ("—" if value is None else f"{value:+.2f}"))
        print("近期分差（由早到晚）  " + "  |  ".join(history))
        if report.get("comparison_revised"):
            print("上一根重算结果与已显示的快照不同，本轮暂停变化提示。")
        else:
            print("本根变化  " + ("、".join(EVENTS[e] for e in report["events"]) or "无可确认的新变化"))
    if report["next_check"]:
        print(f"下次检查  {report['next_check']}  按 Ctrl+C 停止", flush=True)


def wait_until(due, clock):
    while (remaining := (due - clock()).total_seconds()) > 0:
        time.sleep(min(60, remaining))


def run(symbol, env, iterations, as_json, *, analyze, display, clock):
    zone = HK if symbol.endswith(".HK") else NY
    memory = {}
    previous = None
    while True:
        report = snapshot(symbol, env, memory, zone, analyze, clock, previous)
        previous = report
        if iterations is not None:
            iterations -= 1
        # 以本次请求前的时刻为准，查询期间恰好跨过收盘也不会跳过新线。
        checked = datetime.fromisoformat(report["checked_at"])
        due = next_check(checked, zone) if iterations != 0 else None
        report["next_check"] = due.astimezone(zone).isoformat() if due else None
        emit(report, as_json, display)
        if due is None:
            return report
        wait_until(due, clock)
