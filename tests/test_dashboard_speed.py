"""The dashboard's faster reads (2026-12-01) give the same tables as the full reads they replaced."""

import sqlite3

import numpy as np
import pandas as pd

from cryptopairs.runtime.store import LIVE_COLUMNS, StateStore
from cryptopairs.ui import data as D

MIN = 60_000


def _db(tmp_path):
    path = tmp_path / "paper.db"
    StateStore(path).close()  # the bot's schema
    return path


def _live_row(ts, pair_id, equity):
    row = dict.fromkeys(LIVE_COLUMNS, 0.0)
    row.update(ts=ts, pair_id=pair_id, side=0, equity=equity)
    return tuple(row[c] for c in LIVE_COLUMNS)


def _full_latest(path):
    return D.query(str(path), "SELECT p.* FROM pair_live p JOIN (SELECT pair_id, MAX(ts) AS ts FROM pair_live "
                              "GROUP BY pair_id) m ON p.pair_id = m.pair_id AND p.ts = m.ts ORDER BY p.pair_id")


def test_latest_live_equals_the_full_group_by_also_for_a_pair_not_written_lately(tmp_path):
    path = _db(tmp_path)
    now = 1_800_000_000_000
    rows = [_live_row(now - k * 5_000, p, 100.0 + k) for k in range(30) for p in ("AAA_BBB", "CCC_DDD")]
    rows.append(_live_row(now - 3 * 60 * MIN, "EEE_FFF", 42.0))  # last written three hours ago
    with sqlite3.connect(path) as con:
        con.executemany(f"INSERT INTO pair_live VALUES ({','.join('?' * len(LIVE_COLUMNS))})", rows)
    got = D.latest_live(str(path), ["AAA_BBB", "CCC_DDD", "EEE_FFF", "GGG_HHH"])  # GGG_HHH: never written
    pd.testing.assert_frame_equal(got.reset_index(drop=True), _full_latest(path), check_dtype=False)
    assert got.set_index("pair_id").loc["EEE_FFF", "equity"] == 42.0


def test_latest_live_of_an_empty_table(tmp_path):
    assert D.latest_live(str(_db(tmp_path)), ["AAA_BBB"]).empty


def test_thinned_keeps_one_row_per_minute_before_the_last_two_hours(tmp_path, monkeypatch):
    path = _db(tmp_path)
    now = 1_800_000_000_000 // MIN * MIN + 30_000
    monkeypatch.setattr(D, "now_ms", lambda: now)
    ts = np.arange(now - 5 * 60 * MIN, now, 5_000)
    with sqlite3.connect(path) as con:
        con.executemany("INSERT INTO equity_live VALUES (?,?,?,?)", [(int(t), "s", float(i), 0) for i, t in enumerate(ts)])
    got = D.thinned(str(path), "equity_live", "1=1", (), 0)
    cut = (now - D.RAW_RECENT) // MIN * MIN
    old, new = got[got["ts"] < cut], got[got["ts"] >= cut]
    assert old["ts"].tolist() == sorted(pd.Series(ts[ts < cut]).groupby(ts[ts < cut] // MIN).max())  # last of each minute
    assert (old["ts"] % MIN == MIN - 5_000).all()
    assert new["ts"].tolist() == [int(t) for t in ts if t >= cut]  # full detail after
    # a write adds a row: the part after the cut sees it, the minute-thinned part is reused
    with sqlite3.connect(path) as con:
        con.execute("INSERT INTO equity_live VALUES (?,?,?,?)", (now + 1, "s", -1.0, 0))
    again = D.thinned(str(path), "equity_live", "1=1", (), 0)
    assert again["ts"].iloc[-1] == now + 1 and len(again) == len(got) + 1


def test_capital_added_later_is_the_suffix_sum_of_the_steps():
    rng = np.random.default_rng(0)
    steps = pd.DataFrame({"ts": [5_000, 1_000, 9_000, 1_000], "capital": [700.0, 100.0, 7_400.0, 50.0]})
    ts = np.sort(rng.integers(0, 12_000, 500))
    frame = pd.DataFrame({"equity": rng.normal(1_000, 10, 500)})
    got = D.with_capital(frame, ts, steps)["equity"].to_numpy()
    later = (steps["ts"].to_numpy()[None, :] > ts[:, None]) @ steps["capital"].to_numpy()  # the old matrix form
    np.testing.assert_allclose(got, frame["equity"].to_numpy() + later)


def test_a_large_correlation_matrix_has_no_number_in_each_cell():
    from cryptopairs.ui import charts as C

    def corr(n):
        ids = [f"P{i}USDT_Q{i}USDT" for i in range(n)]
        return pd.DataFrame(np.eye(n), index=ids, columns=ids)

    assert C.corr_heatmap(corr(5)).data[0].texttemplate == "%{text}"  # few pairs: numbers in the cells
    big = C.corr_heatmap(corr(C.CORR_TEXT_MAX + 1)).data[0]  # 80 x 80 froze the browser for ~4 s
    assert big.texttemplate is None and big.text is None and "%{z:.2f}" in big.hovertemplate


def test_a_stopped_bots_database_reads_from_a_read_only_directory(tmp_path):
    """The visitors' view mounts the state read-only: with the bot stopped (no -wal/-shm), SQLite cannot create
    its shared-memory file there, and a plain read-only open fails."""
    import os

    import pytest

    if os.geteuid() == 0:
        pytest.skip("root ignores directory permissions")
    path = _db(tmp_path)
    con = sqlite3.connect(path)
    assert con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    con.close()  # the last connection closes: the WAL is checkpointed and its files removed, as when the bot stops
    for extra in ("-wal", "-shm"):
        assert not (tmp_path / f"paper.db{extra}").exists()
    os.chmod(tmp_path, 0o555)
    try:
        with pytest.raises(sqlite3.OperationalError):
            sqlite3.connect(f"file:{path}?mode=ro", uri=True).execute("SELECT 1 FROM sqlite_master").fetchall()
        assert len(D.query(str(path), "SELECT * FROM pair_state LIMIT 0").columns) > 0
        assert D._scalar(str(path), "SELECT COUNT(*) FROM pair_live") == 0
    finally:
        os.chmod(tmp_path, 0o755)
