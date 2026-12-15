"""从已有 Longbridge 缓存回放单次实验。"""

import argparse
from dataclasses import replace
from hashlib import file_digest
import json
from pathlib import Path
from zoneinfo import ZoneInfo

if not __package__:
    import sys

    script = Path(__file__).resolve()
    sys.path.insert(0, str(script.parents[4]))
    __package__ = f"examples.algorithm_examples.strategies_showcase.{script.parent.name}"


from .config import load_config, minutes
from .engine import Engine
from .market import DAY, HK, aggregation_quality, read_actions, read_history
from .reports import export, write_csv, write_json


SECTORS = {
    "SPY.US": "Broad ETF", "QQQ.US": "Broad ETF", "IWM.US": "Broad ETF",
    "AAPL.US": "Technology", "MSFT.US": "Technology", "NVDA.US": "Technology",
    "AMD.US": "Technology", "PLTR.US": "Technology", "XLK.US": "Technology",
    "SMH.US": "Technology", "GOOGL.US": "Communication Services",
    "META.US": "Communication Services", "AMZN.US": "Consumer Discretionary",
    "TSLA.US": "Consumer Discretionary", "XLF.US": "Financials", "XLE.US": "Energy",
    "2800.HK": "Broad ETF", "3033.HK": "Technology", "700.HK": "Technology",
    "9988.HK": "Technology", "5.HK": "Financials", "1299.HK": "Financials",
}


def hk_symbol(raw):
    ticker = raw.upper().removesuffix(".HK")
    if not ticker.isascii() or not ticker.isdecimal() or not 0 < int(ticker) < 100000:
        raise ValueError(f"Invalid Hong Kong stock code: {raw}")
    return f"{int(ticker)}.HK"


def arguments(parser):
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--bars", type=Path, nargs="+", required=True)
    parser.add_argument("--symbols", nargs="+")
    parser.add_argument("--lots", type=Path, help="JSON mapping symbols to shares per board lot")
    parser.add_argument("--start")
    parser.add_argument("--end")
    parser.add_argument("--source-minutes", type=int)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--membership", type=Path, help="JSON appending date->eligible symbols")
    parser.add_argument("--actions", type=Path, help="Point-in-time split and dividend CSV")
    parser.add_argument("--sectors", type=Path, help="JSON with ticker-to-sector assignments")
    return parser


def load(args):
    from datetime import date

    config = load_config(args.config)
    if args.source_minutes:
        config = replace(config, timeframes=replace(
            config.timeframes, execution=f"{args.source_minutes}m",
        )).validate()
    zone = ZoneInfo(config.session.timezone)
    if zone == HK:
        symbols = [hk_symbol(s) for s in (args.symbols or ["2800", "3033"])]
        if not args.lots:
            raise ValueError("Hong Kong replay requires --lots populated by broker metadata")
    else:
        symbols = [s.upper() if s.upper().endswith(".US") else f"{s.upper()}.US"
                   for s in (args.symbols or ["SPY", "QQQ"])]
    lots = json.loads(args.lots.read_text(encoding="utf-8")) if args.lots else {}
    if not isinstance(lots, dict) or any(type(lot) is not int or lot < 1 for lot in lots.values()):
        raise ValueError("Board lots must be positive integers")
    if args.lots and set(symbols) - lots.keys():
        raise ValueError("Missing board lots for requested symbols")
    history = sorted(set(symbols) | {config.universe.benchmark})
    bars, sessions, quality = read_history(
        args.bars, history, minutes(config.timeframes.execution), args.start, args.end, zone=zone,
    )
    sectors = SECTORS if args.sectors is None else json.loads(args.sectors.read_text(encoding="utf-8"))
    membership = None if args.membership is None else {
        date.fromisoformat(k): [s.upper() for s in v]
        for k, v in json.loads(args.membership.read_text(encoding="utf-8")).items()
    }
    actions = read_actions(args.actions) if args.actions else {}
    args.output.mkdir(parents=True, exist_ok=True)
    write_csv(args.output, "data_quality_report", quality)
    span = config.timeframes
    write_csv(args.output, "aggregation_quality", aggregation_quality(
        bars, sessions, minutes(span.execution), sorted({minutes(span.signal), minutes(span.trend), DAY}),
        span.accept_shortened, zone=zone,
    ))
    inputs = []
    for path in [*args.bars, args.config, args.membership, args.sectors, args.actions, args.lots]:
        if path is not None:
            with path.open("rb") as stream:
                inputs.append({"path": str(path), "sha256": file_digest(stream, "sha256").hexdigest()})
    write_json(args.output, "inputs", {
        "files": inputs, "requested_symbols": symbols, "execution_mode": config.execution.mode,
        "start": args.start, "end": args.end, "source_minutes": minutes(config.timeframes.execution),
        "membership": "dated_input" if membership is not None else "fixed_candidates",
    })
    return config, bars, sessions, sectors, symbols, membership, actions, lots


def main():
    args = arguments(argparse.ArgumentParser(description=__doc__)).parse_args()
    config, bars, sessions, sectors, symbols, membership, actions, lots = load(args)
    engine = Engine(config, bars, sectors, symbols, membership, actions, lots).replay(bars, sessions)
    print(json.dumps(export(args.output, engine), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
