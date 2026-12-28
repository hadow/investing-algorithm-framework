"""美股 RSI65 固定信号的入场执行研究。只读本地归档，所有交易均在内存账本中。"""

from collections import Counter
from datetime import datetime
from decimal import Decimal, ROUND_DOWN
import json
from math import fsum, isclose, isfinite
from statistics import fmean, median

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ...engine.replay import digest, encode
from ...market import MINUTE
from ...paths import DIRECTORY
from ..entry.entry_execution import GRACE
from ..entry.entry_quotes import OUTPUT as QUOTES, depth_records, load
from .allocation import AllocationArm
from .cash_reserve import contributions, opportunity
from .direction_data import OUTPUT, validate_row
from .directions import SLIPPAGE, simulate
from .holding_data import prepare
from .momentum import candidates, select


MODES = ("immediate", "limit", "confirm5", "vwap")
WINDOW = 10


def frozen(sessions, formal, profile):
    """显式复用上一轮已封存的 B 组输入。不得自动混用不同期间或不同批次。"""
    path = OUTPUT / f"{sessions[0].date}_{sessions[-1].date}_momentum.json"
    report = load(path)
    if (report["config"] != formal.config_hash() or report["source"] != "minute"
            or [c["day"] for c in report["coverage"]] != [str(s.date) for s in sessions]):
        raise ValueError("动量报告的区间或原始配置不符")
    days = []
    for session in sessions:
        day = str(session.date)
        audit = report["inputs"][day]
        root = OUTPUT / "momentum"
        if audit["expired"]:
            root /= "holding-delayed"
        saved = load(root / f"{day}.json")
        data = saved["data"]
        folder = DIRECTORY / day
        spec = load(folder / "selection.json")
        if (digest(data) != saved["digest"] or data["binding"] != audit["binding"]
                or data["day"] != day or data["pool"] != sorted(spec["symbols"])):
            raise ValueError("已封存的动量输入不匹配")
        files = sorted((folder / "decisions").glob("*.json"))
        for batch, file in zip(data["batches"], files, strict=True):
            decision = load(file)
            end, cutoff, published = (datetime.fromisoformat(batch[k])
                                      for k in ("end", "cutoff", "published_at"))
            if (decision["config_hash"] != spec["config"] or decision["end"] != batch["end"]
                    or decision["paper_cutoff"] != batch["cutoff"]
                    or decision["published_at"] != batch["published_at"]
                    or not end <= cutoff <= end + GRACE or cutoff > published):
                raise ValueError("封存信号与当日发布时钟不一致")
            for row in batch["rows"].values():
                validate_row(row, end, cutoff, profile)
        days.append((session, data))
        print(f"{day} 已核验封存信号与 {len(files)} 个发布批次", flush=True)
    return days, report


def discount(mode, close, vwap, atr):
    """首笔报价之前冻结折让幅度。VWAP 不完整时回到立即组。"""
    if mode == "limit":
        return 10.0
    if mode == "vwap" and vwap and atr and atr > 0:
        distance = (close - vwap) / atr
        if distance > 1:
            return min(20.0, max(5.0, 10 * (distance - 1)))
    return 0.0


def ceiling(price, bp):
    return float((Decimal(str(price)) * (1 - Decimal(str(bp)) / 10000))
                 .quantize(Decimal(".01"), rounding=ROUND_DOWN))


def accepted(mode, offset, ref, limit, quote, slip, previous):
    """等待期间只读取当前及此前报价，限价比较计入预设买入滑点。"""
    if not 1 <= offset <= WINDOW:
        return False
    cost = quote * (1 + slip)
    if mode == "confirm5":
        return offset in (5, 10) and previous < ref and cost < ref
    return cost <= limit


class ExecutionArm(AllocationArm):
    def __init__(self, config, slip, states, mode):
        super().__init__(config, slip, states, "current")
        self.method = mode
        self.plans = {}
        self.records = []
        self.routes = Counter()

    def decide(self, session, end, at, rows):
        super().decide(session, end, at, rows)
        self.plans.clear()
        if not self.pending:
            return
        factors = self.rank.batches[-1]["factors"]
        for symbol in self.pending:
            row, vwap = rows[symbol], factors[symbol]["vwap"]
            bp = discount(self.method, row["close"], vwap, row["entry_atr"])
            wait = bool(bp) or self.method == "confirm5"
            route = "wait" if wait else "immediate"
            if self.method == "vwap" and not vwap:
                route = "missing_vwap"
            self.routes[route] += 1
            self.plans[symbol] = dict(wait=wait, bp=bp, signal_price=row["close"])

    def observe(self, end, offset, symbol, at, price, size=None):
        # 原回放还会派发 +5、+10 事件。延迟组由下方逐分钟推进，防止重复成交。
        order = self.pending.get(symbol)
        if offset or not order or order.signal_at != end or at <= order.created:
            return
        plan = self.plans[symbol]
        plan.update(first=price, limit=ceiling(price, plan["bp"]), previous=price)
        if not plan["wait"] or not order.levels.stop < price < order.levels.target:
            self.execute(end, symbol, at, price, 0)

    def execute(self, end, symbol, at, quote, delay):
        order = self.pending[symbol]
        plan = self.plans[symbol]
        # 只将当前可见价交给原共享资金、净 RR、保护及成交引擎。
        super().observe(end, 0, symbol, at, quote)
        if order.filled:
            fill = order.value / order.filled
            if delay and self.method != "confirm5" and fill > plan["limit"] + 1e-9:
                raise ValueError("成交价突破限价")
            if delay:
                self.buys[end, symbol]["offset"] = delay
                self.outcomes["entered_0"] -= 1
                self.outcomes[f"entered_{delay}"] += 1
            self.records.append(dict(symbol=symbol, signal=end.isoformat(), delay=delay,
                                     quote=quote, fill=fill, shares=order.filled, fee=order.fees, **plan))

    def minute(self, end, at, bars):
        super().minute(end, at, bars)
        for symbol in sorted(self.pending):
            order = self.pending[symbol]
            plan = self.plans[symbol]
            offset = (end - order.signal_at) // MINUTE - 1
            if offset < 1 or not plan["wait"]:
                continue
            if "first" not in plan:
                self.cancel(symbol, at, "missing_first")
                continue
            if offset > WINDOW:
                self.cancel(symbol, at, "expired")
                continue
            if any(self.inputs[2].get((order.signal_at + i * MINUTE, symbol), at + MINUTE) <= at
                   for i in range(1, offset + 2)):
                self.cancel(symbol, at, "minute_revision")
                continue
            bar = bars.get(symbol)
            if not bar or bar.end != end or bar.available_at > at:
                self.cancel(symbol, at, "minute_missing")
            elif bar.low <= order.levels.stop or bar.high >= order.levels.target:
                self.cancel(symbol, at, "level_touched")
            elif accepted(self.method, offset, plan["first"], plan["limit"], bar.close,
                          self.execution.slip, plan["previous"]):
                self.execute(order.signal_at, symbol, at, bar.close, offset)
            elif offset == WINDOW:
                self.cancel(symbol, at, "expired")
            else:
                plan["previous"] = bar.close

    def result(self):
        result = super().result()
        result.update(cycles=contributions(self.book), executions=self.records, routes=dict(self.routes))
        if (len(result["cycles"]) != len(self.records)
                or not isclose(fsum(c["net"] for c in result["cycles"]), result["net"], abs_tol=1e-6)):
            raise ValueError("入场执行归因与账本不符")
        return result


def paired(independent, coverage, modes=MODES):
    valid = [item["results"] for item, c in zip(independent, coverage, strict=True) if c["full"]]
    result = {}
    for slip in map(str, SLIPPAGE):
        group = result[slip] = {}
        for mode in modes[1:]:
            diff = [d[slip][mode]["net"] - d[slip]["immediate"]["net"] for d in valid]
            group[mode] = dict(days=len(diff), wins=sum(x > 0 for x in diff), net=fsum(diff),
                               without_best=fsum(diff) - max(diff) if len(diff) > 1 else None)
    return result


def costs(records):
    if not records:
        return dict(count=0)
    gross = fsum(r["fill"] * r["shares"] for r in records)
    charges = fsum(r["fee"] for r in records)
    def relative(key):
        basis = fsum(r[key] * r["shares"] for r in records)
        return 10000 * ((gross + charges) / basis - 1)

    return dict(count=len(records), amount=gross, entry_fees=charges,
                signal_bp=relative("signal_price"), first_bp=relative("first"),
                delayed=sum(r["delay"] > 0 for r in records),
                delay_mean=fmean(r["delay"] for r in records))


def summarize(segments, modes=MODES):
    totals = {}
    for slip in map(str, SLIPPAGE):
        group = totals[slip] = {}
        for mode in modes:
            arms = [seg[slip][mode] for seg in segments]
            records = [r for a in arms for r in a["executions"]]
            minutes = sum(a["minutes"] for a in arms)
            row = group[mode] = dict(
                net=fsum(a["net"] for a in arms), drawdown=max(a["max_drawdown"] for a in arms),
                fees=fsum(a["fees"] for a in arms), costs=costs(records),
                utilization=fsum(a["mean_capital_used"] * a["minutes"] for a in arms) / minutes,
                routes=dict(sum((Counter(a["routes"]) for a in arms), Counter())),
                outcomes=dict(sum((Counter(a["outcomes"]) for a in arms), Counter())),
                cycles=[c for a in arms for c in a["cycles"]])
            prices = {(r["symbol"], r["signal"]): r["fill"] for r in records}
            if mode == "immediate":
                original = prices
            else:
                row["opportunity"] = opportunity(group["immediate"], row)
                savings = [10000 * (1 - v / original[k]) for k, v in prices.items() if k in original]
                row["matched_saving_bp"] = fmean(savings) if savings else None
        for row in group.values():
            row.pop("cycles")
    return totals


def verify_baseline(report, reference, *, baseline="immediate"):
    checked = 0
    for segment, previous in zip(report["segments"], reference["segments"], strict=True):
        for slip in map(str, SLIPPAGE):
            current, frozen_b = segment[slip][baseline], previous[slip]["B"]
            for key in ("fills", "daily", "net", "fees", "max_drawdown", "mean_capital_used"):
                if current[key] != frozen_b[key]:
                    raise ValueError(f"立即组与已封存的 RSI65 账户不一致，检查 {slip} bp 的 {key}")
            checked += 1
    return checked


def depth_audit(days, report):
    """单独对照已采集的真实卖一，禁止用部分盘口替换全池分钟代理。"""
    matches = {(r["signal"], r["symbol"]): r for seg in report["segments"]
               for r in seg["0"]["immediate"]["executions"]}
    samples, dates = [], {}
    for _, data in days:
        day = data["day"]
        folder = QUOTES / day / "depth"
        if not folder.is_dir():
            continue
        config_hash = load(DIRECTORY / day / "selection.json")["config"]
        depth = depth_records(folder, dict(data, config=config_hash))
        dates[day] = len(depth)
        for b in data["batches"]:
            end = datetime.fromisoformat(b["end"])
            for symbol in b["rows"]:
                record = matches.get((b["end"], symbol))
                if not record:
                    continue
                asks = {}
                for offset in (0, 5, 10):
                    quote = depth.get((end, symbol, offset))
                    if not quote:
                        continue
                    slot = end + offset * MINUTE
                    after = slot + GRACE if offset else datetime.fromisoformat(b["published_at"])
                    request, pull, stamp, received = (datetime.fromisoformat(quote[k]) for k in
                        ("requested_at", "depth_requested_at", "quote_at", "received_at"))
                    if not (after < request <= pull <= received < slot + MINUTE
                            and after < stamp <= pull and 0 < quote["bid"] <= quote["ask"]
                            and isfinite(quote["ask"]) and quote["ask_size"] > 0):
                        raise ValueError("盘口时钟或价格无效")
                    asks[offset] = quote
                if 0 in asks:
                    initial = asks[0]["ask"]
                    samples.append(dict(proxy_bp=10000 * (record["quote"] / initial - 1),
                                        size_ok=asks[0]["ask_size"] >= record["shares"],
                                        later={str(k): 10000 * (q["ask"] / initial - 1)
                                               for k, q in asks.items() if k}))
    metrics = {}
    for delay in ("5", "10"):
        changes = [r["later"][delay] for r in samples if delay in r["later"]]
        metrics[delay] = dict(n=len(changes), cheaper=sum(v < 0 for v in changes),
                              mean_bp=fmean(changes) if changes else None)
    return dict(dates=dates, baseline=len(matches), matched=len(samples),
                sufficient_size=sum(r["size_ok"] for r in samples),
                median_proxy_bp=median(r["proxy_bp"] for r in samples) if samples else None,
                changes=metrics)


def validate_profile(config):
    if (config.allow_short or not config.spread or config.spread.entry_momentum != "rsi65"
            or config.spread.ranking != "quality" or not config.dual_index_pause
            or config.min_rr != 1.3 or config.spread.entry_above != 12
            or not config.overnight_limits or config.overnight_limits.trail != "signal"):
        raise ValueError("执行对照要求美股 RSI65 多头、质量排名、双指数暂停和原持仓保护")


def execution_inputs(config, days, *, before_expiry=None):
    validate_profile(config)
    days = [(s, dict(d, batches=[dict(b, rows=dict(b["rows"])) for b in d["batches"]]))
            for s, d in days]
    states, audit = prepare(config, days, before_expiry=before_expiry)
    for _, data in days:
        for batch in data["batches"]:
            batch["rows"] = {s: select(candidates(r, config.spread.entry_above), "B")
                             for s, r in batch["rows"].items()}
    return days, states, audit


def compare(config, days, reference=None):
    days, states, audit = execution_inputs(config, days)

    def accounts(cfg):
        return {str(slip): {m: ExecutionArm(cfg, slip, states, m) for m in MODES} for slip in SLIPPAGE}

    report = simulate(config, days, factory=accounts, pairing=paired)
    report.update(inputs=audit, totals=summarize(report["segments"]),
                  verified_accounts=verify_baseline(report, reference) if reference else 0,
                  depth=depth_audit(days, report))
    target = OUTPUT / f"{days[0][0].date}_{days[-1][0].date}_execution.json"
    atomic_json(target, json.loads(encode(report)))
    for slip, group in report["totals"].items():
        print(f"{slip} bp  净收益 USD / 最差段回撤 / 开仓 / 资金利用率 / 错过净额 USD")
        for mode, row in group.items():
            print(f"{mode:>10}  {row['net']:+.2f} / {row['drawdown']:.3%} / {row['costs']['count']}"
                  f" / {row['utilization']:.2%} / {row.get('opportunity', {}).get('missed_net', 0):+.2f}")
    print("执行对照报告", target)
    return report
