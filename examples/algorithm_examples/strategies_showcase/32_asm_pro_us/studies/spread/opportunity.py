"""美股离线机会复核。排名使用决策前收盘价，成交报价只供原撮合和事后归因。"""

from collections import Counter
from datetime import datetime
from math import isfinite
from statistics import fmean

from ..ranking import phase_data
from ...strategy.intraday_rank import Ranking
from ..ranking.rank_study import RankedArm
from ..history.research_stats import cycles
from ...strategy.space import Levels
from .spread_cycle import STEP
from .spread_report import distribution


MODES = ("baseline", "premium", "atr", "elapsed_atr", "fading_atr", "released_atr")
LIMITS = ("insufficient_cash", "portfolio_risk_limit")


def attach_atr(data, session, config, workers):
    """旧分差缓存没有 ATR，按原始批次及标的与经过核验的趋势归档对齐。"""
    if all("atr" in r for b in data["batches"] for r in b["rows"] if r["candidate"]):
        return
    prior = phase_data.archive(session, config, workers, False)
    for b, old in zip(data["batches"], prior["batches"], strict=True):
        if b["end"] != old["end"] or b["published_at"] != old["published_at"]:
            raise ValueError("ATR 引用批次不一致")
        lookup = {r["symbol"]: r for r in old["rows"]}
        for r in b["rows"]:
            if r["candidate"]:
                match = lookup[r["symbol"]]
                if any(r[k] != match[k] for k in ("cutoff", "available_at", "close", "spread",
                                                    "rr_long", "candidate", "htf_end")):
                    raise ValueError("ATR 引用改变了当时的评分或时钟")
                r["atr"] = match["atr"]


def anchor(data):
    """首个通过全部技术检查的收盘作为参照，后续 RR 暂时失败不改锚点。"""
    first = {}
    for batch in data["batches"]:
        end = datetime.fromisoformat(batch["end"])
        for r in batch["rows"]:
            if not r["candidate"]:
                continue
            c = r["cycle"]
            key = c["episode"]
            if c["ordinal"] == 1:
                if key in first or not r["atr"] or not isfinite(r["atr"]) or r["atr"] <= 0:
                    raise ValueError("首次候选重复或 ATR 无效")
                first[key] = dict(end=end, close=r["close"], atr=r["atr"],
                                  spread=r["spread"], rr=r["rr_long"])
            ref = first[key]
            elapsed, remainder = divmod(end - ref["end"], STEP)
            if remainder or elapsed < c["ordinal"] - 1:
                raise ValueError("机会时间倒序或不在正式批次")
            move = r["close"] - ref["close"]
            c["opportunity"] = dict(reference=ref, elapsed=elapsed,
                                    premium_bps=move / ref["close"] * 10000,
                                    atr_move=move / ref["atr"], spread_delta=r["spread"] - ref["spread"],
                                    rr_delta=r["rr_long"] - ref["rr"])


def penalty(mode, observation, restored):
    """新机会和未涨价的回落机会不降级。惩罚相同时保留正式综合排名。"""
    move = max(0.0, observation["atr_move"])
    if mode == "baseline":
        return 0.0
    if mode == "premium":
        return max(0.0, observation["premium_bps"])
    if mode == "atr":
        return move
    if mode == "elapsed_atr":
        return move * observation["elapsed"]
    if mode == "fading_atr":
        return move if observation["spread_delta"] < 0 else 0.0
    if mode == "released_atr":
        return move if restored else 0.0
    raise ValueError("未知的机会排名对照")


class OpportunityRanking(Ranking):
    def __init__(self, mode, book):
        super().__init__("combined")
        self.trial = mode
        self.book = book
        self.waiting = {}
        self.checks = {}

    def prepare(self, session, end, rows, bars, step, revisions=None, cutoff=None):
        official = super().prepare(session, end, rows, bars, step, revisions, cutoff)
        if not self.batches or self.batches[-1]["end"] != end:
            return official
        batch = self.batches[-1]

        def rerank(eligible):
            # 原框架已先处理保护、退出、持仓和冷却。各标的复核共用本批预留前的账户状态。
            ranked = official(eligible)
            state = self.book.portfolio()
            penalties = {}
            for r in ranked:
                symbol, c = r["symbol"], r["cycle"]
                prior = self.waiting.get(c["episode"])
                restored = False
                if prior and not self.book.locked and not self.book.stale:
                    levels = Levels(r["close"], r["stop_long"], r["target_long"])
                    review = self.book.entry_review(levels, self.book.equity, symbol=symbol)
                    restored = review.shares > 0
                value = penalty(self.trial, c["opportunity"], restored)
                penalties[symbol] = value
                self.checks[end, symbol] = dict(prior=prior, restored=restored, penalty=value,
                                                cash=state["entry_cash"], risk=state["remaining_risk"])
            batch["official_order"] = batch["order"]
            batch["penalties"] = penalties
            ranked.sort(key=lambda r: penalties[r["symbol"]])
            batch["order"] = [r["symbol"] for r in ranked]
            return ranked

        return rerank


class OpportunityArm(RankedArm):
    def __init__(self, config, slip, mode):
        super().__init__(config, slip, "combined")
        self.rank = OpportunityRanking(mode, self.book)
        self.episodes = {}

    def decide(self, session, end, at, rows):
        start = len(self.book.log)
        super().decide(session, end, at, rows)
        # 只在本批结束后登记首次资金拒绝，不让当前排名看到本批稍后的决策。
        for e in self.book.log[start:]:
            if e["kind"] not in ("risk_rejected", "intent"):
                continue
            symbol = e["symbol"]
            c = rows[symbol]["cycle"]
            self.episodes[end, symbol] = c["episode"]
            if c["ordinal"] == 1 and e["kind"] == "risk_rejected" and e["reason"] in LIMITS:
                self.rank.waiting[c["episode"]] = dict(end=end, reason=e["reason"],
                                                      cash=e["entry_cash"], risk=e["remaining_risk"])

    def observe(self, end, offset, symbol, at, price, size=None):
        super().observe(end, offset, symbol, at, price, size)
        if (end, symbol) in self.buys:
            self.rank.waiting.pop(self.episodes[end, symbol], None)


def make_trials(config, slip):
    return {mode: OpportunityArm(config, slip, mode) for mode in MODES}


def match_first_buys(base, group):
    """同一分差段只比各组首笔。独立披露换股、同价和最有利样本对均值的影响。"""
    common = sorted(base.keys() & group.keys())
    moved = [k for k in common if base[k]["end"] != group[k]["end"]]
    changes = {k: (group[k]["price"] / base[k]["price"] - 1) * 10000 for k in moved}
    values = sorted(changes.values())
    return dict(common=len(common), added=sorted(group.keys() - base.keys()),
                dropped=sorted(base.keys() - group.keys()), changed=moved,
                earlier=sum(group[k]["end"] < base[k]["end"] for k in moved),
                cheaper=sum(v < 0 for v in values), deltas=changes,
                price_delta_bps=distribution(values),
                without_best_bps=fmean(values[1:]) if len(values) > 1 else None)


def review(reports, arms, records):
    """同段仅配对各账户的第一笔买入。分开披露新增、放弃和同批成交，防止挑选配对。"""
    signals = {(r["end"], r["symbol"]): r for r in records}
    matched = {}
    for mode, report in reports.items():
        arm = arms[mode]
        first, delayed = {}, []
        for buy in report["buys"]:
            key = buy["end"], buy["symbol"]
            r = signals[key]
            check = arm.rank.checks[key]
            first.setdefault(r["episode"], buy)
            buy.update(episode=r["episode"], review=check)
            if check["restored"]:
                if buy["first_outcome"] not in LIMITS or check["prior"]["end"] >= buy["end"]:
                    raise ValueError("预算恢复归因与首次拒绝不符")
                delayed.append(buy)
        matched[mode] = first
        audit = report["audit"]
        audit["order_changed"] = sum(b["official_order"] != b["order"] for b in audit["batches"])
        checks = [dict(end=t, symbol=s, **v) for (t, s), v in arm.rank.checks.items() if v["prior"]]
        report["rechecks"] = checks
        closed = Counter()
        for trade in cycles(arm.book.log):
            closed[trade["symbol"]] += trade["net"]
        report["closed_by_symbol"] = dict(closed)
        report["released"] = dict(rechecks=len(checks), affordable=sum(c["restored"] for c in checks),
                                  buys=len(delayed), reasons=dict(Counter(b["first_outcome"] for b in delayed)),
                                  quote_bps=distribution([b["premium_bps"] for b in delayed
                                                          if b["premium_bps"] is not None]))
    base = matched["baseline"]
    for mode, group in matched.items():
        reports[mode]["paired"] = match_first_buys(base, group)
