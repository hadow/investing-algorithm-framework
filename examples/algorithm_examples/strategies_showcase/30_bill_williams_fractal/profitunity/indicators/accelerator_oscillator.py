"""计算 Accelerator Oscillator，保留 Pine 的两种公式。"""


def accelerator_oscillator(ao, cfg):
    average = ao.rolling(cfg.ac_len).mean()
    return ao - average if cfg.ac_mode == "difference" else average
