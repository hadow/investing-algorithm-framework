"""ASM Pro 美股策略。默认离线，各命令可用 --help 查看参数。"""

import argparse
from datetime import date
from pathlib import Path
import sys

if not __package__:
    script = Path(__file__).resolve()
    sys.path.insert(0, str(script.parents[4]))
    __package__ = f"examples.algorithm_examples.strategies_showcase.{script.parent.name}"


COMMANDS = {
    "hk": "港股独立模拟账户、自检、预热与核验",
    "doctor": "离线校验配置",
    "data-audit": "审计行情完整性和时序",
    "signal-dump": "导出 original 信号",
    "explain": "解释 enhanced 单股决策",
    "score": "港美股只读评分、自选股动态排名和趋势反转提醒",
    "dashboard": "启动本地港美股自选监控面板（只读）",
    "order-flow": "美股逐笔成交和盘口只读采集、订单流离线回放",
    "universe": "按盘前可见数据选股",
    "scan": "多标的同步扫描",
    "backtest": "共享资金组合回测",
    "research": "分段研究和模型对照",
    "spread-study": "美股多空分差贡献和入场规则离线对照",
    "volatility-study": "美股波动率仓位的固定窗口样本外复核",
    "entry-study": "只读记录决策后盘口及 15 分钟确认、5 分钟择价对照",
    "replay": "逐事件回放核对",
    "paper-local": "本地模拟账本和只读影子运行",
    "fetch": "核对和补齐历史分钟线",
    "watch": "只读行情监控",
    "broker": "长桥模拟账户预检、预热、核验、运行、成交回补和本地状态",
}
DIAGNOSTICS = ("data-audit", "signal-dump", "explain")
QUOTES = ("fetch", "watch")
SIMULATIONS = ("backtest", "replay", "paper-local")


def audit(config, history):
    """保留原有的 Python 审计接口。"""
    from .diagnostics import audit as report

    return report(config, history)


def market_options(parser, command):
    required = command in DIAGNOSTICS or command in ("scan", "backtest", "replay")
    data = parser.add_argument_group("行情与时间")
    data.add_argument("--bars", type=Path, nargs="+", required=required, help="分钟线文件")
    data.add_argument("--timestamp", choices=("start", "end"), required=required,
                      help="分钟时间戳代表起点或终点，与 --bars 同时使用")
    data.add_argument("--start", type=date.fromisoformat, required=command == "fetch")
    if command != "watch":
        data.add_argument("--end", type=date.fromisoformat, required=command == "fetch")
    if command != "explain":
        data.add_argument("--symbols", nargs="+", help="美股代码，例如 AAPL.US MSFT.US")
    if command != "fetch":
        data.add_argument("--actions", type=Path, help="公司行动文件")
    if command not in ("data-audit", "universe", "fetch"):
        data.add_argument("--tick-size", type=float, help="最小报价单位，默认 0.01")
    if command in ("explain", "watch", "replay", "paper-local"):
        data.add_argument("--at", required=command == "explain", help="带时区的观察时点")


def universe_options(parser, command):
    pool = parser.add_argument_group("股票池")
    pool.add_argument("--membership", type=Path, help="按交易日生效的普通股完整名单")
    pool.add_argument("--daily", type=Path, help="未复权日线文件或单股 Parquet 缓存目录")
    if command != "fetch":
        pool.add_argument("--trade-date", type=date.fromisoformat, help="首个盘前选股日期",
                          required=command not in ("watch", "paper-local"))
    if command in SIMULATIONS:
        # 撮合过程自行维护账本，不接受额外的持仓或挂单快照。
        parser.set_defaults(held_symbols=None, pending_symbols=None)
    else:
        pool.add_argument("--held-symbols", nargs="+", help="离线持仓标的快照")
        pool.add_argument("--pending-symbols", nargs="+", help="离线未完成订单标的快照")
    if command not in QUOTES and command != "universe":
        pool.add_argument("--wait-seconds", type=int, help="缺行情时最长等候秒数，默认 0")


def source_options(parser, command):
    source = parser.add_argument_group("只读行情源")
    source.add_argument("--source", choices=("offline", "longbridge"), help="默认离线")
    source.add_argument("--env", type=Path, help="只读行情 OAuth 客户端配置")
    if command in QUOTES:
        source.add_argument("--cache", type=Path, help="未复权 XNYS 正盘分钟分片目录")
    if command != "fetch":
        source.add_argument("--iterations", type=int, help="盘中观察轮数，默认一次")


def simulation_options(parser):
    group = parser.add_argument_group("撮合与费用")
    group.add_argument("--delay-minutes", type=int, choices=(0, 1))
    group.add_argument("--slippage-bps", type=float, help="单边不利滑点，默认 0")
    group.add_argument("--participation", type=float, help="最大成交量参与率，默认不限制")
    group.add_argument("--lot", type=int, help="交易单位，默认 1 股")
    group.add_argument("--minimum-fee", type=float, help="每笔订单最低佣金（美元）")
    group.add_argument("--timeout-minutes", type=int, help="入场单超时分钟数，默认当日有效")


def command_parser(command):
    parser = argparse.ArgumentParser(prog=f"cli.py {command}", description=COMMANDS[command],
                                     allow_abbrev=False)
    parser.set_defaults(command=command, tick_size=None, wait_seconds=None, output=None)
    parser.add_argument("--config", type=Path, help="策略 JSON 配置路径")
    market_options(parser, command)
    if command not in DIAGNOSTICS:
        universe_options(parser, command)
    if command in QUOTES or command == "paper-local":
        source_options(parser, command)
    if command in SIMULATIONS:
        simulation_options(parser)
    if command in ("backtest", "replay", "signal-dump"):
        kind = "CSV" if command == "signal-dump" else "JSON"
        parser.add_argument("--output", type=Path, help=f"新建 {kind} 文件")
    if command == "replay":
        parser.add_argument("--source", choices=("offline",))
    if command == "paper-local":
        parser.add_argument("--db", type=Path, help="本地模拟 SQLite 文件")
        parser.add_argument("--account", help="本地模拟账本标识，默认 local")
    if command == "explain":
        from .strategy.enhanced import Switches

        parser.add_argument("--symbol", required=True, help="待解释的单一标的")
        parser.add_argument("--disable", nargs="+", choices=tuple(Switches.model_fields))
        parser.add_argument("--held", action="store_true", help="本次决策时已有持仓")
        parser.add_argument("--pending-entry", action="store_true", help="本次决策时有未结入场单")
    return parser


def main(argv=None):
    # 先识别命令，帮助、自检与本地状态查询无需加载行情框架。
    argv = sys.argv[1:] if argv is None else argv
    menu = "\n".join(f"  {key:14} {value}" for key, value in COMMANDS.items())
    root = argparse.ArgumentParser(description=__doc__, epilog=menu, allow_abbrev=False,
                                   formatter_class=argparse.RawDescriptionHelpFormatter)
    root.add_argument("command", choices=COMMANDS, metavar="COMMAND")
    command = root.parse_args(argv[:1]).command
    if command == "order-flow":
        from .analysis.order_flow.cli import main as order_flow

        result = order_flow(argv[1:])
        if result:
            raise SystemExit(result)
        return result
    if command == "dashboard":
        from .analysis.dashboard import main as dashboard

        return dashboard(argv[1:])
    if command == "score":
        from .analysis.score import main as score

        return score(argv[1:])
    if command == "hk":
        from .hk.cli import main as hk_main

        return hk_main(argv[1:])
    if command == "spread-study":
        from .studies.spread.spread_study import main as spread_study

        return spread_study(argv[1:])
    if command == "volatility-study":
        from .studies.sizing.volatility_study import main as volatility_study

        return volatility_study(argv[1:])
    if command == "entry-study":
        from .studies.entry.entry_quotes import main as entry_study

        return entry_study(argv[1:])
    if command == "doctor":
        from .doctor import main as doctor

        return doctor(argv[1:], prog="cli.py doctor")
    if command == "broker":
        from .broker.cli import main as broker

        return broker(argv[1:])
    if command == "research":
        from .studies.history.research import main as research

        return research(argv[1:], prog="cli.py research")

    parser = command_parser(command)
    args = parser.parse_args(argv[1:])
    import sqlite3

    from .config import load_config
    from .paths import DEFAULT_CONFIG

    if command in DIAGNOSTICS:
        from .diagnostics import run
    elif command in QUOTES:
        from .cli_workflows import run_quotes as run
    elif command in ("replay", "paper-local"):
        from .cli_workflows import run_local as run
    else:
        from .cli_workflows import run_portfolio as run

    default = DEFAULT_CONFIG.with_name("original.json") if command == "signal-dump" else DEFAULT_CONFIG
    try:
        return run(load_config(args.config or default), args)
    except (ValueError, OSError, KeyError, sqlite3.Error) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
