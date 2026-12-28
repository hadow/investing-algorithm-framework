"""开盘前冻结的普通股名单。选股价格和成交额始终使用未复权口径。"""

import csv
from dataclasses import dataclass, replace
from datetime import date, datetime
from itertools import chain
import json
from math import fsum, isfinite, sqrt
from pathlib import Path
import re
from statistics import median

import pandas as pd

from ...market_data import DAY, NY
from ..config import _unique_keys
from ..market import _symbol, _utc
from .intraday_rank import percentile
from .market_filter import index_symbols


@dataclass(frozen=True)
class Member:
    symbol: str
    security_type: str
    available_at: datetime | None = None


@dataclass(frozen=True)
class Membership:
    snapshots: dict[date, tuple[Member, ...]]
    fixed: tuple[Member, ...] = ()

    @property
    def symbols(self):
        # 只供预加载缓存，不能据此推断某一天的成员或输出未来标的。
        return {m.symbol for m in chain(self.fixed, *self.snapshots.values())}

    def visible(self, day, cutoff):
        rows = self.fixed or self.snapshots.get(day, ())
        known = {}
        for row in rows:
            if row.available_at is not None and row.available_at > cutoff:
                continue
            if row.symbol in known:
                raise ValueError(f"{day} 的成员重复 {row.symbol}")
            known[row.symbol] = row
        return known


def read_membership(path=None, symbols=None):
    """日期表示精确生效交易日。简写名单由提供方声明为普通股。"""
    if bool(path) == bool(symbols):
        raise ValueError("请在 --membership 与 --symbols 中选择一种名单来源")
    if symbols:
        return Membership({}, tuple(Member(_symbol(s), "common_stock") for s in symbols))

    path = Path(path)
    snapshots = {}

    def append(day, item):
        if isinstance(item, str):
            item = {"symbol": item, "security_type": "common_stock"}
        if not isinstance(item, dict):
            raise ValueError("成员必须为代码或包含 symbol 的记录")
        stamp = item.get("available_at")
        member = Member(_symbol(item.get("symbol")), str(item.get("security_type", "")).strip().lower(),
                        _utc(stamp, "available_at") if stamp else None)
        snapshots.setdefault(day, []).append(member)

    with path.open(encoding="utf-8-sig", newline="") as stream:
        if path.suffix.lower() == ".json":
            data = json.load(stream, object_pairs_hook=_unique_keys)
            if not isinstance(data, dict):
                raise ValueError("成员 JSON 须为日期到完整名单的映射")
            for key, rows in data.items():
                if not isinstance(rows, list):
                    raise ValueError("每个交易日须提供数组")
                day = date.fromisoformat(key)
                snapshots[day] = []
                for row in rows:
                    append(day, row)
        elif path.suffix.lower() == ".csv":
            reader = csv.DictReader(stream)
            fields = [name.strip().lower() for name in reader.fieldnames or ()]
            if len(set(fields)) != len(fields):
                raise ValueError("成员 CSV 列名不能重复")
            reader.fieldnames = fields
            # 既有研究名单没有历史生效日，必须沿用固定池风险标记。
            if set(fields) == {"symbol", "asset", "group"}:
                fixed = tuple(Member(_symbol(row["symbol"]),
                                     "common_stock" if row["asset"] == "stock" else "other")
                              for row in reader)
                if not fixed:
                    raise ValueError("固定研究名单为空")
                return Membership({}, fixed)
            if not {"date", "symbol", "security_type"} <= set(fields):
                raise ValueError("逐日成员 CSV 须含 Date、Symbol 和 Security_Type")
            for row in reader:
                append(date.fromisoformat(row["date"]), row)
        else:
            raise ValueError("成员文件只支持 .csv 或 .json")
    return Membership({day: tuple(rows) for day, rows in snapshots.items()})


@dataclass(frozen=True)
class Daily:
    close: float
    volume: float
    turnover: float | None
    available_at: datetime


def read_daily(path, sessions, symbols):
    """支持多股日线及单股 SYMBOL-起日-止日.parquet 缓存。日期标签不代表可见时间。"""
    path = Path(path)
    paths = sorted(path.glob("*.parquet")) if path.is_dir() else [path]
    if not paths:
        raise ValueError("日线目录中没有 Parquet 文件")
    daily = {}
    for file in paths:
        match = re.fullmatch(r"(.+\.US)-\d{4}-\d{2}-\d{2}-\d{4}-\d{2}-\d{2}", file.stem)
        if file.suffix == ".parquet":
            frame = pd.read_parquet(file)
        elif file.suffix == ".csv":
            frame = pd.read_csv(file)
        else:
            raise ValueError("日线缓存只支持 .csv 或 .parquet")
        if any(frame.index.names):
            frame = frame.reset_index()
        frame.columns = frame.columns.str.lower()
        if "symbol" not in frame and match:
            frame["symbol"] = match[1]
        if (not frame.columns.is_unique or not {"symbol", "close", "volume"} <= set(frame)
                or not {"date", "datetime"}.intersection(frame)):
            raise ValueError(f"日线须含代码、日期、收盘价、成交量且列名不重复 {file.name}")
        for row in frame.itertuples(index=False):
            symbol = _symbol(row.symbol)
            if symbol not in symbols:
                continue
            day = (date.fromisoformat(str(row.date)) if hasattr(row, "date")
                   else _utc(row.datetime, "Datetime").astimezone(NY).date())
            if day not in sessions:
                continue
            session = sessions[day]
            if getattr(row, "adjustment", "raw") != "raw":
                raise ValueError("选股只接受未复权日线")
            visible = _utc(getattr(row, "available_at", session.close), "available_at")
            if visible < session.close:
                raise ValueError("日线不能早于交易所收盘可见")
            amount = getattr(row, "turnover", None)
            item = Daily(float(row.close), float(row.volume),
                         None if pd.isna(amount) else float(amount), visible)
            if (not isfinite(item.close) or item.close <= 0 or not isfinite(item.volume)
                    or item.volume < 0 or (item.turnover is not None and
                                           (not isfinite(item.turnover) or item.turnover < 0))):
                raise ValueError(f"{symbol} {day} 日线无效")
            daily.setdefault((symbol, day), []).append(item)
    return daily


@dataclass(frozen=True)
class Selection:
    symbol: str
    previous_close: float | None
    average_turnover: float | None
    estimated_days: int
    reason: str

    @classmethod
    def from_record(cls, row):
        """旧成交额快照保持原样，不用新规则填补当年的因子。"""
        return QualitySelection(**row) if "quality_score" in row else cls(**row)


@dataclass(frozen=True)
class QualitySelection(Selection):
    volume_ratio_5_15: float | None
    trend_consistency_10: float
    turnover_percentile: float
    volume_percentile: float
    trend_percentile: float
    quality_score: float


def quality_factors(bars, allow_short):
    """仅用同一组已闭合的 20 根日线。分离量能基线，避免近期放量抬高自己的分母。"""
    volumes = [bar.volume for bar in bars]
    ratio = None
    if None not in volumes:
        baseline = median(volumes[:-5])
        if baseline > 0:
            ratio = median(volumes[-5:]) / baseline
    # 收益均值 / 均方根：连续同向优于一次跳涨，平盘取零。双向策略对称评价。
    closes = [bar.close for bar in bars[-11:]]
    changes = [b / a - 1 for a, b in zip(closes, closes[1:])]
    scale = sqrt(len(changes) * fsum(x * x for x in changes))
    trend = fsum(changes) / scale if scale else 0.0
    return ratio, abs(trend) if allow_short else trend


def quality_order(eligible, factors):
    """只在满足硬门槛的普通股中比较。沿用盘中平均百分位和并列处理。"""
    activity = [factors[r.symbol][0] for r in eligible]
    stability = [factors[r.symbol][1] for r in eligible]
    liquidity = percentile([r.average_turnover for r in eligible], True)
    volume = percentile(activity, True)
    trend = percentile(stability, True)
    scores = []
    for i, row in enumerate(eligible):
        # 缺量或历史中位数为零时没有可验证的放量贡献，不把它当成无限倍放量。
        v = volume[i] if activity[i] is not None else 0
        score = (liquidity[i] + v + trend[i]) / 3
        scores.append((score, QualitySelection(
            row.symbol, row.previous_close, row.average_turnover, row.estimated_days, row.reason,
            activity[i], stability[i], float(liquidity[i]), float(v), float(trend[i]), float(score))))
    # 入参已按成交额降序、代码升序，同分时保留该顺序。
    return [row for _, row in sorted(scores, key=lambda pair: pair[0], reverse=True)]


@dataclass(frozen=True)
class Pool:
    day: date
    cutoff: datetime
    selected: tuple[Selection, ...]
    excluded: tuple[Selection, ...]
    warnings: tuple[str, ...]

    @property
    def symbols(self):
        return tuple(row.symbol for row in self.selected)

    def monitor(self, config, held, pending):
        return sorted({*self.symbols, *held, *pending, *index_symbols(config)})

    def take(self, limit, failed=()):
        """从完整日线排名依次取股，预热缺数不改变其他股票的分数和名次。"""
        selected, excluded = [], list(self.excluded)
        for row in self.selected:
            if row.symbol in failed:
                excluded.append(replace(row, reason="warmup_unavailable"))
            elif len(selected) < limit:
                selected.append(row)
            else:
                excluded.append(replace(row, reason="outside_top_n"))
        return replace(self, selected=tuple(selected),
                       excluded=tuple(sorted(excluded, key=lambda row: row.symbol)))


def freeze(config, day, previous, membership, stream, daily=None):
    ranked = rank_pool(config, day, previous, membership, stream, daily)
    return ranked.take(config.universe.max_symbols)


def rank_pool(config, day, previous, membership, stream, daily=None):
    """previous 为连续交易日，末项必须是 D−1。原始日线只在截止时点读取一次。"""
    settings = config.universe
    if (not previous or previous[-1].date >= day
            or any(a.date >= b.date for a, b in zip(previous, previous[1:]))):
        raise ValueError("选股日线窗口必须严格递增且早于目标交易日")
    cutoff = previous[-1].close
    if stream.now != cutoff:
        raise ValueError("必须在前一交易日收盘批次结束时冻结名单")
    members = membership.visible(day, cutoff)
    quality = config.calendar == "XNYS" and settings.ranking == "quality"
    factors = {}
    warnings = []
    if membership.fixed:
        warnings.append("fixed_list_survivorship_bias")
    elif not members:
        warnings.append("no_visible_members")
    elif any(m.available_at is None for m in members.values()):
        warnings.append("membership_assumed_known_at_previous_close")

    def evaluate(symbol, member):
        market = "HK" if config.calendar == "XHKG" else "US"
        if (symbol in (settings.benchmark, settings.comparison) or not symbol.endswith("." + market)
                or member.security_type != "common_stock"):
            return Selection(symbol, None, None, 0, f"not_{market.lower()}_common_stock")
        amounts = []
        bars = []
        estimated = 0
        close = None
        for session in previous[-settings.lookback_days:]:
            if daily is None:
                bar = stream.closed[symbol][DAY].get(session.close)
            else:
                # 迟到的日线或修订不能改变先前的选股决定。
                visible = {item for item in daily.get((symbol, session.date), ())
                           if item.available_at <= cutoff}
                if len({(b.close, b.volume, b.turnover) for b in visible}) > 1:
                    return Selection(symbol, None, None, estimated, "daily_conflict")
                bar = next(iter(visible), None)
            if bar is None or bar.available_at > cutoff:
                continue
            if session.close == cutoff:
                close = bar.close
            amount = bar.turnover
            if amount is None:
                if bar.volume is None:
                    continue
                amount = bar.close * bar.volume
                estimated += 1
            amounts.append(amount)
            bars.append(bar)
        if len(amounts) != settings.lookback_days:
            return Selection(symbol, close, None, estimated, "incomplete_daily_window")
        average = fsum(amounts) / settings.lookback_days
        reason = ""
        if close < settings.min_price:
            reason = "below_min_price"
        elif average < settings.min_average_dollar_volume:
            reason = "below_min_turnover"
        elif quality:
            factors[symbol] = quality_factors(bars, config.allow_short)
        return Selection(symbol, close, average, estimated, reason)

    eligible, excluded = [], []
    for symbol, member in members.items():
        result = evaluate(symbol, member)
        (excluded if result.reason else eligible).append(result)
    eligible.sort(key=lambda row: (-row.average_turnover, row.symbol))
    if quality:
        eligible = quality_order(eligible, factors)
    return Pool(day, cutoff, tuple(eligible), tuple(excluded), tuple(warnings))
