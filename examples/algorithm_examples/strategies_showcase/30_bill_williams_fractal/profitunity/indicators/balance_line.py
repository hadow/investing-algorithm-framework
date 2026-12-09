"""计算 Pine 策略可配置的平衡线。"""

import pandas as pd

from investing_algorithm_framework.domain.utils.wilder import rma

from .ohlc import price_source


def balance_line(frame, cfg):
    price = price_source(frame, cfg.balance_source)
    if cfg.balance_type == "rma":
        average = pd.Series(rma(price.to_numpy(), cfg.balance_len), index=frame.index)
    elif cfg.balance_type == "sma":
        average = price.rolling(cfg.balance_len).mean()
    else:
        average = price.ewm(span=cfg.balance_len, adjust=False).mean()
    return average.shift(cfg.balance_offset)
