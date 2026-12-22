"""只读重建趋势研究使用的正式信号，和独立收盘归档逐字段核对。"""

from collections import defaultdict
from datetime import datetime
import json
from math import isfinite

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ..entry import entry_quotes
from ..entry.entry_execution import GRACE
from ..entry.entry_quotes import load, validate
from ...market import MINUTE
from ...paths import DIRECTORY, ROOT
from ...engine.replay import encode
from ..entry.timing_study import study


OUTPUT = ROOT / "resources" / "trend-phase"


def rebuild(folder, config, workers):
    rows, _, reports = study(folder, workers, confirmed_only=True, phase=True)
    clean = [{k: None if isinstance(v, float) and not isfinite(v) else v
              for k, v in r.items()} for r in rows]
    data = dict(config=config.config_hash(), rows=clean,
                batches=[(b["end"], b["paper_cutoff"], b["published_at"]) for b in reports])
    atomic_json(OUTPUT / f"{folder.name}.json", json.loads(encode(data)))


def archive(session, config, workers, refresh):
    day = str(session.date)
    folder = DIRECTORY / day
    spec = load(folder / "selection.json")
    names = validate(spec, session, config)
    base = load(entry_quotes.OUTPUT / day / "official.json")
    path = OUTPUT / f"{day}.json"
    if refresh or not path.exists():
        rebuild(folder, config, workers)
    data = load(path)
    reports = [load(p) for p in sorted((folder / "decisions").glob("*.json"))]
    if (base["config"] != config.config_hash() or data["config"] != base["config"]
            or base["source_config"] != spec["config"] or set(base["pool"]) != names
            or base["day"] != day or not reports or data["batches"] != [
                [b["end"], b["paper_cutoff"], b["published_at"]] for b in reports]):
        raise ValueError("研究缓存和原始批次不一致，请重新核对并使用 --refresh")
    groups = defaultdict(dict)
    for r in data["rows"]:
        symbol = r["symbol"]
        end = datetime.fromisoformat(r["end"])
        cutoff = datetime.fromisoformat(r["cutoff"])
        if (symbol not in names or symbol in groups[r["end"]]
                or not end <= cutoff <= end + GRACE
                or datetime.fromisoformat(r["available_at"]) > cutoff
                or r["htf_end"] and datetime.fromisoformat(r["htf_end"]) > end - 15 * MINUTE):
            raise ValueError("重复标的或时间越界")
        groups[r["end"]][symbol] = r
    for batch, (end, cutoff, published) in zip(base["batches"], data["batches"], strict=True):
        group = groups.pop(end, {})
        if (batch["end"] != end or batch["published_at"] != published
                or not datetime.fromisoformat(cutoff) <= datetime.fromisoformat(published)
                < datetime.fromisoformat(end) + MINUTE or len(group) != len(batch["rows"])):
            raise ValueError("正式批次不一致")
        for original in batch["rows"]:
            row = group[original["symbol"]]
            if row["cutoff"] != cutoff or any(row[k] != v for k, v in original.items()):
                raise ValueError("趋势因子回放改变了正式决策")
        batch["rows"] = list(group.values())
    if groups:
        raise ValueError("存在未发布批次")
    return base
