"""Calendar-driven station announcements.

A calendar event whose summary begins with ANNOUNCE (or ANNOUNCE EXACT)
is not DJ context -- it is intentional, operator-authored, finite station
programming. This module owns the OCCURRENCE side of that programming:
identity, durable lifecycle, timing, and the decision to commit one to
air. Everything downstream of that decision deliberately reuses the
trusted finite-program machinery: an announcement on the air IS a
dj_breaks row (purpose "announcement"), with the same token, audio
serving, atomic claims, boundary gate, tombstones, queue-hygiene
ownership and completion evidence as every break.

OCCURRENCE IDENTITY. Home Assistant's supported `calendar.get_events`
service returns only {start, end, summary, description, location} for
every provider -- Core filters the response through LIST_EVENT_FIELDS,
so a provider UID or recurrence id is NEVER available on this path
(verified against Core 2026.8.3). Identity is therefore the strongest
material that actually exists: the SOURCE CALENDAR plus the OCCURRENCE
START INSTANT. Editing the summary of an occurrence keeps its identity,
so an already-aired announcement whose wording is touched up afterwards
can never air a second time; the trade is that two distinct ANNOUNCE
events on the SAME calendar at the SAME instant collide (the first
observed wins, the collision is logged). Recurring events differ per
occurrence by start, so every instance is distinct.

TIMING. An occurrence becomes eligible at its scheduled start, waits for
a safe natural music boundary (the same structural Flow-mode gate every
break uses -- active music is never interrupted), and may air late up to
station.announcements.late_air_minutes. Past that it expires and stays
expired: stale copy never airs hours later.

DURABILITY. Occurrences live in BASE_DIR/announcements_state.json,
written atomically. A restart before air keeps the occurrence; a restart
while committed re-adopts the outcome from the dj_breaks row (or, when
the row has been reaped, from the retired-token ledger); a spent or
expired occurrence never comes back. In-memory state decides nothing.

The integration OBSERVES the calendars and posts what it saw; a feed
that is temporarily unreadable removes nothing here (an occurrence is
cancelled only when its source reported HEALTHY and the event is gone
while its start is still in the future -- that is an operator deletion,
not an outage)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import announce_copy
import paths
import service_clock

logger = logging.getLogger("musicbrain")

STATE_VERSION = 1

# --- occurrence lifecycle ----------------------------------------------------
#
# scheduled  observed, parsed, waiting for its start (or already inside
#            its late window and waiting for a boundary/commit)
# committed  a dj_breaks row exists for it; the row's own lifecycle
#            (planned/rendering/ready/queued/airing) is the live truth
# spent      proof of air (or of retirement): never airs again
# expired    the late window closed, or the outcome became unprovable:
#            never airs
# invalid    a directive that cannot air (empty payload, all-day/no-time,
#            payload too long); surfaced to the operator, never silent
SCHEDULED = "scheduled"
COMMITTED = "committed"
SPENT = "spent"
EXPIRED = "expired"
INVALID = "invalid"

TERMINAL_STATES = (SPENT, EXPIRED)

#: Late-air tolerance bounds (minutes); the default lives in settings.
LATE_AIR_MIN = 5
LATE_AIR_MAX = 120

#: One sync may carry at most this many directive events; one store may
#: hold at most OCC_CAP occurrences (newest starts win). Both are
#: safety valves, not expected operating points.
SYNC_EVENT_CAP = 64
OCC_CAP = 400
#: Terminal occurrences are kept for dedupe and Air Check context, then
#: pruned once their start is comfortably in the past.
RETAIN_TERMINAL_DAYS = 14

#: A commit whose render/insert keeps failing is retried across passes,
#: but never unboundedly inside one window.
MAX_ATTEMPTS = 3

INVALID_ALL_DAY = "all_day_unsupported"

# --- calendar selection --------------------------------------------------------
#
# A calendar is broadcast-eligible ONLY while it is selected. The selection
# is what the integration reports: every selected calendar appears in a
# sync's `sources` (healthy or failed); a calendar missing from `sources`
# has been deselected (an empty `sources` means none is selected). So:
#
#   scheduled / invalid    -> expired, SOURCE_DESELECTED (history kept)
#   committed, not on air  -> its row is revoked (a queued item is then
#                             removed by queue hygiene / served as silence);
#                             the occurrence expires SOURCE_DESELECTED, or
#                             UNCONFIRMED_AFTER_INSERT once MA had it
#   airing                 -> left alone: nothing on the air is interrupted
#
# The answer is asked again at every later step -- planning, the carrier
# bind, and immediately before the queue claim -- so a deselection that
# lands mid-render or mid-insert still keeps the words off the air.
# Re-selecting a calendar revives an occurrence withdrawn ONLY by
# deselection that never reached MA. SOURCE_DESELECTED is an EXPIRED
# reason, not a new state, so a store written here stays readable by an
# older build (rollback-safe).
SOURCE_DESELECTED = "source_deselected"
#: An occurrence born as the twin of one already aired, airing or pending
#: on another calendar id (same instant, same words): a renamed or
#: re-added calendar is a new identity, and must not air the event again.
DUPLICATE_OF = "duplicate_of:"
#: D7-1 (Lab, Delta 7): an ANNOUNCE NOW occurrence -- calendar or typed --
#: whose same words had aired on its speaker a moment before (announce_now's
#: DEDUPE_WINDOW_S rule): not aired again, and not marked as aired by that
#: other airing. An EXPIRED reason (`not_repeated:already_announced`), not a
#: new state, like SOURCE_DESELECTED.
NOT_REPEATED = "not_repeated"

# --- hand-off evidence (the no-replay contract) --------------------------------
#
# An announcement is safety-biased: a duplicate airing is worse than a
# lost one. The observer polls Music Assistant every few seconds, so a
# one-line announcement can be inserted, play in full and be gone without
# its airing ever being seen -- and a row that ends 'missed' after that is
# NOT evidence that it never aired. So retry is gated on the opposite
# question: is there authoritative evidence it NEVER reached MA?
#
# An announcement row has exactly one door into Music Assistant:
# dj_engine.try_insert's atomic ready->queued claim, taken only by
# _insert_ready below (the DJ's schedule_pass never adopts an announcement
# row). try_insert calls our before_claim hook immediately before that
# claim, and the hook durably writes `handoff` into this store -- if the
# write fails, there is no claim. So:
#
#   no handoff for the row's token   the claim was never taken: the row
#                                    never reached MA -> may be retried
#   handoff 'pending'                the claim was (about to be) taken
#   handoff 'inserted'               MA accepted the insert call
#   handoff 'uncertain'              the insert call raised, and the
#                                    failure cannot prove non-delivery
#   handoff 'not_delivered'          the insert call raised and MA provably
#                                    never received it (connection refused
#                                    or unreachable, name not resolved --
#                                    never an HTTP status): the only
#                                    post-claim retry
#
# A row that reached MA and then ended without confirmed completion is
# EXPIRED with reason UNCONFIRMED_AFTER_INSERT, never rescheduled -- unless
# the player reported it on air (air_start), which is proof of air: SPENT.
HANDOFF_PENDING = "pending"
#: An occurrence whose copy rides an ordinary DJ
#: break instead of a row of its own. The occurrence's break_token is then
#: the DJ break's token, and every rule above holds unchanged -- the one
#: door into Music Assistant is the DJ's try_insert, which writes the same
#: pre-claim hand-off note through carrier_before_claim.
CARRIER_DJ_BREAK = "dj_break"
#: A carried occurrence's origin; how it was finally SAID (the DJ's own
#: words, or the floor reading it verbatim) is adopted from the row.
ORIGIN_DJ_BREAK = "dj_break"
HANDOFF_INSERTED = "inserted"
HANDOFF_UNCERTAIN = "uncertain"
HANDOFF_NOT_DELIVERED = "not_delivered"
UNCONFIRMED_AFTER_INSERT = "unconfirmed_after_insert"

_pass_lock = threading.Lock()
_state_lock = threading.Lock()


# --- durable state -----------------------------------------------------------

def _state_path() -> Path:
    return paths.BASE_DIR / "announcements_state.json"


def empty_state() -> dict[str, Any]:
    return {"version": STATE_VERSION, "synced_at": None,
            "sources": {}, "occurrences": {}}


class StoreUnavailable(RuntimeError):
    """The durable occurrence store exists but cannot be trusted.

    FAIL CLOSED. The store is the memory of what already aired: reading a
    corrupt one as empty would make every aired occurrence still on the
    calendar eligible again. So nothing is scheduled, nothing is written
    over the bad file (it stays exactly as found, for diagnosis), and the
    problem is surfaced (log + forensics once, /health/problems and the
    Station card continuously) until the operator repairs or restores it.
    `str(exc)` is the reason code."""


STORE_CORRUPT = "store_corrupt"              # not JSON
STORE_UNREADABLE = "store_unreadable"        # cannot be read at all
STORE_INVALID = "store_schema_invalid"       # JSON, but not a store we wrote
STORE_MISSING_WITH_HISTORY = "store_missing_with_history"

_VALID_STATES = (SCHEDULED, COMMITTED, SPENT, EXPIRED, INVALID)
_store_problem_seen: tuple | None = None


def load_state() -> dict[str, Any]:
    """The durable store, or StoreUnavailable. Only a GENUINELY ABSENT file
    is a first run (an empty store); a missing file while announcement rows
    still exist in dj_breaks means the store was lost, which is as unsafe
    as a corrupt one."""
    path = _state_path()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if _announcement_history_exists():
            raise _unavailable(STORE_MISSING_WITH_HISTORY, path)
        return empty_state()
    except (OSError, UnicodeDecodeError) as exc:
        raise _unavailable(STORE_UNREADABLE, path) from exc
    try:
        raw = json.loads(text)
    except ValueError as exc:
        raise _unavailable(STORE_CORRUPT, path) from exc
    if _schema_problem(raw):
        raise _unavailable(STORE_INVALID, path)
    raw.setdefault("sources", {})
    raw.setdefault("synced_at", None)
    return raw


def _schema_problem(raw: Any) -> str | None:
    """Is this a store this module wrote? Only the fields the lifecycle
    relies on are required; anything else is left alone."""
    if not isinstance(raw, dict) or raw.get("version") != STATE_VERSION:
        return "version"
    occs = raw.get("occurrences")
    if not isinstance(occs, dict):
        return "occurrences"
    if not isinstance(raw.get("sources", {}), dict):
        return "sources"
    for oid, occ in occs.items():
        if not isinstance(occ, dict) or occ.get("id") != oid:
            return f"occurrence {oid!r}"
        if occ.get("state") not in _VALID_STATES:
            return f"occurrence {oid!r} state"
        for key in ("source", "start", "mode", "payload"):
            if not isinstance(occ.get(key), str):
                return f"occurrence {oid!r} {key}"
        if not isinstance(occ.get("handoff"), (dict, type(None))):
            return f"occurrence {oid!r} handoff"
        if not isinstance(occ.get("break_token"), (str, type(None))):
            return f"occurrence {oid!r} break_token"
        attempts = occ.get("attempts", 0)
        if not isinstance(attempts, int) or isinstance(attempts, bool):
            return f"occurrence {oid!r} attempts"
        for key in ("end", "origin", "spoken_text", "aired_at",
                    "expire_reason", "invalid_reason", "updated_at",
                    "voice_request"):
            if not isinstance(occ.get(key), (str, type(None))):
                return f"occurrence {oid!r} {key}"
        if not isinstance(occ.get("voice"), (dict, type(None))):
            return f"occurrence {oid!r} voice"
    return None


def _announcement_history_exists() -> bool:
    """Has this installation ever minted an announcement row (within the
    dj_breaks retention)? Unknown counts as yes: fail closed."""
    import sqlite3
    try:
        import dj_engine
        c = dj_engine._connect(None)
        try:
            row = c.execute(
                "SELECT 1 FROM dj_breaks WHERE telemetry LIKE ? "
                "OR telemetry LIKE ? LIMIT 1",
                ('%"purpose": "announcement"%',
                 f'%"carrier": "{CARRIER_DJ_BREAK}"%')).fetchone()
        finally:
            c.close()
        return row is not None
    except sqlite3.OperationalError as exc:
        return "no such table" not in str(exc)
    except Exception:  # noqa: BLE001
        return True


def _unavailable(reason: str, path: Path) -> StoreUnavailable:
    """Build the exception; say so loudly ONCE per distinct problem (the
    scheduler asks every few seconds)."""
    global _store_problem_seen
    try:
        st = path.stat()
        signature = (reason, st.st_mtime_ns, st.st_size)
    except OSError:
        signature = (reason, None, None)
    if signature != _store_problem_seen:
        _store_problem_seen = signature
        logger.error("announcements store %s (%s): announcements are held "
                     "until it is repaired; the file is left untouched",
                     reason, path)
        try:
            import dj_forensics
            dj_forensics.append({"event": "announcement_store_unavailable",
                                 "at": service_clock.legacy_now().isoformat(),
                                 "reason": reason, "path": str(path)})
        except Exception:  # noqa: BLE001
            logger.debug("store problem forensics failed", exc_info=True)
    return StoreUnavailable(reason)


def store_problem() -> str | None:
    """The store's trust problem right now, or None. For health and the
    Station card; never raises."""
    try:
        load_state()
        return None
    except StoreUnavailable as exc:
        return str(exc)
    except Exception:  # noqa: BLE001
        return STORE_UNREADABLE


def _save_state(state: dict[str, Any]) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(state, ensure_ascii=False, indent=1, default=str)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent),
                               prefix=".announcements-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# --- identity ----------------------------------------------------------------

_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _parse_dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or _DATE_ONLY_RE.match(value.strip()):
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None


def occurrence_id(source: str, start: str) -> str:
    """sha1 of the source calendar and the start INSTANT.

    An aware start is keyed by its epoch second, so the same instant
    written with a different UTC offset stays the same occurrence. A
    naive or date-only start is keyed by its normalized string -- the
    only stability that exists for it."""
    dt = _parse_dt(start)
    if dt is not None and dt.tzinfo is not None:
        key = f"{source}|{int(dt.timestamp())}"
    else:
        key = f"{source}|{str(start).strip()}"
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def _start_local(occ: dict[str, Any], local_now: datetime) -> datetime | None:
    """The occurrence's start on the station clock; a naive start is read
    as station-local time. None for unreadable or date-only starts."""
    dt = _parse_dt(occ.get("start"))
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=local_now.tzinfo)
    return dt.astimezone(local_now.tzinfo)


def _payload_sha(mode: str, payload: str) -> str:
    return hashlib.sha1(f"{mode}|{payload}".encode("utf-8")).hexdigest()[:12]


# --- observation sync (the integration's report of the calendars) ------------

def _selected(state: dict[str, Any], source: str) -> bool:
    # A Request Line announcement belongs to no calendar: no calendar sync can
    # deselect it, withdraw it or treat it as an operator deletion.
    return source == REQUEST_SOURCE or source in (state.get("sources") or {})


def _instant_key(start: Any) -> str:
    dt = _parse_dt(start)
    if dt is not None and dt.tzinfo is not None:
        return str(int(dt.timestamp()))
    return str(start or "").strip()


def _reached_ma(occ: dict[str, Any]) -> bool:
    handoff = occ.get("handoff") or {}
    return bool(handoff) and handoff.get("state") != HANDOFF_NOT_DELIVERED


def _twin(occs: dict[str, Any], oid: str, start: Any,
          payload_sha: str | None) -> str | None:
    """Another occurrence of the same instant and words that is aired,
    on its way to air, or pending on a selected calendar -- whose twin
    must therefore never air. A twin withdrawn by deselection, or that
    expired unaired, does not count."""
    key = _instant_key(start)
    for other in occs.values():
        if other["id"] == oid or other.get("payload_sha") != payload_sha \
                or _instant_key(other.get("start")) != key:
            continue
        st, why = other["state"], other.get("expire_reason")
        if st in (SPENT, COMMITTED, SCHEDULED) or (
                st == EXPIRED and why == UNCONFIRMED_AFTER_INSERT):
            return other["id"]
    return None


def _withdraw(occ: dict[str, Any], stamp: str, db_path=None) -> bool:
    """Deselection, for one occurrence. True when anything changed."""
    if occ["state"] in (SCHEDULED, INVALID):
        occ.update(state=EXPIRED, expire_reason=SOURCE_DESELECTED,
                   updated_at=stamp)
        return True
    if occ["state"] != COMMITTED:
        return False
    if occ.get("now_request_id"):
        # ANNOUNCE NOW: cancellable until the audio is handed to MA
        import announce_now
        try:
            rec = announce_now.cancel(occ["now_request_id"])
        except KeyError:
            return False
        if rec.get("state") == announce_now.CANCELLED:
            occ.update(state=EXPIRED, expire_reason=SOURCE_DESELECTED, updated_at=stamp)
            return True
        return False
    import dj_engine
    token = occ.get("break_token") or ""
    row = dj_engine.get_break(token, db_path)
    if row is not None and row["state"] in ("planned", "rendering", "ready",
                                            "queued"):
        dj_engine.revoke(token, service_clock.legacy_now(), db_path,
                         reason="announcement_source_deselected")
        logger.info("announcement %s: calendar %s deselected; %s row %s "
                    "revoked before air", occ["id"], occ["source"],
                    row["state"], token[:8])
    return False        # the row's outcome is adopted by reconciliation



def observe(payload: dict[str, Any], now: datetime | None = None
            ) -> dict[str, Any]:
    """Reconcile one observation sync into the durable store.

    The integration reports the ANNOUNCE-prefixed events it found on the
    selected calendars, plus each source's health. Upserts follow the
    identity rules above; removal is conservative: only a HEALTHY
    source's missing, still-future, not-yet-committed occurrence is
    treated as deleted by the operator. Terminal occurrences are never
    resurrected, whatever the feed says."""
    if not isinstance(payload, dict):
        raise ValueError("observation payload must be an object")
    events = payload.get("events")
    if not isinstance(events, list) or len(events) > SYNC_EVENT_CAP:
        raise ValueError(f"events must be a list of at most {SYNC_EVENT_CAP}")
    sources = payload.get("sources")
    if not isinstance(sources, dict):
        raise ValueError("sources must be an object of source -> status")

    import dj_context
    now_dt = now or service_clock.legacy_now()
    local_now = dj_context.station_now(now_dt)
    stamp = (local_now or now_dt).isoformat()

    accepted, invalid_n, removed, collisions = 0, 0, 0, 0
    with _state_lock:
        state = load_state()
        occs: dict[str, Any] = state["occurrences"]
        # The selection FIRST: a calendar renamed in one step (old id gone,
        # new id present) must have its old copy withdrawn before the new
        # one is judged, or the new one would be refused as its twin.
        state["sources"] = {str(k): str(v) for k, v in sources.items()}
        # The ONE calendar the integration may change for ParlorWave (the
        # dedicated ParlorWave Announcements calendar) and what it allows.
        # Reported by the integration, which checks it again at every write;
        # absent (an older integration, none set up): every calendar is read
        # only here.
        state["calendar_writes"] = _calendar_writes(payload.get("writable"), state["sources"])
        withdrawn = 0
        for occ in occs.values():
            if not _selected(state, occ["source"]):
                withdrawn += int(_withdraw(occ, stamp))
        seen: set[str] = set()
        for ev in events:
            if not isinstance(ev, dict):
                continue
            source = str(ev.get("source") or "")
            summary = ev.get("summary")
            start = ev.get("start")
            if not source or not isinstance(summary, str) \
                    or not isinstance(start, str) or not start.strip():
                continue
            if not announce_copy.is_directive(summary):
                continue                     # defense; integration filters
            parsed = announce_copy.parse_summary(summary)
            oid = occurrence_id(source, start)
            if oid in seen:
                collisions += 1
                logger.warning("announcement slot collision on %s @ %s; "
                               "first observed event wins", source, start)
                continue
            seen.add(oid)
            invalid_reason = parsed["invalid_reason"]
            if invalid_reason is None and _parse_dt(start) is None:
                invalid_reason = INVALID_ALL_DAY
            # Announcement voices: the event's voice REQUEST rides the
            # observation as its own field, read from the description's
            # `voice:` line by the integration. It is stored as a bounded
            # string and nothing more -- resolution and authorization
            # happen at commit, against the registry, never here.
            voice_request = announce_copy.normalize_voice_request(
                ev.get("voice"))
            recurring = ev.get("recurring") is True
            occ = occs.get(oid)
            if occ is None:
                twin = _twin(occs, oid, start.strip(),
                             _payload_sha(parsed["mode"], parsed["payload"]))
                if twin and not invalid_reason:
                    logger.warning("announcement on %s @ %s duplicates %s "
                                   "(renamed or re-added calendar?); it "
                                   "will not air again", source, start,
                                   twin)
                occs[oid] = {
                    "id": oid, "source": source,
                    "start": start.strip(),
                    "end": (str(ev.get("end")).strip()
                            if isinstance(ev.get("end"), str) else None),
                    "mode": parsed["mode"], "payload": parsed["payload"],
                    "payload_sha": _payload_sha(parsed["mode"],
                                                parsed["payload"]),
                    "state": INVALID if invalid_reason else SCHEDULED,
                    "invalid_reason": invalid_reason,
                    "first_seen": stamp, "updated_at": stamp,
                    "break_token": None, "origin": None,
                    "spoken_text": None, "aired_at": None,
                    "attempts": 0, "expire_reason": None,
                    "edited_after_commit": False,
                    "voice_request": voice_request, "voice": None,
                    "recurring": recurring,
                }
                if twin and not invalid_reason:
                    occs[oid].update(state=EXPIRED,
                                     expire_reason=DUPLICATE_OF + twin)
                accepted += 1
                if invalid_reason:
                    invalid_n += 1
                continue
            if (occ["state"] == EXPIRED
                    and occ.get("expire_reason") == SOURCE_DESELECTED
                    and not _reached_ma(occ)
                    and not _twin(occs, oid, occ.get("start"),
                                  occ.get("payload_sha"))):
                # re-selected before its window closed and never handed to
                # MA: it is pending again (reconciliation still expires it
                # if the window has passed)
                occ.update(state=SCHEDULED, expire_reason=None,
                           break_token=None, handoff=None, carrier=None,
                           updated_at=stamp)
            if occ["state"] in TERMINAL_STATES:
                continue                     # aired/expired stays that way
            occ["recurring"] = recurring
            new_sha = _payload_sha(parsed["mode"], parsed["payload"])
            if occ["state"] == COMMITTED:
                if new_sha != occ.get("payload_sha") \
                        or voice_request != occ.get("voice_request"):
                    occ["edited_after_commit"] = True
                    occ["updated_at"] = stamp
                continue                     # committed copy stays committed
            if (new_sha != occ.get("payload_sha")
                    or occ.get("invalid_reason") != invalid_reason):
                occ.update(mode=parsed["mode"], payload=parsed["payload"],
                           payload_sha=new_sha,
                           state=INVALID if invalid_reason else SCHEDULED,
                           invalid_reason=invalid_reason, updated_at=stamp)
            if voice_request != occ.get("voice_request"):
                # a voice edit before commit wins, like a payload edit
                occ.update(voice_request=voice_request, updated_at=stamp)
            if invalid_reason:
                invalid_n += 1

        # operator deletions: healthy source, still-future start, not
        # committed, not terminal, and gone from this sync's view
        healthy = {s for s, st in sources.items()
                   if str(st).lower() == "healthy"}
        if local_now is not None and healthy:
            for oid in list(occs):
                occ = occs[oid]
                if oid in seen or occ["source"] not in healthy:
                    continue
                if occ["state"] not in (SCHEDULED, INVALID):
                    continue
                start_dt = _start_local(occ, local_now)
                if start_dt is not None and start_dt <= local_now:
                    continue                 # inside/past its window: keep
                del occs[oid]
                removed += 1

        state["synced_at"] = stamp
        _prune(state, local_now)
        _save_state(state)
    return {"ok": True, "accepted": accepted, "invalid": invalid_n,
            "removed": removed, "collisions": collisions,
            "withdrawn": withdrawn,
            "tracked": len(state["occurrences"])}


def _prune(state: dict[str, Any], local_now: datetime | None) -> None:
    occs = state["occurrences"]
    if local_now is not None:
        horizon = local_now - timedelta(days=RETAIN_TERMINAL_DAYS)
        for oid in list(occs):
            occ = occs[oid]
            if occ["state"] not in TERMINAL_STATES:
                continue
            start_dt = _start_local(occ, local_now)
            if start_dt is not None and start_dt < horizon:
                del occs[oid]
    if len(occs) > OCC_CAP:
        by_start = sorted(occs.values(),
                          key=lambda o: str(o.get("start") or ""))
        for occ in by_start[:len(occs) - OCC_CAP]:
            occs.pop(occ["id"], None)


# --- the scheduler pass --------------------------------------------------------

def _session_id(session: Any) -> str:
    """The production playback-session contract (playback._SESSION_COLS):
    the key is `session_id`. A real session has no `id`."""
    if not isinstance(session, dict):
        return ""
    return str(session.get("session_id") or "")


def scheduler_pass(session: dict[str, Any], queue_id: str,
                   now: datetime | None = None,
                   deps: dict[str, Any] | None = None,
                   db_path=None) -> str:
    """One planning pass, riding the same hooks as news: every playback
    tick and every music start. Never raises to its caller; one pass at
    a time. Returns a short reason word for tests and traces."""
    deps = deps or {}
    import settings as settings_mod
    cfg = settings_mod.announcements_config()
    if cfg.get("problem"):
        return "config_unavailable"      # fail closed: intent is uncertain
    if not cfg["enabled"]:
        return "disabled"
    if not queue_id or not _session_id(session):
        return "no_session"
    import dj_context
    now_dt = now or service_clock.legacy_now()
    local_now = dj_context.station_now(now_dt)
    if local_now is None:
        return "station_clock_unknown"
    if not _pass_lock.acquire(blocking=False):
        return "pass_in_progress"
    try:
        return _pass(session, queue_id, now_dt, local_now, cfg, deps, db_path)
    except StoreUnavailable:
        return "store_unavailable"       # fail closed: nothing is scheduled
    finally:
        _pass_lock.release()


def _window_end(start_dt: datetime, cfg: dict[str, Any]) -> datetime:
    return start_dt + timedelta(minutes=int(cfg["late_air_minutes"]))


def _pass(session: dict[str, Any], queue_id: str, now_dt: datetime,
          local_now: datetime, cfg: dict[str, Any],
          deps: dict[str, Any], db_path) -> str:
    import dj_engine
    with _state_lock:
        state = load_state()
        changed = _reconcile_outcomes(state, local_now, cfg, db_path)
        inflight = [o for o in state["occurrences"].values()
                    if o["state"] == COMMITTED]
        # typed lines first: one from an earlier session expires there
        req_due, req_changed = _due_request(state, queue_id, session,
                                            local_now, cfg)
        due = _due_occurrence(state, local_now, cfg, queue_id, session)
        if changed or req_changed:
            _save_state(state)

    now_due = _due_now_mode(state, local_now, cfg)
    if now_due is not None:
        # ANNOUNCE NOW never waits for a boundary: it goes straight to the
        # interruption path (announce_now), idempotent on the occurrence id.
        # Except on a queue this Music Assistant cannot carry ParlorWave's
        # audio in (queue_compat: an Endless Mix). There the listener was
        # promised "your music will continue uninterrupted", and a calendar
        # event is not the listener asking (Owner 2026-11-18): it does not
        # interrupt. It waits inside its NOW window, saying why -- a
        # listener who starts an album, a playlist or a station inside the
        # window gets it then -- and a window that runs out on the mix
        # expires as queue_incompatible (_reconcile_outcomes). Nothing is
        # requested from announce_now, rendered or sent while it waits.
        incompatible = _now_unsafe(queue_id, deps)
        # Alpha 7: the typed line's rule -- it waits only for ParlorWave
        # speech on the air, and follows it directly when it safely can
        hold = incompatible or _program_ahead(queue_id, db_path)
        if hold in SPEECH_WAITS and not _rows_in_flight(inflight):
            followed = _follow_now(now_due, session, queue_id, now_dt,
                                   local_now, cfg, deps, db_path)
            if followed is not None:
                return followed
        if hold in SPEECH_WAITS:
            ahead = _render_ahead(now_due, queue_id, local_now, cfg, deps,
                                  db_path)
            if ahead is not None:
                return ahead
        _note_waiting(now_due.get("id"), hold)
        if hold:
            return hold if incompatible else f"now_waiting:{hold}"
        return _commit_now(now_due, queue_id, local_now, cfg)
    request_hold = None
    if req_due is not None:
        # A Request Line announcement (see the REQUEST LINE section): the
        # same interruption path as a calendar ANNOUNCE NOW, once nothing is
        # ahead of it. While it waits, the rest of this pass still runs: a
        # News event or an announcement already on its way must be able to
        # air, or the two would wait on each other until the window closed.
        # B14 round 4, F6 (Owner 11-30): once one typed announcement has gone
        # ahead of a due ordinary DJ break, the next yields while the DJ
        # reserves it. A prepared break keeps its boundary but no longer
        # prevents hand-over.
        # B14 last chance (Owner 12-01): a line F6 ALONE holds is handed over
        # REQUEST_LAST_CHANCE_S before its deadline instead of expiring. It
        # is decided only after every other hold above came back empty, and
        # announce_now's slots and send gate still apply after the hand-over.
        request_hold = (_now_unsafe(queue_id, deps)
                        or _program_ahead(queue_id, db_path))
        last_chance = False
        f6 = (request_hold in (None,) + SPEECH_WAITS
              and _due_break_turn(state, queue_id, session, now_dt, db_path))
        if f6:
            last_chance = _last_chance(req_due, local_now, cfg)
        speech_only = request_hold in SPEECH_WAITS and (not f6 or last_chance)
        if speech_only and not _rows_in_flight(inflight):
            # Alpha 7: held only by speech on the air -- follow it as a row
            # when it safely can (F6 applies as it would after the speech)
            followed = _follow_now(req_due, session, queue_id, now_dt,
                                   local_now, cfg, deps, db_path)
            if followed is not None:
                return followed
        if speech_only:
            # else rendered while the speech ends (F6 as above)
            ahead = _render_ahead(req_due, queue_id, local_now, cfg, deps,
                                  db_path, source=REQUEST_SOURCE,
                                  now_dt=now_dt, last_chance=last_chance)
            if ahead is not None:
                return ahead
        if not request_hold and f6 and not last_chance:
            request_hold = WAIT_BREAK
        _note_waiting(req_due.get("id"), request_hold)
        _note_plan(req_due.get("id"),
                   PLAN_AFTER_SPEECH if request_hold in SPEECH_WAITS
                   and not (f6 and not last_chance) else None)
        if not request_hold:
            return _commit_now(req_due, queue_id, local_now, cfg,
                               source=REQUEST_SOURCE, now_dt=now_dt,
                               last_chance=last_chance)
    inflight = [o for o in inflight if not o.get("now_request_id")]
    if inflight:
        occ = inflight[0]
        if occ.get("carrier"):
            return "in_flight_carrier"   # the DJ's insert path owns it
        row = dj_engine.get_break(occ.get("break_token") or "", db_path)
        if row is not None and row.get("state") == "ready":
            return _insert_ready(occ, session, queue_id, now_dt, local_now,
                                 cfg, deps, db_path)
        return "in_flight"
    if due is None:
        return f"request_waiting:{request_hold}" if request_hold else "idle"
    prior = _prior_airing(due, db_path)
    if prior == PRIOR_UNKNOWN:
        return "prior_airing_unknown"    # cannot tell: hold, ask again
    if prior is not None:
        return _adopt_prior_airing(due, prior, local_now)
    # A queue this Music Assistant cannot carry (queue_compat, an Endless
    # Mix): no copy, no Smart draft, no TTS for audio that could not air.
    # The occurrence keeps waiting inside its late window -- a listener who
    # starts an album gets it -- and remembers why, so a window that runs
    # out says so (expire_reason queue_incompatible). Before the carrier
    # wait: on such a queue no DJ break will come to carry it either.
    incompatible = _queue_incompatible(queue_id, deps)
    _note_waiting(due.get("id"), incompatible)
    if incompatible:
        return incompatible
    # Alpha 7: the end of a News bulletin is a boundary like a song's end. A
    # line due while News is on its way waits for the bulletin and follows
    # it, before the music resumes -- not the DJ break after the next song.
    news_turn, target = _news_turn(queue_id, deps, db_path)
    if news_turn is not None:
        _note_plan(due.get("id"), PLAN_AFTER_NEWS)
        if target is None:
            return "awaiting_news_end"
        return _commit(due, session, queue_id, now_dt, local_now, cfg, deps,
                       db_path, follow=target)
    if cfg.get("combine_with_dj"):
        waiting = _carrier_wait(due, session, queue_id, now_dt, local_now,
                                cfg, db_path)
        if waiting:
            _note_plan(due.get("id"), PLAN_DJ_BREAK)
            return waiting
    _note_plan(due.get("id"), PLAN_SONG_BOUNDARY)
    replaced: dict[str, Any] = {}
    blocked = _boundary_blocked(session, queue_id, now_dt, deps, db_path,
                                keep_rendered=bool(cfg.get("combine_with_dj")),
                                replaced=replaced)
    if blocked:
        return blocked
    return _commit(due, session, queue_id, now_dt, local_now, cfg, deps,
                   db_path, replaced=replaced or None)


def _reconcile_outcomes(state: dict[str, Any], local_now: datetime,
                        cfg: dict[str, Any], db_path) -> bool:
    # (see the calendar-selection notes at the top: a deselected source's
    # revoked row expires the occurrence; it is never rescheduled)
    """Adopt every committed occurrence's outcome from its row (or the
    retired-token ledger when the row is gone), and expire what the late
    window has passed by. The row is the live truth; this store only
    remembers what must survive the row's retention."""
    import dj_engine
    import program_tokens
    changed = False
    for occ in state["occurrences"].values():
        # a typed line committed to a row (a "next" line, or a NOW line
        # following speech) reconciles from that row like any other
        if occ.get("source") == REQUEST_SOURCE and not (
                occ["state"] == COMMITTED and occ.get("break_token")):
            changed = _reconcile_request(occ, local_now, cfg) or changed
            continue
        start_dt = _start_local(occ, local_now)
        if occ["state"] == COMMITTED and occ.get("now_request_id"):
            changed = _reconcile_now(occ, local_now, cfg) or changed
            continue
        if occ["state"] == COMMITTED:
            token = occ.get("break_token") or ""
            row = dj_engine.get_break(token, db_path)
            if row is None:
                spent = program_tokens.retired_kind(token, db_path) == \
                    program_tokens.KIND_DJ
                occ.update(state=SPENT if spent else EXPIRED,
                           expire_reason=None if spent else "row_lost",
                           updated_at=local_now.isoformat())
                changed = True
            elif row["state"] == "completed":
                occ.update(state=SPENT, aired_at=row.get("updated_at"),
                           spoken_text=(occ.get("spoken_text")
                                        if occ.get("carrier") else
                                        row.get("spoken_text")
                                        or occ.get("spoken_text")),
                           updated_at=local_now.isoformat())
                _adopt_voice_outcome(occ, row.get("telemetry") or {})
                _adopt_delivery(occ, row.get("telemetry") or {})
                occ["confirmation"] = dj_engine.airing_evidence(row)
                changed = True
            elif row["state"] in ("missed", "revoked", "failed"):
                tel = row.get("telemetry") or {}
                _adopt_voice_outcome(occ, tel)
                # what the row can PROVE, recorded with whatever follows
                occ["confirmation"] = dj_engine.airing_evidence(row)
                if tel.get("air_start"):
                    # The player reported it ON AIR before it ended: proof
                    # of air, whatever cut it short. Never again.
                    occ.update(state=SPENT, aired_at=tel.get("air_start"),
                               spoken_text=(occ.get("spoken_text")
                                            if occ.get("carrier") else
                                            row.get("spoken_text")
                                            or occ.get("spoken_text")))
                elif _may_have_reached_ma(occ, token, tel):
                    # Handed to Music Assistant, never confirmed. A short
                    # line can air between two observer polls, so 'missed'
                    # here is not evidence of silence: expire, never replay.
                    occ.update(state=EXPIRED,
                               expire_reason=UNCONFIRMED_AFTER_INSERT)
                else:
                    # Authoritatively never reached MA (failed render,
                    # revoked or timed out while ready, or an insert MA
                    # provably never received): retry inside the window.
                    occ["break_token"] = None
                    occ["handoff"] = None
                    # A carrier was never an attempt of its own: the DJ
                    # break it rode was revoked or failed, and that is the
                    # DJ's lifecycle. Bounded by the combine deadline.
                    occ["carrier"] = None
                    occ.pop("plan", None)    # the next pass decides again
                    occ.pop("follows", None)
                    attempts = int(occ.get("attempts") or 0)
                    # a NOW line (one that followed speech) keeps its own
                    # deadline, never the longer late window
                    end = None if start_dt is None else (
                        _now_deadline(occ, cfg, local_now)
                        if _now_mode_on(occ, cfg)
                        else _window_end(start_dt, cfg))
                    in_window = end is not None and local_now <= end
                    if not _selected(state, occ["source"]):
                        occ.update(state=EXPIRED,
                                   expire_reason=SOURCE_DESELECTED)
                    elif in_window and attempts < MAX_ATTEMPTS:
                        occ["state"] = SCHEDULED
                    else:
                        occ.update(state=EXPIRED,
                                   expire_reason=("attempts_exhausted"
                                                  if attempts >= MAX_ATTEMPTS
                                                  else _waited_out(occ)))
                occ["updated_at"] = local_now.isoformat()
                changed = True
        elif occ["state"] in (SCHEDULED, INVALID):
            if start_dt is None:
                if occ["state"] == SCHEDULED:
                    # unreadable start on a schedulable occurrence
                    occ.update(state=INVALID,
                               invalid_reason=INVALID_ALL_DAY,
                               updated_at=local_now.isoformat())
                    changed = True
                continue
            if local_now > _window_end(start_dt, cfg):
                occ.update(state=EXPIRED,
                           expire_reason=_waited_out(occ),
                           updated_at=local_now.isoformat())
                changed = True
            elif (occ["state"] == SCHEDULED and _now_mode_on(occ, cfg)
                  and local_now > (_now_deadline(occ, cfg, local_now)
                                   or _now_window_end(start_dt, cfg))):
                # an interruption is for NOW: a late one (the service was
                # down, the station idle) expires instead of cutting in;
                # one that waited out its window on an Endless Mix says so
                occ.update(state=EXPIRED, expire_reason=_now_waited_out(occ),
                           updated_at=local_now.isoformat())
                changed = True
    return changed


def _waited_out(occ: dict[str, Any]) -> str:
    """Why a late window closed on an occurrence: the queue it waited on
    could not carry it (queue_compat), or simply time."""
    import queue_compat
    if occ.get("waiting_reason") == queue_compat.BLOCK_REASON:
        return queue_compat.BLOCK_REASON
    return "late_window_passed"


def _now_waited_out(occ: dict[str, Any]) -> str:
    """Why an ANNOUNCE NOW occurrence's interruption window closed unaired:
    it waited on a queue that could not carry it (queue_compat), or behind
    News or program audio that held the air, or it was simply late."""
    import announce_now
    import queue_compat
    why = occ.get("waiting_reason")
    if why in (queue_compat.BLOCK_REASON, announce_now.WAIT_DYNAMIC):
        return why
    if why in SPEECH_WAITS and (occ.get("source") == REQUEST_SOURCE
                                or occ.get("mode") == announce_copy.MODE_NOW):
        return why                       # a calendar NOW waits the same way
    return "now_late"


def _adopt_delivery(occ: dict[str, Any], tel: dict[str, Any]) -> None:
    """A carrier's delivery mode, from its row: 'conversational' (the DJ's
    own words carried the whole message) or 'verbatim_floor'."""
    if occ.get("carrier"):
        mode = (tel.get("announcement_delivery") or {}).get("mode")
        if mode in ("conversational", "verbatim_floor"):
            # a typed line's own `delivery` is next/now: never overwritten
            occ["carrier_delivery" if occ.get("source") == REQUEST_SOURCE
                else "delivery"] = mode


def _adopt_voice_outcome(occ: dict[str, Any], tel: dict[str, Any]) -> None:
    """Copy the render's voice decision (who actually spoke, and why the
    requested voice did not) from the row into the occurrence, so the
    answer outlives the row's retention. Additive: the commit-time block
    (requested / authorized / rejection reason) stays."""
    outcome = tel.get("announcement_voice")
    if not isinstance(outcome, dict):
        return
    voice = dict(occ.get("voice") or {})
    for key in ("resolved_voice_id", "provider", "source", "fallback",
                "reason", "attempts"):
        if key in outcome:
            voice[key] = outcome[key]
    occ["voice"] = voice


PRIOR_UNKNOWN = "unknown"


def _prior_airing(occ: dict[str, Any], db_path) -> str | None:
    """A second line of defence behind the store: does dj_breaks already
    hold a row for THIS occurrence that aired, or was handed to Music
    Assistant? The store says scheduled, but a store restored from an older
    backup (or rebuilt by hand) can say that about something that already
    aired. 'spent' | 'unconfirmed' | None, or PRIOR_UNKNOWN when dj_breaks
    cannot be read: the caller HOLDS the occurrence (neither airs it nor
    records an outcome it cannot prove) and asks again next pass."""
    import dj_engine
    try:
        c = dj_engine._connect(db_path)
        try:
            rows = c.execute(
                "SELECT state, telemetry FROM dj_breaks WHERE telemetry LIKE ?",
                (f'%"occurrence_id": "{occ["id"]}"%',)).fetchall()
        finally:
            c.close()
    except Exception:  # noqa: BLE001 - cannot tell: never guess to air
        logger.warning("announcement prior-airing check failed; holding "
                       "occurrence %s", occ.get("id"), exc_info=True)
        return PRIOR_UNKNOWN
    verdict = None
    for state, tel_raw in rows:
        try:
            tel = json.loads(tel_raw or "{}")
        except ValueError:
            return PRIOR_UNKNOWN
        if not isinstance(tel, dict) or \
                (tel.get("announcement") or {}).get("occurrence_id") != occ["id"]:
            continue
        if state == "completed" or tel.get("air_start"):
            return "spent"
        if state in ("queued", "airing") or (
                tel.get("enqueue")
                and tel.get("enqueue_failure") != "not_delivered"):
            verdict = "unconfirmed"
    return verdict


def _adopt_prior_airing(occ: dict[str, Any], prior: str,
                        local_now: datetime) -> str:
    """Record what dj_breaks proves instead of airing again."""
    with _state_lock:
        state = load_state()
        live = state["occurrences"].get(occ["id"])
        if live is not None and live["state"] == SCHEDULED:
            if prior == "spent":
                live.update(state=SPENT, expire_reason=None)
            else:
                live.update(state=EXPIRED,
                            expire_reason=UNCONFIRMED_AFTER_INSERT)
            live["updated_at"] = local_now.isoformat()
            _save_state(state)
    logger.warning("announcement %s: dj_breaks shows it already %s; not "
                   "airing it again", occ.get("id"),
                   "aired" if prior == "spent" else "went to the player")
    return f"prior_airing:{prior}"


def _may_have_reached_ma(occ: dict[str, Any], token: str,
                         tel: dict[str, Any]) -> bool:
    """Is there ANY evidence this row was handed to Music Assistant? Only
    a 'not_delivered' insert failure counts as proof that it was not; the
    absence of every piece of evidence is the other proof (see the
    hand-off contract above)."""
    handoff = occ.get("handoff") or {}
    if token and handoff.get("token") == token:
        return handoff.get("state") != HANDOFF_NOT_DELIVERED
    if tel.get("enqueue"):          # defence in depth: any claim path
        return tel.get("enqueue_failure") != "not_delivered"
    return False


def _record_handoff(oid: str, token: str, handoff_state: str | None,
                    strict: bool = True) -> bool:
    """Durably note the hand-off of `token` for occurrence `oid`. False --
    and, for the pre-claim write, NO claim -- when the occurrence no longer
    owns this row or the store cannot be written."""
    try:
        with _state_lock:
            state = load_state()
            occ = state["occurrences"].get(oid)
            if occ is None or occ.get("state") != COMMITTED \
                    or occ.get("break_token") != token:
                return False
            if handoff_state is None:
                occ["handoff"] = None
            else:
                occ["handoff"] = {"token": token, "state": handoff_state,
                                  "at": service_clock.legacy_now().isoformat(
                                      timespec="seconds")}
            _save_state(state)
        return True
    except Exception:  # noqa: BLE001
        if strict:
            raise
        logger.warning("announcement hand-off note (%s) not saved; the "
                       "earlier pre-claim evidence stands", handoff_state,
                       exc_info=True)
        return False


#: A calendar ANNOUNCE NOW interrupts only this long past its start (the
#: same bound as a waiting API request, announce_now.REQUEST_TTL_S).
NOW_LATE_S = 600


def _now_mode_on(occ: dict[str, Any], cfg: dict[str, Any]) -> bool:
    """An ANNOUNCE NOW occurrence takes the interruption path only while
    station.announcements.now_enabled is on. Off (the default), it is an
    ordinary announcement of the exact words, at the next boundary."""
    return occ.get("mode") == announce_copy.MODE_NOW and bool(cfg.get("now_enabled"))


def _now_window_end(start_dt: datetime, cfg: dict[str, Any]) -> datetime:
    return min(_window_end(start_dt, cfg), start_dt + timedelta(seconds=NOW_LATE_S))


def _now_deadline(occ: dict[str, Any], cfg: dict[str, Any],
                  local_now: datetime) -> datetime | None:
    """THE deadline of an ANNOUNCE NOW occurrence (B3, Lab Part A on Delta 4):
    the instant after which it may not air, whichever stage it is in. A typed
    request's is fixed when it is typed (`now_deadline`); a calendar one's is
    its NOW window. The scheduler expires by it, hands announce_now what is
    left of it (expires_in), and closes a hand-over still unsent when it
    passes. None for an unreadable start."""
    stored = _parse_dt(occ.get("now_deadline"))
    if stored is not None and stored.tzinfo is not None:
        return stored.astimezone(local_now.tzinfo)
    start = _start_local(occ, local_now)
    return None if start is None else _now_window_end(start, cfg)


def _due_now_mode(state: dict[str, Any], local_now: datetime,
                  cfg: dict[str, Any]) -> dict[str, Any] | None:
    """The earliest due ANNOUNCE NOW occurrence on a selected calendar."""
    due = [o for o in state["occurrences"].values()
           if o["state"] == SCHEDULED and _now_mode_on(o, cfg)
           and o["source"] != REQUEST_SOURCE
           and _selected(state, o["source"])
           and (start := _start_local(o, local_now)) is not None
           and start <= local_now
           and local_now <= (_now_deadline(o, cfg, local_now) or start)]
    due.sort(key=lambda o: str(o.get("start") or ""))
    return due[0] if due else None


def _commit_now(occ: dict[str, Any], queue_id: str, local_now: datetime,
                cfg: dict[str, Any], source: str = "calendar",
                now_dt: datetime | None = None, last_chance: bool = False) -> str:
    """Hand a due ANNOUNCE NOW occurrence to announce_now (once: the request
    key is the occurrence id, so a repeated pass returns the same request).
    A Request Line occurrence is keyed `rl:<id>`, a calendar one `cal:<id>`.
    B3: announce_now is handed what is LEFT of the occurrence's deadline, so
    a hand-over late in the window never buys a fresh ten minutes."""
    import announce_now
    key = "rl" if source == REQUEST_SOURCE else "cal"
    deadline = _now_deadline(occ, cfg, local_now)
    left = None if deadline is None else (deadline - local_now).total_seconds()
    try:
        rec = announce_now.submit(occ["payload"], voice_id=occ.get("voice_request"),
                                  request_id=f"{key}:{occ['id']}", source=source,
                                  queue_id=queue_id, expires_in=left)
    except announce_now.Refused as exc:
        if exc.reason == announce_now.REFUSED_BUSY:
            return "now_busy"            # stays scheduled: the next pass asks again
        if exc.reason == announce_now.REFUSED_LATE:
            with _state_lock:
                state = load_state()
                o = state["occurrences"].get(occ["id"])
                if o and o["state"] == SCHEDULED:
                    o.update(state=EXPIRED, expire_reason=_now_waited_out(o),
                             updated_at=local_now.isoformat())
                    _save_state(state)
            return "now_late"
        if exc.reason == announce_now.REFUSED_DISABLED \
                and source != REQUEST_SOURCE:
            return "now_disabled"        # switched off just now: the next pass
                                         # airs it at a boundary, as EXACT
        if exc.reason == announce_now.REFUSED_DISABLED:
            _expire_request(occ["id"], REQUEST_SWITCHED_OFF, local_now)
            return "now_disabled"        # a typed request is cancelled, never
                                         # moved to a boundary
        with _state_lock:
            state = load_state()
            o = state["occurrences"].get(occ["id"])
            if o and o["state"] == SCHEDULED:
                o.update(state=EXPIRED, expire_reason=f"now_refused:{exc.reason}",
                         updated_at=local_now.isoformat())
                _save_state(state)
        return "now_refused"
    # bound to a request still live with the same words (duplicate_of): its
    # airing is still to come, after this occurrence was due, so its outcome
    # is this one's. A NOT_REPEATED record is this occurrence's OWN (D7-1).
    rid = rec.get("duplicate_of") or rec["id"]
    not_repeated = rec.get("state") == announce_now.NOT_REPEATED
    with _state_lock:
        state = load_state()
        o = state["occurrences"].get(occ["id"])
        if o and o["state"] == SCHEDULED:
            o.update(state=COMMITTED, now_request_id=rid, committed_at=local_now.isoformat(),
                     origin=announce_copy.MODE_NOW, updated_at=local_now.isoformat())
            if source == REQUEST_SOURCE:
                # B14 round 2 F-B: the hand-over on announce_now's own clock,
                # where its hold is measured (a twin's t_requested is older)
                o["handed_over_at"] = announce_now._now()
                # round 4 F6: and on the service clock, where the DJ's break
                # becomes due (_due_break_turn)
                o["handed_over_legacy"] = (now_dt or service_clock.legacy_now()).isoformat(
                    timespec="seconds")
                if last_chance:
                    # handed over past F6 by the last-chance exception: it
                    # holds the DJ as the line F6 let through does
                    o["last_chance"] = True
            if not_repeated:
                # closed at once: the same words had just aired; never SPENT
                # (it did not air) and never "sending" (nothing will)
                _reconcile_now(o, local_now, cfg)
            _save_state(state)
    return "now_not_repeated" if not_repeated else "now_committed"


def _reconcile_now(occ: dict[str, Any], local_now: datetime,
                   cfg: dict[str, Any]) -> bool:
    """A committed ANNOUNCE NOW occurrence adopts its request's outcome. An
    unconfirmed request may have aired: it is never offered again.

    B3 (and R-2, which did this for typed requests only): one deadline. A
    hand-over still unsent when the occurrence's deadline passes -- waiting
    in announce_now, rendering, or rendered and held back -- is cancelled
    there before anything reaches Music Assistant and expires here saying
    why. However the deadline is noticed (here, or by announce_now itself),
    the occurrence's expire_reason is the same: what it waited on, else
    now_late."""
    import announce_now
    rec = announce_now.get(occ["now_request_id"])
    stamp = local_now.isoformat()
    if rec is None:
        occ.update(state=EXPIRED, expire_reason="now_request_lost", updated_at=stamp)
        return True
    st = rec.get("state")
    occ["confirmation"] = st
    if st == announce_now.COMPLETED:
        occ.update(state=SPENT, aired_at=rec.get("started_at"), spoken_text=rec.get("text"),
                   voice=rec.get("voice"), updated_at=stamp)
        return True
    if st == announce_now.UNCONFIRMED:
        occ.update(state=EXPIRED, expire_reason=UNCONFIRMED_AFTER_INSERT, spoken_text=rec.get("text"),
                   updated_at=stamp)
        return True
    if st == announce_now.NOT_REPEATED:
        # D7-1: the same words had just aired on this speaker (repeat_of). This
        # occurrence did not air: expired, saying so -- never SPENT
        occ.update(state=EXPIRED,
                   expire_reason=f"{NOT_REPEATED}:{rec.get('reason') or announce_now.ALREADY_ANNOUNCED}",
                   updated_at=stamp)
        return True
    if st == announce_now.EXPIRED:
        why = rec.get("reason")
        occ.update(state=EXPIRED,
                   expire_reason=why if why and why != announce_now.LATE else "now_late",
                   updated_at=stamp)
        return True
    if st in (announce_now.FAILED, announce_now.CANCELLED):
        occ.update(state=EXPIRED, expire_reason=f"now_{st}:{rec.get('reason') or ''}".rstrip(":"),
                   updated_at=stamp)
        return True
    deadline = _now_deadline(occ, cfg, local_now)
    if deadline is None or local_now <= deadline:
        return False
    if st not in (announce_now.REQUESTED, announce_now.RENDERING, announce_now.RENDERED):
        return False                     # handed to MA: its outcome is adopted
    why = rec.get("waiting_reason") or "now_late"
    key = "rl" if occ.get("source") == REQUEST_SOURCE else "cal"
    if rec.get("request_id") != f"{key}:{occ['id']}":
        # bound to another caller's request (announce_now's same-words rule):
        # this occurrence's deadline is not that request's, so it is left to
        # its own, and only this occurrence closes -- unaired here
        occ.update(state=EXPIRED, expire_reason=why, updated_at=stamp)
        return True
    try:
        rec = announce_now.cancel(occ["now_request_id"])
    except KeyError:
        return False
    if rec.get("state") != announce_now.CANCELLED:
        return False
    occ.update(state=EXPIRED, expire_reason=why, updated_at=stamp)
    return True


# --- REQUEST LINE announcements ------------------------------------------------
#
# Owner 2026-11-18: a typed "tell everyone dinner's ready" from the Request Line
# is an ANNOUNCE NOW occurrence in THIS store, scheduled by THIS pass -- not a
# second queue. It inherits the store's durability (a restart keeps it; a spent
# or expired one never comes back), the D1 Endless Mix wait, the NOW window and
# the outcome adopted from announce_now (only `completed` is SPENT: it aired).
# What it adds:
#   * IDENTITY from the caller's request_id (sha1 of request_line|request_id):
#     the same typed line sent twice -- or again after a restart -- is the
#     same occurrence, never a second airing;
#   * BINDING to the speaker and the session the DJ was on when it was typed:
#     only that queue's pass may air it, and a new session there expires it
#     (session_changed); it never follows the listener to another speaker;
#   * ORDERING for NOW: waits for News or other program audio on this queue
#     to finish (_program_ahead). Prepared or queued audio keeps its song
#     boundary. An ordinary DJ break
#     does not start in front of it (ordinary_dj_block_reason) while it waits
#     for its turn: queued, then handed to announce_now and being served
#     there -- not after that request ends (aired or not), its window
#     closes, it waits on an Endless Mix or an unreadable queue, or the
#     switch its side follows goes off: queued, the scheduler's (announcements
#     and Announce Now); handed over, announce_now's own (Announce Now)
#     (B14, _request_waiting_on); and at most ONE typed announcement goes
#     ahead of an ordinary DJ break that is due -- the next waits for that
#     break and goes right after it (round 4 F6, Owner 11-30: _due_break_turn)
#     -- unless that wait would outlast its window: REQUEST_LAST_CHANCE_S
#     before its deadline it goes anyway, if nothing else holds it (Owner
#     12-01, _last_chance);
#   * DELIVERY: NEXT uses the song-boundary path. NOW is cancelled if its
#     switch is turned off while it waits (now_disabled). Alpha 7: a NOW
#     line held only by speech on the air follows that speech as a row when
#     enough of it is left (_follow_now), else it goes when the speech ends:
#     handed over in its last RENDER_AHEAD_S (_render_ahead), so the clip is
#     ready and the music-start hook sends it; a calendar ANNOUNCE NOW
#     follows the same rule;
#   * its OWN outcome (D7-1, Lab on Delta 7): the same words while an earlier
#     one still waits are that one (duplicate_of: it airs after both were
#     typed). The same words a moment after they AIRED on the speaker are a
#     new occurrence closed at once as not_repeated:already_announced --
#     never the earlier one, never `aired`. A typed line whose announcement
#     has already ended is never mistaken for one still waiting: its outcome
#     is adopted before the comparison.
REQUEST_SOURCE = "request_line"
#: Typed announcements live (queued or on their way) PER SPEAKER. B2 (Lab
#: Part A on Delta 4): three waiting for one speaker -- behind its News, on
#: its Endless Mix -- refused every other speaker as busy.
REQUEST_LIVE_CAP = 3
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
REQUEST_SWITCHED_OFF = "now_disabled"
#: How a typed line is delivered (Owner 2026-12-03). NOW ("announce now ...")
#: interrupts the music through announce_now. NEXT (a plain "announce ...")
#: never interrupts a song: it is an EXACT-words occurrence on the song-boundary
#: path, like a calendar ANNOUNCE, bounded by the announcement late window.
DELIVERY_NOW = "now"
DELIVERY_NEXT = "next"
DELIVERIES = (DELIVERY_NOW, DELIVERY_NEXT)


def _is_next(occ: dict[str, Any]) -> bool:
    return occ.get("source") == REQUEST_SOURCE and occ.get("delivery") == DELIVERY_NEXT


SESSION_CHANGED = "session_changed"
WAIT_NEWS = "news_ahead"
WAIT_BREAK = "break_ahead"
WAIT_ANNOUNCEMENT = "announcement_ahead"
#: Typed ANNOUNCE NOW yields to program audio on the air. A prepared row keeps
#: its boundary while the announcement pauses and resumes the current song.
NEWS_ON_AIR_STATES = ("intro_airing", "bulletin_airing")
ROW_ON_AIR_STATES = ("airing",)
#: The holds that are ParlorWave speech on the air (_program_ahead).
SPEECH_WAITS = (WAIT_NEWS, WAIT_BREAK, WAIT_ANNOUNCEMENT)


class RequestRefused(ValueError):
    """A typed announcement that will not be accepted. `reason` uses
    announce_now's words where one exists (disabled, busy,
    no_active_station, empty, too_long, control_characters)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def request_occurrence_id(request_id: str) -> str:
    return hashlib.sha1(f"{REQUEST_SOURCE}|{request_id}".encode("utf-8")
                        ).hexdigest()[:16]


def submit_request(text: Any, *, request_id: Any, queue_id: str | None,
                   session_id: str | None, now: datetime | None = None,
                   delivery: str = DELIVERY_NOW,
                   target_check: Callable[[str], str | None] | None = None) -> dict[str, Any]:
    """Accept one typed announcement for the speaker (queue_id) and session
    the DJ is on. Returns its status view (`replayed: True` for a request_id
    already known; `duplicate_of` when the same words are already waiting for
    the same speaker; phase `not_repeated` when they aired there a moment
    ago, D7-1). Raises RequestRefused. Nothing airs from here: the
    scheduler pass decides when.

    target_check: the speaker was REMEMBERED, not named (the route resolves
    it); a check returning a refusal reason or None
    (output_target.announcement_problem), run for a new line only, after a
    resend's answer and the switches."""
    import announce_now
    import dj_context
    import settings as settings_mod
    if not isinstance(request_id, str) or not REQUEST_ID_RE.match(request_id):
        raise RequestRefused(announce_now.INVALID_REQUEST_ID)
    if delivery not in DELIVERIES:
        raise RequestRefused("invalid_delivery")
    nxt = delivery == DELIVERY_NEXT
    try:
        words = announce_now.clean_text(text)
    except announce_now.Refused as exc:
        raise RequestRefused(exc.reason) from None
    now_dt = now or service_clock.legacy_now()
    local_now = dj_context.station_now(now_dt)
    oid = request_occurrence_id(request_id)
    cfg = settings_mod.announcements_config()
    with _state_lock:
        state = load_state()
        occs = state["occurrences"]
        known = occs.get(oid)
        if known is not None:
            # the same typed line again (a resend, a reload, a restart): its
            # outcome so far, adopted now -- never a second announcement
            if local_now is not None and not cfg.get("problem") \
                    and _reconcile_request(known, local_now, cfg):
                _save_state(state)
            view = _request_view(known)
            view["replayed"] = True
            return view
        # refusals in the order a listener can act on them
        if cfg.get("problem"):
            raise RequestRefused("config_unavailable")
        if not cfg.get("enabled"):
            raise RequestRefused("announcements_disabled")
        if not nxt and not cfg.get("now_enabled"):
            raise RequestRefused(announce_now.REFUSED_DISABLED)
        if not queue_id or not session_id:
            raise RequestRefused(announce_now.REFUSED_NO_TARGET)
        if target_check is not None:
            why = target_check(queue_id)
            if why:
                raise RequestRefused(why)
        if local_now is None:
            raise RequestRefused("station_clock_unknown")
        mode = announce_copy.MODE_EXACT if nxt else announce_copy.MODE_NOW
        sha = _payload_sha(mode, words)
        # D7-1: a typed line handed over whose announcement has already ended
        # (aired, failed, ...) is not waiting. Its outcome is adopted first, so
        # a repeat is never bound to it -- and never says its "aired".
        settled = False
        for o in occs.values():
            if o.get("source") == REQUEST_SOURCE and o["state"] == COMMITTED \
                    and o.get("queue_id") == queue_id:
                settled = _reconcile_request(o, local_now, cfg) or settled
        if settled:
            _save_state(state)
        live = [o for o in occs.values() if o.get("source") == REQUEST_SOURCE
                and o["state"] in (SCHEDULED, COMMITTED)
                and o.get("queue_id") == queue_id]
        for o in live:
            if o.get("payload_sha") == sha:
                view = _request_view(o)
                view["duplicate_of"] = o["id"]
                return view
        # D7-1: the same words AIRED on this speaker a moment ago (announce_now's
        # same-words rule, which would not air them again): this line's own
        # occurrence, closed now -- it takes no waiting slot and nothing airs
        # (NEXT: the boundary path's own prior-airing check guards it)
        aired = None if nxt else announce_now.recently_aired(words, queue_id)
        if aired is None and len(live) >= REQUEST_LIVE_CAP:
            raise RequestRefused(announce_now.REFUSED_BUSY)
        stamp = local_now.isoformat()
        occs[oid] = {
            "id": oid, "source": REQUEST_SOURCE, "start": stamp, "end": None,
            "mode": mode, "payload": words, "delivery": delivery,
            "payload_sha": sha, "state": SCHEDULED, "invalid_reason": None,
            "first_seen": stamp, "updated_at": stamp, "break_token": None,
            "origin": None, "spoken_text": None, "aired_at": None,
            "attempts": 0, "expire_reason": None,
            "edited_after_commit": False, "voice_request": None,
            "voice": None, "request_id": request_id, "queue_id": queue_id,
            "session_id": session_id,
            # B3: the one deadline, fixed when it is typed
            "now_deadline": (_window_end(local_now, cfg) if nxt
                             else _now_window_end(local_now, cfg)).isoformat(),
        }
        if aired is not None:
            occs[oid].update(state=EXPIRED, repeat_of=aired["id"],
                             expire_reason=f"{NOT_REPEATED}:{announce_now.ALREADY_ANNOUNCED}")
            logger.info("announcement %s (typed): not repeated -- the same words aired "
                        "on %s a moment ago (%s)", oid, queue_id, aired["id"])
        else:
            occs[oid].update(_submit_plan(queue_id, nxt))
        _prune(state, local_now)
        _save_state(state)
        return _request_view(occs[oid])


def request_status(oid: str, now: datetime | None = None
                   ) -> dict[str, Any] | None:
    """One typed announcement's status, its outcome adopted on read (so it is
    truthful even when no pass runs: the music stopped, the speaker idle).
    None for an id this store does not hold."""
    import dj_context
    import settings as settings_mod
    now_dt = now or service_clock.legacy_now()
    local_now = dj_context.station_now(now_dt)
    cfg = settings_mod.announcements_config()
    with _state_lock:
        state = load_state()
        occ = state["occurrences"].get(str(oid))
        if occ is None or occ.get("source") != REQUEST_SOURCE:
            return None
        if local_now is not None and not cfg.get("problem") \
                and _reconcile_request(occ, local_now, cfg):
            _save_state(state)
        return _request_view(occ)


def _request_view(occ: dict[str, Any]) -> dict[str, Any]:
    """queued -> sending -> aired, or unconfirmed / failed / cancelled /
    expired / not_repeated. `aired` only once announce_now reported
    `completed` (a start was seen and Music Assistant finished) for THIS
    typed line: nothing else may say it was heard. not_repeated (D7-1): the
    same words had just aired on the speaker, so this one was not aired."""
    st, why = occ["state"], str(occ.get("expire_reason") or "")
    if st == SCHEDULED:
        phase = "queued"
    elif st == COMMITTED:
        phase = "sending"
    elif st == SPENT:
        phase = "aired"
    elif why == UNCONFIRMED_AFTER_INSERT:
        phase = "unconfirmed"
    elif why.startswith(("now_failed", "now_refused")):
        phase = "failed"
    elif why.startswith("now_cancelled") or why in (REQUEST_SWITCHED_OFF, CANCELLED_BY_LISTENER):
        phase = "cancelled"
    elif why.startswith(NOT_REPEATED + ":"):
        phase = "not_repeated"
    else:
        phase = "expired"
    out = {"id": occ["id"], "request_id": occ.get("request_id"),
           "phase": phase, "state": st, "queue_id": occ.get("queue_id"),
           "created_at": occ.get("first_seen"),
           "delivery": occ.get("delivery") or DELIVERY_NOW}
    deadline = _parse_dt(occ.get("now_deadline"))
    start = _parse_dt(occ.get("start"))
    if deadline is not None:
        out["wait_until"] = deadline.isoformat()
    elif start is not None:
        out["wait_until"] = (start + timedelta(seconds=NOW_LATE_S)).isoformat()
    if st == SCHEDULED and occ.get("waiting_reason"):
        out["waiting_reason"] = occ["waiting_reason"]
    if why:
        out["expire_reason"] = why
        if ":" in why:
            out["reason"] = why.split(":", 1)[1]
    if st == SPENT and occ.get("aired_at"):
        out["aired_at"] = occ["aired_at"]
    if _is_next(occ):
        # Alpha 7 (shared with the panel): how a live line is expected to
        # air, omitted when the scheduler has not said; and a carrier aired
        if st == COMMITTED:
            out["plan"] = (PLAN_DJ_BREAK if occ.get("carrier")
                           else PLAN_AFTER_NEWS if occ.get("follows")
                           else PLAN_SONG_BOUNDARY)
        elif st == SCHEDULED and occ.get("plan") in (
                PLAN_DJ_BREAK, PLAN_SONG_BOUNDARY, PLAN_AFTER_NEWS):
            out["plan"] = occ["plan"]
        elif st == SPENT and occ.get("carrier"):
            out["carrier"] = occ["carrier"]
    elif st == SCHEDULED and occ.get("plan") == PLAN_AFTER_SPEECH:
        out["plan"] = PLAN_AFTER_SPEECH      # waiting_reason says behind what
    elif st == COMMITTED and occ.get("follows"):
        # following the speech as a row: it is no longer waiting, but the
        # panel words the plan from what it follows
        out.update(plan=PLAN_AFTER_SPEECH, waiting_reason=occ["follows"])
    elif st == COMMITTED and occ.get("now_request_id"):
        held = _now_held_by_speech(occ["now_request_id"])
        if held is not None:
            out["plan"] = PLAN_AFTER_SPEECH if held else PLAN_ON_AIR_NOW
            if held:
                out["waiting_reason"] = held
    return out


def _submit_plan(queue_id: str, nxt: bool) -> dict[str, Any]:
    """What a typed line's first view can truthfully say before any pass:
    a NOW line behind speech already on the air, a "next" line behind a
    News event whose bulletin is still to come. Nothing when unsure."""
    try:
        if not nxt:
            hold = _program_ahead(queue_id)
            return ({"plan": PLAN_AFTER_SPEECH, "waiting_reason": hold}
                    if hold in SPEECH_WAITS else {})
        import news_schedule
        ns = news_schedule.load_state()
        if ns.get("state") in (news_schedule.QUEUED, news_schedule.INTRO_AIRING) \
                and ns.get("queue_id") in (None, "", queue_id):
            return {"plan": PLAN_AFTER_NEWS}
    except Exception:  # noqa: BLE001 - omitted, never guessed
        logger.debug("typed announcement plan unknown at intake", exc_info=True)
    return {}


def _news_on_its_way(queue_id: str | None) -> bool:
    """Is a News event queued or on the air on this queue (_news_turn's
    states)? Unreadable: no."""
    try:
        import news_schedule
        ns = news_schedule.load_state()
        return bool(queue_id) and ns.get("queue_id") in (None, "", queue_id) \
            and ns.get("state") in (news_schedule.QUEUED, news_schedule.INTRO_AIRING,
                                    news_schedule.BULLETIN_AIRING)
    except Exception:  # noqa: BLE001
        return False


def _now_held_by_speech(rid: str) -> str | None:
    """A handed-over NOW line: '' while announce_now has it with nothing
    ahead (on its way now), the speech it is parked behind, or None when
    that cannot be said (ended, another wait, unreadable)."""
    try:
        import announce_now
        rec = announce_now.get(rid) or {}
        if rec.get("state") not in announce_now.LIVE:
            return None
        why = rec.get("waiting_reason")
        if not why and rec.get("state") != announce_now.STARTED:
            # handed over while the speech airs (_render_ahead): rendering,
            # or between two send-gate checks -- the gate's own rows answer
            why = _program_ahead(str(rec.get("queue_id") or ""))
            why = why if why in SPEECH_WAITS else None
        if not why:
            return ""
        return why if why in SPEECH_WAITS else None
    except Exception:  # noqa: BLE001
        return None


def _reconcile_request(occ: dict[str, Any], local_now: datetime,
                       cfg: dict[str, Any]) -> bool:
    """A typed announcement's own reconciliation. True when it changed."""
    stamp = local_now.isoformat()
    if occ["state"] == COMMITTED and occ.get("now_request_id"):
        # R-2 (ten minutes at most, in all) is B3's one deadline: there
        return _reconcile_now(occ, local_now, cfg)
    if occ["state"] != SCHEDULED:
        return False
    if not _is_next(occ) and not cfg.get("now_enabled"):
        occ.update(state=EXPIRED, expire_reason=REQUEST_SWITCHED_OFF,
                   updated_at=stamp)
        return True
    deadline = _now_deadline(occ, cfg, local_now)
    if deadline is None or local_now > deadline:
        occ.update(state=EXPIRED, expire_reason=_now_waited_out(occ),
                   updated_at=stamp)
        return True
    return False


def _due_request(state: dict[str, Any], queue_id: str, session: Any,
                 local_now: datetime, cfg: dict[str, Any]
                 ) -> tuple[dict[str, Any] | None, bool]:
    """The earliest waiting typed announcement for THIS speaker and session.
    One for the same speaker under a different session is expired
    (session_changed): it belonged to the music that was playing then.
    Returns (occurrence or None, whether the store changed)."""
    sid = _session_id(session)
    changed = False
    mine = sorted((o for o in state["occurrences"].values()
                   if o.get("source") == REQUEST_SOURCE
                   and o["state"] == SCHEDULED
                   and o.get("queue_id") == queue_id),
                  key=lambda o: str(o.get("start") or ""))
    due = None
    for o in mine:
        if o.get("session_id") != sid:
            o.update(state=EXPIRED, expire_reason=SESSION_CHANGED,
                     updated_at=local_now.isoformat())
            changed = True
            continue
        if _is_next(o) or not cfg.get("now_enabled"):
            continue                     # the boundary path's (_due_occurrence)
        start = _start_local(o, local_now)
        deadline = _now_deadline(o, cfg, local_now)
        if due is None and start is not None and deadline is not None \
                and start <= local_now <= deadline:
            due = o
    return due, changed


def _program_ahead(queue_id: str, db_path=None) -> str | None:
    """Is a News event or program audio ahead of a typed announcement on this
    queue and already on air? Unreadable state makes the announcement wait
    within its existing delivery window."""
    try:
        import news_schedule
        ns = news_schedule.load_state()
        if ns.get("state") in NEWS_ON_AIR_STATES \
                and ns.get("queue_id") in (None, "", queue_id):
            return WAIT_NEWS
    except Exception:  # noqa: BLE001 - fail closed: wait
        logger.warning("news state unreadable (typed announcement waits)",
                       exc_info=True)
        return "news_check_failed"
    import dj_engine
    try:
        rows = dj_engine.active_breaks(queue_id, db_path)
    except Exception:  # noqa: BLE001
        logger.warning("break rows unreadable (typed announcement waits)",
                       exc_info=True)
        return "rows_unreadable"
    for row in rows:
        if row["state"] in ROW_ON_AIR_STATES:
            purpose = dj_engine.break_purpose(row.get("telemetry"))
            return (WAIT_ANNOUNCEMENT
                    if purpose == dj_engine.PURPOSE_ANNOUNCEMENT else WAIT_BREAK)
    return None


def _expire_request(oid: str, reason: str, local_now: datetime) -> None:
    with _state_lock:
        state = load_state()
        o = state["occurrences"].get(oid)
        if o and o["state"] == SCHEDULED:
            o.update(state=EXPIRED, expire_reason=reason,
                     updated_at=local_now.isoformat())
            _save_state(state)


#: The waits that are a typed announcement's place in line (B14): nothing
#: yet, or News or program audio ahead of it. A wait of another kind -- an
#: Endless Mix, a state that cannot be read -- never holds the DJ back: on
#: such a queue it may wait its whole window.
REQUEST_TURN_WAITS = (None, WAIT_NEWS, WAIT_BREAK, WAIT_ANNOUNCEMENT)
#: B14 (review F2; rounds 2 and 3: F-B, F-E, N1): how long a handed-over
#: typed announcement holds the DJ while announce_now does nothing for THIS
#: speaker. Counted from the latest step announce_now marked for the speaker:
#: for one not rendered yet (requested, rendering), its hand-over and any
#: step of its own or of another record on the same queue; for one parked at
#: its send gate, a step of ANOTHER record on the same queue (its own re-check
#: has REQUEST_RETRY_GRACE_S). While one of the speaker's announcements is on
#: the air (within its delivery bound, _on_air) it holds regardless. So it does not
#: lapse while the request waits behind its own speaker's announcements. The
#: race B14 closes is hand-over -> render -> send gate: seconds on the voices
#: this product ships, a slow engine up to about a minute. Past this, the
#: request is waiting on announce_now's ONE worker, shared by every speaker
#: (another speaker's delivery can take its clip plus 90 s), or on a render
#: that does not finish, and this speaker's DJ goes ahead. Each such lapse
#: lets one DJ break in front of the announcement -- the send gate parks it
#: behind that break, and the parked hold keeps the next one out while
#: announce_now keeps re-checking it -- and lapses can repeat while the worker
#: stays on other speakers, bounded by that backlog and by the request's
#: deadline. 45 s still leaves a short song time for the DJ's own render
#: (dj_engine.MIN_RENDER_LEAD_S).
REQUEST_HANDOVER_HOLD_S = 45.0
#: B14 review F2: a request announce_now has parked at its send gate on its
#: turn (rendered, audio kept) holds the DJ while its re-check is current.
#: announce_now re-checks one every DYNAMIC_RECHECK_S (5 s); one overdue by
#: more than this is waiting on the busy shared worker, and holds only by the
#: speaker's own other announcements (N1).
REQUEST_RETRY_GRACE_S = 10.0


def _request_waiting_on(state: dict[str, Any], queue_id: str,
                        db_path=None) -> bool:
    """A typed announcement is waiting for its turn on this queue inside its
    window, and no program audio is already ahead of it: the DJ does not
    start a new break in front of it.

    Its turn (B14, Lab 11-29 on the published Alpha 5): queued -- waiting on
    nothing yet, on News, or behind a DJ break or an announcement row -- and
    then handed to announce_now (`sending`) while it is being served there
    (_handed_over_waiting: just handed over, rendering, parked at the send
    gate behind News or program audio, or on the air). It ends when that
    request ends in any way (aired or not), when the window closes, when it
    waits on something that is not its turn (an Endless Mix, an unreadable
    queue), or when the switch its side follows goes off. It used to end
    at the hand-over, and a request waiting behind a break never held the
    DJ at all. With a break after every song the DJ rendered its next one
    the moment a song began, seconds before announce_now's send gate asked
    whether program audio was ahead -- so the announcement was sent back
    behind it at every song change until its ten minutes ran out.

    Only while the code that would serve it would (review F1, round 2 F-A):
    queued, the scheduler pass -- settings readable, announcements and
    Announce Now on, bound to the session now playing on this queue -- and
    then only the ONE request it would serve next (F-D: _queued_turn);
    handed over, announce_now's own rule (announce_now.enabled(): Announce
    Now on, settings readable), which switching announcements off does not
    stop -- holding it to the scheduler's rule brought the B14 loop back for
    a request already on its way.

    An airing row or a manually requested break still waiting to render
    (_row_ahead) is never held: the DJ's pass reads this
    as a whole-pass block, so that row must go ahead, or the two would wait
    for each other until the window closed. Once it has aired nothing is
    ahead, the DJ is held and the announcement takes the air. Reads the
    settings, the station clock, the session, announce_now's store (once:
    round 3 N4) and the break rows only when a typed request exists (the
    DJ asks every pass)."""
    mine = [o for o in state["occurrences"].values()
            if o.get("source") == REQUEST_SOURCE and o.get("queue_id") == queue_id
            and o["state"] in (SCHEDULED, COMMITTED) and not _is_next(o)]
    if not mine:
        return False
    try:
        import settings as settings_mod
        cfg = settings_mod.announcements_config()
    except Exception:  # noqa: BLE001 - unreadable: never hold the DJ on a guess
        return False
    # handed over: announce_now's own rule; queued: the scheduler pass's (F-A)
    if cfg.get("problem") or not cfg.get("now_enabled"):
        return False
    try:
        import dj_context
        now_dt = service_clock.legacy_now()
        local_now = dj_context.station_now(now_dt)
    except Exception:  # noqa: BLE001
        return False
    if local_now is None:
        return False
    mine = [o for o in mine if _request_in_window(o, local_now)]
    queued = ([o for o in mine if o["state"] == SCHEDULED]
              if cfg.get("enabled") else [])
    handed = [o for o in mine if o["state"] == COMMITTED and o.get("now_request_id")]
    if not queued and not handed:
        return False
    session = _playing_session(queue_id, db_path)
    first = _due_break_turn(state, queue_id, session, now_dt, db_path)
    if first is not None:
        # round 4 F6: one typed announcement has gone ahead of a due DJ
        # break; while it is due, no other holds the DJ -- except one in its
        # last chance (Owner 12-01): the queued turn once inside its last
        # REQUEST_LAST_CHANCE_S, and one handed over that way
        handed = [o for o in handed if o["id"] == first or o.get("last_chance")]
    store = _now_store()               # round 3 N4: announce_now's store, read once
    holders = []
    turn = (_queued_turn(queued, queue_id, db_path, store,
                         sid=(session or {}).get("session_id"))
            if queued else None)
    if turn is not None and (first is None or _last_chance(turn, local_now, cfg)):
        holders.append(turn)
    holders += [o for o in handed if _handed_over_waiting(o, store)]
    return bool(holders) and not _row_ahead(queue_id, db_path)


#: B14 round 4, F6 (Owner 11-30; round 5, R4-1): the rolling period in which
#: at most ONE typed announcement goes ahead of an ordinary DJ break that is
#: due. Only hand-overs within the last REQUEST_YIELD_TO_DUE_BREAK_S (and since
#: the break became due) count, so while a break stays due -- News holding the
#: DJ, a failed render's cooldown, the planner passing -- one more line goes
#: ahead every 6 minutes, and the rule never switches off. The 6 minutes run
#: from the PREVIOUS line's hand-over, not from when a waiting line was typed
#: (round 5 review, R5-1), so a line that had already waited behind News or an
#: announcement, or a third line waiting behind two others, can reach the end
#: of its 10-minute window still waiting for its turn. Such a line is not left
#: to expire there: REQUEST_LAST_CHANCE_S before its deadline it is handed over
#: anyway (the last-chance exception, Owner 12-01). Round 4 timed it from
#: when the break became due, a one-way door: after 6 minutes every line held
#: the DJ again until a break aired, the crowding-out F6 exists to stop.
REQUEST_YIELD_TO_DUE_BREAK_S = 360.0
#: B14 last chance (Owner 12-01: "Approve the last-chance exception before the
#: ten-minute expiration, subject to safe transport and required programming
#: protections"). A typed line that waits ONLY because of F6 (_due_break_turn)
#: is handed over once its deadline is this close, instead of expiring
#: break_ahead. It waives F6 and nothing else: an Endless Mix, News, a break
#: or an announcement on the air, a due calendar ANNOUNCE NOW,
#: announce_now's slots (now_busy) and announce_now's own send gate all still
#: hold it, and then it waits, and expires, as before. Two minutes, because
#: what follows the hand-over must finish before the deadline, which
#: announce_now enforces up to the moment Music Assistant is handed the audio: the next announcement
#: pass (a position tick, every few seconds), the render (seconds on the
#: shipped voices, about a minute on a slow engine), the send gate's re-checks
#: (DYNAMIC_RECHECK_S) and the hold before the clip (HOLD_CONFIRM_S, the
#: fade). A smaller margin loses a slow render; a larger one only moves the
#: line ahead of the due break earlier. Not covered: announce_now's ONE
#: worker busy with another speaker's delivery for longer than what is left,
#: nor this speaker's own announce_now backlog served first (an urgent
#: announcement, a calendar ANNOUNCE NOW, another typed line) on a slow
#: engine -- the line can then still expire (review6 m1).
#: Handed over this way, the line holds the DJ like the one F6 let through
#: (_request_waiting_on) -- from its last chance until it has aired, bounded
#: by REQUEST_HANDOVER_HOLD_S as any hand-over is -- so the due break does not
#: render in front of it in the seconds before announce_now's send gate.
REQUEST_LAST_CHANCE_S = 120.0


def _last_chance(occ: dict[str, Any], local_now: datetime,
                 cfg: dict[str, Any]) -> bool:
    """B14 last chance: is this typed line inside the last
    REQUEST_LAST_CHANCE_S of its own deadline (and not past it)?"""
    deadline = _now_deadline(occ, cfg, local_now)
    if deadline is None:
        return False
    left = (deadline - local_now).total_seconds()
    return 0 <= left <= REQUEST_LAST_CHANCE_S


def _due_break_turn(state: dict[str, Any], queue_id: str,
                    session: dict[str, Any] | None, now_dt: datetime,
                    db_path=None) -> str | None:
    """Round 4, F6 (Owner 11-30): at most ONE typed announcement goes ahead of
    a DUE ordinary DJ break. When an ordinary break is due on this queue
    (_ordinary_break_due_since) and a typed announcement has been handed over
    since it became due -- and aired, or is on its way (SPENT or COMMITTED) --
    that announcement's id: it alone keeps its place ahead of the break. Every
    other typed request then neither holds the DJ (_request_waiting_on) nor is
    handed over (_pass: it waits break_ahead) until the break has aired, and
    then goes right after it. None when no break is due or none has gone
    ahead of it in the last REQUEST_YIELD_TO_DUE_BREAK_S (round 5, R4-1: a
    rolling period, so a break that stays due lets one line through per
    period and the rule never lapses).

    A waiting line's turn comes 6 minutes after the PREVIOUS hand-over (R5-1).
    A line that already waited behind News or an announcement, or the second
    of two lines waiting at once (its turn comes 12 minutes after the first
    went), can reach the last REQUEST_LAST_CHANCE_S of its window still
    waiting here: _pass then hands it over anyway (the last-chance exception,
    Owner 12-01), unless anything else holds it. A hand-over just before
    the break became due (review R4-4) does not count: counting those would
    take the hold from a request already on its way to the air.

    Typed Request Line announcements only: they are the ordinary ones (the
    explicit `urgent` priority exists only on the announce_now service, which
    never holds the DJ and never waits for program audio). News, a break the
    listener asked for, a calendar ANNOUNCE NOW and rows already ahead are
    untouched: none of them is decided here. A hand-over is read on the
    service clock (handed_over_legacy), the DJ's own; an older record without
    one does not count."""
    due = _ordinary_break_due_since(queue_id, session, now_dt, db_path)
    if due is None:
        return None
    since = max(due, now_dt - timedelta(seconds=REQUEST_YIELD_TO_DUE_BREAK_S))
    went = []
    for o in state["occurrences"].values():
        if o.get("source") != REQUEST_SOURCE or o.get("queue_id") != queue_id \
                or o["state"] not in (COMMITTED, SPENT):
            continue
        try:
            handed = datetime.fromisoformat(str(o.get("handed_over_legacy") or ""))
        except ValueError:
            continue
        if handed.tzinfo is None and handed >= since:
            went.append((handed, o["id"]))
    return min(went)[1] if went else None


def _ordinary_break_due_since(queue_id: str, session: dict[str, Any] | None,
                              now_dt: datetime, db_path=None) -> datetime | None:
    """Round 4, F6: since when (service clock) the DJ's next ORDINARY break on
    this queue has been due -- its planned intent's target_air_at, or, when
    none is planned yet (the DJ was held before it planned), the same
    arithmetic plan_break uses (anchor + cadence) -- or None: not due yet, the
    DJ or its speech off, a Cancel Next Break pending, other speech in flight
    or already prepared (dj_engine.next_ordinary_opportunity), or anything
    unreadable.

    OPEN, for the Owner (review R4-3 / R5-2, not built): a break also counts
    as due while the DJ provably cannot play it yet -- a vanished hold
    (dj_engine.vanished_hold: nothing planned for up to 30 minutes), a
    render that keeps failing (its cooldown), repeated planner silence --
    and F6 then keeps letting one typed line through per 6 minutes."""
    try:
        import dj_engine
        if not dj_engine.dj_enabled_for_queue(queue_id) or not dj_engine.dj_speech_enabled():
            return None
        session = session or {}
        if dj_engine.next_ordinary_opportunity(queue_id, session, now_dt, db_path) is None:
            return None
        target = None
        for row in dj_engine.active_breaks(queue_id, db_path):
            if row["state"] == "planned" and \
                    dj_engine.break_purpose(row.get("telemetry")) == dj_engine.PURPOSE_SCHEDULED:
                target = datetime.fromisoformat(row["telemetry"]["target_air_at"])
                break
        if target is None:
            anchor = max(filter(None, [session.get("started_at"),
                                       dj_engine.last_air_anchor(queue_id, db_path)]),
                         default=None)
            if anchor is None:
                return None
            target = service_clock.legacy_shift(
                datetime.fromisoformat(anchor),
                timedelta(minutes=dj_engine.cadence_minutes()))
        return target if target <= now_dt else None
    except Exception:  # noqa: BLE001 - unreadable: no break counted as due
        return None


def _now_store() -> dict[str, dict[str, Any]] | None:
    """Review round 3 N4: announce_now's records, read ONCE for one DJ
    question (under announce_now's own lock), or None when they cannot be
    read -- then nothing in them holds the DJ."""
    try:
        import announce_now
        with announce_now._lock:
            return {rid: dict(rec)
                    for rid, rec in announce_now._load()["requests"].items()}
    except Exception:  # noqa: BLE001
        return None


def _request_in_window(occ: dict[str, Any], local_now: datetime) -> bool:
    """B3: inside the typed request's own deadline (an older record without
    one: the ten minutes it was accepted under)."""
    start = _start_local(occ, local_now)
    if start is None:
        return False
    stored = _parse_dt(occ.get("now_deadline"))
    deadline = (stored.astimezone(local_now.tzinfo)
                if stored is not None and stored.tzinfo is not None
                else start + timedelta(seconds=NOW_LATE_S))
    return start <= local_now <= deadline


def _queued_turn(queued: list[dict[str, Any]], queue_id: str,
                 db_path=None, store: dict[str, dict[str, Any]] | None = None,
                 sid: str | None = None) -> dict[str, Any] | None:
    """Review round 2 F-D: the ONE queued typed request that may hold the DJ:
    the one the scheduler pass would serve next on this queue (_due_request:
    the session now playing, the earliest), and only while its wait is its
    turn (REQUEST_TURN_WAITS) and announce_now has a slot for it. The pass
    notes a wait only on that one; a later one keeps waiting_reason None,
    which used to hold the DJ for its whole window while the first waited
    on an Endless Mix or announce_now was full (now_busy)."""
    if not sid:
        return None
    mine = sorted((o for o in queued if o.get("session_id") == sid and not _is_next(o)),
                  key=lambda o: str(o.get("start") or ""))
    if not mine or mine[0].get("waiting_reason") not in REQUEST_TURN_WAITS:
        return None
    if _now_slots_full(queue_id, store):
        return None
    return mine[0]


def _now_slots_full(queue_id: str,
                    store: dict[str, dict[str, Any]] | None) -> bool:
    """F-D: would announce_now refuse this speaker a new request (busy:
    MAX_PENDING waiting there)? Unreadable: yes -- the DJ is never held on a
    guess."""
    if store is None:
        return True
    try:
        import announce_now
        waiting = [r for r in store.values()
                   if r.get("queue_id") == queue_id
                   and r.get("state") in (announce_now.REQUESTED, announce_now.RENDERING,
                                          announce_now.RENDERED)]
        return len(waiting) >= announce_now.MAX_PENDING
    except Exception:  # noqa: BLE001
        return True


def _handed_over_waiting(occ: dict[str, Any],
                         store: dict[str, dict[str, Any]] | None) -> bool:
    """B14: is the announce_now request a typed announcement was handed to
    being served on its turn? Never once it has ended, nor while it waits on
    something that is not its turn (an Endless Mix, a queue that cannot be
    read). Then (review F2, rounds 2 and 3), all on announce_now's own clock,
    from `store` (_now_store: read once):

      sending, started   while its delivery can still be under way (_on_air:
                         a record a crash left `sending` holds nothing after
                         that -- round 3 N2);
      any other live     while another announcement on this speaker is on
      state              the air (_on_air), or within REQUEST_HANDOVER_HOLD_S
                         of the latest step announce_now marked for another
                         record on this speaker (rounds 2 F-B, 3 N1);
      rendered, parked   also while its own re-check is current (retry_at plus
                         REQUEST_RETRY_GRACE_S): behind the News or the program
                         audio ahead of it, the moment that has aired -- its
                         own park stamps do not count, so the grace stays 10 s;
      requested,         also within REQUEST_HANDOVER_HOLD_S of its own latest
      rendering          step: the hand-over (occ handed_over_at -- a request
                         bound to a twin by duplicate_of carries the twin's
                         older t_requested), t_requested, its `times`.

    So it lapses only while announce_now does nothing for this speaker:
    while its worker serves ANOTHER speaker, or while a render here hangs
    with none of this speaker's other announcements under way (round 3 N5).

    The milliseconds in which announce_now.process has taken a parked
    request's retry_at away and not yet marked it sending need nothing: it
    is then rendered without a retry_at, and its own `rendered` stamp from
    the last park (every park re-marks it) is seconds old.

    Unreadable: no -- the DJ is never held on a guess."""
    if store is None:
        return False
    try:
        import announce_now
        rec = store.get(occ["now_request_id"])
        if rec is None or rec.get("waiting_reason") not in REQUEST_TURN_WAITS:
            return False
        st = rec.get("state")
        now = announce_now._now()
        if st in (announce_now.SENDING, announce_now.STARTED):
            return _on_air(rec, now)
        if st not in (announce_now.REQUESTED, announce_now.RENDERING,
                      announce_now.RENDERED):
            return False
        speaker = [r for r in store.values()
                   if r.get("queue_id") == rec.get("queue_id")
                   and r.get("id") != rec.get("id")]
        if any(r.get("state") in (announce_now.SENDING, announce_now.STARTED)
               and _on_air(r, now) for r in speaker):
            return True
        others = _latest_step(speaker)
        if others is not None and now - others <= REQUEST_HANDOVER_HOLD_S:
            return True
        if st == announce_now.RENDERED and rec.get("retry_at") is not None:
            return now <= float(rec["retry_at"]) + REQUEST_RETRY_GRACE_S
        own = [float(rec["t_requested"]), float(occ.get("handed_over_at") or 0.0),
               _latest_step([rec]) or 0.0]
        return now - max(own) <= REQUEST_HANDOVER_HOLD_S
    except Exception:  # noqa: BLE001
        return False


def _latest_step(records: list[dict[str, Any]]) -> float | None:
    """The latest step announce_now marked on any of `records` (its `times`,
    on announce_now's clock), or None."""
    import announce_now
    stamps = [t for r in records for iso in (r.get("times") or {}).values()
              if (t := announce_now._ts(iso)) is not None]
    return max(stamps) if stamps else None


def _on_air(rec: dict[str, Any], now: float) -> bool:
    """Round 3 N2: can this sending/started record's delivery still be under
    way? announce_now's own bound for it (_await_announcement_end): marked
    sending, plus its clip (30 s when unknown), RESTORE_MARGIN_S and
    ANNOUNCE_TAIL_S."""
    import announce_now
    sent = (announce_now._ts((rec.get("times") or {}).get(announce_now.SENDING))
            or float(rec.get("t_requested") or 0.0))
    return now <= (sent + (rec.get("audio_s") or 30) + announce_now.RESTORE_MARGIN_S
                   + announce_now.ANNOUNCE_TAIL_S)


def _playing_session(queue_id: str, db_path=None) -> dict[str, Any] | None:
    """Review F1: the session now playing on this queue (the one a queued
    typed announcement must be bound to, as _due_request requires; round 4:
    its start is the DJ's first cadence anchor). None when there is none or
    it cannot be read -- then no queued request holds the DJ."""
    try:
        import playback
        session = playback.get_active_for_queue(queue_id, db_path)
        return session if session and session.get("session_id") else None
    except Exception:  # noqa: BLE001
        return None


def _row_ahead(queue_id: str, db_path=None) -> bool:
    """B14: is program audio -- a DJ break, a liner, a news intro, an
    announcement row -- already on the air for this queue
    (ROW_ON_AIR_STATES, as _program_ahead reads it)? Let that row finish.
    A planned break the listener asked for still needs the DJ pass: dj_engine's
    force_break leaves it PLANNED and only the DJ's own pass renders it, so
    holding that pass would hold the listener's request; while it exists no
    ordinary break can be planned (plan_break: one in flight). Unreadable --
    the rows, or a row's purpose (round 2 F-F: active_breaks hands back what
    a row's telemetry parsed to, which need not be an object) -- yes: the DJ
    is never held on a guess."""
    import dj_engine
    try:
        rows = dj_engine.active_breaks(queue_id, db_path)
        return any(row["state"] in ROW_ON_AIR_STATES
                   or (row["state"] == "planned"
                       and dj_engine.break_purpose(row.get("telemetry"))
                       == dj_engine.PURPOSE_MANUAL)
                   for row in rows)
    except Exception:  # noqa: BLE001
        return True


def _due_occurrence(state: dict[str, Any], local_now: datetime,
                    cfg: dict[str, Any], queue_id: str | None = None,
                    session: Any = None) -> dict[str, Any] | None:
    sid = _session_id(session) if session is not None else None
    due = [o for o in state["occurrences"].values()
           if o["state"] == SCHEDULED and _selected(state, o["source"])
           # a typed line only when it is a NEXT one for this speaker and
           # session (a NOW one never airs at a boundary)
           and (o["source"] != REQUEST_SOURCE
                or (_is_next(o) and o.get("queue_id") == queue_id
                    and o.get("session_id") == sid))
           and not _now_mode_on(o, cfg)
           and (start := _start_local(o, local_now)) is not None
           and start <= local_now <= (_now_deadline(o, cfg, local_now)
                                      if o["source"] == REQUEST_SOURCE
                                      else _window_end(start, cfg))]
    due.sort(key=lambda o: str(o.get("start") or ""))
    return due[0] if due else None


def _due_now(row: dict[str, Any], now_dt: datetime) -> bool:
    import dj_engine
    target = (row.get("telemetry") or {}).get("target_air_at")
    try:
        return datetime.fromisoformat(target) <= now_dt + timedelta(
            seconds=dj_engine.ANNOUNCEMENT_REPLACES_WITHIN_S)
    except (TypeError, ValueError):
        return False


def _boundary_blocked(session: dict[str, Any], queue_id: str,
                      now_dt: datetime, deps: dict[str, Any],
                      db_path, keep_rendered: bool = False,
                      replaced: dict[str, Any] | None = None) -> str | None:
    """May an announcement take the next boundary? News ownership wins
    outright (a bulletin's window is minutes wide; ours is tens of
    minutes). A QUEUED or AIRING break of any kind wins -- speech is not
    stacked onto speech. A merely planned/rendering/ready SCHEDULED break
    is revoked exactly as news revokes one (it replans automatically); a
    liner or manual break in flight is owner-initiated and waited out.

    The bulletin_due question is asked of the BOUNDARY this announcement
    would take, not of the clock alone, exactly as the DJ asks
    it: an announcement is queued the moment the gate opens, which can be
    before the bulletin's air window opens for a boundary that lands
    inside it.

    keep_rendered (station.announcements.combine_with_dj): a scheduled
    break that is already RENDERING or READY is not revoked -- it takes
    this boundary and the announcement the next one. Its render has
    already committed its calendar/weather/fact marks, and a revoke never
    returns them: an announcement that revoked it silently spent the DJ's
    owed calendar mention. Only a planned intent, which has committed
    nothing, is still revoked."""
    try:
        import news_schedule
        blocked = news_schedule.ordinary_dj_block_reason(
            session, queue_id, db_path=db_path, now=now_dt,
            boundary_fn=_next_boundary_fn(queue_id, now_dt, deps))
        if blocked:
            return f"news_owns_boundary:{blocked}"
    except Exception:  # noqa: BLE001 - fenced exactly like the DJ's check
        logger.warning("news block check failed (announcement waits)",
                       exc_info=True)
        return "news_check_failed"
    import dj_engine
    try:
        rows = dj_engine.active_breaks(queue_id, db_path)
    except Exception:  # noqa: BLE001
        logger.warning("break rows unreadable (announcement waits)",
                       exc_info=True)
        return "rows_unreadable"
    for row in rows:
        purpose = dj_engine.break_purpose(row.get("telemetry"))
        if purpose == dj_engine.PURPOSE_ANNOUNCEMENT:
            continue
        if row["state"] in ("queued", "airing"):
            return f"boundary_owned:{purpose}"
        if purpose == dj_engine.PURPOSE_SCHEDULED:
            if keep_rendered and row["state"] in ("rendering", "ready"):
                return "dj_break_rendered"
            if keep_rendered and _due_now(row, now_dt):
                # With keep_rendered, this announcement REPLACES the due DJ
                # break: the opportunity is consumed (one cadence later),
                # nothing it owed is marked said. Recorded for the row we mint.
                marker = dj_engine.yield_opportunity(
                    queue_id, row["token"], now_dt, db_path=db_path)
                if marker is not None:
                    if replaced is not None:
                        replaced.update(marker)
                    continue
            if keep_rendered and row["state"] == "planned":
                # With keep_rendered, an intent that is NOT due is left
                # alone. It renders nothing while the announcement is in
                # flight (the DJ's own pass is blocked), and revoking it
                # threw away a skip it had already taken -- the opportunity
                # an EXACT just replaced then came straight back one song
                # later.
                continue
            dj_engine.revoke(row["token"], service_clock.legacy_now(), db_path,
                             reason="announcement_boundary_owned")
        else:
            return f"liner_pending:{purpose}"
    if keep_rendered and replaced is not None and not replaced:
        # no intent planned yet (the DJ's boundary pass runs after this
        # one): an opportunity due within the window is consumed all the
        # same, or it would be planned already due, one song after us
        try:
            marker = dj_engine.yield_upcoming(queue_id, session, now_dt,
                                              db_path=db_path)
            if marker is not None:
                replaced.update(marker)
        except Exception:  # noqa: BLE001 - a cadence courtesy, never a block
            logger.warning("upcoming DJ opportunity not yielded", exc_info=True)
    return None


#: A standalone announcement does not claim the queue with less than this
#: much of the current track left; it waits for the next boundary (a new
#: track, with all of it ahead). An item inserted with only a few seconds
#: left can be skipped entirely -- the player has already been handed the
#: song after it and Music Assistant moves past the inserted item.
MIN_INSERT_LEAD_S = 15.0


def _queue_incompatible(queue_id: str, deps: dict[str, Any]) -> str | None:
    """queue_compat's answer on one fresh read of the queue: its reason when
    Music Assistant confirms a dynamic queue it cannot carry ParlorWave's
    audio in, else None -- and None when the queue cannot be read (the
    claim door in dj_engine.try_insert still asks before anything is sent).
    Never raises."""
    try:
        import ma_queue
        import queue_compat
        read = deps.get("state_fn") or ma_queue.queue_state
        return queue_compat.blocks(read(queue_id), queue_id)
    except Exception:  # noqa: BLE001 - unreadable: the old path decides
        return None


def _now_unsafe(queue_id: str, deps: dict[str, Any]) -> str | None:
    """May ANNOUNCE NOW hold this queue? One fresh read. queue_compat's
    reason first (an Endless Mix this MA cannot carry audio in); then R-1
    (owner, 11-18 final Lab review): a queue MA CONFIRMS is dynamic is not
    held even when playback.dynamic_queue_sound_effects says 'supported' --
    that setting is about inserts -- unless a safe pause/resume of a dynamic
    queue has been verified on this Music Assistant release
    (announce_now.dynamic_hold_verified; else announce_now.WAIT_DYNAMIC). Unreadable, or a
    queue that does not say: None (announce_now's own reads still decide, and
    it applies the same rule before any hold). Never raises."""
    try:
        import announce_now
        import ma_queue
        import queue_compat
        read = deps.get("state_fn") or ma_queue.queue_state
        st = read(queue_id)
        blocked = queue_compat.blocks(st, queue_id)
        if blocked:
            return blocked
        if isinstance(st, dict) and st.get("is_dynamic") is True \
                and not announce_now.dynamic_hold_verified():
            return announce_now.WAIT_DYNAMIC
        return None
    except Exception:  # noqa: BLE001 - unreadable: the old path decides
        return None


#: How the scheduler expects to air a waiting occurrence (a typed "next"
#: line's status shows it as `plan`): inside a DJ break, or on its own at a
#: song boundary. Written by the pass that decides it; absent until then.
PLAN_DJ_BREAK = "dj_break"
PLAN_SONG_BOUNDARY = "song_boundary"
#: Alpha 7: right after the News bulletin, before the music resumes; a NOW
#: line held behind speech on the air (it follows it, or goes the moment it
#: ends); a NOW line going out now through the interruption path.
PLAN_AFTER_NEWS = "after_news"
PLAN_AFTER_SPEECH = "after_speech"
PLAN_ON_AIR_NOW = "on_air_now"


def _note_plan(oid: str | None, plan: str | None) -> None:
    """Remember (or forget) the plan of a SCHEDULED occurrence, written only
    when it changes; a store that cannot be read is left alone."""
    if not oid:
        return
    try:
        with _state_lock:
            state = load_state()
            occ = state["occurrences"].get(oid)
            if occ is None or occ.get("state") != SCHEDULED \
                    or occ.get("plan") == plan:
                return
            if plan:
                occ["plan"] = plan
            else:
                occ.pop("plan", None)
            _save_state(state)
    except StoreUnavailable:
        return


def _note_waiting(oid: str | None, reason: str | None) -> None:
    """Remember (or forget) why a SCHEDULED occurrence is waiting. Written
    only when it changes; a store that cannot be read is left alone."""
    if not oid:
        return
    try:
        with _state_lock:
            state = load_state()
            occ = state["occurrences"].get(oid)
            if occ is None or occ.get("state") != SCHEDULED \
                    or occ.get("waiting_reason") == reason:
                return
            if reason:
                occ["waiting_reason"] = reason
            else:
                occ.pop("waiting_reason", None)
            _save_state(state)
    except StoreUnavailable:
        return


def _too_late_in_track(queue_id: str, deps: dict[str, Any]) -> str | None:
    """'late_in_track' when the current track has less than
    MIN_INSERT_LEAD_S left; None otherwise, and whenever that cannot be
    read (the structural gate still decides)."""
    try:
        import dj_engine
        import ma_queue
        read = deps.get("state_fn") or ma_queue.queue_state
        remaining = dj_engine._remaining_s(read(queue_id))
    except Exception:  # noqa: BLE001
        return None
    if remaining is not None and remaining < MIN_INSERT_LEAD_S:
        return "late_in_track"
    return None


# --- Alpha 7: follow spoken programming -----------------------------------------
#
# When ParlorWave speech is Music Assistant's CURRENT item -- a DJ break, the
# News bulletin, an announcement row -- an announcement may be inserted as
# the next item, an ordinary row, so it airs straight after the speech and
# before the next song: no pause, no chime, nothing cut into. Used by an
# ordinary line due while News is on its way (it follows the bulletin, never
# the intro: the bulletin is then next) and by ANNOUNCE NOW, typed or
# calendar, whose only hold is speech on the air. Anything less than a
# positive answer here leaves the TR4.2 path: an ordinary line takes its
# boundary or its DJ break, a NOW line waits for the speech to end and is
# handed to announce_now.
#
# The thresholds are the evidence the code already has. The claim needs
# MIN_INSERT_LEAD_S of the speech left (an insert with 8.4 s left was
# skipped by the player; Music Assistant's buffer can also close the gate
# tens of seconds before an item ends, which the gate itself catches). The
# commit -- a render first -- needs dj_engine.MIN_RENDER_LEAD_S more, its
# bound on a render. A typical DJ break is shorter than that, and no pass
# runs inside it (position events come every 30 s; a line typed then gets
# one at intake), so in practice this follows News bulletins and long
# speech; a short break falls back -- rendered ahead (_render_ahead).

def _follow_commit_lead() -> float:
    """How much of the speech must be left to render a row to follow it."""
    import dj_engine
    return MIN_INSERT_LEAD_S + dj_engine.MIN_RENDER_LEAD_S


def _rows_in_flight(inflight: list[dict[str, Any]]) -> bool:
    """Is an announcement row (or carrier) already committed? One at a time."""
    return any(not o.get("now_request_id") for o in inflight)


def _follow_target(queue_id: str, deps: dict[str, Any], db_path,
                   news_only: bool = False,
                   lead: float = MIN_INSERT_LEAD_S,
                   within: float | None = None) -> dict[str, Any] | None:
    """May a row be inserted right behind the speech on the air now? One
    fresh queue read: MA's current item is this station's speech on this
    queue (with news_only, the News bulletin of the event in flight; never a
    News intro, whose bulletin comes next), nothing of ours is already next,
    the insertion gate is open and at least `lead` seconds of it are left.
    {reason (the wait it is: news_ahead / break_ahead /
    announcement_ahead), token, item_id, index}, or None -- also whenever
    anything cannot be read.

    With `within` (_render_ahead) the same speech and nothing of ours next,
    but no insertion: at most `within` seconds of it are left."""
    try:
        import dj_engine
        import ma_queue
        import media_ref
        read = deps.get("state_fn") or ma_queue.queue_state
        st = read(queue_id)
        if not isinstance(st, dict) or st.get("state") != "playing":
            return None
        cur = st.get("current_item") or {}
        kind, token = media_ref.programming_ref(str(cur.get("uri") or ""))
        if kind == "news":
            import news_schedule
            ns = news_schedule.load_state()
            if ns.get("state") not in news_schedule.IN_FLIGHT \
                    or ns.get("bulletin_token") != token \
                    or ns.get("queue_id") not in (None, "", queue_id):
                return None
            reason = WAIT_NEWS
        elif kind == "break" and not news_only:
            row = dj_engine.get_break(token, db_path)
            if row is None or str(row.get("queue_id")) != queue_id:
                return None
            purpose = dj_engine.break_purpose(row.get("telemetry"))
            if purpose == dj_engine.PURPOSE_NEWS_INTRO:
                return None
            reason = (WAIT_ANNOUNCEMENT if purpose == dj_engine.PURPOSE_ANNOUNCEMENT
                      else WAIT_BREAK)
        else:
            return None
        nxt = st.get("next_item") or {}
        if media_ref.programming_ref(str(nxt.get("uri") or ""))[0]:
            return None              # something of ours already follows it
        remaining = dj_engine._remaining_s(st)
        if within is not None:
            ok = remaining is not None and remaining <= within
            return {"reason": reason, "token": token} if ok else None
        if not ma_queue.insertion_gate_open(st):
            return None
        if remaining is None or remaining < lead or not cur.get("queue_item_id"):
            return None
        return {"reason": reason, "token": token,
                "item_id": cur.get("queue_item_id"),
                "index": st.get("current_index")}
    except Exception:  # noqa: BLE001 - unreadable: never follow on a guess
        logger.debug("follow check failed (no follow)", exc_info=True)
        return None


def _news_turn(queue_id: str, deps: dict[str, Any], db_path
               ) -> tuple[str | None, dict[str, Any] | None]:
    """An ordinary line and News on this queue: ('after_news', target) when
    it can be rendered to follow the bulletin now; ('after_news', None)
    while the News event is queued or its intro airs (the bulletin is still
    to come); (None, None) otherwise -- no News, or a bulletin too near its
    end, which leaves the ordinary path."""
    try:
        import news_schedule
        ns = news_schedule.load_state()
    except Exception:  # noqa: BLE001 - the ordinary path decides
        return None, None
    if ns.get("queue_id") not in (None, "", queue_id):
        return None, None
    if ns.get("state") in (news_schedule.QUEUED, news_schedule.INTRO_AIRING):
        return PLAN_AFTER_NEWS, None
    if ns.get("state") != news_schedule.BULLETIN_AIRING:
        return None, None
    target = _follow_target(queue_id, deps, db_path, news_only=True,
                            lead=_follow_commit_lead())
    return (PLAN_AFTER_NEWS, target) if target else (None, None)


def _follow_now(occ: dict[str, Any], session: dict[str, Any], queue_id: str,
                now_dt: datetime, local_now: datetime, cfg: dict[str, Any],
                deps: dict[str, Any], db_path) -> str | None:
    """A NOW occurrence held only by speech on the air: render it as a row
    that follows that speech, once per speech item. None when it cannot,
    and the caller keeps it waiting for the speech to end (TR4.2)."""
    target = _follow_target(queue_id, deps, db_path,
                            lead=_follow_commit_lead())
    if target is None or occ.get("follow_tried") == target["token"]:
        return None
    if _prior_airing(occ, db_path) is not None:
        return None                      # the ordinary checks decide later
    return _commit(occ, session, queue_id, now_dt, local_now, cfg, deps,
                   db_path, follow=target)


#: Alpha 7: a NOW line held by speech it cannot follow is handed to
#: announce_now once at most this much of the speech is left, so its clip
#: renders while the speech airs and waits at announce_now's send gate,
#: which never cuts into it (_ahead, _program_playing); the music-start hook
#: then wakes it at once (announce_now.speech_ended). REQUEST_HANDOVER_HOLD_S,
#: so a hand-over this early is still B14's ordinary one: its hold runs from
#: the hand-over and covers the same render either way, and a break that
#: becomes due meanwhile (F6) is at most this much earlier than before.
RENDER_AHEAD_S = REQUEST_HANDOVER_HOLD_S


def _render_ahead(occ: dict[str, Any], queue_id: str, local_now: datetime,
                  cfg: dict[str, Any], deps: dict[str, Any], db_path,
                  source: str = "calendar", now_dt: datetime | None = None,
                  last_chance: bool = False) -> str | None:
    """A NOW occurrence held only by speech on the air that MA confirms ends
    into music within RENDER_AHEAD_S: the hand-over now (_commit_now), not
    after the speech. None when not (or announce_now is busy): the caller
    keeps it waiting as before, and the next pass asks again."""
    if _follow_target(queue_id, deps, db_path, within=RENDER_AHEAD_S) is None:
        return None
    out = _commit_now(occ, queue_id, local_now, cfg, source=source,
                      now_dt=now_dt, last_chance=last_chance)
    if out == "now_busy":
        return None
    logger.info("announcement %s: ANNOUNCE NOW handed over while the speech "
                "airs (%s); it goes when the speech ends", occ.get("id"), out)
    return out


def _abandon_follow(occ: dict[str, Any], token: str, db_path) -> str:
    """A NOW row that can no longer follow the speech it was made for:
    revoked while it is still ours (nothing reached the player), so the
    next pass reconciles the occurrence back to waiting and hands it to
    announce_now the moment the speech has ended."""
    import dj_engine
    dj_engine.revoke(token, service_clock.legacy_now(), db_path,
                     reason="announcement_follow_missed")
    logger.info("announcement %s: could not follow the speech on the air; "
                "it goes when that ends", occ.get("id"))
    return "follow_missed"


def _forget_follow(oid: str) -> None:
    """An ordinary row made to follow a bulletin that ended first: it now
    takes an ordinary boundary, and says so."""
    try:
        with _state_lock:
            state = load_state()
            occ = state["occurrences"].get(oid)
            if occ is None or occ.get("state") != COMMITTED:
                return
            occ.pop("follows", None)
            occ["plan"] = PLAN_SONG_BOUNDARY
            _save_state(state)
    except StoreUnavailable:
        return


def _next_boundary_fn(queue_id: str, now_dt: datetime,
                      deps: dict[str, Any]):
    """Where the next safe boundary lands on the STATION clock (None when
    unknowable) -- the same projection dj_engine.schedule_pass hands the
    news check (estimated_air_at onto station_now). Lazy: the queue is
    read only if the news check actually needs the answer. Never raises."""
    def boundary():
        try:
            import dj_context
            import dj_engine
            import ma_queue
            read = deps.get("state_fn") or ma_queue.queue_state
            air_at = dj_engine.estimated_air_at(read(queue_id), None, now_dt)
            if air_at is None:
                return None
            local_now = dj_context.station_now(now_dt)
            if local_now is None:
                return None
            return dj_context.station_project(local_now, air_at - now_dt)
        except Exception:  # noqa: BLE001 - unknowable: the clock rule stands
            return None
    return boundary


def _build_copy(occ: dict[str, Any], cfg: dict[str, Any],
                deps: dict[str, Any]) -> tuple[str, str]:
    """(spoken copy, origin). EXACT is the operator's wording, verbatim.
    Plain ANNOUNCE tries one Smart rewrite when the setting is on and a
    writer is usable -- one draft, validated, never repaired -- and
    otherwise (or on any failure) renders deterministically. This can
    not return empty for a valid occurrence."""
    payload = str(occ.get("payload") or "")
    if announce_copy.is_exact_words(occ.get("mode")):
        return payload, "exact"
    if cfg.get("smart_rewriting") and _writer_usable(deps):
        draft, reject = _smart_draft(payload, deps)
        if draft is not None and reject is None:
            return draft, "smart"
        _record_rejected_draft(occ, draft, reject)
    return announce_copy.deterministic_copy(payload), "deterministic"


def _writer_usable(deps: dict[str, Any]) -> bool:
    if deps.get("announce_llm_fn"):
        return True
    try:
        import optional_services
        return bool(optional_services.effective_writer().get("usable"))
    except Exception:  # noqa: BLE001
        return False


def _smart_draft(payload: str, deps: dict[str, Any]
                 ) -> tuple[str | None, str | None]:
    """(accepted draft, None) or (raw/cleaned draft or None, reason)."""
    prompt = announce_copy.smart_prompt(payload)
    llm = deps.get("announce_llm_fn")
    if llm is None:
        def llm(p):  # noqa: ANN001
            from inference import llm_adapter
            return llm_adapter.generate_text(llm_adapter.ROLE_DJ_WRITER, p)
    try:
        raw = llm(prompt)
    except Exception as exc:  # noqa: BLE001 - the provider boundary
        logger.warning("announcement smart rewrite failed (%s: %s); "
                       "deterministic copy airs",
                       type(exc).__name__, str(exc)[:160])
        return None, "provider_error"
    raw_text = raw if isinstance(raw, str) else ""
    # The RAW draft is screened first: line breaks, markdown and assistant
    # talk are evidence, and normalising first would erase it.
    reject = announce_copy.screen_raw_draft(payload, raw_text)
    draft = None
    if reject is None:
        draft = announce_copy.clean_smart_draft(raw_text)
        reject = announce_copy.validate_smart(payload, draft)
    if reject:
        logger.info("announcement smart draft rejected (%s); deterministic "
                    "copy airs", reject)
        return raw_text, reject     # forensics keep what the model said
    return draft, None


def _record_rejected_draft(occ: dict[str, Any], draft: str | None,
                           reason: str | None) -> None:
    try:
        import dj_forensics
        dj_forensics.append({
            "event": "announcement_draft_rejected",
            "at": service_clock.legacy_now().isoformat(),
            "occurrence_id": occ.get("id"),
            "reason": reason or "provider_error",
            "draft": (draft or "")[:600] or None,
            "payload": str(occ.get("payload") or "")[:600],
        })
    except Exception:  # noqa: BLE001 - forensics never cost an airing
        logger.debug("announcement draft forensics failed", exc_info=True)


def _commit(occ: dict[str, Any], session: dict[str, Any], queue_id: str,
            now_dt: datetime, local_now: datetime, cfg: dict[str, Any],
            deps: dict[str, Any], db_path,
            replaced: dict[str, Any] | None = None,
            follow: dict[str, Any] | None = None) -> str:
    """The one write that turns an occurrence into programming: build the
    copy, mint the row, persist the commitment BEFORE rendering (a crash
    mid-render leaves a row the TTL fails and the next pass retries),
    then render and take the boundary if it is open right now.

    `follow` (Alpha 7, _follow_target): the row is made to follow the
    speech now on the air. A NOW line keeps its words exactly; an ordinary
    one after News gets the floor's short lead-in before its words."""
    import dj_engine
    copy, origin = _build_copy(occ, cfg, deps)
    now_row = _now_mode_on(occ, cfg)
    if follow and not now_row and origin in ("exact", "deterministic"):
        copy = f"{announce_copy.verbatim_lead_in(occ['id'])} {copy}"
    voice = _resolve_voice(occ, cfg)
    token = dj_engine.create_announcement_break(
        queue_id, occ, _session_id(session), origin=origin,
        now=now_dt, db_path=db_path, voice=voice)
    if replaced:
        # provenance: which ordinary opportunity this announcement took
        dj_engine._note(token, {"replaced_dj_opportunity": {
            "revoked_token": replaced.get("revoked_token"),
            "suppressed_target": replaced.get("suppressed_target")}},
            db_path)
    with _state_lock:
        try:
            state = load_state()
        except StoreUnavailable:
            dj_engine.revoke(token, service_clock.legacy_now(), db_path,
                             reason="announcement_store_unavailable")
            raise
        live = state["occurrences"].get(occ["id"])
        if live is None or live["state"] != SCHEDULED:
            # observed away or raced; the row is abandoned to the TTL
            dj_engine.revoke(token, service_clock.legacy_now(), db_path,
                             reason="announcement_occurrence_gone")
            return "occurrence_gone"
        live.pop("waiting_reason", None)    # it no longer waits
        live.update(state=COMMITTED, break_token=token, origin=origin,
                    spoken_text=copy, voice=voice,
                    # a NOW row that cannot follow goes back to the
                    # interruption path: that is not a spent attempt
                    attempts=int(live.get("attempts") or 0)
                    + (0 if follow and now_row else 1),
                    committed_at=local_now.isoformat(),
                    updated_at=local_now.isoformat())
        if follow:
            live.update(follows=follow["reason"],
                        follow_token=follow["token"])
            if now_row:
                live["follow_tried"] = follow["token"]   # once per speech item
            if now_row and live.get("source") == REQUEST_SOURCE:
                # B14 F6: it went ahead as a hand-over would have
                live["handed_over_legacy"] = now_dt.isoformat(
                    timespec="seconds")
        _save_state(state)
        occ = live
    ok = dj_engine.render_announcement(token, copy, deps=deps,
                                       now=now_dt, db_path=db_path)
    if not ok:
        return "render_failed"      # row is 'failed'; next pass reconciles
    return _insert_ready(occ, session, queue_id, now_dt, local_now, cfg,
                         deps, db_path)


def _resolve_voice(occ: dict[str, Any], cfg: dict[str, Any]
                   ) -> dict[str, Any]:
    """The voice decision for this commit:

        requested               what the calendar asked for, as observed
        voice_id                the AUTHORIZED shelved voice it names, or None
        voice_identity          which voice that id holds right now (a
                                custom slot's sample fingerprint; the id
                                itself otherwise) -- the render checks the
                                slot still holds it before speaking
        reason                  why not (voice_library.REJECT_*), or None
        default_voice_id        station.announcements.default_voice_id now
        default_voice_identity  its identity now, on the same terms

    Authorization is the registry's answer alone (voice_library
    .resolve_announcement_voice): a request that names no shelved voice,
    or a voice the owner has not scoped for announcements, is refused
    here with its reason and the announcement airs in the next voice
    down. The words are decided elsewhere and are not touched by any of
    this. Never raises: a registry fault is a recorded refusal, not a
    lost announcement."""
    requested = occ.get("voice_request") or None
    default = cfg.get("default_voice_id") or None
    if cfg.get("combine_with_dj") and not announce_copy.is_exact_words(occ.get("mode")):
        # V2: the announcement voice setting is EXACT's. A plain ANNOUNCE
        # is the DJ's line, in the on-air DJ voice, standalone or not; an
        # explicit per-event `voice:` request still applies.
        default = None
    out: dict[str, Any] = {"requested": requested, "voice_id": None,
                           "voice_identity": None, "reason": None,
                           "default_voice_id": default,
                           "default_voice_identity": None}
    try:
        import voice_library
        if default:
            out["default_voice_identity"] = voice_library.identity_of(default)
    except Exception:  # noqa: BLE001 - the registry boundary
        logger.debug("default voice identity unreadable", exc_info=True)
    if not requested:
        return out
    try:
        import voice_library
        res = voice_library.resolve_announcement_voice(requested)
        out["voice_id"] = res.get("voice_id")
        out["reason"] = res.get("reason")
        if out["voice_id"]:
            out["voice_identity"] = voice_library.identity_of(out["voice_id"])
    except Exception:  # noqa: BLE001 - the registry boundary
        logger.warning("announcement %s: voice request %r could not be "
                       "resolved; the station voice airs it",
                       occ.get("id"), requested, exc_info=True)
        out["reason"] = "voice_resolution_failed"
    if out["reason"]:
        logger.warning("announcement %s: requested voice %r refused (%s)",
                       occ.get("id"), requested, out["reason"])
    return out


def _insert_ready(occ: dict[str, Any], session: dict[str, Any],
                  queue_id: str, now_dt: datetime, local_now: datetime,
                  cfg: dict[str, Any], deps: dict[str, Any],
                  db_path) -> str:
    """Try to take the CURRENT boundary for a rendered announcement. A
    closed gate is normal -- the row stays ready and the next tick tries
    again -- but a window that closed while it waited revokes it for
    good: better silence than stale programming."""
    import dj_engine
    token = occ.get("break_token") or ""
    oid = occ.get("id") or ""
    if (occ.get("handoff") or {}).get("token") == token:
        # Only ever reached while the row is READY, and nothing but a
        # render moves a row INTO ready: a pending note for this token is
        # from a pass that died between writing it and taking the claim.
        # The row proves the claim never happened.
        _record_handoff(oid, token, None, strict=False)
    start_dt = _start_local(occ, local_now)
    now_row = _now_mode_on(occ, cfg)
    end = None if start_dt is None else (
        _now_deadline(occ, cfg, local_now) if now_row
        else _window_end(start_dt, cfg))
    if end is None or local_now > end:
        dj_engine.revoke(token, service_clock.legacy_now(), db_path,
                         reason="announcement_window_expired")
        return "window_expired"    # reconciled to expired on the next pass
    try:
        deselected = not _selected(load_state(), occ.get("source") or "")
    except StoreUnavailable:
        return "store_unavailable"
    if deselected:
        dj_engine.revoke(token, service_clock.legacy_now(), db_path,
                         reason="announcement_source_deselected")
        return "source_deselected"
    # Alpha 7: speech on the air that this row may follow -- any speech for
    # a NOW row, a News bulletin for any other -- is a boundary of its own.
    # The row is pinned to that item, so the claim's own queue read refuses
    # it (head_changed) if the speech ended in between.
    follow = _follow_target(queue_id, deps, db_path, news_only=not now_row)
    if follow is None and now_row:
        return _abandon_follow(occ, token, db_path)
    replaced: dict[str, Any] = {}
    if follow is not None:
        dj_engine._note(token, {"follows": follow["reason"],
                                "intended_pre_queue_item_id": follow["item_id"],
                                "intended_pre_index": follow["index"]}, db_path)
    else:
        pinned = ((dj_engine.get_break(token, db_path) or {})
                  .get("telemetry") or {}).get("follows")
        if occ.get("follows") or pinned:
            # the bulletin it was pinned to ended first: an ordinary boundary
            dj_engine._note(token, {"follows": None,
                                    "intended_pre_queue_item_id": None,
                                    "intended_pre_index": None}, db_path)
            _forget_follow(oid)
        # The SAME arbitration as the commit: this is the last look before
        # the claim, and at a music boundary the DJ plans its next intent in
        # a parallel pass -- so the intent is often only visible here
        # (without this, it was plain-revoked and the rendered-break
        # protection did not apply on this path).
        blocked = _boundary_blocked(session, queue_id, now_dt, deps, db_path,
                                    keep_rendered=bool(cfg.get("combine_with_dj")),
                                    replaced=replaced)
        if blocked:
            return blocked
        late = _too_late_in_track(queue_id, deps)
        if late:
            return late
    if replaced:
        dj_engine._note(token, {"replaced_dj_opportunity": {
            "revoked_token": replaced.get("revoked_token"),
            "suppressed_target": replaced.get("suppressed_target")}},
            db_path)
    result = dj_engine.try_insert(
        token, service_clock.legacy_now(), state_fn=deps.get("state_fn"),
        insert_fn=deps.get("insert_fn"), db_path=db_path,
        items_fn=deps.get("items_fn"),
        # durable evidence BEFORE the claim; no evidence, no claim
        before_claim=lambda: _record_handoff(oid, token, HANDOFF_PENDING),
        verify_fn=deps.get("verify_fn"))
    if result == "queued":
        _record_handoff(oid, token, HANDOFF_INSERTED, strict=False)
        return "queued"
    if result == "failed":
        row = dj_engine.get_break(token, db_path) or {}
        never = ((row.get("telemetry") or {}).get("enqueue_failure")
                 == "not_delivered")
        _record_handoff(oid, token, HANDOFF_NOT_DELIVERED if never
                        else HANDOFF_UNCERTAIN, strict=False)
        return "failed"
    if result in ("gate_closed", "stale", "handoff_unrecorded") and now_row:
        return _abandon_follow(occ, token, db_path)   # nothing reached the player
    if result in ("gate_closed", "stale"):
        return "gate_closed"        # normal; the next tick retries
    if result == "not_ready":
        # The claim was lost: the row left READY between the gate and the
        # claim (a revoke or a TTL). Only this path claims an announcement
        # row, so unless the row shows it reached the player, the note
        # written for a claim that never happened must not outlive it.
        row = dj_engine.get_break(token, db_path) or {}
        if row.get("state") not in ("queued", "airing", "completed") \
                and not (row.get("telemetry") or {}).get("enqueue"):
            _record_handoff(oid, token, None, strict=False)
    return result                    # 'not_ready' | 'handoff_unrecorded'


# --- an announcement rides the next DJ break ------------------------------------
#
# On unless station.announcements.combine_with_dj is switched off (the
# default is on since Alpha 7). A due occurrence first waits (at most
# combine_wait_minutes past its start; a typed line never past its own
# deadline) for the ordinary DJ break that is about to render; dj_engine
# binds it there (bind_for_dj_break) immediately before render_break and the
# writer is handed the message as required content. A plain ANNOUNCE may be
# said in the DJ's own words; exact words (ANNOUNCE EXACT, a Request Line
# "next" line) are VERBATIM: word for word, only a lead-in before and a
# transition after (announce_copy.verbatim_problem), else the floor reads
# them behind a fixed lead-in. Either way the DJ's voice says it.
#
# Anything that prevents a carrier -- ANNOUNCE NOW, an explicit voice
# request, DJ disabled or silenced, no ordinary opportunity before the
# deadline, the deadline itself -- leaves the standalone path to air it. The
# no-replay contract is unchanged: the carrier's insert writes the same
# pre-claim hand-off note, and the occurrence reconciles from the carrier row
# exactly as from its own.

def _combinable(occ: dict[str, Any]) -> bool:
    """May this occurrence ride a DJ break? Not ANNOUNCE NOW, not one that
    asks for a voice of its own, and of the typed lines only a "next" one."""
    if occ.get("state") != SCHEDULED or occ.get("voice_request") \
            or occ.get("mode") == announce_copy.MODE_NOW:
        return False
    return occ.get("source") != REQUEST_SOURCE or _is_next(occ)


def _combine_deadline(occ: dict[str, Any], local_now: datetime,
                      cfg: dict[str, Any]) -> datetime | None:
    start_dt = _start_local(occ, local_now)
    if start_dt is None:
        return None
    ride = start_dt + timedelta(minutes=int(cfg.get("combine_wait_minutes")
                                            or 0))
    if occ.get("source") == REQUEST_SOURCE:
        # a typed line: never past the one deadline fixed when it was typed
        deadline = _now_deadline(occ, cfg, local_now)
        return None if deadline is None else min(ride, deadline)
    return ride


def _carrier_wait(occ: dict[str, Any], session: dict[str, Any],
                  queue_id: str, now_dt: datetime, local_now: datetime,
                  cfg: dict[str, Any], db_path) -> str | None:
    """'awaiting_dj_break' while a DJ break is expected to carry this
    occurrence before its combine deadline; None means air it standalone
    now. Fails toward standalone: an unreadable prediction never holds
    an announcement."""
    if not _combinable(occ):
        return None
    deadline = _combine_deadline(occ, local_now, cfg)
    if deadline is None or local_now >= deadline:
        return None
    try:
        import dj_engine
        if not (dj_engine.dj_enabled_for_queue(queue_id)
                and dj_engine.dj_speech_enabled()):
            return None
        nxt = dj_engine.next_ordinary_opportunity(queue_id, session, now_dt,
                                                  db_path)
    except Exception:  # noqa: BLE001
        logger.debug("carrier prediction failed; standalone", exc_info=True)
        return None
    if nxt is None or nxt > now_dt + (deadline - local_now):
        return None
    return "awaiting_dj_break"


def bind_for_dj_break(token: str, queue_id: str, now_dt: datetime,
                      deps: dict[str, Any] | None = None,
                      db_path=None) -> dict[str, Any] | None:
    """Bind the oldest due plain-ANNOUNCE occurrence to the ordinary DJ
    break `token`, which is about to render, and return what the render
    needs ({occurrence_id, copy, origin, ...}); None when there is nothing
    to carry. Idempotent per token: a break re-rendered after a crash gets
    the occurrence it already holds. Never raises -- a fault here costs the
    announcement its ride, never the DJ its break."""
    try:
        return _bind(token, queue_id, now_dt, deps or {}, db_path)
    except Exception:  # noqa: BLE001
        logger.warning("announcement carrier bind failed (DJ break "
                       "unaffected)", exc_info=True)
        return None


def _carrier_record(occ: dict[str, Any]) -> dict[str, Any]:
    return {"occurrence_id": occ["id"], "source": occ.get("source"),
            "start": occ.get("start"), "mode": occ.get("mode"),
            "origin": occ.get("origin"), "payload_sha": occ.get("payload_sha"),
            "copy": occ.get("spoken_text") or "",
            "verbatim": announce_copy.is_exact_words(occ.get("mode")),
            "carrier": CARRIER_DJ_BREAK}


def _rides_here(occ: dict[str, Any], queue_id: str, session_id: str) -> bool:
    """A typed line rides only its own speaker's break, in its own session
    (as _due_occurrence airs it); a calendar occurrence rides any."""
    if occ.get("source") != REQUEST_SOURCE:
        return True
    return occ.get("queue_id") == queue_id \
        and bool(session_id) and occ.get("session_id") == session_id


def _bind(token: str, queue_id: str, now_dt: datetime,
          deps: dict[str, Any], db_path) -> dict[str, Any] | None:
    import settings as settings_mod
    cfg = settings_mod.announcements_config()
    if cfg.get("problem") or not cfg["enabled"] \
            or not cfg.get("combine_with_dj") or not token:
        return None
    import dj_context
    import dj_engine
    local_now = dj_context.station_now(now_dt)
    if local_now is None:
        return None
    brk_sid = str((dj_engine.get_break(token, db_path) or {})
                  .get("session_id") or "")
    with _state_lock:
        state = load_state()
        changed = _reconcile_outcomes(state, local_now, cfg, db_path)
        occs = state["occurrences"].values()
        held = next((o for o in occs if o["state"] == COMMITTED
                     and o.get("carrier")
                     and o.get("break_token") == token), None)
        busy = any(o["state"] == COMMITTED for o in occs)
        candidates = sorted(
            (o for o in occs if _combinable(o)
             and _selected(state, o["source"])
             and _rides_here(o, queue_id, brk_sid)
             and (start := _start_local(o, local_now)) is not None
             and start <= local_now
             and local_now < (_combine_deadline(o, local_now, cfg)
                              or local_now)),
            key=lambda o: str(o.get("start") or ""))
        if changed:
            _save_state(state)
    if held is not None:
        return _carrier_record(held)
    if busy or not candidates:
        return None             # one announcement in flight at a time
    occ = candidates[0]
    if _prior_airing(occ, db_path) is not None:
        return None             # the announcement pass adopts or holds it
    # The DJ writer is the one that puts it in its own words; what the
    # occurrence keeps is the message itself, which is also exactly what
    # the floor reads verbatim when the writer does not deliver it. Exact
    # words are kept exactly as written.
    payload = str(occ.get("payload") or "")
    copy = (payload.strip() if announce_copy.is_exact_words(occ.get("mode"))
            else announce_copy.deterministic_copy(payload))
    origin = ORIGIN_DJ_BREAK
    with _state_lock:
        state = load_state()
        live = state["occurrences"].get(occ["id"])
        if live is None or not _combinable(live) or any(
                o["state"] == COMMITTED
                for o in state["occurrences"].values()):
            return None         # raced: standalone commit or another carrier
        live.pop("waiting_reason", None)    # it no longer waits
        live.update(state=COMMITTED, break_token=token, plan=PLAN_DJ_BREAK,
                    carrier=CARRIER_DJ_BREAK, origin=origin,
                    spoken_text=copy, voice=None, handoff=None,
                    committed_at=local_now.isoformat(),
                    updated_at=local_now.isoformat())
        _save_state(state)
    logger.info("announcement %s rides DJ break %s (%s copy)", occ["id"],
                token[:8], origin)
    return _carrier_record(live)


def carrier_before_claim(token: str, now: datetime | None = None):
    """The pre-claim evidence hook for a DJ break that carries an
    announcement (None when it carries none, or the store cannot say)."""
    oid = _carrier_oid(token)
    if oid is None:
        return None

    def hook() -> bool:
        # Past its late window the announcement is stale programming: no
        # evidence, no claim -- the DJ re-renders the break without it.
        if not _carrier_in_window(oid, now):
            return False
        return _record_handoff(oid, token, HANDOFF_PENDING)
    return hook


def _carrier_in_window(oid: str, now: datetime | None) -> bool:
    import dj_context
    import settings as settings_mod
    cfg = settings_mod.announcements_config()
    local_now = dj_context.station_now(now or service_clock.legacy_now())
    state = load_state()
    occ = state["occurrences"].get(oid)
    if cfg.get("problem") or local_now is None or occ is None:
        return False
    if not _selected(state, occ["source"]):
        return False            # deselected while it was being prepared
    start_dt = _start_local(occ, local_now)
    return start_dt is not None and local_now <= _window_end(start_dt, cfg)


def carrier_after_insert(token: str, result: str, db_path=None) -> None:
    """The post-claim half of the hand-off note, exactly as _insert_ready
    writes it for a standalone row. Never raises."""
    try:
        oid = _carrier_oid(token)
        if oid is None:
            return
        if result == "queued":
            _record_handoff(oid, token, HANDOFF_INSERTED, strict=False)
        elif result == "failed":
            import dj_engine
            row = dj_engine.get_break(token, db_path) or {}
            never = ((row.get("telemetry") or {}).get("enqueue_failure")
                     == "not_delivered")
            _record_handoff(oid, token, HANDOFF_NOT_DELIVERED if never
                            else HANDOFF_UNCERTAIN, strict=False)
    except Exception:  # noqa: BLE001
        logger.debug("carrier hand-off note failed", exc_info=True)


def _carrier_oid(token: str) -> str | None:
    try:
        state = load_state()
    except Exception:  # noqa: BLE001
        return None
    for occ in state["occurrences"].values():
        if occ["state"] == COMMITTED and occ.get("carrier") \
                and occ.get("break_token") == token:
            return occ["id"]
    return None


# --- reads --------------------------------------------------------------------

def ordinary_dj_block_reason(queue_id: str, db_path=None) -> str | None:
    """Does an announcement own the coming boundary? Read by the DJ's
    schedule_pass exactly where the news block is read, so an ordinary
    break is never rendered to stack behind (or race) a committed
    announcement. Fast fail-open: this is a courtesy ordering, and the
    boundary gate itself still serializes actual insertion."""
    try:
        state = load_state()
        if _request_waiting_on(state, queue_id, db_path):
            return "announcement_requested"
        committed = [o for o in state["occurrences"].values()
                     if o["state"] == COMMITTED and not o.get("carrier")]
        if not committed:
            return None
        import dj_engine
        for occ in committed:
            row = dj_engine.get_break(occ.get("break_token") or "", db_path)
            if row is not None and str(row.get("queue_id")) == queue_id \
                    and row["state"] in ("planned", "rendering", "ready",
                                         "queued", "airing"):
                return "announcement_in_flight"
        return None
    except Exception:  # noqa: BLE001
        logger.debug("announcement block check failed open", exc_info=True)
        return None


def status_snapshot(db_path=None) -> dict[str, Any]:
    """The Station tab's Announcements card, in one read. Committed
    occurrences borrow their live display state from the row; nothing
    here writes. A store or settings document that cannot be trusted is
    REPORTED (store_problem / config_problem), never papered over: the
    card then says nothing will air until it is repaired."""
    import settings as settings_mod
    cfg = settings_mod.announcements_config()
    store_problem_now = None
    try:
        state = load_state()
    except StoreUnavailable as exc:
        store_problem_now = str(exc)
        state = empty_state()
    import dj_context
    local_now = dj_context.station_now(service_clock.legacy_now())

    def public(occ: dict[str, Any]) -> dict[str, Any]:
        return _public_view(occ, db_path)

    occs = [o for o in state["occurrences"].values()
            if o.get("source") != REQUEST_SOURCE]   # their own status route
    active = sorted((o for o in occs
                     if o["state"] in (SCHEDULED, COMMITTED, INVALID)),
                    key=lambda o: str(o.get("start") or ""))
    finished = sorted((o for o in occs if o["state"] in TERMINAL_STATES),
                      key=lambda o: str(o.get("start") or ""),
                      reverse=True)
    return {
        "ok": True,
        "enabled": cfg["enabled"],
        "smart_rewriting": cfg["smart_rewriting"],
        "smart_available": _writer_usable({}),
        "late_air_minutes": cfg["late_air_minutes"],
        "default_voice_id": cfg.get("default_voice_id") or "",
        "voices": _announcement_voices(),
        "station_time": local_now.isoformat() if local_now else None,
        "synced_at": state.get("synced_at"),
        "sources": state.get("sources") or {},
        # This backend withdraws a deselected calendar's pending and
        # prepared announcements (SOURCE_DESELECTED), whatever the
        # combine_with_dj setting. The Settings panel shows the selection
        # as authoritative only when this is true; an older backend omits it.
        "selection_enforced": True,
        "upcoming": [public(o) for o in active[:8]],
        "recent": [public(o) for o in finished[:5]],
        "counts": {"tracked": len(occs),
                   "upcoming": len(active), "finished": len(finished)},
        "store_problem": store_problem_now,
        "config_problem": cfg.get("problem"),
    }


def _display_state(occ: dict[str, Any], db_path=None) -> str:
    if occ["state"] != COMMITTED:
        return occ["state"]
    try:
        import dj_engine
        row = dj_engine.get_break(occ.get("break_token") or "", db_path)
        return f"committed:{row['state']}" if row else "committed"
    except Exception:  # noqa: BLE001
        return "committed"


def _public_view(occ: dict[str, Any], db_path=None) -> dict[str, Any]:
    """One occurrence as the Station tab shows it (status_snapshot)."""
    out = {"id": occ["id"], "source": occ["source"],
           "start": occ["start"], "mode": occ["mode"],
           "payload": occ["payload"], "state": _display_state(occ, db_path),
           "origin": occ.get("origin")}
    if occ.get("invalid_reason"):
        out["invalid_reason"] = occ["invalid_reason"]
    if occ.get("recurring") is True:
        out["recurring"] = True
    if occ.get("aired_at"):
        out["aired_at"] = occ["aired_at"]
    if occ.get("spoken_text") and (
            occ["state"] in (COMMITTED, SPENT)
            or occ.get("expire_reason") == UNCONFIRMED_AFTER_INSERT):
        out["spoken_text"] = occ["spoken_text"]
    if occ.get("expire_reason"):
        out["expire_reason"] = occ["expire_reason"]
    if occ["state"] == SCHEDULED and occ.get("waiting_reason"):
        out["waiting_reason"] = occ["waiting_reason"]
    if occ.get("edited_after_commit"):
        out["edited_after_commit"] = True
    if occ.get("voice_request"):
        out["voice_request"] = occ["voice_request"]
    if occ.get("carrier"):
        out["carrier"] = occ["carrier"]
    if occ.get("delivery"):
        out["delivery"] = occ["delivery"]
    if occ.get("confirmation"):
        out["confirmation"] = occ["confirmation"]
    if occ.get("now_request_id"):   # ANNOUNCE NOW: the request that carried it
        out["now_request_id"] = occ["now_request_id"]
    if occ.get("voice"):
        out["voice"] = occ["voice"]
    return out


def agenda_snapshot(db_path=None) -> dict[str, Any]:
    """Every announcement the programming agenda shows, READ ONLY, uncapped
    (the Station card's status_snapshot keeps its own 8 / 5):

      * every calendar occurrence the store holds -- one-time and each
        synced occurrence of a recurring event;
      * every typed Request Line announcement waiting for the next song
        change (delivery NEXT), and those that finished.

    Never an immediate ANNOUNCE NOW request (delivery NOW): it stays in its
    own history. Never one closed as a repeat of words that had just aired.
    Nothing here writes; an untrustworthy store is reported, as there."""
    import settings as settings_mod
    cfg = settings_mod.announcements_config()
    problem = None
    try:
        state = load_state()
    except StoreUnavailable as exc:
        problem = str(exc)
        state = empty_state()
    rows = []
    for o in state["occurrences"].values():
        if o.get("source") == REQUEST_SOURCE:
            if not _is_next(o) or str(o.get("expire_reason") or "").startswith(NOT_REPEATED + ":"):
                continue
        view = _public_view(o, db_path)
        if o.get("source") == REQUEST_SOURCE:
            view["queue_id"] = o.get("queue_id")
            view["wait_until"] = o.get("now_deadline")
        else:
            view["calendar_write"] = _writes_for(state, o.get("source"))
        rows.append(view)
    rows.sort(key=lambda v: str(v.get("start") or ""))
    return {"ok": True, "enabled": cfg["enabled"], "late_air_minutes": cfg["late_air_minutes"],
            "occurrences": rows, "store_problem": problem}


# --- changing ONE waiting announcement (programming slice 3b) ---------------------
#
# A Request Line announcement waiting for the next song change is changed in
# THIS store, on its own id: cancelled (it never airs) or given new words. A
# calendar announcement is changed in its calendar first, by the integration,
# and only on the dedicated ParlorWave Announcements calendar; these doors
# then bring this store's copy in line at once (the next sync agrees). Only
# an occurrence still waiting may change: one on its way to the speaker, or
# finished, is left exactly as it is. Nothing here makes a second record.

#: A waiting announcement cancelled on purpose (the card, the Request Line):
#: "cancelled", never "missed".
CANCELLED_BY_LISTENER = "cancelled_by_listener"
_CHANGEABLE = (SCHEDULED, INVALID)


def _calendar_writes(raw: Any, sources: dict[str, str]) -> dict[str, Any] | None:
    """The integration's report of the dedicated calendar, bounded: one
    selected calendar and two yes/no answers, or None."""
    if not isinstance(raw, dict):
        return None
    eid = raw.get("entity_id")
    if not isinstance(eid, str) or not eid.startswith("calendar.") or eid not in sources:
        return None
    return {"entity_id": eid, "update": raw.get("update") is True,
            "delete": raw.get("delete") is True, "create": raw.get("create") is True}


def _writes_for(state: dict[str, Any], source: Any) -> dict[str, bool] | None:
    """What ParlorWave may do to an event of `source`'s calendar: None for
    every calendar but the dedicated one (read only), else {update, delete}."""
    w = state.get("calendar_writes")
    if isinstance(w, dict) and w.get("entity_id") == source:
        return {"update": w.get("update") is True, "delete": w.get("delete") is True}
    return None


def writable_calendar() -> dict[str, Any] | None:
    """The calendar new announcements are written to, as the integration
    last reported it: {entity_id, create, update, delete}, or None (none
    designated, or an integration too old to say). READ ONLY."""
    w = load_state().get("calendar_writes")
    return dict(w) if isinstance(w, dict) and w.get("entity_id") else None


def summary_for(mode: str, payload: str) -> str:
    """The calendar summary that reads back as (mode, payload)."""
    prefix = {announce_copy.MODE_EXACT: "ANNOUNCE EXACT",
              announce_copy.MODE_NOW: "ANNOUNCE NOW"}.get(mode, "ANNOUNCE")
    return f"{prefix} {payload}"


def action_view(oid: str) -> dict[str, Any] | None:
    """One occurrence as the doors that change it need it. READ ONLY."""
    state = load_state()
    occ = state["occurrences"].get(str(oid))
    if not isinstance(occ, dict):
        return None
    typed = occ.get("source") == REQUEST_SOURCE
    return {"id": occ["id"], "source": occ["source"], "typed": typed,
            "delivery": occ.get("delivery"), "state": occ["state"],
            "start": occ.get("start"), "end": occ.get("end"), "mode": occ.get("mode"),
            "payload": occ.get("payload"), "queue_id": occ.get("queue_id"),
            "recurring": occ.get("recurring") is True,
            "calendar_write": None if typed else _writes_for(state, occ.get("source"))}


def changeable(occ: dict[str, Any]) -> str | None:
    """Why this occurrence may not change now, or None."""
    if occ["state"] == COMMITTED:
        return "on_its_way"
    if occ["state"] not in _CHANGEABLE or (occ.get("typed") and occ["state"] != SCHEDULED):
        return "already_over"
    return None


def new_words(occ: dict[str, Any], text: Any) -> tuple[str | None, str | None]:
    """(the words an edit would give `occ`, or None; the refusal reason).
    A typed line is cleaned as the Request Line cleans it; a calendar
    one is read as its new summary would be read."""
    import announce_now
    if occ.get("typed"):
        try:
            return announce_now.clean_text(text), None
        except announce_now.Refused as exc:
            return None, exc.reason
    if not isinstance(text, str):
        return None, announce_copy.INVALID_EMPTY
    parsed = announce_copy.parse_summary(summary_for(occ.get("mode") or "", text))
    if parsed["invalid_reason"]:
        return None, parsed["invalid_reason"]
    return parsed["payload"], None


def cancel_waiting(oid: str, *, now: datetime | None = None) -> dict[str, Any]:
    """Cancel one waiting announcement here: it never airs. {ok, reason}."""
    import dj_context
    import settings as settings_mod
    now_dt = now or service_clock.legacy_now()
    local_now = dj_context.station_now(now_dt)
    stamp = (local_now or now_dt).isoformat()
    with _state_lock:
        state = load_state()
        occ = state["occurrences"].get(str(oid))
        if occ is None:
            return {"ok": False, "reason": "no_such_announcement"}
        if occ.get("source") == REQUEST_SOURCE and local_now is not None:
            if _reconcile_request(occ, local_now, settings_mod.announcements_config()):
                _save_state(state)
        why = changeable({**occ, "typed": occ.get("source") == REQUEST_SOURCE})
        if why:
            return {"ok": False, "reason": why}
        occ.update(state=EXPIRED, expire_reason=CANCELLED_BY_LISTENER, updated_at=stamp)
        _save_state(state)
    logger.info("announcement %s cancelled before it aired", oid)
    return {"ok": True, "reason": None}


def edit_waiting(oid: str, text: Any, *, now: datetime | None = None) -> dict[str, Any]:
    """New words for one waiting announcement, in place (same id, same
    time, same speaker). {ok, reason, payload, was}."""
    import dj_context
    import settings as settings_mod
    now_dt = now or service_clock.legacy_now()
    local_now = dj_context.station_now(now_dt)
    stamp = (local_now or now_dt).isoformat()
    with _state_lock:
        state = load_state()
        occs = state["occurrences"]
        occ = occs.get(str(oid))
        if occ is None:
            return {"ok": False, "reason": "no_such_announcement"}
        typed = occ.get("source") == REQUEST_SOURCE
        if typed and local_now is not None:
            if _reconcile_request(occ, local_now, settings_mod.announcements_config()):
                _save_state(state)
        view = {**occ, "typed": typed}
        why = changeable(view)
        if why:
            return {"ok": False, "reason": why}
        words, why = new_words(view, text)
        if why:
            return {"ok": False, "reason": why}
        was = occ["payload"]
        sha = _payload_sha(occ["mode"], words)
        if sha == occ.get("payload_sha") and occ["state"] == SCHEDULED:
            return {"ok": False, "reason": "unchanged", "payload": was, "was": was}
        if typed and any(o is not occ and o.get("source") == REQUEST_SOURCE
                         and o["state"] in (SCHEDULED, COMMITTED)
                         and o.get("queue_id") == occ.get("queue_id")
                         and o.get("payload_sha") == sha for o in occs.values()):
            return {"ok": False, "reason": "duplicate"}
        occ.update(payload=words, payload_sha=sha, state=SCHEDULED, invalid_reason=None,
                   updated_at=stamp)
        _save_state(state)
    logger.info("announcement %s: new words before it aired", oid)
    return {"ok": True, "reason": None, "payload": words, "was": was}


def _announcement_voices() -> list[dict[str, Any]]:
    try:
        import voice_library
        return voice_library.announcement_voices()
    except Exception:  # noqa: BLE001
        return []


def health_problems() -> list[dict[str, Any]]:
    """Findings for /health/problems: the two ways announcements are held
    closed that the operator must act on. Never raises."""
    import config as _config
    out: list[dict[str, Any]] = []
    try:
        problem = store_problem()
        if problem:
            out.append(_config.problem(
                "announcement_store_unreadable", _config.SEVERITY_ERROR,
                "announcements",
                f"the announcements record ({_state_path().name}) cannot "
                f"be trusted ({problem}); no announcement will air until it "
                "is repaired or restored, so nothing already aired can air "
                "twice",
                ("restore announcements_state.json from a backup; it is "
                 "missing although announcements have aired"
                 if problem == STORE_MISSING_WITH_HISTORY else
                 "restore announcements_state.json from a backup, or replace "
                 "it with a valid store; the unreadable file has been left "
                 "untouched for diagnosis")))
        import settings as settings_mod
        cfg_problem = settings_mod.announcements_config().get("problem")
        if cfg_problem:
            out.append(_config.problem(
                "announcement_settings_unreadable", _config.SEVERITY_ERROR,
                "announcements",
                f"the settings document cannot be read for announcements "
                f"({cfg_problem}); announcements are held off",
                "repair musicbrain_settings.json or save the Station "
                "settings again"))
    except Exception:  # noqa: BLE001
        logger.debug("announcement health check failed", exc_info=True)
    return out
