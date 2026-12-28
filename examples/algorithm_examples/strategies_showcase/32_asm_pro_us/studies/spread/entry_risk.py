"""固定入场参数与隔夜控制对照，只消费本地历史决策和决策后分钟行情。"""

from dataclasses import asdict, dataclass
from datetime import datetime
import json
from math import fsum

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ...engine.overnight import reduce_positions
from ...engine.replay import encode
from ...market import MINUTE
from ...strategy.intraday_rank import Ranking
from .direction_data import OUTPUT
from .directions import SLIPPAGE, simulate
from .entry_upgrade import EntryArm, eligible, profiles
from .short_regimes import benchmarks


@dataclass(frozen=True)
class Trial:
    spread: float = 12.0
    rr: float = 1.3
    pause: bool = False
    quality: bool = False
    overnight: str = "hold"

    def profile(self, base):
        return base.model_copy(update={
            "spread": base.spread.model_copy(update={"entry_above": self.spread}),
            "min_rr": self.rr, "dual_index_pause": self.pause,
        })


# 各单因素都从同一旧配置出发，保留现行配置作为参照。组合只在宽松门槛下测试。
TRIALS = dict(
    original=Trial(), spread=Trial(spread=16.0), rr=Trial(rr=1.5), pause=Trial(pause=True),
    current=Trial(spread=16.0, rr=1.5, pause=True), quality=Trial(quality=True),
    quality_pause=Trial(quality=True, pause=True),
    cutoff=Trial(overnight="cutoff"), single=Trial(overnight="single"),
    portfolio=Trial(overnight="portfolio"), caps=Trial(overnight="caps"),
    flat=Trial(overnight="flat"), quality_caps=Trial(quality=True, overnight="caps"),
    pause_caps=Trial(pause=True, overnight="caps"),
    quality_pause_caps=Trial(quality=True, pause=True, overnight="caps"),
)


LIMITS = {"single": (0.075, None), "portfolio": (None, 0.5),
          "caps": (0.075, 0.5), "flat": (0, None)}


class RiskArm(EntryArm):
    def __init__(self, base, slip, states, trial):
        super().__init__(trial.profile(base), slip, states)
        self.trial = trial
        if trial.quality:
            self.rank = Ranking("quality")
        self.reductions = []

    def decide(self, session, end, at, rows):
        policy = self.trial.overnight
        if policy == "hold" or end != session.close - 15 * MINUTE:
            return super().decide(session, end, at, rows)
        # 只在真实发布的最后一批触发。仍先处理正式退出，当批不再新增多仓。
        super().decide(session, end, at, {s: dict(r, candidate=False) for s, r in rows.items()})
        if policy == "cutoff":
            return
        self.reductions = reduce_positions(self.book, at, *LIMITS[policy])

    def finish_day(self):
        super().finish_day()
        mark = fsum(p.mark * p.shares for p in self.book.positions.values())
        self.daily[-1].update(exposure=mark, requested=sum(o.quantity for o in self.reductions),
                              reduced=sum(o.filled for o in self.reductions))
        self.reductions.clear()


def paired(independent, coverage):
    days = [d["results"] for d, status in zip(independent, coverage, strict=True) if status["full"]]
    output = {}
    for slip in map(str, SLIPPAGE):
        output[slip] = {}
        for name in TRIALS:
            delta = [d[slip][name]["net"] - d[slip]["original"]["net"] for d in days]
            output[slip][name] = dict(days=len(days), higher_net=sum(v > 0 for v in delta),
                                      net_delta=fsum(delta) if delta else None,
                                      lower_drawdown=sum(d[slip][name]["max_drawdown"] <
                                                         d[slip]["original"]["max_drawdown"] for d in days))
    return output


def assess(report):
    """完整连续段要求零滑点回撤严格下降，各档收益和回撤均不劣于原策略。"""
    complete = {c["day"] for c in report["coverage"] if c["full"]}
    segments = [seg for seg in report["segments"] if len(seg["0"]["original"]["daily"]) > 1
                and all(d["day"] in complete for d in seg["0"]["original"]["daily"])]
    accepted = []
    for name in TRIALS:
        if name in ("original", "current") or not segments:
            continue
        if all(arms[name]["net"] >= arms["original"]["net"]
               and arms[name]["max_drawdown"] <= arms["original"]["max_drawdown"]
               and (slip != "0" or arms[name]["max_drawdown"] < arms["original"]["max_drawdown"])
               for seg in segments for slip, arms in seg.items()) and all(
                   set(seg) == set(map(str, SLIPPAGE)) for seg in segments):
            accepted.append(name)
    return accepted


def compare(config, days):
    base = profiles(config)["original"]
    states, sources = {}, {}
    for session, data in days:
        values, sources[data["day"]] = benchmarks(session, data)
        for batch in data["batches"]:
            end = datetime.fromisoformat(batch["end"])
            state = values[end]
            state["candidates"] = {}
            for name, trial in TRIALS.items():
                rule = trial.profile(base)
                cutoff = trial.overnight != "hold" and end == session.close - 15 * MINUTE
                state["candidates"][name] = 0 if cutoff else sum(
                    eligible(rule, row, state) for row in batch["rows"].values())
        states.update(values)

    def accounts(cfg):
        return {str(slip): {name: RiskArm(cfg, slip, states, trial) for name, trial in TRIALS.items()}
                for slip in SLIPPAGE}

    result = simulate(base, days, factory=accounts, pairing=paired)
    result.update(benchmarks=sources, states={t.isoformat(): v for t, v in states.items()},
                  bindings={data["day"]: data["binding"] for _, data in days},
                  trials={name: asdict(trial) for name, trial in TRIALS.items()})
    result["accepted"] = assess(result)
    path = OUTPUT / f"{days[0][1]['day']}_{days[-1][1]['day']}_entry_risk.json"
    atomic_json(path, json.loads(encode(result)))
    for segment in result["segments"]:
        daily = segment["0"]["original"]["daily"]
        print(f"{daily[0]['day']} 至 {daily[-1]['day']}  净收益 USD / 最大回撤，依次为 0、5、10 bp")
        for name in TRIALS:
            cells = [f"{arms[name]['net']:+.2f} / {arms[name]['max_drawdown']:.3%}"
                     for arms in segment.values()]
            print(f"{name:20}  " + "  ".join(cells))
    print(f"完整连续段通过方案 {result['accepted']}，报告 {path}")
    return result
