"""美股分差对照。冻结候选后才读取事后标签，各组共用原有账户回放机制。"""

from collections import Counter, defaultdict
from datetime import datetime
import json
from statistics import fmean, median

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ..entry import entry_quotes
from ..entry.entry_execution import replay_day, visible_minutes
from ...market import MINUTE
from ...paths import DIRECTORY
from ..ranking.rank_study import RankedArm
from ...engine.replay import encode
from .spread_factors import FACTORS, OUTPUT
from ..ranking.trend_phase import outcome, stats


RANK = ("baseline", "rank_no_rr", "rank_raw")
GATES = ("no_rr", "no_higher", "no_trend", "no_momentum", "no_structure", "raw")


def variant(row, mode, threshold):
    """只改变入场判断或排序中的一项。退出始终用原始多空分。"""
    if mode == "baseline" or row["spread"] is None:
        return row
    key = mode.removeprefix("rank_")
    value = (row["raw_spread"] if key == "raw"
             else row["spread"] - row["parts"][key.removeprefix("no_")])
    if mode.startswith("rank_"):
        return dict(row, spread=value)
    return dict(row, candidate=bool(row["ready"] and value is not None and value > threshold))


def transform(archive, mode, threshold):
    return dict(archive, batches=[
        dict(b, rows=[variant(r, mode, threshold) for r in b["rows"]]) for b in archive["batches"]
    ])


def distribution(values):
    return dict(n=len(values), mean=fmean(values), median=median(values)) if values else dict(n=0)


def summarize(records):
    valid = [r for r in records if r["status"] == "observed"]
    return dict(total=len(records), status=dict(Counter(r["status"] for r in records)),
                **stats(valid))


def analyze(config, archive, bars, source, quotes):
    """只用连续批次判定分差扩大或收缩，换日和数据断点均清空前值。"""
    rows, prior = [], {}
    for batch in archive["batches"]:
        end = datetime.fromisoformat(batch["end"])
        current = {}
        for row in batch["rows"]:
            s, spread = row["symbol"], row["spread"]
            if spread is None:
                continue
            current[s] = (end, row)
            if not row["ready"] or (source == "depth" and not row["candidate"]):
                continue
            if row["rr_long"] < config.min_rr:
                raise ValueError("净 RR 门槛被跳过")
            band = ("nonpositive" if spread <= 0 else "below" if spread <= config.spread.entry_above
                    else "moderate" if spread <= 2 * config.spread.entry_above else "strong")
            phase = "unknown"
            if s in prior and prior[s][0] == end - 15 * MINUTE:
                previous = prior[s][1]
                if spread <= previous["spread"]:
                    phase = "fading"
                elif row["score_long"] - previous["score_long"] >= previous["score_short"] - row["score_short"]:
                    phase = "long_rising"
                else:
                    phase = "short_falling"
            plan = dict(close=row["close"], stop=row["stop_long"], target=row["target_long"])
            status, label = outcome(config, plan, end, s, bars, source, quotes)
            rows.append(dict(day=archive["day"], end=end, symbol=s, band=band, phase=phase,
                             candidate=row["candidate"], spread=spread, parts=row["parts"],
                             status=status, **(label or {})))
        prior = current
    return rows


def diagnostics(rows):
    candidates = [r for r in rows if r["candidate"]]

    def grouped(records, field):
        groups = defaultdict(list)
        for r in records:
            groups[r[field]].append(r)
        return {k: summarize(v) for k, v in groups.items()}

    parts = {k: fmean(r["parts"][k] for r in candidates)
             for k in (*FACTORS, "clamp")} if candidates else {}
    return dict(ready=summarize(rows), bands=grouped(rows, "band"), candidates=summarize(candidates),
                phases=grouped(candidates, "phase"), days=grouped(candidates, "day"),
                mean_contributions=parts)


def replay_inputs(data, source):
    """排名用收盘截止，执行用实际发布时钟。盘口对照要求覆盖所有原候选。"""
    folder = DIRECTORY / data["day"]
    cutoffs = {datetime.fromisoformat(b["end"]): datetime.fromisoformat(b["cutoff"])
               for b in data["batches"]}
    published = {datetime.fromisoformat(b["end"]): datetime.fromisoformat(b["published_at"])
                 for b in data["batches"]}
    revisions = {}
    reader = entry_quotes.load
    if data.get("legacy_feed"):
        from .holding_data import legacy_feed

        reader = legacy_feed
    visible = visible_minutes(folder, reader, cutoffs, revisions)
    bars = visible_minutes(folder, reader, published, {})
    if not bars:
        raise ValueError("缺少盘中分钟记录")
    depth = None
    if source == "depth":
        depth = entry_quotes.depth_records(entry_quotes.OUTPUT / data["day"] / "depth", data)
        if any((datetime.fromisoformat(b["end"]), r["symbol"], 0) not in depth
               for b in data["batches"] for r in b["rows"] if r["candidate"]):
            raise ValueError("原始候选的决策后卖一记录不完整，不允许混入分钟代理")
    return (cutoffs, visible, revisions), bars, depth


def compare(config, days, source="minute"):
    if any(len(data["batches"]) != data["expected"] for _, data in days[:-1]):
        raise ValueError("存在未完整采集的中间交易日，请分段回放，禁止跨断流接续账户")
    modes = RANK if source == "depth" else RANK + GATES
    arms = {m: [RankedArm(config, slip, "combined") for slip in (0, 5)] for m in modes}
    daily, labels = [], []
    for session, data in days:
        ranking_inputs, bars, depth = replay_inputs(data, source)
        reports = {}
        for mode, pair in arms.items():
            for arm in pair:
                arm.inputs = ranking_inputs
            inputs = transform(data, mode, config.spread.entry_above)
            day = replay_day(session, inputs, bars, pair, depth)
            if depth is not None and day["samples"].get(0, 0) != day["candidates"]:
                raise ValueError("存在不可用的卖一报价")
            reports[mode] = dict(candidates=day["candidates"], equity=pair[0].book.equity,
                                 missing=pair[0].missing, stale=sorted(pair[0].book.stale))
        daily.append(dict(day=data["day"], modes=reports, expected=data["expected"],
                          batches=len(data["batches"]), last_decision=data["batches"][-1]["end"],
                          minutes_through=max(bars)))
        labels.extend(analyze(config, data, bars, source, arms["baseline"][0].observations))
        print(f"{data['day']} 已回放 {len(modes)} 组及滑点压力组", flush=True)
    results = {}
    for mode, pair in arms.items():
        base, stress = pair
        report = base.report()
        report.update(stress=stress.report(), missing_position_minutes=base.missing,
                      candidates=sum(d["modes"][mode]["candidates"] for d in daily),
                      buys=[dict(end=t, symbol=s, **fill) for (t, s), fill in base.buys.items()])
        results[mode] = report
        print(mode, report["candidates"], report["entries"], round(report["equity_change"], 2),
              round(report["stress"]["equity_change"], 2))
    result = dict(config=config.config_hash(), source=source, trading_enabled=False, daily=daily,
                  results=results, diagnostic=diagnostics(labels), observations=labels)
    path = OUTPUT / f"{daily[0]['day']}_{daily[-1]['day']}_{source}.json"
    atomic_json(path, json.loads(encode(result)))
    return result
