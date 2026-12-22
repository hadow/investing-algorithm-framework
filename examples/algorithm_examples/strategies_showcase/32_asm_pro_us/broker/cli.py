"""长桥模拟盘操作。只有 run 并显式授权才可向模拟账户写入。"""

import argparse
from datetime import date
import json
from pathlib import Path
import sys

from ..paths import DEFAULT_MEMBERSHIP, DIRECTORY, ROOT


def data_options(parser, *, membership=True):
    parser.add_argument("--env", type=Path, default=ROOT / ".env", help="长桥授权配置路径")
    if membership:
        parser.add_argument("--membership", type=Path, default=DEFAULT_MEMBERSHIP,
                            help="普通股母池，默认使用 ASM 目录的 universe_candidates.csv")
        parser.add_argument("--quiet", action="store_true", help="关闭盘前准备的中文进度，保留 JSON")


def session_options(parser, *, command=None):
    parser.add_argument("--day", type=date.fromisoformat, required=True, help="当前美东交易日")
    data_options(parser, membership=False)
    parser.add_argument("--actions", type=Path, help="公司行动文件")
    if command == "verify":
        parser.set_defaults(authorize_asm_paper=False)
    else:
        # 兼容原 broker_paper.py 无授权仅核验的行为，统一入口 run 必须明确授权。
        parser.add_argument("--authorize-asm-paper", action="store_true", required=command == "run",
                            help="允许本交易日的 ASM 模拟账户下单与撤单")


def read_status(day=None):
    """仅查看已落盘的心跳，不连接券商，不推断进程是否存活。"""
    if day is None:
        for snapshot in DIRECTORY.glob("????-??-??/health.json"):
            try:
                candidate = date.fromisoformat(snapshot.parent.name)
            except ValueError:
                continue
            if day is None or candidate > day:
                day = candidate
        if day is None:
            raise ValueError("尚无本地心跳记录")
    path = DIRECTORY / str(day) / "health.json"
    if not path.is_file():
        raise ValueError(f"未找到 {day} 的本地心跳记录")
    health = json.loads(path.read_text(encoding="utf-8"))
    return {"day": path.parent.name, "health": health}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="cli.py broker", description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (("check", "只读检查账户和交易日历"), ("prepare", "选股及历史预热")):
        sub = commands.add_parser(name, help=help_text, allow_abbrev=False)
        data_options(sub, membership=name == "prepare")
    for name, help_text in (("verify", "只读核验预热与订阅"), ("run", "显式授权运行单日模拟盘")):
        sub = commands.add_parser(name, help=help_text, allow_abbrev=False)
        session_options(sub, command=name)
    recovery = commands.add_parser("recover", help="只读查询模拟成交，默认预览本地账本回补",
                                   allow_abbrev=False)
    recovery.add_argument("--day", type=date.fromisoformat, required=True, help="最新模拟账本的交易日")
    recovery.add_argument("--apply", action="store_true", help="核对通过后备份并更新本地账本")
    data_options(recovery, membership=False)
    status = commands.add_parser("status", help="查看本地心跳快照，默认最近交易日", allow_abbrev=False)
    status.add_argument("--day", type=date.fromisoformat, help="美东交易日")
    args = parser.parse_args(argv)
    if args.command == "recover":
        from .recovery import recover

        try:
            return recover(args)
        except RuntimeError as exc:
            parser.error(str(exc))
    if args.command == "status":
        try:
            print(json.dumps(read_status(args.day), ensure_ascii=False))
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
        return
    if args.command in ("check", "prepare"):
        if args.command == "prepare" and not args.quiet:
            print("[盘前] 正在加载行情模块和交易日历…", file=sys.stderr, flush=True)
        from .data import execute

        return execute(args)

    from .paper import start

    try:
        return start(args)
    except (ValueError, OSError, RuntimeError) as exc:
        parser.error(str(exc))
