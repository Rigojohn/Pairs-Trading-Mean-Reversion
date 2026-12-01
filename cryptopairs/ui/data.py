"""Read-only access to the bot's state database and the derived tables the pages show.

Everything here reads; nothing writes. Buttons queue commands through
runtime.store.submit_command and the bot executes them (runtime/commands.py).
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import streamlit as st

HOUR = 3_600_000
SIDE = {1: "LONG", -1: "SHORT", 0: "-"}
RAW_RECENT = 2 * HOUR  # live snapshots newer than this are kept at full resolution ...
THIN_BUCKET = 60_000  # ... older ones are thinned to the last one per minute (light charts)
HOURS_PER_YEAR = 24 * 365
# The dashboard shows wall-clock time in this zone (DST included); the bot and its database use UTC.
TZ_NAME = os.environ.get("CRYPTOPAIRS_TZ", "Europe/Athens")
TZ = ZoneInfo(TZ_NAME)
TZ_LABEL = "Athens" if TZ_NAME == "Europe/Athens" else TZ_NAME.split("/")[-1].replace("_", " ")
# Performance start (local midnight of this date). The pages report NAV, returns, risk ratios and trades from
# here, with the NAV re-based to the starting capital; there is no switch (user, 2026-12-01). Only the
# dashboard reads it: the bot, its risk rules and its database are untouched. User, 2026-11-17: the strategy's
# latest changes had settled by then. CRYPTOPAIRS_REPORTING_START changes it ("" = always the full history).
REPORTING_START = os.environ.get("CRYPTOPAIRS_REPORTING_START", "2026-10-10")


def reporting_start_ms(date: str | None = None) -> int | None:
    """Epoch ms of the performance start (local midnight), None when there is none."""
    date = REPORTING_START if date is None else date
    if not date:
        return None
    t = pd.Timestamp(date)
    return int((t.tz_localize(TZ) if t.tzinfo is None else t).value // 1_000_000)


def anchor_available(brief: dict, anchor_ms: int | None) -> bool:
    """A performance start only means something for a bot that ran before it and still has data after it."""
    first, last = brief.get("first_start"), brief.get("last_ts")
    return bool(anchor_ms) and first is not None and last is not None and first < anchor_ms < last


def event_ms(ts) -> int:
    """When a trade event really happened. Decisions at an hourly close are stamped with the
    open time of that bar (exactly on the hour); stops between bars and manual orders carry
    their real time."""
    ts = int(ts)
    return ts + HOUR if ts % HOUR == 0 else ts


def now_ms() -> int:
    return int(time.time() * 1000)


def to_time(ms):
    """Epoch milliseconds -> naive wall-clock time in the dashboard's zone (a Series stays a Series)."""
    if isinstance(ms, pd.Series):
        return pd.to_datetime(ms, unit="ms", utc=True).dt.tz_convert(TZ).dt.tz_localize(None)
    if np.ndim(ms) == 0:
        if ms is None or (isinstance(ms, float) and math.isnan(ms)):
            return pd.NaT
        return pd.Timestamp(int(ms), unit="ms", tz="UTC").tz_convert(TZ).tz_localize(None)
    return pd.Series(pd.to_datetime(np.asarray(ms), unit="ms", utc=True).tz_convert(TZ).tz_localize(None))


def local_now() -> pd.Timestamp:
    return pd.Timestamp.now(tz=TZ).tz_localize(None)


def day_start_ms(ms: int | None = None) -> int:
    """Epoch ms of the local midnight that starts the day containing ``ms`` (default: now)."""
    t = pd.Timestamp(now_ms() if ms is None else int(ms), unit="ms", tz="UTC").tz_convert(TZ).normalize()
    return int(t.value // 1_000_000)


def clock(ms, fmt: str = "%H:%M") -> str:
    """Epoch ms as local wall-clock text, '—' when missing."""
    t = to_time(ms) if ms is not None else pd.NaT
    return "—" if pd.isna(t) else t.strftime(fmt)


def version(path: Path) -> float:
    """Changes whenever the bot writes (cache key)."""
    return max((p.stat().st_mtime for p in (path, Path(str(path) + "-wal")) if p.exists()), default=0.0)


def connect(db_path: str) -> sqlite3.Connection:
    """A read-only connection to the bot's database.

    The visitors' read-only view mounts the database directory read-only. While the bot runs, its
    -wal/-shm files are there and SQLite reads them as usual. With the bot stopped and its WAL checkpointed,
    they are gone and SQLite cannot create them on a read-only mount, so the file would not open; nobody is
    writing it then, so it is read as immutable."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    try:
        con.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
        return con
    except sqlite3.OperationalError:
        con.close()
        if Path(str(db_path) + "-wal").exists() or not Path(db_path).exists():
            raise
        return sqlite3.connect(f"file:{db_path}?mode=ro&immutable=1", uri=True, timeout=5)


def query(db_path: str, sql: str, params: tuple = ()) -> pd.DataFrame:
    try:
        con = connect(db_path)
    except sqlite3.Error:  # no database (yet)
        return pd.DataFrame()
    try:
        return pd.read_sql_query(sql, con, params=params)
    except Exception:  # an older database may not have every table yet
        return pd.DataFrame()
    finally:
        con.close()


def _scalar(db_path: str, sql: str, params: tuple = ()):
    """One value (None when the table is missing or empty): cheap fingerprints of the history tables."""
    try:
        con = connect(db_path)
    except sqlite3.Error:
        return None
    try:
        row = con.execute(sql, params).fetchone()
        return row[0] if row else None
    except sqlite3.Error:
        return None
    finally:
        con.close()


def thinned(db_path: str, table: str, where: str, params: tuple, since_ms: int) -> pd.DataFrame:
    """Rows of a live-snapshot table since ``since_ms``: full detail for the last two hours,
    one row per minute before that (the last of each minute).

    The bot writes every ~5 s, but the thinned part older than two hours only changes once a minute,
    when its boundary moves on: it is cached per minute (up to 0.5 s of reading on the server for a
    long history), and only the last two hours are read again on each write."""
    recent = (now_ms() - RAW_RECENT) // THIN_BUCKET * THIN_BUCKET
    # The bot's pruning keeps the last row of each minute (store.prune_live), which is what this part
    # holds anyway; only rows deleted at the front (the first ts) change it within the same minute.
    first = _scalar(db_path, f"SELECT MIN(ts) FROM {table}")
    old = _thinned_old(db_path, table, where, params, since_ms, recent, first)
    new = query(db_path, f"SELECT * FROM {table} WHERE {where} AND ts >= ? ORDER BY ts", (*params, max(since_ms, recent)))
    if old.empty:
        return new
    return pd.concat([old, new], ignore_index=True).sort_values("ts", ignore_index=True)


@st.cache_data(show_spinner=False, max_entries=8)
def _thinned_old(db_path: str, table: str, where: str, params: tuple, since_ms: int, until_ms: int,
                 first_ts) -> pd.DataFrame:
    old = query(db_path, f"SELECT *, MAX(ts) AS _last FROM {table} WHERE {where} AND ts >= ? AND ts < ? "
                         f"GROUP BY ts / {THIN_BUCKET}", (*params, since_ms, until_ms))
    return old.drop(columns="_last") if not old.empty else old


@st.cache_data(show_spinner=False, max_entries=8)
def _marks(db_path: str, since_ms: int, stamp) -> dict[str, pd.DataFrame]:
    """The per-pair bar-close marks since ``since_ms`` and each pair's last one. The bot adds them once an
    hour (store.record_marks), so they are read again only when ``stamp`` (the table's last rowid) moves,
    not on every write: ~0.4 s for 100k+ rows on each one before."""
    return {
        "marks": query(db_path, "SELECT * FROM pair_marks WHERE bar_ts >= ? ORDER BY bar_ts", (since_ms,)),
        "last_marks": query(db_path, "SELECT p.* FROM pair_marks p JOIN (SELECT pair_id, MAX(bar_ts) AS ts "
                                     "FROM pair_marks GROUP BY pair_id) m ON p.pair_id = m.pair_id AND p.bar_ts = m.ts"),
    }


LIVE_RECENT = 60_000  # the latest live snapshot of every pair is normally in the last write (~5 s ago)


def latest_live(db_path: str, pair_ids) -> pd.DataFrame:
    """Each pair's latest live snapshot (pair_live). The bot writes all its pairs together every ~5 s and
    keeps a day of them (~1.7M rows for 93 pairs): a GROUP BY over the whole table took ~0.2-0.4 s on each
    write. Only the last minute is read; a pair missing there (not written lately) is looked up on
    its own through the primary key, so the result is the same as over the whole table."""
    top = _scalar(db_path, "SELECT MAX(ts) FROM pair_live")
    if top is None:
        return query(db_path, "SELECT * FROM pair_live LIMIT 0")
    # Plain rows by the ts index, grouped here: with a GROUP BY in SQL, SQLite walks the whole primary key.
    live = query(db_path, "SELECT * FROM pair_live WHERE ts >= ? ORDER BY ts", (int(top) - LIVE_RECENT,))
    live = live.drop_duplicates("pair_id", keep="last") if not live.empty else live
    have = set() if live.empty else set(live["pair_id"])
    missing = [p for p in pair_ids if p not in have]
    if missing:
        older = [query(db_path, "SELECT * FROM pair_live WHERE pair_id = ? ORDER BY ts DESC LIMIT 1", (p,))
                 for p in missing]
        older = [o for o in older if not o.empty]
        if older:
            live = pd.concat([live, *older], ignore_index=True) if not live.empty else pd.concat(older, ignore_index=True)
    return live.sort_values("pair_id", ignore_index=True) if not live.empty else live


# ------------------------------------------------------------------ loading
@st.cache_data(ttl=5, show_spinner=False, max_entries=8)
def load_core(db_path: str, version: float, since_ms: int, anchor_ms: int = 0) -> dict[str, pd.DataFrame]:
    """The bot's tables for the pages. ``since_ms``: the history window of the charts. ``anchor_ms``: the
    performance start (0 = the full history): NAV, pair PnL and trades are reported from it (see ``rebase``)."""
    q = lambda sql, p=(): query(db_path, sql, p)  # noqa: E731
    since = max(int(since_ms), int(anchor_ms))
    pairs = q("SELECT * FROM pair_state ORDER BY pair_id")
    sessions = q("SELECT * FROM sessions ORDER BY started_at")
    steps = capital_added(q("SELECT ts, session_id, payload FROM events WHERE kind='session_start' ORDER BY ts"),
                          pairs[["pair_id", "capital"]] if len(pairs) else pd.DataFrame(), sessions)
    equity = q("SELECT * FROM equity WHERE bar_ts >= ? ORDER BY bar_ts", (since - HOUR,))
    live = thinned(db_path, "equity_live", "1=1", (), since)
    day0 = q("SELECT ts, session_id, equity FROM equity_live WHERE ts >= ? ORDER BY ts LIMIT 1", (day_start_ms(),))
    marks_stamp = _scalar(db_path, "SELECT MAX(rowid) FROM pair_marks")
    marks = _marks(db_path, since - HOUR, marks_stamp)
    d = {
        "sessions": sessions,
        "pairs": pairs,
        # NAV curves count capital added later from the start (with_capital): a deposit is not a gain.
        "equity": with_capital(equity, equity["bar_ts"] + HOUR if len(equity) else [], steps, sessions),
        "equity_live": with_capital(live, live["ts"] if len(live) else [], steps, sessions),
        "day_start": with_capital(day0, day0["ts"] if len(day0) else [], steps, sessions),
        "capital_added": steps,
        "marks": marks["marks"],
        "last_marks": marks["last_marks"],
        "live": latest_live(db_path, list(pairs["pair_id"]) if len(pairs) else []),
        "trades": q("SELECT * FROM trades ORDER BY id"),
        "events": q("SELECT * FROM events ORDER BY id DESC LIMIT 500"),
        "kv": q("SELECT * FROM kv"),
        "commands": q("SELECT * FROM commands ORDER BY id DESC LIMIT 200"),
        "heartbeat": q("SELECT MAX(ts) AS ts FROM equity_live"),
        "anchor": None,
        "_key": (db_path, version, since_ms, anchor_ms),  # lets pair_rows reuse its result for the same data
        "_marks_key": (db_path, since - HOUR, anchor_ms, marks_stamp),  # the marks change once an hour
    }
    if anchor_ms:
        d = rebase(d, anchor_info(db_path, int(anchor_ms), pairs, steps, sessions))
    return d


@st.cache_data(ttl=5, show_spinner=False, max_entries=4)
def load_nav(db_path: str, version: float, anchor_ms: int = 0) -> dict[str, pd.DataFrame]:
    """The whole NAV history for the performance chart: bar-close NAV and the live marks
    (the last two hours in full, one per minute before that), with capital added later
    counted from the start (``capital_added``). With ``anchor_ms``, from there on and re-based
    so that it starts at the capital (see ``rebase``)."""
    live = thinned(db_path, "equity_live", "1=1", (), int(anchor_ms))
    sessions = query(db_path, "SELECT id, started_at FROM sessions")
    caps = query(db_path, "SELECT pair_id, capital FROM pair_state")
    steps = capital_added(query(db_path, "SELECT ts, session_id, payload FROM events WHERE kind='session_start' "
                                         "ORDER BY ts"), caps, sessions)
    hourly = query(db_path, "SELECT bar_ts, session_id, equity FROM equity WHERE bar_ts >= ? ORDER BY bar_ts",
                   (int(anchor_ms) - HOUR,))
    hourly = with_capital(hourly, hourly["bar_ts"] + HOUR if len(hourly) else [], steps, sessions)
    live = with_capital(live, live["ts"] if len(live) else [], steps, sessions)
    if anchor_ms:
        off = nav_offset(db_path, int(anchor_ms), float(caps["capital"].sum()) if len(caps) else 0.0, steps, sessions)
        hourly = hourly.assign(equity=hourly["equity"] - off) if len(hourly) else hourly
        live = live.assign(equity=live["equity"] - off) if not live.empty else live
    return {"hourly": hourly[["bar_ts", "equity"]] if len(hourly) else pd.DataFrame(columns=["bar_ts", "equity"]),
            "live": live[["ts", "equity"]] if not live.empty else pd.DataFrame(columns=["ts", "equity"])}


# ------------------------------------------------------ performance start
def nav_offset(db_path: str, anchor_ms: int, capital: float, steps: pd.DataFrame, sessions: pd.DataFrame) -> float:
    """The NAV at the performance start minus the capital: what the curves subtract so that they start at
    the capital. The NAV there is the last bar close at or before it (0 when the bot had none)."""
    row = query(db_path, "SELECT bar_ts, session_id, equity FROM equity WHERE bar_ts + ? <= ? "
                         "ORDER BY bar_ts DESC LIMIT 1", (HOUR, anchor_ms))
    if row.empty:
        return 0.0
    row = with_capital(row, row["bar_ts"] + HOUR, steps, sessions)
    return float(row["equity"].iloc[0]) - capital


def anchor_info(db_path: str, anchor_ms: int, pairs: pd.DataFrame, steps: pd.DataFrame,
                sessions: pd.DataFrame) -> dict:
    """What re-basing at the performance start needs, all read from the bot's own records at that time:
    the portfolio's offset, each pair's equity at its last bar close before it, and the fees each pair
    had paid by then (from the fills)."""
    caps = dict(zip(pairs["pair_id"], pairs["capital"].astype(float))) if len(pairs) else {}
    marks = query(db_path, "SELECT m.pair_id, m.equity FROM pair_marks m JOIN (SELECT pair_id, MAX(bar_ts) AS ts "
                           "FROM pair_marks WHERE bar_ts + ? <= ? GROUP BY pair_id) x "
                           "ON m.pair_id = x.pair_id AND m.bar_ts = x.ts", (HOUR, anchor_ms))
    fees = query(db_path, "SELECT o.pair_id, SUM(f.fee) AS fee FROM fills f JOIN orders o ON o.id = f.order_id "
                          "WHERE f.ts < ? GROUP BY o.pair_id", (anchor_ms,))
    eq0 = dict(zip(marks["pair_id"], marks["equity"].astype(float))) if len(marks) else {}
    return {"ms": anchor_ms, "offset": nav_offset(db_path, anchor_ms, sum(caps.values()), steps, sessions),
            "equity0": eq0, "shift": {p: e - caps[p] for p, e in eq0.items() if p in caps},
            "fees0": dict(zip(fees["pair_id"], fees["fee"].astype(float))) if len(fees) else {}}


def rebase(d: dict, a: dict) -> dict:
    """The tables of ``load_core`` reported from the performance start ``a["ms"]`` (``anchor_info``).

    NAV (hourly, live, today's first mark) drops what came before and is shifted so that it starts at the
    capital; each pair's hourly marks are shifted by that pair's PnL before the start. Trades closed before
    it are left out. A trade open across it ("carried") keeps only what it made after it: its equity at the
    last bar close before the start is its new base (mark-to-market), its fees are those of the fills from
    then on, and its funding is split in proportion to the time (funding has no time stamp in the database).
    ``a["funding0"]`` gets each pair's funding before the start. The bot's own numbers (pair equity, entry
    equity, stops, the kill switch's peak) are not changed: ``pair_rows`` and the pages apply the shift."""
    A, off = int(a["ms"]), float(a["offset"])
    d = dict(d)
    eq = d["equity"]
    if len(eq):
        eq = eq[eq["bar_ts"] + HOUR >= A]
        d["equity"] = eq.assign(equity=eq["equity"] - off)
    for k in ("equity_live", "day_start"):
        f = d[k]
        if f is not None and not f.empty:
            f = f[f["ts"] >= A]
            d[k] = f.assign(equity=f["equity"] - off)
    m = d["marks"]
    if len(m):
        m = m[m["bar_ts"] + HOUR >= A]
        d["marks"] = m.assign(equity=m["equity"] - m["pair_id"].map(a["shift"]).fillna(0.0))
    d["trades"], a["funding0"] = carried_trades(d["trades"], A, a["equity0"], a["fees0"])
    d["anchor"] = a
    return d


def carried_trades(trades: pd.DataFrame, anchor_ms: int, equity0: dict, fees0: dict,
                   now: int | None = None) -> tuple[pd.DataFrame, dict]:
    """Trades from the performance start on (see ``rebase``), and each pair's funding before it.

    Adds ``carried`` (opened before the start) and ``pre_spread`` (a carried trade's spread PnL before the
    start, gross of fees and funding: what its live unrealized PnL still contains). ``pnl``, ``fees``,
    ``funding`` and ``equity_before`` of a carried trade become those of its part after the start."""
    if trades is None or trades.empty:
        return trades, {}
    t = trades.copy()
    for c in ("entry_ts", "exit_ts", "pnl", "fees", "funding", "equity_before"):
        t[c] = pd.to_numeric(t[c], errors="coerce")
    t[["fees", "funding"]] = t[["fees", "funding"]].fillna(0.0)
    entry = t["entry_ts"].map(event_ms).astype(float)
    exit_ = t["exit_ts"].map(lambda x: event_ms(x) if pd.notna(x) else np.nan).astype(float)
    before = exit_ < anchor_ms
    funding0 = t[before].groupby("pair_id")["funding"].sum().to_dict()
    fees_closed = t[before].groupby("pair_id")["fees"].sum().to_dict()
    t, entry, exit_ = t[~before].copy(), entry[~before], exit_[~before]
    t["carried"] = entry < anchor_ms
    t["pre_spread"] = 0.0
    now = now_ms() if now is None else now
    for i in t.index[t["carried"]]:
        pid = t.at[i, "pair_id"]
        e0 = equity0.get(pid)
        if e0 is None or pd.isna(t.at[i, "equity_before"]):  # no mark before the start: nothing to split by
            continue
        pre = e0 - float(t.at[i, "equity_before"])
        end = exit_[i] if np.isfinite(exit_[i]) else now
        share = min(1.0, max(0.0, (anchor_ms - entry[i]) / (end - entry[i]))) if end > entry[i] else 1.0
        fund_pre = float(t.at[i, "funding"]) * share
        fee_pre = min(max(fees0.get(pid, 0.0) - fees_closed.get(pid, 0.0), 0.0), float(t.at[i, "fees"]))
        t.at[i, "fees"] -= fee_pre
        t.at[i, "funding"] -= fund_pre
        if pd.notna(t.at[i, "pnl"]):
            t.at[i, "pnl"] -= pre
        t.at[i, "equity_before"] = e0
        t.at[i, "pre_spread"] = pre + fee_pre + fund_pre
        funding0[pid] = funding0.get(pid, 0.0) + fund_pre
    return t, funding0


def capital_added(starts: pd.DataFrame, caps: pd.DataFrame, sessions: pd.DataFrame | None = None) -> pd.DataFrame:
    """Capital of pairs added after the bot's first start, as rows (ts ms, capital).

    ``starts``: the session_start events (each lists the pairs of that session); a pair that
    first appears in a later session brings its capital in when that session started
    (``sessions.started_at``; the event's time if unknown): a deposit."""
    cap = dict(zip(caps["pair_id"], caps["capital"])) if len(caps) else {}
    begin = _session_starts(sessions)
    out, seen = [], None
    for r in starts.itertuples() if len(starts) else ():
        try:
            ids = set(json.loads(r.payload or "{}").get("pairs") or [])
        except (TypeError, ValueError):
            continue
        if seen is None:
            seen = ids
            continue
        t = int(begin.get(getattr(r, "session_id", None), r.ts))
        out += [(t, float(cap[i])) for i in sorted(ids - seen) if cap.get(i)]
        seen |= ids
    return pd.DataFrame(out, columns=["ts", "capital"])


def _session_starts(sessions: pd.DataFrame | None) -> dict:
    if sessions is None or sessions.empty or "started_at" not in sessions:
        return {}
    return dict(zip(sessions["id"], sessions["started_at"].astype("int64")))


def with_capital(frame: pd.DataFrame, ts_ms, steps: pd.DataFrame, sessions: pd.DataFrame | None = None,
                 col: str = "equity") -> pd.DataFrame:
    """``frame`` with ``col`` + the capital that arrived after each row, so that NAV curves,
    returns and drawdowns are not moved by a deposit (as if it had always been there).

    A row counts from the later of its time and the start of the session that wrote it: on
    start-up the bot records the last closed bar (an earlier time) with its new equity."""
    if frame is None or frame.empty or steps is None or steps.empty:
        return frame
    t = np.asarray(ts_ms, dtype=np.int64)
    begin = _session_starts(sessions)
    if begin and "session_id" in frame:
        b = frame["session_id"].map(begin).to_numpy(dtype=float)
        t = np.where(np.isfinite(b), np.maximum(t, np.nan_to_num(b)), t).astype(np.int64)
    order = np.argsort(steps["ts"].to_numpy(dtype=np.int64), kind="stable")
    st_ts = steps["ts"].to_numpy(dtype=np.int64)[order]
    st_cap = steps["capital"].to_numpy(dtype=float)[order]
    # The capital of the steps after each row: a suffix sum (a rows x steps matrix before, per write).
    after = np.concatenate([np.cumsum(st_cap[::-1])[::-1], [0.0]])
    later = after[np.searchsorted(st_ts, t, side="right")]
    return frame.assign(**{col: frame[col].to_numpy(dtype=float) + later})


@st.cache_data(ttl=5, show_spinner=False, max_entries=8)
def load_pair(db_path: str, version: float, pair_id: str, since_ms: int) -> dict[str, pd.DataFrame]:
    q = lambda sql, p=(): query(db_path, sql, p)  # noqa: E731
    return {
        "fit": q("SELECT * FROM fit_history WHERE pair_id=? AND bar_ts >= ? ORDER BY bar_ts", (pair_id, since_ms - HOUR)),
        "pending": q("SELECT * FROM orders WHERE pair_id=? AND status='pending' ORDER BY id", (pair_id,)),
        "reductions": q("SELECT ts, kind, payload FROM events WHERE pair_id=? "
                        "AND kind IN ('position_reduced', 'position_added') ORDER BY ts", (pair_id,)),
    }


@st.cache_data(ttl=5, show_spinner=False, max_entries=4)
def load_pair_states(db_path: str, version: float) -> pd.DataFrame:
    """The pairs' rows with their strategy and book snapshots (the live panels' data per pair)."""
    return query(db_path, "SELECT pair_id, symbol_a, symbol_b, z_entry, strategy, book FROM pair_state ORDER BY pair_id")


@st.cache_data(ttl=10, show_spinner=False, max_entries=4)
def load_brief(db_path: str, version: float) -> dict:
    """What the sidebar needs: pairs with their side and parameters, profile, overrides."""
    pairs = query(db_path, "SELECT pair_id, symbol_a, symbol_b, lookback, z_entry, z_exit, kalman_delta, capital, "
                            "strategy FROM pair_state ORDER BY pair_id")
    sessions = query(db_path, "SELECT profile, config, started_at FROM sessions ORDER BY started_at")
    kv = query(db_path, "SELECT * FROM kv")
    last = query(db_path, "SELECT MAX(ts) AS ts FROM equity_live")
    out = {"pairs": [], "profile": None, "config": {}, "overrides": {}, "first_start": None,
           "last_ts": int(last["ts"].iloc[0]) if len(last) and pd.notna(last["ts"].iloc[0]) else None}
    for r in pairs.itertuples():
        side = int(json.loads(r.strategy).get("side", 0))
        delta = None if r.kalman_delta is None or pd.isna(r.kalman_delta) else float(r.kalman_delta)
        out["pairs"].append({"id": r.pair_id, "a": r.symbol_a, "b": r.symbol_b, "side": side,
                             "lookback": int(r.lookback), "z_entry": float(r.z_entry), "z_exit": float(r.z_exit),
                             "kalman_delta": delta, "capital": float(r.capital)})
    if not sessions.empty:
        out["profile"] = sessions["profile"].iloc[-1]
        out["first_start"] = int(sessions["started_at"].iloc[0])
        try:
            out["config"] = json.loads(sessions["config"].iloc[-1] or "{}")
        except (TypeError, ValueError):
            pass
    out["overrides"] = kv_dict({"kv": kv}).get("param_overrides") or {}
    return out


def fit_of(strat: dict) -> dict | None:
    """The fit a pair trades on (its strategy snapshot), as the browser's live Z needs it."""
    if strat.get("beta") is None or not strat.get("sigma"):
        return None
    return {"alpha": float(strat["alpha"]), "beta": float(strat["beta"]), "sigma": float(strat["sigma"])}


def position_of(strat: dict, book: dict) -> dict | None:
    """What the browser needs for the live PnL ticker (None when flat)."""
    side = int(strat.get("side", 0))
    if not side:
        return None
    return {"side": side, "qty_a": book["qty_a"], "qty_b": book["qty_b"], "entry_a": book["entry_px_a"],
            "entry_b": book["entry_px_b"], "cash": book["cash"], "entry_equity": strat.get("entry_equity")}


def kv_dict(d: dict) -> dict:
    kv = d["kv"]
    return {r.key: json.loads(r.value) for r in kv.itertuples()} if not kv.empty else {}


def session_cfg(d: dict) -> dict:
    s = d["sessions"]
    if s.empty or not s["config"].iloc[-1]:
        return {}
    try:
        return json.loads(s["config"].iloc[-1])
    except (TypeError, ValueError):
        return {}


def heartbeat_age(d: dict) -> float | None:
    hb = d["heartbeat"]["ts"].iloc[0] if not d["heartbeat"].empty else None
    return (now_ms() - int(hb)) / 1000 if hb is not None and pd.notna(hb) else None


# --------------------------------------------------------------- portfolio
def equity_series(d: dict) -> pd.Series:
    """Hourly bar-close equity plus live snapshots, by time."""
    parts = []
    if not d["equity"].empty:  # recorded at the bar's close = open time + 1h
        idx = pd.DatetimeIndex(to_time(d["equity"]["bar_ts"] + HOUR))
        parts.append(pd.Series(d["equity"]["equity"].to_numpy(), index=idx))
    if not d["equity_live"].empty:
        idx = pd.DatetimeIndex(to_time(d["equity_live"]["ts"]))
        parts.append(pd.Series(d["equity_live"]["equity"].to_numpy(), index=idx))
    if not parts:
        return pd.Series(dtype=float)
    s = pd.concat(parts).sort_index()
    return s[~s.index.duplicated(keep="last")]


def performance(d: dict, curve: pd.Series) -> dict:
    """Sharpe on hourly bar closes (annualised with sqrt(8760), as in the research) and drawdowns."""
    out = {"sharpe": math.nan, "hours": 0, "max_dd": math.nan, "dd_now": math.nan, "vol": math.nan}
    eq = d["equity"]["equity"].to_numpy(dtype=float) if not d["equity"].empty else np.empty(0)
    if eq.size > 2:
        r = np.diff(eq) / eq[:-1]
        r = r[np.isfinite(r)]
        out["hours"] = int(r.size)
        sd = r.std(ddof=1) if r.size > 1 else 0.0
        if sd > 0:
            out["vol"] = float(sd * math.sqrt(HOURS_PER_YEAR))
            if r.size >= 24:  # below a day of bars the number means nothing
                out["sharpe"] = float(r.mean() / sd * math.sqrt(HOURS_PER_YEAR))
    if len(curve) > 1:
        dd = curve / curve.cummax() - 1
        out["max_dd"], out["dd_now"] = float(dd.min()), float(dd.iloc[-1])
    return out


def pair_rows(d: dict, cfg: dict) -> pd.DataFrame:
    """One row per pair: position, legs, live PnL, Z, distances to exit and stops.

    Computed once per database version: a page run asked for it up to 5 times (~0.7 s), and
    the live refresh asks again every second."""
    strat_cfg = cfg.get("strategy", {}) or {}
    if d.get("_key"):
        return _pair_rows_cached(*d["_key"], strat_cfg.get("stop_loss_pct"), strat_cfg.get("catastrophe_stop_pct"))
    return _pair_rows(d, cfg)


@st.cache_data(ttl=10, show_spinner=False, max_entries=16)
def _pair_rows_cached(db_path: str, version: float, since_ms: int, anchor_ms: int, stop, cat) -> pd.DataFrame:
    d = dict(load_core(db_path, version, since_ms, anchor_ms))
    d.pop("_key", None)
    return _pair_rows(d, {"strategy": {"stop_loss_pct": stop, "catastrophe_stop_pct": cat}})


def _pair_rows(d: dict, cfg: dict) -> pd.DataFrame:
    strat_cfg = cfg.get("strategy", {}) or {}
    stop_cfg = strat_cfg.get("stop_loss_pct") or 0.0
    cat_pct = strat_cfg.get("catastrophe_stop_pct")
    # Plain dicts and one split of the trades: per-pair pandas lookups cost ~0.3 s for 93 pairs per write.
    live = d["live"].set_index("pair_id").to_dict("index") if not d["live"].empty else {}
    marks = d["last_marks"].set_index("pair_id").to_dict("index") if not d["last_marks"].empty else {}
    trades = d["trades"]
    by_pair = dict(tuple(trades.groupby("pair_id", sort=False))) if not trades.empty else {}
    done = trades["exit_ts"].notna() if not trades.empty else None
    closed_by = dict(tuple(trades[done].groupby("pair_id", sort=False))) if done is not None else {}
    open_by = dict(tuple(trades[~done].groupby("pair_id", sort=False))) if done is not None else {}
    none = trades.iloc[:0]
    # From the performance start (load_core's anchor): PnL, realized, fees and funding count from there; the
    # pair's equity, unrealized PnL and stop distances stay the bot's own (they drive its exits and orders).
    anchor = d.get("anchor") or {}
    shift, fees0, funding0 = (anchor.get(k) or {} for k in ("shift", "fees0", "funding0"))
    kv = kv_dict(d)
    paused = set(kv.get("paused_pairs", []) or [])
    paused_coins = set(kv.get("paused_coins", []) or [])
    overrides = kv.get("param_overrides") or {}
    now = now_ms()
    shock = {k: v for k, v in (kv.get("shock_paused") or {}).items() if (v.get("until") or 0) > now}
    rows = []
    for r in d["pairs"].itertuples():
        st_, book = json.loads(r.strategy), json.loads(r.book)
        # The manual exit plan of an open position (dashboard ticket) replaces the pair's rule.
        stop_pct = stop_cfg if st_.get("stop_pct_override") is None else float(st_["stop_pct_override"])
        z_exit = float(r.z_exit) if st_.get("z_exit_override") is None else float(st_["z_exit_override"])
        src = live.get(r.pair_id, marks.get(r.pair_id))
        side = int(st_.get("side", 0))
        equity = float(src["equity"]) if src is not None else float(book["cash"])
        val = lambda k: float(src[k]) if src is not None and k in src and pd.notna(src[k]) else np.nan  # noqa: E731
        z_buy, z_sell = val("z_buy"), val("z_sell")
        z = (z_buy + z_sell) / 2
        mark_a, mark_b = val("mid_a"), val("mid_b")
        entry_eq = st_.get("entry_equity")
        t = by_pair.get(r.pair_id, none) if not trades.empty else trades
        closed = closed_by.get(r.pair_id, none) if len(t) else t
        live_trade = open_by.get(r.pair_id, none) if len(t) else t
        manual = bool(len(live_trade)) and "entry_reason" in live_trade and (live_trade["entry_reason"] == "manual").any()
        pnl = equity - float(r.capital) - shift.get(r.pair_id, 0.0)
        unrealized = equity - float(book["cash"]) if side else 0.0
        pre_spread = (float(live_trade["pre_spread"].iloc[-1]) if side and len(live_trade) and "pre_spread" in live_trade
                      else 0.0)
        qa, qb = float(book["qty_a"]), float(book["qty_b"])
        alpha, beta, sigma = st_.get("alpha"), st_.get("beta"), st_.get("sigma")
        spread_now = val("spread_u")
        spread_entry = (math.log(book["entry_px_a"]) - alpha - beta * math.log(book["entry_px_b"])
                        if side and alpha is not None and book["entry_px_a"] > 0 and book["entry_px_b"] > 0 else np.nan)
        delta = None if r.kalman_delta is None or pd.isna(r.kalman_delta) else float(r.kalman_delta)
        coins_off = "/".join(c for c in (r.symbol_a.split("/")[0], r.symbol_b.split("/")[0]) if c in paused_coins)
        row = {
            "pair": r.pair_id, "a": r.symbol_a.split("/")[0], "b": r.symbol_b.split("/")[0],
            "sym_a": r.symbol_a, "sym_b": r.symbol_b,
            "position": SIDE[side], "side": side, "equity": equity, "capital": float(r.capital),
            "PnL": pnl, "PnL %": 100 * pnl / r.capital if r.capital else np.nan,
            "unrealized": unrealized,
            # the spread PnL of the open position made since the performance start (= unrealized, unless carried)
            "unrealized since": unrealized - pre_spread,
            "unrealized %": 100 * (equity - float(book["cash"])) / entry_eq if side and entry_eq else np.nan,
            "Z now": z, "z_buy": z_buy, "z_sell": z_sell, "Z entry": float(r.z_entry), "Z exit": float(r.z_exit),
            "exit plan": st_.get("z_exit_override") is not None or st_.get("stop_pct_override") is not None,
            "stop %": stop_pct, "exit Z": z_exit,
            "lookback": int(r.lookback), "kalman_delta": delta,
            "qty A": qa, "qty B": qb, "entry A": book["entry_px_a"] if side else np.nan,
            "entry B": book["entry_px_b"] if side else np.nan, "mark A": mark_a, "mark B": mark_b,
            "notional": abs(qa) * mark_a + abs(qb) * mark_b if side and np.isfinite(mark_a + mark_b) else 0.0,
            "beta": beta, "sigma": sigma, "spread entry": spread_entry, "spread now": spread_now,
            "trades": len(closed), "wins": int((closed["pnl"] > 0).sum()) if len(closed) else 0,
            "realized": float(closed["pnl"].sum()) if len(closed) else 0.0,
            "funding": float(book.get("funding_paid", 0.0)) - funding0.get(r.pair_id, 0.0),
            "fees": float(book.get("fees_paid", 0.0)) - fees0.get(r.pair_id, 0.0),
            "override": r.pair_id in overrides, "paused": r.pair_id in paused, "coin paused": coins_off,
            "shock paused": r.pair_id in shock,
            # A pause only stops the bot's own entries: a manual position next to it is open and managed.
            "status": ", ".join(x for x in (
                "manual position" if side and manual else "",
                "auto entries paused" if r.pair_id in paused else "",
                f"{coins_off}: auto entries paused" if coins_off else "",
                (f"{shock[r.pair_id]['coin']} {100 * shock[r.pair_id]['move']:+.0f}% in 1 h: auto entries paused "
                 f"until {clock(shock[r.pair_id]['until'])}") if r.pair_id in shock else "",
                "deactivated" if st_.get("deactivated") else "",
                "cooldown" if (st_.get("cooldown_until") or -1) > now else "",
                "override" if r.pair_id in overrides else "",
                "exit plan" if st_.get("z_exit_override") is not None or st_.get("stop_pct_override") is not None
                else "") if x),
            "since": to_time(pd.Series([event_ms(st_["entry_ts"])]))[0] if side and st_.get("entry_ts", -1) > 0 else pd.NaT,
            "hours": (now - event_ms(st_["entry_ts"])) / HOUR if side and st_.get("entry_ts", -1) > 0 else np.nan,
            "Z at entry": np.nan,
        }
        if side and np.isfinite(spread_entry) and sigma:
            # The Z the fills got, under the position's frozen fit: its PnL moves with Z from here.
            row["Z at entry"] = spread_entry / sigma
        elif side and len(t) and t["exit_ts"].isna().any():
            row["Z at entry"] = float(t[t["exit_ts"].isna()]["z_entry"].iloc[-1])  # the signal's Z
        if side == 0:  # distance (in Z) still to travel before an entry signal
            row["to entry"] = r.z_entry - max(-z_buy, z_sell) if np.isfinite(z) else np.nan
            row["to exit"] = np.nan
        else:  # long exits when Z rises to -z_exit; short when it falls to +z_exit
            row["to entry"] = np.nan
            row["to exit"] = (-z_exit - z_sell) if side > 0 else (z_buy - z_exit)
        row["to stop %"] = (100 * (equity - (1 - stop_pct) * entry_eq) / entry_eq
                            if side and entry_eq and stop_pct else np.nan)
        row["to catastrophe %"] = (100 * (equity - (1 - cat_pct) * entry_eq) / entry_eq
                                   if side and entry_eq and cat_pct else np.nan)
        rows.append(row)
    return pd.DataFrame(rows)


def exposure(rows: pd.DataFrame) -> pd.DataFrame:
    """Net and gross USDT exposure per coin over all open pairs, at live prices."""
    out: dict[str, float] = {}
    for r in rows[rows["side"] != 0].to_dict("records"):
        for coin, qty, px in ((r["a"], r["qty A"], r["mark A"]), (r["b"], r["qty B"], r["mark B"])):
            if pd.notna(px):
                out[coin] = out.get(coin, 0.0) + qty * px
    s = pd.Series(out, dtype=float)
    return pd.DataFrame({"net": s, "gross": s.abs()}).sort_values("net") if len(s) else pd.DataFrame()


def executions(events: pd.DataFrame) -> pd.DataFrame:
    if events.empty:
        return pd.DataFrame()
    rows = []
    for r in events[events["kind"] == "execution"].itertuples():
        p = json.loads(r.payload or "{}")
        rows.append({"time": to_time(pd.Series([r.ts]))[0], "pair": r.pair_id, "type": p.get("order_kind", ""),
                     "reason": p.get("reason", ""), "urgent": bool(p.get("urgent", False)),
                     "maker %": 100 * float(p.get("maker_share", 0.0)), "cost bps": float(p.get("cost_bps", 0.0)),
                     "fee bps": float(p.get("fee_bps", 0.0)), "seconds": float(p.get("seconds", 0.0))})
    return pd.DataFrame(rows)


def funding_word(rate, leg_side: int = 0) -> str:
    """What a funding rate means. Longs pay a positive rate and shorts a negative one, so for a
    leg held long (+1) or short (-1) it is "you pay" or "you receive"; with no position, who pays."""
    if rate is None or not np.isfinite(rate) or rate == 0:
        return ""
    if not leg_side:
        return "longs pay" if rate > 0 else "shorts pay"
    return "you pay" if leg_side * rate > 0 else "you receive"


def trade_view(t: pd.DataFrame) -> pd.DataFrame:
    """Trades for a table. Fees and funding as PnL: + received, − paid (fees are always a cost)."""
    t = t.copy()
    for col in ("exit_ts", "entry_ts", "pnl", "fees", "funding", "z_entry", "beta", "equity_before"):
        t[col] = pd.to_numeric(t[col], errors="coerce")
    origin = t["entry_reason"].fillna("signal") if "entry_reason" in t else pd.Series("signal", index=t.index)
    entry = t["entry_ts"].map(lambda x: event_ms(x) if pd.notna(x) else np.nan)
    exit_ = t["exit_ts"].map(lambda x: event_ms(x) if pd.notna(x) else np.nan)
    return pd.DataFrame({
        "pair": t["pair_id"], "side": t["side"].map(SIDE), "origin": origin,
        "entry": to_time(entry), "exit": to_time(exit_),
        "hours": ((exit_ - entry) / HOUR).round(1),
        "Z entry": t["z_entry"], "beta": t["beta"], "reason": t["reason"].fillna("open"),
        "PnL": t["pnl"], "PnL %": 100 * t["pnl"] / t["equity_before"], "fees": -t["fees"], "funding": -t["funding"],
    })


EXIT_LABEL = {"signal": "exit signal · hourly", "realtime": "exit signal · instant", "stop_loss": "stop-loss",
              "stop_loss_intrabar": "stop-loss", "stop_catastrophe": "catastrophe stop", "catastrophe": "catastrophe stop",
              "stop_z": "Z stop", "time_stop": "time stop", "manual_close": "manual", "manual": "manual"}


def journal(d: dict, rows: pd.DataFrame, realtime: pd.DataFrame | None = None) -> pd.DataFrame:
    """Every trade of the bot, newest first, for the Journal page.

    Closed: PnL with fees and funding (+ received, − paid), the Z at the exit (exit prices under the
    position's own fit) and why it closed (an exit between bar closes is the bot's instant exit, from its
    ``realtime_exit`` event; ``realtime``: those events, ts and pair_id, else the recent ones in ``d``).
    Open: the live unrealized PnL and the Z now.
    From a performance start (``d["anchor"]``), a trade open across it counts only what it made after it
    (``rebase``) and its ``note`` says so."""
    t = d["trades"]
    anchor = d.get("anchor")
    cols = ["id", "pair", "side", "status", "origin", "entry", "exit", "hours", "Z entry", "Z exit / now", "exit reason",
            "PnL", "PnL %", "fees", "funding", *(["note"] if anchor else []), "entry_day"]
    if t is None or t.empty:
        return pd.DataFrame(columns=cols)
    t = t.copy()
    num = ["entry_ts", "exit_ts", "pnl", "fees", "funding", "z_entry", "alpha", "beta", "sigma", "exit_px_a", "exit_px_b",
           "equity_before"]
    for c in num:
        t[c] = pd.to_numeric(t[c], errors="coerce")
    ev = d.get("events")
    if realtime is not None:
        rt = realtime
    else:
        rt = ev[ev["kind"] == "realtime_exit"] if ev is not None and not ev.empty and "kind" in ev else pd.DataFrame()
    live = rows.set_index("pair") if rows is not None and len(rows) else pd.DataFrame()
    now = now_ms()
    out = []
    for r in t.itertuples():
        entry = event_ms(r.entry_ts)
        closed = pd.notna(r.exit_ts)
        exit_ = event_ms(r.exit_ts) if closed else None
        origin = r.entry_reason if isinstance(getattr(r, "entry_reason", None), str) else "signal"
        if closed:
            reason = r.reason if isinstance(r.reason, str) else "signal"
            if reason == "signal" and len(rt) and (
                    (rt["pair_id"] == r.pair_id) & ((rt["ts"] - exit_).abs() <= 10 * 60_000)).any():
                reason = "realtime"
            z_out = np.nan
            if r.sigma and r.sigma > 0 and r.exit_px_a > 0 and r.exit_px_b > 0:
                z_out = (math.log(r.exit_px_a) - r.alpha - r.beta * math.log(r.exit_px_b)) / r.sigma
            # rounded to the μUSDT and + 0.0: a tiny amount never shows as "-0.0000"
            pnl, fees, funding = (round(float(x), 6) + 0.0 for x in (r.pnl, -r.fees, -r.funding))
            label = EXIT_LABEL.get(reason, str(reason).replace("_", " "))
        else:
            lr = live.loc[r.pair_id] if r.pair_id in live.index else None
            col = "unrealized since" if lr is not None and "unrealized since" in lr else "unrealized"
            pnl = float(lr[col]) if lr is not None and int(lr["side"]) == int(r.side) else np.nan
            z_out = float(lr["Z now"]) if lr is not None else np.nan
            fees, funding, label = (-r.fees if pd.notna(r.fees) else np.nan), np.nan, "open"
        end = exit_ if closed else now
        out.append({
            "id": int(r.id), "pair": r.pair_id, "side": SIDE.get(int(r.side), "-"), "status": "closed" if closed else "open",
            "origin": origin, "entry": entry, "exit": exit_, "hours": (end - entry) / HOUR, "Z entry": r.z_entry,
            "Z exit / now": z_out, "exit reason": label, "PnL": pnl,
            "PnL %": 100 * pnl / r.equity_before if r.equity_before and pd.notna(pnl) else np.nan,
            "fees": fees, "funding": funding,
            "note": ("PnL since inception" if anchor and bool(getattr(r, "carried", False))
                     else ""),
        })
    j = pd.DataFrame(out)
    j["entry_day"] = to_time(j["entry"]).dt.date
    j["entry"] = to_time(j["entry"])
    j["exit"] = to_time(j["exit"].astype("float"))
    return j.sort_values("entry", ascending=False, ignore_index=True)[cols]


def z_at(ts_ms: int, fit: pd.DataFrame, live: pd.DataFrame) -> float:
    """Z closest to a time: the live snapshot if there is one nearby, else the hourly model."""
    if not live.empty:
        j = (live["ts"] - ts_ms).abs().idxmin()
        if abs(live.loc[j, "ts"] - ts_ms) < 5 * 60_000:
            return float((live.loc[j, "z_buy"] + live.loc[j, "z_sell"]) / 2)
    if not fit.empty:
        j = ((fit["bar_ts"] + HOUR) - ts_ms).abs().idxmin()
        return float(fit.loc[j, "z"]) if pd.notna(fit.loc[j, "z"]) else math.nan
    return math.nan


# --------------------------------------------------------------------- logs
LOG_LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+\s+(\w+)\s+([\w.]+):\s?(.*)$")


@st.cache_data(ttl=3, show_spinner=False, max_entries=4)
def read_log(path: str, mtime: float, max_bytes: int = 2_000_000) -> pd.DataFrame:
    """Tail of a log file as (time, level, source, message); continuation lines join the entry above."""
    p = Path(path)
    if not p.exists():
        return pd.DataFrame(columns=["time", "level", "source", "message"])
    with p.open("rb") as fh:
        size = fh.seek(0, 2)
        fh.seek(max(0, size - max_bytes))
        text = fh.read().decode("utf-8", errors="replace")
    lines = text.splitlines()
    if size > max_bytes and lines:
        lines = lines[1:]  # the first line is probably cut
    rows: list[list] = []
    for line in lines:
        m = LOG_LINE.match(line)
        if m:
            rows.append([m.group(1), m.group(2), m.group(3).replace("cryptopairs.", ""), m.group(4)])
        elif rows and line.strip():
            rows[-1][3] += "\n" + line
    df = pd.DataFrame(rows, columns=["time", "level", "source", "message"])
    # The bot logs in UTC (cli._setup_logging); shown in the dashboard's zone.
    df["time"] = (pd.to_datetime(df["time"], errors="coerce").dt.tz_localize("UTC").dt.tz_convert(TZ)
                  .dt.tz_localize(None))
    return df
