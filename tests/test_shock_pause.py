"""Automatic pause after a price shock (strategy.shock_pause_pct, bot B from 2026-10-20)."""

import asyncio
import math

import numpy as np
import pytest

from cryptopairs.config import AppConfig, StrategyConfig
from cryptopairs.core.strategy import FLAT, LONG, PairParams
from cryptopairs.runtime.engine import PairSpec, StrategyEngine
from cryptopairs.runtime.execution import PaperExecutionEngine
from cryptopairs.runtime.feed import CandleStore, DataFeed
from cryptopairs.runtime.risk import RiskManager
from cryptopairs.runtime.store import StateStore
from tests.conftest import HOUR, T0, A, B, Clock, FakeExchange, _rows

L = 50


def test_last_shock_window_and_threshold():
    c = CandleStore(capacity=200)
    closes = [10.0] * 40
    closes[10] = 11.6   # +16% at bar 10
    closes[11] = 11.6
    closes[20] = 11.5   # -0.9%: not a shock
    c.add(A, _rows(np.array(closes)))
    shock = T0 + 10 * HOUR
    # Bars 10..33 see it (24 bars from the shock bar); bar 34 does not.
    assert c.last_shock(A, T0 + 10 * HOUR, 24, 0.15) == (shock, pytest.approx(0.16))
    assert c.last_shock(A, T0 + 33 * HOUR, 24, 0.15)[0] == shock
    assert c.last_shock(A, T0 + 34 * HOUR, 24, 0.15) is None
    assert c.last_shock(A, T0 + 9 * HOUR, 24, 0.15) is None  # never looks past end_ts
    assert c.last_shock(A, T0 + 20 * HOUR, 24, 0.17) is None
    assert c.last_shock(B, T0 + 20 * HOUR, 24, 0.15) is None


def test_last_shock_counts_drops_and_returns_the_latest():
    c = CandleStore(capacity=200)
    closes = [10.0] * 30
    closes[5:] = [8.4] * 25          # -16% at bar 5
    closes[12:] = [10.0] * 18        # +19% at bar 12
    c.add(A, _rows(np.array(closes)))
    assert c.last_shock(A, T0 + 20 * HOUR, 24, 0.15) == (T0 + 12 * HOUR, pytest.approx(10 / 8.4 - 1))
    assert c.last_shock(A, T0 + 11 * HOUR, 24, 0.15) == (T0 + 5 * HOUR, pytest.approx(-0.16))


def test_config_rejects_a_bad_threshold():
    with pytest.raises(ValueError):
        StrategyConfig(shock_pause_pct=1.5).validate()
    with pytest.raises(ValueError):
        StrategyConfig(shock_pause_pct=0.15, shock_pause_hours=0).validate()
    StrategyConfig(shock_pause_pct=0.15).validate()


def _setup(tmp_path, shock_at: int | None, pct: float | None = 0.15, store: StateStore | None = None):
    """A pair whose last bar (L - 1) gives a long-spread entry; coin B (and A with it) jumps +20%
    at bar ``shock_at``, which leaves the spread itself unchanged."""
    rng = np.random.default_rng(0)
    steps = rng.normal(0, 0.02, L)
    if shock_at is not None:
        steps[shock_at] = math.log(1.2)
    lb = np.log(5.0) + np.cumsum(steps)
    la = 0.1 + lb + rng.normal(0, 0.01, L)
    la[-1] = 0.1 + lb[-1] - 0.06  # A suddenly cheap vs B -> long spread
    clock = Clock(T0 + L * HOUR + 5000)
    ex = FakeExchange({A: _rows(np.exp(la)), B: _rows(np.exp(lb))})
    feed = DataFeed(ex, [A, B], history_bars=L, clock=clock, sleep=clock.sleep)
    cfg = AppConfig()
    cfg.risk.max_symbol_gross_leverage = 10.0
    cfg.strategy.shock_pause_pct = pct
    spec = PairSpec("AAA_BBB", A, B, PairParams(L, 2.0, 0.0), capital=100.0)
    if store is None:
        store = StateStore(tmp_path / "kalman_b.db")
        store.begin_session("paper", "kalman_b")
    engine = StrategyEngine([spec], cfg, feed, RiskManager(cfg.risk),
                            PaperExecutionEngine(feed, cfg.costs.taker_fee), store)
    feed._ingest({A: {"bid": math.exp(la[-1]) * 0.9999, "ask": math.exp(la[-1]) * 1.0001},
                  B: {"bid": math.exp(lb[-1]) * 0.9999, "ask": math.exp(lb[-1]) * 1.0001}})
    return engine, feed, store


def _run_bar(engine, feed):
    async def go():
        await feed.backfill()
        await engine.on_bar(feed.candles.last_ts(A))
        await engine.wait_background()

    asyncio.run(go())


@pytest.mark.parametrize("shock_at, pct, enters", [
    (None, 0.15, True),       # no shock: the signal is taken
    (L - 24, 0.15, False),    # 23 bars before the last one: still inside the 24 h pause
    (L - 25, 0.15, True),     # 24 bars before: the pause is over
    (L - 5, None, True),      # the switch is off
    (L - 5, 0.25, True),      # +20% is below a 25% threshold
])
def test_entry_blocked_only_inside_the_pause(tmp_path, shock_at, pct, enters):
    engine, feed, store = _setup(tmp_path, shock_at, pct)
    _run_bar(engine, feed)
    pr = engine.pairs[0]
    assert (pr.strat.side == LONG) is enters
    assert (pr.spec.id in store.kv_get("shock_paused", {})) is (not enters)


def test_pause_is_logged_once_shown_with_its_end_and_survives_a_restart(tmp_path):
    engine, feed, store = _setup(tmp_path, L - 5)
    _run_bar(engine, feed)
    assert engine.pairs[0].strat.side == FLAT
    v = store.kv_get("shock_paused")["AAA_BBB"]
    shock = T0 + (L - 5) * HOUR
    assert v["coin"] in ("AAA", "BBB") and v["shock_ts"] == shock and v["move"] > 0.15  # both legs jumped
    assert v["until"] == shock + 25 * HOUR  # the first decision allowed: the close of bar shock + 24 h
    # A restart recomputes the same pause from the candles and does not log it again.
    engine2, feed2, _ = _setup(tmp_path, L - 5, store=store)
    _run_bar(engine2, feed2)
    assert engine2.pairs[0].strat.side == FLAT
    ev = store.query("SELECT payload FROM events WHERE kind = 'shock_pause'")
    assert len(ev) == 1 and '"pairs": ["AAA_BBB"]' in ev[0]["payload"]


def test_switching_it_off_clears_the_dashboard_state(tmp_path):
    engine, feed, store = _setup(tmp_path, L - 5)
    _run_bar(engine, feed)
    assert store.kv_get("shock_paused")
    engine2, feed2, _ = _setup(tmp_path, L - 5, pct=None, store=store)
    _run_bar(engine2, feed2)
    assert store.kv_get("shock_paused") == {}
    assert engine2.pairs[0].strat.side == LONG
