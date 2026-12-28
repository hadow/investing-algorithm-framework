"""盘前准备的中文进度。仅写标准错误流，保留标准输出的逐行 JSON。"""

from collections import Counter
import sys
from time import monotonic


class PrepareProgress:
    def __init__(self, *, quiet=False):
        self.quiet = quiet
        self.started = self.last = monotonic()
        self.counts = Counter()
        self.stage = ""
        self.item = ""
        self.position = ""
        self.fallback_seen = False
        self.skipped = False

    def show(self, message):
        if not self.quiet:
            self.last = monotonic()
            elapsed = int(self.last - self.started)
            print(f"[盘前 {elapsed // 60:02d}:{elapsed % 60:02d}] {message}",
                  file=sys.stderr, flush=True)

    def track(self, stage, symbols):
        """仅在调用方处理完一只标的后增加完成数。"""
        self.stage = stage
        self.counts.clear()
        self.fallback_seen = False
        total = len(symbols)
        for index, symbol in enumerate(symbols, 1):
            self.item = symbol
            self.skipped = False
            self.position = f"{stage} {index - 1}/{total} ({(index - 1) / total:.1%})"
            if index == 1:
                self.show(f"{self.position} | 正在处理 {symbol}")
            yield symbol
            # 快速读缓存时减少刷屏，慢速下载时按时间报告。
            if index == total or index % 25 == 0 or monotonic() - self.last >= 5:
                result = "已跳过" if self.skipped else "已完成"
                self.show(f"{stage} {index}/{total} ({index / total:.1%}) | {result} {symbol}"
                          f"{self.sources()}")
        self.item = ""

    def sources(self):
        if not self.counts:
            return ""
        return (f" | 本阶段分片 缓存 {self.counts['cache']} 长桥 {self.counts['longbridge']} "
                f"yfinance {self.counts['yfinance']}")

    def request(self, symbol, period, first, last, *, fallback=False):
        label = {"Day": "日线", "Min_15": "15分钟", "Min_1": "1分钟补缺"}[period]
        self.item = f"{symbol} {label} {first} 至 {last}"
        if fallback:
            if not self.fallback_seen or monotonic() - self.last >= 5:
                self.show(f"{self.position} | 额度限制 301607，使用 yfinance | {self.item}")
            self.fallback_seen = True
        elif monotonic() - self.last >= 5:
            self.show(f"{self.position} | 正在获取 {self.item}{self.sources()}")
