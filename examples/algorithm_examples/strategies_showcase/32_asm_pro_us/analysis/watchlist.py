"""按交易所分组的只读自选股评分。排名用于观察，不参与正式策略的资金分配。"""

from collections import deque
import json

from ...market_data import HK, NY
from ..config import load_config
from ..hk.market import load as load_hk
from ..paths import DEFAULT_CONFIG
from ..strategy.market_filter import index_symbols
from .history import calendar, normalize, read_many
from .score import REASONS, describe, replay
from .watch import EVENTS, INCOMPLETE, annotate, next_check, wait_until


SORT_NAMES = {"spread": "分差", "change": "分差变化", "rr": "净 RR"}
ISSUES = {
    **REASONS, "no_data": "无已闭合行情", "invalid_data": "行情校验失败",
    "no_score": "评分不足", "no_change": "缺少连续分差", "no_rr": "缺少净 RR",
    "comparison_revised": "上一根评分已修订",
}


def groups(symbols, path):
    names = list(symbols)
    if path:
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            names.extend(line.partition("#")[0].replace(",", " ").split())
    if not names:
        raise ValueError("请指定股票代码或非空的 --watchlist 文件")
    result = {}
    for symbol in dict.fromkeys(map(normalize, names)):
        zone = HK if symbol.endswith(".HK") else NY
        result.setdefault(zone, []).append(symbol)
    return result


def metrics(row):
    return dict(spread=row["spread"], change=row["spread_change"], rr=row["levels"]["rr"])


def unavailable(row, sort):
    if "error" in row:
        return row["error"]
    if not row["latest"]:
        return "stale_bar"
    for reason in row["rejected"]:
        if reason in INCOMPLETE or reason == "benchmark_only":
            return reason
    if not row["windows_ready"] or row["spread"] is None:
        return "no_score"
    if sort == "change" and row.get("comparison_revised"):
        return "comparison_revised"
    if metrics(row)[sort] is None:
        return "no_" + sort
    return None


def rank(reports, sort, top, previous):
    """全量排序后再截断，提醒和上轮名次均覆盖榜外标的。"""
    ranked, excluded, alerts = [], [], []
    for row in reports.values():
        reason = unavailable(row, sort)
        if reason:
            excluded.append(dict(symbol=row["symbol"], reason=reason, as_of=row.get("as_of"),
                                 spread=row.get("spread")))
        else:
            ranked.append(row)
        if row["events"] and not unavailable(row, "spread"):
            alerts.append(dict(symbol=row["symbol"], as_of=row["as_of"], events=row["events"]))

    order = dict.fromkeys((sort, "spread", "change", "rr"))

    def key(row):
        values = metrics(row)
        return tuple(-values[k] if values[k] is not None else float("inf") for k in order) + (row["symbol"],)

    ranked.sort(key=key)
    same_pool = {name for name, r in previous.items() if r.get("rank")} == {r["symbol"] for r in ranked}
    for position, row in enumerate(ranked, 1):
        prior = previous.get(row["symbol"])
        # 排名只和连续两根、同一配置下的已发布名次比较。
        comparable = (same_pool and prior and prior.get("rank") and row["spread_change"] is not None
                      and not row.get("comparison_revised") and len(row["recent"]) >= 2
                      and prior["as_of"] == row["recent"][-2]["as_of"]
                      and prior["config_hash"] == row["config_hash"])
        row.update(rank=position, rank_change=prior["rank"] - position if comparable else None)
    return dict(ranked_count=len(ranked), ranking=ranked[:top], excluded=excluded, alerts=alerts)


def market_board(zone, symbols, now, env, memory, previous, sort, top, clock, *, history_size=6):
    config = load_hk() if zone == HK else load_config(DEFAULT_CONFIG)
    if not config.spread:
        raise ValueError("当前配置未启用多空分差")
    benchmark = config.universe.benchmark
    sessions = calendar(zone, now)
    bars, hourly, coverage, expected = read_many(
        symbols, benchmark, sessions, now, env, memory=memory, clock=clock, extra=index_symbols(config)[1:])
    recent = {name: deque(maxlen=history_size) for name in symbols}
    for batch in replay(config, symbols, sessions, bars, hourly, expected):
        for name, row in batch.items():
            if name in recent:
                recent[name].append(row)
    reports = {}
    for name, rows in recent.items():
        if not rows:
            reports[name] = dict(symbol=name, error=coverage[name].get("error", "no_data"), events=[])
            continue
        data = {key: coverage[key] for key in (name, *index_symbols(config)) if key in coverage}
        report = describe(config, name, rows[-1], rows[-2] if len(rows) > 1 else None,
                          data, expected, now, env)
        reports[name] = annotate(report, rows, zone, previous.get(name))
    board = rank(reports, sort, top, previous)
    board.update(market=config.calendar, timezone=zone.key, benchmark=benchmark,
                 benchmark_error=coverage[benchmark].get("error"), count=len(symbols),
                 expected_end=expected.astimezone(zone).isoformat())
    previous.clear()
    previous.update(reports)
    return board


def display_board(result):
    def fmt(value, spec="+.2f"):
        return format(value, spec) if value is not None else "—"

    for board in result["markets"]:
        print(f"\n{board['market']}  {board['expected_end']}  按{SORT_NAMES[result['sort']]}降序  "
              f"可排名 {board['ranked_count']}/{board['count']}  基准 {board['benchmark']}")
        if board["benchmark_error"]:
            print("基准行情异常  " + board["benchmark_error"])
        if board["ranking"]:
            print("名次  升降  代码           收盘     多头    空头     分差     变化   净RR   4H   入场检查")
        for row in board["ranking"]:
            htf = {True: "多", False: "空", None: "—"}[row["htf_bullish"]]
            state = "通过" if row["technical_candidate"] else "未通过"
            state = ("做空" if row["entry_side"] == "short" else "做多") + state
            print(f"{row['rank']:>4}  {fmt(row['rank_change'], '+d'):>4}  {row['symbol']:<10} "
                  f"{row['levels']['reference']:>9.3f} {fmt(row['score_long'], '.2f'):>7} "
                  f"{fmt(row['score_short'], '.2f'):>7} {fmt(row['spread']):>8} "
                  f"{fmt(row['spread_change']):>8} {fmt(row['levels']['rr'], '.2f'):>6}   {htf}   {state}")
        for item in board["excluded"]:
            reason = ISSUES.get(item["reason"], item["reason"])
            print(f"未排名  {item['symbol']}  {reason}  {item['as_of'] or ''}  分差 {fmt(item['spread'])}")
        for item in board["alerts"]:
            print(f"提醒  {item['symbol']}  " + "、".join(EVENTS[e] for e in item["events"]))
    print("仅供只读观察，排名不代表入场。未核对账户、持仓或可用资金。")
    if result["next_check"]:
        print(f"下次检查  {result['next_check']}  按 Ctrl+C 停止", flush=True)


def run_board(args, env, *, clock):
    markets = groups(args.symbols, args.watchlist)
    memories = {zone: {} for zone in markets}
    previous = {zone: {} for zone in markets}
    due = {}
    remaining = args.iterations if args.watch else 1
    sort = args.sort or "spread"
    while True:
        now = clock()
        if remaining is not None:
            remaining -= 1
        boards = []
        for zone, symbols in markets.items():
            # 混合自选股只刷新到期市场，另一地休市期间不重复请求或重放提醒。
            if zone in due and now < due[zone]:
                continue
            board = market_board(zone, symbols, now, env, memories[zone], previous[zone],
                                 sort, args.top, clock if args.watch else None)
            boards.append(board)
            if remaining != 0:
                due[zone] = next_check(now, zone)
        check = min(due.values()) if remaining != 0 else None
        result = dict(checked_at=now.isoformat(), trading_enabled=False, sort=sort,
                      markets=boards, next_check=check.astimezone().isoformat() if check else None)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, allow_nan=False), flush=True)
        else:
            display_board(result)
        if check is None:
            return result
        wait_until(check, clock)
