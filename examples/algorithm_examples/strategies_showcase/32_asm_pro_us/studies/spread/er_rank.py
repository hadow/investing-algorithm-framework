"""ER 排名周期与权重研究。历史筛选和新交易日复核严格分离。"""

from collections import Counter, deque
from datetime import date, datetime, timedelta
from functools import partial
import json
from math import isfinite

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ...engine.replay import digest, encode
from ...market import MINUTE, xnys_sessions
from ...paths import DIRECTORY
from ..entry.entry_quotes import load
from . import momentum
from .direction_data import OUTPUT
from .directions import SLIPPAGE, simulate
from .execution_study import execution_inputs, validate_profile, verify_baseline
from .trend_rank import RankArm, aggregate, weighted_order
from .trend_scores import efficiency
from .trend_study import measure_day, stability


START = date(2026, 12, 14)
CUTOFF = date(2026, 12, 24)
PERIODS = ("er4", "er6", "er8", "adaptive", "m5_er12")
WEIGHTS = {"10": (1, 10), "20": (1, 5), "third": (1, 3)}
TRIALS = {f"{p}_{w}": (p, *ratio) for p in PERIODS for w, ratio in WEIGHTS.items()}
EARLY = 120 * MINUTE
MIN_DAYS = 5


def plan(config, sessions, oos):
    """样本外只能从训练截止后的首个交易日起算，不可指定胜者或跳过不利日期。"""
    validate_profile(config)
    if not oos:
        if sessions[-1].date > CUTOFF:
            raise ValueError("新增交易日须使用 --er-oos，禁止并入原有筛选样本")
        return None
    first = min(xnys_sessions(CUTOFF + timedelta(days=1), CUTOFF + timedelta(days=14)))
    if sessions[0].date != first:
        raise ValueError(f"样本外区间必须从 {first} 开始")
    reference = load(OUTPUT / f"{START}_{CUTOFF}_er_rank.json")
    locked = reference["selection"]
    if (locked["mode"] not in TRIALS or reference["config"] != config.config_hash()
            or locked["protocol"] != protocol(config) or reference["phase"] != "research"
            or [r["day"] for r in reference["coverage"]] != [str(d) for d in xnys_sessions(START, CUTOFF)]
            or locked != select(reference["stability"], config)):
        raise ValueError("样本内研究范围、配置或冻结选型不符")
    return locked


def check_archives(sessions):
    missing = []
    for session in sessions:
        folder = DIRECTORY / str(session.date)
        if (not (folder / "selection.json").is_file() or not any((folder / "decisions").glob("*.json"))
                or not any((folder / "feed").glob("*.json"))):
            missing.append(str(session.date))
    if missing:
        raise ValueError("样本外验证待补齐盘前名单、决策与分钟归档：" + "、".join(missing))


def modes_for(locked):
    if locked is None:
        return ("A", *TRIALS)
    # 自适应等权组作为早盘覆盖对照，不利用验证期收益重新选型。
    return tuple(dict.fromkeys(("A", locked["mode"], "adaptive_third")))


def protocol(config):
    return digest(dict(config=config.config_hash(), trials=TRIALS, start=str(START),
                       cutoff=str(CUTOFF), min_days=MIN_DAYS, version=1))


def select(metrics, config):
    # 没有方案通过时，只冻结平均净额最高的一组作探索性观察，不能据此批准上线。
    passed = [m for m in TRIALS if metrics[m]["qualified"]]
    best = max(passed or TRIALS, key=lambda m: metrics[m]["mean_net"])
    return dict(mode=best, qualified=bool(passed), protocol=protocol(config))


def rank(ranked, mode):
    if mode == "A":
        return ranked
    factor, a, b = TRIALS[mode]
    return weighted_order(ranked, [r["er"][factor] for r in ranked], a, b)


def signal_windows(session, batches):
    """日内已闭合收盘序列。按缺口重启，第一根收盘不与前一日收盘做差。"""
    previous = {}
    last_end = session.open
    for batch in batches:
        end, cutoff = (datetime.fromisoformat(batch[k]) for k in ("end", "cutoff"))
        if (not last_end < end < session.close or cutoff < end
                or (end - session.open) % (15 * MINUTE)):
            raise ValueError("ER 决策时钟无效")
        last_end = end
        for s, row in batch["rows"].items():
            if "long_ready" not in row:
                continue
            if (datetime.fromisoformat(row["available_at"]) > cutoff or row["end"] != batch["end"]
                    or row["symbol"] != s or not isfinite(row["close"]) or row["close"] <= 0):
                raise ValueError("ER 收盘价在决策时不可用")
            last, window = previous.get(s, (None, None))
            if last != end - 15 * MINUTE:
                window = deque(maxlen=9)
            window.append(row["close"])
            previous[s] = end, window
            closes = list(window)
            factors = {f"er{n}": efficiency(closes[-n-1:]) if len(closes) > n else None
                       for n in (4, 6, 8)}
            n = len(closes) - 1
            factors.update(adaptive=efficiency(closes) if n >= 3 else None,
                           length=n if n >= 3 else None)
            batch["rows"][s] = dict(row, er=factors)


def five_minute(session, end, symbol, inputs):
    """12 次变化要求 13 根完整的五分钟线。缺失、迟到或当时已知的修订都不插值。"""
    cutoffs, bars, revisions = inputs
    cutoff = cutoffs[end]
    start = end - 65 * MINUTE
    if start < session.open or end > session.close or (end - session.open) % (5 * MINUTE):
        return None
    closes = []
    for i in range(1, 66):
        stamp = start + i * MINUTE
        bar = bars.get(stamp, {}).get(symbol)
        changed = revisions.get((stamp, symbol))
        if (not bar or bar.symbol != symbol or bar.end != stamp or bar.start != stamp - MINUTE
                or bar.available_at > cutoff or changed and changed <= cutoff):
            return None
        if not i % 5:
            closes.append(bar.close)
    return efficiency(closes)


def add_inputs(session, data, inputs, states, counts):
    """五分钟因子只用当前截止前可见的分钟，不改变正式十五分钟决策频率。"""
    for batch in data["batches"]:
        end = datetime.fromisoformat(batch["end"])
        state = states[end]
        if end >= session.close - 15 * MINUTE or state["ready"] and state["joint"]:
            continue
        for symbol, row in batch["rows"].items():
            if not row["candidate"]:
                continue
            values = row["er"]
            values["m5_er12"] = five_minute(session, end, symbol, inputs)
            for scope in ("all", "early" if end <= session.open + EARLY else "later"):
                bucket = counts[scope]
                bucket["signals"] += 1
                bucket.update(k for k in PERIODS if values[k] is not None)
                if values["length"]:
                    bucket[f"adaptive_{values['length']}"] += 1


def check_er8(report, old):
    """对齐上一轮等权 ER8，避免周期、并列或持仓路径发生隐性偏移。"""
    checked = 0
    if report["config"] != old["config"]:
        raise ValueError("ER8 参考配置不符")
    for seg, ref in zip(report["segments"], old["segments"], strict=True):
        for slip in map(str, SLIPPAGE):
            arm, original = seg[slip]["er8_third"], ref[slip]["er"]
            for key in ("fills", "daily", "net", "fees", "max_drawdown", "mean_capital_used"):
                if arm[key] != original[key]:
                    raise ValueError(f"未复现已归档的 ER8，检查 {slip} bp 的 {key}")
            checked += 1
    return checked


def validation(report, locked):
    if locked is None:
        return "pending_new_sessions"
    if not locked["qualified"]:
        return "exploratory_only"
    if sum(c["full"] for c in report["coverage"]) < MIN_DAYS:
        return "insufficient_days"
    return "passed" if report["stability"][locked["mode"]]["qualified"] else "failed"


def compare(config, days, locked, reference=None):
    modes = modes_for(locked)
    days, states, audit = execution_inputs(config, days, before_expiry=signal_windows)
    batches = {s.date: data["batches"] for s, data in days}
    labels, anchors = {}, {}
    counts = {k: Counter() for k in ("all", "early", "later")}

    def accounts(cfg):
        return {str(s): {m: RankArm(cfg, s, states, m, ranker=rank) for m in modes} for s in SLIPPAGE}

    def measure(session, bars):
        measure_day(session, batches[session.date], bars, states, labels, anchors)

    report = simulate(config, days, factory=accounts, pairing=partial(momentum.paired, modes=modes),
                      prepare_inputs=partial(add_inputs, states=states, counts=counts), after_day=measure)
    totals = aggregate(report["segments"], anchors, labels, config.risk.initial_cash_usd, modes=modes)
    if totals["0"]["A"]["signals"] != counts["all"]["signals"]:
        raise ValueError("排名覆盖分母与正式候选数不一致")
    report.update(inputs=audit, totals=totals, availability=counts, phase="oos" if locked else "research",
                  cohort=dict(first=len(anchors), complete=sum(r["strong"] is not None for r in anchors.values()),
                              strong=sum(bool(r["strong"]) for r in anchors.values())),
                  verified_accounts=verify_baseline(report, reference, baseline="A") if reference else 0)
    stem = f"{days[0][0].date}_{days[-1][0].date}"
    old = OUTPUT / f"{stem}_trend_rank.json"
    report["verified_er8"] = check_er8(report, load(old)) if not locked and old.exists() else 0
    metrics = report["stability"] = stability(report, modes=modes)
    report["selection"] = locked or select(metrics, config)
    report["validation"] = validation(report, locked)
    target = OUTPUT / f"{stem}_er_{'oos' if locked else 'rank'}.json"
    atomic_json(target, json.loads(encode(report)))
    print("因子覆盖", counts)
    print("0、5、10 bp 净收益 / 最差段回撤，三档均值及稳定性")
    for m in modes:
        print(m, "  ".join(f"{g[m]['net']:+.2f} / {g[m]['worst_drawdown']:.3%}" for g in totals.values()),
              f"{metrics[m]['mean_net']:+.2f}", metrics[m]["qualified"])
    print("冻结方案", report["selection"]["mode"], report["validation"], target)
    return report
