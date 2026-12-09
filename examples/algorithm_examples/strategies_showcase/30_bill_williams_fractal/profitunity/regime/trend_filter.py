"""扩展模式下要求突破位处于 Alligator Teeth 的顺势一侧。"""


def trend_allows(bar, side, level):
    return bar.regime == side and side * (level - bar.teeth) > 0
