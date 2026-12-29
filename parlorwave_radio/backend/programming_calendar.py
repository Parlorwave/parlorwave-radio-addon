"""Programming Calendar V1 -- slice 1: the durable store and SCHEDULED ONE-SHOTS.

Accepted design: artifacts/alpha6-architecture-challenge-20261127/
PROGRAMMING-CALENDAR-RECONCILIATION.md (the ten accepted corrections) as
governed by PRODUCT-DECISION-CLOSEOUT-ADDENDUM-20261127.md.

    "Play Paper Boats at eleven tonight."
    "Play a Christmas song at noon."

WHAT THIS SLICE IS. The versioned store ($BASE_DIR/programming_calendar.json)
and one-shot entries end to end: committed with a truthful read-back,
projected at the right song boundary as a mix-program Request
(origin_kind = scheduled_request, so request-aware hosting says "on
schedule", never "someone asked"), and tracked honestly through
  pending -> placing -> placed -> aired          (fulfilled; on_time recorded)
                     \\-> expired(reason)         (window missed, station off,
                                                  no song, queued but never aired)
            cancelled                             (by the listener)
Selection is not fulfilment: only a play MA's own history shows is "aired".
Nothing is ever removed from Music Assistant's queue (PC-ISS-05).

WHAT IT IS NOT (yet). Creating, editing and resting standing policies by
conversation, the governing-bulletin News exception (OD-A6-02), the
authorization doors (OD-A6-01) and the panel card are later slices. The
store already reads and keeps their entries (schema 1), and the
conversation refuses them honestly. A stored policy RUNS (E3, the standing
overlay at the end of this module) only with the feature on. The whole feature is
OFF unless MUSICBRAIN_PROGRAMMING_CALENDAR=1 (see enabled()); off, only the
fail-closed temporal gate in programming_intent is active.

Store rules: atomic replace with fsync; a corrupt or future-schema file is
never overwritten -- execution holds and the problem is reported
(programming_store_unavailable). Terminal entries are pruned 14 days on.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import tempfile
import threading
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

import calendar_dates as CD

logger = logging.getLogger("musicbrain")

SCHEMA = 1
STORE_FILE = "programming_calendar.json"
EARLY_S = LATE_S = 150
RETAIN_TERMINAL_DAYS = 14
#: A one-shot further ahead than this is refused at commit.
MAX_AHEAD = timedelta(days=400)
#: Placed but never aired within this is "queued_not_aired" (MP.REQUEST_TRACK_TTL).
PLACED_TTL = timedelta(minutes=90)

PENDING, PLACING, PLACED, AIRED, EXPIRED, CANCELLED = (
    "pending", "placing", "placed", "aired", "expired", "cancelled")
TERMINAL = (AIRED, EXPIRED, CANCELLED)


#: A private trial's switch: this (empty) file in the station's data folder
#: turns the calendar on without rebuilding the add-on; removing it turns it
#: off again. "0" in the environment wins over the file.
TRIAL_SWITCH = "programming_calendar.on"


def enabled() -> bool:
    """The whole feature is off unless explicitly enabled (slice 1):
    MUSICBRAIN_PROGRAMMING_CALENDAR=1, or the trial switch file."""
    env = os.environ.get("MUSICBRAIN_PROGRAMMING_CALENDAR", "")
    if env in ("0", "1"):
        return env == "1"
    try:
        import paths
        return (Path(paths.BASE_DIR) / TRIAL_SWITCH).is_file()
    except Exception:  # noqa: BLE001 - unreadable is off
        return False


class StoreUnavailable(Exception):
    """The file exists but cannot be trusted (corrupt / future schema)."""


_LOCK = threading.RLock()


class Store:
    def __init__(self, base_dir: str | Path):
        self.path = Path(base_dir) / STORE_FILE

    def read(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"schema": SCHEMA, "entries": {}, "ledger": {}}
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise StoreUnavailable(f"unreadable: {type(exc).__name__}") from exc
        if not isinstance(doc, dict) or doc.get("schema") != SCHEMA \
                or not isinstance(doc.get("entries"), dict) \
                or not isinstance(doc.get("ledger"), dict):
            raise StoreUnavailable("unknown schema")
        return doc

    def write(self, doc: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=STORE_FILE)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(doc, f, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def update(self, fn: Callable[[dict[str, Any]], Any]) -> Any:
        """Read-modify-write under one lock. Raises StoreUnavailable and
        never writes over an untrustworthy file."""
        with _LOCK:
            doc = self.read()
            before = json.dumps(doc, sort_keys=True)
            out = fn(doc)
            if json.dumps(doc, sort_keys=True) != before:
                self.write(doc)
            return out


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _parse(s: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(s) if s else None
    except (TypeError, ValueError):
        return None


# --- one-shots ---------------------------------------------------------------------------

def one_shot_instant(entry: dict[str, Any]) -> datetime:
    """T: the entry's station-local wall time as an aware instant (a
    nonexistent DST time clamps to the transition, PC-ISS-06)."""
    tz = ZoneInfo(entry["tz"])
    day, hhmm = entry["at_local"].split("T")
    return CD.resolve_local(date.fromisoformat(day), hhmm, tz)


def window(entry: dict[str, Any]) -> tuple[datetime, datetime]:
    """[T - early, deadline]. Slice 1: deadline = T + late (the governing-
    bulletin exception of OD-A6-02 is a later slice)."""
    t = one_shot_instant(entry)
    return (t - timedelta(seconds=int(entry.get("early_s", EARLY_S))),
            t + timedelta(seconds=int(entry.get("late_s", LATE_S))))


def new_one_shot(*, subject: dict[str, Any], at_local: str, tz: str, now: datetime,
                 source_text: str, created_by: str, created_by_admin: bool,
                 queue_id: str | None = None) -> dict[str, Any]:
    """`queue_id`: the station the listener named (an explicit player); such
    a one-shot plays there only. Without one it belongs to whichever ONE
    station is playing at its time -- two at once is refused (Q6b)."""
    return {"id": "pc_" + secrets.token_hex(4), "kind": "one_shot", "tz": tz,
            "created_at": _iso_utc(now), "created_by": created_by,
            "created_by_admin": bool(created_by_admin), "source_text": source_text[:200],
            "status": "active", "revision": 1, "subject": dict(subject),
            "at_local": at_local, "early_s": EARLY_S, "late_s": LATE_S,
            **({"queue_id": str(queue_id)} if queue_id else {})}


def refuse_ambiguous(doc: dict[str, Any], entry_ids: list[str], now: datetime,
                     stations: list[str]) -> list[str]:
    """Owner Q6b / PC-ACC-35: a due one-shot meets more than one station
    playing -- ambiguous ownership prevents execution. Expired
    `ambiguous_station` (the stations named), never placed on a guess."""
    done = []
    for eid in entry_ids:
        e = doc["entries"].get(eid) or {}
        led = doc["ledger"].get(f"{eid}@once") or {"state": PENDING}
        if e.get("status") != "active" or led.get("state") != PENDING:
            continue
        led.update(state=EXPIRED, reason="ambiguous_station", stations=sorted(stations)[:4],
                   at=_iso_utc(now))
        doc["ledger"][f"{eid}@once"] = led
        e["status"] = "expired"
        done.append(eid)
    return done


def commit_one_shot(store: Store, entry: dict[str, Any], now: datetime) -> str | None:
    """Store the entry, or say why not: "past" / "too_far"."""
    t = one_shot_instant(entry)
    if t <= now:
        return "past"
    if t - now > MAX_AHEAD:
        return "too_far"

    def _put(doc):
        doc["entries"][entry["id"]] = entry
        doc["ledger"][f"{entry['id']}@once"] = {"state": PENDING}
    store.update(_put)
    return None


def state_of(doc: dict[str, Any], entry_id: str) -> dict[str, Any]:
    return doc["ledger"].get(f"{entry_id}@once") or {}


def cancel(store: Store, entry_id: str, now: datetime) -> bool:
    """Cancel a one-shot not yet placed. A placed song is already in MA's
    queue and is never pulled back out (it is only no longer tracked)."""
    def _cancel(doc):
        e = doc["entries"].get(entry_id)
        led = doc["ledger"].get(f"{entry_id}@once") or {}
        if not e or e.get("status") != "active" or led.get("state") in TERMINAL:
            return False
        e["status"] = "cancelled"
        led.update(state=CANCELLED, reason="cancelled_by_listener", at=_iso_utc(now))
        doc["ledger"][f"{entry_id}@once"] = led
        return True
    return bool(store.update(_cancel))


def upcoming(doc: dict[str, Any], now: datetime) -> list[dict[str, Any]]:
    """Active one-shots not yet terminal, soonest first."""
    out = []
    for e in doc["entries"].values():
        if e.get("kind") != "one_shot" or e.get("status") != "active":
            continue
        led = state_of(doc, e["id"])
        if led.get("state") in TERMINAL:
            continue
        out.append({**e, "_state": led.get("state", PENDING), "_at": one_shot_instant(e)})
    return sorted(out, key=lambda x: x["_at"])


def due(doc: dict[str, Any], now: datetime) -> list[dict[str, Any]]:
    """Pending one-shots whose window is open at `now`."""
    out = []
    for e in upcoming(doc, now):
        lo, hi = window(e)
        if e["_state"] == PENDING and lo <= now <= hi:
            out.append(e)
    return out


def request_id(entry_id: str) -> str:
    return f"cal-{entry_id}"


#: Why a one-shot was not played, as the ledger records it (`reason`). A
#: miss keeps its own reason, and "why didn't X play?" is answered from it
#: (Owner C, 11-29). Never "station_not_playing" when the evidence says more.
MISS_REASONS = (
    "station_off",            # no ParlorWave listening session on the station in the window
    "player_paused",          # the station was paused through (part of) the window
    "no_boundary",            # playing, but no song change fell inside the window (PC-ACC-13)
    "missed_while_down",      # ParlorWave was not running when the window passed (PC-ACC-38)
    "not_placed",             # a song change came, but the song could not be put in
    "window_missed",          # put in line, never placed inside the window (+ `why`)
    "queued_not_aired",       # placed on time; playback stopped before it played
    "ambiguous_station",      # two stations at once: refused, never guessed (Owner Q6b)
    "station_not_playing",    # slice 1's catch-all: only when nothing better is known
)


def reconcile(doc: dict[str, Any], now: datetime, *, program_requests: dict[str, Any],
              played: Callable[[str, str | None], bool],
              why_missed: Callable[[dict[str, Any], datetime, datetime], str | None] | None = None
              ) -> list[tuple[str, str]]:
    """Advance the ledger from what the mix program and MA's own history
    show. `program_requests`: {request id: MP.Request} on this queue now.
    `played(uri, queue_item_id)`: did MA's history play it? `why_missed(entry,
    lo, hi)`: the evidence-backed reason a one-shot no boundary ever picked up
    missed its window (mix_api.calendar_miss_reason), or None when unknown.
    Returns the changes [(entry_id, new_state)]."""
    changes: list[tuple[str, str]] = []
    for e in list(doc["entries"].values()):
        if e.get("kind") != "one_shot" or e.get("status") != "active":
            continue
        key = f"{e['id']}@once"
        led = doc["ledger"].get(key) or {"state": PENDING}
        st = led.get("state")
        if st in TERMINAL:
            continue
        lo, hi = window(e)
        r = program_requests.get(request_id(e["id"]))
        if st == PLACING:
            if r is not None and getattr(r, "state", None) == "inserted" and r.queue_item_id:
                led.update(state=PLACED, queue_item_id=r.queue_item_id, uri=r.uri,
                           placed_at=_iso_utc(now))
            elif r is None:
                led.update(state=EXPIRED, reason=led.get("why") or "not_placed",
                           at=_iso_utc(now))
            elif now > hi:
                led.update(state=EXPIRED, reason=led.get("why") or "window_missed",
                           at=_iso_utc(now))
        elif st == PLACED:
            if played(led.get("uri") or "", led.get("queue_item_id")):
                led.update(state=AIRED, aired_at=_iso_utc(now), on_time=now <= hi + timedelta(
                    minutes=10), reason=None if now <= hi + timedelta(minutes=10)
                    else "aired_late_after_queue_delay")
            elif now - (_parse(led.get("placed_at")) or now) > PLACED_TTL:
                led.update(state=EXPIRED, reason="queued_not_aired", at=_iso_utc(now))
        elif st == PENDING and now > hi:
            why = None
            if why_missed is not None:
                try:
                    why = why_missed(e, lo, hi)
                except Exception:  # noqa: BLE001 - unknown evidence is the catch-all
                    why = None
            led.update(state=EXPIRED, reason=why if why in MISS_REASONS else "station_not_playing",
                       at=_iso_utc(now))
        if led.get("state") != st:
            doc["ledger"][key] = led
            changes.append((e["id"], led["state"]))
            if led["state"] in TERMINAL:
                e["status"] = "completed" if led["state"] == AIRED else "expired"
    return changes


def housekeep(doc: dict[str, Any], now: datetime, *,
              request_state: Callable[[str, str], str | None] | None = None
              ) -> list[tuple[str, dict[str, Any]]]:
    """Start-up (PC-ACC-38): a one-shot whose whole window passed while this
    service was not running is recorded as missed_while_down -- never placed
    late. Pending ones, and placing ones whose request never left the mix
    program (`request_state(queue_id, request_id)` is None or "waiting");
    one Music Assistant may already have is left to reconcile. Returns
    [(entry_id, ledger row)] for those marked."""
    out = []
    for e in list(doc["entries"].values()):
        if e.get("kind") != "one_shot" or e.get("status") != "active":
            continue
        key = f"{e['id']}@once"
        led = doc["ledger"].get(key) or {"state": PENDING}
        if led.get("state") not in (PENDING, PLACING) or now <= window(e)[1]:
            continue
        if led.get("state") == PLACING and request_state is not None and led.get("queue_id"):
            if request_state(led["queue_id"], led.get("request_id") or request_id(e["id"])) \
                    not in (None, "waiting"):
                continue
        led.update(state=EXPIRED, reason="missed_while_down", at=_iso_utc(now))
        doc["ledger"][key] = led
        e["status"] = "expired"
        out.append((e["id"], dict(led)))
    return out


def prune(doc: dict[str, Any], now: datetime) -> int:
    """Drop terminal one-shots (and their ledger) 14 days after their time."""
    gone = 0
    for eid, e in list(doc["entries"].items()):
        if e.get("kind") != "one_shot" or e.get("status") == "active":
            continue
        try:
            when = one_shot_instant(e)
        except Exception:  # noqa: BLE001
            when = now
        if now - when > timedelta(days=RETAIN_TERMINAL_DAYS):
            doc["entries"].pop(eid, None)
            doc["ledger"].pop(f"{eid}@once", None)
            gone += 1
    return gone


# --- slice 2A: standing policies (PURE; nothing calls these at runtime yet) -------
#
# A standing policy is "a Christmas song every other song, Nov 27 - Dec 25",
# "more Ada Venn, weekday mornings 6-9", "keep Quarry Light out of what I add".
# Slice 2A is the arithmetic and the contracts only: validation, the active
# occurrence (date range, weekdays, daily / overnight windows, DST per
# PC-ISS-06), lexicographic specificity (PC-ISS-07), same-subject shadowing
# (PC-ISS-08), commit-time capacity, projection into `cal-<id>` preferences,
# and the mandatory confirmation (OD-A6-03: a proposal stores NOTHING until
# "yes"). It is NOT wired into the boundary pass or the conversation, even
# with the feature flag on: a projected policy without slice 3's suspensions
# would come straight back after "back to normal".

POLICY_MODES = ("cadence", "prefer", "avoid")
POLICY_SUBJECT_KINDS = ("theme", "artist", "genre", "era")
PROPOSAL_TTL = timedelta(minutes=5)
OPEN_ENDED_DAYS = 9999
#: how far ahead commit-time capacity looks for days two policies share
CAPACITY_HORIZON_DAYS = 400


class PolicyInvalid(ValueError):
    """A policy the station cannot keep as stated (reason in args[0])."""


def _hhmm(s: Any, *, end: bool = False) -> str:
    """"HH:MM", zero-padded ("7:5" is stored as "07:05"), so string order is
    time order everywhere after this; "24:00" only as an end."""
    v = str(s or "")
    if end and v == "24:00":
        return v
    try:
        return datetime.strptime(v, "%H:%M").strftime("%H:%M")
    except ValueError:
        raise PolicyInvalid("bad_time") from None


def _mins(hhmm: str) -> int:
    h, m = str(hhmm).split(":")
    return int(h) * 60 + int(m)


def _schedule(raw: dict[str, Any] | None, today: date) -> dict[str, Any]:
    raw = dict(raw or {})
    try:
        start = date.fromisoformat(raw["date_start"]) if raw.get("date_start") else today
        end = date.fromisoformat(raw["date_end"]) if raw.get("date_end") else None
    except (TypeError, ValueError):
        raise PolicyInvalid("bad_date") from None
    if end is not None and end < start:
        raise PolicyInvalid("ends_before_it_starts")
    if end is not None and end < today:
        raise PolicyInvalid("past")
    wd = raw.get("weekdays")
    if wd is not None:
        if not isinstance(wd, list) or not wd or any(
                not isinstance(x, int) or not 0 <= x <= 6 for x in wd):
            raise PolicyInvalid("bad_weekdays")
        wd = sorted(set(wd))
        if len(wd) == 7:
            wd = None
    ts, te = raw.get("time_start"), raw.get("time_end")
    if (ts is None) != (te is None):
        raise PolicyInvalid("half_a_window")
    if ts is not None:
        ts, te = _hhmm(ts), _hhmm(te, end=True)
        if ts == te:
            raise PolicyInvalid("empty_window")
    return {"date_start": start.isoformat(), "date_end": end.isoformat() if end else None,
            "weekdays": wd, "time_start": ts, "time_end": te}


def new_policy(*, subject: dict[str, Any], mode: str, schedule: dict[str, Any] | None,
               tz: str, now: datetime, created_by: str, created_by_admin: bool,
               every_n: int | None = None, level: str | None = None,
               source_text: str = "") -> dict[str, Any]:
    """A validated policy entry (not stored). Raises PolicyInvalid."""
    if not isinstance(subject, dict) or subject.get("kind") not in POLICY_SUBJECT_KINDS \
            or not subject.get("key"):
        raise PolicyInvalid("subject_not_a_policy")       # a single song never loops
    if mode not in POLICY_MODES:
        raise PolicyInvalid("bad_mode")
    if mode == "cadence":
        if not isinstance(every_n, int) or not 2 <= every_n <= 10:
            raise PolicyInvalid("cadence_out_of_range")
        level = None
    else:
        every_n = None
        if mode == "prefer":
            level = level or "normal"
            if level not in ("light", "normal", "heavy"):
                raise PolicyInvalid("bad_level")
        else:
            level = None                                  # one AVOID: "keep X out"
    try:
        zone = ZoneInfo(tz)
    except Exception:  # noqa: BLE001
        raise PolicyInvalid("bad_zone") from None
    sched = _schedule(schedule, now.astimezone(zone).date())
    return {"id": "pc_" + secrets.token_hex(4), "kind": "policy", "tz": tz,
            "created_at": _iso_utc(now), "created_by": created_by,
            "created_by_admin": bool(created_by_admin), "source_text": source_text[:200],
            "status": "active", "revision": 1, "subject": dict(subject), "mode": mode,
            "every_n": every_n, "level": level, "schedule": sched}


def _on_date(sched: dict[str, Any], d: date) -> bool:
    if d < date.fromisoformat(sched["date_start"]):
        return False
    if sched.get("date_end") and d > date.fromisoformat(sched["date_end"]):
        return False
    return sched.get("weekdays") is None or d.weekday() in sched["weekdays"]


def occurrence_window(entry: dict[str, Any], day: date) -> tuple[datetime, datetime] | None:
    """The UTC window of the occurrence that STARTS on station-local `day`,
    or None (not a scheduled day, or zero length after a DST clamp). An
    overnight window (end <= start) belongs to its start day."""
    sched = entry["schedule"]
    if not _on_date(sched, day):
        return None
    tz = ZoneInfo(entry["tz"])
    ts, te = sched.get("time_start"), sched.get("time_end")
    nxt = day + timedelta(days=1)
    if ts is None:
        start, end = CD.resolve_local(day, "00:00", tz), CD.resolve_local(nxt, "00:00", tz)
    else:
        start = CD.resolve_local(day, ts, tz)
        if te == "24:00":
            end = CD.resolve_local(nxt, "00:00", tz)
        elif _mins(te) <= _mins(ts):
            end = CD.resolve_local(nxt, te, tz)
        else:
            end = CD.resolve_local(day, te, tz)
    start, end = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
    return (start, end) if start < end else None


def occurrence(entry: dict[str, Any], now: datetime) -> tuple[datetime, datetime] | None:
    """The active occurrence's UTC window at `now`, or None."""
    if entry.get("kind") != "policy" or entry.get("status") != "active":
        return None
    local = now.astimezone(ZoneInfo(entry["tz"])).date()
    for d in (local, local - timedelta(days=1)):          # yesterday's overnight window
        w = occurrence_window(entry, d)
        if w and w[0] <= now < w[1]:
            return w
    return None


def occurrence_key(entry: dict[str, Any], window_start: datetime) -> str:
    """Ledger key of an occurrence: its station-local START date, so a
    repeated fall-back hour never makes a second occurrence."""
    return f"{entry['id']}@{window_start.astimezone(ZoneInfo(entry['tz'])).date().isoformat()}"


def daily_hours(sched: dict[str, Any]) -> float:
    ts, te = sched.get("time_start"), sched.get("time_end")
    if ts is None:
        return 24.0
    a = _mins(ts)
    b = 24 * 60 if te == "24:00" else _mins(te)
    return ((b - a) % (24 * 60) or 24 * 60) / 60.0


def span_days(sched: dict[str, Any]) -> int:
    if not sched.get("date_end"):
        return OPEN_ENDED_DAYS
    return (date.fromisoformat(sched["date_end"]) - date.fromisoformat(sched["date_start"])).days + 1


def specificity_key(entry: dict[str, Any]) -> tuple:
    """PC-ISS-07, smaller first: a 1-2 day special beats routine policies,
    then the narrower daily window, fewer weekdays, the shorter date range,
    and the most recently created."""
    s = entry["schedule"]
    span = span_days(s)
    created = _parse(entry.get("created_at"))
    return (0 if span <= 2 else 1, daily_hours(s), len(s["weekdays"]) if s.get("weekdays") else 7,
            span, -(created.timestamp() if created else 0.0))


def policy_pref(entry: dict[str, Any], window: tuple[datetime, datetime]):
    """The `cal-<id>` preference for one occurrence. created_at is the
    occurrence's start. Together with Music Rotation (c1ae29a, where
    mix_program.pick_seed includes created_at) that makes the pick order
    rotate daily and stay put across restarts inside one occurrence; on
    this branch alone (pick seed = id + count) it does NOT rotate daily."""
    import mix_program as MP
    mode = {"cadence": MP.EVERY, "prefer": MP.SHARE, "avoid": MP.AVOID}[entry["mode"]]
    return MP.Pref(id=f"cal-{entry['id']}", subject=dict(entry["subject"]), mode=mode,
                   created_at=_iso_utc(window[0]), expires_at=_iso_utc(window[1]),
                   every=entry.get("every_n") if mode == MP.EVERY else None,
                   level=entry.get("level") if mode == MP.SHARE else None,
                   origin_text=str(entry.get("source_text") or ""))


def active_policies(doc: dict[str, Any], now: datetime) -> list[tuple[dict[str, Any], tuple]]:
    """(entry, window) for every policy active at `now`, most specific first."""
    out = [(e, w) for e in doc.get("entries", {}).values()
           if e.get("kind") == "policy" and (w := occurrence(e, now))]
    out.sort(key=lambda ew: specificity_key(ew[0]))
    return out


def project_policies(doc: dict[str, Any], now: datetime, *, theirs: Any = ()
                     ) -> tuple[list[Any], list[dict[str, Any]]]:
    """The `cal-*` preferences this boundary would run, and what was left out
    and why. `theirs` are the listener's own temporary preferences: an
    "only X" suppresses every calendar policy; one on the same subject
    shadows it (PC-ISS-08). Add-policies past the mix capacity defer."""
    import mix_program as MP
    theirs = [p for p in theirs if not str(p.id).startswith("cal-")]
    active = active_policies(doc, now)
    if any(getattr(p, "only", False) for p in theirs):
        return [], [{"id": e["id"], "reason": "only_mix"} for e, _w in active]
    owner = {p.subject.get("key"): p.id for p in theirs}
    out: list[Any] = []
    skipped: list[dict[str, Any]] = []
    for e, w in active:
        key = e["subject"]["key"]
        if key in owner:
            skipped.append({"id": e["id"], "reason": "shadowed", "shadowed_by": owner[key]})
            continue
        pref = policy_pref(e, w)
        if pref.adds and MP.capacity_problem(
                [p for p in theirs if p.adds] + [p for p in out if p.adds] + [pref]):
            skipped.append({"id": e["id"], "reason": "capacity_deferred"})
            continue
        owner[key] = pref.id
        out.append(pref)
    return out, skipped


def commit_conflict(doc: dict[str, Any], entry: dict[str, Any], now: datetime) -> str | None:
    """Why this policy cannot run beside the active add-policies that would
    run AT THE SAME MOMENT, or None (PC-ACC-25: "every 2nd" + "every 3rd"
    is 0.83 > 0.75). Checked day by day across the shared date range
    (bounded), at every instant inside this policy's window where the set
    of other running policies changes -- another policy's window that
    starts the day after (inside an overnight window) included, and two
    policies that overlap this one at different hours never summed."""
    import mix_program as MP
    if entry["mode"] == "avoid":
        return None
    others = [e for e in doc.get("entries", {}).values()
              if e.get("kind") == "policy" and e.get("status") == "active"
              and e.get("mode") != "avoid" and e["id"] != entry["id"]]
    if not others:
        return None
    first = max(date.fromisoformat(entry["schedule"]["date_start"]),
                now.astimezone(ZoneInfo(entry["tz"])).date())
    last = (date.fromisoformat(entry["schedule"]["date_end"]) if entry["schedule"].get("date_end")
            else first + timedelta(days=CAPACITY_HORIZON_DAYS))
    last = min(last, first + timedelta(days=CAPACITY_HORIZON_DAYS))
    d = first
    while d <= last:
        mine = occurrence_window(entry, d)
        if mine:
            spans = []
            for e in others:
                for dd in (d - timedelta(days=1), d, d + timedelta(days=1)):
                    w = occurrence_window(e, dd)
                    if w and w[0] < mine[1] and mine[0] < w[1]:
                        spans.append((e, max(w[0], mine[0]), min(w[1], mine[1])))
            for t in sorted({mine[0]} | {a for _e, a, _b in spans}):
                running = {e["id"]: e for e, a, b in spans if a <= t < b}
                if running:
                    problem = MP.capacity_problem(
                        [policy_pref(e, mine) for e in running.values()]
                        + [policy_pref(entry, mine)])
                    if problem:
                        return problem
        d += timedelta(days=1)
    return None


def commit_policy(store: Store, entry: dict[str, Any], now: datetime) -> str | None:
    """Store a CONFIRMED policy, or say why not (a capacity problem)."""
    doc = store.read()
    problem = commit_conflict(doc, entry, now)
    if problem:
        return problem
    store.update(lambda d: d["entries"].__setitem__(entry["id"], entry))
    return None


# the four dimensions a read-back must state (OD-A6-03 / PC-ACC-47) ------------------

_DAYS = ("Mondays", "Tuesdays", "Wednesdays", "Thursdays", "Fridays", "Saturdays", "Sundays")


def _say_date(d: date) -> str:
    return f"{d.strftime('%B')} {d.day}"


def _say_time(hhmm: str) -> str:
    if hhmm in ("24:00", "00:00"):
        return "midnight"
    h, m = divmod(_mins(hhmm), 60)
    if (h, m) == (12, 0):
        return "noon"
    suffix = "AM" if h < 12 else "PM"
    h12 = h % 12 or 12
    return f"{h12}:{m:02d} {suffix}" if m else f"{h12} {suffix}"


def read_back(entry: dict[str, Any]) -> str:
    """What, which dates, which days, which hours -- and where: the speaker's
    station it is bound to, every station (`scope` all_stations), or, for a
    row with no recorded scope, the station (E6 review m-2: the two scoped
    proposals an administrator confirms never read alike). Never more than
    the entry says."""
    subj = str(entry["subject"].get("label") or entry["subject"].get("key"))
    if entry["mode"] == "cadence":
        what = f"{subj}, one song in every {entry['every_n']}"
    elif entry["mode"] == "prefer":
        of = "of " if subj.lower().startswith("the ") else ""      # "more of the Beatles"
        what = {"light": f"a little {of}{subj}", "normal": f"more {of}{subj}",
                "heavy": f"a lot more {of}{subj}"}[entry.get("level") or "normal"]
    else:
        what = f"{subj} kept out of what I add"
    s = entry["schedule"]
    start = date.fromisoformat(s["date_start"])
    hours = ("all day" if s.get("time_start") is None
             else f"from {_say_time(s['time_start'])} to {_say_time(s['time_end'])}")
    if s.get("date_end") == s["date_start"]:
        # one day (Owner 12-07: "Tomorrow morning, play jazz"): its date, once
        where = ("on every station" if entry.get("scope") == ALL_STATIONS
                 else f"on {entry.get('station_name') or entry['queue_id']}" if entry.get("queue_id")
                 else "on the station")
        return f"{what}: {start.strftime('%A')}, {_say_date(start)}, {hours}, {where}, just that day."
    dates = (f"{_say_date(start)} through {_say_date(date.fromisoformat(s['date_end']))}"
             if s.get("date_end") else f"from {_say_date(start)} until you cancel it")
    days = ("every day" if not s.get("weekdays")
            else ", ".join(_DAYS[i] for i in s["weekdays"][:-1])
            + (" and " if len(s["weekdays"]) > 1 else "") + _DAYS[s["weekdays"][-1]])
    hours = ("all day" if s.get("time_start") is None
             else f"from {_say_time(s['time_start'])} to {_say_time(s['time_end'])}")
    tail = f", ending after {_say_date(date.fromisoformat(s['date_end']))}" if s.get("date_end") else ""
    where = ("on every station, whenever one is on" if entry.get("scope") == ALL_STATIONS
             else f"on {entry.get('station_name') or entry['queue_id']}, whenever it is on"
             if entry.get("queue_id")
             else "whenever the station is on")
    return f"{what}: {dates}, {days}, {hours}, {where}{tail}."


#: "Cancel that" is the calendar's only while the one-shot a door just
#: committed is still that conversation's focus (N6 section 3) -- for as long
#: as the mix program's own focus lasts (mix_program.FOCUS_TTL).
FOCUS_TTL = timedelta(minutes=30)


class Focus:
    """The one-shot each door (a caller source) last committed, in memory:
    what "cancel that" may mean for the calendar. A restart forgets it, and
    "cancel the scheduled song" still names it."""

    def __init__(self):
        self._items: dict[str, tuple[str, datetime]] = {}
        self._lock = threading.Lock()

    def set(self, key: str | None, entry_id: str, now: datetime) -> None:
        with self._lock:
            self._items[key or "default"] = (entry_id, now)

    def get(self, key: str | None, now: datetime | None) -> tuple[str, datetime] | None:
        with self._lock:
            item = self._items.get(key or "default")
        if item is None or now is None or now - item[1] > FOCUS_TTL:
            return None
        return item

    def drop(self, key: str | None) -> None:
        with self._lock:
            self._items.pop(key or "default", None)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


FOCUS = Focus()


class Proposals:
    """The mandatory confirmation (OD-A6-03): a proposed policy lives here,
    in memory, for PROPOSAL_TTL, keyed by who asked (a user id or
    "default"). Nothing touches the store until take() hands it back after
    a "yes"; "no", a new proposal or the TTL drops it."""

    def __init__(self):
        self._items: dict[str, tuple[dict[str, Any], datetime]] = {}
        self._lock = threading.Lock()

    def propose(self, key: str | None, entry: dict[str, Any], now: datetime) -> str:
        with self._lock:
            self._items[key or "default"] = (entry, now + PROPOSAL_TTL)
        return f"Here's what I'd set up: {read_back(entry)} Nothing is scheduled yet. Shall I set that up?"

    def take(self, key: str | None, now: datetime) -> dict[str, Any] | None:
        with self._lock:
            item = self._items.pop(key or "default", None)
        if item is None or now >= item[1]:
            return None
        return item[0]

    def drop(self, key: str | None) -> bool:
        with self._lock:
            return self._items.pop(key or "default", None) is not None


# --- slice 3A: suspensions, resume and who may do what (PURE; not wired) ----------
#
# OD-A6-01 / reconciliation section 6. A suspension rests standing POLICIES only:
# a scheduled one-shot is immune (PC-ACC-43). A listener may rest the
# programming for the current window or tonight -- capped at min(the window's
# end or 04:00, now + 12 h) -- and resume it; a multi-day rest (up to 7 days),
# and creating, editing or cancelling a policy, need a Home Assistant admin.

REST_UNTIL_HOUR = 4
LISTENER_REST_MAX = timedelta(hours=12)
ADMIN_SUSPEND_MAX = timedelta(days=7)
ALL = "*"
#: a policy's recorded scope when an administrator said "all stations" (Owner Q3, 11-30): the only global policy
ALL_STATIONS = "all_stations"

#: action -> who may: "anyone" or "admin"
PERMISSIONS = {
    "view": "anyone", "one_shot_create": "anyone", "one_shot_cancel": "anyone",
    "rest_tonight": "anyone", "resume": "anyone",
    "suspend_multi_day": "admin",
    "policy_create": "admin", "policy_edit": "admin", "policy_cancel": "admin",
}


def authorize(action: str, *, caller_is_admin: bool) -> str | None:
    """None when allowed, else the refusal code. An unknown action, or an
    unattributed caller (Assist with no user: caller_is_admin False), is
    held to the listener's rights -- never more."""
    need = PERMISSIONS.get(action, "admin")
    if need == "anyone" or caller_is_admin:
        return None
    return "admin_required"


def _next_rest_end(local: datetime) -> datetime:
    """The next 04:00 station time after `local`."""
    day = local.date() if local.hour < REST_UNTIL_HOUR else local.date() + timedelta(days=1)
    return CD.resolve_local(day, f"{REST_UNTIL_HOUR:02d}:00", local.tzinfo)


def tonight_end(doc: dict[str, Any], target: str, now: datetime, tz: str) -> datetime:
    """Where a listener's rest ends: the targeted policy's (or, for "*",
    the latest-ending active policy's) current window if that ends before
    04:00, else 04:00 -- and never more than 12 hours away."""
    local = now.astimezone(ZoneInfo(tz))
    rest = _next_rest_end(local).astimezone(timezone.utc)
    ends = [_continuous_end(e, w, rest) for e, w in active_policies(doc, now)
            if target in (ALL, e["id"])]
    end = min(max(ends), rest) if ends else rest
    return min(end, now + LISTENER_REST_MAX)


def _continuous_end(entry: dict[str, Any], window: tuple[datetime, datetime],
                    horizon: datetime) -> datetime:
    """Where the music this policy is shaping really stops: an all-day
    policy's window ends at midnight only on paper -- the next day's starts
    that same instant -- so back-to-back occurrences are one window (up to
    `horizon`). A rest at 21:30 therefore runs to 04:00, not to midnight."""
    end = window[1]
    for _ in range(3):
        if end >= horizon:
            break
        nxt = occurrence_window(entry, end.astimezone(ZoneInfo(entry["tz"])).date())
        if not nxt or nxt[0] != end:
            break
        end = nxt[1]
    return end


def new_suspension(doc: dict[str, Any], *, target: str, now: datetime, tz: str,
                   caller_is_admin: bool, created_by: str,
                   until: datetime | None = None) -> dict[str, Any]:
    """A validated suspension (not stored). `until` None is "tonight".
    Raises PolicyInvalid: "no_such_policy", "multi_day_needs_admin" (args[1]
    is the tonight end a listener is offered instead), "too_long", "past"."""
    if target != ALL:
        e = doc.get("entries", {}).get(target)
        if not e or e.get("kind") != "policy" or e.get("status") != "active":
            raise PolicyInvalid("no_such_policy")
    tonight = tonight_end(doc, target, now, tz)
    end = tonight if until is None else until
    if end <= now:
        raise PolicyInvalid("past")
    if end > tonight and authorize("suspend_multi_day", caller_is_admin=caller_is_admin):
        raise PolicyInvalid("multi_day_needs_admin", tonight)
    if end - now > ADMIN_SUSPEND_MAX:
        raise PolicyInvalid("too_long")
    return {"id": "sus_" + secrets.token_hex(4), "kind": "suspension", "tz": tz,
            "created_at": _iso_utc(now), "created_by": created_by,
            "created_by_admin": bool(caller_is_admin), "status": "active", "revision": 1,
            "target": target, "start_utc": _iso_utc(now), "end_utc": _iso_utc(end)}


def suspended_by(doc: dict[str, Any], policy_id: str, now: datetime) -> dict[str, Any] | None:
    """The active suspension resting this policy at `now`, or None."""
    for s in doc.get("entries", {}).values():
        if s.get("kind") != "suspension" or s.get("status") != "active":
            continue
        if s.get("target") not in (ALL, policy_id):
            continue
        if s.get("spare") == SPARE_ALL_STATIONS_KEEP_OUTS:
            p = doc.get("entries", {}).get(policy_id) or {}
            if p.get("scope") == ALL_STATIONS and p.get("mode") == "avoid":
                continue                    # Owner 12-01 Q1: a listener's rest keeps it
        a, b = _parse(s.get("start_utc")), _parse(s.get("end_utc"))
        if a and b and a <= now < b:
            return s
    return None


#: a suspension marked so rests every policy EXCEPT an explicit all-stations
#: keep-out (Owner 12-01, Q1: a listener's "back to normal")
SPARE_ALL_STATIONS_KEEP_OUTS = "all_stations_keep_outs"


def spared_keep_outs(doc: dict[str, Any], sus: dict[str, Any] | None,
                     now: datetime) -> list[dict[str, Any]]:
    """The active all-stations keep-outs a rest leaves in force (empty for
    any rest not marked SPARE_ALL_STATIONS_KEEP_OUTS)."""
    if not sus or sus.get("spare") != SPARE_ALL_STATIONS_KEEP_OUTS:
        return []
    return [e for e, _w in active_policies(doc, now)
            if e.get("scope") == ALL_STATIONS and e.get("mode") == "avoid"]


def spared_note(doc: dict[str, Any], sus: dict[str, Any] | None, now: datetime) -> str:
    """One natural sentence for the reply when a listener's rest left an
    all-stations keep-out in place, else ""."""
    kept = spared_keep_outs(doc, sus, now)
    if not kept:
        return ""
    if len(kept) == 1:
        what = kept[0].get("subject", {}).get("label") or "one artist or kind of music"
        return (f"I've left the station's rule keeping {what} off every station in place; "
                "an administrator can lift that.")
    return ("I've left the station's rules keeping some music off every station in place; "
            "an administrator can lift those.")


def back_to_normal(doc: dict[str, Any], now: datetime, tz: str, *,
                   caller_is_admin: bool, created_by: str,
                   confirm: bool = False) -> dict[str, Any] | None:
    """Bare "back to normal": a rest of EVERY active standing policy until
    tonight's end (any listener may), or None when none is running. The
    temporary mix it also clears is the conversation's own business."""
    if not active_policies(doc, now):
        return None
    sus = new_suspension(doc, target=ALL, now=now, tz=tz, caller_is_admin=caller_is_admin,
                         created_by=created_by)
    # Owner 12-01 (Q1): simple and immediate within the listener's scope; an
    # explicit all-stations keep-out is lifted only with confirmation AND an
    # administrator -- otherwise it stays (spared_note says so naturally).
    if not (caller_is_admin and confirm):
        sus["spare"] = SPARE_ALL_STATIONS_KEEP_OUTS
    return sus


def commit_suspension(store: Store, entry: dict[str, Any]) -> None:
    store.update(lambda d: d["entries"].__setitem__(entry["id"], entry))


def resume(store: Store, now: datetime, *, target: str | None = None,
           suspension_id: str | None = None) -> list[str]:
    """End active suspensions early ("turn Christmas back on", [Resume]):
    the one named, or every one resting `target` (a policy id, or "*" for
    all). Returns the ids resumed. Anyone may (section 6)."""
    def _end(doc):
        done = []
        for s in doc["entries"].values():
            if s.get("kind") != "suspension" or s.get("status") != "active":
                continue
            if suspension_id is not None and s["id"] != suspension_id:
                continue
            if target is not None and target != ALL and s.get("target") not in (ALL, target):
                continue
            s["status"], s["end_utc"], s["revision"] = "cancelled", _iso_utc(now), s["revision"] + 1
            done.append(s["id"])
        return done
    return store.update(_end)


def project_unsuspended(doc: dict[str, Any], now: datetime, *, theirs: Any = ()
                        ) -> tuple[list[Any], list[dict[str, Any]]]:
    """project_policies with every suspended policy left out (reason
    "suspended", with the suspension's id)."""
    resting = {e["id"]: s for e, _w in active_policies(doc, now)
               if (s := suspended_by(doc, e["id"], now))}
    if not resting:
        return project_policies(doc, now, theirs=theirs)
    awake = {**doc, "entries": {k: v for k, v in doc.get("entries", {}).items()
                                 if k not in resting}}
    prefs, skipped = project_policies(awake, now, theirs=theirs)
    return prefs, [{"id": pid, "reason": "suspended", "suspension": s["id"]}
                   for pid, s in resting.items()] + skipped


# --- E3: the standing overlay and its cadence memory (N6 sections 1, 2, 4, 5) -----------
#
# A standing policy lives ONLY in this store. It is never written to the
# listener's program (mix_directives.json), and the conversation never sees
# it. At each music boundary the calendar computes the OVERLAY for that queue
# and that instant: the active policies, most specific first, less the
# suspended ones, those whose subject the listener's own mix already holds,
# all of them while the listener has an "only X" mix, and those that do not
# fit the capacity the listener's mix leaves. The ONE executor
# (mix_executor.tick) runs it for that tick and it is then discarded;
# mix_api.boundary_tick wires the two, and mix_executor never imports this
# module. The songs an overlay preference puts in are remembered HERE, per
# occurrence ("<policy id>@<station-local start date>"), so its cadence and
# its pick order (mix_program.pick_seed: id, created_at = the occurrence's
# start, count) hold steady across a restart and start afresh each day.

#: an overlay preference is "cal-<policy id>" (a projected one-shot REQUEST
#: is "cal-<one-shot id>" too; they never meet: one is a Pref, one a Request)
OVERLAY_PREFIX = "cal-"
#: N6 section 1.4: the one state each active occurrence reports
STANDING_STATES = ("projected", "shadowed_by", "suppressed_by_only", "capacity_deferred",
                   "suspended", "pool_exhausted", "station_off")
_HELD_STATE = {"shadowed": "shadowed_by", "only_mix": "suppressed_by_only",
               "capacity_deferred": "capacity_deferred", "suspended": "suspended"}
#: what the executor may record for an overlay preference (record_standing_insert)
INSERT_EVENTS = ("inserted", "confirmed", "failed")


def policy_of(pref_id: Any) -> str | None:
    """The policy id an overlay preference id names, or None."""
    s = str(pref_id or "")
    if not s.startswith(OVERLAY_PREFIX):
        return None
    return s[len(OVERLAY_PREFIX):] or None


def _occurrence_record(doc: dict[str, Any], entry: dict[str, Any],
                       window: tuple[datetime, datetime]) -> dict[str, Any]:
    rec = (doc.get("ledger") or {}).get(occurrence_key(entry, window[0]))
    return rec if isinstance(rec, dict) else {}


def _with_memory(pref: Any, record: dict[str, Any]) -> Any:
    """The overlay preference as its occurrence has run so far: the songs it
    put in and its count, from the occurrence's ledger record (never from
    the listener's program)."""
    import mix_directive as MD
    ins = tuple(dict(i) for i in (record.get("inserted") or []) if isinstance(i, dict))
    ins = ins[-MD.REPEAT_WINDOW:]
    count = record.get("count")
    if isinstance(count, bool) or not isinstance(count, int) or count < len(ins):
        count = len(ins)
    return replace(pref, inserted=ins, count=count)


def in_station_scope(doc: dict[str, Any], queue_id: str,
                     station: tuple[str, Any] | None = None) -> dict[str, Any]:
    """Owner Q3 (11-30): Q6b for standing policies -- the schedule as ONE
    station's boundary sees it, by each policy's RECORDED scope:
      * bound (`queue_id`, the speaker an administrator named): on that
        station only, ambiguous or not;
      * `scope` ALL_STATIONS (an administrator said "all stations"): the only
        global policy. While the station target is ambiguous (`station`
        ("ambiguous", [queue ids]): more than one station playing) or unknown
        (("unknown", None): Music Assistant's player list cannot be read;
        Owner 12-01, review N-b) its keep-outs stay in force on every station
        (fail closed, and they keep their claim on Holiday Surprises, Owner
        Q4). Its ADDS apply only where the reading verifies THIS queue is the
        one station (("single", queue_id); Owner 12-01 Q2): idle, several
        stations, unknown or no reading put nothing in (never guessed, never
        a partial scope, nothing started to apply them);
      * neither (scope unrecorded: a row from before scopes were recorded):
        NEVER global and never assumed -- it applies only where `station` is
        ("single", this queue_id), i.e. the strict reading
        (mix_api.station_for_policy) says THIS queue is the one station; with
        no reading, an unknown one, another station or several, nowhere
        (E6 review m-3). standing_status flags it for re-save.
    One-shots and suspensions are untouched (calendar_project scopes
    one-shots). Pure: a shallow copy."""
    # Owner 12-01 (Q2): an all-stations ADD applies only where the strict
    # reading verifies THIS queue is the one station playing ("single",
    # queue_id). Verified idle: it stays saved and applies when eligible
    # playback begins (nothing is started to apply it); several stations,
    # an unreadable inventory, or no reading at all: held (fail closed).
    add_ok = bool(station) and station[0] == "single" and station[1] == queue_id
    entries = {}
    for k, e in doc.get("entries", {}).items():
        if e.get("kind") == "policy":
            bound = e.get("queue_id")
            if bound:
                if bound != queue_id:
                    continue
            elif e.get("scope") == ALL_STATIONS:
                if not add_ok and e.get("mode") != "avoid":
                    continue
            elif not (station and station[0] == "single" and station[1] == queue_id):
                continue
        entries[k] = e
    return {**doc, "entries": entries}


def standing_overlay(doc: dict[str, Any], now: datetime, program: Any = None
                     ) -> tuple[list[Any], list[dict[str, Any]]]:
    """(prefs, held): the overlay ONE executor tick runs at `now`, and every
    active policy left out of it with its reason ("suspended", "shadowed",
    "only_mix", "capacity_deferred"). `program` is the listener's own
    mix_program.Program on this queue, read only, for shadowing, "only X"
    and capacity; None is an empty one. Each pref carries its occurrence's
    cadence memory. Pure: writes nothing."""
    theirs = list(program.prefs) if program is not None else []
    prefs, held = project_unsuspended(doc, now, theirs=theirs)
    out = []
    for p in prefs:
        entry = doc["entries"][policy_of(p.id)]
        out.append(_with_memory(p, _occurrence_record(doc, entry, occurrence(entry, now))))
    return out, held


def record_standing_insert(store: Store, pref_id: str, event: str, *, uri: str,
                           now: datetime, queue_item_id: str | None = None) -> bool:
    """The calendar's sink for the executor (N6 section 2, standing_record_fn):
    a song the ONE executor put in for an overlay preference, recorded on the
    occurrence active at `now` -- "inserted" (durably, BEFORE the one write),
    "confirmed" (MA showed it next: its queue_item_id), "failed" (the write
    raised: taken back). The same arithmetic as a listener preference's own
    record (mix_program.record_insert / confirm_insert / unrecord_insert).
    False, recording nothing, when the policy has no active occurrence now.
    Raises StoreUnavailable (never writes over an untrustworthy file)."""
    import mix_program as MP
    pid = policy_of(pref_id)
    if event not in INSERT_EVENTS or not pid or not uri:
        return False

    def _rec(doc):
        entry = doc["entries"].get(pid)
        if not isinstance(entry, dict) or entry.get("kind") != "policy":
            return False
        w = occurrence(entry, now)
        if not w:
            return False
        rec = dict(_occurrence_record(doc, entry, w))
        p = _with_memory(policy_pref(entry, w), rec)
        if event == "inserted":
            p = MP.record_insert(p, uri=uri, queue_item_id=queue_item_id, now=now)
            rec.pop("exhausted_at", None)
        elif event == "confirmed":
            if not queue_item_id:
                return False
            p = MP.confirm_insert(p, uri=uri, queue_item_id=queue_item_id)
        else:
            p = MP.unrecord_insert(p, uri=uri)
        rec.update(kind="occurrence", policy_id=pid, start=_iso_utc(w[0]), end=_iso_utc(w[1]),
                   inserted=[dict(i) for i in p.inserted], count=p.count)
        doc["ledger"][occurrence_key(entry, w[0])] = rec
        prune_occurrences(doc, now)
        return True
    return bool(store.update(_rec))


def record_standing_outcome(store: Store, pref_id: str, reason: str, now: datetime) -> bool:
    """A boundary that put nothing in for an overlay preference because its
    pool had nothing fresh ("pool_exhausted") is remembered on the
    occurrence, for its reported state; the next song it puts in clears it.
    Any other reason is the boundary's, not the policy's: nothing recorded."""
    pid = policy_of(pref_id)
    if reason != "pool_exhausted" or not pid:
        return False

    def _rec(doc):
        entry = doc["entries"].get(pid)
        w = occurrence(entry, now) if isinstance(entry, dict) else None
        if not w:
            return False
        rec = dict(_occurrence_record(doc, entry, w))
        rec.setdefault("inserted", [])
        rec.setdefault("count", 0)
        rec.update(kind="occurrence", policy_id=pid, start=_iso_utc(w[0]), end=_iso_utc(w[1]),
                   exhausted_at=_iso_utc(now))
        doc["ledger"][occurrence_key(entry, w[0])] = rec
        return True
    return bool(store.update(_rec))


def prune_occurrences(doc: dict[str, Any], now: datetime) -> int:
    """Drop occurrence records (never a one-shot's "@once") whose occurrence
    ended RETAIN_TERMINAL_DAYS ago, or whose policy is gone from the store."""
    gone = 0
    entries = doc.get("entries") or {}
    for key, rec in list((doc.get("ledger") or {}).items()):
        if not isinstance(rec, dict) or rec.get("kind") != "occurrence":
            continue
        end = _parse(rec.get("end"))
        if rec.get("policy_id") not in entries or end is None \
                or now - end > timedelta(days=RETAIN_TERMINAL_DAYS):
            doc["ledger"].pop(key, None)
            gone += 1
    return gone


def standing_status(doc: dict[str, Any], now: datetime, program: Any = None, *,
                    playing: bool | None = None) -> list[dict[str, Any]]:
    """N6 section 1.4: one row per policy with an active occurrence at `now`,
    in the order the overlay ranks them, each with ONE state of
    STANDING_STATES: projected, shadowed_by (the listener's pref id),
    suppressed_by_only, capacity_deferred, suspended (the suspension and its
    end), pool_exhausted, or station_off (`playing` False: the station is
    not playing, so nothing is projected anywhere). Read only."""
    prefs, held = standing_overlay(doc, now, program)
    reasons = {h["id"]: h for h in held}
    rows = []
    for entry, w in active_policies(doc, now):
        pid = entry["id"]
        row: dict[str, Any] = {"id": pid, "occurrence": occurrence_key(entry, w[0]),
                               "until": _iso_utc(w[1])}
        # its recorded scope (Owner Q3); a scope-unrecorded row is flagged for re-save
        if entry.get("queue_id"):
            row.update(scope="station", queue_id=entry["queue_id"])
        elif entry.get("scope") == ALL_STATIONS:
            row["scope"] = ALL_STATIONS
        else:
            row.update(scope="unrecorded", resave=True)
        h = reasons.get(pid)
        if h is not None:
            row["state"] = _HELD_STATE.get(h["reason"], h["reason"])
            if h.get("shadowed_by"):
                row["shadowed_by"] = h["shadowed_by"]
            if h.get("suspension"):
                sus = doc["entries"].get(h["suspension"]) or {}
                row["suspension"], row["resting_until"] = h["suspension"], sus.get("end_utc")
        else:
            rec = _occurrence_record(doc, entry, w)
            row["count"] = next((p.count for p in prefs if policy_of(p.id) == pid), 0)
            row["state"] = ("station_off" if playing is False
                            else "pool_exhausted" if rec.get("exhausted_at") else "projected")
        rows.append(row)
    return rows


def claims_boundary(doc: dict[str, Any], now: datetime, program: Any = None) -> bool:
    """HS-8 (N6 section 2): does the calendar own the music at `now`? True
    while any standing policy projects (one that adds or one that keeps
    something out), or a scheduled one-shot is due, being placed or lined
    up. Holiday Surprises yield to it exactly as they yield to the
    listener's own program."""
    prefs, _held = standing_overlay(doc, now, program)
    if prefs:
        return True
    for e in upcoming(doc, now):
        lo, hi = window(e)
        if e["_state"] in (PLACING, PLACED) or lo <= now <= hi:
            return True
    return False
