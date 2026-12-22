"""用同一 OAuth 的两个只读模拟连接交叉核对订阅。禁止在美股正盘启动探测。"""

from datetime import timedelta
import json

from investing_algorithm_framework.infrastructure.longbridge import sdk
from investing_algorithm_framework.infrastructure.longbridge.runner import single_runner
from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ...market_data import NY, xnys_sessions
from ..broker.data import account_state, paper_client
from ..config import load_config
from ..paths import DIRECTORY as US_DIRECTORY, DEFAULT_CONFIG as US_CONFIG
from ..data.quotes import now_utc
from .data import HKClient, broker
from .history import STUDY
from .market import DIRECTORY


def subscriptions(client):
    if client.paper is not True or client.trading_enabled is not False:
        raise ValueError("隔离核验只允许关闭写入的模拟账户")
    return {item.symbol for item in client.quote.subscriptions()
            if sdk().Period.Min_1 in item.candlesticks}


def check(us, hk, session, us_symbol, hk_symbol):
    if us is hk or not us_symbol.endswith(".US") or not hk_symbol.endswith(".HK"):
        raise ValueError("市场或连接未隔离")
    if subscriptions(us) or subscriptions(hk):
        raise ValueError("需要独立的新行情连接")
    if us.credential.client_id != hk.credential.client_id:
        raise ValueError("当前核验仅用于同一授权")
    us.subscribe_candlesticks(us_symbol, "1m")
    hk.subscribe([hk_symbol], session)
    if subscriptions(us) != {us_symbol} or subscriptions(hk) != {hk_symbol}:
        raise ValueError("两个行情连接的分钟订阅不符合预期")
    account = broker.HKPaperBroker(hk)
    account.positions()
    cash = account.cash()
    usd, _, _ = account_state(us)
    hk.close()
    if subscriptions(us) != {us_symbol} or subscriptions(hk):
        raise ValueError("港股退订影响了美股或仍有残余订阅")
    if not us.quote.realtime_candlesticks(us_symbol, sdk().Period.Min_1, 1):
        raise ValueError("港股退订后无法读取美股行情缓存")
    return dict(at=now_utc().isoformat(), paper=True, trading_enabled=False,
                same_oauth=True, hk_symbol=hk_symbol, us_symbol=us_symbol,
                hkd_positive=cash > 0, usd_positive=usd > 0,
                subscriptions_separate=True, us_retained_after_hk_close=True,
                remaining_monthly_quota=None)


def run(args, config, session):
    now = now_utc()
    day = now.astimezone(NY).date()
    us_session = xnys_sessions(day, day).get(day)
    if us_session and us_session.open - timedelta(minutes=30) <= now <= us_session.close:
        raise ValueError("为避免影响美股运行，请在美股正盘和开盘前半小时之外核验")
    if US_DIRECTORY.resolve() == DIRECTORY.resolve():
        raise ValueError("运行目录未隔离")
    # 只在两个生产进程均未占用各自锁时进行短时验证，不对已有客户端执行退订。
    with single_runner(DIRECTORY), single_runner(US_DIRECTORY):
        us = paper_client(args.env)
        try:
            hk = HKClient(args.env)
            try:
                result = check(us, hk, session, load_config(US_CONFIG).universe.benchmark,
                               config.universe.benchmark)
            finally:
                hk.close()
        finally:
            us.close()
    atomic_json(STUDY / "isolation.json", result)
    print(json.dumps(result, ensure_ascii=False))
    return result
