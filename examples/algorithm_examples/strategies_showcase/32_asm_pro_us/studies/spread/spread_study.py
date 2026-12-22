"""美股多空分差研究入口。只读取本地归档，研究参数不写回交易配置。"""

import argparse
from datetime import date

from ...config import load_config
from ...market import xnys_sessions
from ...paths import DEFAULT_CONFIG
from .spread_factors import archive


def main(argv=None):
    parser = argparse.ArgumentParser(prog="cli.py spread-study", description=__doc__, allow_abbrev=False)
    parser.add_argument("--start", required=True, type=date.fromisoformat)
    parser.add_argument("--end", required=True, type=date.fromisoformat)
    parser.add_argument("--workers", type=int, choices=range(1, 9), default=4)
    parser.add_argument("--source", choices=("minute", "depth"), default="minute",
                        help="分钟代理可对照新候选，卖一记录只比较原候选的排名")
    parser.add_argument("--refresh", action="store_true", help="重新计算每日分项")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--lifecycle", action="store_true", help="连续分差、双向变化及同批排名对照")
    mode.add_argument("--opportunity", action="store_true", help="首次机会、预算恢复与防追高排名对照")
    mode.add_argument("--sizing", action="store_true", help="美股分差质量、波动率和风险分配研究")
    parser.add_argument("--build-only", action="store_true", help="只重建并核验分项")
    args = parser.parse_args(argv)
    if args.start > args.end:
        parser.error("日期顺序错误")
    sessions = xnys_sessions(args.start, args.end)
    if not sessions:
        parser.error("研究区间内没有交易日")
    config = load_config(DEFAULT_CONFIG)
    try:
        days = []
        for session in sessions.values():
            data = archive(session, config.fixed_baseline(), args.workers, args.refresh)
            if args.opportunity or args.sizing:
                from .opportunity import attach_atr

                attach_atr(data, session, config.fixed_baseline(), args.workers)
            if args.source == "depth" and data["capture_config"] not in (
                    config.config_hash(), config.fixed_baseline().config_hash()):
                raise ValueError("盘口采集日未启用相同分差规则")
            print(f"{session.date} 已核验 {len(data['batches'])}/{data['expected']} 个批次", flush=True)
            days.append((session, data))
        if not args.build_only:
            if args.opportunity or args.sizing:
                from .spread_cycle_report import compare

                return compare(config, days, args.source, opportunity=args.opportunity, sizing=args.sizing)
            if args.lifecycle:
                from .spread_cycle_report import compare
            else:
                from .spread_report import compare

            return compare(config, days, args.source)
    except (OSError, KeyError, ValueError) as exc:
        parser.error(str(exc))
