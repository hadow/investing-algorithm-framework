"""分差时序的离线对照。只读冻结池和分钟接收记录，不生成委托。"""

import argparse
from collections import defaultdict, deque
from concurrent.futures import ProcessPoolExecutor
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta
import json
from statistics import median
from types import SimpleNamespace

from ....market_data import NY, buckets, xnys_sessions
from ...broker.signals import GRACE, Signals, load_bars, prewarm
from ...config import load_config
from ...strategy.enhanced import Enhanced, components, relative_volume
from ...data.events import CloseEvent, _aggregate, minute_change
from ...market import CacheKey, History, MINUTE
from ...paths import DEFAULT_CONFIG, DIRECTORY
from ...engine.shadow import unpack
from ...strategy.universe import Pool, Selection
from ...strategy.market_filter import dual_index_state, index_symbols


def preview(engine, symbol, start, elapsed, cutoff):
    """同一个 15 分钟桶的前缀快照，不把临时分数、枢轴或冷却写回主引擎。"""
    stream = engine.stream
    end = start + elapsed * MINUTE
    if elapsed not in (5, 10) or stream.now != cutoff or not end <= cutoff <= end + GRACE:
        raise ValueError("提前快照时钟无效")
    book = stream.closed[symbol][1]
    parts = [book.get(start + i * MINUTE) for i in range(1, elapsed + 1)]
    if any(b is None or b.available_at > cutoff for b in parts):
        return None
    bar = _aggregate(parts, start, end, True)
    return preview_bar(engine, bar, cutoff)


def preview_bar(engine, bar, cutoff):
    """分钟接收记录与五分钟历史共用同一套只读试算。"""
    stream = engine.stream
    symbol, start = bar.symbol, bar.start
    if (bar.end - start not in (5 * MINUTE, 10 * MINUTE) or stream.now != cutoff
            or not bar.available_at <= cutoff <= bar.end + GRACE):
        raise ValueError("提前快照不可见或时钟无效")
    item = stream._decision(bar)
    # 同时段历史仍按完整 15 分钟槽查找。只用当前累计量，不外推余下成交量。
    slot = SimpleNamespace(symbol=symbol, start=start, end=start + 15 * MINUTE,
                           volume=item.signal.volume)
    volume = relative_volume(stream, slot)
    item = replace(item, slot_count=len(volume["rvol_dates"]))
    model = deepcopy(engine.inputs[symbol])
    row = model.prepare(stream, CloseEvent(15, bar, item), paper_at=cutoff, confirm_pivots=False)
    row.update(volume, paper_at=cutoff)
    if getattr(engine.config, "dual_index_pause", False):
        # 前缀与正式批次使用同一根已闭合指数线，只读取试算时刻前收到的数据。
        session = engine.sessions[start.astimezone(stream.zone).date()]
        row["dual_index"] = dual_index_state(engine.config, stream, session, slot.end, cutoff)
    components(row, item.signal, model.structure, engine.config, engine.switches)
    deepcopy(engine.scores[symbol]).update(row)
    return row


def _load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _run_chunk(args):
    folder, config, spec, symbols, observations, cutoffs, confirmed_only, *options = args
    detailed = bool(options and options[0])
    phase = len(options) > 1 and options[1]
    attribution = len(options) > 2 and options[2]
    directional = len(options) > 3 and options[3]
    momentum = len(options) > 4 and options[4]
    day = date.fromisoformat(spec["day"])
    sessions = xnys_sessions(day - timedelta(days=185), day)
    previous = [sessions[d] for d in sorted(sessions) if d < day][-110:]
    if previous[-1].close.isoformat() != spec["cutoff"]:
        raise ValueError("盘前快照日期不符")
    selected = tuple(Selection.from_record(r) for r in spec["selected"] if r["symbol"] in symbols)
    pool = Pool(day, previous[-1].close, selected, (), ())
    benchmark = config.universe.benchmark
    names = pool.monitor(config, (), ())
    keys = tuple(CacheKey(s, "raw", NY.key, "XNYS.regular", "start", "15m") for s in names)
    engine = Enhanced(config, History(sessions, keys, [], {}, {}))
    if momentum == "trend":
        from ..spread.trend_scores import TrendScores

        engine.scores = {s: TrendScores(config.weights) for s in names}
    elif momentum:
        from ...strategy.entry_momentum import EntryScores

        engine.scores = {s: EntryScores(config.weights) for s in names}
    if attribution:
        from ..spread.spread_factors import FactorScores

        engine.scores = {s: FactorScores(config.weights) for s in names}
    expected = {t for session in previous for t, _, _ in buckets(session, 15)}
    bars, hourly = defaultdict(dict), defaultdict(dict)
    for symbol in names:
        valid, _ = load_bars(symbol, spec, folder, expected, hourly=hourly)
        for start, bar in valid.items():
            bars[start][symbol] = bar
    prewarm(engine, previous, bars, hourly)
    live = Signals(engine, pool, sessions[day])
    if momentum == "rank":
        from ..spread.trend_scores import TrendHistory

        windows = {s: TrendHistory() for s in symbols}
    pending = deque(sorted(observations, key=lambda r: r.available_at))
    results = []
    for end, published_cutoff in cutoffs:
        start = end - 15 * MINUTE
        for elapsed in ((15,) if confirmed_only else (5, 10, 15)):
            cutoff = published_cutoff if elapsed == 15 else start + elapsed * MINUTE + GRACE
            batch = []
            while pending and pending[0].available_at <= cutoff:
                batch.append(pending.popleft())
            emitted = list(live.advance(batch, cutoff))
            if elapsed == 15:
                (actual, _, rows), = emitted
                if actual != end:
                    raise ValueError("批次时序不一致")
            else:
                if emitted:
                    raise ValueError("提前快照不能发布正式信号")
                if engine.stream.now < cutoff:
                    engine.evaluate_batch(engine.stream.advance(cutoff), eligible=())
                rows = {}
                for symbol in names:
                    row = preview(engine, symbol, start, elapsed, cutoff)
                    if row is not None:
                        rows[symbol] = row
                for symbol, row in rows.items():
                    if symbol != benchmark:
                        deepcopy(engine.gates[symbol]).evaluate(
                            row, rows.get(benchmark), held=False, pending=False,
                            executable=end < sessions[day].close)
            for symbol, row in rows.items():
                if symbol not in symbols:
                    continue
                if (row["available_at"] > cutoff or row["htf_end"] and row["htf_end"] > start):
                    raise ValueError("读取越过决策边界")
                if detailed or confirmed_only:
                    # 账户成交、冷却和补仓由各研究组隔离处理。
                    sample = {k: row[k] for k in (
                        "end", "symbol", "candidate", "close", "stop_long", "target_long",
                        "score_long", "score_short", "spread", "rr_long", "trail_long",
                        "htf_supertrend_bullish", "rvol", "available_at", "htf_end",
                    )}
                    if directional:
                        sample.update({k: row[k] for k in (
                            "entry_side", "stop_short", "target_short", "rr_short", "trail_short",
                        )})
                        ref = row["pivot_target_" + row["entry_side"]]
                        sample["target_confirmed"] = ref["confirmed_at"] if ref else None
                        sample["benchmark_end"] = row["spy"]["end"] if row["spy"] else None
                    if momentum:
                        # 研究从全池重选多头，不能让原分差的方向决定净 RR 和枢轴。
                        ref = row["pivot_target_long"]
                        ready = all(v for k, v in row["checks"].items()
                                    if k not in ("spread_above_entry", "spread_below_entry", "rr_allowed"))
                        sample.update(entry_spreads=row["entry_spreads"], exhaustion=row["exhaustion"],
                                      entry_atr=row["entry_atr"], rsi=row["rsi"],
                                      long_ready=ready and not row["net_long"]["reason"]
                                      and row["rr_long"] >= config.min_rr and bool(ref)
                                      and ref["confirmed_at"] <= cutoff)
                    if momentum == "rank":
                        # 短窗从开盘开始，过期批次也只按当时已闭合的顺序推进。
                        sample["rank_inputs"] = windows[symbol].features(row)
                    if phase:
                        # 趋势阶段研究只增加收盘时已知的因子，不重算指标或目标。
                        sample.update(ema21=row["ema21"], atr=row["atr_safe"],
                                      room=row["net_long"]["room"], cutoff=cutoff)
                    if attribution:
                        sample.update(parts=row["parts"], cutoff=cutoff, atr=row["atr_safe"],
                                      raw_spread=row["composite_long"] - row["composite_short"],
                                      ready=all(v for k, v in row["checks"].items()
                                                if k != "spread_above_entry"))
                    if detailed:
                        # 原始分差只用于预警统计，不参与买入决策。
                        sample.update(formal_end=end, cutoff=cutoff,
                                      raw_spread=row["composite_long"] - row["composite_short"],
                                      ready=all(v for k, v in row["checks"].items()
                                                if k != "spread_above_entry"))
                    results.append(sample)
                    continue
                results.append((end, elapsed, symbol, row["candidate"], row["close"],
                                row["spread"], row["rr_long"], row["windows_ready"]))
    return results


def study(folder, workers=1, *, confirmed_only=False, detailed=False, phase=False, attribution=False,
          directional=False, profile=None, momentum=False, subset=None):
    """冻结研究范围后按标的分组。每组共享同一份 SPY，独立扫描不假设成交。"""
    config = (profile or load_config(DEFAULT_CONFIG)).fixed_baseline().model_copy(
        update={"allow_short": directional})
    spec = _load(folder / "selection.json")
    # 方向对照从未经指数过滤的候选开始，各组自行施加过滤。旧归档未采集 QQQ。
    if directional or not spec.get("dual_index_pause"):
        config = config.model_copy(update={"dual_index_pause": False})
    if not config.spread or spec["benchmark"] != config.universe.benchmark:
        raise ValueError("要求分差配置与同一基准")
    reports = [_load(f) for f in sorted((folder / "decisions").glob("*.json"))]
    cutoffs = [(datetime.fromisoformat(d["end"]), datetime.fromisoformat(d["paper_cutoff"]))
               for d in reports]
    if not reports or any(d["config_hash"] != spec["config"] for d in reports):
        raise ValueError("缺少决策或历史配置绑定不一致")
    feed = defaultdict(list)
    for file in sorted((folder / "feed").glob("*.json")):
        data = _load(file)
        for raw, audit in zip(data["rows"], data["audit"], strict=True):
            obs = replace(unpack(raw), source=audit["source"])
            if directional and obs.available_at > datetime.fromisoformat(data["at"]):
                raise ValueError("接收批次含未来观测")
            feed[obs.symbol].append(obs)
    chunks = []
    names = [s for s in spec["symbols"] if subset is None or s in subset]
    for i in range(min(workers, len(names))):
        symbols = names[i::workers]
        observations = [r for s in symbols + list(index_symbols(config)) for r in feed[s]]
        chunks.append((folder, config, spec, symbols, observations, cutoffs,
                       confirmed_only, detailed, phase, attribution, directional, momentum))
    with ProcessPoolExecutor(max_workers=workers) as executor:
        rows = [r for group in executor.map(_run_chunk, chunks) for r in group]
    return rows, feed, reports


def summarize(rows, feed):
    """候选冻结后才读取后续价格。使用下一分钟收盘作观察基准，不推断可成交价。"""
    first, conflicts = {}, set()
    for symbol, values in feed.items():
        for obs in sorted(values, key=lambda r: r.available_at):
            key = symbol, obs.start + MINUTE
            if minute_change(first.get(key), obs) == "revision":
                conflicts.add(key)
            first.setdefault(key, obs)
    prices = {key: obs.bar.close for key, obs in first.items() if obs.bar and key not in conflicts}

    def changes(pairs):
        moves = []
        for symbol, begin, end in pairs:
            a, b = prices.get((symbol, begin)), prices.get((symbol, end))
            if a and b:
                moves.append(100 * (b / a - 1))
        return dict(n=len(moves), positive=sum(m > 0 for m in moves),
                    median_pct=median(moves) if moves else None)

    hits = {k: set() for k in (5, 10, 15)}
    visible = set()
    for end, elapsed, symbol, candidate, *_ in rows:
        if elapsed == 15:
            visible.add((end, symbol))
        if candidate:
            hits[elapsed].add((end, symbol))
    summary = {}
    for elapsed, found in hits.items():
        overlap = found & hits[15]
        shift = (14 - elapsed) * MINUTE
        summary[elapsed] = dict(
            candidates=len(found), symbols=len({s for _, s in found}),
            also_at_close=len(overlap), no_close_data=len(found - visible),
            to_close=changes((s, t - shift, t + MINUTE) for t, s in overlap),
            forward={n: changes((s, t - shift, t - shift + n * MINUTE) for t, s in found)
                     for n in (15, 30)},
        )
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", type=date.fromisoformat, required=True)
    parser.add_argument("--workers", type=int, choices=range(1, 9), default=1)
    args = parser.parse_args()
    results, feed, reports = study(DIRECTORY / str(args.day), args.workers)
    print(json.dumps(dict(day=str(args.day), batches=len(reports),
                          summary=summarize(results, feed)), allow_nan=False, indent=2))


if __name__ == "__main__":
    main()
