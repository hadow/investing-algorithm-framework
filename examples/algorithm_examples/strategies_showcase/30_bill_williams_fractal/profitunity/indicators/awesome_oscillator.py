"""以价格中点的快慢 SMA 差计算 Awesome Oscillator。"""

from .ohlc import price_source


def awesome_oscillator(frame, cfg):
    price = price_source(frame, cfg.oscillator_source)
    return price.rolling(cfg.ao_fast).mean() - price.rolling(cfg.ao_slow).mean()
