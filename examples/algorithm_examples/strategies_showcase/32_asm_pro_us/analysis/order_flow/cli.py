"""ASM Pro 订单流研究。collect 只访问行情，replay 只读本地归档。"""

import argparse
import json
from pathlib import Path

from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from ...data.quotes import QuoteError, category, now_utc, security
from ...paths import ROOT
from .metrics import BOOK_TTL, GRACE, Flow, utc


FOLDER = ROOT / "resources" / "order-flow"


class Stream:
    def __init__(self, tick_sink=None):
        self.flows = {}
        self.last = self.start = self.stop = None
        self.tick_sink = tick_sink

    def push(self, event):
        at = utc(event["at"])
        if self.stop or (self.last and at < self.last):
            raise ValueError("接收时钟回退或封账后仍有事件")
        self.last = at
        kind = event["kind"]
        if kind == "start":
            symbols = event["symbols"]
            if (self.start or event["schema"] != 1 or event["source"] != "longbridge_push"
                    or not symbols or len(symbols) != len(set(symbols))):
                raise ValueError("归档头无效")
            self.start = at
            self.flows = {security(symbol): Flow(symbol, at, self.tick_sink) for symbol in symbols}
        elif not self.start:
            raise ValueError("缺少归档头")
        elif kind == "stop":
            ready = utc(event["ready"])
            if not self.start <= ready <= at:
                raise ValueError("订阅时间无效")
            for flow in self.flows.values():
                flow.ready = ready
            self.stop = at
            self.interrupted = event["interrupted"]
        else:
            self.flows[event["symbol"]].receive(event, at)

    def report(self):
        if not self.stop:
            raise ValueError("采集未封账")
        return dict(
            schema=1, source="longbridge_push", trading_enabled=False,
            start=self.start.isoformat(), stop=self.stop.isoformat(),
            ready=next(iter(self.flows.values())).ready.isoformat(), interrupted=self.interrupted,
            book_ttl_seconds=BOOK_TTL.total_seconds(), grace_seconds=GRACE.total_seconds(),
            symbols={name: flow.report(self.stop) for name, flow in self.flows.items()},
        )


def replay(path, tick_sink=None):
    stream = Stream(tick_sink)
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            stream.push(json.loads(line))
    return stream.report()


def show(**fields):
    print(json.dumps(dict(trading_enabled=False, **fields), ensure_ascii=False), flush=True)


def record(args):
    from .feed import collect

    folder = args.output / now_utc().strftime("%Y%m%dT%H%M%S.%fZ")
    folder.mkdir(parents=True, exist_ok=False)
    path = folder / "events.jsonl"
    show(phase="connecting", events=str(path), symbols=args.symbols)
    stream = Stream()
    with path.open("x", encoding="utf-8") as handle:
        def emit(event):
            handle.write(json.dumps(event, separators=(",", ":"), allow_nan=False) + "\n")
            stream.push(event)

        def progress():
            handle.flush()
            now = now_utc()
            show(phase="collecting", at=now.isoformat(), symbols={
                name: flow.health(now) for name, flow in stream.flows.items()
            })

        collect(args.env, args.symbols, args.seconds, emit, progress, args.sample_count)
    report = stream.report()
    target = folder / "report.json"
    atomic_json(target, report)
    return report, target


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    modes = parser.add_subparsers(dest="mode", required=True)
    live = modes.add_parser("collect", help="连接长桥只读行情并保存事件")
    live.add_argument("--symbols", nargs="+", required=True, type=security)
    live.add_argument("--seconds", type=int, default=60, help="订阅成功后采集秒数")
    live.add_argument("--env", type=Path, default=ROOT / ".env")
    live.add_argument("--output", type=Path, default=FOLDER, help="独立采集目录")
    live.add_argument("--sample-count", type=int, default=0, help="另存最近 0–1000 笔，不计入实时流")
    offline = modes.add_parser("replay", help="离线重算归档，核对采集报告")
    offline.add_argument("--input", type=Path, required=True, help="events.jsonl 路径")
    offline.add_argument("--ticks", type=Path, help="另外导出逐笔判向及累计值到新的 JSONL 文件")
    args = parser.parse_args(argv)
    if args.mode == "collect":
        if args.seconds <= 0 or not 0 <= args.sample_count <= 1000:
            parser.error("采集秒数须为正数，拉取笔数须在 0–1000 之间")
        args.symbols = list(dict.fromkeys(args.symbols))
    try:
        if args.mode == "collect":
            report, target = record(args)
            matches = None
        else:
            target = args.input.with_name("replay.json")
            if target.resolve() == args.input.resolve():
                parser.error("回放输出不能覆盖输入")
            original = target.with_name("report.json")
            if args.ticks:
                if args.ticks.resolve() in (target.resolve(), original.resolve()):
                    parser.error("逐笔导出不能占用报告文件")
                with args.ticks.open("x", encoding="utf-8") as ticks:
                    report = replay(args.input, lambda row: ticks.write(json.dumps(row) + "\n"))
            else:
                report = replay(args.input)
            matches = (json.loads(original.read_text(encoding="utf-8")) == report
                       if original.is_file() else None)
            atomic_json(target, report)
        show(phase="finished", report=str(target), matches_capture=matches, symbols={
            name: {key: value for key, value in item.items() if key != "bars"}
            for name, item in report["symbols"].items()
        })
        return 1 if matches is False else 0
    except Exception as exc:
        # 不输出底层异常文本，防止授权信息进入日志。
        error = ("file_error" if isinstance(exc, OSError) and args.mode == "replay" else
                 "invalid_archive" if args.mode == "replay" else
                 str(exc) if isinstance(exc, QuoteError) else category(exc))
        show(phase="failed", error=error, kind=type(exc).__name__)
        return 1
