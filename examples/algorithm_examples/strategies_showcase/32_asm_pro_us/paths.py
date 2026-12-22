"""ASM 默认路径。相对输入路径仍由调用方的工作目录解析。"""

from pathlib import Path


ROOT = Path(__file__).resolve().parent
DIRECTORY = ROOT / "resources" / "longbridge-paper"
DEFAULT_MEMBERSHIP = ROOT / "universe_candidates.csv"
DEFAULT_CONFIG = ROOT / "configs" / "enhanced.json"
