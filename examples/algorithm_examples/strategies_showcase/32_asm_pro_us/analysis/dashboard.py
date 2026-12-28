"""本机自选监控服务。行情按市场共享，浏览器只读取评分和管理本次会话的名单。"""

import argparse
from collections import deque
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from secrets import token_hex
from threading import Condition, Thread
import webbrowser

from ...market_data import HK, NY
from ..data.quotes import QuoteError, now_utc
from ..paths import ROOT
from .watch import EVENTS, next_check
from .watchlist import ISSUES, SORT_NAMES, groups, market_board, rank


ASSETS = Path(__file__).with_name("panel")
FILES = {"/": ("index.html", "text/html"), "/panel.css": ("panel.css", "text/css"),
         "/panel.js": ("panel.js", "text/javascript")}
ZONES = {HK: "HK", NY: "US"}
ERRORS = {
    "credentials": "行情授权不可用，请检查本地长桥配置",
    "rate_limit": "行情请求受限，请稍后重试",
    "network": "行情网络连接失败", "dns": "行情网络连接失败",
    "invalid_push_candlestick_mode": "K 线推送模式配置有误",
}


def snapshot(zone, symbols, now, env, memory, previous, ranks, clock):
    """只回放一次。三个榜单各自跟踪可比较的上批名次，切换排序无需重新取行情。"""
    board = market_board(zone, symbols, now, env, memory, previous, "spread", None,
                         clock if env else None, history_size=130)
    for row in previous.values():
        row["reasons"] = [ISSUES.get(code, code) for code in row.get("rejected", ())]
    lists = {}
    for key in SORT_NAMES:
        # rank 会给每行写入名次，其他排序不得改写主榜历史。
        rows = {s: dict(r, rank=None) for s, r in previous.items()}
        ordered = board if key == "spread" else rank(rows, key, None, ranks.get(key, {}))
        if key != "spread":
            ranks[key] = rows
        lists[key] = [dict(symbol=r["symbol"], rank=r["rank"], change=r["rank_change"])
                      for r in ordered["ranking"]]
        lists[key].extend(dict(symbol=r["symbol"], reason=ISSUES.get(r["reason"], "行情暂不可用"))
                          for r in ordered["excluded"])
    return dict(checked_at=now.isoformat(), expected_end=board["expected_end"],
                benchmark=board["benchmark"], timezone=zone.key, lists=lists, rows=previous,
                alerts=board["alerts"])


class Monitor:
    """每个市场只有一个行情任务。换名单时丢弃仍在途的旧批次。"""

    def __init__(self, markets, env=None, clock=now_utc):
        self.clock, self.env = clock, env
        self.condition = Condition()
        self.closed = False
        self.version = 0
        self.generation = dict.fromkeys(ZONES, 0)
        self.markets, self.boards, self.due = {}, {}, {}
        self.alerts = deque(maxlen=200)
        self.last_alert = {}
        self.replace(markets)

    def changed(self):
        self.version += 1
        self.condition.notify_all()

    def replace(self, markets):
        with self.condition:
            for zone in ZONES:
                if markets.get(zone) != self.markets.get(zone):
                    self.generation[zone] += 1
                    self.boards.pop(zone, None)
                    self.due.pop(zone, None)
            self.markets = markets
            self.changed()

    def refresh(self):
        with self.condition:
            for zone in self.markets:
                if not self.boards.get(zone, {}).get("loading"):
                    self.due.pop(zone, None)
            self.changed()

    def state(self):
        with self.condition:
            markets = {}
            for zone, symbols in self.markets.items():
                due = self.due.get(zone)
                markets[ZONES[zone]] = dict(self.boards.get(zone, {}), symbols=symbols,
                                            next_check=due.astimezone(zone).isoformat() if due else None)
            return dict(version=self.version, markets=markets, alerts=list(self.alerts),
                        source="longbridge" if self.env else "cache", trading_enabled=False)

    def update(self, zone, memory, ranks, *, generation=None):
        with self.condition:
            now = self.clock()
            symbols = self.markets.get(zone)
            if self.closed or not symbols or self.due.get(zone, now) > now:
                return
            # 工作线程唤醒后到进入本方法之间也可能换过名单。
            if generation is not None and generation != self.generation[zone]:
                return
            generation = self.generation[zone]
            old = self.boards.get(zone, {})
            previous = old.get("rows", {}).copy()
            self.boards[zone] = dict(old, loading=True)
            self.changed()
        # 行情调用不能占用 HTTP 请求的锁。错误时保留上次快照，但明确标记失效。
        try:
            view = snapshot(zone, symbols, now, self.env, memory, previous, ranks, self.clock)
            due = next_check(now, zone)
        except Exception as exc:
            message = ERRORS.get(str(exc)) if isinstance(exc, QuoteError) else None
            view = dict(old, error=message or "行情或评分暂不可用，请检查数据源后重试", alerts=[])
            if "lists" in view:
                view["lists"] = {
                    key: [dict(symbol=symbol, reason="更新失败") for symbol in symbols]
                    for key in SORT_NAMES
                }
            due = self.clock() + timedelta(minutes=1)
        with self.condition:
            if self.closed or self.generation[zone] != generation:
                return
            for item in view.pop("alerts"):
                name, stamp = item["symbol"], item["as_of"]
                prior = old.get("rows", {}).get(name)
                if prior and prior.get("config_hash") != view["rows"][name].get("config_hash"):
                    continue
                if self.last_alert.get(name, "") >= stamp:
                    continue
                self.last_alert[name] = stamp
                self.alerts.appendleft(dict(symbol=name, market=ZONES[zone], as_of=stamp,
                                            messages=[EVENTS[k] for k in item["events"]]))
            self.due[zone] = due
            self.boards[zone] = dict(view, loading=False)
            self.changed()

    def worker(self, zone):
        generation = -1
        while True:
            with self.condition:
                if self.closed:
                    return
                now = self.clock()
                delay = (self.due.get(zone, now) - now).total_seconds()
                if zone not in self.markets or delay > 0:
                    self.condition.wait(min(60, delay) if delay > 0 else None)
                    continue
                if generation != self.generation[zone]:
                    generation = self.generation[zone]
                    memory, ranks = {}, {}
            self.update(zone, memory, ranks, generation=generation)

    def start(self):
        for zone in ZONES:
            Thread(target=self.worker, args=(zone,), daemon=True, name=f"asm-{ZONES[zone]}").start()

    def stop(self):
        with self.condition:
            self.closed = True
            self.condition.notify_all()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, data=b"", mime="application/json", tag=None):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; "
                         "style-src 'self' 'unsafe-inline'; "
                         "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        if tag:
            self.send_header("ETag", tag)
        self.end_headers()
        if data:
            self.wfile.write(data)

    def allowed(self):
        origin = self.server.origin
        return (self.headers.get("Host") == origin.removeprefix("http://")
                and self.headers.get("Origin", origin) == origin)

    def do_GET(self):
        if not self.allowed():
            return self.reply(403)
        if self.path in FILES:
            filename, mime = FILES[self.path]
            return self.reply(200, (ASSETS / filename).read_bytes(), mime)
        if self.path != "/api/state":
            return self.reply(404)
        state = self.server.monitor.state()
        tag = f'"{self.server.instance}-{state["version"]}"'
        if self.headers.get("If-None-Match") == tag:
            return self.reply(304, tag=tag)
        self.reply(200, state, tag=tag)

    def do_POST(self):
        # 禁止跨站触发刷新。前端只能调整本次进程的代码列表，不能切换授权或读写文件。
        if not self.allowed() or self.headers.get("X-ASM-Panel") != "1":
            return self.reply(403)
        if self.path == "/api/refresh":
            self.server.monitor.refresh()
        elif self.path == "/api/watchlist":
            try:
                size = int(self.headers.get("Content-Length", 0))
                if not 0 < size <= 8192:
                    raise ValueError
                symbols = json.loads(self.rfile.read(size))
                if not isinstance(symbols, list) or not all(isinstance(s, str) for s in symbols):
                    raise ValueError
                markets = groups(symbols, None)
            except (ValueError, RecursionError):
                return self.reply(400, dict(error="请填写有效代码，例如 0981.HK、AAPL.US"))
            self.server.monitor.replace(markets)
        else:
            return self.reply(404)
        self.reply(200, dict(ok=True))


class Server(ThreadingHTTPServer):
    def __init__(self, monitor, port):
        super().__init__(("127.0.0.1", port), Handler)
        self.monitor = monitor
        self.instance = token_hex(8)
        self.origin = f"http://127.0.0.1:{self.server_port}"


def main(argv=None):
    parser = argparse.ArgumentParser(prog="cli.py dashboard", description=__doc__, allow_abbrev=False)
    parser.add_argument("symbols", nargs="*", help="如 0981.HK AAPL.US")
    parser.add_argument("--watchlist", type=Path, help="UTF-8 自选股文件，默认使用示例名单")
    parser.add_argument("--source", choices=("cache", "longbridge"), default="cache", help="默认离线缓存")
    parser.add_argument("--env", type=Path, default=ROOT / ".env", help="长桥只读行情授权配置")
    parser.add_argument("--port", type=int, default=8765, help="本机端口，0 表示自动分配")
    parser.add_argument("--open", action="store_true", help="在默认浏览器打开面板")
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("端口须在 0–65535 之间")
    path = args.watchlist
    if not path and not args.symbols:
        path = ROOT / "configs" / "watchlist.example.txt"
    try:
        markets = groups(args.symbols, path)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    monitor = Monitor(markets, args.env if args.source == "longbridge" else None)
    try:
        server = Server(monitor, args.port)
    except OSError:
        parser.error("本机端口不可用，可使用 --port 0 自动分配")
    with server:
        print(f"ASM Pro 自选股监控  {server.origin}  |  {args.source}  |  Ctrl+C 退出", flush=True)
        monitor.start()
        try:
            if args.open:
                webbrowser.open(server.origin)
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            monitor.stop()
