"""按 Alligator 三线顺序识别多头、空头和盘整。"""

import numpy as np
import pandas as pd


def trend_regime(lines, atr, minimum_spread):
    jaw, teeth, lips = lines.jaw, lines.teeth, lines.lips
    open_mouth = (lips - jaw).abs() >= atr * minimum_spread
    return pd.Series(np.select(
        [open_mouth & (lips > teeth) & (teeth > jaw), open_mouth & (lips < teeth) & (teeth < jaw)],
        [1, -1], default=0,
    ), index=lines.index)
