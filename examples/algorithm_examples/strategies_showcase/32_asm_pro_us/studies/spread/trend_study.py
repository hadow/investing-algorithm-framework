"""七组趋势分差共用 RSI65、退出、入场撮合与资金管理。只读本地历史。"""

from datetime import datetime
from functools import partial
import json
from math import isfinite
from statistics import fmean, median

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ...engine.replay import digest, encode
from ...market import MINUTE
from ..entry.entry_quotes import load
from . import momentum
from .direction_data import OUTPUT
from .directions import SLIPPAGE, simulate
from .execution_study import validate_profile, verify_baseline
from .holding_data import prepare
from .trend_scores import MODES


def candidates(row, threshold):
    """先计算七组独立的资格，报价事件取并集。保留池外退出行。"""
    values = row.get("entry_spreads", {})
    if "long_ready" in row and (set(values) != set(MODES) or any(
            x is not None and not isfinite(x) for x in values.values())):
        raise ValueError("趋势分差缓存缺失或无效")
    variants = [m for m, value in values.items() if row.get("long_ready")
                and value is not None and value > threshold]
    return dict(row, candidate=bool(variants), entry_side="long", variants=variants)


def verify_rows(days, reference):
    """对齐旧动量研究的全池记录，连未成交、未过门槛及缺值行也要一致。"""
    checked = 0
    for _, data in days:
        day = data["day"]
        audit = reference["inputs"][day]
        root = OUTPUT / "momentum"
        if audit["expired"]:
            root /= "holding-delayed"
        cache = load(root / f"{day}.json")
        previous = cache["data"]
        if (digest(previous) != cache["digest"] or previous["binding"] != audit["binding"]
                or previous["day"] != day or previous["pool"] != data["pool"]):
            raise ValueError("历史 RSI65 参考缓存与封存报告不一致")
        for batch, old in zip(data["batches"], previous["batches"], strict=True):
            if (any(batch[k] != old[k] for k in ("end", "cutoff", "published_at"))
                    or batch["rows"].keys() != old["rows"].keys()):
                raise ValueError("趋势与动量对照的历史批次不一致")
            for symbol, row in batch["rows"].items():
                ref = old["rows"][symbol]
                if (row["entry_spreads"]["A"] != ref["entry_spreads"]["B"]
                        or any(row[k] != v for k, v in ref.items() if k not in ("entry_spreads", "exhaustion"))):
                    raise ValueError(f"{symbol} {batch['end']} 的 RSI65、退出或保护价不一致")
                checked += 1
    return checked


def select(row, mode):
    # 退出始终由 score_long - score_short 判断，排名使用本组分差和上一批变化。
    return dict(row, candidate=mode in row["variants"],
                spread=row.get("entry_spreads", {}).get(mode, row["spread"]))


class TrendArm(momentum.EntryScoreArm):
    select_row = staticmethod(select)

    def result(self):
        result = super().result()
        if self.execution.slip == 0:
            result["locations"] = [
                dict(signal=b["end"].isoformat(), symbol=s, vwap=f["vwap"], opening=f["opening"])
                for b in self.rank.batches for s, f in b["factors"].items()
            ]
        return result


def measure_day(session, batches, bars, states, labels, anchors):
    """账户封账后标记每只股票当日首次可交易信号，避免同一段上涨重复计数。"""
    observed = momentum.forward(session, batches, bars)
    labels.update(observed)
    origins = {}
    for batch in batches:
        stamp = batch["end"]
        end = datetime.fromisoformat(stamp)
        state = states[end]
        if end >= session.close - 15 * MINUTE or state["ready"] and state["joint"]:
            continue
        for symbol, row in batch["rows"].items():
            if not row["candidate"]:
                continue
            if symbol not in origins:
                origins[symbol] = end
                path = observed[stamp, symbol]
                strong = None
                if 30 in path and 60 in path:
                    first = bars[end + MINUTE][symbol].close
                    strong = path[30]["price"] > first and path[60]["price"] >= first * 1.005
                anchors[stamp, symbol] = dict(strong=strong, signals={})
            initial = origins[symbol]
            delay = (end - initial) // MINUTE
            if delay <= 30:
                for mode in row["variants"]:
                    anchors[initial.isoformat(), symbol]["signals"].setdefault(mode, delay)


def diagnostics(segments, anchors):
    complete = [r for r in anchors.values() if r["strong"] is not None]
    strong = [r for r in complete if r["strong"]]
    result = {}
    for mode in MODES:
        delays = [r["signals"][mode] for r in strong if mode in r["signals"]]
        initial = [r for r in complete if r["signals"].get(mode) == 0]
        arms = [seg["0"][mode] for seg in segments]
        locations = {(p["signal"], p["symbol"]): p for arm in arms for p in arm["locations"]}
        fills = [f for arm in arms for f in arm["fills"]]
        trades = {(f["signal_at"], f["symbol"]) for f in fills}
        captured = sum(key in trades for key, r in anchors.items() if r["strong"])
        metrics = {}
        for field in ("vwap", "opening"):
            bp = []
            for f in fills:
                ref = locations[f["signal_at"], f["symbol"]][field]
                if ref:
                    bp.append(10000 * (f["value"] / f["shares"] / ref - 1))
            metrics[field] = dict(n=len(bp), mean_bp=fmean(bp) if bp else None,
                                  median_bp=median(bp) if bp else None)
        result[mode] = dict(anchors=len(anchors), complete=len(complete), strong=len(strong),
                            start=len(initial), strong_start=delays.count(0),
                            strong_filled=captured,
                            by_30=len(delays), delay_minutes=fmean(delays) if delays else None,
                            **metrics)
    return result


def distribution(days, threshold):
    """只比较同一批具备其他入场条件且七组均可评分的股票，检查分差尺度漂移。"""
    sample = [r["entry_spreads"] for _, day in days for batch in day["batches"]
              for r in batch["rows"].values() if r.get("long_ready")
              and all(v is not None for v in r["entry_spreads"].values())]
    result = {}
    for mode in MODES:
        values = [x[mode] for x in sample]
        result[mode] = dict(n=len(values), median=median(values) if values else None,
                            above=sum(x > threshold for x in values),
                            added=sum(x[mode] > threshold >= x["A"] for x in sample),
                            dropped=sum(x["A"] > threshold >= x[mode] for x in sample))
    return result


def stability(report, *, modes=MODES):
    """先确定相对 A 的准入条件，再按三档等权净额排序。无稳定改善时保留 A。"""
    result = {}
    for mode in modes:
        values = [g[mode] for g in report["totals"].values()]
        delta = [g[mode]["net"] - g["A"]["net"] for g in report["totals"].values()]
        drawdown = [g[mode]["worst_drawdown"] - g["A"]["worst_drawdown"]
                    for g in report["totals"].values()]
        paired = [g[mode]["without_best"] for g in report["paired"].values()]
        ex_day = fmean(paired) if all(d is not None for d in paired) else None
        ex_name = fmean(v["delta_without_best_symbol"] for v in values)
        result[mode] = dict(
            mean_net=fmean(v["net"] for v in values), mean_delta=fmean(delta),
            mean_drawdown_delta=fmean(drawdown), without_best_day=ex_day, without_best_symbol=ex_name,
            qualified=(sum(d > 0 for d in delta) >= 2 and fmean(delta) > 0 and fmean(drawdown) <= 0
                       and ex_day is not None and ex_day > 0 and ex_name > 0))
    return result


def compare(config, days):
    validate_profile(config)
    stem = f"{days[0][0].date}_{days[-1][0].date}"
    reference = OUTPUT / f"{stem}_momentum.json"
    previous = load(reference) if reference.is_file() else None
    if previous and previous["config"] != config.original_momentum().config_hash():
        raise ValueError("动量基准配置不一致")
    verified = verify_rows(days, previous) if previous else 0
    print(f"历史 RSI65 逐行核验 {verified} 条", flush=True)
    days = [(s, dict(d, batches=[dict(b, rows=dict(b["rows"])) for b in d["batches"]]))
            for s, d in days]
    states, audit = prepare(config, days)
    batches = {}
    for session, data in days:
        batches[session.date] = data["batches"]
        for batch in data["batches"]:
            batch["rows"] = {s: candidates(r, config.spread.entry_above) for s, r in batch["rows"].items()}
    labels, anchors = {}, {}

    def measure(session, bars):
        measure_day(session, batches[session.date], bars, states, labels, anchors)

    def accounts(cfg):
        return {str(slip): {m: TrendArm(cfg, slip, states, m) for m in MODES} for slip in SLIPPAGE}

    report = simulate(config, days, factory=accounts, pairing=partial(momentum.paired, modes=MODES),
                      after_day=measure)
    report.update(inputs=audit, totals=momentum.aggregate(report["segments"], labels, modes=MODES),
                  distribution=distribution(days, config.spread.entry_above),
                  entry_changes=momentum.compare_entries(report["segments"], labels, modes=MODES),
                  diagnostics=diagnostics(report["segments"], anchors))
    report["stability"] = stability(report)
    report["verified_rows"] = verified
    report["verified_accounts"] = verify_baseline(report, previous, baseline="A") if previous else 0
    target = OUTPUT / f"{stem}_trend_score.json"
    atomic_json(target, json.loads(encode(report)))
    print("0、5、10 bp 分段净收益 / 最差段回撤 / 开仓，稳定性筛选")
    for mode in MODES:
        print(mode, "  ".join(f"{r['net']:+.2f} / {r['worst_drawdown']:.3%} / {r['entries']}"
                              for r in (g[mode] for g in report["totals"].values())),
              report["stability"][mode]["qualified"])
    print("趋势评分报告", target)
    return report
