"""持仓对照的补充输入。只读本地盘前名单、推送和已发布的指数决策。"""

from dataclasses import asdict, replace
from datetime import datetime, timezone
from hashlib import sha256

from ...engine.shadow import unpack
from ...market import MINUTE
from ...paths import DIRECTORY
from ...strategy.market_filter import weak
from ...strategy.universe import Selection
from ..entry.entry_quotes import load
from ..entry.timing_study import _run_chunk
from .short_regimes import benchmarks


def legacy_selection(folder, spec, session, config):
    """首版只有名单，逐批核对原决策的选股明细，禁止把当天结果当作选股条件。"""
    reports = [load(f) for f in sorted((folder / "decisions").glob("*.json"))]
    names = spec["symbols"]
    if (not reports or len(set(names)) != 40 or spec["day"] != str(session.date)
            or spec["benchmark"] != config.universe.benchmark
            or {config.universe.benchmark, config.universe.comparison}.intersection(names)
            or datetime.fromisoformat(spec["cutoff"]) >= session.open
            or any(r["config_hash"] != spec["config"]
                   or [row["symbol"] for row in r["selected"]] != names for r in reports)):
        raise ValueError("早期冻结池或配置无法核对")
    return dict(spec, selected=reports[0]["selected"])


def legacy_feed(path):
    packet = load(path)
    if "audit" not in packet:
        packet["audit"] = [{"source": "legacy_unknown"} for _ in packet["rows"]]
    return packet


def legacy_study(folder, spec, config, *, momentum=False, subset=None):
    """旧推送没有逐条来源审计，统一在整包实际接收后才可用。"""
    reports = [load(f) for f in sorted((folder / "decisions").glob("*.json"))]
    cutoffs = [(datetime.fromisoformat(r["end"]), datetime.fromisoformat(r["paper_cutoff"]))
               for r in reports]
    feed = []
    for path in sorted((folder / "feed").glob("*.json")):
        packet = legacy_feed(path)
        received = datetime.fromisoformat(packet["at"])
        for raw, audit in zip(packet["rows"], packet["audit"], strict=True):
            obs = unpack(raw)
            if obs.available_at > received:
                raise ValueError("早期行情含未来观测")
            bar = replace(obs.bar, available_at=received) if obs.bar else None
            feed.append(replace(obs, source=audit["source"], available_at=received, bar=bar))
    profile = config.fixed_baseline().model_copy(update={"allow_short": True, "dual_index_pause": False})
    symbols = [s for s in spec["symbols"] if subset is None or s in subset]
    if subset is not None:
        feed = [r for r in feed if r.symbol in subset or r.symbol == config.universe.benchmark]
    rows = _run_chunk((folder, profile, spec, symbols, feed, cutoffs, True,
                       False, False, False, True, momentum))
    return rows, reports


def legacy_indices(session, data):
    """早期未订阅 QQQ。仅在旧池对照中读取本地历史指数，滞后一整根，另记来源。"""
    prices, audit = {}, {}
    for key in ("spy", "qqq"):
        for path in sorted(DIRECTORY.glob(f"*/Min_15/{key.upper()}.US-*.json")):
            if path.parents[1].name <= data["day"]:
                continue
            saved = load(path)
            rows = saved["rows"] if isinstance(saved, dict) else saved
            intervals = {datetime.fromtimestamp(r[0], timezone.utc): r for r in rows
                         if session.open.timestamp() <= r[0] < session.close.timestamp()}
            if session.open in intervals:
                prices[key] = intervals
                audit[key] = dict(source="historical_15m", shard=path.name,
                                  snapshot=path.parents[1].name, sha256=sha256(path.read_bytes()).hexdigest())
                break
        if key not in prices:
            raise ValueError("旧池对照缺少完整的基准历史")
    states = {}
    for batch in data["batches"]:
        end = datetime.fromisoformat(batch["end"])
        start = end - 30 * MINUTE
        flags = []
        if start >= session.open:
            for series in prices.values():
                if start not in series:
                    raise ValueError("旧池对照缺少上一根指数线")
                row = series[start]
                flags.append(weak(series[session.open][1], row[1], row[4]))
        states[end] = dict(ready=bool(flags), joint=bool(flags) and all(flags))
    return states, audit


def published_state(session, batch, report):
    """对照实际发布时钟，只接受上一根已闭合指数线，首批不沿用昨天。"""
    end = datetime.fromisoformat(batch["end"])
    cutoff = datetime.fromisoformat(batch["cutoff"])
    previous = (end - 15 * MINUTE).isoformat() if end > session.open + 15 * MINUTE else None
    if (report["end"] != batch["end"] or report["paper_cutoff"] != batch["cutoff"]
            or report["published_at"] != batch["published_at"]):
        raise ValueError("历史批次时钟不一致")
    state = report.get("dual_index")
    if not state:
        if batch["rows"] or report["candidates"]:
            raise ValueError("有效评分缺少已发布的指数状态")
        return dict(ready=False, joint=False)
    if state["previous_end"] != previous:
        raise ValueError("指数状态与历史决策时间不一致")
    flags = {}
    for key in ("spy", "qqq"):
        item = state["indices"][key.upper() + ".US"]
        flags[key] = None
        if item is None:
            continue
        available = datetime.fromisoformat(item["available_at"])
        if not previous or not datetime.fromisoformat(previous) <= available <= cutoff:
            raise ValueError("指数行情在决策时不可见")
        flags[key] = weak(item["day_open"], item["previous_open"], item["previous_close"])
    ready = all(v is not None for v in flags.values())
    joint = ready and all(flags.values())
    if ready != state["ready"] or joint != state["paused"]:
        raise ValueError("指数状态与已发布的暂停信号不符")
    return dict(**flags, ready=ready, joint=joint)


def add_retained(folder, config, spec, batches, symbols):
    """池外持仓按原时钟预热和重算。只补退出所需的行，不改变冻结池或入场资格。"""
    profile = config.fixed_baseline().model_copy(update={"dual_index_pause": False})
    selected = [asdict(Selection(s, None, None, 0, "")) for s in symbols]
    names = {*symbols, config.universe.benchmark}
    observations = []
    for path in sorted((folder / "feed").glob("*.json")):
        data = load(path)
        received = datetime.fromisoformat(data["at"])
        for raw, audit in zip(data["rows"], data["audit"], strict=True):
            if raw[0] not in names:
                continue
            obs = unpack(raw)
            if obs.available_at > received:
                raise ValueError("池外持仓接收批次含未来行情")
            bar = replace(obs.bar, available_at=received) if obs.bar else None
            observations.append(replace(obs, source=audit["source"], available_at=received, bar=bar))
    by_end = {datetime.fromisoformat(b["end"]): b for b in batches}
    cutoffs = [(end, datetime.fromisoformat(b["cutoff"])) for end, b in by_end.items()]
    rows = _run_chunk((folder, profile, dict(spec, selected=selected), symbols, observations, cutoffs, True))
    for row in rows:
        group = by_end[row["end"]]["rows"]
        if row["symbol"] in group or row["symbol"] not in symbols:
            raise ValueError("不能覆盖盘前股票池")
        group[row["symbol"]] = dict(row, candidate=False, entry_side="long")


def exclude_expired(data):
    """与长桥 reserve_batch 一致，过期批次只用于指标预热，不补发信号或调整止损。"""
    expired = [b["end"] for b in data["batches"]
               if datetime.fromisoformat(b["published_at"]) >= datetime.fromisoformat(b["end"]) + MINUTE]
    data["batches"] = [b for b in data["batches"] if b["end"] not in expired]
    return expired


def prepare(config, days, *, before_expiry=None):
    states, audit = {}, {}
    for session, data in days:
        folder = DIRECTORY / data["day"]
        spec = load(folder / "selection.json")
        extra = sorted(set(spec.get("retained", ())) - set(data["pool"]))
        if extra:
            add_retained(folder, config, spec, data["batches"], extra)
        unavailable = 0
        if data.get("legacy_feed"):
            values, source = legacy_indices(session, data)
        elif spec.get("dual_index_pause"):
            reports = [load(path) for path in sorted((folder / "decisions").glob("*.json"))]
            # 盘中程序尚未消费的推送不能靠事后重算复活，池外持仓同样适用。
            for b, report in zip(data["batches"], reports, strict=True):
                visible = {r["symbol"] for r in report["results"] if r.get("available_at")}
                unavailable += len(b["rows"].keys() - visible)
                b["rows"] = {s: r for s, r in b["rows"].items() if s in visible}
            values = {datetime.fromisoformat(b["end"]): published_state(session, b, r)
                      for b, r in zip(data["batches"], reports, strict=True)}
            source = "published"
        else:
            values, source = benchmarks(session, data)
        states.update(values)
        if before_expiry:
            # 只允许已发布的可见行进入短窗，迟发批次用于预热，不产生订单。
            before_expiry(session, data["batches"])
        expired = exclude_expired(data)
        data["expired_count"] = len(expired)
        audit[data["day"]] = dict(benchmarks=source, retained=extra, binding=data["binding"],
                                  unavailable=unavailable, expired=expired)
    return states, audit
