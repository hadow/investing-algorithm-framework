"""确定性策略测试。行情样本是单元测试夹具。"""

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from investing_algorithm_framework.domain.utils.wilder import rma, wilder_atr

DIRECTORY = Path(__file__).resolve().parents[2] / "examples" / "algorithm_examples" / (
    "strategies_showcase/31_supertrend_rsi_adaptive"
)
PACKAGE = "examples.algorithm_examples.strategies_showcase.31_supertrend_rsi_adaptive"
configuration = import_module(f"{PACKAGE}.config")
indicators = import_module(f"{PACKAGE}.indicators")
market = import_module(f"{PACKAGE}.market")
paper = import_module(f"{PACKAGE}.paper")
portfolio = import_module(f"{PACKAGE}.portfolio")
research = import_module(f"{PACKAGE}.research")
signals = import_module(f"{PACKAGE}.signals")
universe_api = import_module(f"{PACKAGE}.universe")

Config, Variant, Trend = configuration.Config, configuration.Variant, configuration.Trend
ExitMode, StopMode, RegimeMode = configuration.ExitMode, configuration.StopMode, configuration.RegimeMode
load_config = configuration.load_config
Engine = import_module(f"{PACKAGE}.engine").Engine
ADX, RSI, Supertrend = indicators.ADX, indicators.RSI, indicators.Supertrend
EfficiencyRatio, Direction = indicators.EfficiencyRatio, indicators.Direction
BearishDivergence = indicators.BearishDivergence
NY, Bar, Session, CorporateAction = market.NY, market.Bar, market.Session, market.CorporateAction
aggregate, buckets = market.aggregate, market.buckets
read_history, xnys_sessions = market.read_history, market.xnys_sessions
locked_account, synchronize = paper.locked_account, paper.synchronize
OrderEvent, Portfolio = portfolio.OrderEvent, portfolio.Portfolio
split_windows, variants = research.split_windows, research.variants
Entry, MarketRegime, State = signals.Entry, signals.MarketRegime, signals.State
SignalMachine = signals.SignalMachine
Universe, percentiles = universe_api.Universe, universe_api.percentiles


OPEN = datetime(2024, 7, 2, 13, 30, tzinfo=timezone.utc)


def make_bar(index, close, *, opening=None, high=None, low=None, symbol="SPY.US", span=1):
    start = OPEN + timedelta(minutes=index)
    opening = close if opening is None else opening
    return Bar(symbol, start, start + timedelta(minutes=span), opening,
               max(opening, close) + 0.1 if high is None else high,
               min(opening, close) - 0.1 if low is None else low, close, 1_000)


def one_session(count):
    day = OPEN.astimezone(NY).date()
    return {day: Session(day, OPEN, OPEN + timedelta(minutes=count))}


def simple_config(variant=Variant.BASELINE, **kwargs):
    base = Config()
    return replace(
        base,
        strategy=replace(base.strategy, variant=variant),
        timeframes=replace(base.timeframes, signal="1m", trend="5m"),
        supertrend=replace(base.supertrend, ltf=Trend(2, 1.0), htf=Trend(2, 1.0)),
        exit=replace(base.exit, min_stop_distance_atr=0.2,
                     max_stop_distance_atr=6.0, initial_stop_mode=StopMode.ATR),
        rsi=replace(base.rsi, period=2),
        regime=replace(base.regime, er_period=3, adx_period=2, flip_count_window=3,
                       max_flip_count=0),
        session=replace(base.session, entry_delay_minutes=0,
                        stop_entry_before_close_minutes=0, force_exit_before_close_minutes=0,
                        **kwargs),
    )


def sample_entry(symbol="SPY.US", stop=98):
    return Entry(symbol, OPEN, 100.0, stop, 2.0, 0.8, 13.0, MarketRegime.TRENDING)


def test_wilder_indicators_warmup_and_reset():
    bars = [make_bar(i, v) for i, v in enumerate([10, 11, 10, 13, 15, 11, 14, 12])]
    st, rsi, er, adx = Supertrend(3, 1.0, 3), RSI(3, 4), EfficiencyRatio(3), ADX(3)

    def trace():
        result = []
        for bar in bars:
            flip = st.update(bar)
            result.append((st.atr, st.upper, st.lower, st.direction, flip,
                           rsi.update(bar.close), er.update(bar.close), adx.update(bar)))
        return result

    trace_one = trace()
    atr = wilder_atr(*(np.array([getattr(b, key) for b in bars])
                       for key in ("high", "low", "close")), 3)
    assert [row[0] for row in trace_one][2:] == pytest.approx(atr[2:])
    changes = np.diff([b.close for b in bars])
    gain, loss = rma(np.maximum(changes, 0), 3), rma(np.maximum(-changes, 0), 3)
    assert [x[5] for x in trace_one][3:] == pytest.approx((100 * gain / (gain + loss))[2:])
    assert [x[4] for x in trace_one].count(True) >= 2
    assert trace_one[3][1] < 13 + trace_one[3][0]
    assert trace_one[3][6] == pytest.approx(3 / 5)
    assert trace_one[4][7] is None and trace_one[5][7] is not None
    assert st.flip_count_ready and st.flip_count == sum(x[4] for x in trace_one[-3:])
    assert rsi.minimum <= rsi.value <= rsi.maximum and rsi.previous is not None
    for indicator in (st, rsi, er, adx):
        indicator.reset()
    assert trace() == trace_one


def test_flat_rsi_flat_adx_and_unidirectional_rsi():
    rsi, er, adx = RSI(2, 5), EfficiencyRatio(2), ADX(2)
    for i in range(5):
        bar = make_bar(i, 20, high=20, low=20)
        rsi.update(bar.close)
        er.update(bar.close)
        adx.update(bar)
    assert rsi.value == 50 and er.value == 0 and adx.value == 0
    assert rsi.update(21) == 100.0 and rsi.crosses_above(50)
    rsi.reset()
    for value in (23, 22, 21):
        rsi.update(value)
    assert rsi.value == 0


def test_divergence_requires_right_side_candles():
    div = BearishDivergence(left=1, right=1)
    events = [div.update(h, r) for h, r in [(10, 60), (12, 72), (11, 65), (13, 70), (12, 54)]]
    assert events == [False, False, False, False, True]


def fixed_indicators(monkeypatch, machine, rsi_sequence, er_sequence=None):
    # 采用明确的指标路径隔离状态机，数值递推由独立测试验证。
    machine.local.direction = Direction.BULLISH
    machine.local.upper, machine.local.lower = 104, 97
    machine.local.average.value = 2
    machine.local.flips.extend([False] * machine.local.flip_window)
    monkeypatch.setattr(machine.local, "update", lambda bar: False)
    rsi_values = iter(rsi_sequence)

    def rsi_value(close):
        machine.rsi.previous, machine.rsi.value = machine.rsi.value, next(rsi_values)
        return machine.rsi.value

    monkeypatch.setattr(machine.rsi, "update", rsi_value)
    if er_sequence is not None:
        values = iter(er_sequence)
        monkeypatch.setattr(machine.er, "update", lambda _: setattr(machine.er, "value", next(values)))


def test_pullback_same_bar_recovery_and_single_use(monkeypatch):
    machine = SignalMachine(simple_config(Variant.PULLBACK))
    fixed_indicators(monkeypatch, machine, [60, 45, 54, 56])
    one = make_bar(0, 103)
    pullback = make_bar(1, 101, low=99)
    assert machine.on_signal_close(one).entry is None
    assert machine.on_signal_close(pullback).entry is None
    assert machine.state == State.PULLBACK
    assert machine.on_signal_close(pullback).entry is None
    recovered = machine.on_signal_close(make_bar(2, 103))
    assert recovered.entry.setup_low == 99 and recovered.entry.setup_bars == 2
    machine.submit_entry()
    machine.finish_entry(held=False)
    assert machine.on_signal_close(make_bar(3, 104)).entry is None


@pytest.mark.parametrize("sequence", [[60, 45, 34, 55, 55], [60, 45, 45, 45, 55],
                                     [60, 45, 51, 51, 56]])
def test_pullback_invalidation_expiry_and_confirmation_window(monkeypatch, sequence):
    base = simple_config(Variant.PULLBACK)
    machine = SignalMachine(replace(base, pullback=replace(
        base.pullback, max_bars=3, confirmation_bars=1,
    )))
    fixed_indicators(monkeypatch, machine, sequence)
    assert not any(machine.on_signal_close(make_bar(i, 100)).entry for i in range(len(sequence)))
    assert machine.setup is None


def test_regime_entry_and_on_trend_modes(monkeypatch):
    RegimeTiming = configuration.RegimeTiming

    base = simple_config(Variant.REGIME)
    base = replace(base, regime=replace(base.regime, mode=RegimeMode.ER))
    decisions = []
    for timing in (RegimeTiming.ENTRY, RegimeTiming.TREND):
        machine = SignalMachine(replace(base, regime=replace(base.regime, timing=timing)))
        fixed_indicators(monkeypatch, machine, [60, 45, 55], [0.8, 0.1, 0.2])
        decisions.append([machine.on_signal_close(make_bar(i, price)).entry
                          for i, price in enumerate((103, 101, 104))][-1])
    assert decisions[0] is None and decisions[1] is not None


def test_completed_higher_timeframe_missing_and_shortened():
    session = next(iter(one_session(390).values()))
    source = [make_bar(i, 100) for i in range(390)]
    full = list(aggregate(source, session, 240, 1))
    tails = list(aggregate(source, session, 240, 1, True))
    assert [(b.start, b.end, b.shortened) for b in full] == [
        (OPEN, OPEN + timedelta(hours=4), False),
    ]
    assert tails[1].shortened and tails[1].end == session.close
    assert list(aggregate(source[1:], session, 240, 1, True)) == [tails[1]]
    assert len(list(aggregate(source, session, 1440, 1))) == 1


def test_calendar_holiday_early_close_and_dst():
    july = xnys_sessions(date(2024, 7, 2), date(2024, 7, 5))
    assert date(2024, 7, 4) not in july
    shortened = july[date(2024, 7, 3)]
    assert shortened.close.astimezone(NY).hour == 13
    assert len(list(buckets(shortened, 1))) == 210
    assert list(xnys_sessions(shortened.date, shortened.date)) == [shortened.date]
    march = xnys_sessions(date(2024, 3, 8), date(2024, 3, 11))
    assert [session.open.hour for session in march.values()] == [14, 13]


def test_parquet_multiindex_and_bad_timestamps(tmp_path):
    import pandas as pd

    bars = [make_bar(i, 20) for i in range(4)]
    rows = [{"Datetime": b.start, "Symbol": b.symbol, "Open": b.open, "High": b.high,
             "Low": b.low, "Close": b.close, "Volume": b.volume} for b in bars]
    rows = [rows[1], rows[0], rows[0], rows[3], {**rows[3], "Close": 20.01}]
    path = tmp_path / "bars.parquet"
    pd.DataFrame(rows).set_index(["Symbol", "Datetime"]).to_parquet(path)
    result, _, report = read_history([path], ["SPY.US"], 1, sessions=one_session(4))
    assert len(result["SPY.US"]) == 2
    assert report[0]["missing_bars"] == 2 and report[0]["duplicate_bars"] == 2
    assert report[0]["out_of_order_bars"] == 1 and report[0]["conflicting_duplicates"] == 1


def test_portfolio_reserves_cash_sector_heat_and_handles_duplicates():
    config = simple_config()
    book = Portfolio(config, {"SPY.US": "Broad", "QQQ.US": "Broad"})
    entry = sample_entry()
    assert book.size(entry, 100) == 199
    order = book.submit("SPY.US", "buy", 199, OPEN, "entry", entry, 100)
    assert book.size(sample_entry("QQQ.US"), 100) == 199
    fill = OrderEvent("x", order.id, OPEN, "fill", 75, 100)
    assert book.update(fill) and not book.update(fill)
    assert book.positions["SPY.US"].shares == 75
    assert book.positions["SPY.US"].stop == 98
    assert book.update(OrderEvent("reject", order.id, OPEN, "rejected"))
    assert "SPY.US" not in book.working
    assert book.size(entry, 115) == 0
    book.cash = 0
    assert book.size(sample_entry("QQQ.US"), 100) == 0
    tight_config = replace(config, risk=replace(config.risk, max_portfolio_heat=0.001))
    tight_book = Portfolio(tight_config, {})
    assert 0 < tight_book.size(entry, 100) < 50


def test_next_open_gap_partial_target_and_conservative_same_bar_stop():
    cfg = simple_config(allow_overnight=True)
    cfg = replace(cfg, exit=replace(cfg.exit, mode=ExitMode.PARTIAL))
    engine = Engine(cfg, ["SPY.US"])
    symbol = "SPY.US"
    engine.machines[symbol].state = State.ENTRY_READY
    engine.queued[symbol] = (sample_entry(), 0)
    engine._enter(OPEN, [make_bar(0, 100)])
    held = engine.portfolio.positions[symbol]
    size = held.shares
    engine._on_close(make_bar(0, 105, opening=100, high=105, low=99))
    assert held.shares == size - size // 2 and held.trimmed
    assert engine.portfolio.fills[-1]["reason"] == "partial_target"
    engine._on_open(make_bar(1, 95), None, False)
    assert engine.portfolio.trades[-1]["exit_reason"] == "gap_stop"
    assert engine.portfolio.fills[-1]["price"] < 95
    engine.machines[symbol].state = State.ENTRY_READY
    engine.queued[symbol] = (sample_entry(), 0)
    engine._enter(OPEN, [make_bar(0, 100)])
    engine._on_close(make_bar(0, 101, opening=100, high=106, low=97))
    assert engine.audit["stop_target_collision"] == 1
    assert engine.portfolio.trades[-1]["exit_reason"] == "stop"


def test_same_time_ranking_is_order_independent_and_daily_cutoff():
    cfg = simple_config()
    cfg = replace(cfg, risk=replace(cfg.risk, max_open_positions=1))
    entries = {s: replace(sample_entry(s), efficiency=er)
               for s, er in [("SPY.US", 0.1), ("QQQ.US", 0.8)]}
    for symbols in (list(entries), list(reversed(entries))):
        engine = Engine(cfg, symbols)
        for symbol in symbols:
            engine.machines[symbol].state = State.ENTRY_READY
            engine.queued[symbol] = (entries[symbol], 0)
        engine._enter(OPEN, [make_bar(0, 100, symbol=s) for s in symbols])
        assert list(engine.portfolio.positions) == ["QQQ.US"]
        engine._on_open(make_bar(1, 101, symbol="QQQ.US"), OPEN + timedelta(minutes=1), False)
        assert engine.portfolio.trades[-1]["exit_reason"] == "session_exit"


def test_replay_prefix_independent_of_future_mutation_and_symbol_isolation():
    config = simple_config(allow_overnight=True)
    sessions = one_session(25)
    prices = [100, 99, 98, 97, 102, 103, 104, 99, 98, 102, 106, 108] * 2
    bars = {"SPY.US": [make_bar(i, price) for i, price in enumerate(prices)],
            "QQQ.US": [make_bar(i, 100, symbol="QQQ.US") for i in range(len(prices))]}
    cutoff = OPEN + timedelta(minutes=12)
    altered = {**bars, "SPY.US": [
        b if b.start < cutoff else make_bar(i, 200 + i) for i, b in enumerate(bars["SPY.US"])
    ]}
    baseline = Engine(config, bars).replay(bars, sessions)
    updated = Engine(config, altered).replay(altered, sessions)
    assert baseline.signals and baseline.portfolio.trades
    assert all(s.symbol == "SPY.US" for s in baseline.signals)
    assert [s for s in baseline.signals if s.timestamp < cutoff] == [
        s for s in updated.signals if s.timestamp < cutoff
    ]
    assert [f for f in baseline.portfolio.fills if f["timestamp"] < cutoff] == [
        f for f in updated.portfolio.fills if f["timestamp"] < cutoff
    ]
    rerun = Engine(config, bars).replay(bars, sessions)
    assert rerun.portfolio.trades == baseline.portfolio.trades
    assert rerun.equity == baseline.equity


def test_causal_higher_and_stops_only_tighten(monkeypatch):
    config = simple_config(Variant.MULTI_TIMEFRAME, allow_overnight=True)
    engine = Engine(config, ["SPY.US"])
    machine = engine.machines["SPY.US"]
    fixed_indicators(monkeypatch, machine, [60, 45, 55])
    assert machine.on_signal_close(make_bar(0, 105)).entry is None
    assert machine.state == State.WARMING_UP
    machine.on_higher_close(make_bar(0, 100, span=5))
    machine.on_higher_close(make_bar(0, 120, span=5))
    assert machine.higher.previous_close == 100
    assert machine.on_signal_close(make_bar(1, 101)).entry is None

    machine.state = State.ENTRY_READY
    engine.queued["SPY.US"] = (sample_entry(), 0)
    engine._enter(OPEN, [make_bar(0, 100)])
    held = engine.portfolio.positions["SPY.US"]
    for trail in (99, 95):
        monkeypatch.setattr(machine, "on_signal_close", lambda *args, **kw: signals.Decision(trail=trail))
        engine._signal(make_bar(1, 102), False)
        assert held.stop == 99
    engine.portfolio.cash -= 3_000
    engine.portfolio.update_halt()
    assert engine.portfolio.daily_loss_halted


def test_universe_percentiles_and_explicit_membership():
    assert percentiles({"a": 1, "b": 1, "c": 3}) == {"a": .25, "b": .25, "c": 1.0}
    cfg = simple_config()
    cfg = replace(cfg, universe=replace(cfg.universe, dynamic=True))
    day1, day2 = date(2024, 1, 2), date(2024, 1, 3)
    universe = Universe(cfg, ["SPY.US", "QQQ.US"], membership={day2: ["QQQ.US"]})
    universe.begin(day1)
    for symbol in universe.factors:
        universe.factors[symbol] = SimpleNamespace(
            day=day1, strength=0.05, liquidity=100e6, momentum=0.1,
            er=SimpleNamespace(value=0.4), passes=lambda: True,
        )
    universe.begin(day2)
    assert universe.selected == {"QQQ.US"}
    assert not universe.factors["SPY.US"].day == day2


def test_configs_and_chronological_windows():
    for path in (DIRECTORY / "configs").glob("*.yaml"):
        load_config(path)
    cases = variants(load_config(DIRECTORY / "configs/research.yaml"))
    assert len(cases) == 13
    candidates = research.walk_forward_candidates(cases)
    assert candidates["A_atr7_factor2_5"].supertrend.ltf.atr_period == 7
    assert candidates["C_rsi7_recover55"].rsi.recovery_threshold == 55
    assert candidates["F_er_and_flips"].regime.mode == RegimeMode.ER_FLIPS
    for candidate in candidates.values():
        candidate.validate()
    days = [date(2025, 1, 1) + timedelta(days=i) for i in range(100)]
    folds, final = split_windows(days)
    seen = []
    for train, validation, test in folds:
        assert train[-1] < validation[0] <= validation[-1] < test[0] <= test[-1] < final[0]
        seen.extend(test)
    assert sorted(set(seen)) == seen


@pytest.mark.parametrize("variant", [Variant.MULTI_TIMEFRAME, Variant.DUAL_SUPERTREND])
def test_deep_and_dual_require_fast_reversal(monkeypatch, variant):
    base = simple_config(variant)
    base = replace(base, strategy=replace(base.strategy, deep_pullback=variant == Variant.MULTI_TIMEFRAME))
    machine = SignalMachine(base)
    fixed_indicators(monkeypatch, machine, [60, 38, 40, 55])
    machine.higher.direction = Direction.BULLISH
    machine.higher.lower = 95
    monkeypatch.setattr(machine.higher, "update", lambda _: None)
    directions = iter((Direction.BULLISH, Direction.BEARISH, Direction.BEARISH, Direction.BULLISH))

    def update(_):
        previous, machine.local.direction = machine.local.direction, next(directions)
        return previous != machine.local.direction

    monkeypatch.setattr(machine.local, "update", update)
    entries = [machine.on_signal_close(make_bar(i, value)).entry
               for i, value in enumerate((102, 100, 99, 102))]
    assert entries[:3] == [None, None, None]
    assert entries[-1].setup_min_rsi == 38


def test_external_fill_risk_exit_retry_and_corporate_actions():
    cfg = simple_config(allow_overnight=True)
    engine = Engine(cfg, ["SPY.US"])
    signal = sample_entry()
    machine = engine.machines[signal.symbol]
    machine.state = State.ENTRY_READY
    machine.submit_entry()
    buy = engine.portfolio.submit(signal.symbol, "buy", 100, OPEN, "entry", signal, 100)
    engine.on_order_event(OrderEvent("external-fill", buy.id, OPEN, "fill", 100, 110))
    assert engine.liquidate[signal.symbol] == "actual_fill_risk_exceeded"
    book = engine.portfolio
    position = book.positions[signal.symbol]
    action = CorporateAction(signal.symbol, OPEN.date(), split_ratio=2, cash_dividend=1,
                             pay_date=OPEN.date() + timedelta(days=2))
    cash_before = book.cash
    book.corporate_action(action, OPEN)
    assert position.shares == 200 and position.stop == 48
    assert position.distributions == 200
    assert book.cash == cash_before
    book.settle_distributions(OPEN.date() + timedelta(days=2))
    assert book.cash == cash_before + 200 and not book.receivables
    sell = book.submit(signal.symbol, "sell", 200, OPEN, "external_exit")
    machine.submit_exit()
    engine.on_order_event(OrderEvent("sell-rejected", sell.id, OPEN, "rejected"))
    assert machine.state == State.IN_POSITION
    engine._on_open(make_bar(0, 55), None, False)
    assert book.trades[-1]["exit_reason"] == "actual_fill_risk_exceeded"


def test_paper_restarts_and_rejects_changes_to_closed_input(tmp_path):
    cfg = simple_config(allow_overnight=True)
    cfg = replace(cfg, execution=replace(cfg.execution, mode="paper"))
    bars = {"SPY.US": [make_bar(i, price) for i, price in enumerate((100, 97, 96, 103, 105, 106))]}
    path = tmp_path / "paper.sqlite3"
    with locked_account(path) as connection:
        first = synchronize(connection, cfg, bars, one_session(6), {}, ["SPY.US"], None)
        assert first.portfolio.fills
    with locked_account(path) as connection:
        second = synchronize(connection, cfg, bars, one_session(6), {}, ["SPY.US"], None)
        assert second.portfolio.fills == first.portfolio.fills
    with pytest.raises(ValueError, match="changed since"), locked_account(path) as connection:
        revised = {"SPY.US": [make_bar(0, 101), *bars["SPY.US"][1:]]}
        synchronize(connection, cfg, revised, one_session(6), {}, ["SPY.US"], None)
