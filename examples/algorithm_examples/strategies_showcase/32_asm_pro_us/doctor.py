"""离线校验 ASM Pro 美股配置，输出可复现的诊断信息。"""

import argparse
import json
from pathlib import Path

if not __package__:
    import sys

    script = Path(__file__).resolve()
    sys.path.insert(0, str(script.parents[4]))
    __package__ = f"examples.algorithm_examples.strategies_showcase.{script.parent.name}"

from .config import STRATEGY_VERSION, load_config


DEFAULT_CONFIG = Path(__file__).resolve().parent / "configs" / "enhanced.json"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG,
                        help="本地 JSON 配置路径，默认使用 enhanced.json")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    # 此入口完全不创建行情或交易客户端。交易写入状态不能由配置覆盖。
    print(json.dumps({
        "strategy": "asm_pro_us",
        "strategy_version": STRATEGY_VERSION,
        "variant": config.variant,
        "config_hash": config.config_hash(),
        "timezone": config.timezone,
        "calendar": config.calendar,
        "data_mode": config.data_mode,
        "trading_writes_enabled": False,
    }, sort_keys=True))


if __name__ == "__main__":
    main()
