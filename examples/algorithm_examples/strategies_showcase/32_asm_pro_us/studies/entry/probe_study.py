"""半仓试入的离线对照。仅从已落盘的行情和历史批次重建，不访问券商。"""

import argparse
from collections import defaultdict
from datetime import date, datetime
import json
from math import isfinite
from statistics import median

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ....market_data import xnys_sessions
from . import entry_quotes, entry_timing
from ...config import load_config
from .entry_execution import Arm, GRACE, replay_day, visible_minutes
from .entry_quotes import load, validate
from ...engine.execution import Execution
from ...market import MINUTE
from ...paths import DEFAULT_CONFIG, DIRECTORY, ROOT
from .probe_execution import ProbeExecution, bucket_end, trials
from ...engine.replay import encode
from ..history.research_stats import cycles
from .timing_study import study


OUTPUT = ROOT / "resources" / "probe-study"


class EarlyArm(Arm):
    def __init__(self, config, slip, probe):
        super().__init__(config, False)
        self.probe = probe
        self.execution = (ProbeExecution(self.book, slip) if probe else
                          Execution(self.book, slippage_bps=slip))

    def decide(self, session, end, at, rows):
        formal = end == bucket_end(end)
        # 归档的时间字段是 ISO 字符串，和历史五分钟回放统一为带时区的时间。
        rows = {s: dict(r, end=datetime.fromisoformat(r["end"])) for s, r in rows.items()}
        if any(r["end"] != end for r in rows.values()):
            raise ValueError("信号与批次时间不一致")
        super().decide(session, end, at, rows, formal=formal, cooldown=18)
        if self.probe and formal:
            self.execution.confirm(end, at, rows)

    def minute(self, end, at, bars):
        super().minute(end, at, bars)
        if self.probe and self.execution.confirmed:
            # 先用完整分钟处理旧仓保护，再用该分钟收盘价复核余量。
            for symbol, order in list(self.book.working.items()):
                if (order.id in self.execution.confirmed and symbol in bars
                        and self.book.working.get(symbol) is order
                        and end == bucket_end(order.signal_at) + MINUTE):
                    self.execution._buy(order, at, bars[symbol].close)
            self.execution.expire(at)


def expanded(archive, rows, config):
    """额外批次只使用当时可见的前缀。正式信号必须与独立收盘回放一致。"""
    groups = defaultdict(dict)
    formal = {datetime.fromisoformat(b["end"]): b for b in archive["batches"]}
    for row in rows:
        end = datetime.fromisoformat(row["end"])
        target = datetime.fromisoformat(row["formal_end"])
        cutoff = datetime.fromisoformat(row["cutoff"])
        s = row["symbol"]
        if (target not in formal or target != bucket_end(end) or end.minute % 5
                or s not in archive["pool"] or s in groups[end]
                or not end <= cutoff <= end + GRACE
                or datetime.fromisoformat(row["available_at"]) > cutoff
                or row["htf_end"] and datetime.fromisoformat(row["htf_end"]) > target - 15 * MINUTE):
            raise ValueError("试算批次重复、越界或读取了未来数据")
        groups[end][s] = row
    batches, alerts = [], {"raw": set(), "smooth": set()}
    accepted, visible = set(), set()
    for end, batch in formal.items():
        published = datetime.fromisoformat(batch["published_at"])
        if not end <= published < end + MINUTE:
            raise ValueError("正式信号发布时间越界")
        official = {r["symbol"]: r for r in batch["rows"]}
        if (groups[end].keys() != official.keys() or any(
                any(r[k] != groups[end][s][k] for k in r)
                or datetime.fromisoformat(groups[end][s]["cutoff"]) > published
                for s, r in official.items())):
            raise ValueError("提前试算改变了正式评分或可见范围")
        visible.update((end, s) for s in official)
        accepted.update((end, s) for s, r in official.items() if r["candidate"])
        for offset in (10, 5):
            at = end - offset * MINUTE
            prefix = list(groups[at].values())
            batches.append(dict(end=at.isoformat(), published_at=(at + GRACE).isoformat(), rows=prefix))
            for r in prefix:
                key = end, r["symbol"]
                if r["candidate"]:
                    alerts["smooth"].add(key)
                if r["ready"] and r["raw_spread"] is not None and r["raw_spread"] > config.spread.entry_above:
                    alerts["raw"].add(key)
        batches.append(batch)
    warnings = {mode: dict(total=len(keys), confirmed=len(keys & accepted),
                           missing=len(keys - visible)) for mode, keys in alerts.items()}
    return dict(archive, batches=batches), warnings


def dataset(session, config, workers, refresh):
    day = str(session.date)
    folder = DIRECTORY / day
    spec = load(folder / "selection.json")
    pool = validate(spec, session, config)
    path = entry_quotes.OUTPUT / day / "official.json"
    if refresh or not path.exists():
        entry_quotes.rebuild(folder, path, workers)
    archive = load(path)
    if (archive["day"] != day or archive["config"] != config.config_hash()
            or archive["source_config"] != spec["config"] or set(archive["pool"]) != pool
            or len(archive["batches"]) != len(list((folder / "decisions").glob("*.json")))):
        raise ValueError("正式批次已变化，请使用 --refresh")
    path = OUTPUT / f"{day}.json"
    if refresh or not path.exists():
        rows, _, _ = study(folder, workers, detailed=True)
        clean = [{k: None if isinstance(v, float) and not isfinite(v) else v
                  for k, v in r.items()} for r in rows]
        atomic_json(path, json.loads(encode(dict(config=config.config_hash(), rows=clean))))
    cache = load(path)
    if cache["config"] != config.config_hash():
        raise ValueError("试算配置已变化，请使用 --refresh")
    full, warnings = expanded(archive, cache["rows"], config)
    cutoffs = {datetime.fromisoformat(b["end"]): datetime.fromisoformat(b["published_at"])
               for b in archive["batches"]}
    revisions = {}
    bars = visible_minutes(folder, load, cutoffs, revisions)
    if not bars:
        raise ValueError("缺少历史分钟")
    return archive, full, warnings, bars, revisions


def attribution(arm, baseline):
    """成交之后才按同一正式时段配对，同时保留已平仓现金流和未平仓估值。"""
    book = arm.book
    closed = {t["entry_id"]: t["net"] for t in cycles(book.log)}
    floating = defaultdict(float)
    for e in book.log:
        if e.get("fill_qty"):
            direction = 1 if e["side"] == "sell" else -1
            floating[e["entry_id"]] += direction * e["fill_qty"] * e["price"] - e["fee"]
    for p in book.positions.values():
        floating[p.entry_id] += p.shares * p.mark
    result = []
    for key, first in entry_timing.entries(arm).items():
        order = book.orders[first["entry_id"]]
        average = order.value / order.filled
        reference = baseline.get(key, {}).get("price")
        result.append(dict(symbol=key[0], signal_at=order.signal_at, end=key[1],
                           early=order.signal_at < key[1], added=order.filled > first["fill_qty"],
                           first=first["price"], average=average, baseline=reference,
                           saving_bps=10000 * (1 - average / reference) if reference else None,
                           net=closed.get(order.id, floating[order.id]), closed=order.id in closed))
    change = book.equity - book.config.risk.initial_cash_usd
    if abs(sum(t["net"] for t in result) - change) > 1e-6:
        raise ValueError("逐笔归因与账本净值不符")
    return result


def compare(arms):
    reports = {k: v.report() for k, v in arms.items()}
    baseline = entry_timing.entries(arms["close"])
    for mode, arm in arms.items():
        reports[mode]["trades"] = attribution(arm, baseline)
    for mode in ("preview", "probe"):
        arm = arms[mode]
        early = {k: e for k, e in entry_timing.entries(arm).items()
                 if datetime.fromisoformat(e["signal_at"]) < k[1]}
        savings = [(1 - e["price"] / baseline[k]["price"]) * 10000
                   for k, e in early.items() if k in baseline]
        reports[mode].update(early=len(early), matched=len(savings), cheaper=sum(x > 0 for x in savings),
                             median_saving_bps=median(savings) if savings else None)
    reports["probe"]["probe"] = dict(arms["probe"].execution.stats)
    return reports


def full_pool(start, end, workers=4, refresh=False):
    config = load_config(DEFAULT_CONFIG).fixed_baseline()
    groups = {}
    for slip in (0, 5):
        controls = [Arm(config, wait) for wait in (False, True)]
        for arm in controls:
            arm.execution = Execution(arm.book, slippage_bps=slip)
        groups[slip] = dict(close=controls[0], wait=controls[1],
                            preview=EarlyArm(config, slip, False), probe=EarlyArm(config, slip, True))
    days = []
    for session in xnys_sessions(start, end).values():
        official, full, warnings, bars, revisions = dataset(session, config, workers, refresh)
        for slip, arms in groups.items():
            daily = replay_day(session, official, bars, [arms["close"], arms["wait"]], revisions=revisions)
            replay_day(session, full, bars, [arms["preview"], arms["probe"]])
            if not slip:
                days.append(dict(daily, warnings=warnings, equity={k: a.book.equity for k, a in arms.items()}))
    if not days:
        raise ValueError("没有交易日")
    return dict(config=config.config_hash(), days=days, results={k: compare(a) for k, a in groups.items()})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sample", choices=("history", "pool"))
    parser.add_argument("--start", type=date.fromisoformat, default=date(2026, 12, 15))
    parser.add_argument("--end", type=date.fromisoformat, default=date(2026, 12, 16))
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--refresh", action="store_true")
    args = parser.parse_args()
    if args.workers < 1 or args.end < args.start:
        parser.error("并行数或日期范围无效")
    if args.sample == "history":
        root = ROOT.parent / "28_anchored_session_vwap"
        result = entry_timing.run(root / "resources/three-month-2026-12-04",
                                  ROOT.parent / "31_supertrend_rsi_adaptive",
                                  root / "universe_candidates.csv", skip_final=True, factory=trials)
    else:
        result = full_pool(args.start, args.end, args.workers, args.refresh)
    path = OUTPUT / f"{args.sample}.json"
    atomic_json(path, json.loads(encode(result)))
    print(path)


if __name__ == "__main__":
    main()
