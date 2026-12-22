"""兼容原命令入口，实现在 broker/paper.py。"""

from pathlib import Path
import sys

if not __package__:
    script = Path(__file__).resolve()
    sys.path.insert(0, str(script.parents[4]))
    __package__ = f"examples.algorithm_examples.strategies_showcase.{script.parent.name}"

from .broker.paper import main


if __name__ == "__main__":
    main()
