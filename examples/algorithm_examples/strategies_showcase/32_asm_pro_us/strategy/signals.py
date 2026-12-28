# SPDX-License-Identifier: GPL-3.0-or-later
# Apex Signal Matrix Pro © 2026 FarbodGhasemlu，基于 asmPro.pine 150aa19 的 Python 移植。
"""原版五项合成、共用冷却和图上活动方向。这里没有账户或委托。"""

from math import isfinite, nan

from .indicators import EMA, SIDES, clamp, norm


class Scores:
    def __init__(self, weights):
        self.weights = weights
        self.smoothing = {name: EMA(3) for name, _ in SIDES}

    def update(self, row):
        w = self.weights
        total = w.trend + w.momentum + w.structure + w.participation + w.rr
        for side, d in SIDES:
            aligned = (d * (row["htf_ema55"] - row["htf_ema200"]) > 0
                       and d * (row["htf_close"] - row["htf_ema55"]) > 0)
            higher = 65 + 0.35 * norm(row["htf_adx"], 10, 35) if aligned else 35
            base = (row[f"trend_{side}"] * (w.trend / total)
                    + row[f"momentum_{side}"] * (w.momentum / total)
                    + row[f"structure_{side}"] * (w.structure / total)
                    + row["participation"] * (w.participation / total)
                    + row[f"rr_score_{side}"] * (w.rr / total))
            composite = (base * 0.82 + higher * 0.18) * row["regime_factor"]
            row[f"htf_aligned_{side}"] = aligned
            row[f"htf_score_{side}"] = higher
            row[f"base_{side}"] = base
            row[f"composite_{side}"] = composite
            row[f"score_{side}"] = clamp(self.smoothing[side].update(composite))


class Signals:
    def __init__(self, min_rr, two_stage=None, spread=None, *, allow_short=False):
        self.min_rr = min_rr
        self.two_stage = two_stage
        self.spread_rule = spread
        self.allow_short = allow_short
        self.previous = {"long": nan, "short": nan}
        self.last_signal = None

    def update(self, row, index, *, record_signal=True):
        long, short = row["score_long"], row["score_short"]
        spread = long - short
        confidence = clamp(0.65 * max(long, short) + 0.70 * abs(spread))
        # 与原脚本一致，输出本根触发前的距离，多空信号共用一个冷却时钟。
        since = 100000 if self.last_signal is None else index - self.last_signal
        row.update(spread=spread, confidence=confidence, bars_since_signal=since,
                   bias=1 if spread > 8 else -1 if spread < -8 else 0,
                   cooldown_ready=since >= 6)
        if self.spread_rule:
            # 平多和开空分开计算，两个方向共用意图冷却，退出不受冷却限制。
            rule = self.spread_rule
            entry = row.get("entry_spread", spread)
            lead = isfinite(entry) and entry > rule.entry_above
            reverse = isfinite(spread) and spread < rule.exit_below
            ready = lead and isfinite(row["rr_long"]) and row["rr_long"] >= self.min_rr
            row.update(entry_mode="spread", entry_above=rule.entry_above, exit_below=rule.exit_below,
                       bias=int(lead) - int(reverse), spread_above_entry=lead, spread_exit=reverse,
                       signal_long=ready and since >= 6, signal_short=reverse)
            if self.allow_short:
                lead_short = isfinite(spread) and spread < -rule.entry_above
                ready_short = lead_short and isfinite(row["rr_short"]) and row["rr_short"] >= self.min_rr
                row.update(entry_side="short" if spread < 0 else "long",
                           spread_below_entry=lead_short, short_entry_below=-rule.entry_above,
                           short_exit=isfinite(spread) and spread > -rule.exit_below,
                           short_exit_above=-rule.exit_below, signal_short=ready_short and since >= 6)
                return int(row["signal_long"]) - int(row["signal_short"])
            return int(row["signal_long"])
        direction = 0
        for side, d in SIDES:
            score, prev = row[f"score_{side}"], self.previous[side]
            # 两阶段仅改变增强版做多提醒。观察时无需已有足够的净盈利空间。
            staged = self.two_stage if d == 1 else None
            threshold = staged.min_score if staged else 67
            crossed = score >= threshold and prev < threshold
            accelerated = score >= 80 and score > prev + 2
            if staged and staged.mode == "simple":
                # 分项及市场状态已计入综合分。上穿和加速只保留作诊断。
                quality = score >= threshold
                allowed = row["rsi"] > 50
                signal = since >= 6 and allowed and quality
            else:
                quality = (score >= threshold and d * spread > 8 and row[f"trend_{side}"] >= 45
                           and row[f"momentum_{side}"] >= 45
                           and (staged is not None or row[f"rr_{side}"] >= self.min_rr))
                trend = (row["htf_supertrend_bullish"] and row["rsi"] > 50
                         if staged else row[f"htf_aligned_{side}"])
                allowed = row["regime"] != "chop" and trend
                signal = since >= 6 and allowed and quality and (crossed or accelerated)
            row[f"previous_{side}"] = prev
            row[f"quality_{side}"] = quality
            row[f"filter_{side}"] = allowed
            row[f"cross_{side}"] = crossed
            row[f"acceleration_{side}"] = accelerated
            row[f"signal_{side}"] = signal
            row[f"strong_{side}"] = signal and score >= 80 and confidence >= 70
            self.previous[side] = score
            if signal:
                direction = d
                if record_signal:
                    self.last_signal = index
        return direction


class TradeMap:
    def __init__(self):
        self.active = self.side = 0
        self.trail = None
        self.levels = dict.fromkeys(("map_entry", "map_stop", "map_tp1", "map_tp2", "map_tp3"))
        self.signal_end = None

    def adjust(self, event):
        if self.side:
            self.levels = {key: event.price(value) for key, value in self.levels.items()}
        if self.trail is not None:
            self.trail = event.price(self.trail)

    def update(self, row, direction):
        before = self.active
        close = row["close"]
        if direction:
            self.active = self.side = direction
            self.signal_end = row["end"]
            name = "long" if direction == 1 else "short"
            stop = row[f"stop_{name}"]
            distance = max(direction * (close - stop), 0.15 * row["atr_safe"])
            # 图上三个 TP 只展示。图上 TP1 不沿用受对侧区域约束的候选价。
            self.levels.update(map_entry=close, map_stop=stop)
            for n in (1, 2, 3):
                self.levels[f"map_tp{n}"] = close + direction * distance * n

        checked = self.active
        reasons = []
        if checked:
            own, other = ("long", "short") if checked == 1 else ("short", "long")
            base = row[f"trail_{own}"]
            # Pine 462/464 读取 activeTrail[1]，覆盖信号也继承上一根的跟踪线。
            if self.trail is None or checked * (base - self.trail) > 0:
                self.trail = base
            if checked * (close - self.levels["map_stop"]) <= 0:
                reasons.append("stop")
            if checked * (close - self.trail) <= 0:
                reasons.append("trail")
            if row[f"score_{own}"] <= 48:
                reasons.append("score")
            if row[f"score_{other}"] > row[f"score_{own}"] + 4:
                reasons.append("opposing_score")
        checked_trail = self.trail
        if reasons:
            # 默认退出后保留地图，清除活动方向与跟踪线。
            self.active, self.trail = 0, None
        row.update(
            **self.levels, map_side=self.side, map_signal_end=self.signal_end,
            prior_active_side=before, active_side=self.active, active_trail=self.trail,
            checked_trail=checked_trail, exit_long=bool(reasons and checked == 1),
            exit_short=bool(reasons and checked == -1), exit_reason="|".join(reasons),
            same_bar_exit=bool(direction and reasons),
            same_side_overwrite=bool(direction and direction == before),
            reverse_overwrite=bool(direction and direction == -before),
        )
