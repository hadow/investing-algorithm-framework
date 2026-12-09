"""按 AO 与 AC 的同向变化计算绿区、红区和灰区。"""

import numpy as np
import pandas as pd


def zone_state(ao, ac):
    momentum, acceleration = ao.diff(), ac.diff()
    zone = pd.Series(np.select(
        [(momentum > 0) & (acceleration > 0), (momentum < 0) & (acceleration < 0)],
        [1, -1], default=0,
    ), index=ao.index)
    # 变色和灰区都会断开连色计数，缺少完整指标值时也处于灰区。
    runs = zone.ne(zone.shift()).cumsum()
    count = (zone.groupby(runs).cumcount() + 1).where(zone.ne(0), 0)
    return zone, count
