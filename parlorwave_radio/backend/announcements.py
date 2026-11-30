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
from typing import Any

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
        due = _due_occurrence(state, local_now, cfg)
        req_due, req_changed = _due_request(state, queue_id, session,
                                            local_now, cfg)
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
        _note_waiting(now_due.get("id"), incompatible)
        if incompatible:
            return incompatible
        return _commit_now(now_due, queue_id, local_now, cfg)
    request_hold = None
    if req_due is not None:
        # A Request Line announcement (see the REQUEST LINE section): the
        # same interruption path as a calendar ANNOUNCE NOW, once nothing is
        # ahead of it. While it waits, the rest of this pass still runs: a
        # News event or an announcement already on its way must be able to
        # air, or the two would wait on each other until the window closed.
        request_hold = (_now_unsafe(queue_id, deps)
                        or _program_ahead(queue_id, db_path))
        _note_waiting(req_due.get("id"), request_hold)
        if not request_hold:
            return _commit_now(req_due, queue_id, local_now, cfg,
                               source=REQUEST_SOURCE)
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
    if cfg.get("combine_with_dj"):
        waiting = _carrier_wait(due, session, queue_id, now_dt, local_now,
                                cfg, db_path)
        if waiting:
            return waiting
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
        if occ.get("source") == REQUEST_SOURCE:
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
                    attempts = int(occ.get("attempts") or 0)
                    in_window = (start_dt is not None
                                 and local_now <= _window_end(start_dt, cfg))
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
    it waited on a queue that could not carry it (queue_compat), or -- a
    typed request -- behind News or program audio that held the air, or it
    was simply late."""
    import announce_now
    import queue_compat
    why = occ.get("waiting_reason")
    if why in (queue_compat.BLOCK_REASON, announce_now.WAIT_DYNAMIC):
        return why
    if occ.get("source") == REQUEST_SOURCE and why in (
            WAIT_NEWS, WAIT_BREAK, WAIT_ANNOUNCEMENT):
        return why
    return "now_late"


def _adopt_delivery(occ: dict[str, Any], tel: dict[str, Any]) -> None:
    """A carrier's delivery mode, from its row: 'conversational' (the DJ's
    own words carried the whole message) or 'verbatim_floor'."""
    if occ.get("carrier"):
        mode = (tel.get("announcement_delivery") or {}).get("mode")
        if mode in ("conversational", "verbatim_floor"):
            occ["delivery"] = mode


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
                cfg: dict[str, Any], source: str = "calendar") -> str:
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
#   * ORDERING: it waits while a News event or any program audio -- a DJ
#     break, a liner, a calendar announcement -- is prepared, ready, queued as
#     next or on air for that queue (_program_ahead), and an ordinary DJ break
#     does not start in front of it (ordinary_dj_block_reason);
#   * no boundary airing, ever: switched off while it waits, it is cancelled
#     (now_disabled), not moved to a song boundary;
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
SESSION_CHANGED = "session_changed"
WAIT_NEWS = "news_ahead"
WAIT_BREAK = "break_ahead"
WAIT_ANNOUNCEMENT = "announcement_ahead"
#: news_schedule states in which a bulletin is prepared, ready, queued as the
#: next item or on air (ARMED: a fresh bulletin holds the next boundary)
NEWS_AHEAD_STATES = ("armed", "rendering", "ready", "queued",
                     "intro_airing", "bulletin_airing")
#: dj_breaks states in which a row is prepared, ready, queued or on air (a
#: merely planned intent has rendered nothing and is not ahead)
ROW_AHEAD_STATES = ("rendering", "ready", "queued", "airing")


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
                   session_id: str | None, now: datetime | None = None
                   ) -> dict[str, Any]:
    """Accept one typed announcement for the speaker (queue_id) and session
    the DJ is on. Returns its status view (`replayed: True` for a request_id
    already known; `duplicate_of` when the same words are already waiting for
    the same speaker; phase `not_repeated` when they aired there a moment
    ago, D7-1). Raises RequestRefused. Nothing airs from here: the
    scheduler pass decides when."""
    import announce_now
    import dj_context
    import settings as settings_mod
    if not isinstance(request_id, str) or not REQUEST_ID_RE.match(request_id):
        raise RequestRefused(announce_now.INVALID_REQUEST_ID)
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
        if not cfg.get("now_enabled"):
            raise RequestRefused(announce_now.REFUSED_DISABLED)
        if not queue_id or not session_id:
            raise RequestRefused(announce_now.REFUSED_NO_TARGET)
        if local_now is None:
            raise RequestRefused("station_clock_unknown")
        sha = _payload_sha(announce_copy.MODE_NOW, words)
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
        aired = announce_now.recently_aired(words, queue_id)
        if aired is None and len(live) >= REQUEST_LIVE_CAP:
            raise RequestRefused(announce_now.REFUSED_BUSY)
        stamp = local_now.isoformat()
        occs[oid] = {
            "id": oid, "source": REQUEST_SOURCE, "start": stamp, "end": None,
            "mode": announce_copy.MODE_NOW, "payload": words,
            "payload_sha": sha, "state": SCHEDULED, "invalid_reason": None,
            "first_seen": stamp, "updated_at": stamp, "break_token": None,
            "origin": None, "spoken_text": None, "aired_at": None,
            "attempts": 0, "expire_reason": None,
            "edited_after_commit": False, "voice_request": None,
            "voice": None, "request_id": request_id, "queue_id": queue_id,
            "session_id": session_id,
            # B3: the one deadline, fixed when it is typed
            "now_deadline": _now_window_end(local_now, cfg).isoformat(),
        }
        if aired is not None:
            occs[oid].update(state=EXPIRED, repeat_of=aired["id"],
                             expire_reason=f"{NOT_REPEATED}:{announce_now.ALREADY_ANNOUNCED}")
            logger.info("announcement %s (typed): not repeated -- the same words aired "
                        "on %s a moment ago (%s)", oid, queue_id, aired["id"])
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
    elif why.startswith("now_cancelled") or why == REQUEST_SWITCHED_OFF:
        phase = "cancelled"
    elif why.startswith(NOT_REPEATED + ":"):
        phase = "not_repeated"
    else:
        phase = "expired"
    out = {"id": occ["id"], "request_id": occ.get("request_id"),
           "phase": phase, "state": st, "queue_id": occ.get("queue_id"),
           "created_at": occ.get("first_seen")}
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
    return out


def _reconcile_request(occ: dict[str, Any], local_now: datetime,
                       cfg: dict[str, Any]) -> bool:
    """A typed announcement's own reconciliation. True when it changed."""
    stamp = local_now.isoformat()
    if occ["state"] == COMMITTED and occ.get("now_request_id"):
        # R-2 (ten minutes at most, in all) is B3's one deadline: there
        return _reconcile_now(occ, local_now, cfg)
    if occ["state"] != SCHEDULED:
        return False
    if not cfg.get("now_enabled"):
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
    if not cfg.get("now_enabled"):
        return None, False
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
        start = _start_local(o, local_now)
        deadline = _now_deadline(o, cfg, local_now)
        if due is None and start is not None and deadline is not None \
                and start <= local_now <= deadline:
            due = o
    return due, changed


def _program_ahead(queue_id: str, db_path=None) -> str | None:
    """Is a News event or program audio ahead of a typed announcement on this
    queue -- prepared, ready, queued as the next item, or on air? Unreadable
    is ahead (the announcement waits; its window bounds the wait)."""
    try:
        import news_schedule
        ns = news_schedule.load_state()
        if ns.get("state") in NEWS_AHEAD_STATES \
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
        if row["state"] in ROW_AHEAD_STATES:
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


def _request_waiting_on(state: dict[str, Any], queue_id: str) -> bool:
    """A typed announcement is waiting for this queue inside its window: the
    DJ does not start a new break in front of it. ONLY while it waits on
    nothing yet or on News. The DJ's pass reads this as a whole-pass block,
    so a request waiting BEHIND a DJ break or an announcement row must not
    block that row's own insertion (each would wait for the other until the
    window closed); on an Endless Mix no DJ break airs anyway. Reads the
    station clock only when such a request exists (the DJ asks every pass)."""
    waiting = [o for o in state["occurrences"].values()
               if o.get("source") == REQUEST_SOURCE and o["state"] == SCHEDULED
               and o.get("queue_id") == queue_id
               and o.get("waiting_reason") in (None, WAIT_NEWS)]
    if not waiting:
        return False
    try:
        import dj_context
        local_now = dj_context.station_now(service_clock.legacy_now())
    except Exception:  # noqa: BLE001
        return False
    if local_now is None:
        return False
    for o in waiting:
        start = _start_local(o, local_now)
        if start is None:
            continue
        # B3: exactly until the request's own deadline (an older record
        # without one: the ten minutes it was accepted under)
        stored = _parse_dt(o.get("now_deadline"))
        deadline = (stored.astimezone(local_now.tzinfo)
                    if stored is not None and stored.tzinfo is not None
                    else start + timedelta(seconds=NOW_LATE_S))
        if start <= local_now <= deadline:
            return True
    return False


def _due_occurrence(state: dict[str, Any], local_now: datetime,
                    cfg: dict[str, Any]) -> dict[str, Any] | None:
    due = [o for o in state["occurrences"].values()
           if o["state"] == SCHEDULED and _selected(state, o["source"])
           and o["source"] != REQUEST_SOURCE      # never a boundary airing
           and not _now_mode_on(o, cfg)
           and (start := _start_local(o, local_now)) is not None
           and start <= local_now <= _window_end(start, cfg)]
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
    that setting is about inserts, and a safe pause/resume of a dynamic queue
    has not been demonstrated (announce_now.WAIT_DYNAMIC). Unreadable, or a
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
                and not announce_now.DYNAMIC_PAUSE_RESUME_VERIFIED:
            return announce_now.WAIT_DYNAMIC
        return None
    except Exception:  # noqa: BLE001 - unreadable: the old path decides
        return None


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
            replaced: dict[str, Any] | None = None) -> str:
    """The one write that turns an occurrence into programming: build the
    copy, mint the row, persist the commitment BEFORE rendering (a crash
    mid-render leaves a row the TTL fails and the next pass retries),
    then render and take the boundary if it is open right now."""
    import dj_engine
    copy, origin = _build_copy(occ, cfg, deps)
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
                    attempts=int(live.get("attempts") or 0) + 1,
                    committed_at=local_now.isoformat(),
                    updated_at=local_now.isoformat())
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
    if start_dt is None or local_now > _window_end(start_dt, cfg):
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
    # The SAME arbitration as the commit: this is the last look before
    # the claim, and at a music boundary the DJ plans its next intent in a
    # parallel pass -- so the intent is often only visible here (without
    # this, it was plain-revoked and the rendered-break protection did not
    # apply on this path).
    replaced: dict[str, Any] = {}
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


# --- plain ANNOUNCE rides the next DJ break -------------------------------------
#
# Off unless station.announcements.combine_with_dj. A due plain-ANNOUNCE
# occurrence first waits (at most combine_wait_minutes past its start) for
# the ordinary DJ break that is about to render; dj_engine binds it there
# (bind_for_dj_break) immediately before render_break and appends its copy
# to the DJ's words. Nothing reaches the planner or the writer: the copy is
# built by the same _build_copy every announcement uses (the validated
# Smart rewrite when that is on, otherwise the deterministic renderer), so
# the DJ adds personality around the message, never inside it.
#
# Anything that prevents a carrier -- EXACT, an explicit voice request, DJ
# disabled or silenced, no ordinary opportunity before the deadline, the
# deadline itself -- leaves the standalone path to air it. The no-replay
# contract is unchanged: the carrier's insert writes the same pre-claim
# hand-off note, and the occurrence reconciles from the carrier row exactly
# as from its own.

def _combinable(occ: dict[str, Any]) -> bool:
    return (occ.get("state") == SCHEDULED
            and not announce_copy.is_exact_words(occ.get("mode"))
            and not occ.get("voice_request"))


def _combine_deadline(occ: dict[str, Any], local_now: datetime,
                      cfg: dict[str, Any]) -> datetime | None:
    start_dt = _start_local(occ, local_now)
    if start_dt is None:
        return None
    return start_dt + timedelta(minutes=int(cfg.get("combine_wait_minutes")
                                            or 0))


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
            "carrier": CARRIER_DJ_BREAK}


def _bind(token: str, queue_id: str, now_dt: datetime,
          deps: dict[str, Any], db_path) -> dict[str, Any] | None:
    import settings as settings_mod
    cfg = settings_mod.announcements_config()
    if cfg.get("problem") or not cfg["enabled"] \
            or not cfg.get("combine_with_dj") or not token:
        return None
    import dj_context
    local_now = dj_context.station_now(now_dt)
    if local_now is None:
        return None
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
    # the floor reads verbatim when the writer does not deliver it.
    copy = announce_copy.deterministic_copy(str(occ.get("payload") or ""))
    origin = ORIGIN_DJ_BREAK
    with _state_lock:
        state = load_state()
        live = state["occurrences"].get(occ["id"])
        if live is None or not _combinable(live) or any(
                o["state"] == COMMITTED
                for o in state["occurrences"].values()):
            return None         # raced: standalone commit or another carrier
        live.update(state=COMMITTED, break_token=token,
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
        if _request_waiting_on(state, queue_id):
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

    def display_state(occ: dict[str, Any]) -> str:
        if occ["state"] != COMMITTED:
            return occ["state"]
        try:
            import dj_engine
            row = dj_engine.get_break(occ.get("break_token") or "", db_path)
            return f"committed:{row['state']}" if row else "committed"
        except Exception:  # noqa: BLE001
            return "committed"

    def public(occ: dict[str, Any]) -> dict[str, Any]:
        out = {"id": occ["id"], "source": occ["source"],
               "start": occ["start"], "mode": occ["mode"],
               "payload": occ["payload"], "state": display_state(occ),
               "origin": occ.get("origin")}
        if occ.get("invalid_reason"):
            out["invalid_reason"] = occ["invalid_reason"]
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
