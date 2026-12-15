"""以已完成日线生成港股策略专用的交易日股票池。"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import date, datetime, time as wall_time, timedelta
from hashlib import sha256
import json
from itertools import batched
from math import isfinite
from pathlib import Path
from time import monotonic, sleep

from dotenv import load_dotenv

from investing_algorithm_framework import LongbridgeClient, LongbridgeOAuthCredential
from investing_algorithm_framework.infrastructure.longbridge import _quote_request, sdk
from investing_algorithm_framework.infrastructure.longbridge.history_fallback import (
    YahooHistoryError, history_quota_exhausted, yahoo_candles,
)
from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

if not __package__:
    import sys

    script = Path(__file__).resolve()
    sys.path.insert(0, str(script.parents[4]))
    __package__ = f"examples.algorithm_examples.strategies_showcase.{script.parent.name}"

from .backtest import hk_symbol
from .config import load_config
from .hk_broker import enum_name, utc
from .market import Bar, HK, exchange_sessions
from .universe import DailyFactors, percentiles


ROOT = Path(__file__).resolve().parent
DEFAULT_WATCH_CONFIG = ROOT / "configs/watch/hk.yaml"
RECENT_DAILY_WINDOW = timedelta(days=14)
WATCH_POLICY_VERSION = 2


@dataclass(frozen=True)
class WatchSettings:
    candidate_source: str
    refresh_at: str
    lookback_days: int
    minimum_complete_sessions: int
    max_symbols: int
    max_per_sector: int
    minimum_price_hkd: float
    min_average_turnover_hkd: float
    minimum_atr_pct: float
    maximum_atr_pct: float
    minimum_efficiency: float
    minimum_excess_return: float
    relative_strength_percentile: float
    one_lot_risk_atr: float
    candidates: dict

    @property
    def sectors(self):
        return {symbol: sector for sector, symbols in self.candidates.items() for symbol in symbols}


def load_watch(path, config):
    import yaml

    with Path(path).open(encoding="utf-8") as stream:
        data = yaml.safe_load(stream)
    if not isinstance(data, dict) or not isinstance(data.get("candidates"), dict):
        raise ValueError("Candidates must map sectors to Hong Kong stock codes")
    if any(not key or not isinstance(values, list) or not values for key, values in data["candidates"].items()):
        raise ValueError("Each watch sector must contain symbols")
    data["candidates"] = {key: [hk_symbol(str(s)) for s in values]
                          for key, values in data["candidates"].items()}
    data.setdefault("candidate_source", "configured")
    rules = WatchSettings(**data)
    clock = wall_time.fromisoformat(rules.refresh_at)
    if not wall_time(6) <= clock <= wall_time(9, 15):
        raise ValueError("Use a Hong Kong premarket refresh time")
    n = len(rules.sectors)
    if rules.candidate_source not in {"hk_market", "configured"}:
        raise ValueError("Use hk_market or configured for the candidate source")
    if n != sum(map(len, rules.candidates.values())) or not 1 <= rules.max_symbols <= 100:
        raise ValueError("Use unique candidates and a watch limit of 1-100")
    if rules.candidate_source == "configured" and rules.max_symbols > n:
        raise ValueError("The watch limit exceeds the configured candidate list")
    if not 1 <= rules.max_per_sector <= rules.max_symbols:
        raise ValueError("Invalid maximum number of names per sector")
    if rules.minimum_complete_sessions < max(6, config.universe.atr_period,
                                              config.universe.ema_period, config.regime.er_period + 1,
                                              config.universe.relative_strength_period + 1,
                                              config.universe.average_volume_period):
        raise ValueError("Daily warmup is shorter than the configured indicators")
    if not rules.minimum_complete_sessions * 1.4 <= rules.lookback_days <= 360:
        raise ValueError("Invalid daily history length")
    if not (0 < rules.minimum_price_hkd and 0 < rules.min_average_turnover_hkd
            and 0 < rules.minimum_atr_pct <= rules.maximum_atr_pct <= 1
            and 0 <= rules.minimum_efficiency <= 1 and -1 < rules.minimum_excess_return <= 1
            and 0 <= rules.relative_strength_percentile <= 1 and 0 < rules.one_lot_risk_atr <= 3):
        raise ValueError("Invalid Hong Kong watch thresholds")
    return rules


def snapshot_key(rules, config):
    from dataclasses import asdict

    policy = [WATCH_POLICY_VERSION, asdict(rules), config.to_dict()["universe"], config.to_dict()["risk"],
              config.to_dict()["regime"], config.execution.fee_bps, config.execution.slippage_bps]
    return sha256(json.dumps(policy, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def no_browser(_):
    raise RuntimeError("Authorize the configured paper OAuth client on this machine first")


def as_of_session(day, now, days):
    try:
        previous = max(date_ for date_ in days if date_ < day)
    except ValueError as exc:
        raise ValueError("Required previous HKEX session is unavailable") from exc
    if day not in days or now < days[previous].close + timedelta(minutes=15):
        raise ValueError("The required previous trading day is not finalized")
    return previous


class DailyQuotes:
    def __init__(self, quote, api, sessions, today):
        self.quote = quote
        self.api = api
        self.sessions = sessions
        self.today = today
        self.last_request = None
        self.quota_symbols = set()
        self.yahoo_adjusted = set()
        self.yahoo_references = {}

    def uses_recent(self, end):
        return self.today - RECENT_DAILY_WINDOW <= end <= self.today

    def last_candles(self, symbol, begin, end, mode):
        if symbol not in self.quota_symbols:
            try:
                return self.longbridge_candles(symbol, begin, end, mode)
            except Exception as exc:
                if not history_quota_exhausted(exc):
                    raise
                self.quota_symbols.add(symbol)
        adjusted = mode == self.api.AdjustType.ForwardAdjust
        candles = yahoo_candles(symbol, begin, end, "1d", adjusted=adjusted)
        if adjusted:
            self.yahoo_adjusted.add(symbol)
            for candle in candles:
                if candle.timestamp.astimezone(HK).date() == end:
                    self.yahoo_references[symbol, end] = candle.reference_close
        return candles

    def longbridge_candles(self, symbol, begin, end, mode):
        recent = self.uses_recent(end)
        if self.last_request is not None:
            interval = 0.28 if recent else 0.56
            sleep(max(0, interval - (monotonic() - self.last_request)))
        self.last_request = monotonic()
        if recent:
            count = (self.today - begin).days + 3
            method = self.quote.candlesticks
            args = symbol, self.api.Period.Day, count, mode, self.api.TradeSessions.Intraday
        else:
            method = self.quote.history_candlesticks_by_date
            args = symbol, self.api.Period.Day, mode, begin, end, self.api.TradeSessions.Intraday
        try:
            return _quote_request(method, *args)
        except Exception as exc:
            if not daily_request_timed_out(exc):
                raise
        sleep(1)
        return _quote_request(method, *args)

    def normalized(self, symbol, raw, begin, end):
        rows = {}
        invalid = set()
        for candle in raw:
            day = utc(candle.timestamp).astimezone(HK).date()
            if day not in self.sessions or not begin <= day <= end or day in invalid:
                continue
            values = tuple(float(getattr(candle, key))
                           for key in ("open", "high", "low", "close", "volume", "turnover"))
            o, high, low, close, volume, turnover = values
            if not all(isfinite(x) for x in values) or not (
                0 < low <= min(o, close) <= max(o, close) <= high and volume >= 0 and turnover >= 0
            ):
                invalid.add(day)
                rows.pop(day, None)
                continue
            session = self.sessions[day]
            entry = (Bar(symbol, session.open, session.close, o, high, low, close, volume), turnover)
            if day in rows and entry != rows[day]:
                invalid.add(day)
                rows.pop(day)
            else:
                rows[day] = entry
        return rows, invalid

    def adjusted(self, symbol, begin, end):
        raw = self.last_candles(symbol, begin, end, self.api.AdjustType.ForwardAdjust)
        return self.normalized(symbol, raw, begin, end)

    def reference(self, symbol, day):
        if (symbol, day) in self.yahoo_references:
            return self.yahoo_references[symbol, day]
        raw = self.last_candles(symbol, day, day, self.api.AdjustType.NoAdjust)
        rows, _ = self.normalized(symbol, raw, day, day)
        entry = rows.get(day)
        return entry[0].close if entry else None


def daily_request_timed_out(exc):
    return isinstance(exc, (TimeoutError, ConnectionError)) or "request timeout" in str(exc).lower()


def build_factors(config, rows, expected):
    if not all(day in rows for day in expected):
        return None
    factors = DailyFactors(config.universe, config.regime.er_period)
    for day, (bar, turnover) in sorted(rows.items()):
        factors.update(day, bar, turnover=turnover)
    return factors


def price_risk(row, config, rules):
    close, atr_pct, lot = row["reference_close"], row["atr_pct"], row["lot_size"]
    rate = (config.execution.fee_bps + config.execution.slippage_bps) / 10_000
    one_lot = close * lot * (1 + rate)
    estimated_loss = close * lot * (atr_pct * rules.one_lot_risk_atr + 2 * rate)
    row.update(one_lot_cost_hkd=one_lot, one_lot_risk_hkd=estimated_loss)
    if one_lot > config.risk.capital * config.risk.max_position_weight:
        return "board_lot_over_position_budget"
    if estimated_loss > config.risk.capital * config.risk.risk_per_trade:
        return "board_lot_over_risk_budget"
    return None


def eligible_security(row):
    return bool(row and row.exchange == "SEHK" and row.currency == "HKD"
                and enum_name(row.board) == "HKEquity" and row.lot_size > 0)


def market_candidates(quote, api, config, rules, day, previous, known, progress):
    records = _quote_request(quote.security_list, api.Market.HK)
    symbols = list(dict.fromkeys(r.symbol for r in records if r.symbol.endswith(".HK")))
    if not symbols:
        raise RuntimeError("Longbridge returned an empty HK market security list")
    progress({"stage": "market_metadata", "market_symbols": len(symbols)})
    metadata = {}
    for batch in batched(symbols, 500):
        for item in _quote_request(quote.static_info, list(batch)):
            metadata[item.symbol] = item
    if len(set(metadata) & set(symbols)) < 0.95 * len(symbols):
        raise RuntimeError("Longbridge static quote response covers fewer than 95% of the HK market list")
    unknown = "未分类"
    groups = rules.sectors
    audit = {}
    eligible = []
    for symbol in symbols:
        item = metadata.get(symbol)
        sector = groups.get(symbol, unknown)
        if eligible_security(item):
            eligible.append(symbol)
        else:
            audit[symbol] = {
                "symbol": symbol, "sector": sector,
                "status": "ineligible_security" if item else "missing_security_metadata",
            }
    progress({"stage": "market_quotes", "market_symbols": len(symbols),
              "eligible_hkd_securities": len(eligible)})
    quotes = {}
    for batch in batched(eligible, 400):
        for row in _quote_request(quote.quote, list(batch)):
            quotes[row.symbol] = row
    queue = []
    rate = (config.execution.fee_bps + config.execution.slippage_bps) / 10_000
    budget = config.risk.capital * config.risk.max_position_weight
    for symbol in eligible:
        item, row = metadata[symbol], quotes.get(symbol)
        sector = groups.get(symbol, unknown)
        prior, priority = None, 0
        if row is not None:
            stamp_day = utc(row.timestamp).astimezone(HK).date()
            if stamp_day == day and row.prev_close:
                prior = float(row.prev_close)
            # 只用指定前一交易日的收盘价进行价格和资金预筛。
            if stamp_day == previous:
                prior = float(row.last_done or 0)
                priority = float(row.turnover or 0)
            elif stamp_day == day and prior:
                priority = prior * (item.total_shares or 0)
        if prior is not None and isfinite(prior) and prior > 0:
            lot_cost = prior * item.lot_size * (1 + rate)
            reason = ("snapshot_price_below_minimum" if prior < rules.minimum_price_hkd else
                      "snapshot_lot_over_position_budget" if lot_cost > budget else None)
            if reason:
                audit[symbol] = {"symbol": symbol, "sector": sector, "status": reason,
                                 "reference_close": prior, "lot_size": item.lot_size,
                                 "one_lot_cost_hkd": lot_cost}
                continue
        else:
            prior = None
        queue.append((symbol, item, sector, prior, priority if isfinite(priority) else 0))
    # 已取过历史数据的标的优先，其余按已知流动性或昨收估算市值。
    queue.sort(key=lambda entry: (entry[0] not in known, -entry[4], entry[0]))
    return audit, queue, {"market_symbols": len(symbols), "eligible_hkd_securities": len(eligible)}


def rank_watch(eligible, rules):
    ranks = {key: percentiles({symbol: row[key] for symbol, row in eligible.items()})
             for key in ("relative_strength", "efficiency", "momentum", "average_turnover_hkd")}
    weight = {"relative_strength": 0.4, "efficiency": 0.3, "momentum": 0.2, "average_turnover_hkd": 0.1}
    for symbol, row in eligible.items():
        row["relative_strength_percentile"] = ranks["relative_strength"][symbol]
        row["score"] = sum(ranks[key][symbol] * weight[key] for key in ranks)
    sector_counts = {}
    selected = []
    for symbol in sorted(eligible, key=lambda s: (-eligible[s]["score"], s)):
        row = eligible[symbol]
        sector = row["sector"]
        if row["relative_strength_percentile"] < rules.relative_strength_percentile:
            row["status"] = "relative_rank_below_cutoff"
        elif sector != "未分类" and sector_counts.get(sector, 0) >= rules.max_per_sector:
            row["status"] = "sector_limit"
        elif len(selected) >= rules.max_symbols:
            row["status"] = "watch_size_limit"
        else:
            row["status"] = "selected"
            selected.append(row)
            sector_counts[sector] = sector_counts.get(sector, 0) + 1
    return selected


def evaluate_candidate(config, rules, source, symbol, item, sector, begin, previous, expected,
                       benchmark, reference=None):
    row = {"symbol": symbol, "sector": sector}
    if not item:
        return {**row, "status": "missing_security_metadata"}, False
    if not eligible_security(item):
        return {**row, "status": "ineligible_security"}, False
    rows, invalid = source.adjusted(symbol, begin, previous)
    factors = build_factors(config, rows, expected)
    row.update(name=item.name_hk, lot_size=int(item.lot_size), daily_bars=len(rows),
               invalid_daily_bars=sorted(d.isoformat() for d in invalid))
    if factors is None or previous not in rows or not rows[previous][0].volume or not rows[previous][1]:
        return {**row, "status": "incomplete_or_inactive_daily_history"}, False
    close = rows[previous][0].close
    row.update(adjusted_close=close, ema=factors.ema, atr_pct=factors.atr.atr / close,
               average_turnover_hkd=factors.liquidity, efficiency=factors.er.value,
               relative_strength=factors.strength - benchmark.strength, momentum=factors.momentum)
    checks = (
        (close <= factors.ema, "below_ema"),
        (factors.liquidity < rules.min_average_turnover_hkd, "low_hkd_turnover"),
        (not rules.minimum_atr_pct <= row["atr_pct"] <= rules.maximum_atr_pct, "atr_out_of_range"),
        (factors.er.value < rules.minimum_efficiency, "low_efficiency"),
        (row["relative_strength"] < rules.minimum_excess_return, "underperforming_benchmark"),
    )
    rejected = next((status for failed, status in checks if failed), None)
    if rejected is not None:
        return {**row, "status": rejected}, False
    if reference is None:
        reference = source.reference(symbol, previous)
    if reference is None or reference < rules.minimum_price_hkd:
        return {**row, "status": "missing_or_low_unadjusted_close"}, False
    row["reference_close"] = reference
    rejected = price_risk(row, config, rules)
    return {**row, "status": rejected or "eligible"}, rejected is None


def screen(client, config, rules, day, now, *, known=(), progress=lambda _: None):
    begin = day - timedelta(days=rules.lookback_days)
    sessions = exchange_sessions(begin, day, HK)
    previous = as_of_session(day, now, sessions)
    expected = [date_ for date_ in sessions if date_ <= previous][-rules.minimum_complete_sessions:]
    source = DailyQuotes(client.quote, sdk(), sessions, now.astimezone(HK).date())
    benchmark_rows, invalid_benchmark = source.adjusted(config.universe.benchmark, begin, previous)
    benchmark = build_factors(config, benchmark_rows, expected)
    if len(expected) < rules.minimum_complete_sessions or benchmark is None:
        raise RuntimeError("Incomplete benchmark history through the required session")
    if rules.candidate_source == "hk_market":
        audit, queue, counts = market_candidates(client.quote, source.api, config, rules, day,
                                                 previous, set(known), progress)
    else:
        metadata = {item.symbol: item for item in _quote_request(client.quote.static_info, list(rules.sectors))}
        if len(set(metadata) & set(rules.sectors)) < 0.95 * len(rules.sectors):
            raise RuntimeError("Longbridge static quote response covers fewer than 95% of the configured candidates")
        queue = [(s, metadata.get(s), sector, None, 0) for s, sector in rules.sectors.items()]
        audit, counts = {}, {"market_symbols": None, "eligible_hkd_securities": None}
    counts["daily_candidates"] = len(queue)
    counts["daily_checked"] = 0
    counts["daily_request_failed"] = 0
    counts["yfinance_daily_failed"] = 0
    eligible = {}
    for index, (symbol, item, sector, reference, _) in enumerate(queue):
        if index % 25 == 0:
            progress({"stage": "daily_history", **counts})
        try:
            row, accepted = evaluate_candidate(config, rules, source, symbol, item, sector,
                                               begin, previous, expected, benchmark, reference)
        except YahooHistoryError as exc:
            counts["yfinance_daily_failed"] += 1
            audit[symbol] = {"symbol": symbol, "sector": sector, "status": "yfinance_daily_unavailable",
                             "history_error": str(exc)}
            continue
        except Exception as exc:
            code = str(getattr(exc, "code", ""))
            if code in {"301603", "301604"}:
                row, accepted = {"symbol": symbol, "sector": sector, "status": "historical_unavailable",
                                 "provider_code": code}, False
            elif daily_request_timed_out(exc):
                counts["daily_request_failed"] += 1
                audit[symbol] = {"symbol": symbol, "sector": sector, "status": "daily_request_failed"}
                continue
            else:
                raise RuntimeError(f"Screening stopped at {symbol}: {exc}") from exc
        counts["daily_checked"] += 1
        if symbol in source.yahoo_adjusted:
            row.update(history_source="yfinance", turnover_source="estimated_from_close_volume")
        elif symbol in source.quota_symbols:
            row["reference_price_source"] = "yfinance"
        audit[symbol] = row
        if accepted:
            eligible[symbol] = row
    selected = rank_watch(eligible, rules)
    counts["passed_before_rank"] = len(eligible)
    counts["selected"] = len(selected)
    counts["yfinance_daily"] = sum(row.get("history_source") == "yfinance" for row in audit.values())
    counts["historical_quota_unchecked"] = 0
    failures = counts["daily_request_failed"] + counts["yfinance_daily_failed"]
    if queue and not counts["daily_checked"] and failures:
        raise RuntimeError("No eligible daily history request completed")
    coverage = "partial" if failures else "complete"
    progress({"stage": "complete", **counts})
    return {
        "trade_date": day.isoformat(), "as_of": previous.isoformat(),
        "created_at": datetime.now(HK).isoformat(), "benchmark": config.universe.benchmark,
        "benchmark_return": benchmark.strength,
        "benchmark_source": "yfinance" if config.universe.benchmark in source.yahoo_adjusted else "longbridge",
        "source": "Longbridge with yfinance quota fallback",
        "daily_endpoint": "recent" if source.uses_recent(previous) else "history_by_date",
        "invalid_benchmark_bars": sorted(d.isoformat() for d in invalid_benchmark),
        "policy": snapshot_key(rules, config), "selected": selected, "audit": list(audit.values()),
        "candidate_source": rules.candidate_source, "coverage": coverage,
        "counts": counts, "max_symbols": rules.max_symbols,
    }


class DailyWatch:
    def __init__(self, directory, config, rules, client_id):
        self.directory, self.config, self.rules, self.client_id = directory, config, rules, client_id
        self.key = snapshot_key(rules, config)
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hk-watch")
        self.job = None
        self.next_retry = None
        self.error = None
        self._checked = None
        self._snapshot = None

    def path(self, day):
        return self.directory / f"{day.isoformat()}.json"

    def close(self):
        self.executor.shutdown(wait=True, cancel_futures=True)

    def publish(self, day, now):
        client = LongbridgeClient(LongbridgeOAuthCredential(self.client_id), paper=True, trading_enabled=False,
                                  quote_transport="http", on_open_url=no_browser)
        try:
            known = set()
            for file in sorted(self.directory.glob(f"{day:%Y-%m}-*.json"), reverse=True)[:3]:
                snapshot = json.loads(file.read_text(encoding="utf-8"))
                known.update(row["symbol"] for row in snapshot["audit"] if row.get("daily_bars"))

            def progress(data):
                atomic_json(self.directory / "progress.json",
                            {"trade_date": day.isoformat(), "updated_at": datetime.now(HK).isoformat(), **data})

            result = screen(client, self.config, self.rules, day, now, known=known, progress=progress)
            atomic_json(self.path(day), result)
            return result
        finally:
            client.close()

    def read(self, day, previous):
        file = self.path(day)
        mtime = file.stat().st_mtime_ns if file.is_file() else None
        if mtime is None:
            return None
        check = (day, previous, mtime)
        if self._checked != check:
            snapshot = json.loads(file.read_text(encoding="utf-8"))
            self._checked = check
            self._snapshot = None
            if (snapshot["trade_date"] == day.isoformat() and snapshot["as_of"] == previous.isoformat()
                    and snapshot["policy"] == self.key and snapshot.get("coverage") != "quota_limited"):
                selected = snapshot["selected"]
                audit = {row["symbol"]: row for row in snapshot["audit"]}
                if (len(selected) > self.rules.max_symbols
                        or len({r["symbol"] for r in selected}) != len(selected)
                        or any(audit.get(r["symbol"]) != r or r["status"] != "selected"
                               or (self.rules.candidate_source == "configured" and
                                   r["sector"] != self.rules.sectors.get(r["symbol"]))
                               or not isfinite(r["relative_strength"])
                               or not isfinite(r["average_turnover_hkd"]) for r in selected)):
                    raise ValueError("Invalid daily watch snapshot")
                self._snapshot = snapshot
        return self._snapshot

    def get(self, now, sessions, *, refresh=True):
        local = now.astimezone(HK)
        day = local.date()
        if self.job is not None and self.job.done():
            try:
                self.job.result()
                self.error = None
            except Exception as exc:
                self.error = str(exc)
                self.next_retry = now + timedelta(minutes=10)
            finally:
                self.job = None
        if day not in sessions:
            return None, "non_trading_day"
        previous = as_of_session(day, now, sessions)
        try:
            snapshot = self.read(day, previous)
        except (ValueError, KeyError, TypeError, OSError) as exc:
            snapshot = None
            self.error = str(exc)
        if snapshot is not None:
            self.error = None
            return snapshot, "ready"
        if local.time() < wall_time.fromisoformat(self.rules.refresh_at):
            return None, "waiting_for_refresh"
        if refresh and self.job is None and (self.next_retry is None or now >= self.next_retry):
            self.job = self.executor.submit(self.publish, day, now)
        return None, "refreshing" if self.job is not None else "unavailable"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "configs/hk_paper.yaml")
    parser.add_argument("--watch-config", type=Path, default=DEFAULT_WATCH_CONFIG)
    parser.add_argument("--directory", type=Path, default=ROOT / "resources/hk-paper/watch")
    parser.add_argument("--env", type=Path)
    parser.add_argument("--trade-date", type=date.fromisoformat)
    args = parser.parse_args()
    if args.env:
        load_dotenv(args.env, encoding="utf-8-sig", override=True)
    credential = LongbridgeOAuthCredential()
    credential.initialize()
    config = load_config(args.config)
    if config.session.timezone != str(HK):
        parser.error("Use the Hong Kong strategy configuration")
    rules = load_watch(args.watch_config, config)
    now = datetime.now(HK)
    day = args.trade_date or now.date()
    watch = DailyWatch(args.directory, config, rules, credential.client_id)
    try:
        days = exchange_sessions(day - timedelta(days=15), day, HK)
        prior = as_of_session(day, now, days)
        result = watch.read(day, prior) or watch.publish(day, now)
        print(json.dumps({key: result[key] for key in ("trade_date", "as_of", "coverage", "counts", "selected")},
                         ensure_ascii=False, indent=2))
    finally:
        watch.close()


if __name__ == "__main__":
    main()
