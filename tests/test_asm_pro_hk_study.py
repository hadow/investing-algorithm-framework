"""港股配对研究的覆盖率、时序、费用与账户独立性。"""

from collections import Counter
from importlib import import_module
from types import SimpleNamespace as Row
from unittest.mock import Mock

import pytest

from tests.test_asm_pro_hk import DAY, LOTS, MIN, SESSION, SESSIONS, cli, hk, market, plan
from tests.test_asm_pro_us import PACKAGE


study = import_module(f"{PACKAGE}.hk.study")
cache = import_module(f"{PACKAGE}.hk.study_data")
backtest = import_module(f"{PACKAGE}.hk.backtest")


def test_execution_space_keeps_scores_and_original_target():
    config = hk.load()
    row = dict(close=20, stop_long=19.6, target_long=None, atr_safe=.3,
               score_long=70, score_short=40, rr_score_long=0)
    baseline = study.execution_row(row, config, None)
    atr = study.execution_row(row, config, 3)
    stress = study.execution_row(row, config.model_copy(update={"fee_bps": 25}), 3)
    assert baseline["net_long"]["reason"] == "no_target"
    assert atr["target_long"] == pytest.approx(20.9)
    assert atr["rr_long"] > stress["rr_long"] > 1.3
    assert row["target_long"] is None and "net_long" not in row
    assert atr["rr_score_long"] == baseline["rr_score_long"] == 0


def test_independent_cooldown_capital_and_fees():
    config = hk.load()
    engine = Row(stream=object(), inputs={"700.HK": object()})
    a, b = [study.Trial(case, config, engine, LOTS, [SESSION]) for case in
            (study.Case("base"), study.Case("stress", min_rr=1.1, fee_bps=25.0))]
    a.sim.before(SESSION.open, [])
    a.sim.book.reserve(plan("700.HK"), SESSION.open, a.sim.book.equity)
    assert a.sim.book.frozen > 0 and b.sim.book.frozen == 0
    a.gates["700.HK"].signals.last_signal = 12
    assert b.gates["700.HK"].signals.last_signal is None
    assert b.gates["700.HK"].signals.min_rr == 1.1
    assert b.sim.book.order_fee("buy", 20, 100) > a.sim.book.order_fee("buy", 20, 100)
    assert config.min_rr == 1.3 and config.fee_bps == 18


@pytest.mark.parametrize("touch_stop", [True, False])
def test_trend_arm_stop_priority_and_no_retroactive_breakeven(touch_stop):
    book = backtest.HKLedger(hk.load(), LOTS)
    book.session(SESSION)
    execution = study.TrendExecution(book)
    symbol = "700.HK"
    book.reserve(plan(symbol), SESSION.open, book.equity)
    start = SESSION.open + MIN
    execution.open_minute(start, {symbol: 20})
    p = book.positions[symbol]
    bar = market.Bar(symbol, start, start + MIN, 20, 20.5, 19.6 if touch_stop else 19.9,
                     20.2, 1e7, available_at=start + MIN)
    execution.close_minute(start + MIN, {symbol: bar})
    if touch_stop:
        assert symbol not in book.positions and p.first_at is None
    else:
        assert p.first_at == start + MIN and p.stop == 19.7
        assert p.tp1_sold == p.tp2_sold == 0
        execution.open_minute(start + MIN, {symbol: 20.2})
        assert p.stop == 20 and p.shares == 700


def test_previous_close_only_even_if_future_is_in_cache():
    config = hk.load()
    symbol = "700.HK"
    config = config.model_copy(update={"universe": config.universe.model_copy(update={"symbols": [symbol]})})
    previous = list(SESSIONS.values())[:-1]
    values = [[int(start.timestamp()), 20, 20.4, 19.9, 20, 1e6, 2e7]
              for session in previous for start, _, _ in study.buckets(session, 15)]
    future = [[int(start.timestamp()), 500, 510, 400, 500, 3, 1500]
              for start, _, _ in study.buckets(SESSION, 15)]
    pools = [cache.screen(config, {symbol: 100}, previous, [SESSION], [(symbol, rows)])[DAY]
             for rows in (values, values + future)]
    assert pools[0] == pools[1]
    assert pools[0].symbols == (symbol,) and pools[0].cutoff == previous[-1].close


def test_optional_warmup_never_drops_benchmark_or_execution_data(monkeypatch):
    missing = cache.QuoteError("yfinance_unavailable")
    mock = Mock(side_effect=missing)
    monkeypatch.setattr(cache, "chunk", mock)
    info = dict(unavailable={}, sources=Counter(), missing=Counter(), hashes={})
    for span, symbol, optional in [(1, "700.HK", ["700.HK"]), (15, "2800.HK", ["700.HK"]),
                                    (15, "700.HK", [])]:
        with pytest.raises(cache.QuoteError):
            list(cache.load_rows(object(), [symbol], [SESSION], span, info, optional=optional))
    symbols = ["700.HK"]
    assert list(cache.load_rows(object(), symbols, [SESSION], 15, info, optional=symbols)) == [("700.HK", [])]
    assert info["unavailable"]["700.HK"] == "301607_yfinance_unavailable"
    mock.side_effect = [dict(source="longbridge", rows=[], missing=1), missing]
    with pytest.raises(cache.QuoteError):
        list(cache.load_rows(object(), symbols, list(SESSIONS.values()), 15, info, optional=symbols))


def test_source_binding_and_tamper_detection(monkeypatch):
    part = dict(rows=[[1, 2]], source="longbridge", missing=0)
    monkeypatch.setattr(cache, "chunk", lambda *args: part)
    info = dict(sources=Counter(), missing=Counter(), hashes={})
    list(cache.load_rows(object(), ["700.HK"], [SESSION], 1, info))
    rows = list(cache.load_rows(None, ["700.HK"], [SESSION], 1, info, with_source=True))
    assert rows == [("700.HK", [([1, 2], "longbridge")])]
    part["source"] = "yfinance"
    with pytest.raises(ValueError, match="行情"):
        list(cache.load_rows(None, ["700.HK"], [SESSION], 1, info))


def test_research_pool_is_separate_from_trading_and_does_not_enable_writes(monkeypatch):
    assert hk.load().config_hash().startswith("1a06a278")
    mock = Mock()
    monkeypatch.setattr(cache, "workflow", mock)
    cli.main(["study", "--start", "2026-11-09", "--end", "2026-12-18"])
    args, config = mock.call_args.args
    assert len(config.universe.symbols) == 100 and config.universe.max_symbols == 20
    assert not args.allow_missing_warmup and not hasattr(args, "env")
    with pytest.raises(SystemExit):
        cli.main(["prepare", "--env", "unused", "--allow-missing-warmup"])


def test_window_audit_separates_missing_signal_from_incomplete_daily_history():
    counts = Counter()
    batch = [study.CloseEvent(15, Row(symbol="700.HK"),
                              Row(signal_count=210, higher=object(), higher_count=200, daily_count=19))]
    study.audit_windows(counts, batch, Row(symbols=["700.HK", "5.HK"]))
    assert counts == {"daily_history": 1, "missing_signal": 1}


def test_minute_clock_does_not_replay_lunch_or_truncate_session():
    stream = Mock()
    stream.advance.return_value = []
    accounts = [Mock(), Mock()]
    ends = [t for t, _ in backtest.session_batches(stream, SESSION, {}, accounts)]
    assert len(ends) == 22 and ends[-1] == SESSION.close
    assert SESSION.break_start in ends and SESSION.break_end not in ends
    for sim in accounts:
        assert sim.execution.open_minute.call_count == 330
        assert sim.book.cancel_entries.call_count == 2
        sim.after.assert_called_once_with(SESSION.close)
