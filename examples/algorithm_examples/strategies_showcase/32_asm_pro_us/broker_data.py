"""长桥模拟账户只读预检和隔离的历史预热缓存。"""

import argparse
from datetime import timedelta, timezone
import json
from math import isfinite
from pathlib import Path
import sys
from threading import Lock

if not __package__:
    script = Path(__file__).resolve()
    sys.path.insert(0, str(script.parents[4]))
    __package__ = f"examples.algorithm_examples.strategies_showcase.{script.parent.name}"

from investing_algorithm_framework import LongbridgeClient
from investing_algorithm_framework.infrastructure.longbridge import _quote_request, sdk
from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from .config import load_config
from .doctor import DEFAULT_CONFIG
from .market import MINUTE, NY, _observation, xnys_sessions
from .quotes import QuoteError, Quotes, category, credential, now_utc, require_cache, security
from .universe import Daily, freeze, read_membership


ROOT = Path(__file__).parent
DIRECTORY = ROOT / "resources" / "longbridge-paper"


class PaperClient(LongbridgeClient):
    """保留框架订阅与重连缓存，额外保存已确认分钟的真实到达时间。"""

    def __init__(self, env):
        super().__init__(credential(env), paper=True, trading_enabled=False,
                         on_open_url=require_cache, yahoo_warmup=False)
        self.received = []
        self.receive_lock = Lock()

    def _on_candlestick(self, symbol, event):
        if event.is_confirmed and event.period == sdk().Period.Min_1:
            with self.receive_lock:
                now = now_utc()
                item = event.candlestick
                start = item.timestamp.astimezone(timezone.utc)
                if start + MINUTE <= now:
                    self.received.append(_observation(item, symbol, start, now, False))
        super()._on_candlestick(symbol, event)

    def drain(self):
        with self.receive_lock:
            rows, self.received = self.received, []
            return rows, now_utc()


def paper_client(env):
    # 只在专用入口创建模拟账户连接，所有检查期间保持写开关关闭。
    return PaperClient(env)


def account_state(client):
    if client.paper is not True:
        raise ValueError("仅允许长桥模拟环境")
    trade = client.trade
    cash = sum(float(info.available_cash) for balance in trade.account_balance()
               for info in balance.cash_infos if info.currency == "USD")
    if not isfinite(cash):
        raise ValueError("模拟账户现金无效")
    positions = {}
    for channel in trade.stock_positions().channels:
        for item in channel.positions:
            if item.quantity:
                positions[item.symbol] = positions.get(item.symbol, 0) + float(item.quantity)
    status = sdk().OrderStatus
    terminal = (status.Filled, status.Rejected, status.Expired,
                status.Canceled, status.PartialWithdrawal)
    working = {str(item.order_id): item.symbol for item in trade.today_orders()
               if item.status not in terminal}
    return cash, positions, working


def calendar(day, now):
    sessions = xnys_sessions(day - timedelta(days=185), day)
    if day not in sessions or day != now.astimezone(NY).date():
        raise ValueError("需要当前美东 XNYS 交易日")
    if now >= sessions[day].close:
        raise ValueError("该交易日已收盘")
    return sessions


def history(quotes, symbol, period, start, end):
    api = sdk()
    return quotes._call(lambda: _quote_request(
        quotes.client.quote.history_candlesticks_by_date, security(symbol),
        getattr(api.Period, period), api.AdjustType.NoAdjust,
        start, end, api.TradeSessions.Intraday,
    ))


def cache_rows(quotes, folder, symbol, period, first, last):
    path = folder / period / f"{security(symbol)}-{first}-{last}.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    candles = history(quotes, symbol, period, first, last)
    rows = [[int(c.timestamp.timestamp()), float(c.open), float(c.high), float(c.low),
             float(c.close), float(c.volume), float(c.turnover) if c.turnover is not None else None]
            for c in candles]
    if not rows:
        raise QuoteError("empty_history")
    atomic_json(path, rows)
    return rows


def prepare(quotes, config, sessions, membership, folder):
    from datetime import datetime
    from types import SimpleNamespace

    day = max(sessions)
    prior = sorted(sessions)[:-1]
    days = prior[-config.universe.lookback_days:]
    cutoff = sessions[days[-1]].close
    members = read_membership(membership)
    daily = {}
    names = [s for s, member in members.visible(day, cutoff).items()
             if member.security_type == "common_stock"]
    for symbol in sorted(names):
        for stamp, _, _, _, close, volume, turnover in cache_rows(
            quotes, folder, symbol, "Day", days[0], days[-1]
        ):
            d = datetime.fromtimestamp(stamp, NY).date()
            if d in days:
                if close <= 0 or volume < 0 or (turnover is not None and turnover < 0):
                    raise ValueError("日线数据无效")
                daily.setdefault((symbol, d), []).append(
                    Daily(close, volume, turnover, sessions[d].close)
                )
    pool = freeze(config, day, [sessions[d] for d in days], members,
                  SimpleNamespace(now=cutoff), daily)
    if not pool.symbols or any(r.reason in ("incomplete_daily_window", "daily_conflict")
                               for r in pool.excluded):
        raise ValueError("普通股日线窗口缺失或冲突")
    print(json.dumps(dict(ordinary=len(names), selected=len(pool.symbols),
                          cutoff=cutoff.isoformat())), flush=True)
    monitor = pool.monitor(config.universe.benchmark, (), ())
    warm = prior[-110:]
    ranges = [(warm[i], warm[i:i + 30][-1]) for i in range(0, len(warm), 30)]
    # 只在预热阶段读取正盘原生 15 分钟线，盘中执行仍由 1 分钟时钟驱动。
    for index, symbol in enumerate(monitor, 1):
        for start, end in ranges:
            cache_rows(quotes, folder, symbol, "Min_15", start, end)
        if index % 5 == 0 or index == len(monitor):
            print(json.dumps(dict(warmed_files_for=index, total=len(monitor))), flush=True)
    manifest = dict(day=str(day), symbols=list(pool.symbols), benchmark=config.universe.benchmark,
                    cutoff=cutoff.isoformat(), config=config.config_hash(),
                    ranges=[[str(a), str(b)] for a, b in ranges], warnings=list(pool.warnings))
    atomic_json(folder / "selection.json", manifest)
    from ..market_data import buckets
    from .broker_signals import load_bars

    expected = {start for d in warm for start, _, _ in buckets(sessions[d], 15)}
    bad = missing = 0
    for symbol in monitor:
        valid, invalid = load_bars(symbol, manifest, folder, expected, quotes)
        bad += invalid
        missing += len(expected) - len(valid)
    print(json.dumps(dict(invalid_or_missing=bad, restored=bad - missing, unresolved=missing)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("check", "prepare"))
    parser.add_argument("--env", type=Path, default=ROOT / ".env")
    parser.add_argument("--membership", type=Path)
    args = parser.parse_args()
    now = now_utc()
    day = now.astimezone(NY).date()
    config = load_config(DEFAULT_CONFIG)
    sessions = calendar(day, now)
    client = paper_client(args.env)
    try:
        if args.command == "check":
            cash, positions, working = account_state(client)
            print(json.dumps(dict(day=str(day), paper=True, trading_enabled=False,
                                  usd_positive=cash > 0, covers_budget=cash >= config.risk.initial_cash_usd,
                                  positions=len(positions), working=len(working))), flush=True)
            quotes = Quotes(live=True, client=client)
            quotes.check(sessions[day])
            print(json.dumps(dict(calendar="matched", open=sessions[day].open.isoformat(),
                                  close=sessions[day].close.isoformat())), flush=True)
        else:
            if not args.membership:
                parser.error("请指定普通股母池")
            quotes = Quotes(env=args.env)
            try:
                quotes.check(sessions[day])
                prepare(quotes, config, sessions, args.membership, DIRECTORY / str(day))
            finally:
                quotes.close()
    finally:
        client.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(json.dumps(dict(error=str(exc) if isinstance(exc, QuoteError) else category(exc),
                              kind=type(exc).__name__, trading_enabled=False)))
        raise SystemExit(2) from None
