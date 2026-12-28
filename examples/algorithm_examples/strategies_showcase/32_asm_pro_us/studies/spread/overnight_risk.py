"""隔夜风险五组对照。复用正式 RSI65 信号、分差退出、账本与分钟撮合。"""

from collections import Counter
import json
from math import fsum, isclose

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ...engine.execution import Execution
from ...engine.overnight import apply_limits
from ...engine.replay import encode
from ...market import MINUTE
from .allocation import AllocationArm
from .cash_reserve import contributions
from .direction_data import OUTPUT
from .directions import SLIPPAGE, simulate
from .execution_study import execution_inputs, verify_baseline
from .overnight_factors import CORRELATION, GROUP_LIMIT, MODES, STRESS_BUDGET, histories, targets
from .overnight_metrics import evaluate


class NightExecution(Execution):
    """仅研究账户在正式尾盘限仓环节附加减量。卖出照常等待后续行情。"""

    def __init__(self, book, slip, method, history):
        super().__init__(book, slippage_bps=slip)
        self.method = method
        self.history = history
        self.reviews = []

    def overnight(self, at, rows, session):
        def resize(keep):
            result, inputs, missing = targets(
                self.method, self.book, keep, self.history[session.date], rows, session.close - 15 * MINUTE, at)
            self.reviews.append(dict(day=str(session.date), at=at.isoformat(), fixed=keep, target=result,
                                     inputs=inputs, missing=missing,
                                     marks={s: self.book.positions[s].mark for s in keep}))
            return result

        apply_limits(self.book, at, session, resize=resize)


class OvernightArm(AllocationArm):
    def __init__(self, config, slip, states, method, history):
        super().__init__(config, slip, states, "current")
        # A 原样走正式限仓，不借助实验公式重建基准。
        if method != "fixed":
            self.execution = NightExecution(self.book, slip, method, history)
        self.nights = []

    def finish_day(self):
        # 用原始开仓编号跟踪隔夜股。次日同一股票重新入场属于另一个周期。
        sold, proceeds = Counter(), Counter()
        for event in self.book.log[self.log_start:]:
            if event.get("fill_qty") and event["side"] == "sell":
                key = event["entry_id"]
                sold[key] += event["fill_qty"]
                proceeds[key] += event["fill_qty"] * event["price"] - event["fee"]
        for key, (symbol, _, qty) in self.carry.items():
            position = self.book.positions.get(symbol)
            remaining = position.shares if position and position.entry_id == key else 0
            if remaining + sold[key] != qty:
                raise ValueError("隔夜剩余股数与回报不一致")
            value = proceeds[key] + (position.mark * remaining if remaining else 0)
            self.nights.append(dict(day=str(self.book.day), previous=self.daily[-1]["day"], symbol=symbol,
                                    signal=self.book.orders[key].signal_at.isoformat(), shares=qty,
                                    value=value, stale=bool(remaining and symbol in self.book.stale)))
        super().finish_day()

    def result(self):
        result = super().result()
        trades = contributions(self.book)
        if not isclose(fsum(t["net"] for t in trades), result["net"], abs_tol=1e-6):
            raise ValueError("隔夜研究持仓贡献与账本净收益不符")
        reductions = [o for o in self.book.orders.values() if o.reason == "overnight_reduce"]
        result.update(nights=self.nights, reviews=getattr(self.execution, "reviews", []),
                      reductions=len(reductions), reduced=sum(o.filled for o in reductions),
                      reduction_value=fsum(o.value for o in reductions),
                      reduction_unfilled=sum(o.quantity - o.filled for o in reductions))
        return result


def compare(config, days, reference=None):
    if not config.allow_overnight or len(days) < 2:
        raise ValueError("隔夜风险研究至少需要两个允许隔夜的交易日")
    days, states, audit = execution_inputs(config, days)
    history, sources = histories(days)
    opening = {}

    def accounts(cfg):
        return {str(slip): {m: OvernightArm(cfg, slip, states, m, history) for m in MODES}
                for slip in SLIPPAGE}

    def collect(session, bars):
        # 次日价格只作事后标签，任何研究账户均不能读取此表。
        opening[str(session.date)] = {
            n: {s: b.close for s, b in bars.get(session.open + n * MINUTE, {}).items()}
            for n in (30, 60)
        }

    report = simulate(config, days, factory=accounts, pairing=lambda *_: {}, after_day=collect, two_day=True)
    report.update(inputs=audit, history=sources,
                  rules=dict(stress_budget=STRESS_BUDGET, correlation=CORRELATION, group_limit=GROUP_LIMIT),
                  verified_accounts=verify_baseline(report, reference, baseline="fixed") if reference else 0)
    evaluate(report, opening)
    target = OUTPUT / f"{days[0][0].date}_{days[-1][0].date}_overnight_risk.json"
    atomic_json(target, json.loads(encode(report)))
    for slip, group in report["totals"].items():
        print(f"{slip} bp  净收益 USD / 最差段回撤 / 跳空净额 / 不利跳空 / 强趋势收益保留 / 资金利用率")
        for mode, row in group.items():
            gap = row["gap"]
            ratio = row["retention"]["ratio"]
            print(f"{mode:12} {row['net']:+.2f} / {row['drawdown']:.3%} / "
                  f"{round(gap['net'], 2) if gap['observed'] else '—'} / "
                  f"{round(gap['negative'], 2) if gap['observed'] else '—'} / "
                  f"{format(ratio, '.2%') if ratio is not None else '—'} / {row['utilization']:.2%}")
    print("完整双日窗口", sum(w["full"] for w in report["windows"]),
          "基准复核", report["verified_accounts"], "通过方案", report["accepted"], target)
    return report
