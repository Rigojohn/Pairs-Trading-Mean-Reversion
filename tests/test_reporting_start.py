"""Performance start (dashboard): NAV, pair PnL and trades reported from a fixed date (no switch).

Only the dashboard re-bases; the bot's database is read as it is."""

import json
import math

import pandas as pd
import pytest

from cryptopairs.runtime.store import StateStore
from cryptopairs.ui import data as D
from cryptopairs.ui import fund as F

H = D.HOUR
A = D.reporting_start_ms("2026-10-10")  # Athens midnight
NOW = A + 41 * H


def test_the_start_is_athens_midnight_and_needs_data_on_both_sides():
    assert A == pd.Timestamp("2026-10-09 21:00", tz="UTC").value // 10**6  # UTC+3 in October
    assert D.reporting_start_ms("") is None
    assert D.anchor_available({"first_start": A - H, "last_ts": A + H}, A)
    assert not D.anchor_available({"first_start": A + H, "last_ts": A + 2 * H}, A)  # started after it
    assert not D.anchor_available({"first_start": A - 2 * H, "last_ts": A - H}, A)  # stopped before it
    assert not D.anchor_available({"first_start": A - H, "last_ts": A + H}, None)


def _db(tmp_path):
    """Two pairs of 100 USDT. P1: a trade closed before the start (+5), one open across it and closed after
    (+5 in all, equity 108 at the start, 110 at the exit) and one after it (-1). P2: a position open across
    the start (equity 100 -> 97 at the start -> 99 now). NAV 205 at the start, 208 now."""
    path = tmp_path / "kalman_b.db"
    StateStore(path).close()
    import sqlite3

    con = sqlite3.connect(path)
    x = con.execute
    x("INSERT INTO sessions VALUES ('s1', 'paper', 'kalman_b', ?, NULL, '{}')", (A - 48 * H,))
    p1_book = {"cash": 109.0, "qty_a": 0.0, "qty_b": 0.0, "entry_px_a": 0.0, "entry_px_b": 0.0,
               "fees_paid": 0.7, "funding_paid": 0.3}
    p2_book = {"cash": 99.85, "qty_a": 10.0, "qty_b": -10.0, "entry_px_a": 1.0, "entry_px_b": 1.0,
               "fees_paid": 0.1, "funding_paid": 0.05}
    p2_strat = {"side": 1, "entry_ts": A - 5 * H, "entry_equity": 99.9, "alpha": 0.0, "beta": 1.0, "sigma": 0.01}
    for pid, strat, book, tid in (("P1", {"side": 0}, p1_book, None), ("P2", p2_strat, p2_book, 4)):
        x("INSERT INTO pair_state VALUES (?, ?, ?, 720, 2.0, 0.0, 100.0, NULL, ?, ?, ?, 0)",
          (pid, f"{pid}A/USDT:USDT", f"{pid}B/USDT:USDT", json.dumps(strat), json.dumps(book), tid))
    cols = "id, pair_id, side, entry_ts, exit_ts, reason, equity_before, equity_after, pnl, fees, funding, entry_reason"
    for t in ((1, "P1", 1, A - 40 * H, A - 30 * H, "signal", 100.0, 105.0, 5.0, 0.2, 0.1, "signal"),
              (2, "P1", -1, A - 10 * H, A + 10 * H, "signal", 105.0, 110.0, 5.0, 0.3, 0.2, "signal"),
              (3, "P1", 1, A + 20 * H, A + 30 * H, "stop_loss", 110.0, 109.0, -1.0, 0.2, 0.0, "signal"),
              (4, "P2", 1, A - 5 * H, None, None, 100.0, None, None, 0.1, 0.05, "signal")):
        x(f"INSERT INTO trades ({cols}) VALUES ({', '.join('?' * 12)})", t)
    for oid, pid, fee, ts in ((1, "P1", 0.1, A - 39 * H), (2, "P1", 0.1, A - 29 * H), (3, "P1", 0.15, A - 9 * H),
                              (4, "P1", 0.15, A + 11 * H), (5, "P1", 0.2, A + 21 * H), (6, "P2", 0.1, A - 4 * H)):
        x("INSERT INTO orders (id, client_id, session_id, pair_id, kind, symbol_a, symbol_b, qty_a, qty_b, status, "
          "created_at, updated_at) VALUES (?, ?, 's1', ?, 'open', 'a', 'b', 1, 1, 'filled', ?, ?)",
          (oid, f"c{oid}", pid, ts, ts))
        x("INSERT INTO fills (order_id, symbol, qty, price, fee, ts) VALUES (?, 'a', 1, 1, ?, ?)", (oid, fee, ts))
    for k in range(-48, 40):  # bar closes: 200 .. 205 at the start .. 208
        close = A + (k + 1) * H
        nav = 205.0 if close == A else (203.0 if close < A else 208.0)
        x("INSERT INTO equity VALUES (?, 's1', ?, 1, 0)", (A + k * H, nav))
    for bar, e1, e2 in ((A - 2 * H, 107.0, 98.0), (A - H, 108.0, 97.0), (A + 39 * H, 109.0, 99.0)):
        x("INSERT INTO pair_marks (bar_ts, pair_id, side, equity) VALUES (?, 'P1', 0, ?)", (bar, e1))
        x("INSERT INTO pair_marks (bar_ts, pair_id, side, equity) VALUES (?, 'P2', 1, ?)", (bar, e2))
    x("INSERT INTO equity_live VALUES (?, 's1', 203.0, 1)", (A - 2 * H,))
    x("INSERT INTO equity_live VALUES (?, 's1', 208.0, 1)", (NOW,))
    x("INSERT INTO pair_live (ts, pair_id, side, equity, unrealized) VALUES (?, 'P1', 0, 109.0, 0.0)", (NOW,))
    x("INSERT INTO pair_live (ts, pair_id, side, equity, unrealized) VALUES (?, 'P2', 1, 99.0, -0.85)", (NOW,))
    con.commit()
    con.close()
    return str(path)


def _rows(d):
    return D._pair_rows(d, {}).set_index("pair")


def test_nav_starts_at_the_capital_and_pnl_counts_from_the_start(tmp_path):
    db = _db(tmp_path)
    d = D.load_core(db, 1.0, 0, A)
    assert d["anchor"]["offset"] == pytest.approx(5.0)  # NAV 205 at the start - capital 200
    assert d["equity"]["bar_ts"].min() + H == A and d["equity"]["equity"].iloc[0] == pytest.approx(200.0)
    curve = D.equity_series(d)
    assert curve.iloc[-1] == pytest.approx(203.0)  # 208 - 5: the PnL since the start is +3
    assert list(d["equity_live"]["ts"]) == [NOW]
    rows = _rows(d)
    assert rows.loc["P1", "PnL"] == pytest.approx(1.0)  # +2 of the carried trade, -1 after
    assert rows.loc["P2", "PnL"] == pytest.approx(2.0)  # 97 -> 99
    assert rows["PnL"].sum() == pytest.approx(curve.iloc[-1] - 200.0)
    # the bot's own numbers stay as they are: they drive the stops and the order sizes
    assert rows.loc["P2", "equity"] == 99.0 and rows.loc["P2", "unrealized"] == pytest.approx(-0.85)
    rets = F.period_returns(curve, 200.0, D.to_time(NOW), "Since 10/10").set_index("period")
    assert rets.loc["Since 10/10", "PnL"] == pytest.approx(3.0) and rets.loc["Since 10/10", "return %"] == pytest.approx(1.5)
    nav = D.load_nav(db, 1.0, A)
    assert nav["hourly"]["equity"].iloc[0] == pytest.approx(200.0) and nav["live"]["equity"].iloc[-1] == pytest.approx(203.0)
    assert (d["marks"]["bar_ts"] + H >= A).all()
    assert d["marks"].set_index(["pair_id", "bar_ts"]).loc[("P2", A - H), "equity"] == pytest.approx(100.0)


def test_trades_before_the_start_are_left_out_and_a_carried_one_counts_its_part_after_it(tmp_path):
    d = D.load_core(_db(tmp_path), 1.0, 0, A)
    t = d["trades"].set_index("id")
    assert list(t.index) == [2, 3, 4]  # trade 1 closed before the start
    assert list(t["carried"]) == [True, False, True]
    assert t.loc[2, "pnl"] == pytest.approx(2.0)  # 110 at the exit - 108 at the start
    assert t.loc[2, "equity_before"] == 108.0  # the base of its PnL %
    assert t.loc[2, "fees"] == pytest.approx(0.15)  # the exit fill; the entry fill was before the start
    assert t.loc[2, "funding"] == pytest.approx(0.2 * 11 / 20)  # split by time: 9 h before, 11 h after
    assert t.loc[3, "pnl"] == -1.0 and t.loc[3, "fees"] == 0.2  # after the start: as it is
    ts = F.trade_stats(d["trades"])
    assert ts["n"] == 2 and ts["wins"] == 1
    rows = _rows(d)
    assert rows.loc["P1", "realized"] == pytest.approx(1.0) and rows.loc["P1", "trades"] == 2
    assert rows.loc["P1", "fees"] == pytest.approx(0.35)  # 0.15 + 0.2
    assert rows.loc["P1", "funding"] == pytest.approx(0.2 * 11 / 20)
    # attribution adds up to the PnL since the start, also for the position open across it
    att = F.attribution(D._pair_rows(d, {})).set_index("pair")
    assert att["total"].sum() == pytest.approx(3.0)
    p2 = att.loc["P2"]
    assert p2["spread closed"] == pytest.approx(0.0, abs=1e-9)
    assert p2["spread open"] + p2["fees"] + p2["funding"] == pytest.approx(2.0)
    j = D.journal(d, D._pair_rows(d, {})).set_index("id")
    assert j.loc[2, "note"] == "PnL since inception" and j.loc[3, "note"] == ""
    assert j.loc[4, "PnL"] == pytest.approx(rows.loc["P2", "unrealized since"])
    assert j.loc[4, "status"] == "open"


def test_full_history_is_unchanged(tmp_path):
    d = D.load_core(_db(tmp_path), 1.0, 0, 0)
    assert d["anchor"] is None and len(d["trades"]) == 4
    assert D.equity_series(d).iloc[-1] == 208.0
    rows = _rows(d)
    assert rows.loc["P1", "PnL"] == pytest.approx(9.0) and rows.loc["P1", "fees"] == pytest.approx(0.7)
    assert rows.loc["P2", "unrealized since"] == rows.loc["P2", "unrealized"]
    assert "note" not in D.journal(d, D._pair_rows(d, {})).columns
    assert not math.isnan(D.load_nav(str(tmp_path / "kalman_b.db"), 1.0)["hourly"]["equity"].iloc[0])


@pytest.mark.parametrize("page", ["overview", "journal", "pair", "executions"])
def test_the_pages_report_from_the_start_with_no_switch(tmp_path, monkeypatch, page):
    pytest.importorskip("streamlit")
    from tests.test_dashboard_controls import _app

    _db(tmp_path)
    at = _app(tmp_path, monkeypatch).run()
    if page != "overview":
        at.switch_page(f"ui/views/{page}.py").run()
    assert not at.exception, at.exception
    assert not [w for w in at.sidebar.button_group if w.label == "Performance from"]
    shown = " ".join(str(getattr(w, "value", "")) + str(getattr(w, "label", "")) for w in
                     list(at.caption) + list(at.sidebar.caption) + list(at.metric) + list(at.markdown))
    assert "10/10" not in shown, "the pages name the start 'inception', never its date"
    if page == "overview":
        m = {x.label: x.value for x in at.metric}
        assert m["NAV"] == "203.00" and "Since inception" in m and "Sharpe since inception" in m, m
    if page == "journal":
        assert set(at.dataframe[0].value["id"]) == {2, 3, 4}
