"""趋势启动与追高预警对照。全程仅访问本机归档。"""

import argparse
from datetime import date, datetime
import json

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ..entry import entry_quotes, entry_timing
from ...config import load_config
from ..entry.entry_execution import Arm, replay_day, visible_minutes
from ...engine.execution import Execution
from ...market import MINUTE, xnys_sessions
from ...paths import DEFAULT_CONFIG, DIRECTORY, ROOT
from .phase_data import OUTPUT, archive
from ..entry.probe_execution import CappedTrial
from ..entry.probe_study import attribution
from ...engine.replay import encode
from .trend_phase import MODES, Phase, labels


class HistoryArm(CappedTrial):
    source = "close"

    def __init__(self, config, slip, mode):
        super().__init__(config, slip)
        self.phase = Phase(config, mode)
        self.bars = {} if mode == "close" and not slip else None

    def match(self, bars):
        super().match(bars)
        if self.bars is not None:
            self.bars[next(iter(bars.values())).end] = bars

    def decide(self, at, rows, session, formal):
        if not formal:
            raise ValueError("趋势研究不使用提前试算")
        super().decide(at, self.phase.apply(at, rows), session, formal)

    def report(self):
        report = super().report()
        report["blocked"] = sum(sample.get(self.phase.mode) is True
                                for sample in self.phase.candidates.values())
        if self.bars is not None:
            report["labels"] = labels(self.book.config, self.phase.candidates, self.bars, "history")
        return report


def trials(config, slip):
    return {mode: HistoryArm(config, slip, mode) for mode in MODES}


def history():
    root = ROOT.parent / "28_anchored_session_vwap"
    return entry_timing.run(root / "resources/three-month-2026-12-04",
                            ROOT.parent / "31_supertrend_rsi_adaptive",
                            root / "universe_candidates.csv", skip_final=True, factory=trials)


class PoolArm(Arm):
    def __init__(self, config, slip, mode):
        super().__init__(config, False)
        self.phase = Phase(config, mode)
        self.execution = Execution(self.book, slippage_bps=slip)
        self.quotes = {}
        self.missing = {}

    def minute(self, end, at, bars):
        for symbol, position in self.book.positions.items():
            if symbol not in bars:
                key = position.entry_id
                self.missing[key] = self.missing.get(key, 0) + 1
        super().minute(end, at, bars)

    def decide(self, session, end, at, rows):
        super().decide(session, end, at, self.phase.apply(end, rows))

    def observe(self, end, offset, symbol, at, price, size=None):
        if not offset:
            self.quotes[end, symbol] = price
        super().observe(end, offset, symbol, at, price, size)


def opening_move(previous, opening, close):
    """事后拆解昨收到信号价的变化，缺少按时开盘记录时不做近似。"""
    if not previous or not opening:
        return None
    return dict(previous=previous, opening=opening, gap=opening / previous - 1,
                intraday=close / opening - 1, total=close / previous - 1)


def compare(arms, openings):
    result = {}
    base = entry_timing.entries(arms["close"])
    for mode, arm in arms.items():
        entries = entry_timing.entries(arm)
        trades = attribution(arm, base)
        for trade in trades:
            sample = arm.phase.candidates[trade["symbol"], trade["signal_at"]]
            trade["phase"] = sample
            key = trade["signal_at"].date(), trade["symbol"]
            trade["opening_move"] = opening_move(*openings[key], sample["close"])
            order = entries[trade["symbol"], trade["signal_at"]]
            trade["missing_minutes"] = arm.missing.get(order["entry_id"], 0)
        blocked = sum(s.get(mode) is True for s in arm.phase.candidates.values())
        result[mode] = dict(arm.report(), trades=trades, blocked=blocked,
                            missing_base=len(base.keys() - entries.keys()))
    return result


def pool(start, end, sources, workers, refresh):
    config = load_config(DEFAULT_CONFIG).fixed_baseline()
    groups = {src: {slip: {mode: PoolArm(config, slip, mode) for mode in MODES}
                    for slip in (0, 5)} for src in sources}
    days = {src: [] for src in sources}
    minutes, openings = {}, {}
    for session in xnys_sessions(start, end).values():
        official = archive(session, config, workers, refresh)
        day = str(session.date)
        cutoffs = {datetime.fromisoformat(b["end"]): datetime.fromisoformat(b["published_at"])
                   for b in official["batches"]}
        revisions = {}
        bars = visible_minutes(DIRECTORY / day, entry_quotes.load, cutoffs, revisions)
        if not bars:
            raise ValueError("缺少分钟归档")
        minutes.update(bars)
        selected = entry_quotes.load(DIRECTORY / day / "selection.json")["selected"]
        first = bars.get(session.open + MINUTE, {})
        for item in selected:
            symbol = item["symbol"]
            openings[session.date, symbol] = (
                item["previous_close"], first[symbol].open if symbol in first else None)
        for src, group in groups.items():
            depth = (entry_quotes.depth_records(entry_quotes.OUTPUT / day / "depth", official)
                     if src == "depth" else None)
            for slip, arms in group.items():
                report = replay_day(session, official, bars, list(arms.values()), depth, revisions)
                if not slip:
                    days[src].append(dict(report, late_revisions=len(revisions)))
    results = {}
    for src, group in groups.items():
        base = group[0]["close"]
        results[src] = dict(days=days[src], labels=labels(
            config, base.phase.candidates, minutes, src, base.quotes),
            results={slip: compare(arms, openings) for slip, arms in group.items()})
    return dict(config=config.config_hash(), sources=results)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sample", choices=("history", "pool", "latest"))
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--refresh", action="store_true")
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("并行数必须为正")
    if args.sample == "history":
        result = history()
    elif args.sample == "pool":
        result = pool(date(2026, 12, 15), date(2026, 12, 16), ("minute",), args.workers, args.refresh)
    else:
        day = date(2026, 12, 17)
        result = pool(day, day, ("minute", "depth"), args.workers, args.refresh)
    path = OUTPUT / f"{args.sample}.json"
    atomic_json(path, json.loads(encode(result)))
    print(path)


if __name__ == "__main__":
    main()
