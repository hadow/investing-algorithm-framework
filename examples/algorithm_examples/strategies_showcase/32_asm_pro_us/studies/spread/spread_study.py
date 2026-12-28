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
    mode.add_argument("--directions", action="store_true", help="只做多、只做空和多空双向的共享资金对照")
    mode.add_argument("--short-regimes", action="store_true", help="离线对比 SPY、QQQ 走弱过滤与空头风险上限")
    mode.add_argument("--long-risk", action="store_true", help="离线对比新多仓缩量、暂停和主动做空")
    mode.add_argument("--entry-upgrade", action="store_true", help="比较原门槛、提高门槛及叠加双指数暂停")
    mode.add_argument("--entry-risk", action="store_true", help="独立比较分差、净 RR、候选优先级与隔夜敞口")
    mode.add_argument("--holding", action="store_true", help="对照日内清仓、隔夜保护和波段持仓")
    mode.add_argument("--overnight-risk", action="store_true", help="对照固定、ATR、跳空、趋势浮盈与相关性隔夜限仓")
    mode.add_argument("--allocation", action="store_true", help="对照同批资金分配和小额仓位")
    mode.add_argument("--cash-reserve", action="store_true", help="对照 share15 现金储备、分时释放和机会成本")
    mode.add_argument("--quality-sizing", action="store_true", help="对照 share15、质量分级和连续权重仓位")
    mode.add_argument("--momentum", action="store_true", help="对照 A～F 六组入场动量和趋势衰竭排名")
    mode.add_argument("--trend-score", action="store_true", help="固定 RSI65 与退出规则，对照七组趋势评分")
    mode.add_argument("--trend-rank", action="store_true", help="固定正式资格，对照 DMI、加速度和 ER 排名")
    mode.add_argument("--er-rank", action="store_true", help="比较五种 ER 周期及三档权重")
    mode.add_argument("--er-oos", action="store_true", help="仅用新增交易日复核已冻结的 ER 方案")
    mode.add_argument("--execution", action="store_true", help="固定 RSI65 和退出规则，比较四种入场执行")
    mode.add_argument("--split-entry", action="store_true", help="固定 RSI65 入场和原持仓保护，比较五种分批执行")
    parser.add_argument("--frozen-momentum", action="store_true", help="复用同一区间已核验的动量研究信号并核对 B 组")
    mode.add_argument("--lifecycle", action="store_true", help="连续分差、双向变化及同批排名对照")
    mode.add_argument("--opportunity", action="store_true", help="首次机会、预算恢复与防追高排名对照")
    mode.add_argument("--sizing", action="store_true", help="美股分差质量、波动率和风险分配研究")
    parser.add_argument("--build-only", action="store_true", help="只重建并核验分项")
    args = parser.parse_args(argv)
    execution = args.execution or args.split_entry
    er = args.er_rank or args.er_oos
    if args.frozen_momentum and (not (execution or args.trend_rank or er or args.overnight_risk) or args.refresh
                                 or (args.build_only and not args.trend_rank)):
        parser.error("--frozen-momentum 仅用于执行、趋势排名或隔夜风险，只有趋势排名可单独构建因子")
    if args.start > args.end:
        parser.error("日期顺序错误")
    sessions = xnys_sessions(args.start, args.end)
    if not sessions:
        parser.error("研究区间内没有交易日")
    # 历史对照按 A 组冻结基准，避免切换正式配置后再次叠加 B 组。
    active = load_config(DEFAULT_CONFIG)
    config = active.original_momentum()
    published = (args.holding or args.overnight_risk or args.allocation or args.cash_reserve or args.quality_sizing
                 or args.momentum or args.trend_score or args.trend_rank or er or execution)
    try:
        if (args.directions or args.short_regimes or args.long_risk or args.entry_upgrade
                or args.entry_risk or published):
            from .direction_data import OUTPUT, rebuild

            if er:
                from .er_rank import check_archives, compare, plan

                selection = plan(active, list(sessions.values()), args.er_oos)
                if args.er_oos:
                    check_archives(sessions.values())

            if args.source != "minute":
                parser.error("历史盘口按多头入选采集，无法为三组提供可比的全池报价")
            days = []
            options = {}
            formal = config
            if args.entry_upgrade or args.entry_risk or published:
                from .entry_upgrade import profiles

                # 保留旧门槛下的完整候选集，不覆盖其他研究的方向缓存。
                config = profiles(config)["original"]
                options["cache"] = OUTPUT / "entry-upgrade"
                if published:
                    options["allow_expired"] = True
                if args.momentum or execution:
                    options.update(cache=OUTPUT / "momentum", momentum=True)
                if args.trend_score:
                    options.update(cache=OUTPUT / "trend-score", momentum="trend")
                if args.trend_rank:
                    # 新区间的全池重建不得覆盖已封存的动量研究。
                    options.update(cache=OUTPUT / "trend-rank" / "pool", momentum=True)
                if er:
                    options.update(cache=OUTPUT / "er-rank" / "pool", momentum=True)
                if args.overnight_risk:
                    from .overnight_risk import compare

                    options.update(cache=OUTPUT / "overnight-risk" / "pool", momentum=True)
            if execution:
                from .execution_study import compare

                if args.split_entry:
                    from .split_entry import compare
            if args.frozen_momentum:
                from .execution_study import frozen

                days, report = frozen(list(sessions.values()), formal, config)
                if er:
                    return compare(active, days, selection, report)
                if args.trend_rank:
                    from .rank_inputs import run

                    return run(active, config, days, args, report)
                return compare(active, days, report)
            for session in sessions.values():
                data = rebuild(session, config, args.workers, args.refresh, **options)
                print(f"{session.date} 已核验 {len(data['batches'])}/{data['expected']} 个双向批次", flush=True)
                days.append((session, data))
            if args.trend_rank:
                from .rank_inputs import run

                return run(active, config, days, args)
            if args.build_only:
                return
            if er:
                return compare(active, days, selection)
            if execution or args.overnight_risk:
                return compare(active, days)
            if args.trend_score:
                from .trend_study import compare

                return compare(active, days)
            if args.momentum:
                from .momentum import compare

                return compare(formal, days)
            if args.quality_sizing:
                from .quality_sizing import compare

                return compare(formal, days)
            if args.cash_reserve:
                from .cash_reserve import compare

                return compare(formal, days)
            if args.allocation:
                from .allocation import compare

                return compare(formal, days)
            if args.holding:
                from .holding import compare

                return compare(formal, days)
            if args.entry_risk:
                from .entry_risk import compare
            elif args.entry_upgrade:
                from .entry_upgrade import compare
            elif args.long_risk:
                from .long_risk import compare
            elif args.short_regimes:
                from .short_regimes import compare
            else:
                from .directions import compare

            return compare(config, days)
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
