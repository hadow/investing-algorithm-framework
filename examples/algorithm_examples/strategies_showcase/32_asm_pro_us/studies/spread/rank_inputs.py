"""为已冻结的 RSI65 候选补建逐批排名因子，不改变全池、可见时刻和交易资格。"""

from datetime import datetime
from math import isfinite

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ...engine.replay import digest
from ...paths import DIRECTORY
from ..entry.entry_quotes import load
from ..entry.timing_study import study
from .direction_data import OUTPUT, fingerprint
from .execution_study import validate_profile
from .holding_data import legacy_selection, legacy_study


FACTORS = ("dmi", "acceleration", "er")


def match(rows, required):
    records = {}
    for row in rows:
        stamp, symbol = row["end"].isoformat(), row["symbol"]
        if (stamp, symbol) not in required:
            continue
        ref, cutoff = required[stamp, symbol]
        if (symbol in records.get(stamp, {}) or row["available_at"] > cutoff
                or row["available_at"].isoformat() != ref["available_at"]
                or row["entry_spreads"]["B"] != ref["entry_spreads"]["B"]
                or any(row[k] != ref[k] for k in ("score_long", "score_short", "close",
                                                 "rr_long", "target_long", "stop_long", "long_ready"))):
            raise ValueError(f"{stamp} {symbol} 排名输入未复现原信号")
        values = {k: row["rank_inputs"][k] for k in FACTORS}
        if any(v is not None and not isfinite(v) for v in values.values()):
            raise ValueError("排名因子无效")
        records.setdefault(stamp, {})[symbol] = values
    if sum(map(len, records.values())) != len(required):
        raise ValueError("排名因子缺少原始候选")
    return records


def attach(session, data, profile, workers, refresh):
    day = data["day"]
    folder = DIRECTORY / day
    # 只略去全天没有合格信号的标的。入选标的仍从盘前完整预热，逐根推进到各自时点。
    required = {(b["end"], s): (r, datetime.fromisoformat(b["cutoff"]))
                for b in data["batches"] for s, r in b["rows"].items()
                if r["long_ready"] and (r["entry_spreads"]["B"] or 0) > profile.spread.entry_above}
    if not required:
        return
    names = {s for _, s in required}
    path = OUTPUT / "trend-rank" / f"{day}.json"
    binding = digest((data["binding"], fingerprint(folder, profile, trend=True), sorted(required)))
    saved = load(path) if path.exists() and not refresh else None
    if saved and saved["binding"] == binding:
        records = saved["records"]
        if digest((binding, records)) != saved["digest"]:
            raise ValueError("排名因子缓存校验失败")
    else:
        print(f"{day} 逐根重建 {len(names)} 只候选股的排名因子", flush=True)
        if data.get("legacy_feed"):
            spec = legacy_selection(folder, load(folder / "selection.json"), session, profile)
            rows, _ = legacy_study(folder, spec, profile, momentum="rank", subset=names)
        else:
            rows, _, _ = study(folder, workers, confirmed_only=True, directional=True,
                               profile=profile, momentum="rank", subset=names)
        records = match(rows, required)
        if binding != digest((data["binding"], fingerprint(folder, profile, trend=True), sorted(required))):
            raise ValueError("计算排名期间历史行情发生变化")
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(path, dict(binding=binding, records=records, digest=digest((binding, records))))
    for key, (row, _) in required.items():
        row["rank_inputs"] = records[key[0]][key[1]]
    data["rank_binding"] = binding
    print(f"{day} 已核对 {len(required)} 条排名输入", flush=True)


def run(active, profile, days, args, reference=None):
    validate_profile(active)
    for session, data in days:
        attach(session, data, profile, args.workers, args.refresh)
    if not args.build_only:
        from .trend_rank import compare

        return compare(active, days, reference)
