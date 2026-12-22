"""收盘后跟随现有本地归档，不启动行情或交易上下文。"""

from datetime import timedelta
import os
import time

from investing_algorithm_framework.infrastructure.longbridge.runner import single_runner
from investing_algorithm_framework.infrastructure.longbridge.runtime import atomic_json

from .volatility_study import FOLDER, available, now_utc, run, sessions_for


def watch(workers):
    sessions = sessions_for(False)
    deadline = sessions[-1].close + timedelta(hours=2)
    stop = FOLDER / "STOP"
    with single_runner(FOLDER):
        last = None
        current = {}

        def status(phase, **details):
            atomic_json(FOLDER / "watch.json", dict(
                phase=phase, trading_enabled=False, pid=os.getpid(), at=now_utc().isoformat(),
                deadline=deadline.isoformat(), window=[str(s.date) for s in sessions],
                **current, **details,
            ))

        while not stop.exists():
            now = now_utc()
            try:
                ready, phase = available(sessions, now)
                if ready and last != ready[-1].date:
                    status("evaluating", through=str(ready[-1].date))
                    report = run(workers=workers)
                    current = dict(covered=report["covered"], file=report["file"],
                                   positive_excess=report["positive_excess"])
                    last = ready[-1].date
                    if report["state"] == "complete":
                        status("complete")
                        return
                if now >= deadline:
                    status("incomplete")
                    return
                status(phase, waiting_for=str(sessions[len(ready)].date))
            except (ValueError, OSError, KeyError) as exc:
                # 不以分钟线替代缺失盘口，不跳过出错日，也不持续重算已确认损坏的输入。
                status("invalid_archive", error=str(exc))
                raise
            time.sleep(60)
        status("stopped")
