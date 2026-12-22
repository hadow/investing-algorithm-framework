"""美股分差研究。按正式评分的预热历史逐项递推，保留原始分值和发布时钟。"""

from collections import defaultdict
from datetime import datetime
from hashlib import sha256
import json
from math import isclose, isfinite

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ....market_data import buckets
from ..entry.entry_execution import GRACE
from ..entry.entry_quotes import OUTPUT as QUOTES, load, validate
from ...strategy.indicators import EMA, SIDES
from ...market import MINUTE
from ...paths import DIRECTORY, ROOT
from ...engine.replay import encode
from ...strategy.signals import Scores
from ..entry.timing_study import study


OUTPUT = ROOT / "resources" / "spread-study"
FACTORS = ("trend", "momentum", "structure", "participation", "rr", "higher")


class FactorScores(Scores):
    def __init__(self, weights):
        super().__init__(weights)
        self.parts = {side: {k: EMA(3) for k in FACTORS} for side, _ in SIDES}
        total = sum(weights.model_dump().values())
        self.coeff = {k: .82 * v / total for k, v in weights.model_dump().items()}

    def update(self, row):
        super().update(row)
        # 缺值时与正式 EMA 同步跳过整个方向，不能让其中有效的分项单独前进。
        for side, _ in SIDES:
            if not isfinite(row["composite_" + side]):
                continue
            scale = row["regime_factor"]
            for k, w in self.coeff.items():
                name = "rr_score" if k == "rr" else k
                value = row[name if k == "participation" else name + "_" + side]
                self.parts[side][k].update(value * w * scale)
            self.parts[side]["higher"].update(row["htf_score_" + side] * .18 * scale)
        spread = row["score_long"] - row["score_short"]
        row["parts"] = None
        if isfinite(spread):
            parts = {k: self.parts["long"][k].value - self.parts["short"][k].value for k in FACTORS}
            parts["clamp"] = sum(d * (row["score_" + side] - self.smoothing[side].value)
                                 for side, d in SIDES)
            if not isclose(sum(parts.values()), spread, abs_tol=1e-9):
                raise ValueError("分项合计不能复原正式分差")
            row["parts"] = parts


def check_row(row, end, cutoff, config):
    if (datetime.fromisoformat(row["end"]) != end or datetime.fromisoformat(row["cutoff"]) != cutoff
            or datetime.fromisoformat(row["available_at"]) > cutoff
            or row["htf_end"] and datetime.fromisoformat(row["htf_end"]) > end - 15 * MINUTE):
        raise ValueError("分差因子引用了决策时不可见的数据")
    spread = row["spread"]
    if spread is not None:
        if (not isclose(sum(row["parts"].values()), spread, abs_tol=1e-9)
                or row["score_long"] - row["score_short"] != spread):
            raise ValueError("分差重建不一致")
    if row["candidate"] != bool(row["ready"] and spread is not None and spread > config.spread.entry_above):
        raise ValueError("原始入场条件无法复现")


def archive(session, config, workers, refresh):
    day = str(session.date)
    folder = DIRECTORY / day
    spec = load(folder / "selection.json")
    names = validate(spec, session, config)
    path = OUTPUT / f"{day}.json"
    if refresh or not path.exists():
        print(f"{day} 重建 {len(names)} 只美股的分差贡献", flush=True)
        rows, _, _ = study(folder, workers, confirmed_only=True, attribution=True)
        clean = [{k: None if isinstance(v, float) and not isfinite(v) else v for k, v in r.items()}
                 for r in rows]
        data = json.loads(encode(dict(config=config.config_hash(), source=spec["config"],
                                      pool=sorted(names), day=day, rows=clean)))
    else:
        saved = load(path)
        data = saved["data"]
        if saved["digest"] != sha256(encode(data).encode()).hexdigest():
            raise ValueError("分差缓存校验失败")
    if (data["config"] != config.config_hash() or data["source"] != spec["config"]
            or data["pool"] != sorted(names) or data["day"] != day):
        raise ValueError("分差缓存绑定错误，请使用 --refresh")
    groups = defaultdict(dict)
    for row in data["rows"]:
        group = groups[row["end"]]
        if row["symbol"] not in names or row["symbol"] in group:
            raise ValueError("股票重复或不在冻结池")
        group[row["symbol"]] = row
    reports = [load(p) for p in sorted((folder / "decisions").glob("*.json"))]
    ends = [e for _, e, _ in buckets(session, 15) if e < session.close]
    batches = []
    # 只允许尾部停采，盘中跳批或越界一律拒绝。缺失时段不能用后来取得的行情补算。
    for end, report in zip(ends[:len(reports)], reports, strict=True):
        cutoff = datetime.fromisoformat(report["paper_cutoff"])
        published = datetime.fromisoformat(report["published_at"])
        if (report["end"] != end.isoformat() or report["config_hash"] != spec["config"]
                or not end <= cutoff <= end + GRACE or not cutoff <= published < end + MINUTE):
            raise ValueError("决策批次不连续或时序错误")
        group = groups.pop(report["end"], {})
        for row in group.values():
            check_row(row, end, cutoff, config)
        batches.append(dict(end=report["end"], published_at=report["published_at"],
                            cutoff=report["paper_cutoff"], rows=list(group.values())))
    if groups or not data["rows"]:
        raise ValueError("缺少评分或存在未发布批次")
    # 若已有独立择价归档，基准的每个历史字段都必须保持一致。
    reference = QUOTES / day / "official.json"
    if reference.exists():
        prior = load(reference)
        if prior["config"] != config.config_hash() or prior["source_config"] != spec["config"]:
            raise ValueError("择价研究与分差研究配置不符")
        for b, old in zip(batches, prior["batches"], strict=True):
            current = {r["symbol"]: r for r in b["rows"]}
            if (b["end"] != old["end"] or b["published_at"] != old["published_at"]
                    or len(current) != len(old["rows"])
                    or any(current[r["symbol"]][k] != v for r in old["rows"] for k, v in r.items())):
                raise ValueError("分项计算改变了原始归档")
    if refresh or not path.exists():
        atomic_json(path, dict(data=data, digest=sha256(encode(data).encode()).hexdigest()))
    return dict(day=day, pool=sorted(names), expected=len(ends), batches=batches,
                config=config.config_hash(), capture_config=spec["config"])
