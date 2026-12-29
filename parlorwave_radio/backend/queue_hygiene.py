#!/usr/bin/env python3
"""Ownership-aware removal of Parlorwave's OWN stale program items from the
future of a Music Assistant queue.

THE PROBLEM IT ANSWERS. A Music Assistant queue item is addressable forever,
and program audio is not: an aired DJ break or a spent news bulletin stays
queued as an item whose URL now answers a tombstone. On a station that runs
for days those items accumulate ahead of the play head (dozens of program
references a day), and a restart rewind or a
listener scrolling forward meets a run of short silences where the station
once spoke. program_tokens keeps the TRANSPORT safe; this module keeps the
future of the queue honest, by removing items that are provably ours and
provably over.

WHAT IT MAY TOUCH, STATED ONCE. Music Assistant owns playback, the music and
the provider's own queue semantics. Parlorwave may remove only an item it
can positively identify as its own finite program element AND positively
classify as stale. It never rebuilds, reorders, moves, clears, pauses,
skips or seeks; the single verb it has is ma_queue.delete_queue_item, by
exact queue_item_id string, one item at a time.

OWNERSHIP IS NOT A URL SHAPE. media_ref.programming_ref reads a kind and a
token out of a route, and that is where ownership STARTS, never where it
ends: the token must resolve in Parlorwave's own durable state -- a
dj_breaks row for THIS queue, a news_bulletins row, or a retired_program_
tokens fact of the matching kind. A route-shaped URL with a token nothing
here knows is UNKNOWN and is left exactly where it is; so is a malformed
token, a DJ row that belongs to another queue, and a ledger fact of the
wrong kind. Pre-ledger DJ tokens whose rows were reaped before the ledger
existed are unrecoverable and stay. Title, artist, display name and
"looks like ours" are never consulted, for anything.

STALE IS A LIFECYCLE FACT, THEN A SERVING FACT. Classification says stale
from the row state or the retirement ledger. Before every actual delete the
audio-serving gate that answers Music Assistant's media requests
(dj_engine.audio_available / news_bulletins.audio_available) is asked as an
independent belt: it must already answer a tombstone for the token. If the
lifecycle says stale but the gate would serve live audio, the two truths
have drifted and the PASS ABORTS -- the disagreement is the finding, and
deleting anyway would be hiding it.

TWO SWITCHES, BOTH REQUIRED. `playback.queue_hygiene` (settings) is the
operator's permission. The SAFETY LATCH (a `meta` row in the sessions
database, see LATCH_KEY) is the engine's own belief that mutation is still
safe; it is tripped by this module when a pass cannot prove the customer's
music survived in order, it survives restarts, and nothing clears it but an
explicit clear_latch. Tripping the latch never rewrites the setting.

THE PASS, in order (run_pass):

    permission -> latch -> queue authority -> station mutation lock
    (non-blocking) -> no refill batch pending, no Start Radio in flight ->
    minimum gap since the last mutating pass -> ONE complete snapshot
    (head identity, current_index, index_in_buffer, the whole future) ->
    classify -> PROTECTED = the customer's music and the provider's picks
    (every future item with no program route); WATCHED = every other
    future item we will not remove (live, unknown or buffered program
    items) -> candidates nearest the head first -> for each, while
    the count and time budgets hold: a cheap probe (queue_state plus a
    one-item page proving current_index is still the head's position),
    same head, no index regression, supported state; a small page around
    the candidate's last known position (one complete read if it drifted
    out of the window), candidate still strictly future and beyond the
    buffer and not the item Music Assistant names as next, ownership +
    staleness re-proven, serving gate says tombstone, the gap stamp (once
    per pass), the probe AGAIN as the last look (same head, still beyond
    the buffer, still not MA's next), ONE delete, probe + page again,
    candidate gone, not still MA's next, and head unchanged ->
    closing check over the WHOLE queue as re-read: every deleted id is
    absent, and the protected sequence is a SUBSEQUENCE of what is there
    (appends and insertions are fine, a missing or reordered id is not)
    -> on violation, trip the latch with the ids that broke it. A watched
    id that went missing is REPORTED in the result and the log, never
    latched: it is not the customer's music, and nothing of ours removes
    queue items except this pass.

A VERY LONG FUTURE (more than LARGE_FUTURE items: a restarted queue with
weeks of history ahead of it again) is read as a PREFIX instead of whole --
page by page from the head, only as far as it takes to find one pass's worth
of removable items -- and its closing check is made on that same stretch,
falling back to the whole queue the moment the stretch does not prove it.
Sorting asks the sessions database about a snapshot's tokens in one bulk
read; every delete is still re-proven through the live per-token lookups.
The time budget is the delete loop's, and the result's `timings` say where
the rest went. See _read_prefix, _planning_lookups and docs/QUEUE_HYGIENE.md
("Very large queues").

A head change, an index regression, a refused delete, a transport error, a
serving-gate disagreement or a delete Music Assistant accepted while still
naming the item as its next ABORTS the pass -- no continuation across a
track advance, no retry of a refused item. A candidate that has vanished,
slid into the buffer or become the item MA names as next is SKIPPED, which
is not evidence of anything: MA can commit its next item to the player
while that item is still beyond index_in_buffer, so the buffer alone does
not say what the player holds (a deleted next item can be requested,
answer 404, and send playback idle early). Running
out of count or time is an ordinary bounded exit, and the result says how
many positively stale candidates were left unreached (`remaining`,
`more_remaining`) so a caller can decide to continue -- in a NEW pass,
under a new lock acquisition, never by holding this one longer. None of
those trip the latch; only a protected-sequence violation, or a closing
read that cannot be completed after items were removed, does.

WHAT IS CAUGHT AND WHAT IS NOT. Operational failures become structured,
fail-closed results: Music Assistant transport (MAQueueError), the sessions
database (sqlite3.Error, OSError) and lock contention (StationMutationBusy).
A programming defect -- an AttributeError, a TypeError, an assertion -- is
NOT swallowed: it propagates, with the lock released on the way out, so a
bug cannot hide behind "the pass returned an error". A future caller may
fence the call site; this module will not fence itself.

WHO CALLS IT. queue_hygiene_triggers.py is the one automatic caller: the
observer's first stable playing reconcile of an attach episode and a
confirmed position regression each ask for ONE pass with these default
limits; a pass that reports more_remaining leaves the
rest for the next such event. The manual POST route (app.py, behind
MUSICBRAIN_QUEUE_HYGIENE_CONTROL) is the only other caller. There is
still no periodic scan and no continuation of any kind.

NEVER HOLD A SQLITE TRANSACTION WHILE HOLDING THE STATION LOCK; every read
here opens and closes its own connection.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

import autoplay_watch
import ma_queue
import media_ref
import program_audio
import program_tokens
import service_clock
import station_lock

logger = logging.getLogger("musicbrain")

# --- vocabulary ----------------------------------------------------------------

KIND_DJ = program_tokens.KIND_DJ
KIND_NEWS = program_tokens.KIND_NEWS

#: What classification concludes about one item's OWNERSHIP AND LIFECYCLE.
V_DELETE = "delete"        # positively ours, positively stale
V_PRESERVE = "preserve"    # ours and live, or not ours at all (music)
V_UNKNOWN = "unknown"      # route-shaped but unprovable: left alone

#: Where the item sits relative to the play head. Only "future" is eligible.
ZONE_FUTURE = "future"
ZONE_BUFFERED = "buffered"   # at or below index_in_buffer: the player owns it
ZONE_UNKNOWN = "unknown"     # buffer index not reported: nothing is eligible

#: What a dry run would do, and what a mutating pass tries to do.
ACT_WOULD_DELETE = "would_delete"
ACT_PRESERVE = "preserve"
ACT_LEAVE_UNKNOWN = "leave_unknown"
ACT_PROTECTED = "buffered_protected"

#: A STALE BUFFER INDEX (seen on a cast group). When a finite
#: Flow queue runs out, MA derives the cursor from the player's elapsed time
#: over the Flow log and drops it back to the Flow's first item, while
#: index_in_buffer -- reset only by a new load -- still names the last item
#: it streamed. Every already-aired item between the two then reads as
#: player-owned. Deleting one is still forbidden (the buffer is MA's word),
#: but calling that "no candidates" would end the episode and leave the
#: spent items owed to nobody. Spent program items held ONLY because the buffer
#: index reaches past the head's own successor are a position MA has not
#: finished reporting, so the pass says so and the cleanup stays owed
#: (queue_hygiene_triggers.POSITION_UNAVAILABLE); the next pass after the
#: re-open -- a new load, the buffer at the head again -- removes them. The
#: head's own successor is excluded: MA preloads it in ordinary playback.
REASON_STALE_BUFFER = "stale_buffer_index"


def stale_buffer_held(classified: list[dict[str, Any]],
                      current_position: int, index_in_buffer: Any) -> int:
    """How many spent program items are held only by a buffer index that
    reaches past the head's successor (0 in ordinary playback)."""
    if (not isinstance(index_in_buffer, int) or isinstance(index_in_buffer, bool)
            or index_in_buffer <= current_position + 1):
        return 0
    return sum(1 for r in classified
               if r["action"] == ACT_PROTECTED
               and r["position"] > current_position + 1)

#: WHY a pass was allowed to run at all -- the two policies, deliberately
#: distinct. A rewind is not a cleanup preference: it is a lifecycle fault
#: in which items the station has ALREADY AIRED are in the future again,
#: and leaving them there makes the product re-air spent programming and
#: hand the scheduler a break as "next music". So the optional setting
#: governs ROUTINE cleanup only, and a confirmed regression reconciles
#: ownership regardless of it. Every OTHER gate is identical in both
#: policies -- latch, authority, lock, exclusions, gap, playing state,
#: buffer, positive ownership, positive staleness, the serving belt and
#: the protected-sequence check. Mandatory buys exactly one thing: the
#: permission gate is not asked.
POLICY_ROUTINE = "routine"            # the operator's playback.queue_hygiene
POLICY_MANDATORY = "mandatory"        # a confirmed queue-position regression

#: Ownership bases (why we believe the token is ours).
OWN_DJ_ROW = "dj_row"
OWN_DJ_LEDGER = "dj_ledger"
OWN_NEWS_ROW = "news_row"
OWN_NEWS_LEDGER = "news_ledger"

#: DJ lifecycle vocabulary, restated from dj_engine so a change there is a
#: conscious change here (pinned by test).
DJ_TERMINAL_STATES = ("completed", "missed", "revoked", "failed")
DJ_LIVE_STATES = ("planned", "rendering", "ready", "queued", "airing")

NEWS_STALE_STATES = ("expired", "failed")
NEWS_LIVE_STATES = ("discovered", "downloading")

_TOKEN_RE = re.compile(r"^[a-f0-9]{32}$")

#: Queue states in which a pass may mutate. Deliberately "playing" only:
#: the automatic triggers fire on a playing queue, index_in_buffer is
#: meaningful there, and anything else is a state this engine has no
#: evidence for.
SUPPORTED_STATES = ("playing",)

# --- bounds. Named, conservative ---------------------------------------------
#
# THE LOCK IS THE BUDGET. A pass holds the station mutation lock, and the
# two other holders are user-visible: Start Radio (station_radio) and a
# refill (station_refill) both acquire it with a 30 s timeout and REFUSE
# rather than write when it does not come free. So a pass may never hold it
# long enough for a person to feel it. Per attempted delete the pass makes
# nine small calls (queue_state, a one-item anchor page, a 17-item window,
# queue_state and anchor again as the last look, the delete, then
# queue_state, anchor and window again): on the LAN each is a few
# milliseconds, so 25 deletes are ~1-3 s of lock time plus one
# complete read at each end (tens of ms and a few MB per 500-item page).
# Five seconds covers that with room and stays far below the waiters'
# timeout; a stalled Music Assistant call is bounded by MA_TIMEOUT_S and
# surfaces as an abort. The backlog is cleared over several passes on
# purpose.
MAX_DELETES_PER_PASS = 25
PASS_TIME_BUDGET_S = 5.0
#: Belt against a trigger that fires repeatedly (a restart loop, a rewind
#: storm): two mutating passes are never closer than this, measured from
#: the moment a pass was about to attempt its first delete (stamped just
#: before that delete's last look), persisted across restarts.
#: One minute, not ten: this is a storm belt, not a schedule -- at most
#: MAX_DELETES_PER_PASS removals a minute -- and a bounded continuation
#: must be able to finish a backlog of a hundred items in minutes.
MIN_PASS_GAP_S = 60.0
#: Items read either side of a candidate's last known list position when
#: revalidating it. Positions only drift when something is inserted or
#: removed NEARER the head than the candidate (a NEXT insertion, a
#: listener's edit) -- rare within a pass, and a drift beyond the window
#: simply costs one complete read that refreshes every remaining hint.
LOCATE_WINDOW = 8
#: The station mutation lock is TRIED, never waited for. Hygiene is the
#: lowest-priority writer there is; a refill or Start Radio in flight simply
#: means "not now".
LOCK_WAIT_S = 0.0

#: Diagnostic lists persisted with a tripped latch are capped so a latch
#: record can never become a queue snapshot.
DIAG_ID_CAP = 50
#: Hard stop for the closing whole-queue read: defensive against a pager
#: that never returns a short page, and far above any realistic queue.
#: Hitting it makes the closing read
#: "unreadable", which trips the latch -- so it must never be reachable by
#: an ordinary queue.
WHOLE_QUEUE_CAP = 50_000
#: A future longer than this is read as a PREFIX (see _read_prefix): only
#: as far from the head as it takes to find one pass's worth of removable
#: items. Reading and re-reading several thousand items -- tens of
#: megabytes from Music Assistant, twice a pass -- to remove the 25 nearest
#: the head is what made a large backlog cost minutes of station lock.
#: Below it nothing changes: the whole future is read, as always.
LARGE_FUTURE = 2000
#: Items per page of a prefix read (Music Assistant's own page size).
PREFIX_PAGE = 500
#: How many removable items a prefix read looks for beyond the pass's
#: delete limit, so the ones a pass must hold back (the item Music
#: Assistant names as next, one that slid into the buffer) do not leave it
#: short.
PREFIX_SPARE = 8
#: Extra items the closing check of a prefix pass reads past the prefix,
#: so an insertion made during the pass does not push a protected item out
#: of view (if one is out of view anyway, the whole queue is read).
PREFIX_CLOSING_MARGIN = 64

# --- persistent safety latch (sessions.db `meta`) --------------------------------

#: JSON: {tripped_at, reason, queue_id, pass_id, detail}. Absent = clear.
LATCH_KEY = "queue_hygiene:latch"
#: ISO stamp of the last pass that attempted a delete. Absent = never.
LAST_PASS_KEY = "queue_hygiene:last_pass_at"

#: Latch reasons.
LATCH_PROTECTED_VIOLATED = "protected_sequence_violated"
LATCH_CLOSING_UNREADABLE = "closing_read_unreadable"
LATCH_UNREADABLE = "latch_unreadable"   # synthetic: the row could not be read


@dataclass(frozen=True)
class Limits:
    max_deletes: int = MAX_DELETES_PER_PASS
    time_budget_s: float = PASS_TIME_BUDGET_S
    min_gap_s: float = MIN_PASS_GAP_S
    lock_wait_s: float = LOCK_WAIT_S


def _connect(db_path=None):
    import playback
    playback.ensure_sessions_schema(db_path)
    return playback._connect(db_path)


def _iso(now: datetime | None = None) -> str:
    return (now or datetime.now()).replace(microsecond=0).isoformat()


def _meta_get(key: str, db_path=None) -> str | None:
    c = _connect(db_path)
    try:
        row = c.execute("SELECT value FROM meta WHERE key = ?",
                        (key,)).fetchone()
    finally:
        c.close()
    return None if row is None else row[0]


def _meta_set(key: str, value: str | None, db_path=None) -> None:
    c = _connect(db_path)
    try:
        if value is None:
            c.execute("DELETE FROM meta WHERE key = ?", (key,))
        else:
            c.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                      (key, value))
        c.commit()
    finally:
        c.close()


def latch_state(db_path=None) -> dict[str, Any] | None:
    """The tripped latch record, or None when the latch is CLEAR.

    Fails CLOSED: a latch that cannot be read reports itself as tripped
    (reason LATCH_UNREADABLE), because "I could not check whether mutation
    is still believed safe" must never read as "it is"."""
    try:
        raw = _meta_get(LATCH_KEY, db_path)
    except (sqlite3.Error, OSError) as exc:      # fail closed
        logger.warning("queue hygiene latch unreadable: %s", exc)
        return {"reason": LATCH_UNREADABLE, "error": str(exc)[:200]}
    if raw is None:
        return None
    try:
        rec = json.loads(raw)
    except (TypeError, ValueError):
        rec = None
    if not isinstance(rec, dict):
        # A corrupt latch row is still a latch row: someone tripped it.
        return {"reason": LATCH_UNREADABLE, "raw": str(raw)[:200]}
    return rec


def trip_latch(reason: str, *, queue_id: str, pass_id: str,
               detail: dict[str, Any] | None = None,
               now: datetime | None = None, db_path=None) -> dict[str, Any]:
    """Disable all future mutation until an operator clears the latch.

    The record keeps exactly what an operator needs to decide whether to
    re-arm: when, why, which queue and pass, and -- for a protected-sequence
    violation -- WHICH ids went missing or moved, capped, plus what this
    pass itself removed, so the known false positive (a listener deleting a
    song mid-pass) can be told apart from damage. No titles, no URIs, no
    queue snapshot."""
    rec = {"tripped_at": _iso(now), "reason": reason, "queue_id": queue_id,
           "pass_id": pass_id, "detail": dict(detail or {})}
    try:
        _meta_set(LATCH_KEY, json.dumps(rec, sort_keys=True), db_path)
    except (sqlite3.Error, OSError):
        # The pass has already stopped; the danger is a FUTURE pass. Log
        # loudly. latch_state fails closed on an unreadable row, but a row
        # that was never written is simply absent -- so this is the one
        # gap, and it is reported as such.
        logger.error("queue hygiene: latch trip could not be persisted "
                     "(reason=%s queue=%s)", reason, queue_id, exc_info=True)
    logger.error("queue_hygiene_latch_tripped reason=%s queue=%s pass=%s %s",
                 reason, queue_id, pass_id[:8], json.dumps(detail or {},
                                                            sort_keys=True))
    return rec


def clear_latch(db_path=None) -> bool:
    """Re-arm: an EXPLICIT operator (or test) action. Never called by the
    engine, never on restart. Returns whether a latch was cleared."""
    was = latch_state(db_path) is not None
    _meta_set(LATCH_KEY, None, db_path)
    if was:
        logger.warning("queue_hygiene_latch_cleared")
    return was


def _last_pass_at(db_path=None) -> datetime | None:
    try:
        raw = _meta_get(LAST_PASS_KEY, db_path)
        return datetime.fromisoformat(raw) if raw else None
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return None


def _note_pass(now: datetime, db_path=None) -> None:
    _meta_set(LAST_PASS_KEY, _iso(now), db_path)


# --- lookups (Parlorwave's own durable state; injectable) ------------------------

def classification_context(deps: dict[str, Any] | None = None,
                           db_path=None) -> dict[str, Callable]:
    """THE PUBLIC, READ-ONLY HALF OF THIS ENGINE.

    Ownership and lifecycle are one question with one answer, and two
    consumers need it: this module, deciding whether it may remove an item,
    and presentation, deciding what to call one. The second must not restate
    the first -- a drawer that decided "spent" by its own rules would be a
    second classifier, free to drift from the one that deletes.

    So the pair `classification_context` + `classify_item` is published, and
    it is ALL that is published of the engine. Building a context reads
    nothing: it resolves the six questions classification may ask into
    callables (lazily, so this module still imports neither the DJ engine
    nor the newsroom at load time), and every one of them is a read of
    Parlorwave's own durable state. Nothing here can queue, delete,
    terminalize, retire, latch, or reach Music Assistant at all, and a
    caller holding a context has no route to any of those.

    Build ONE context for a batch of items and reuse it: the I/O is in the
    lookups, which classify_item calls only for an item whose URI carries a
    program route, and never for music.

    `deps` takes the same `*_fn` seams the engine's own callers inject.
    """
    return _lookups(deps or {}, db_path)


def _lookups(deps: dict[str, Any], db_path) -> dict[str, Callable]:
    """The six questions classification may ask, resolved lazily so this
    module does not import the DJ engine or the newsroom at load time.

    The engine's own half calls this directly; everything outside the
    engine goes through `classification_context`, which is the same thing
    under the name that says it is public and that it reads."""
    def dj_row(token):
        import dj_engine
        return dj_engine.get_break(token, db_path)

    def news_row(token):
        import news_bulletins
        return news_bulletins.get_bulletin(token, db_path)

    def dj_gate(token):
        import dj_engine
        return dj_engine.audio_available(token, db_path)

    def news_gate(token):
        import news_bulletins
        return news_bulletins.audio_available(token, db_path)

    def locked(token):
        import news_schedule
        return bool(news_schedule.bulletin_locked(token)[0])

    return {
        "dj_row": deps.get("dj_row_fn") or dj_row,
        "news_row": deps.get("news_row_fn") or news_row,
        "retired_kind": deps.get("retired_kind_fn")
        or (lambda t: program_tokens.retired_kind(t, db_path)),
        "dj_gate": deps.get("dj_gate_fn") or dj_gate,
        "news_gate": deps.get("news_gate_fn") or news_gate,
        "locked": deps.get("locked_fn") or locked,
    }


#: Tokens per IN (...) list when the planning classification asks the
#: database about a whole queue at once (far below SQLite's variable cap).
BULK_CHUNK = 400


def _bulk_facts(future: list[dict[str, Any]], db_path) -> dict[str, Any]:
    """What the sessions database says about EVERY program token in
    `future`, read on ONE connection: which tokens have a dj_breaks row,
    which have a news_bulletins row, and the retirement kind of each
    retired one.

    WHY. Classification asks two or three questions per program item, and
    each answer used to be its own connection. That is nothing for the
    dozens of items an ordinary future holds, and it is the whole pass on
    a queue whose restarted history holds thousands of spent ones: on the
    install that showed it, 4,450 of them took longer to sort than the
    pass was allowed to run, so no pass ever reached its first delete.

    Raises sqlite3.Error / OSError like every other read here."""
    dj: list[str] = []
    news: list[str] = []
    for item in future:
        kind, token = media_ref.programming_ref(item_uri(item))
        if kind and _TOKEN_RE.match(token or ""):
            (dj if kind == "break" else news).append(token)
    facts: dict[str, Any] = {"dj_rows": set(), "news_rows": set(),
                             "retired": {}}
    if not dj and not news:
        return facts
    c = _connect(db_path)
    try:
        def ask(sql: str, tokens: list[str]):
            for i in range(0, len(tokens), BULK_CHUNK):
                chunk = tokens[i:i + BULK_CHUNK]
                marks = ",".join("?" * len(chunk))
                yield from c.execute(sql.format(marks), chunk)
        facts["dj_rows"] = {r[0] for r in ask(
            "SELECT token FROM dj_breaks WHERE token IN ({})", dj)}
        facts["news_rows"] = {r[0] for r in ask(
            "SELECT token FROM news_bulletins WHERE token IN ({})", news)}
        facts["retired"] = {r[0]: r[1] for r in ask(
            "SELECT token, kind FROM retired_program_tokens "
            "WHERE token IN ({})", dj + news)}
    finally:
        c.close()
    return facts


def _planning_lookups(lookups: dict[str, Callable], future: list[dict[str, Any]],
                      deps: dict[str, Any], db_path) -> dict[str, Callable]:
    """`lookups`, answering from one bulk read where that is exact.

    FOR THE PLANNING CLASSIFICATION ONLY -- the one that sorts the whole
    future into candidates. A token with no row is answered "no row"
    without a query; a token WITH a row is still read through the ordinary
    per-token function, so the row's shape and meaning have one source;
    the ledger is answered from the bulk read. Every delete is still
    re-proven, one item at a time, through the LIVE lookups and the
    serving gate (see _mutate), so a fact that changed after the bulk read
    can delay a removal to the next pass and can never cause one.

    An injected lookup (`dj_row_fn`, `news_row_fn`, `retired_kind_fn`) is
    the caller's own source of truth and is left exactly as it is."""
    bulk_dj = "dj_row_fn" not in deps
    bulk_news = "news_row_fn" not in deps
    bulk_ledger = "retired_kind_fn" not in deps
    if not (bulk_dj or bulk_news or bulk_ledger):
        return lookups
    facts = _bulk_facts(future, db_path)
    out = dict(lookups)
    if bulk_dj:
        out["dj_row"] = lambda t: (lookups["dj_row"](t)
                                   if t in facts["dj_rows"] else None)
    if bulk_news:
        out["news_row"] = lambda t: (lookups["news_row"](t)
                                     if t in facts["news_rows"] else None)
    if bulk_ledger:
        out["retired_kind"] = lambda t: facts["retired"].get(t)
    return out


GATE_LIVE = "live"
GATE_RETIRED = "retired"
GATE_UNKNOWN = "unknown"


def gate_verdict(result: Any) -> str:
    """Translate an audio_available() answer into the three words that
    matter here. 200 + the tombstone asset, or 410 (known token, asset
    missing), is RETIRED; 200 with anything else is LIVE audio; everything
    else (404, garbage) is UNKNOWN. Live and unknown both stop a delete."""
    try:
        status, path = result
    except (TypeError, ValueError):
        return GATE_UNKNOWN
    if status == 200:
        return GATE_RETIRED if program_audio.is_tombstone(path) else GATE_LIVE
    if status == 410:
        return GATE_RETIRED
    return GATE_UNKNOWN


# --- classification (ownership + lifecycle) --------------------------------------

def item_uri(item: dict[str, Any]) -> str:
    media = item.get("media_item") if isinstance(item.get("media_item"),
                                                  dict) else {}
    return str(media.get("uri") or "")


#: A malformed item (a nested field that is truthy but not a dict) is the
#: only way the label can fail, and an unlabelled item is still a fully
#: protected item -- so this is caught NARROWLY, by exception type. The
#: module's "no broad except" rule is a real invariant, pinned by test:
#: an operational failure must be _OPERATIONAL and a defect must propagate.
_LABEL_ERRORS = (AttributeError, TypeError, ValueError)


def _provenance(item: dict[str, Any]) -> str:
    """Which family a NON-program item belongs to, as a bare word.

    Reporting only. This label never decides anything: an item with no
    program route is protected because it has no program route, whatever
    word lands here."""
    try:
        import source_capabilities
        return str(source_capabilities.item_provenance(item) or "unknown")
    except _LABEL_ERRORS:
        return "unknown"


def _news_beyond_age(row: dict[str, Any]) -> bool | None:
    """True/False when the row's date is readable, None when it is not.
    The number is the planner's, read through news_bulletins so the three
    users of it cannot drift."""
    import news_bulletins
    published = row.get("published_at")
    if news_bulletins._age_minutes(published) is None:
        return None
    return bool(news_bulletins._beyond_bulletin_age(published))


def classify_item(item: dict[str, Any], *, queue_id: str,
                  lookups: dict[str, Callable]) -> dict[str, Any]:
    """Ownership and lifecycle for ONE queue item. No position here -- see
    classify_future for the buffer zone.

    Returns {queue_item_id, kind, token, verdict, reason, ownership,
    lifecycle}. Nothing about the item but its id and (for a route-shaped
    URI) its kind and token is kept."""
    qid = str(item.get("queue_item_id") or "")
    out = {"queue_item_id": qid, "kind": "", "token": "",
           "verdict": V_PRESERVE, "reason": "music_or_provider",
           "ownership": "", "lifecycle": "", "provenance": ""}
    kind_raw, token = media_ref.programming_ref(item_uri(item))
    if not kind_raw:
        # Not ours: the customer's music, a manual add, a request, or the
        # provider's own pick. It can never become a candidate, and the
        # only thing kept about it is which of those families it belongs
        # to -- so a recovery can SAY what it preserved. Music Assistant
        # exposes no "this was asked for by hand" marker, so a manual add
        # and a refill both read as local_owned_music; both are protected
        # by the same rule, which is the rule that matters.
        out["provenance"] = _provenance(item)
        return out
    kind = KIND_DJ if kind_raw == "break" else KIND_NEWS
    out["kind"] = kind
    if not _TOKEN_RE.match(token or ""):
        out.update(verdict=V_UNKNOWN, reason="malformed_token", token="")
        return out
    out["token"] = token
    if kind == KIND_DJ:
        return _classify_dj(out, token, queue_id, lookups)
    return _classify_news(out, token, lookups)


def _classify_dj(out, token, queue_id, lookups):
    row = lookups["dj_row"](token)
    if row is not None:
        state = str(row.get("state") or "")
        if str(row.get("queue_id") or "") != queue_id:
            # A real break of ours -- on some other queue. Not this pass's
            # to judge; ambiguity is preserved, not resolved.
            out.update(verdict=V_PRESERVE, reason="dj_queue_mismatch",
                       ownership=OWN_DJ_ROW, lifecycle=state)
            return out
        if state in DJ_TERMINAL_STATES:
            out.update(verdict=V_DELETE, reason=f"dj_terminal:{state}",
                       ownership=OWN_DJ_ROW, lifecycle=state)
            return out
        if state in DJ_LIVE_STATES:
            out.update(verdict=V_PRESERVE, reason=f"dj_live:{state}",
                       ownership=OWN_DJ_ROW, lifecycle=state)
            return out
        out.update(verdict=V_PRESERVE, reason="dj_unknown_state",
                   ownership=OWN_DJ_ROW, lifecycle=state)
        return out
    retired = lookups["retired_kind"](token)
    if retired == KIND_DJ:
        out.update(verdict=V_DELETE, reason="dj_retired_ledger",
                   ownership=OWN_DJ_LEDGER, lifecycle="retired")
    elif retired is not None:
        out.update(verdict=V_UNKNOWN, reason="ledger_kind_mismatch",
                   lifecycle="retired")
    else:
        out.update(verdict=V_UNKNOWN, reason="unknown_token")
    return out


def _classify_news(out, token, lookups):
    # THE ABSOLUTE VETO comes first: a bulletin the schedule has committed
    # to air (queued, intro airing, bulletin airing) is untouchable whatever
    # its row says, because its URL is about to be requested.
    if lookups["locked"](token):
        out.update(verdict=V_PRESERVE, reason="bulletin_locked",
                   ownership=OWN_NEWS_ROW, lifecycle="locked")
        return out
    row = lookups["news_row"](token)
    retired = lookups["retired_kind"](token)
    if row is not None:
        state = str(row.get("state") or "")
        if state in NEWS_STALE_STATES:
            out.update(verdict=V_DELETE, reason=f"news_{state}",
                       ownership=OWN_NEWS_ROW, lifecycle=state)
            return out
        if state == "cached":
            if retired == KIND_NEWS:
                # Spent beats cached (news_bulletins.audio_available): the
                # row is retention history, the ledger says it aired.
                out.update(verdict=V_DELETE, reason="news_cached_retired",
                           ownership=OWN_NEWS_LEDGER, lifecycle="cached")
                return out
            beyond = _news_beyond_age(row)
            if beyond is True and \
                    gate_verdict(lookups["news_gate"](token)) == GATE_RETIRED:
                out.update(verdict=V_DELETE, reason="news_cached_stale",
                           ownership=OWN_NEWS_ROW, lifecycle="cached")
                return out
            out.update(verdict=V_PRESERVE,
                       reason=("news_cached_fresh" if beyond is False
                               else "news_cached_undated"),
                       ownership=OWN_NEWS_ROW, lifecycle="cached")
            return out
        if state in NEWS_LIVE_STATES:
            out.update(verdict=V_PRESERVE, reason=f"news_live:{state}",
                       ownership=OWN_NEWS_ROW, lifecycle=state)
            return out
        out.update(verdict=V_PRESERVE, reason="news_unknown_state",
                   ownership=OWN_NEWS_ROW, lifecycle=state)
        return out
    if retired == KIND_NEWS:
        out.update(verdict=V_DELETE, reason="news_retired_ledger",
                   ownership=OWN_NEWS_LEDGER, lifecycle="retired")
    elif retired is not None:
        out.update(verdict=V_UNKNOWN, reason="ledger_kind_mismatch",
                   lifecycle="retired")
    else:
        out.update(verdict=V_UNKNOWN, reason="unknown_token")
    return out


def _zone(position: int, index_in_buffer: Any) -> str:
    if not isinstance(index_in_buffer, int) or isinstance(index_in_buffer, bool):
        return ZONE_UNKNOWN
    return ZONE_FUTURE if position > index_in_buffer else ZONE_BUFFERED


def _action(verdict: str, zone: str) -> str:
    if verdict == V_DELETE:
        return ACT_WOULD_DELETE if zone == ZONE_FUTURE else ACT_PROTECTED
    return ACT_LEAVE_UNKNOWN if verdict == V_UNKNOWN else ACT_PRESERVE


def classify_future(future: list[dict[str, Any]], *, queue_id: str,
                    current_position: int, index_in_buffer: Any,
                    lookups: dict[str, Callable]) -> list[dict[str, Any]]:
    """Every future item, in queue order, with its absolute list position
    (current_position + 1 + offset), its buffer zone and its action."""
    out = []
    for offset, item in enumerate(future):
        rec = classify_item(item, queue_id=queue_id, lookups=lookups)
        pos = current_position + 1 + offset
        zone = _zone(pos, index_in_buffer)
        rec.update(position=pos, offset=offset, zone=zone,
                   action=_action(rec["verdict"], zone))
        out.append(rec)
    return out


def summarize(classified: list[dict[str, Any]]) -> dict[str, int]:
    counts = {ACT_WOULD_DELETE: 0, ACT_PRESERVE: 0, ACT_LEAVE_UNKNOWN: 0,
              ACT_PROTECTED: 0, "music_or_provider": 0, "program": 0}
    for rec in classified:
        counts[rec["action"]] += 1
        if rec["kind"]:
            counts["program"] += 1
        else:
            counts["music_or_provider"] += 1
    return counts


def preserved_families(classified: list[dict[str, Any]]) -> dict[str, int]:
    """How many NON-program future items each family contributed, so a
    recovery report can name what it protected without a queue dump."""
    out: dict[str, int] = {}
    for rec in classified:
        if rec["kind"]:
            continue
        fam = rec.get("provenance") or "unknown"
        out[fam] = out.get(fam, 0) + 1
    return out


def retained_program_reasons(classified: list[dict[str, Any]]) -> dict[str, int]:
    """Reasons why program items were retained rather than deleted."""
    out: dict[str, int] = {}
    for rec in classified:
        if not rec.get("kind"):
            continue
        if rec.get("action") == ACT_WOULD_DELETE:
            continue
        reason = str(rec.get("reason") or "unknown")
        out[reason] = out.get(reason, 0) + 1
    return out



# --- the protected-sequence invariant ---------------------------------------------

def check_subsequence(protected: list[str], observed: list[str]
                      ) -> dict[str, Any]:
    """Is `protected` a subsequence of `observed`, in identical relative
    order? Appends, insertions and removals of OTHER ids are all fine.

    Returns {ok, missing, reordered}: `missing` are protected ids absent
    from `observed` entirely; `reordered` are present ids that appear
    earlier than an id that preceded them in `protected` (each descent is
    named once)."""
    where = {qid: i for i, qid in enumerate(observed)}
    missing = [p for p in protected if p not in where]
    reordered: list[str] = []
    high = -1
    for p in protected:
        if p not in where:
            continue
        idx = where[p]
        if idx < high:
            reordered.append(p)
        else:
            high = idx
    return {"ok": not missing and not reordered, "missing": missing,
            "reordered": reordered}


# --- queue reads (ma_queue is the only transport) -------------------------------
#
# FOUR SHAPES OF READ, each as small as the fact it proves:
#
#   _read              the complete FUTURE: the snapshot, and the fallback
#                      when a candidate has drifted out of its window
#   _probe             queue_state + a ONE-item page at current_index: head
#                      identity, both indexes, state, and proof that
#                      current_index is still the head's list position
#   _locate            a (2 * LOCATE_WINDOW + 1)-item page around a
#                      candidate's last known position
#   _read_whole_queue  every id in the queue, history included: the closing
#                      invariant, and the only read that can prove a
#                      deleted id is gone from EVERYWHERE
#
# and, for a future longer than LARGE_FUTURE only, two more that stand in
# for the first and the last: _read_prefix (the nearest part of the future,
# as far as one pass's worth of removable items) and _read_span (that same
# stretch again, for the closing check).
#
# `offset` is a LIST POSITION and `limit` is honoured exactly (see
# ma_queue), which is what makes the two small shapes sound: an item found at
# page index i of a page requested at offset o sits at list position o + i.
# Every read counts itself in res["reads"] so a test can pin the cost.

_OPERATIONAL = (ma_queue.MAQueueError, sqlite3.Error, OSError)


def _items_fn(deps: dict[str, Any]) -> Callable:
    return deps.get("items_fn") or (
        lambda q, limit, offset: ma_queue.list_queue_items(
            q, limit=limit, offset=offset))


def _count(res: dict[str, Any] | None, kind: str, n: int = 1) -> None:
    if res is not None:
        res["reads"][kind] = res["reads"].get(kind, 0) + n


def _state(queue_id: str, deps: dict[str, Any]) -> dict[str, Any]:
    state_fn = deps.get("state_fn") or ma_queue.queue_state
    state = state_fn(queue_id) or {}
    head = (state.get("current_item") or {}).get("queue_item_id")
    # The item Music Assistant names as NEXT. MA can commit it to the player
    # while it is still beyond index_in_buffer, so no position check
    # protects it (see the last look in _mutate). None when MA names nothing.
    nxt = state.get("next_item")
    return {"head": head, "current_index": state.get("current_index"),
            "index_in_buffer": state.get("index_in_buffer"),
            "state": state.get("state"), "total": state.get("items"),
            "next": nxt.get("queue_item_id") if isinstance(nxt, dict) else None,
            # MA's Autoplay switch, read only (None when not reported): what
            # appended a spent tail, for autoplay_watch
            "autoplay": state.get("autoplay_enabled"),
            # MA's own end-of-queue flag (None when not reported): the one
            # thing the ended sweep acts on
            "ended": state.get("ended")}


def _read(queue_id: str, deps: dict[str, Any], res: dict[str, Any] | None = None,
          *, state: dict[str, Any] | None = None) -> tuple[dict | None, str]:
    """One COMPLETE read of the future: (evidence, '') or (None, reason).
    Evidence: {head, current_index, index_in_buffer, state, total,
    current_position, anchored, future, ids}. `state` is a queue state the
    caller read a moment ago for this same snapshot (_read_prefix, deciding
    the future was not one for it); it is used instead of reading again."""
    future_fn = deps.get("future_fn") or ma_queue.read_future_items
    if state is not None:
        ev = dict(state)
    else:
        try:
            ev = _state(queue_id, deps)
        except ma_queue.MAQueueError as exc:
            return None, f"state_unreadable:{str(exc)[:120]}"
        finally:
            _count(res, "state")
    if not ev["head"]:
        return None, "no_head_identity"
    try:
        read = future_fn(queue_id, ev["head"],
                         current_index=ev["current_index"],
                         total_items=ev["total"])
    except ma_queue.MAQueueError as exc:
        return None, f"future_unreadable:{str(exc)[:120]}"
    finally:
        _count(res, "full")
    if not read.get("complete"):
        return None, f"future_incomplete:{read.get('incomplete_reason') or ''}"
    future = list(read.get("future") or [])
    pos = read.get("current_position")
    ev.update(current_position=pos, future=future,
              ids=[str(it.get("queue_item_id") or "") for it in future],
              anchored=_same_int(ev["current_index"], pos))
    return ev, ""


def _probe(queue_id: str, deps: dict[str, Any], res: dict[str, Any] | None
           ) -> tuple[dict | None, str]:
    """The cheap revalidation: head identity, both indexes and state from
    queue_state, plus a one-item page at current_index that must return the
    head -- the same anchoring proof the complete read makes, for one item
    instead of the whole future."""
    try:
        ev = _state(queue_id, deps)
        _count(res, "state")
        if not ev["head"]:
            return None, "no_head_identity"
        cur = ev["current_index"]
        anchored = False
        if isinstance(cur, int) and not isinstance(cur, bool) and cur >= 0:
            page = _items_fn(deps)(queue_id, 1, cur)
            _count(res, "pages")
            anchored = bool(page) and page[0].get("queue_item_id") == ev["head"]
    except ma_queue.MAQueueError as exc:
        return None, f"probe_failed:{str(exc)[:120]}"
    ev["anchored"] = anchored
    return ev, ""


def _locate(queue_id: str, queue_item_id: str, hint: int,
            deps: dict[str, Any], res: dict[str, Any] | None
            ) -> tuple[int | None, dict[str, Any] | None]:
    """(list position, item) of one item near its last known position, or
    (None, None) when it is not within LOCATE_WINDOW of the hint. Raises
    MAQueueError; the caller decides what an unreadable page means."""
    start = max(0, int(hint) - LOCATE_WINDOW)
    page = _items_fn(deps)(queue_id, 2 * LOCATE_WINDOW + 1, start)
    _count(res, "pages")
    for i, it in enumerate(page):
        if it.get("queue_item_id") == queue_item_id:
            return start + i, it
    return None, None


def _large_future(ev: dict[str, Any]) -> bool:
    cur, total = ev.get("current_index"), ev.get("total")
    for v in (cur, total):
        if not isinstance(v, int) or isinstance(v, bool):
            return False
    return cur >= 0 and total - cur - 1 > LARGE_FUTURE


def _read_prefix(queue_id: str, deps: dict[str, Any], res: dict[str, Any],
                 *, lookups: dict[str, Callable], db_path, want: int
                 ) -> tuple[dict | None, str, list[dict[str, Any]],
                            dict | None]:
    """The NEAREST part of a very long future, read and classified page by
    page until it holds `want` removable items or the queue ends:
    (evidence, '', classified, None), or (None, reason, [], state) when
    this is not a future for a prefix read or the prefix cannot be
    anchored -- the caller then makes the ordinary complete read, from the
    queue state already read here when there is one.

    The evidence has the shape _read gives, with `future` and `ids` holding
    the prefix only, plus `prefix`: {"items", "end_reached"}. The prefix
    always starts at the item right after the head, so every position in
    it means what it means in a complete read.

    Anchoring is the probe's: queue_state names the head and its index,
    and a one-item page at that index must return the head. A queue whose
    index is not a list position (see _units_consistent) does not anchor
    and is read the old way."""
    try:
        ev = _state(queue_id, deps)
    except ma_queue.MAQueueError as exc:
        return None, f"state_unreadable:{str(exc)[:120]}", [], None
    finally:
        _count(res, "state")
    if not ev["head"]:
        return None, "no_head_identity", [], ev
    if not _large_future(ev):
        return None, "not_large", [], ev
    cur, buf = ev["current_index"], ev["index_in_buffer"]
    if not isinstance(buf, int) or isinstance(buf, bool):
        return None, "no_index_in_buffer", [], ev
    items_fn = _items_fn(deps)
    try:
        anchor = items_fn(queue_id, 1, cur)
        _count(res, "pages")
        if not anchor or anchor[0].get("queue_item_id") != ev["head"]:
            return None, "prefix_not_anchored", [], ev
        future: list[dict[str, Any]] = []
        classified: list[dict[str, Any]] = []
        found, end = 0, False
        while len(future) < WHOLE_QUEUE_CAP:
            offset = cur + 1 + len(future)
            chunk = items_fn(queue_id, PREFIX_PAGE, offset)
            _count(res, "pages")
            if not chunk:
                end = True
                break
            recs = classify_future(
                chunk, queue_id=queue_id, current_position=offset - 1,
                index_in_buffer=buf,
                lookups=_planning_lookups(lookups, chunk, deps, db_path))
            for rec in recs:
                rec["offset"] = rec["position"] - cur - 1
            future.extend(chunk)
            classified.extend(recs)
            found += sum(1 for r in recs if r["action"] == ACT_WOULD_DELETE)
            if len(chunk) < PREFIX_PAGE:
                end = True
                break
            if found >= want:
                break
    except ma_queue.MAQueueError as exc:
        return None, f"future_unreadable:{str(exc)[:120]}", [], ev
    ev.update(current_position=cur, future=future, anchored=True,
              ids=[str(it.get("queue_item_id") or "") for it in future],
              prefix={"items": len(future), "end_reached": end})
    return ev, "", classified, None


def _read_span(queue_id: str, deps: dict[str, Any], res: dict[str, Any],
               start: int, length: int) -> list[str] | None:
    """The ids of `length` items from list position `start`, in order, or
    None when they cannot be read -- the closing read of a prefix pass."""
    items_fn = _items_fn(deps)
    ids: list[str] = []
    try:
        while len(ids) < length:
            chunk = items_fn(queue_id, min(PREFIX_PAGE, length - len(ids)),
                             start + len(ids))
            _count(res, "pages")
            if not chunk:
                break
            ids.extend(str(it.get("queue_item_id") or "") for it in chunk)
    except ma_queue.MAQueueError:
        return None
    return ids


def _read_whole_queue(queue_id: str, deps: dict[str, Any], *,
                      res: dict[str, Any] | None = None,
                      page: int = 500) -> list[str] | None:
    """Every queue_item_id in the queue, history included, in order -- the
    closing-check read. Explicit limit on every page (MA truncates a
    limit-less read at 500 in silence). None when it cannot be completed."""
    items_fn = _items_fn(deps)
    ids: list[str] = []
    offset = 0
    _count(res, "full")
    try:
        while offset < WHOLE_QUEUE_CAP:
            chunk = items_fn(queue_id, page, offset)
            if not chunk:
                return ids
            ids.extend(str(it.get("queue_item_id") or "") for it in chunk)
            offset += len(chunk)
            if len(chunk) < page:
                return ids
    except ma_queue.MAQueueError as exc:
        logger.warning("queue hygiene: closing read failed on %s: %s",
                       queue_id, exc)
        return None
    return None


def _same_int(a: Any, b: Any) -> bool:
    return (isinstance(a, int) and not isinstance(a, bool)
            and isinstance(b, int) and not isinstance(b, bool) and a == b)


def _units_consistent(ev: dict[str, Any]) -> bool:
    """index_in_buffer is compared with LIST positions, which is only sound
    while MA's current_index IS the head's list position -- unproven in
    general (ma_queue.read_future_items), so proven per read here."""
    return bool(ev.get("anchored"))


# --- authority and exclusions -----------------------------------------------------

def _default_authority(queue_id: str) -> str:
    """Why this queue is Parlorwave's to act on: the active station's queue
    ('station'), or a queue with an active playback attachment ('session').
    Empty = not ours, and so is an unreadable store."""
    try:
        import station_store
        st = station_store.get_active_station()
        if st and str(st.get("queue_id") or "") == queue_id:
            return "station"
        import playback
        if playback.get_active_for_queue(queue_id):
            return "session"
    except (sqlite3.Error, OSError):
        pass
    return ""


def _prior_attachment(queue_id: str,
                      db_path: Path | None = None) -> tuple[bool, dict[str, Any] | None]:
    """Check whether this queue has proven prior Parlorwave ownership/attachment:
    either a prior session in sessions.db, a prior/active station in station_store,
    or a record in queue_ownership."""
    if not queue_id:
        return False, None
    try:
        import playback
        playback.ensure_sessions_schema(db_path)
        c = playback._connect(db_path)
        try:
            row = c.execute(
                f"SELECT {', '.join(playback._SESSION_COLS)} FROM sessions "
                "WHERE queue_id = ? ORDER BY started_at DESC LIMIT 1",
                (queue_id,)
            ).fetchone()
            if row:
                return True, playback._session_dict(row)
        finally:
            c.close()
    except (sqlite3.Error, OSError):
        pass
    try:
        import station_store
        st = station_store.get_active_station(db_path=db_path)
        if st and str(st.get("queue_id") or "") == queue_id:
            return True, {"queue_id": queue_id,
                          "player": (st.get("program") or {}).get("target", {}).get("entity_id")}
    except (sqlite3.Error, OSError):
        pass
    try:
        import queue_ownership
        rec = queue_ownership.get_record(queue_id, db_path=db_path)
        if rec and rec.get("state") in (queue_ownership.OWNED, queue_ownership.UNVERIFIED,
                                        queue_ownership.CONTESTED, queue_ownership.RELEASED):
            return True, {"queue_id": queue_id, "player": ""}
    except (sqlite3.Error, OSError):
        pass
    return False, None


def _check_recovery_authority(queue_id: str,
                             recovery_evidence: dict[str, Any] | None = None,
                             db_path: Path | None = None) -> tuple[bool, str]:
    """Recovery-only authority gate: allows a post-quiet recovery pass (quiet_recovery
    or position_regressed after a long quiet stretch) to proceed without an active
    playback session, but ONLY when independent authoritative evidence proves this queue
    and player belong to Parlorwave and are actually playing."""
    if not queue_id:
        return False, "no_queue_id"
    if not recovery_evidence or not isinstance(recovery_evidence, dict):
        return False, "no_recovery_evidence"

    # 1. Trigger must be an explicit recovery trigger
    trigger = str(recovery_evidence.get("trigger") or "")
    if trigger not in ("quiet_recovery", "position_regressed"):
        return False, "not_recovery_trigger"

    # If trigger is position_regressed, it must have quiet-recovery evidence
    if trigger == "position_regressed" and not (
            recovery_evidence.get("after_quiet")
            or recovery_evidence.get("quiet_recovery")
            or (recovery_evidence.get("quiet_s") is not None and recovery_evidence.get("quiet_s") >= 120.0)):
        return False, "not_after_quiet"

    # 2. Target queue must match the queue being observed
    ev_queue = str(recovery_evidence.get("queue_id") or "").strip()
    if not ev_queue or ev_queue != queue_id:
        return False, "queue_mismatch"

    # 3. Player/queue must actually be playing
    if recovery_evidence.get("state") != "playing":
        return False, "not_playing"

    # 4. Observer worker must be authoritative for playback feeding
    if not recovery_evidence.get("feeding"):
        return False, "observer_not_feeding"

    # 5. Prior Parlorwave ownership/attachment proof
    has_prior, prior_rec = _prior_attachment(queue_id, db_path=db_path)
    if not has_prior:
        return False, "no_prior_ownership"

    # 6. Player identity match if specified
    ev_player = str(recovery_evidence.get("player_id") or "").strip()
    prior_player = str((prior_rec or {}).get("player") or "").strip()
    if ev_player and prior_player:
        if ev_player != prior_player and ev_player != queue_id and prior_player != queue_id:
            return False, "player_mismatch"

    return True, "recovery_authoritative"


def _default_exclusion(queue_id: str) -> str:
    """A reason mutation must wait, or ''. A pending refill batch means the
    refill path's pre-tail proof is live and a deletion near the tail could
    invalidate it (a duplicate or refused append is worse than a stale
    item); a preparing station means an external queue rewrite may be in
    flight. Unreadable state is an exclusion, not a permission."""
    try:
        import station_store
        if station_store.get_preparing_station() is not None:
            return "start_radio_in_flight"
        st = station_store.get_active_station()
        if st and st.get("station_id") and \
                station_store.get_pending_batch(st["station_id"]) is not None:
            return "refill_pending"
    except (sqlite3.Error, OSError) as exc:
        return f"station_state_unreadable:{str(exc)[:80]}"
    return ""


@contextmanager
def _default_lock(timeout: float):
    with station_lock.station_mutation(timeout=timeout):
        yield


# --- the pass -----------------------------------------------------------------------

def _result(queue_id: str, pass_id: str, mode: str) -> dict[str, Any]:
    return {"pass_id": pass_id, "queue_id": queue_id, "mode": mode,
            "policy": POLICY_ROUTINE, "permission_bypassed": False,
            "gap_waived": False,
            "outcome": "", "reason": "", "authority": "",
            "ordinary_authority": "", "recovery_only_authority": False,
            "recovery_authoritative": False, "recovery_reason": "",
            "recovery_evidence": None,
            "preconditions": {}, "snapshot": None,
            "candidates": 0, "protected_count": 0, "watched_count": 0,
            "preserved": {}, "retained_reasons": {},
            "deleted": [], "unconfirmed": [], "skipped": [], "attempted": 0,
            "remaining": 0, "more_remaining": False,
            "watched_anomalies": None,
            "latch_tripped": False, "counts": {}, "classified": [],
            "reads": {"state": 0, "pages": 0, "full": 0},
            # seconds, by phase, for a pass that got that far: snapshot_s
            # (reading the queue), sorting_s (classifying the future),
            # deletes_s (the delete loop, every re-proof included) and
            # closing_s (the whole-queue check after a removal)
            "timings": {},
            "lock_held_s": 0.0, "elapsed_s": 0.0}


def dry_run(queue_id: str, *, db_path=None, deps: dict[str, Any] | None = None
            ) -> dict[str, Any]:
    """Classify the live future of a queue and report what a mutating pass
    WOULD do. Performs no delete, takes no lock, writes nothing. The
    preconditions are evaluated and reported, never enforced."""
    return run_pass(queue_id, dry_run=True, db_path=db_path, deps=deps)


def run_pass(queue_id: str, *, dry_run: bool = False,
             mandatory: bool = False, ignore_gap: bool = False,
             now: datetime | None = None, db_path=None,
             deps: dict[str, Any] | None = None,
             limits: Limits | None = None,
             recovery_evidence: dict[str, Any] | None = None) -> dict[str, Any]:
    """One hygiene pass over `queue_id`. Returns a result dict.

    `mandatory` selects POLICY_MANDATORY: the `playback.queue_hygiene`
    permission is not asked, because the caller has positive evidence of a
    queue-position regression -- a lifecycle fault in which already-aired
    program items are in the future again. NOTHING ELSE CHANGES. The
    latch, authority, the station lock, the refill/Start Radio exclusions,
    the minimum gap, the playing state, the buffer, positive ownership,
    positive staleness, the serving belt and the protected-sequence check
    all apply exactly as they do to a routine pass, and the only removal
    verb is still one delete of one positively-owned, positively-stale
    item by exact id. A mandatory pass can therefore still come back
    latched, refused, lock_busy, excluded or min_gap.

    `ignore_gap` waives MIN_PASS_GAP_S FOR THIS PASS ONLY, and nothing
    else. It exists for one caller: the bounded stabilization chain in
    queue_hygiene_triggers, which must be able to finish a reconciliation
    that an earlier pass started and could not complete. A rewind can
    arrive as two regressions seconds apart -- the first aborts on
    `head_changed` with the head still moving, having already stamped the
    gap on its first delete, and the second, which sees the settled queue
    and the whole candidate set, is refused `min_gap`. The belt does its
    job (it is a storm belt) and the cleanup still does not converge.
    Waiving it for a chained continuation keeps the belt for
    every INDEPENDENT event while letting one event finish its own work.

    It is not a general escape hatch: the caller must already hold a
    reconciliation chain, the pass is still bounded by
    MAX_DELETES_PER_PASS and PASS_TIME_BUDGET_S, and every other gate --
    permission (unless mandatory), latch, authority, the station mutation
    lock, the refill / Start Radio exclusions, the playing state, the
    buffer, positive ownership, positive staleness, the serving belt and
    the protected-sequence check -- is asked exactly as always.

    `recovery_evidence` is THIS CALLER'S proof of a post-quiet recovery
    event (the observer's, through the trigger module's request, or the
    one an earlier pass of the same chain validated, through
    maybe_continue). It is judged by _check_recovery_authority and, when
    it holds, reported back in the result so the episode can keep it. A
    caller that brings none gets none: there is no process-wide source.

    Operational failures (Music Assistant, the sessions database, lock
    contention) come back as fail-closed results; a programming defect
    propagates. Called by queue_hygiene_triggers (one pass per
    qualifying observer event), by the manual route, by the dry-run
    diagnostic and by tests."""
    deps = dict(deps or {})
    lim = limits or Limits()
    clock = deps.get("clock") or time.monotonic
    now_dt = now or datetime.now()
    pass_id = uuid.uuid4().hex
    res = _result(queue_id, pass_id, "dry_run" if dry_run else "mutate")
    res["policy"] = POLICY_MANDATORY if mandatory else POLICY_ROUTINE
    res["gap_waived"] = bool(ignore_gap)
    rec_ev = recovery_evidence if recovery_evidence is not None else deps.get("recovery_evidence")
    t0 = clock()
    try:
        _run(queue_id, res, dry_run=dry_run, mandatory=mandatory,
             ignore_gap=ignore_gap, now_dt=now_dt, db_path=db_path,
             deps=deps, lim=lim, clock=clock, t0=t0,
             recovery_evidence=rec_ev)
    except _OPERATIONAL as exc:
        logger.warning("queue hygiene pass %s stopped: %s", pass_id[:8], exc,
                       exc_info=True)
        res["outcome"], res["reason"] = "error", str(exc)[:200]
    res["elapsed_s"] = round(clock() - t0, 3)
    if not dry_run:
        logger.info("queue_hygiene_pass queue=%s policy=%s outcome=%s "
                    "reason=%s deleted=%d skipped=%d candidates=%d "
                    "remaining=%d lock_held_s=%.3f reads=%s timings=%s%s%s",
                    queue_id, res["policy"], res["outcome"], res["reason"],
                    len(res["deleted"]), len(res["skipped"]),
                    res["candidates"], res["remaining"], res["lock_held_s"],
                    res["reads"], res["timings"],
                    " (permission bypassed: confirmed queue regression)"
                    if res["permission_bypassed"] else "",
                    " (recovery-only authority)"
                    if res.get("recovery_only_authority") else "")
    return res


def _preconditions(queue_id: str, *, now_dt: datetime, db_path, deps,
                   lim: Limits,
                   recovery_evidence: dict[str, Any] | None = None) -> dict[str, Any]:
    settings_fn = deps.get("settings_fn")
    if settings_fn is None:
        import settings
        settings_fn = settings.queue_hygiene_permitted   # never raises
    permitted = bool(settings_fn())
    latch = latch_state(db_path)

    authority_fn = deps.get("authority_fn")
    if authority_fn is not None:
        ordinary_authority = authority_fn(queue_id)
    else:
        ordinary_authority = _default_authority(queue_id)

    # Recovery evidence is CALL-LOCAL: the caller's own argument, or the
    # dependency injected for this call. The engine asks no module for it.
    # A fallback to a process-wide dictionary the observer filled around
    # its request would let any other pass on the same queue in that
    # window -- a dry-run diagnostic, the manual route, a timer -- inherit
    # the event's proof and, with it, recovery-only authority it had not
    # earned. Authority belongs to the request that brought the evidence.
    recovery_evidence = deps.get("recovery_evidence") or recovery_evidence
    recovery_ok, recovery_reason = False, ""
    recovery_fn = deps.get("recovery_authority_fn")
    if recovery_fn is not None:
        recovery_ok = bool(recovery_fn(queue_id))
        recovery_reason = "recovery_authority_injected" if recovery_ok else "recovery_authority_refused"
    elif recovery_evidence is not None:
        recovery_ok, recovery_reason = _check_recovery_authority(
            queue_id, recovery_evidence=recovery_evidence, db_path=db_path)

    authority = ordinary_authority
    recovery_only = False
    if not authority and recovery_ok:
        authority = "recovery"
        recovery_only = True

    exclusion = (deps.get("exclusion_fn") or _default_exclusion)(queue_id)
    last = _last_pass_at(db_path)
    gap_ok = True
    if last is not None:
        # Never a negative gap across a DST
        # fall-back, never held past the true elapsed time.
        bounds = service_clock.age_bounds(last, now_dt)
        gap_ok = bounds is not None and bounds[1] >= lim.min_gap_s
    return {"permitted": permitted, "latch": latch, "authority": authority,
            "ordinary_authority": ordinary_authority,
            "recovery_only_authority": recovery_only,
            "recovery_authoritative": recovery_ok,
            "recovery_reason": recovery_reason,
            # The evidence this pass VALIDATED, for the caller to keep with
            # the episode: a chain armed after a recovery pass carries
            # it, so each continuation is authorized -- and re-checked here
            # -- on the same proof. Never an injected verdict, never stale.
            "recovery_evidence": (dict(recovery_evidence)
                                  if recovery_ok and isinstance(
                                      recovery_evidence, dict) else None),
            "exclusion": exclusion, "last_pass_at": None if last is None
            else _iso(last), "gap_ok": gap_ok}


def _run(queue_id, res, *, dry_run, now_dt, db_path, deps, lim, clock, t0,
         mandatory=False, ignore_gap=False, recovery_evidence=None):
    if not queue_id:
        res["outcome"], res["reason"] = "refused", "no_queue_id"
        return
    pre = _preconditions(queue_id, now_dt=now_dt, db_path=db_path, deps=deps,
                         lim=lim, recovery_evidence=recovery_evidence)
    res["recovery_evidence"] = pre.pop("recovery_evidence", None)
    res["preconditions"] = {**pre, "latch": pre["latch"] is not None}
    res["authority"] = pre["authority"]
    res["ordinary_authority"] = pre.get("ordinary_authority", "")
    res["recovery_only_authority"] = bool(pre.get("recovery_only_authority", False))
    res["recovery_authoritative"] = bool(pre.get("recovery_authoritative", False))
    res["recovery_reason"] = pre.get("recovery_reason", "")

    if dry_run:
        _dry(queue_id, res, deps=deps, db_path=db_path)
        return

    # --- fail-closed gates, in the order they are cheapest to answer -------
    # The PERMISSION gate, and the one case that does not ask it. Routine
    # cleanup is the operator's call. A confirmed regression is not
    # cleanup: spent programming is ahead of the head and will re-air, so
    # ownership reconciliation is owed whatever the preference says. The
    # bypass is recorded, never silent, and nothing below it is relaxed.
    if not pre["permitted"]:
        if not mandatory:
            res["outcome"], res["reason"] = "disabled", "queue_hygiene_off"
            return
        res["permission_bypassed"] = True
    if pre["latch"] is not None:
        res["outcome"] = "latched"
        res["reason"] = str(pre["latch"].get("reason") or "tripped")
        return
    if not pre["authority"]:
        res["outcome"], res["reason"] = "refused", "not_authoritative"
        return
    lock = deps.get("lock_fn") or _default_lock
    try:
        held = lock(lim.lock_wait_s)
        held.__enter__()
    except station_lock.StationMutationBusy as exc:
        res["outcome"], res["reason"] = "lock_busy", str(exc)[:120]
        return
    t_lock = clock()
    try:
        _mutate(queue_id, res, now_dt=now_dt, db_path=db_path, deps=deps,
                lim=lim, clock=clock, t0=t0, ignore_gap=ignore_gap)
    finally:
        res["lock_held_s"] = round(clock() - t_lock, 3)
        held.__exit__(None, None, None)


def _dry(queue_id, res, *, deps, db_path):
    ev, why = _read(queue_id, deps, res)
    if ev is None:
        res["outcome"], res["reason"] = "unreadable", why
        return
    res["snapshot"] = _snapshot_brief(ev)
    lookups = _lookups(deps, db_path)
    classified = classify_future(
        ev["future"], queue_id=queue_id,
        current_position=ev["current_position"],
        index_in_buffer=ev["index_in_buffer"],
        lookups=_planning_lookups(lookups, ev["future"], deps, db_path))
    # The belt, reported per would-delete candidate so a dry run can show a
    # lifecycle/serving disagreement before any pass could meet it; and the
    # candidate Music Assistant names as next, which a pass holds back.
    for rec in classified:
        if rec["action"] == ACT_WOULD_DELETE:
            rec["gate"] = _belt(rec, lookups)
            if rec["queue_item_id"] == ev["next"]:
                rec["held"] = "next_item"
    res["classified"] = classified
    res["counts"] = summarize(classified)
    res["preserved"] = preserved_families(classified)
    res["retained_reasons"] = retained_program_reasons(classified)
    res["candidates"] = res["counts"][ACT_WOULD_DELETE]
    res["protected_count"] = res["counts"]["music_or_provider"]
    res["watched_count"] = (len(classified) - res["candidates"]
                            - res["protected_count"])
    res["remaining"] = res["candidates"]
    res["more_remaining"] = res["candidates"] > 0
    res["outcome"] = "classified"
    res["reason"] = "" if _units_consistent(ev) else "index_units_mismatch"


def _snapshot_brief(ev: dict[str, Any]) -> dict[str, Any]:
    return {"head": ev["head"], "current_index": ev["current_index"],
            "index_in_buffer": ev["index_in_buffer"], "state": ev["state"],
            "total": ev["total"], "current_position": ev["current_position"],
            "next": ev.get("next"), "future_count": len(ev["future"])}


def _belt(rec: dict[str, Any], lookups) -> str:
    gate = lookups["dj_gate"] if rec["kind"] == KIND_DJ else lookups["news_gate"]
    try:
        return gate_verdict(gate(rec["token"]))
    except (sqlite3.Error, OSError):
        return GATE_UNKNOWN            # an unanswerable gate is not a tombstone


def _mutate(queue_id, res, *, now_dt, db_path, deps, lim, clock, t0,
            ignore_gap=False):
    """Inside the station mutation lock."""
    delete_fn = deps.get("delete_fn") or ma_queue.delete_queue_item

    # Revalidate the exclusions INSIDE the lock: a refill claim written a
    # moment ago is exactly what the lock exists to make visible.
    exclusion = (deps.get("exclusion_fn") or _default_exclusion)(queue_id)
    res["preconditions"]["exclusion"] = exclusion
    if exclusion:
        res["outcome"], res["reason"] = "excluded", exclusion
        return
    if not res["preconditions"]["gap_ok"] and not ignore_gap:
        res["outcome"], res["reason"] = "min_gap", "too_soon_since_last_pass"
        return

    # --- snapshot ----------------------------------------------------------
    # A very long future is read only as far as this pass can use
    # (_read_prefix, classified as it is read); anything else -- and a
    # long future that will not anchor -- gets the one complete read.
    timings = res["timings"]
    lookups = _lookups(deps, db_path)
    t_phase = clock()
    ev, why, classified, state = _read_prefix(
        queue_id, deps, res, lookups=lookups, db_path=db_path,
        want=lim.max_deletes + PREFIX_SPARE)
    if ev is None:
        classified = None
        if state is None:
            # the queue state itself could not be read: the same answer
            # the complete read would give, without asking twice
            res["outcome"], res["reason"] = "unreadable", why
            return
        ev, why = _read(queue_id, deps, res, state=state)
    timings["snapshot_s"] = round(clock() - t_phase, 3)
    if ev is None:
        res["outcome"], res["reason"] = "unreadable", why
        return
    prefix = ev.get("prefix")
    if prefix:
        res["prefix"] = dict(prefix)
    res["snapshot"] = _snapshot_brief(ev)
    if ev["state"] not in SUPPORTED_STATES:
        res["outcome"], res["reason"] = "unsupported_state", str(ev["state"])
        return
    buf = ev["index_in_buffer"]
    if not isinstance(buf, int) or isinstance(buf, bool):
        res["outcome"], res["reason"] = "refused", "no_index_in_buffer"
        return
    if not _units_consistent(ev):
        res["outcome"], res["reason"] = "refused", "index_units_mismatch"
        return

    # Sorting the whole future asks the database once (_planning_lookups);
    # `lookups` itself stays live, and is what every delete is re-proven
    # against below. (A prefix arrives already sorted: its sorting time is
    # inside snapshot_s.)
    if classified is None:
        t_phase = clock()
        classified = classify_future(
            ev["future"], queue_id=queue_id,
            current_position=ev["current_position"], index_in_buffer=buf,
            lookups=_planning_lookups(lookups, ev["future"], deps, db_path))
        timings["sorting_s"] = round(clock() - t_phase, 3)
    # Autoplay refilling with spent program audio is said, never repaired
    # here: the spent items are removed below like any others. It is a
    # statement about the END of the queue, so a prefix that stops short
    # of the end says nothing either way.
    if not prefix or prefix["end_reached"]:
        res["autoplay_program_tail"] = autoplay_watch.observe(
            queue_id, autoplay=ev.get("autoplay"), classified=classified,
            at=now_dt.timestamp(), delete_verdict=V_DELETE)
    res["counts"] = summarize(classified)
    res["preserved"] = preserved_families(classified)
    res["retained_reasons"] = retained_program_reasons(classified)
    candidates = [r for r in classified if r["action"] == ACT_WOULD_DELETE]
    cand_ids = {r["queue_item_id"] for r in candidates}
    # PROTECTED = the customer's music and the provider's picks: every
    # future item with no program route. Their survival, in order, is the
    # invariant the latch guards. WATCHED = every program item we will not
    # remove (live, unknown, buffered): never deleted by us, and reported
    # if something else removes one, but not latch-worthy -- a URL that
    # looks like ours is not evidence of the customer's music either way.
    protected = [r["queue_item_id"] for r in classified if not r["kind"]]
    watched = [r["queue_item_id"] for r in classified
               if r["kind"] and r["queue_item_id"] not in cand_ids]
    res["candidates"] = len(candidates)
    res["protected_count"] = len(protected)
    res["watched_count"] = len(watched)
    res["stale_buffer_held"] = stale_buffer_held(
        classified, ev["current_position"], buf)
    if not candidates:
        if res["stale_buffer_held"]:
            # spent, and held only by MA's stale buffer index: owed, not done
            res["outcome"], res["reason"] = "refused", REASON_STALE_BUFFER
            return
        res["outcome"], res["reason"] = "no_candidates", ""
        return
    # Nearest the head first: the stale item about to be reached is the one
    # the listener would hear next as a silence, so a backlog bigger than
    # one pass is cleared from the head outwards (farthest-first would
    # leave the imminent ones for last). Every
    # confirmed delete moves each farther candidate one place nearer, and
    # the loop says so, so the remaining hints stay exact. The one
    # exception is the item Music Assistant names as next, which is never
    # deleted (the last look, below). MA names the item right after the
    # head all track long, so a stale item there is held on every pass and
    # airs once as the short silence -- the price of never deleting an
    # item the player may already hold.
    candidates.sort(key=lambda r: r["position"])

    head = ev["head"]
    base_index = ev["current_index"]
    outcome, reason = "completed", ""
    abort = None
    stamped = False

    # THE TIME BUDGET IS THE DELETES' BUDGET. It used to run from the start
    # of the pass, snapshot and sorting included, which is the same thing
    # while those take milliseconds. On a very large queue they do not: a
    # pass whose reading and sorting alone outlast the budget stopped here
    # before its first candidate, on every attempt, and a backlog of
    # thousands never lost one item. What the budget bounds is how long
    # the pass goes on WRITING; the snapshot and the sorting are measured
    # and reported on their own (res["timings"]).
    t_loop = clock()

    for n, cand in enumerate(candidates):
        if res["attempted"] >= lim.max_deletes:
            outcome, reason = "bounded", "count_limit"
            break
        if clock() - t_loop >= lim.time_budget_s:
            outcome, reason = "bounded", "time_budget"
            break
        qid = cand["queue_item_id"]

        # --- cheap revalidation before EVERY delete ---------------------------
        fresh, why = _probe(queue_id, deps, res)
        if fresh is None:
            abort = ("reread_failed", why)
            break
        problem = _revalidate_head(fresh, head, base_index)
        if problem:
            abort = (problem, qid)
            break
        try:
            pos, item = _locate(queue_id, qid, cand["position"], deps, res)
            if pos is None:
                # Out of its window: something nearer the head was inserted
                # or removed, or the item is gone. One complete read settles
                # which, and refreshes every remaining hint.
                full, why = _read(queue_id, deps, res)
                if full is None:
                    abort = ("reread_failed", why)
                    break
                problem = _revalidate_head(full, head, base_index)
                if problem:
                    abort = (problem, qid)
                    break
                _refresh_hints(candidates, full)
                pos = _position_of(full, qid)
                item = (full["future"][pos - full["current_position"] - 1]
                        if pos is not None else None)
        except ma_queue.MAQueueError as exc:
            abort = ("locate_failed", f"{qid}:{str(exc)[:120]}")
            break
        if pos is None:
            res["skipped"].append({"queue_item_id": qid, "reason": "disappeared"})
            continue
        if pos <= fresh["index_in_buffer"]:
            res["skipped"].append({"queue_item_id": qid, "reason": "buffered"})
            continue
        if fresh["next"] == qid:
            # MA's named next item, already visible: skipped here, before
            # it costs a reclassification, the belt or the gap stamp.
            res["skipped"].append({"queue_item_id": qid, "reason": "next_item"})
            continue
        again = classify_item(item, queue_id=queue_id, lookups=lookups)
        if again["verdict"] != V_DELETE or again["token"] != cand["token"]:
            res["skipped"].append({"queue_item_id": qid,
                                   "reason": f"no_longer_stale:{again['reason']}"})
            continue
        belt = _belt(again, lookups)
        if belt != GATE_RETIRED:
            # Lifecycle says stale, the serving authority does not agree.
            # That is a finding, not an obstacle; the pass stops here.
            abort = (f"serving_gate_{belt}", qid)
            break

        # --- the gap stamp, BEFORE the last look --------------------------------
        # Stamped once per pass, by the first candidate to get this far. It
        # is a sqlite commit -- an fsync, and up to the busy timeout behind
        # another writer -- so it may not sit between the last look and the
        # write. A pass that only classified, refused or skipped before this
        # point writes nothing. One whose candidate the last look then skips
        # or stops has stamped without an attempt: rare, and it costs only
        # the gap.
        if not stamped:
            _note_pass(now_dt, db_path)
            stamped = True

        # --- the last look, after every slower step above ---------------------
        # Music Assistant can commit its NEXT item to the player while that
        # item is still beyond index_in_buffer. In MA 2.10, at the preload
        # boundary a few seconds before a track ends, MA can ACCEPT a
        # delete of its committed next item (it refuses one at or below the
        # buffer): the item goes, MA keeps naming the deleted id as next, and
        # the player's request for it is a 404 -- idle seconds early. What MA
        # names as next is read from next_item, the only "next" the queue
        # state gives; MA does not say which reference it keeps, so that is
        # not assumed. The probe at the top of this
        # candidate came before its locate, reclassification, belt and the
        # gap stamp, so it is taken again here. An item MA now names as
        # next, or that now sits in the buffer, is skipped and never sent a
        # delete; a head that moved stops the pass as above.
        last, why = _probe(queue_id, deps, res)
        if last is None:
            abort = ("reread_failed", why)
            break
        problem = _revalidate_head(last, head, base_index)
        if problem:
            abort = (problem, qid)
            break
        if pos <= last["index_in_buffer"]:
            res["skipped"].append({"queue_item_id": qid, "reason": "buffered"})
            continue
        if last["next"] == qid:
            res["skipped"].append({"queue_item_id": qid, "reason": "next_item"})
            continue

        # --- THE ONE WRITE, then prove it ------------------------------------
        res["attempted"] += 1
        try:
            delete_fn(queue_id, qid)
        except ma_queue.MAQueueError as exc:
            abort = ("delete_error", f"{qid}:{str(exc)[:120]}")
            break
        verify, why = _probe(queue_id, deps, res)
        if verify is None:
            abort = ("verify_unreadable", why)
            break
        try:
            still, _ = _locate(queue_id, qid, pos, deps, res)
        except ma_queue.MAQueueError as exc:
            abort = ("verify_unreadable", f"{qid}:{str(exc)[:120]}")
            break
        if still is not None:
            abort = ("delete_refused", qid)     # still there: no retry
            break
        res["deleted"].append(qid)
        for later in candidates[n + 1:]:
            if later["position"] > pos:
                later["position"] -= 1
        if verify["next"] == qid:
            # Accepted and gone from the list, yet still MA's next: the
            # commit landed after the last look's queue state read and
            # before MA acted on the delete, where no read can see it. An
            # accepted delete is not safe playback -- the player will ask
            # for an id that no longer exists. Nothing here can undo that
            # (no transport verb, by design), so the pass stops and says
            # so instead of carrying on. (Seen only if MA's next_item is
            # the reference that kept the deleted id.)
            logger.error("queue_hygiene_next_item_deleted queue=%s pass=%s "
                         "item=%s (Music Assistant still names the deleted "
                         "item as next)", queue_id, res["pass_id"][:8], qid)
            abort = ("next_item_deleted", qid)
            break
        problem = _revalidate_head(verify, head, base_index)
        if problem:
            abort = (f"{problem}_after_delete", qid)
            break

    timings["deletes_s"] = round(clock() - t_loop, 3)
    if abort:
        outcome, reason = "aborted", f"{abort[0]}:{abort[1]}"

    for s in res.get("skipped", ()):
        s_reason = s.get("reason") or "skipped"
        res["retained_reasons"][s_reason] = res["retained_reasons"].get(s_reason, 0) + 1

    # --- closing invariant: only meaningful once something was removed ------
    # A PREFIX pass proves the same thing on the stretch it worked in: every
    # removed id gone from it and every protected and watched id still
    # there, in order. Its deletes named ids found inside the prefix, so
    # nothing beyond it was ours to disturb. Anything short of that clean
    # proof -- an unreadable stretch, an id not where it should be -- is
    # settled the old way, on the whole queue, and only that can latch.
    closed_on_prefix = False
    if res["attempted"] and prefix:
        t_phase = clock()
        span = _read_span(queue_id, deps, res, ev["current_position"] + 1,
                          prefix["items"] + PREFIX_CLOSING_MARGIN)
        if span is not None:
            in_span = set(span)
            closed_on_prefix = (
                not any(i in in_span for i in res["deleted"])
                and check_subsequence(protected, span)["ok"]
                and check_subsequence(watched, span)["ok"])
        timings["closing_s"] = round(clock() - t_phase, 3)
        res["closing"] = "prefix" if closed_on_prefix else "whole_queue"
    if res["attempted"] and not closed_on_prefix:
        t_phase = clock()
        observed = _read_whole_queue(queue_id, deps, res=res)
        timings["closing_s"] = round(
            timings.get("closing_s", 0.0) + clock() - t_phase, 3)
        if observed is None:
            detail = {"deleted": list(res["deleted"]),
                      "attempted": res["attempted"],
                      "pass_outcome": f"{outcome}:{reason}"}
            trip_latch(LATCH_CLOSING_UNREADABLE, queue_id=queue_id,
                       pass_id=res["pass_id"], detail=detail, now=now_dt,
                       db_path=db_path)
            res["latch_tripped"] = True
            outcome, reason = "latch_tripped", LATCH_CLOSING_UNREADABLE
        else:
            seen = set(observed)
            # A "deleted" id that is still in the queue somewhere was moved,
            # not removed (the window did not see it). Nothing of the
            # customer's is at stake; it is simply not deleted.
            res["unconfirmed"] = [i for i in res["deleted"] if i in seen]
            if res["unconfirmed"]:
                res["deleted"] = [i for i in res["deleted"] if i not in seen]
                outcome = "aborted"
                reason = f"delete_unconfirmed:{res['unconfirmed'][0]}"
            check = check_subsequence(protected, observed)
            if not check["ok"]:
                detail = {
                    "missing": check["missing"][:DIAG_ID_CAP],
                    "missing_count": len(check["missing"]),
                    "reordered": check["reordered"][:DIAG_ID_CAP],
                    "reordered_count": len(check["reordered"]),
                    "protected_count": len(protected),
                    "observed_count": len(observed),
                    "deleted": list(res["deleted"])[:DIAG_ID_CAP],
                    "attempted": res["attempted"],
                    "pass_outcome": f"{outcome}:{reason}",
                    "note": ("Hygiene removed only the ids listed under "
                             "'deleted', none of which is music. A music "
                             "id missing or reordered here was changed by "
                             "something else during the pass (a listener, "
                             "another writer) or the queue was rebuilt; "
                             "inspect before clearing."),
                }
                trip_latch(LATCH_PROTECTED_VIOLATED, queue_id=queue_id,
                           pass_id=res["pass_id"], detail=detail, now=now_dt,
                           db_path=db_path)
                res["latch_tripped"] = True
                outcome, reason = "latch_tripped", LATCH_PROTECTED_VIOLATED
            watch = check_subsequence(watched, observed)
            if not watch["ok"]:
                res["watched_anomalies"] = {
                    "missing": watch["missing"][:DIAG_ID_CAP],
                    "reordered": watch["reordered"][:DIAG_ID_CAP]}
                logger.warning("queue_hygiene_watched_item_changed queue=%s "
                               "pass=%s missing=%d reordered=%d (not the "
                               "customer's music; not latched)", queue_id,
                               res["pass_id"][:8], len(watch["missing"]),
                               len(watch["reordered"]))
    reached = len(res["deleted"]) + len(res["unconfirmed"]) + len(res["skipped"])
    res["remaining"] = max(0, len(candidates) - reached) + len(res["unconfirmed"])
    res["more_remaining"] = res["remaining"] > 0
    if prefix and not prefix["end_reached"]:
        # The queue goes on past what this pass read. `remaining` counts
        # what it SAW; whether more lies beyond is for the next pass to
        # read, so a pass that finished its prefix is bounded, not done.
        res["more_remaining"] = True
        if outcome == "completed":
            outcome, reason = "bounded", "prefix_limit"
    res["outcome"], res["reason"] = outcome, reason


def _refresh_hints(candidates: list[dict[str, Any]], full: dict[str, Any]
                   ) -> None:
    """After a complete read, every remaining candidate's position hint is
    made exact again (an absent one keeps its old hint and will be found
    absent by its own locate)."""
    where = {qid: full["current_position"] + 1 + i
             for i, qid in enumerate(full["ids"])}
    for cand in candidates:
        if cand["queue_item_id"] in where:
            cand["position"] = where[cand["queue_item_id"]]


def _revalidate_head(fresh: dict[str, Any], head: str, base_index: Any
                     ) -> str:
    """'' when the queue is still the one we snapshotted, else why not."""
    if fresh["head"] != head:
        return "head_changed"
    cur = fresh.get("current_index")
    if isinstance(base_index, int) and isinstance(cur, int) and cur < base_index:
        return "position_regressed"
    if fresh["state"] not in SUPPORTED_STATES:
        return "unsupported_state"
    if not _units_consistent(fresh):
        return "index_units_mismatch"
    if not isinstance(fresh.get("index_in_buffer"), int) \
            or isinstance(fresh.get("index_in_buffer"), bool):
        return "no_index_in_buffer"
    return ""


def _position_of(ev: dict[str, Any], queue_item_id: str) -> int | None:
    """Absolute list position of a FUTURE item in a complete read, or None."""
    try:
        offset = ev["ids"].index(queue_item_id)
    except ValueError:
        return None
    return ev["current_position"] + 1 + offset


# --- status ---------------------------------------------------------------------------

# --- an ENDED queue: the history sweep ---------------------------------------------
#
# WHY IT EXISTS. Everything above works on the FUTURE of a PLAYING queue,
# because that is all Music Assistant lets anyone touch while it plays: a
# delete at or below the buffered index is ignored. So what a station has
# said stays in the queue behind the head, a few dozen items a day, for as
# long as the queue lives -- harmless there, and every one of them in front
# of the listener again the moment the queue starts over.
#
# A queue that has PLAYED TO ITS END is the one moment that is different.
# Music Assistant marks it `ended`, parks its position on the last item and
# CLEARS the buffered index, and with no buffered index its delete accepts
# any item. Nothing is playing, so there is nothing to interrupt and no
# "next" item a player may already hold. The sweep uses that moment to
# remove what is spent from the WHOLE queue, history included, so that
# pressing play starts a queue with nothing of ours left in it.
#
# WHAT IT IS NOT. Not a clear, a rebuild or a reorder: the same one verb,
# one positively-owned and positively-spent item at a time, each re-proven
# through the live lookups and the serving gate between two looks at the
# queue. Not for a queue that is merely stopped or paused: Music Assistant
# keeps its buffered index there and would ignore the deletes. And not on
# by default (MUSICBRAIN_QUEUE_HYGIENE_ENDED).
#
# WHAT A DELETE DOES TO AN ENDED QUEUE (Music Assistant 2.10.14 source; the
# Lab confirms each on a real server before this is switched on anywhere):
#
#   * it is accepted at any index, because the buffered index is None;
#   * `ended` stays set, so a play command still starts over from the
#     first item -- which is why the sweep STOPS FOR GOOD, with a durable
#     block, the first time a delete is seen to clear `ended` (a server
#     that does that would resume on the parked last item instead);
#   * the parked position is not renumbered, so `current_index` is left
#     past the end of the shorter list. Nothing on the restart path reads
#     it, and the parked item itself is never removed.
#
# A LISTENER PRESSING PLAY while a slice runs: every delete sits between
# two looks that must both still say ended, idle and unbuffered, with the
# same parked item and the item count the sweep expects. A restart sets
# the buffered index before it does anything else, so the next look sees
# it and the slice stops; a delete that lands in that instant is ignored
# by Music Assistant (its committed index is still the parked last item),
# which the sweep reads as a refusal and stops on. The first items of the
# queue are never the sweep's (ENDED_HEAD_GUARD): they are what a
# restarted player takes first, and the playing-queue pass, with its own
# next-item protection, owns them.
#
# NOTHING IS REMEMBERED THAT MATTERS. A slice reads the queue as it is.
# `start` is only where to begin looking; a wrong or forgotten one costs
# reading, never correctness.

#: Music Assistant server versions on which the behaviour above has been
#: read from source AND confirmed on a real server. Any other version is
#: refused: an ended queue is not a place to find out.
#: 2.10.15 (Lab 2026-12-06, ended-queue-53ebc5b6 05-ma-diff): its queue,
#: stream, player, builtin-provider and Squeezelite code is byte-identical to
#: 2.10.14. 2.11.0rc3 (Lab 2026-12-07, ma211-migration-ended-queue: every
#: fact above re-read in the rc3 source, L1/L2/L4/L6/L9 passed with and
#: without Continuous, the F1 restart had no silence). An exact-string list:
#: 2.11.0 final gets its own entry only after one pass of its own.
ENDED_MA_VERSIONS = ("2.10.14", "2.10.15", "2.11.0rc3")
#: Queue states an ended queue may be in (Music Assistant reports idle).
ENDED_STATES = ("idle",)
#: Items at the very start of the queue the sweep leaves alone.
ENDED_HEAD_GUARD = 2
#: ...except (Lab F1, 2026-12-06) a spent item at position 1 behind a SONG at
#: position 0. A Flow player buffers position 1 the moment play is pressed;
#: the playing-queue pass then protects it as the next item and it is served
#: as retired audio: about 6.5 s of silence at the first transition. Without
#: Flow the restart path removes it. So while the queue is still ended (every
#: delete keeps the same looks), a spent break right behind a song goes now;
#: position 0, and position 1 behind anything that is not a song, stay.
ENDED_HEAD_GUARD_BEHIND_A_SONG = 1


def _ended_head_guard(first_is_song: bool | None) -> int:
    """How many leading items this slice leaves alone: one when position 0
    was read and is a song, else ENDED_HEAD_GUARD."""
    return ENDED_HEAD_GUARD_BEHIND_A_SONG if first_is_song is True \
        else ENDED_HEAD_GUARD
#: The durable "never again" row: written when a delete is seen to clear
#: `ended`, read by every sweep, cleared only by clear_ended_block.
ENDED_BLOCK_KEY = "queue_hygiene:ended_sweep_blocked"
ENDED_CLEARED_BY_DELETE = "ended_cleared_by_delete"


#: A private trial's switch, as programming_calendar.on: this (empty) file in
#: the station's data folder turns the ended sweep on without rebuilding the
#: add-on; removing it turns it off at the next look. The environment's
#: MUSICBRAIN_QUEUE_HYGIENE_ENDED=1 also turns it on; "0" there wins over the
#: file. The playback.queue_hygiene permission is still required either way.
#: (Read in config, which owns the fail-closed reading.)
ENDED_TRIAL_SWITCH = "queue_hygiene_ended.on"


def ended_cleanup_enabled() -> bool:
    """Is the ended sweep switched on for this process
    (config.queue_hygiene_ended, or the ENDED_TRIAL_SWITCH file)? Any
    failure to read the configuration or the folder is 'no'."""
    import config
    return config.queue_hygiene_ended(switch_file=ENDED_TRIAL_SWITCH)


def ended_block(db_path=None) -> dict[str, Any] | None:
    """The durable block, or None. An unreadable row is a block."""
    try:
        raw = _meta_get(ENDED_BLOCK_KEY, db_path)
    except (sqlite3.Error, OSError):
        return {"reason": "block_unreadable"}
    if not raw:
        return None
    try:
        got = json.loads(raw)
        return got if isinstance(got, dict) else {"reason": "block_unreadable"}
    except ValueError:
        return {"reason": "block_unreadable"}


def clear_ended_block(db_path=None) -> bool:
    """Remove the durable block (an operator's decision, after the Music
    Assistant behaviour that caused it has been understood)."""
    had = ended_block(db_path) is not None
    _meta_set(ENDED_BLOCK_KEY, None, db_path)
    return had


def _default_ma_version() -> str:
    ident = ma_queue.ma_server_identity()
    return str((ident or {}).get("server_version") or "")


def _default_attachment(queue_id: str, db_path) -> bool:
    """Has Parlorwave served this queue -- now, or before it ended? An
    ended queue's session is usually over, so a past one counts; ownership
    of each ITEM is still proven item by item."""
    return bool(_default_authority(queue_id)) or _prior_attachment(queue_id, db_path)[0]


def _ended_problem(ev: dict[str, Any], parked: str | None = None,
                   total: int | None = None) -> str:
    """'' while the queue is still the ended, idle, unbuffered queue the
    sweep may touch (and, when given, still parked on the same item with
    the expected number of items); else why not."""
    if ev.get("state") not in ENDED_STATES:
        return "state_changed"
    if ev.get("index_in_buffer") is not None:
        return "buffered_again"
    if ev.get("ended") is not True:
        return "no_longer_ended"
    if parked is not None and (ev.get("head") or "") != parked:
        return "position_moved"
    if total is not None and ev.get("total") != total:
        return "items_changed"
    return ""


def sweep_ended(queue_id: str, *, start: int = 0, now: datetime | None = None,
                db_path=None, deps: dict[str, Any] | None = None,
                limits: Limits | None = None) -> dict[str, Any]:
    """ONE bounded slice of the ended sweep over `queue_id`: at most
    `limits.max_deletes` spent program items removed, found by reading
    pages from list position `start` onwards. Returns a result dict in the
    shape run_pass gives, with `mode` "ended_sweep", `scan`
    ({from, items, end_reached}) and `next_start` (where the next slice
    may begin looking).

    Gates, in order, each fail-closed: the process switch, the
    playback.queue_hygiene permission, the safety latch, the durable
    block, a verified Music Assistant version, a past or present
    attachment to this queue, the station mutation lock (never waited
    for), no refill or Start Radio in flight, and the queue itself:
    ended, idle, unbuffered. Operational failures come back as results; a
    programming defect propagates, as in run_pass."""
    deps = dict(deps or {})
    lim = limits or Limits()
    clock = deps.get("clock") or time.monotonic
    now_dt = now or datetime.now()
    res = _result(queue_id, uuid.uuid4().hex, "ended_sweep")
    res["scan"] = None
    res["next_start"] = max(0, int(start))
    t0 = clock()
    try:
        _sweep_gated(queue_id, res, start=max(0, int(start)), now_dt=now_dt,
                     db_path=db_path, deps=deps, lim=lim, clock=clock)
    except _OPERATIONAL as exc:
        logger.warning("queue hygiene ended sweep %s stopped: %s",
                       res["pass_id"][:8], exc, exc_info=True)
        res["outcome"], res["reason"] = "error", str(exc)[:200]
    res["elapsed_s"] = round(clock() - t0, 3)
    if res["outcome"] != "disabled":
        logger.info("queue_hygiene_ended_sweep queue=%s outcome=%s reason=%s "
                    "deleted=%d skipped=%d candidates=%d remaining=%d "
                    "scan=%s lock_held_s=%.3f reads=%s timings=%s",
                    queue_id, res["outcome"], res["reason"],
                    len(res["deleted"]), len(res["skipped"]),
                    res["candidates"], res["remaining"], res["scan"],
                    res["lock_held_s"], res["reads"], res["timings"])
    return res


def _sweep_gated(queue_id, res, *, start, now_dt, db_path, deps, lim, clock):
    if not queue_id:
        res["outcome"], res["reason"] = "refused", "no_queue_id"
        return
    if not (deps.get("ended_enabled_fn") or ended_cleanup_enabled)():
        res["outcome"], res["reason"] = "disabled", "ended_cleanup_off"
        return
    settings_fn = deps.get("settings_fn")
    if settings_fn is None:
        import settings
        settings_fn = settings.queue_hygiene_permitted
    if not settings_fn():
        res["outcome"], res["reason"] = "disabled", "queue_hygiene_off"
        return
    latch = latch_state(db_path)
    if latch is not None:
        res["outcome"] = "latched"
        res["reason"] = str(latch.get("reason") or "tripped")
        return
    block = ended_block(db_path)
    if block is not None:
        res["outcome"] = "refused"
        res["reason"] = f"ended_sweep_blocked:{block.get('reason') or ''}"
        return
    version = (deps.get("ma_version_fn") or _default_ma_version)()
    if version not in ENDED_MA_VERSIONS:
        res["outcome"] = "refused"
        res["reason"] = f"ma_version_unverified:{version or 'unknown'}"
        return
    attached = deps.get("attachment_fn")
    if not (attached(queue_id) if attached is not None
            else _default_attachment(queue_id, db_path)):
        res["outcome"], res["reason"] = "refused", "not_attached"
        return
    lock = deps.get("lock_fn") or _default_lock
    try:
        held = lock(lim.lock_wait_s)
        held.__enter__()
    except station_lock.StationMutationBusy as exc:
        res["outcome"], res["reason"] = "lock_busy", str(exc)[:120]
        return
    t_lock = clock()
    try:
        _sweep(queue_id, res, start=start, version=version, now_dt=now_dt,
               db_path=db_path, deps=deps, lim=lim, clock=clock)
    finally:
        res["lock_held_s"] = round(clock() - t_lock, 3)
        held.__exit__(None, None, None)


def _first_is_song_now(queue_id, items_fn, lookups, res) -> bool:
    """A fresh read of position 0: is it a song (not ParlorWave's)? Any
    doubt -- unreadable, empty, one of ours -- is no, and the head guard
    keeps the item."""
    try:
        page = items_fn(queue_id, 1, 0)
        _count(res, "pages")
    except ma_queue.MAQueueError:
        return False
    if not page:
        return False
    return not classify_item(page[0], queue_id=queue_id, lookups=lookups)["kind"]


def _ended_look(queue_id, deps, res) -> tuple[dict | None, str]:
    try:
        ev = _state(queue_id, deps)
    except ma_queue.MAQueueError as exc:
        return None, f"state_unreadable:{str(exc)[:120]}"
    finally:
        _count(res, "state")
    return ev, ""


def _sweep(queue_id, res, *, start, version, now_dt, db_path, deps, lim, clock):
    """Inside the station mutation lock."""
    delete_fn = deps.get("delete_fn") or ma_queue.delete_queue_item
    items_fn = _items_fn(deps)
    timings = res["timings"]

    exclusion = (deps.get("exclusion_fn") or _default_exclusion)(queue_id)
    if exclusion:
        res["outcome"], res["reason"] = "excluded", exclusion
        return

    ev, why = _ended_look(queue_id, deps, res)
    if ev is None:
        res["outcome"], res["reason"] = "unreadable", why
        return
    res["snapshot"] = {"head": ev["head"], "current_index": ev["current_index"],
                       "index_in_buffer": ev["index_in_buffer"],
                       "state": ev["state"], "total": ev["total"],
                       "ended": ev["ended"]}
    problem = _ended_problem(ev)
    if problem:
        res["outcome"], res["reason"] = "not_ended", problem
        return
    total = ev["total"]
    if not isinstance(total, int) or isinstance(total, bool) or total <= 0:
        res["outcome"], res["reason"] = "not_ended", "no_items"
        return
    parked = ev["head"] or ""
    held_back = {parked, ev["next"] or ""}
    start = min(start, total)

    # --- read and sort, page by page, from `start` -----------------------------------
    lookups = _lookups(deps, db_path)
    want = lim.max_deletes + PREFIX_SPARE
    t_phase = clock()
    span_ids: list[str] = []
    protected: list[str] = []
    watched: list[str] = []
    candidates: list[dict[str, Any]] = []
    end = False
    first_is_song: bool | None = None
    try:
        while len(span_ids) < WHOLE_QUEUE_CAP:
            offset = start + len(span_ids)
            chunk = items_fn(queue_id, PREFIX_PAGE, offset)
            _count(res, "pages")
            if not chunk:
                end = True
                break
            plan = _planning_lookups(lookups, chunk, deps, db_path)
            for i, item in enumerate(chunk):
                rec = classify_item(item, queue_id=queue_id, lookups=plan)
                rec["position"] = offset + i
                qid = rec["queue_item_id"]
                span_ids.append(qid)
                if rec["position"] == 0:
                    first_is_song = not rec["kind"]
                if not rec["kind"]:
                    protected.append(qid)
                elif (rec["verdict"] == V_DELETE
                      and rec["position"] >= _ended_head_guard(first_is_song)
                      and qid not in held_back):
                    candidates.append(rec)
                else:
                    watched.append(qid)
            if len(chunk) < PREFIX_PAGE:
                end = True
                break
            if len(candidates) >= want:
                break
    except ma_queue.MAQueueError as exc:
        res["outcome"] = "unreadable"
        res["reason"] = f"queue_unreadable:{str(exc)[:120]}"
        return
    timings["snapshot_s"] = round(clock() - t_phase, 3)
    res["scan"] = {"from": start, "items": len(span_ids), "end_reached": end}
    res["candidates"] = len(candidates)
    res["protected_count"] = len(protected)
    res["watched_count"] = len(watched)
    if not candidates:
        res["next_start"] = start + len(span_ids)
        res["outcome"], res["reason"] = "no_candidates", ""
        return

    outcome, reason = "completed", ""
    abort = None
    t_loop = clock()
    for n, cand in enumerate(candidates):
        if res["attempted"] >= lim.max_deletes:
            outcome, reason = "bounded", "count_limit"
            break
        if clock() - t_loop >= lim.time_budget_s:
            outcome, reason = "bounded", "time_budget"
            break
        qid = cand["queue_item_id"]

        # --- still the ended queue, before anything slower --------------------------
        fresh, why = _ended_look(queue_id, deps, res)
        if fresh is None:
            abort = ("reread_failed", why)
            break
        problem = _ended_problem(fresh, parked, total)
        if problem:
            abort = (problem, qid)
            break
        try:
            pos, item = _locate(queue_id, qid, cand["position"], deps, res)
        except ma_queue.MAQueueError as exc:
            abort = ("locate_failed", f"{qid}:{str(exc)[:120]}")
            break
        if pos is None:
            res["skipped"].append({"queue_item_id": qid, "reason": "disappeared"})
            continue
        if pos < ENDED_HEAD_GUARD and not (
                pos >= ENDED_HEAD_GUARD_BEHIND_A_SONG
                and _first_is_song_now(queue_id, items_fn, lookups, res)):
            res["skipped"].append({"queue_item_id": qid, "reason": "head_guard"})
            continue
        again = classify_item(item, queue_id=queue_id, lookups=lookups)
        if again["verdict"] != V_DELETE or again["token"] != cand["token"]:
            res["skipped"].append({"queue_item_id": qid,
                                   "reason": f"no_longer_stale:{again['reason']}"})
            continue
        belt = _belt(again, lookups)
        if belt != GATE_RETIRED:
            abort = (f"serving_gate_{belt}", qid)
            break

        # --- the last look, then THE ONE WRITE, then prove it -----------------------
        last, why = _ended_look(queue_id, deps, res)
        if last is None:
            abort = ("reread_failed", why)
            break
        problem = _ended_problem(last, parked, total)
        if problem:
            abort = (problem, qid)
            break
        res["attempted"] += 1
        try:
            delete_fn(queue_id, qid)
        except ma_queue.MAQueueError as exc:
            abort = ("delete_error", f"{qid}:{str(exc)[:120]}")
            break
        verify, why = _ended_look(queue_id, deps, res)
        if verify is None:
            abort = ("verify_unreadable", why)
            break
        try:
            still, _ = _locate(queue_id, qid, pos, deps, res)
        except ma_queue.MAQueueError as exc:
            abort = ("verify_unreadable", f"{qid}:{str(exc)[:120]}")
            break
        if still is not None:
            # still there: refused (a restart was already under way), no retry
            abort = ("delete_refused", qid)
            break
        res["deleted"].append(qid)
        total -= 1
        for later in candidates[n + 1:]:
            if later["position"] > pos:
                later["position"] -= 1
        problem = _ended_problem(verify, parked, total)
        if problem == "no_longer_ended" and not _ended_problem(
                dict(verify, ended=True), parked, total):
            # Nothing else changed: the delete itself cleared `ended`. This
            # server would now resume on the parked last item instead of
            # starting over, so the sweep must never run against it again.
            _meta_set(ENDED_BLOCK_KEY, json.dumps(
                {"reason": ENDED_CLEARED_BY_DELETE, "at": _iso(now_dt),
                 "queue_id": queue_id, "ma_version": version}), db_path)
            logger.error("queue_hygiene_ended_sweep_blocked queue=%s "
                         "reason=%s ma_version=%s (a delete cleared Music "
                         "Assistant's ended flag; the ended sweep is off "
                         "until an operator clears the block)", queue_id,
                         ENDED_CLEARED_BY_DELETE, version)
            abort = (ENDED_CLEARED_BY_DELETE, qid)
            break
        if problem:
            abort = (f"{problem}_after_delete", qid)
            break

    timings["deletes_s"] = round(clock() - t_loop, 3)
    if abort:
        outcome, reason = "aborted", f"{abort[0]}:{abort[1]}"
    for s in res["skipped"]:
        key = s.get("reason") or "skipped"
        res["retained_reasons"][key] = res["retained_reasons"].get(key, 0) + 1

    # --- closing: the stretch that was read, then the whole queue if in doubt ---
    if res["attempted"]:
        t_phase = clock()
        span = _read_span(queue_id, deps, res, start,
                          len(span_ids) + PREFIX_CLOSING_MARGIN)
        clean = False
        if span is not None:
            in_span = set(span)
            clean = (not any(i in in_span for i in res["deleted"])
                     and check_subsequence(protected, span)["ok"]
                     and check_subsequence(watched, span)["ok"])
        res["closing"] = "span" if clean else "whole_queue"
        if not clean:
            outcome, reason = _close_sweep_on_whole_queue(
                queue_id, res, deps, protected, watched, outcome, reason,
                now_dt=now_dt, db_path=db_path)
        timings["closing_s"] = round(clock() - t_phase, 3)

    reached = len(res["deleted"]) + len(res["unconfirmed"]) + len(res["skipped"])
    res["remaining"] = max(0, len(candidates) - reached) + len(res["unconfirmed"])
    res["more_remaining"] = res["remaining"] > 0 or not end
    if outcome == "completed" and res["more_remaining"]:
        outcome, reason = "bounded", "scan_limit"
    # Where the next slice may begin looking: the first candidate this one
    # did not reach, else the end of what it read (less what it removed).
    left = [c["position"] for c in candidates[reached:]]
    res["next_start"] = max(0, (min(left) if left else
                                start + len(span_ids) - len(res["deleted"]))
                            - LOCATE_WINDOW)
    res["outcome"], res["reason"] = outcome, reason


def _close_sweep_on_whole_queue(queue_id, res, deps, protected, watched,
                                outcome, reason, *, now_dt, db_path
                                ) -> tuple[str, str]:
    """The closing check of a sweep slice on the WHOLE queue, with the
    latch rules of a playing-queue pass: an unreadable queue after a
    removal, or a protected id missing or out of order, trips the latch; a
    removed id still present is unconfirmed; a watched id that changed is
    reported."""
    observed = _read_whole_queue(queue_id, deps, res=res)
    if observed is None:
        trip_latch(LATCH_CLOSING_UNREADABLE, queue_id=queue_id,
                   pass_id=res["pass_id"],
                   detail={"deleted": list(res["deleted"]),
                           "attempted": res["attempted"],
                           "pass_outcome": f"{outcome}:{reason}",
                           "mode": "ended_sweep"},
                   now=now_dt, db_path=db_path)
        res["latch_tripped"] = True
        return "latch_tripped", LATCH_CLOSING_UNREADABLE
    seen = set(observed)
    res["unconfirmed"] = [i for i in res["deleted"] if i in seen]
    if res["unconfirmed"]:
        res["deleted"] = [i for i in res["deleted"] if i not in seen]
        outcome, reason = "aborted", f"delete_unconfirmed:{res['unconfirmed'][0]}"
    check = check_subsequence(protected, observed)
    if not check["ok"]:
        trip_latch(LATCH_PROTECTED_VIOLATED, queue_id=queue_id,
                   pass_id=res["pass_id"],
                   detail={"missing": check["missing"][:DIAG_ID_CAP],
                           "missing_count": len(check["missing"]),
                           "reordered": check["reordered"][:DIAG_ID_CAP],
                           "reordered_count": len(check["reordered"]),
                           "protected_count": len(protected),
                           "observed_count": len(observed),
                           "deleted": list(res["deleted"])[:DIAG_ID_CAP],
                           "attempted": res["attempted"],
                           "pass_outcome": f"{outcome}:{reason}",
                           "mode": "ended_sweep"},
                   now=now_dt, db_path=db_path)
        res["latch_tripped"] = True
        return "latch_tripped", LATCH_PROTECTED_VIOLATED
    watch = check_subsequence(watched, observed)
    if not watch["ok"]:
        res["watched_anomalies"] = {"missing": watch["missing"][:DIAG_ID_CAP],
                                    "reordered": watch["reordered"][:DIAG_ID_CAP]}
        logger.warning("queue_hygiene_watched_item_changed queue=%s pass=%s "
                       "missing=%d reordered=%d (ended sweep; not the "
                       "customer's music; not latched)", queue_id,
                       res["pass_id"][:8], len(watch["missing"]),
                       len(watch["reordered"]))
    return outcome, reason


def status(db_path=None) -> dict[str, Any]:
    """Compact read-only state for a status surface: permission, latch,
    last mutating pass. No queue read."""
    import settings
    permitted = settings.queue_hygiene_permitted()   # never raises
    latch = latch_state(db_path)
    last = _last_pass_at(db_path)
    # armed: automatic triggers exist. Whether a ROUTINE pass may
    # MUTATE is still `permitted` (the setting) together with a clear
    # latch. `mandatory_triggers` names the triggers that reconcile
    # ownership even when `permitted` is false -- a distinct question from
    # both, and one an operator reading a status page must be able to
    # answer without reading this file.
    import queue_hygiene_triggers
    return {"permitted": permitted, "armed": True,
            "triggers": list(queue_hygiene_triggers.TRIGGERS),
            "mandatory_triggers": list(queue_hygiene_triggers.MANDATORY),
            "latch": latch, "last_pass_at": None if last is None else _iso(last),
            "limits": {"max_deletes": MAX_DELETES_PER_PASS,
                       "time_budget_s": PASS_TIME_BUDGET_S,
                       "min_gap_s": MIN_PASS_GAP_S}}
