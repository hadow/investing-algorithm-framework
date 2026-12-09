"""产生 Pine 五维投票所需的 AC 方向。"""


def acceleration_state(ac, use_slope):
    return ac > ac.shift() if use_slope else ac > 0
