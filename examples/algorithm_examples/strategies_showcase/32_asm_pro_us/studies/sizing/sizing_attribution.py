"""只在回放结束后拆分盈亏，按同一分差段内第几次实际建仓配对。"""

from collections import Counter
from datetime import datetime
from math import fsum, isclose


def trades(book, episodes):
    result, entries, counts = {}, {}, Counter()
    for e in book.log:
        if not e.get("fill_qty"):
            continue
        key, qty = e["entry_id"], e["fill_qty"]
        if key not in entries:
            if e["side"] != "buy":
                raise ValueError("缺少对应的建仓记录")
            episode = episodes[datetime.fromisoformat(e["signal_at"]), e["symbol"]]
            counts[episode] += 1
            pair = f"{episode}#{counts[episode]}"
            entries[key] = result[pair] = dict(
                pair=pair, entry_id=key, symbol=e["symbol"], signal=e["signal_at"],
                opened=e["at"], qty=0, sold=0, cost=0., value=0., fees=0., remaining=0,
            )
        row = entries[key]
        row["fees"] += e["fee"]
        if e["side"] == "buy":
            row["qty"] += qty
            row["cost"] += qty * e["price"]
        else:
            row["sold"] += qty
            row["value"] += qty * e["price"]
    for p in book.positions.values():
        row = entries[p.entry_id]
        row["remaining"] = p.shares
        row["value"] += p.mark * p.shares
    for row in result.values():
        if row["qty"] != row["sold"] + row["remaining"]:
            raise ValueError("仓位归因股数不平")
        row.update(net=row["value"] - row["cost"] - row["fees"], closed=not row["remaining"])
    if not isclose(fsum(t["net"] for t in result.values()),
                   book.equity - book.config.risk.capital, abs_tol=1e-6):
        raise ValueError("仓位归因与账户权益不符")
    return result


def split(base, trial):
    common = sorted(base.keys() & trial.keys())
    added = sorted(trial.keys() - base.keys())
    dropped = sorted(base.keys() - trial.keys())
    pairs = []
    for key in common:
        a, b = base[key], trial[key]
        x, y = a["qty"], b["qty"]
        n = min(x, y)
        # 共同股数采用各自实际加权价格，多出的股数按所属组每股净损益归因。
        pairs.append(dict(pair=key, earlier=b["opened"] < a["opened"],
                          changed=b["opened"] != a["opened"], common_qty=n,
                          entry=n * (a["cost"] / x - b["cost"] / y),
                          exit_mark=n * (b["value"] / y - a["value"] / x),
                          fees=n * (a["fees"] / x - b["fees"] / y),
                          size=(y - n) * b["net"] / y - (x - n) * a["net"] / x))
    parts = {name: fsum(p[name] for p in pairs) for name in ("entry", "exit_mark", "fees", "size")}
    parts.update(added_net=fsum(trial[k]["net"] for k in added),
                 dropped_net=-fsum(base[k]["net"] for k in dropped))
    delta = fsum(t["net"] for t in trial.values()) - fsum(t["net"] for t in base.values())
    if not isclose(fsum(parts.values()), delta, abs_tol=1e-6):
        raise ValueError("配对盈亏归因不平")
    return dict(delta=delta, common=len(common), changed=sum(p["changed"] for p in pairs),
                added=added, dropped=dropped, pairs=pairs, **parts)


def attribute(base, trial):
    # 按标的合并同股多次入场，衡量改善是否过度依赖单一股票。
    symbols = Counter()
    for group, sign in ((base, -1), (trial, 1)):
        for t in group.values():
            symbols[t["symbol"]] += sign * t["net"]
    best = max(symbols.values(), default=0)
    # 只平仓口径下，尚未平仓的配对会单边消失，另列这些状态差异。
    return dict(total=split(base, trial), by_symbol=dict(symbols),
                excluding_best=fsum(symbols.values()) - max(0, best),
                closed=split({k: v for k, v in base.items() if v["closed"]},
                             {k: v for k, v in trial.items() if v["closed"]}),
                closure_changed=sorted(k for k in base.keys() & trial.keys()
                                       if base[k]["closed"] != trial[k]["closed"]))
