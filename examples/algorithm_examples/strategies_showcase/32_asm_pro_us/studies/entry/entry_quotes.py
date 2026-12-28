"""15 分钟确认后的入场择价研究。历史分钟代理与前瞻卖一价分开统计。"""

import argparse
from collections import defaultdict
from datetime import date, datetime, timedelta
import json
from math import isfinite

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ....market_data import buckets, xnys_sessions
from ...config import load_config
from .entry_execution import Arm, OFFSETS, compare, replay_day, visible_minutes
from ...market import MINUTE
from ...paths import DEFAULT_CONFIG, DIRECTORY, ROOT
from ...engine.replay import encode
from .timing_study import study


OUTPUT = ROOT / "resources" / "entry-quotes"


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def validate(spec, session, config):
    names = set(spec["symbols"])
    # 老归档固定为 150 只。新归档允许合格数不足上限，但必须能从完整选股明细核对。
    limit = spec.get("limit", 150)
    if type(limit) is not int or not 30 <= limit <= 300:
        raise ValueError("盘前股票池上限无效")
    expected = limit
    if "universe" in spec:
        qualified = spec["qualified"]
        if (type(qualified) is not int or qualified < 1 or spec["universe"]["max_symbols"] != limit
                or [row["symbol"] for row in spec["selected"]] != spec["symbols"]
                or qualified != len(names) + sum(r["reason"] == "outside_top_n" for r in spec["excluded"])):
            raise ValueError("冻结选股明细与合格数不一致")
        expected = min(limit, qualified)
    elif limit != 150:
        raise ValueError("旧归档必须提供完整 150 只股票")
    if (len(names) != expected or len(spec["symbols"]) != expected or config.universe.comparison in names
            or spec["day"] != str(session.date) or spec["benchmark"] != config.universe.benchmark
            or spec["benchmark"] in names or not config.spread
            or datetime.fromisoformat(spec["cutoff"]) >= session.open):
        raise ValueError("必须使用当日完整股票冻结池及 SPY 基准")
    return names


def rebuild(folder, output, workers):
    """跨配置历史用相同评分参数重算，拒绝把当天旧策略的入选结果混入基准。"""
    active = load_config(DEFAULT_CONFIG)
    config = active.fixed_baseline()
    day = date.fromisoformat(folder.name)
    session = xnys_sessions(day, day)[day]
    spec = load(folder / "selection.json")
    names = validate(spec, session, config)
    rows, _, reports = study(folder, workers, confirmed_only=True)
    groups = defaultdict(list)
    for row in rows:
        if row["symbol"] not in names:
            raise ValueError("结果含池外股票")
        if row["candidate"] and not all(isfinite(row[k]) for k in (
                "score_long", "score_short", "stop_long", "target_long", "rr_long", "rvol")):
            raise ValueError("入选信号含无效值")
        groups[row["end"]].append({k: None if isinstance(v, float) and not isfinite(v) else v
                                   for k, v in row.items()})
    batches = []
    expected = [end for _, end, _ in buckets(session, 15) if end < session.close]
    for report, end in zip(reports, expected):
        cutoff = datetime.fromisoformat(report["paper_cutoff"])
        published = datetime.fromisoformat(report["published_at"])
        if (report["end"] != end.isoformat() or not end <= cutoff <= published < end + MINUTE
                or cutoff > end + timedelta(seconds=10)):
            raise ValueError("信号时间不连续或晚于当分钟")
        visible = groups[end]
        if len({r["symbol"] for r in visible}) != len(visible):
            raise ValueError("重复评分")
        batches.append(dict(end=end, published_at=published, rows=visible))
    result = dict(config=config.config_hash(), source_config=spec["config"], day=str(day),
                  pool=sorted(names), expected=len(expected), batches=batches)
    # 五日择价研究冻结原账户规则，盘口仍须严格绑定采集当天的正式配置。
    if spec["config"] == active.config_hash():
        result["capture_config"] = spec["config"]
    atomic_json(output, json.loads(encode(result)))
    return result


def depth_records(path, archive):
    published = {b["end"]: b["published_at"] for b in archive["batches"]}
    observations = {}
    for file in sorted(path.glob("*.json")):
        item = load(file)
        if (item["config"] != archive.get("capture_config", archive["config"])
                or item["symbol"] not in archive["pool"]
                or published.get(item["end"]) != item["published_at"] or item["offset"] not in OFFSETS):
            raise ValueError("盘口记录与决策不一致")
        if item["observation"] is None:
            continue
        key = datetime.fromisoformat(item["end"]), item["symbol"], item["offset"]
        if key in observations or item["observation"]["source"] != "longbridge_depth":
            raise ValueError("盘口来源不符或重复")
        observations[key] = item["observation"]
    return observations


def evaluate(start, end, source, workers=4, refresh=False):
    active = load_config(DEFAULT_CONFIG)
    config = active.fixed_baseline()
    sessions = xnys_sessions(start, end)
    if not sessions:
        raise ValueError("区间没有交易日")
    arms = [Arm(config, wait) for wait in (False, True)]
    days = []
    for day, session in sessions.items():
        folder = DIRECTORY / str(day)
        out = OUTPUT / str(day)
        cache = out / "official.json"
        if refresh or not cache.exists():
            rebuild(folder, cache, workers)
        archive = load(cache)
        spec = load(folder / "selection.json")
        names = validate(spec, session, config)
        if (archive["config"] != config.config_hash() or archive["day"] != str(day)
                or ("capture_config" in archive and archive["capture_config"] != spec["config"])
                or (source == "depth" and spec["config"] not in (config.config_hash(), active.config_hash()))
                or archive["source_config"] != spec["config"] or set(archive["pool"]) != names
                or len(archive["batches"]) != len(list((folder / "decisions").glob("*.json")))):
            raise ValueError("正式决策或配置已变化，请用 --refresh 重算")
        cutoffs = {datetime.fromisoformat(b["end"]): datetime.fromisoformat(b["published_at"])
                   for b in archive["batches"]}
        revisions = {}
        bars = visible_minutes(folder, load, cutoffs, revisions)
        if not bars:
            raise ValueError("缺少正盘接收记录")
        snapshots = depth_records(out / "depth", archive) if source == "depth" else None
        daily = replay_day(session, archive, bars, arms, snapshots, revisions)
        daily["late_revisions"] = len(revisions)
        daily["stale"] = [sorted(arm.book.stale) for arm in arms]
        daily["equities"] = [arm.book.equity for arm in arms]
        days.append(daily)
    report = dict(source=source, days=days, config=config.config_hash(),
                  usable=any(d["samples"].get(0, 0) for d in days), **compare(arms))
    path = OUTPUT / f"{start}_{end}_{source}.json"
    atomic_json(path, json.loads(encode(report)))
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(prog="cli.py entry-study", description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    record = commands.add_parser("watch", help="只读跟随 ASM 决策，记录新盘口")
    record.add_argument("--start", type=date.fromisoformat, required=True)
    record.add_argument("--sessions", type=int, choices=range(1, 61), default=5)
    report = commands.add_parser("report", help="按正式决策和同一行情进行配对回放")
    report.add_argument("--start", type=date.fromisoformat, required=True)
    report.add_argument("--end", type=date.fromisoformat, required=True)
    report.add_argument("--source", choices=("depth", "minute"), default="depth")
    report.add_argument("--refresh", action="store_true")
    report.add_argument("--workers", type=int, choices=range(1, 9), default=4)
    args = parser.parse_args(argv)
    try:
        if args.command == "watch":
            from .entry_capture import watch
            return watch(OUTPUT, args.start, args.sessions)
        print(encode(evaluate(args.start, args.end, args.source, args.workers, args.refresh)))
    except (ValueError, OSError, RuntimeError, KeyError) as exc:
        parser.error(str(exc))
