"""为多空对照重建盘中已发布批次。只读历史行情，独立缓存双向保护价和目标。"""

from collections import defaultdict
from datetime import datetime
from hashlib import sha256
from math import isfinite

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ....market_data import buckets
from ...engine.replay import digest
from ...market import MINUTE
from ...paths import DIRECTORY, ROOT
from ..entry.entry_execution import GRACE
from ..entry.entry_quotes import load, validate
from ..entry.timing_study import study


OUTPUT = ROOT / "resources" / "direction-study"


def fingerprint(folder, config, *, trend=False):
    # 盘前快照、分钟记录、历史预热或计算逻辑改变后不能沿用旧的研究快照。
    h = sha256(config.config_hash().encode())
    for group in ("selection.json", "decisions/*.json", "feed/*.json", "Min_15/*.json"):
        for path in sorted(folder.glob(group)):
            h.update(path.name.encode())
            h.update(sha256(path.read_bytes()).digest())
    for group in ("strategy/*.py", "data/events.py", "broker/signals.py", "studies/entry/timing_study.py"):
        for path in sorted(ROOT.glob(group)):
            h.update(path.read_bytes())
    if trend:
        source = (ROOT / "studies/spread/trend_scores.py").read_bytes()
        return sha256(h.hexdigest().encode() + source).hexdigest()
    return h.hexdigest()


def validate_row(row, end, cutoff, config):
    if (datetime.fromisoformat(row["end"]) != end or datetime.fromisoformat(row["available_at"]) > cutoff
            or row["htf_end"] and datetime.fromisoformat(row["htf_end"]) > end - 15 * MINUTE
            or row["target_confirmed"] and datetime.fromisoformat(row["target_confirmed"]) > cutoff):
        raise ValueError("方向研究引用了决策时不可见的数据")
    if not row["candidate"]:
        return
    side = row["entry_side"]
    sign = {"long": 1, "short": -1}[side]
    fields = ("spread", "score_long", "score_short", "close", "rvol",
              "rr_" + side, "stop_" + side, "target_" + side)
    if (any(row[k] is None or not isfinite(row[k]) for k in fields)
            or row["benchmark_end"] != row["end"] or not row["target_confirmed"]
            or not row["htf_end"] or row["spread"] != row["score_long"] - row["score_short"]
            or sign * row["spread"] <= config.spread.entry_above
            or row["rr_" + side] < config.min_rr
            or sign * (row["close"] - row["stop_" + side]) <= 0
            or sign * (row["target_" + side] - row["close"]) <= 0):
        raise ValueError("双向候选与正式分差规则不一致")


def rebuild(session, config, workers, refresh=False, *, cache=None, allow_expired=False, momentum=False):
    day = str(session.date)
    folder = DIRECTORY / day
    spec = load(folder / "selection.json")
    legacy = allow_expired and "selected" not in spec and len(spec["symbols"]) == 40
    if legacy:
        from .holding_data import legacy_selection

        spec = legacy_selection(folder, spec, session, config)
        names = set(spec["symbols"])
    else:
        names = validate(spec, session, config)
    if len(names) != len(spec["selected"]) or names != {r["symbol"] for r in spec["selected"]}:
        raise ValueError("盘前选股明细与股票池不一致")
    path = (cache or OUTPUT) / f"{day}.json"
    # 持仓研究允许核对迟发批次，但必须隔离缓存，避免旧研究把过期信号用于成交。
    if allow_expired and any(
        datetime.fromisoformat(r["published_at"]) >= datetime.fromisoformat(r["end"]) + MINUTE
        for r in map(load, sorted((folder / "decisions").glob("*.json")))
    ):
        path = path.parent / "holding-delayed" / path.name
    binding = fingerprint(folder, config, trend=momentum == "trend")
    if path.is_file() and not refresh:
        saved = load(path)
        if saved["digest"] != digest(saved["data"]):
            raise ValueError("方向缓存校验失败")
        if saved["data"]["binding"] == binding:
            for batch in saved["data"]["batches"]:
                end, cutoff = (datetime.fromisoformat(batch[k]) for k in ("end", "cutoff"))
                for row in batch["rows"].values():
                    validate_row(row, end, cutoff, config)
            return saved["data"]
    print(f"{day} 重建 {len(names)} 只股票和 SPY 的双向分差及保护价", flush=True)
    if legacy:
        from .holding_data import legacy_study

        raw, reports = legacy_study(folder, spec, config, momentum=momentum)
    else:
        raw, _, reports = study(folder, workers, confirmed_only=True, directional=True,
                                profile=config, momentum=momentum)
    groups = defaultdict(dict)
    for row in raw:
        group = groups[row["end"]]
        symbol = row["symbol"]
        if symbol not in names or symbol in group:
            raise ValueError("方向研究标的重复或不在盘前名单")
        group[symbol] = {k: None if isinstance(v, float) and not isfinite(v)
                         else v.isoformat() if isinstance(v, datetime) else v for k, v in row.items()}
    ends = [end for _, end, _ in buckets(session, 15) if end < session.close]
    batches = []
    for end, report in zip(ends[:len(reports)], reports, strict=True):
        cutoff = datetime.fromisoformat(report["paper_cutoff"])
        published = datetime.fromisoformat(report["published_at"])
        deadline = end + (15 if allow_expired else 1) * MINUTE
        if (report["end"] != end.isoformat() or not end <= cutoff <= end + GRACE
                or not cutoff <= published < deadline):
            raise ValueError("历史发布批次不连续或时钟错误")
        rows = groups.pop(end, {})
        for row in rows.values():
            validate_row(row, end, cutoff, config)
        batches.append(dict(end=end.isoformat(), cutoff=cutoff.isoformat(),
                            published_at=published.isoformat(), rows=rows))
    if groups or not raw:
        raise ValueError("没有评分或含未发布的信号")
    data = dict(binding=binding, day=day, pool=sorted(names), expected=len(ends), batches=batches)
    if legacy:
        data["legacy_feed"] = True
    if binding != fingerprint(folder, config, trend=momentum == "trend"):
        raise ValueError("运行时数据发生变化，请重新生成")
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(path, dict(data=data, digest=digest(data)))
    return data
