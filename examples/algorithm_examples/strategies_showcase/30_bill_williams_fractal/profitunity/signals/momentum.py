"""AO 零轴、方向以及零轴同侧的 Saucer 形态。"""


def momentum_state(ao):
    return ao > 0, ao > ao.shift()


def saucer_signals(ao):
    delta = ao.diff()
    # 最近三柱同处零轴一侧。柱颜色由与上一柱的差值决定，因此还需读取第四柱。
    bull = (ao.rolling(3).min() > 0) & (delta.shift(2) < 0) & (delta.shift() < 0) & (delta > 0)
    bear = (ao.rolling(3).max() < 0) & (delta.shift(2) > 0) & (delta.shift() > 0) & (delta < 0)
    return bull, bear
