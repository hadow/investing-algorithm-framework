"""只读缓存的 15 分钟评分与 5 分钟入场对照。仅使用本地账本。"""

import argparse
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
import json
from pathlib import Path
from statistics import fmean, median

import pandas as pd

from ....market_data import DAY, NY, buckets, read_actions, xnys_sessions
from ...config import load_config
from ...strategy.enhanced import Candidate, Enhanced, EntryGate
from ...data.events import CloseEvent, _aggregate
from ...engine.execution import Execution
from ...engine.ledger import Ledger
from ...market import Bar, CacheKey, History, MINUTE, _utc
from ...paths import DEFAULT_CONFIG
from ..history.research_data import SPY, hourly_seed, rolling_members
from ..history.research_stats import curve, cycles, paired, summary
from ...strategy.scan import rank_candidates
from ...strategy.space import Levels, net_space
from .timing_study import preview_bar
from ...strategy.universe import freeze, read_daily


START = date(2026, 9, 8)
SEED = date(2026, 3, 2)
WINDOWS = {
    "first": (date(2026, 10, 20), date(2026, 11, 9)),
    "second": (date(2026, 11, 17), date(2026, 12, 4)),
}
STOCKS = {s + ".US" for s in "AAPL AMD AMZN GOOGL META MSFT NVDA TSLA PLTR".split()}
MODES = ("close", "frozen", "preview")


def five_minute_data(folder, sessions, names):
    """仅接受完整的正盘起点标签。迟到、冲突或缺失时拒绝整次比较。"""
    grid = {t: end for session in sessions.values() for t, end, _ in buckets(session, 5)}
    data = defaultdict(dict)
    for symbol in names:
        for path in sorted(folder.glob(f"{symbol}-*.parquet")):
            # 28 号缓存每个文件只有一个标的，代码在文件名，时间在索引。
            frame = pd.read_parquet(path)
            if "datetime" in {str(k).lower() for k in frame.index.names}:
                frame = frame.reset_index()
            frame.columns = frame.columns.str.lower()
            if frame.columns.duplicated().any():
                raise ValueError("五分钟行情列名重复")
            for row in frame.itertuples(index=False):
                t = _utc(row.datetime, "datetime")
                if t not in grid:
                    continue
                end = grid[t]
                visible = _utc(getattr(row, "available_at", end), "available_at")
                if (visible != end or getattr(row, "adjustment", "raw") != "raw"
                        or getattr(row, "symbol", symbol) != symbol):
                    raise ValueError(f"{symbol} {t} 数据不可见或口径不符")
                bar = Bar(symbol, t, end, *map(float, (row.open, row.high, row.low,
                                                       row.close, row.volume)), available_at=visible)
                if data[t].setdefault(symbol, bar) != bar:
                    raise ValueError(f"{symbol} {t} 行情冲突")
        for t in grid:
            if symbol not in data[t]:
                raise ValueError(f"{symbol} {t} 缺少五分钟行情")
    return data


def frozen_entry(config, previous, prefix):
    """只重估入场价格与净空间。旧计划一旦触及止损或目标，本时段不再重用。"""
    if (not previous or previous["symbol"] != prefix.symbol or previous["end"] != prefix.start
            or prefix.available_at != prefix.end
            or prefix.end - prefix.start not in (5 * MINUTE, 10 * MINUTE)
            or not all(ok for key, ok in previous["checks"].items() if key != "rr_allowed")):
        return None
    stop, target = previous["stop_long"], previous["target_long"]
    if target is None or prefix.low <= stop or prefix.high >= target:
        return None
    space = net_space(prefix.close, stop, target, config.fee_bps, min_rr=config.min_rr)
    if not space.passed:
        return None
    return dict(symbol=prefix.symbol, end=prefix.end, close=prefix.close, candidate=True,
                stop_long=stop, target_long=target, spread=previous["spread"], rr_long=space.rr,
                htf_supertrend_bullish=previous["htf_supertrend_bullish"], rvol=previous["rvol"])


def early_rows(engine, prefixes, previous, eligible, session):
    at = engine.stream.now
    preview = {s: preview_bar(engine, b, at) for s, b in prefixes.items()}
    frozen = {}
    for s, row in preview.items():
        EntryGate(engine.config, engine.switches).evaluate(
            row, preview[SPY], held=False, pending=False, eligible=s in eligible,
            executable=at < session.close)
        if s in eligible and all(row["checks"][k] for k in (
                "spy_filter", "windows_ready", "valid_volume", "executable_today")):
            entry = frozen_entry(engine.config, previous.get(s), prefixes[s])
            if entry:
                frozen[s] = entry
    return {"preview": preview, "frozen": frozen}


def official_rows(engine, bars, eligible):
    """只在完整的第三根五分钟线结束后发布正式评分，高周期按交易日历聚合。"""
    stream = engine.stream
    batch = []
    for symbol, bar in bars.items():
        end = bar.end
        if end != stream.now or bar.available_at > end or end - bar.start != 15 * MINUTE:
            raise ValueError("正式评分时钟错误")
        book = stream.closed[symbol]
        book[15][end] = bar
        for span, begin, finish, short in stream.grid[bar.start]:
            if span in (240, DAY) and finish == end:
                parts = [book[15][begin + i * 15 * MINUTE]
                         for i in range(1, (end - begin) // (15 * MINUTE) + 1)]
                book[span][end] = _aggregate(parts, begin, end, short)
        batch.append(CloseEvent(15, bar, stream._decision(bar)))
    return engine.evaluate_batch(batch, eligible=eligible)


class Trial:
    source = None

    def __init__(self, config, slip):
        self.book = Ledger(config)
        self.execution = Execution(self.book, slippage_bps=slip)
        self.last = {}
        self.tick = 0
        self.days = []
        self.exposure = []
        self.weights = []
        self.confirmation = {}

    def match(self, bars):
        """先用下一根开盘价复核旧意图，区间内高低价仅供随后保护处理。"""
        self.tick += 1
        bar = next(iter(bars.values()))
        self.execution.open_minute(bar.start, {s: b.open for s, b in bars.items()})
        self.execution.close_minute(bar.end, bars)
        self.weights.append(sum(p.mark * p.shares for p in self.book.positions.values())
                            / self.book.equity)

    def decide(self, at, rows, session, formal, *, rerank=None):
        if formal:
            # 仅供事后归因。记录账户限制之前的正式结果，避免把冷却拒绝算作信号消失。
            for symbol, row in rows.items():
                self.confirmation[symbol, at] = tuple(row.get("rejected", ()))
            self.execution.signal_close(at, rows, session)
        eligible = []
        for row in rank_candidates(rows.values(), by_spread=True):
            s = row["symbol"]
            if row["end"] != at or at >= session.close:
                raise ValueError("不可执行的入场时刻")
            # 各账户自有冷却时钟。每 6 根完整信号线等价于 18 个交易中的五分钟。
            if (s in self.book.occupied or s in self.execution.sold
                    or (s in self.last and self.tick - self.last[s] < 18)):
                continue
            eligible.append(row)
        # 与分钟回放共用只读排名入口，保留仓位、冷却及报价复核。
        for row in (rerank(eligible) if rerank else eligible):
            s = row["symbol"]
            levels = Levels(row["close"], row["stop_long"], row["target_long"])
            if self.book.reserve(Candidate(s, at, levels), at, self.budget()):
                self.last[s] = self.tick
        if formal:
            self.execution.sold.clear()
        if at == session.close:
            self.days.append(dict(date=str(session.date), **self.book.snapshot()))
            self.exposure.append(fmean(self.weights))
            self.weights.clear()

    def budget(self):
        return self.book.equity

    def report(self):
        book = self.book
        fills = [e for e in book.log if e.get("fill_qty")]
        turnover = sum(e["price"] * e["fill_qty"] for e in fills)
        initial = book.config.risk.initial_cash_usd
        result = curve(initial, self.days, self.exposure, turnover, book.fees)
        trades = summary(cycles(book.log))
        change = book.equity - initial
        result.update(trades, equity_change=change, open_positions=len(book.positions),
                      open_net=change - trades["net"])
        return result


def entries(trial):
    """事后按标的与同一 15 分钟时段配对，绝不用于下单判断。"""
    result = {}
    for e in trial.book.log:
        if e.get("fill_qty") and e["side"] == "buy":
            at = datetime.fromisoformat(e["signal_at"])
            end = at + (-at.minute % 15) * MINUTE
            result.setdefault((e["symbol"], end), e)
    return result


def compare(arms):
    reports = {mode: trial.report() for mode, trial in arms.items()}
    base = entries(arms["close"])
    for mode, trial in arms.items():
        buys = entries(trial)
        early = {k: e for k, e in buys.items() if datetime.fromisoformat(e["signal_at"]) < k[1]}
        savings = [(1 - e["price"] / base[k]["price"]) * 10000 for k, e in early.items() if k in base]
        extra = {e["entry_id"] for k, e in early.items() if k not in base}
        reasons = Counter(reason for k in early for reason in trial.confirmation[k])
        confirmed = sum(not trial.confirmation[k] for k in early)
        closed = {t["entry_id"]: t for t in cycles(trial.book.log)}
        details = []
        for key, event in buys.items():
            trade = closed.get(event["entry_id"], {})
            details.append(dict(symbol=key[0], signal_at=event["signal_at"], price=event["price"],
                                close_at=key[1].isoformat(), rejected=trial.confirmation[key],
                                baseline_price=base.get(key, {}).get("price"),
                                closed=trade.get("closed"), net=trade.get("net")))
        reports[mode].update(
            buys=len(buys), entries=details, early=len(early), matched=len(savings),
            early_at_5=sum(datetime.fromisoformat(e["signal_at"]).minute % 15 == 5
                           for e in early.values()),
            confirmed=confirmed, rejected_at_close=dict(reasons),
            cheaper=sum(x > 0 for x in savings),
            median_saving_bps=median(savings) if savings else None,
            unmatched_early=summary([t for k, t in closed.items() if k in extra]),
            missing_base=len(base.keys() - buys.keys()),
            paired_daily=paired(reports[mode], reports["close"]))
    for report in reports.values():
        del report["daily"]
    return reports


def replay_day(engine, session, data, eligible, trials, *, skip_final=False):
    """预热及间隔期只推进因子，不在账户之间传递交易或持仓。"""
    stream = engine.stream
    actions = stream.advance(session.open)
    engine.evaluate_batch(actions, eligible=())
    for arms in trials.values():
        for trial in arms.values():
            trial.book.session(session, actions)
    previous = {}
    for begin, end, _ in buckets(session, 15):
        parts = defaultdict(list)
        for offset in (0, 5, 10):
            start = begin + offset * MINUTE
            at = start + 5 * MINUTE
            bars = data[start]
            for arms in trials.values():
                for trial in arms.values():
                    trial.match(bars)
            stream.advance(at)
            for s, bar in bars.items():
                parts[s].append(bar)
            formal = at == end
            if not formal and (not trials or (skip_final and end == session.close)):
                continue
            combined = {s: _aggregate(p, begin, at, not formal) for s, p in parts.items()}
            if formal:
                previous = official_rows(engine, combined, eligible)
                batches = dict.fromkeys(MODES, previous)
            else:
                batches = early_rows(engine, combined, previous, eligible, session)
            for arms in trials.values():
                for mode, trial in arms.items():
                    source = trial.source or mode
                    if formal or source in batches:
                        trial.decide(at, batches["close" if formal else source], session, formal)


def run(stocks, trend, types, *, skip_final=False, factory=None):
    config = load_config(DEFAULT_CONFIG).fixed_baseline()
    if not config.spread or not config.allow_overnight or config.universe.benchmark != SPY:
        raise ValueError("本对照仅支持隔夜分差策略和 SPY 基准")
    last = max(b for _, b in WINDOWS.values())
    sessions = xnys_sessions(START, last)
    members = rolling_members(stocks / "universe.csv", types, STOCKS)
    names = sorted(members.symbols | {SPY})
    actions = read_actions(trend / "research_inputs/corporate_actions.csv")
    actions = {d: {s: a for s, a in group.items() if s in names} for d, group in actions.items()}
    seeds, adjustments = hourly_seed(trend / "resources/stocks-history/hourly.parquet",
                                     names, SEED, START, actions)
    keys = tuple(CacheKey(s, "raw", NY.key, "XNYS.regular", "start", "15m") for s in names)
    engine = Enhanced(config, History(sessions, keys, [], {}, actions))
    stream = engine.stream
    for s in names:
        stream.closed[s][240].update(seeds[240][s])
        stream.effective[s].extend(adjustments.get(s, ()))
    earlier = xnys_sessions(SEED, START - timedelta(days=1))
    stream.higher_ends[:0] = [t for se in earlier.values() for _, t, _ in buckets(se, 240)]
    daily = read_daily(stocks / "history/Day", {d: s for d, s in sessions.items() if d < last}, names)
    data = five_minute_data(stocks / "history/Min_5", sessions, names)
    factory = factory or (lambda cfg, slip: {mode: Trial(cfg, slip) for mode in MODES})
    groups = {key: {slip: factory(config, slip) for slip in (0, 5)}
              for key in WINDOWS}
    previous = []
    sizes = defaultdict(list)
    for day, session in sessions.items():
        key = next((k for k, (a, b) in WINDOWS.items() if a <= day <= b), None)
        eligible = ()
        if key:
            eligible = freeze(config, day, previous, members, stream, daily).symbols
            sizes[key].append(len(eligible))
        replay_day(engine, session, data, eligible, groups.get(key, {}), skip_final=skip_final)
        previous.append(session)
    return dict(config=config.config_hash(), names=names, pool_sizes=sizes, skip_final=skip_final,
                results={k: {slip: compare(arms) for slip, arms in group.items()}
                         for k, group in groups.items()})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stocks", type=Path, required=True)
    parser.add_argument("--trend", type=Path, required=True)
    parser.add_argument("--types", type=Path, required=True)
    parser.add_argument("--skip-final", action="store_true",
                        help="仅在基准也有下一根开盘报价的时段提前检查")
    args = parser.parse_args()
    print(json.dumps(run(args.stocks, args.trend, args.types, skip_final=args.skip_final),
                     indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
