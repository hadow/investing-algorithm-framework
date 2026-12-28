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
from .paths import DEFAULT_CONFIG


def main(argv=None, *, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description=__doc__, allow_abbrev=False)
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
        "min_rr": config.min_rr,
        "allow_short": config.allow_short,
        "universe": config.universe.model_dump(),
        **({"dual_index_pause": config.dual_index_pause} if config.variant == "enhanced" else {}),
        **({"spread": config.spread.model_dump()} if config.spread else {}),
        **({"risk": config.risk.model_dump()} if config.risk.max_portfolio_risk else {}),
        **({"two_stage": config.two_stage.model_dump()} if config.two_stage else {}),
        **({"spy_trend_filter": config.spy_trend_filter} if config.variant == "enhanced" else {}),
        "config_hash": config.config_hash(),
        "timezone": config.timezone,
        "calendar": config.calendar,
        "data_mode": config.data_mode,
        "trading_writes_enabled": False,
    }, sort_keys=True))


if __name__ == "__main__":
    main()
