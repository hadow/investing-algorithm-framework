"""用本地 OHLCV 回放 Bill Williams 分形突破策略。"""

import argparse
from pathlib import Path
import json

import pandas as pd

if __package__:
    from .profitunity.config import PROFILES, Settings, load_settings
    from .profitunity.execution import Fill, Order, Position, _intrabar_fills, _parse_time, replay
else:
    from profitunity.config import PROFILES, Settings, load_settings
    from profitunity.execution import Fill, Order, Position, _intrabar_fills, _parse_time, replay


def read_bar_table(path, input_timezone=None):
    """读取单标的或多标的行情，保留其余列并建立统一 UTC 时间索引。"""
    frame = pd.read_parquet(path) if path.suffix.lower() == ".parquet" else pd.read_csv(path)
    stamps = frame.pop("Datetime") if "Datetime" in frame else frame.index
    if not isinstance(stamps, pd.DatetimeIndex) and not isinstance(stamps, pd.Series):
        raise ValueError("Provide a Datetime column or a Parquet DatetimeIndex")
    with_zone = pd.Series(stamps).astype(str).str.contains(r"(?:Z|[+-]\d\d:?\d\d)$", regex=True)
    if with_zone.all():
        frame.index = pd.DatetimeIndex(pd.to_datetime(stamps, utc=True, format="mixed"))
    elif input_timezone is not None and not with_zone.any():
        frame.index = pd.DatetimeIndex(pd.to_datetime(stamps, format="mixed")).tz_localize(input_timezone)
    else:
        raise ValueError("Datetime needs explicit offsets for every row, or --input-timezone for naive data")
    frame.index.name = "Datetime"
    return frame


def read_bars(path, input_timezone=None):
    frame = read_bar_table(path, input_timezone)
    # 同一回放只允许一个价格序列，防止多标的长表被当成单一标的交易。
    for column in ("Symbol", "symbol"):
        if column in frame and frame[column].nunique(dropna=False) != 1:
            raise ValueError("Replay expects one symbol per file")
    return frame


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bars", type=Path, required=True, help="OHLCV CSV/Parquet")
    parser.add_argument("--tick-size", type=float, required=True)
    parser.add_argument("--settings", type=Path, help="JSON overrides for the strategy settings")
    parser.add_argument("--profile", choices=PROFILES)
    parser.add_argument("--input-timezone", help="Timezone for CSV timestamps without offsets")
    parser.add_argument("--capital", type=float, default=100_000)
    parser.add_argument("--commission", type=float, default=0.0, help="Cash commission per unit per side")
    parser.add_argument("--slip-ticks", type=int, default=1)
    parser.add_argument("--start", help="First decision bar (ISO 8601 with timezone)")
    parser.add_argument("--end", help="Last decision bar (ISO 8601 with timezone)")
    parser.add_argument("--fills", type=Path, help="Write the fill ledger as CSV")
    parser.add_argument("--trace", type=Path, help="Write the bar-by-bar signals, orders and equity as CSV")
    args = parser.parse_args()
    cfg = load_settings(args.settings, args.tick_size, profile=args.profile)
    ledger, trace, summary = replay(read_bars(args.bars, args.input_timezone), cfg, capital=args.capital,
                                   commission=args.commission, slip_ticks=args.slip_ticks,
                                   start=args.start, end=args.end)
    if args.fills:
        ledger.to_csv(args.fills, index=False)
    if args.trace:
        trace.to_csv(args.trace)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
