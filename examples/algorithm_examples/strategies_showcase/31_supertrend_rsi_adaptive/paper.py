"""带持久化输入检查点的本地模拟账户。按完整交易日追加正盘行情。"""

import argparse
from contextlib import contextmanager
from datetime import date, datetime
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo

if not __package__:
    import sys

    script = Path(__file__).resolve()
    sys.path.insert(0, str(script.parents[4]))
    __package__ = f"examples.algorithm_examples.strategies_showcase.{script.parent.name}"


from .backtest import arguments, load
from .engine import Engine
from .market import NY
from .reports import export


def history_digest(bars, through, zone=NY):
    digest = sha256()
    for symbol, values in sorted(bars.items()):
        digest.update(symbol.encode("utf-8"))
        for bar in values:
            if bar.start.astimezone(zone).date() > through:
                break
            digest.update(repr(bar).encode("utf-8"))
    return digest.hexdigest()


@contextmanager
def locked_account(path):
    # SQLite 写事务保证每个账户同一时刻只有一个重放进程可更新检查点。
    connection = sqlite3.connect(path, timeout=0)
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS checkpoint (id INTEGER PRIMARY KEY CHECK(id=1), "
            "through TEXT NOT NULL, history TEXT NOT NULL, settings TEXT NOT NULL, ledger TEXT NOT NULL)"
        )
        yield connection
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def synchronize(connection, config, bars, sessions, sectors, symbols, membership, actions=None, lots=None):
    through = max(sessions)
    settings = json.dumps([config.to_dict(), sectors, sorted(symbols)] + ([lots] if lots else []),
                          sort_keys=True)
    actions = actions or {}

    def immutable_history(day):
        dated_inputs = (membership or {}, actions)
        policy = tuple([(stamp, repr(sorted(value.items()) if isinstance(value, dict) else sorted(value)))
                        for stamp, value in sorted(mapping.items()) if stamp <= day]
                       for mapping in dated_inputs)
        return history_digest(bars, day, ZoneInfo(config.session.timezone)) + sha256(
            repr(policy).encode("utf-8")
        ).hexdigest()

    old = connection.execute("SELECT through, history, settings FROM checkpoint WHERE id=1").fetchone()
    digest = immutable_history(through)
    if old:
        previous = date.fromisoformat(old[0])
        if through < previous or immutable_history(previous) != old[1] or settings != old[2]:
            raise ValueError("Historical bars or account settings changed since the saved checkpoint")
    engine = Engine(config, bars, sectors, symbols, membership, actions, lots).replay(bars, sessions)
    book = engine.portfolio
    ledger = {
        "cash": book.cash, "equity": book.equity, "positions": sorted(book.positions),
        "dividend_receivables": sum(book.receivables.values()),
        "closed_trades": len(book.trades), "last_order_id": book.next_id - 1,
        "working_orders": sorted(o.id for o in book.working.values()),
    }
    connection.execute("INSERT OR REPLACE INTO checkpoint VALUES (1, ?, ?, ?, ?)",
                       (through.isoformat(), digest, settings, json.dumps(ledger)))
    return engine


def main():
    parser = arguments(argparse.ArgumentParser(description=__doc__))
    args = parser.parse_args()
    if args.end is None:
        parser.error("Paper replay requires --end on an already completed trading date")
    args.output.mkdir(parents=True, exist_ok=True)
    with locked_account(args.output / "paper_account.sqlite3") as connection:
        config, bars, sessions, sectors, symbols, membership, actions, lots = load(args)
        if date.fromisoformat(args.end) >= datetime.now(ZoneInfo(config.session.timezone)).date():
            parser.error("Paper replay requires an already completed trading date")
        if config.execution.mode != "paper":
            parser.error("Use a configuration with execution.mode: paper")
        engine = synchronize(connection, config, bars, sessions, sectors, symbols, membership, actions, lots)
        print(json.dumps(export(args.output, engine), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
