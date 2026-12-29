"""冻结发布过的候选和日初账户。只为退出重算决策文件未记录的移动保护价。"""

import argparse
from concurrent.futures import ProcessPoolExecutor
from datetime import date, datetime
from math import isclose

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ...config import load_config
from ...engine.replay import digest
from ...market import MINUTE, xnys_sessions
from ...paths import DEFAULT_CONFIG, DIRECTORY
from ..entry.entry_execution import visible_minutes
from ..entry.entry_quotes import load
from .direction_data import OUTPUT
from .holding_data import add_retained


CACHE = OUTPUT / "allocation-inputs"


def archive(day):
    folder = DIRECTORY / day
    ledger = load(folder / "asm-account.json")
    source = ledger["carried_from"]
    previous = load(DIRECTORY / source / "asm-account.json")
    account = ledger["log"][0]["account"]
    spec = load(folder / "selection.json")
    reports = [load(f) for f in sorted((folder / "decisions").glob("*.json"))]
    if (ledger["binding"]["paper"] is not True or ledger["binding"]["day"] != day
            or ledger["binding"]["config"] != spec["config"] or not reports
            or any(r["date"] != day or r["config_hash"] != spec["config"] for r in reports)
            or source >= day or previous["binding"]["day"] != source
            or account["positions"] != {s: p["shares"] for s, p in previous["positions"].items()}
            or not isclose(previous["cash"], account["cash"], abs_tol=1e-6)
            or account["receivable"] or account["frozen"]):
        raise ValueError(f"{day} 发布记录、策略绑定或隔夜账本无法核对")
    return folder, ledger, previous, account, spec, reports


def prepare(day):
    folder, ledger, previous, account, spec, reports = archive(day)
    names = sorted(set(account["positions"]).union(*(r["candidates"] for r in reports)))
    batches = [dict(end=r["end"], cutoff=r["paper_cutoff"], rows={}) for r in reports]
    # 标的并集仅用于减少历史行情读取量，不向任一批次泄露将来的可交易名单。
    add_retained(folder, load_config(DEFAULT_CONFIG), spec, batches, names)
    trails = {}
    for r, b in zip(reports, batches, strict=True):
        rows = {}
        for row in r["results"]:
            symbol = row["symbol"]
            original = b["rows"].get(symbol)
            if not original or not row.get("available_at"):
                continue
            # 补算时采用整包接收时刻，原发布行采用逐条可见时刻，二者都须早于截止。
            cutoff = datetime.fromisoformat(b["cutoff"])
            if (original["available_at"] > cutoff or datetime.fromisoformat(row["available_at"]) > cutoff
                    or original["close"] != row["close"] or original["stop_long"] != row["stop_long"]):
                continue
            rows[symbol] = original["trail_long"]
        trails[r["end"]] = rows
    if names and not any(trails.values()):
        raise ValueError(f"{day} 未能核验任何移动保护价")
    cutoffs = {datetime.fromisoformat(r["end"]): min(datetime.fromisoformat(r["published_at"]),
                                                   datetime.fromisoformat(r["end"]) + MINUTE)
               for r in reports}
    bars = visible_minutes(folder, load, cutoffs, {})
    minutes = {end.isoformat(): {s: [bar.open, bar.high, bar.low, bar.close, bar.volume]
                                 for s, bar in data.items() if s in names}
               for end, data in bars.items()}
    frozen = dict(day=day, binding=digest([ledger, previous, spec, reports]), trails=trails,
                  minutes=minutes)
    atomic_json(CACHE / f"{day}.json", dict(data=frozen, digest=digest(frozen)))
    print(day, "冻结", len(names), "个标的", len(reports), "批", len(minutes), "分钟", flush=True)


def inputs(day):
    folder, ledger, previous, account, spec, reports = archive(day)
    saved = load(CACHE / f"{day}.json")
    data = saved["data"]
    if (data["day"] != day or not any(data["trails"].values()) or saved["digest"] != digest(data)
            or data["binding"] != digest([ledger, previous, spec, reports])):
        raise ValueError(f"{day} 归档已改变，请重新生成分配研究输入")
    return ledger, previous, account, reports, data


def arguments(description, *, prepare_only=False):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    if prepare_only:
        parser.add_argument("--workers", type=int, default=3, choices=range(1, 9))
    else:
        parser.add_argument("--pricing", choices=("signal", "next"), default="signal")
    args = parser.parse_args()
    sessions = list(xnys_sessions(args.start, args.end).values())
    if not sessions:
        parser.error("没有交易日")
    return args, sessions


if __name__ == "__main__":
    args, sessions = arguments(__doc__, prepare_only=True)
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        list(pool.map(prepare, [str(s.date) for s in sessions]))
