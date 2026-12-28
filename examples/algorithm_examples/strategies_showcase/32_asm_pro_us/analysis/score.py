"""只读查看港美股的收盘评分、参考价位和自选股排行榜。"""

import argparse
from decimal import Decimal, ROUND_CEILING
import json
from math import isfinite
from pathlib import Path

from ...market_data import HK, NY
from ..broker.signals import native_batches
from ..config import load_config
from ..data.quotes import QuoteError, now_utc
from ..hk.market import load as load_hk, tick
from ..market import CacheKey, History
from ..paths import DEFAULT_CONFIG, ROOT
from ..strategy.enhanced import Enhanced, _diagnostic
from ..strategy.market_filter import index_symbols
from ..strategy.space import net_space
from .history import calendar, normalize, read


def rr_ceiling(config, stop, target, day):
    """固定保护和目标，反解满足技术净 RR 的最高价。实际下单还要按手数和整单费用复核。"""
    if not target or not isfinite(stop) or not 0 < stop < target:
        return None
    fee = Decimal(str(config.fee_bps)) / 10000
    ratio = Decimal(str(config.min_rr))
    limit = ((Decimal(str(target)) + ratio * Decimal(str(stop))) * (1 - fee)
             / ((1 + fee) * (1 + ratio)))
    step = tick(float(limit), day) if config.calendar == "XHKG" else .01
    unit = Decimal(str(step))
    price = float((limit // unit) * unit)
    if price > stop and net_space(price, stop, target, config.fee_bps, min_rr=config.min_rr).passed:
        return price
    return None


def rr_floor(config, stop, target):
    """美股空单固定止损和支撑目标后，净 RR 达标的最低卖出价向上取整到美分。"""
    if not target or not isfinite(stop) or not 0 < target < stop:
        return None
    fee = Decimal(str(config.fee_bps)) / 10000
    ratio = Decimal(str(config.min_rr))
    limit = ((Decimal(str(target)) + ratio * Decimal(str(stop))) * (1 + fee)
             / ((1 - fee) * (1 + ratio)))
    price = float(limit.quantize(Decimal("0.01"), rounding=ROUND_CEILING))
    if price < stop and net_space(price, stop, target, config.fee_bps,
                                  direction=-1, min_rr=config.min_rr).passed:
        return price
    return None


def replay(config, symbols, sessions, bars, hourly, until):
    """同一市场共用一个事件时钟，每批只计算一次基准。"""
    zone = HK if config.calendar == "XHKG" else NY
    names = dict.fromkeys((*symbols, *index_symbols(config)))
    keys = tuple(CacheKey(s, "raw", zone.key, f"{config.calendar}.regular", "start", "15m")
                 for s in names)
    engine = Enhanced(config, History(sessions, keys, [], {}, {}))
    for symbol in names:
        if zone == HK and symbol != config.universe.benchmark:
            engine.inputs[symbol].tick_size = lambda bar: tick(bar.close, bar.start.astimezone(HK).date())
    for _, batch in native_batches(engine, sessions.values(), bars, hourly, until=until):
        yield engine.evaluate_batch(batch)


def latest(config, symbol, sessions, bars, hourly, until, *, recent=None):
    current = previous = None
    for rows in replay(config, [symbol], sessions, bars, hourly, until):
        if symbol in rows:
            previous, current = current, rows[symbol]
            if recent is not None:
                recent.append(current)
    if current is None:
        raise ValueError("未取得可评估的收盘信号")
    return current, previous


def analyze(symbol, now, env=None, *, recent=None, memory=None):
    symbol = normalize(symbol)
    hk = symbol.endswith(".HK")
    zone, config = (HK, load_hk()) if hk else (NY, load_config(DEFAULT_CONFIG))
    if not config.spread:
        raise ValueError("当前配置未启用多空分差")
    sessions = calendar(zone, now)
    bars, hourly, coverage, expected = read(
        symbol, config.universe.benchmark, sessions, now, env, memory=memory,
        extra=index_symbols(config)[1:])
    row, previous = latest(config, symbol, sessions, bars, hourly, expected, recent=recent)
    return describe(config, symbol, row, previous, coverage, expected, now, env)


def describe(config, symbol, row, previous, coverage, expected, now, env):
    hk = symbol.endswith(".HK")
    zone = HK if hk else NY
    day = row["end"].astimezone(zone).date()
    side = row.get("entry_side", "long")
    short = side == "short"
    stop, target, close = row[f"stop_{side}"], row[f"target_{side}"], row["close"]
    fresh = row["end"] == expected
    ready = row["windows_ready"] and isfinite(row["spread"])
    comparable = previous and previous["end"] == row["start"] and previous["windows_ready"]
    change = row["spread"] - previous["spread"] if comparable else None
    view = ("数据不足" if not ready else "多头优势" if row["spread_above_entry"]
            else "空头优势" if row["spread_exit"] else "中性区间")
    reasons = list(row["rejected"])
    if not fresh:
        reasons.append("stale_bar")
    if symbol in index_symbols(config):
        reasons.append("benchmark_only")
    components = {
        key: {side: row[f"{key}_{side}"] for side in ("long", "short")}
        for key in ("trend", "momentum", "structure", "rr_score", "htf_score")
    }
    components["participation"] = row["participation"]
    # 只给出假设按收盘价成交的价位。实际保护和 TP1 应以成交成本及持仓状态为准。
    first = 2 * close - stop
    valid_first = target and (0 < target < first < close < stop if short else 0 < stop < close < first < target)
    levels = dict(reference=close, support=(row["pivot_target_short"] or {}).get("price"),
                  resistance=(row["pivot_target_long"] or {}).get("price"),
                  stop=stop if ready else None, target=target if ready else None,
                  rr=row[f"net_{side}"]["rr"] if ready else None,
                  rr_ceiling=rr_ceiling(config, stop, target, day) if ready and not short else None,
                  rr_floor=rr_floor(config, stop, target) if ready and short else None,
                  first=first if ready and valid_first else None,
                  trail=row[f"trail_{side}"] if ready else None)
    return _diagnostic(dict(
        symbol=symbol, currency="HKD" if hk else "USD", timezone=zone.key, checked_at=now,
        source="longbridge" if env else "cache", coverage=coverage, config_hash=config.config_hash(),
        as_of=row["end"].astimezone(zone), expected_end=expected.astimezone(zone), latest=fresh,
        benchmark=config.universe.benchmark, trading_enabled=False, windows_ready=row["windows_ready"],
        **({"dual_index": row["dual_index"]} if "dual_index" in row else {}),
        score_long=row["score_long"], score_short=row["score_short"], spread=row["spread"],
        **({"entry_spread": row["entry_spread"]} if "entry_spread" in row else {}),
        spread_change=change, trend=view, regime=row["regime"], rsi=row["rsi"], rvol=row["rvol"],
        components=components, htf_supertrend=row.get("htf_supertrend"),
        htf_end=row["htf_end"].astimezone(zone) if row["htf_end"] else None,
        htf_bullish=row["htf_supertrend_bullish"] if row.get("htf_supertrend") is not None else None,
        higher_count=row["higher_count"], entry_above=config.spread.entry_above,
        exit_below=config.spread.exit_below, min_rr=config.min_rr, levels=levels,
        allow_short=getattr(config, "allow_short", False), entry_side=side,
        short_exit=row.get("short_exit") if ready else None,
        technical_candidate=ready and row["candidate"] and not reasons,
        spread_exit=bool(row["spread_exit"]) if ready else None, rejected=reasons,
    ))


REASONS = {
    "dual_index_pause": "SPY 和 QQQ 同步走弱，暂停新增多仓",
    "stale_bar": "行情未更新到最近收盘线", "windows_ready": "预热窗口不足",
    "spread_above_entry": "分差未超过入场线", "rr_below_min": "净盈亏比不足",
    "rr_allowed": "净盈亏比未通过", "no_target": "缺少已确认的目标价",
    "spread_below_entry": "分差未低于开空线", "spy_not_bearish": "基准空头趋势未通过",
    "executable_today": "本交易时段已结束", "benchmark_only": "基准仅供观察",
    "spy_missing": "缺少同批基准", "spy_stale": "基准高周期未对齐",
    "spy_warmup": "基准预热不足", "spy_not_bullish": "基准趋势未通过",
    "missing_slot": "同期成交量缺失", "insufficient_slots": "同期成交量样本不足",
    "invalid_current_volume": "当根成交量无效", "zero_baseline": "同期成交量基数为零",
}


def display(report):
    r, p = report, report["levels"]

    def fmt(value, spec=".2f"):
        return format(value, spec) if value is not None else "—"

    data = r["coverage"][r["symbol"]]
    sources = list(data["online_sources"])
    if data["cached"]:
        sources.insert(0, "本地缓存")
    if data.get("reused"):
        sources.append("监控预热（" + "、".join(data["reused_sources"]) + "）")
    print(f"{r['symbol']}  {r['currency']}  |  15 分钟收盘 {r['as_of']}  |  {' + '.join(sources)}")
    if not r["latest"]:
        print(f"注意：历史快照已滞后，最近应闭合至 {r['expected_end']}。")
    if not r["windows_ready"]:
        print(f"预热不足（高周期 {r['higher_count']} 根），评分仅供诊断，暂不计算交易价位。")
    higher = {True: "看多", False: "看空", None: "未知"}[r["htf_bullish"]]
    print(f"多头 {fmt(r['score_long'])}  空头 {fmt(r['score_short'])}  "
          f"分差 {fmt(r['spread'], '+.2f')}（较上根 {fmt(r['spread_change'], '+.2f')}）  {r['trend']}")
    if "entry_spread" in r:
        print(f"入场分差 {fmt(r['entry_spread'], '+.2f')}（RSI 65 封顶）  退出沿用原始分差")
    if state := r.get("dual_index"):
        status = "暂停新增多仓" if state["paused"] else "未触发暂停"
        if not state["ready"]:
            status += "（当日首批）" if state["reason"] == "first_batch" else "（指数数据不全）"
        print(f"SPY / QQQ 同步走弱检查  {status}")
    parts = r["components"]
    pairs = (("趋势", "trend"), ("动量", "momentum"), ("结构", "structure"), ("盈亏比", "rr_score"))
    print("分项（多/空）  " + "  ".join(
        f"{label} {fmt(parts[key]['long'], '.1f')}/{fmt(parts[key]['short'], '.1f')}"
        for label, key in pairs) + f"  参与度 {fmt(parts['participation'], '.1f')}")
    print(f"4 小时 Supertrend {higher}（{r['htf_end'] or '—'}）  "
          f"RSI {fmt(r['rsi'])}  相对量 {fmt(r['rvol'])}  基准 {r['benchmark']}")
    print(f"收盘 {fmt(p['reference'], '.3f')}  最近确认支撑 {fmt(p['support'], '.3f')}  "
          f"最近确认阻力 {fmt(p['resistance'], '.3f')}")
    short = r["entry_side"] == "short"
    condition = f"做空条件  分差 < {-r['entry_above']:g}" if short else f"做多条件  分差 > {r['entry_above']:g}"
    price = "下限 " + fmt(p["rr_floor"], ".3f") if short else "上限 " + fmt(p["rr_ceiling"], ".3f")
    print(f"{condition}  净 RR ≥ {r['min_rr']:g}  本根净 RR {fmt(p['rr'])}  仅按 RR 反推的价格{price}")
    status = "通过单股技术检查" if r["technical_candidate"] else "暂未通过"
    print("入场判断  " + status + "  " + "、".join(REASONS.get(x, x) for x in r["rejected"]))
    print(f"假设按收盘价入场  初始止损 {fmt(p['stop'], '.4f')}  "
          f"1R 目标 {fmt(p['first'], '.4f')}  {'支撑' if short else '阻力'}目标 {fmt(p['target'], '.4f')}")
    if p["target"] is not None and p["first"] is None:
        print("到目标的空间不足 1R，无法形成两档止盈。")
    exit_state = {True: "已触发", False: "未触发", None: "无法判断"}[r["spread_exit"]]
    print(f"平多分差  < {r['exit_below']:g}，该根{exit_state}。实际保护价随成交成本和持仓变化。")
    if r["allow_short"]:
        state = {True: "已触发", False: "未触发", None: "无法判断"}[r["short_exit"]]
        print(f"平空分差  > {-r['exit_below']:g}，该根{state}。没有核对可卖空数量。")
    print("仅供只读诊断。未核对股票池、持仓、整手费用或可用资金。RR 边界不是交易信号。")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="cli.py score", description=__doc__, allow_abbrev=False)
    parser.add_argument("symbols", nargs="*", help="一个或多个代码，例如 0981.HK AAPL.US")
    parser.add_argument("--watchlist", type=Path, help="UTF-8 自选股文件，支持空白、逗号和 # 注释")
    parser.add_argument("--sort", choices=("spread", "change", "rr"), help="按分差、分差变化或净 RR 排名")
    parser.add_argument("--top", type=int, help="每个市场显示前 N 名，仍提醒全名单的变化")
    parser.add_argument("--source", choices=("cache", "longbridge"), default="cache",
                        help="默认离线，longbridge 只读查询已闭合 K 线")
    parser.add_argument("--env", type=Path, default=ROOT / ".env", help="只读行情授权配置路径")
    parser.add_argument("--json", action="store_true", help="输出结构化诊断结果")
    parser.add_argument("--watch", action="store_true", help="每根正盘 15 分钟线闭合后刷新，Ctrl+C 停止")
    parser.add_argument("--iterations", type=int, help="监控输出次数，含首次快照，默认持续运行")
    args = parser.parse_args(argv)
    if args.iterations is not None and (not args.watch or args.iterations < 1):
        parser.error("--iterations 仅用于 --watch，且必须是正整数")
    if args.top is not None and args.top < 1:
        parser.error("--top 必须是正整数")
    env = args.env if args.source == "longbridge" else None
    try:
        if args.watchlist or len(args.symbols) != 1 or args.sort or args.top:
            from .watchlist import run_board

            return run_board(args, env, clock=now_utc)
        symbol = args.symbols[0]
        if args.watch:
            from .watch import run

            return run(normalize(symbol), env, args.iterations, args.json,
                       analyze=analyze, display=display, clock=now_utc)
        report = analyze(symbol, now_utc(), env)
    except KeyboardInterrupt:
        if not args.watch:
            raise
        return None
    except QuoteError as exc:
        parser.error(f"只读行情不可用（{exc}），可去掉 --source longbridge 查看本地快照")
    except (KeyError, OSError, ValueError) as exc:
        parser.error(str(exc))
    if args.json:
        print(json.dumps(report, ensure_ascii=False, allow_nan=False))
    else:
        display(report)
    return report
