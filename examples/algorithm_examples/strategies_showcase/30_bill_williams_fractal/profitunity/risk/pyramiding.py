"""初仓、同向加仓和反手共用的仓位限制。"""


def can_enter(cfg, side, position_side, units):
    enabled = cfg.allow_longs if side == 1 else cfg.allow_shorts
    return enabled and (position_side != -side or cfg.allow_reverse) and (
        position_side != side or units < cfg.max_units
    )
