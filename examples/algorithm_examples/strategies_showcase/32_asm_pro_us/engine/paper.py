"""本地模拟账户。只将核验通过的新事件写入 SQLite，不创建任何券商账户。"""

from contextlib import contextmanager
from datetime import datetime
import json
from pathlib import Path
import sqlite3

from ..config import STRATEGY_VERSION
from ..paths import ROOT
from .replay import encode, order_keys, run


DEFAULT_DB = ROOT / "resources" / "stage09" / "paper.sqlite3"


@contextmanager
def locked_account(path):
    """沿用项目本地模拟的 BEGIN IMMEDIATE 约定，同一时刻只能有一个写入者。"""
    path = Path(path)
    if path.suffix.lower() not in (".db", ".sqlite", ".sqlite3"):
        raise ValueError("模拟账本须使用独立的 SQLite 文件")
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=0, isolation_level=None)
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS asm_state (account TEXT PRIMARY KEY, "
                   "settings TEXT NOT NULL, state TEXT NOT NULL, n INTEGER NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS asm_events (account TEXT, seq INTEGER, "
                   "event TEXT NOT NULL, PRIMARY KEY(account, seq))")
        db.execute("CREATE TABLE IF NOT EXISTS asm_orders (strategy TEXT, account TEXT, "
                   "symbol TEXT, signal_at TEXT, intent TEXT, tranche INTEGER, order_id TEXT, "
                   "PRIMARY KEY(strategy, account, symbol, signal_at, intent, tranche), "
                   "UNIQUE(account, order_id))")
        db.execute("CREATE TABLE IF NOT EXISTS asm_feed (account TEXT, at TEXT, kind TEXT, "
                   "payload TEXT, PRIMARY KEY(account, at, kind))")
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def saved(db, account):
    row = db.execute("SELECT state FROM asm_state WHERE account=?", (account,)).fetchone()
    return json.loads(row[0]) if row else None


def checkpoint(db, account, settings, trace, count, orders):
    # 仅追加此前没有消费的后缀。幂等键冲突会使本次事务整体回滚。
    keys = list(order_keys(trace.sim.book, account))
    db.executemany("INSERT INTO asm_orders VALUES(?,?,?,?,?,?,?)",
                   [(*key, order.id) for key, order in keys[orders:]])
    db.executemany("INSERT INTO asm_events VALUES(?,?,?)",
                   ((account, i, encode(step)) for i, step in enumerate(trace.steps[count:], count)))
    db.execute("INSERT OR REPLACE INTO asm_state VALUES(?,?,?,?)",
               (account, settings, encode(trace.snapshot()), len(trace.steps)))
    return len(trace.steps), len(keys)


def synchronize(db, account, config, history, members, first, last, *, daily=None, through=None,
                prices=None, minimum_fee=None, **options):
    if not db.in_transaction or not account.strip():
        raise ValueError("本地模拟需要独占事务和非空账本名称")
    strategy = options.get("strategy", "asm_pro_us")
    settings = encode(dict(schema=1, strategy=strategy, version=STRATEGY_VERSION, first=first,
                           config=config.config_hash(), shadow=prices is not None,
                           minimum_fee=minimum_fee,
                           options={k: v for k, v in options.items() if k != "order_fee"}))
    old = db.execute("SELECT settings,state,n FROM asm_state WHERE account=?", (account,)).fetchone()
    if old and old[0] != settings:
        raise ValueError("策略版本、参数、行情模式或起点已改变，请使用独立账本")
    previous = [json.loads(event) for event, in db.execute(
        "SELECT event FROM asm_events WHERE account=? ORDER BY seq", (account,))]
    existing = set(db.execute("SELECT * FROM asm_orders WHERE account=?", (account,)))
    if len(previous) != (old[2] if old else 0) or (not previous and existing):
        raise ValueError("检查点与事件数量不一致")
    start_count = saved_count = len(previous)
    start_orders = saved_orders = len(existing)

    def verify(trace):
        nonlocal saved_count, saved_orders
        i = len(trace.steps) - 1
        event = trace.steps[-1]
        if i < start_count:
            expected = previous[i]
            if expected != event:
                field = next(k for k in ("at", "phase", "history", "account", "events", "decision", "digest")
                             if event[k] != expected.get(k))
                raise ValueError(f"已消费历史不一致，首处差异 {i} {event['at']} {event['phase']} {field}")
            if i + 1 == start_count:
                # 在旧边界重建全部状态，不能直接信任数据库中的旧买单或余额。
                keys = {(*key, order.id) for key, order in order_keys(trace.sim.book, account)}
                if old[1] != encode(trace.snapshot()) or existing != keys:
                    raise ValueError("检查点账户、订单或冷却状态被改写")
            return
        now = datetime.fromisoformat(event["at"])
        if (prices is None and event["phase"] == "close" and not now.minute
                and not now.second and not now.microsecond):
            saved_count, saved_orders = checkpoint(db, account, settings, trace, saved_count, saved_orders)
            db.commit()
            db.execute("BEGIN IMMEDIATE")
            # 若重取锁前其他进程已追加，禁止用本地旧状态覆盖新检查点。
            current = db.execute("SELECT n FROM asm_state WHERE account=?", (account,)).fetchone()
            if current != (saved_count,):
                raise ValueError("本地账本已由其他进程推进")

    trace = run(config, history, members, first, last, daily=daily, through=through,
                prices=prices, on_step=verify, **options)
    if len(trace.steps) < start_count:
        raise ValueError("截止时间早于已消费事件，禁止回退账本")
    if len(trace.steps) > saved_count:
        checkpoint(db, account, settings, trace, saved_count, saved_orders)
    book = trace.sim.book
    return dict(strategy=strategy, strategy_version=STRATEGY_VERSION, config_hash=config.config_hash(),
                mode="readonly_shadow" if prices is not None else "historical_paper_local",
                account=account, trading_writes_enabled=False, last_event=trace.steps[-1],
                event_count=len(trace.steps), new_events=len(trace.steps) - start_count,
                local_orders=len(book.orders), new_orders=len(book.orders) - start_orders,
                outstanding=sorted(book.working), final=book.snapshot(), digest=trace.chain,
                counts=dict(trace.sim.counts), warnings=sorted(trace.sim.warnings))
