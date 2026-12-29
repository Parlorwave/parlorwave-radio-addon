"""Talk fact memory: which Music Assistant facts the listener has HEARD.

Talk (music_talk_adapter) used to remember an aired fact for 24 hours, in the
dj_context nugget ledger (`mt:` rows, written when the break reached READY).
After a day every fact looked new again, so the same few facts about an act
came back day after day (observed: fewer than a third of fact airings were distinct;
Lab Expand Knowledge V1, 2026-11-17). This module is the durable half; the
24 h rows stay as they are and still carry the 4 h hard rest.

Where: two tables in the DJ memory file (dj_memory.db, the file
story_job.memory_path() names) -- the station's existing durable record of
what it has actually put on the air, created at every service start. Talk
never creates it and imports no story module; with no file, Talk ranks as
it did before. Not sessions.db:
that is operational state, archived and recreated on an unknown schema
version. No new database, no change to the story tables (dj_memory never
reads these two), and Talk only ever touches its own.

What a row is: one fact of one break.

    pending   written when the break reaches READY (commit): the break may
              still be revoked, missed or cut, so nothing is counted yet
    aired     the break row reached `completed` with completed-airing
              evidence (dj_engine.airing_evidence) and was not cut short:
              a CONFIRMED airing, stamped with the completion time
    released  anything else (revoked, missed, failed, cut, unconfirmed, or
              the break row is gone): never counted, kept 30 days to show why

`reconcile` moves pending rows by reading the break row itself -- the
authority -- at the next Talk decision, so no engine hook is needed. The
move is a conditional UPDATE (state = 'pending'), and (break_token, rest_key)
is the key, so retries, a second commit of the same break, a duplicate
completion or two threads reconciling at once count an airing exactly once.

Identity: `rest_key` is the hash of the spoken sentence (shared by the same
sentence in another of the act's descriptions) and `fact_key` the sentence's
own; both are kept, so history survives a cache rebuild and a Music
Assistant refresh while the sentence is unchanged, and an unchanged sentence
keeps its own history when the copy it rested with changes. A changed
sentence is a new fact with no history; its old rows stay. The artist and
the MA item (artist or album) are kept as context, never as identity.

Bounded: confirmed rows are kept until MAX_AIRED_ROWS, then the oldest are
folded into per-fact totals (talk_fact_totals) and deleted, so the lifetime
count is permanent and the file stays small (even at 100 fact airings a day,
MAX_AIRED_ROWS lasts more than a year).

Every function is fenced by its caller (music_talk_adapter): a memory that
cannot be read or written costs repetition quality, never a break."""

from __future__ import annotations

import logging
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable

logger = logging.getLogger("musicbrain")

PENDING, AIRED, RELEASED = "pending", "aired", "released"
#: confirmed rows kept before the oldest are folded into talk_fact_totals
MAX_AIRED_ROWS = 50000
#: released rows (never counted) are only an explanation; kept this long
RELEASED_KEEP_S = 30 * 86400.0
#: a pending row whose break row cannot be found is released only once it
#: is this old: the break row is written before READY, so it is missing only
#: after dj_engine pruned it (RETAIN_COMPLETED_H / RETAIN_TERMINAL_H)
MISSING_GRACE_S = 600.0
BUSY_TIMEOUT_S = 2.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS talk_airings (
    break_token  TEXT NOT NULL,
    rest_key     TEXT NOT NULL,
    fact_key     TEXT NOT NULL,
    artist_norm  TEXT NOT NULL DEFAULT '',
    item_key     TEXT NOT NULL DEFAULT '',
    scope        TEXT NOT NULL DEFAULT '',
    category     TEXT NOT NULL DEFAULT '',
    state        TEXT NOT NULL DEFAULT 'pending',
    planned_at   REAL NOT NULL,
    aired_at     REAL,
    outcome      TEXT,
    PRIMARY KEY (break_token, rest_key)
);
CREATE INDEX IF NOT EXISTS talk_airings_state ON talk_airings(state, aired_at);
CREATE TABLE IF NOT EXISTS talk_fact_totals (
    fact         TEXT PRIMARY KEY,
    airings      INTEGER NOT NULL,
    first_at     REAL, last_at REAL
);
"""


class MemoryMissing(FileNotFoundError):
    """The DJ memory file is not there (the service creates it at start)."""


def path() -> Path:
    """The DJ memory file: the one story_job.memory_path() names (a test pins
    that they agree). Named here because only dj_engine and the story
    endpoints may import the story modules."""
    import paths
    return Path(paths.BASE_DIR) / "dj_memory.db"


def _connect(db: str | Path | None = None) -> sqlite3.Connection:
    """A connection to the DJ memory with Talk's tables in it. Talk never
    CREATES the file -- the service's start does, whole and initialized,
    on every install -- so a missing file raises MemoryMissing and Talk
    ranks as it did before (24 h) until it exists."""
    p = Path(db) if db is not None else path()
    if db is None and not p.is_file():
        raise MemoryMissing(str(p))
    c = sqlite3.connect(str(p), timeout=BUSY_TIMEOUT_S)
    c.executescript(SCHEMA)
    return c


def _norm(text: Any) -> str:
    from music_talk.text import fold
    return fold(str(text or ""))


def pending(token: str, facts: Iterable[dict[str, Any]], now: float, db=None) -> int:
    """The facts of a break that reached READY, as pending rows. A second
    commit of the same break replaces its pending rows (never its settled
    ones). `facts`: {rest_key, fact_key, artist, item_key, scope, category}.
    Returns the rows written."""
    rows = [f for f in facts if f.get("rest_key")]
    if not token or not rows:
        return 0
    c = _connect(db)
    try:
        with c:
            keys = [str(f["rest_key"]) for f in rows]
            c.execute(f"DELETE FROM talk_airings WHERE break_token = ? AND state = ? AND rest_key NOT IN "
                      f"({','.join('?' * len(keys))})", (token, PENDING, *keys))
            cur = c.executemany(
                "INSERT OR IGNORE INTO talk_airings (break_token, rest_key, fact_key, artist_norm, item_key, "
                "scope, category, state, planned_at) VALUES (?,?,?,?,?,?,?,?,?)",
                [(token, str(f["rest_key"]), str(f.get("fact_key") or f["rest_key"]), _norm(f.get("artist")),
                  str(f.get("item_key") or ""), str(f.get("scope") or ""), str(f.get("category") or ""),
                  PENDING, float(now)) for f in rows])
        return max(0, cur.rowcount)
    finally:
        c.close()


def _verdict(brk: dict[str, Any] | None, evidence: Callable[[dict[str, Any]], str | None]
             ) -> tuple[str, str] | None:
    """(new state, outcome) for a pending break, or None while it may still
    air. Only `completed` with completed-airing evidence and no cut is an
    airing; every other end releases."""
    if brk is None:
        return RELEASED, "break_missing"
    state = str(brk.get("state") or "")
    if state == "completed":
        cov = ((brk.get("telemetry") or {}).get("coverage") or {}).get("verdict")
        if cov:
            return RELEASED, f"completed_{cov}"            # not heard whole
        ev = evidence(brk)
        return (AIRED, "completed") if ev == "completed" else (RELEASED, f"completed_{ev or 'unconfirmed'}")
    if state in ("missed", "revoked", "failed"):
        return RELEASED, state
    return None


def _epoch(iso: Any, fallback: float) -> float:
    try:
        return datetime.fromisoformat(str(iso)).timestamp()
    except (TypeError, ValueError):
        return fallback


def reconcile(get_break: Callable[[str], dict[str, Any] | None],
              evidence: Callable[[dict[str, Any]], str | None], now: float | None = None, db=None
              ) -> dict[str, int]:
    """Settle every pending break whose break row has ended. Idempotent: a
    row moves out of `pending` once, whoever calls. Returns counts."""
    now = time.time() if now is None else float(now)
    out = {AIRED: 0, RELEASED: 0, PENDING: 0}
    c = _connect(db)
    try:
        tokens = [(t, p) for t, p in c.execute(
            "SELECT break_token, min(planned_at) FROM talk_airings WHERE state = ? GROUP BY break_token",
            (PENDING,)).fetchall()]
        for token, planned in tokens:
            brk = get_break(token)
            if brk is None and now - float(planned or now) < MISSING_GRACE_S:
                out[PENDING] += 1
                continue
            verdict = _verdict(brk, evidence)
            if verdict is None:
                out[PENDING] += 1
                continue
            state, outcome = verdict
            at = _epoch((brk or {}).get("updated_at"), now) if state == AIRED else None
            with c:
                cur = c.execute("UPDATE talk_airings SET state = ?, aired_at = ?, outcome = ? "
                                "WHERE break_token = ? AND state = ?", (state, at, outcome, token, PENDING))
            out[state] += cur.rowcount
        return out
    finally:
        c.close()


def heard(tokens: Iterable[str] | None = None, db=None) -> dict[str, list[str]]:
    """{break_token: [rest_key, ...]} of CONFIRMED airings, for a reader
    (diagnostics): which Talk facts each break put in the listener's ear.
    Read-only -- never creates the file or its tables; {} when either is
    missing. `tokens` limits the read to those breaks."""
    p = Path(db) if db is not None else path()
    if not p.is_file():
        return {}
    try:
        c = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=BUSY_TIMEOUT_S)
    except sqlite3.Error:
        return {}
    try:
        out: dict[str, list[str]] = {}
        want = None if tokens is None else [str(t) for t in tokens if t]
        if want is not None and not want:
            return {}
        q = "SELECT break_token, rest_key FROM talk_airings WHERE state = ?"
        args: list[Any] = [AIRED]
        if want is not None and len(want) <= 500:
            q += f" AND break_token IN ({','.join('?' * len(want))})"
            args += want
        for tok, rk in c.execute(q + " ORDER BY rowid", args):
            if want is None or tok in want:
                out.setdefault(tok, []).append(rk)
        return out
    except sqlite3.Error:
        return {}
    finally:
        c.close()


def read(now: float, horizon_s: float, db=None) -> tuple[dict[str, list[float]], dict[str, int]]:
    """({key: confirmed airing times inside the horizon}, {key: confirmed
    airings ever}) -- each row under both its rest_key and its fact_key.
    A stamp ahead of `now` is returned as it is; the ranking decides."""
    recent: dict[str, list[float]] = {}
    total: dict[str, int] = {}
    c = _connect(db)
    try:
        for rk, fk, at in c.execute("SELECT rest_key, fact_key, aired_at FROM talk_airings "
                                    "WHERE state = ? AND aired_at >= ?", (AIRED, now - horizon_s)):
            for k in {rk, fk}:
                recent.setdefault(k, []).append(float(at))
        for rk, fk, n in c.execute("SELECT rest_key, fact_key, count(*) FROM talk_airings WHERE state = ? "
                                   "GROUP BY rest_key, fact_key", (AIRED,)):
            for k in {rk, fk}:
                total[k] = total.get(k, 0) + int(n)
        for k, n in c.execute("SELECT fact, airings FROM talk_fact_totals"):
            total[k] = total.get(k, 0) + int(n)
        return recent, total
    finally:
        c.close()


def prune(now: float, db=None, max_aired: int | None = None) -> dict[str, int]:
    """Keep the file bounded: released rows past RELEASED_KEEP_S go; past
    MAX_AIRED_ROWS confirmed rows, the oldest are folded into
    talk_fact_totals (under both keys, so lifetime counts never drop) and
    deleted."""
    cap = MAX_AIRED_ROWS if max_aired is None else int(max_aired)
    c = _connect(db)
    try:
        with c:
            gone = c.execute("DELETE FROM talk_airings WHERE state = ? AND planned_at < ?",
                             (RELEASED, now - RELEASED_KEEP_S)).rowcount
            n = c.execute("SELECT count(*) FROM talk_airings WHERE state = ?", (AIRED,)).fetchone()[0]
            folded = 0
            if n > cap:
                old = c.execute("SELECT rowid, rest_key, fact_key, aired_at FROM talk_airings WHERE state = ? "
                                "ORDER BY aired_at LIMIT ?", (AIRED, n - cap)).fetchall()
                for _rid, rk, fk, at in old:
                    for k in {rk, fk}:
                        c.execute("INSERT INTO talk_fact_totals (fact, airings, first_at, last_at) "
                                  "VALUES (?, 1, ?, ?) ON CONFLICT(fact) DO UPDATE SET "
                                  "airings = airings + 1, first_at = min(coalesce(first_at, excluded.first_at), "
                                  "excluded.first_at), last_at = max(coalesce(last_at, excluded.last_at), "
                                  "excluded.last_at)", (k, at, at))
                c.executemany("DELETE FROM talk_airings WHERE rowid = ?", [(r[0],) for r in old])
                folded = len(old)
        return {"released_dropped": gone, "folded": folded}
    finally:
        c.close()


def summary(now: float | None = None, db=None) -> dict[str, Any]:
    """Counts for /dj/status: confirmed airings, distinct facts heard,
    pending and released breaks' facts, the oldest confirmed airing."""
    c = _connect(db)
    try:
        by = dict(c.execute("SELECT state, count(*) FROM talk_airings GROUP BY state").fetchall())
        distinct, oldest = c.execute("SELECT count(DISTINCT rest_key), min(aired_at) FROM talk_airings "
                                     "WHERE state = ?", (AIRED,)).fetchone()
        folded = c.execute("SELECT count(*) FROM talk_fact_totals").fetchone()[0]
        return {"aired": int(by.get(AIRED, 0)), "facts_heard": int(distinct or 0),
                "pending": int(by.get(PENDING, 0)), "released": int(by.get(RELEASED, 0)),
                "oldest_aired": oldest, "folded_facts": int(folded)}
    finally:
        c.close()
