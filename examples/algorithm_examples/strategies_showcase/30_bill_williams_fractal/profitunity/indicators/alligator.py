"""计算 Alligator 的 Jaw、Teeth 和 Lips。"""

import pandas as pd

from investing_algorithm_framework.domain.utils.wilder import rma


def alligator_lines(frame):
    median = ((frame.High + frame.Low) / 2).to_numpy()
    lines = {"jaw": (13, 8), "teeth": (8, 5), "lips": (5, 3)}
    # 位移后的当行值来自历史平滑线，保留实盘可知的计算方向。
    return pd.DataFrame({name: pd.Series(rma(median, length), index=frame.index).shift(offset)
                         for name, (length, offset) in lines.items()}, index=frame.index)
