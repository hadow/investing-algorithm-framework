"""保留单文件策略入口，供现有 CLI 和测试导入。"""

if __package__:
    from .profitunity import (
        Settings, bullet_exit, entry_level, entry_signal, normalize_bars, prepare_bars, ratchet_stop,
    )
else:
    from profitunity import (
        Settings, bullet_exit, entry_level, entry_signal, normalize_bars, prepare_bars, ratchet_stop,
    )


__all__ = (
    "Settings", "bullet_exit", "entry_level", "entry_signal", "normalize_bars", "prepare_bars", "ratchet_stop",
)
