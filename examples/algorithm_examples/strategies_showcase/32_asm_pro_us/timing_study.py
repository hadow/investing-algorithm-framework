"""兼容原命令入口，实现在 studies/entry/timing_study.py。"""

# 目录调整前已启动的采集器仍会按原路径向子进程传递任务。
from .studies.entry.timing_study import _run_chunk as _run_chunk
from .studies.entry.timing_study import main


if __name__ == "__main__":
    main()
