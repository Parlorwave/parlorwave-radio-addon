"""A queue's music PROGRAM: what the listener has asked the station to do
with the music, kept as state that can be read, changed, expired and
cancelled.

Conversational Music Programming V2 generalises the Christmas mix
(mix_directive) from one theme directive per queue to a small program:

    preferences  at most MAX_ADDS things to work INTO the music
                   every N   exact cadence: "Pearl Jam every third song"
                   every 1   as much as safely possible ("only Christmas");
                             NEVER promised as exclusive: the listener's own
                             songs stay in the queue and still play whenever
                             a boundary is not safe to touch
                   share     qualitative, naturally varied: "more Pearl Jam"
               and at most MAX_AVOIDS things to keep OUT of what the station
               adds ("less country" about music the station is not adding)
    requests     at most MAX_REQUESTS one-shot songs waiting for a safe slot
                 ("play Jeremy by Pearl Jam next" while the news owns it)
    focus        what the conversation is about, for "make it every third
                 song" with no subject
    clarify      the one question the DJ is waiting to have answered

This module is PURE: no I/O, no clock, no Music Assistant. Membership tests
and pools come from mix_subjects through the caller; every `now` is passed
in, and is the station clock.

QUALITATIVE IS NOT A HIDDEN CADENCE. "More Pearl Jam" means about one song
in four (light: about one in six; heavy: about two in five). The gap before
each next song is drawn, deterministically, from a range around that, so it
sounds like a DJ leaning on an artist, not a metronome; the listener is
never told a ratio they did not ask for.

EXACT IS EXACT. "Every third song" is measured from the evidence of what
played (never a counter, so a restart cannot drift it). When a boundary
was not safe and one of OUR inserts came late, the next gap is shortened so
the cadence returns to its phase and its long-run share holds; it is never
shortened into two in a row.

STARVATION. Exact cadences come first at a boundary; among equals, the
most overdue (relative to its own gap) wins; a share that has waited well
past its widest gap is promoted ahead of cadences. With the capacity bound
(MAX_SHARE of the music at most, so one song in four stays the listener's
own) every compatible preference gets its slots.

REQUESTS BELONG TO A SPEAKER AND A SESSION. A request is stored on the
program of the queue it was asked on and carries the listening session it
was asked in. It is delivered only there: a request from an ended session
is dropped, never played into the next one; one not in the queue within
REQUEST_TTL is dropped; one already in Music Assistant's queue is not
pulled back out when it expires, it is only no longer tracked. Only the
listener taking it back removes it (mix_api._remove_request: its own queue
entry, while Music Assistant has not loaded it).
"""

from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable

import mix_directive as MD

VERSION = 2

EVERY, SHARE, AVOID = "every", "share", "avoid"
LIGHT, NORMAL, HEAVY = "light", "normal", "heavy"
LEVELS = (LIGHT, NORMAL, HEAVY)

MAX_ADDS = 3
MAX_AVOIDS = 4
MAX_REQUESTS = 3
#: The most of the music the station's own additions may take: at least one
#: song in four stays the listener's own.
MAX_SHARE = 0.75
#: A preference needs at least this many songs (Christmas keeps
#: mix_directive's own POOL_MIN_CADENCE / POOL_MIN_ONLY thresholds).
MIN_POOL = 3
#: Below this the DJ says the songs will run out after a while.
SMALL_POOL = 10

#: Others between two songs of a share, drawn per song from the range.
GAPS = {LIGHT: (3, 7), NORMAL: (2, 4), HEAVY: (1, 2)}
#: The nominal share of each level (what the capacity bound counts).
SHARES = {LIGHT: 1 / 6, NORMAL: 1 / 4, HEAVY: 2 / 5}

DEFAULT_TTL = MD.DEFAULT_TTL
MAX_TTL = MD.MAX_TTL


def rest_of_end(word: str, now: datetime, zone: Any = None) -> datetime:
    """When "for the rest of the <word>" ends, said at `now` (Owner 12-07:
    the rest of the day ends at the next LOCAL midnight, never after a fixed
    12 hours). `zone` is the station's named zone when known, so a
    daylight-saving night still ends at midnight; else `now`'s own offset.
      day / evening / night  the next midnight (said between midnight and
                             5 AM, "the rest of the night" ends at 5 AM)
      afternoon              5 PM, or midnight when said after 5 PM
    """
    local = now.astimezone(zone) if zone is not None else now
    tz = local.tzinfo
    today = local.date()

    def at(d, h):
        naive = datetime(d.year, d.month, d.day, h)
        if zone is not None:
            return naive.replace(tzinfo=zone)
        return naive.replace(tzinfo=tz)
    midnight = at(today + timedelta(days=1), 0)
    if word == "night" and local.hour < 5:
        return at(today, 5)
    if word == "afternoon" and local.hour < 17:
        return at(today, 17)
    return midnight
SESSION_IDLE_END = MD.SESSION_IDLE_END
#: A one-shot request not yet in the queue this long after it was asked is
#: stale ("play Jeremy next" is about now, not about this evening).
REQUEST_TTL = timedelta(minutes=30)
#: A request MA has but has not yet played is tracked this long at most.
REQUEST_TRACK_TTL = timedelta(minutes=90)
REQUEST_MAX_ATTEMPTS = 3
FOCUS_TTL = timedelta(minutes=30)
CLARIFY_TTL = timedelta(minutes=5)

WAITING, INSERTING, INSERTED = "waiting", "inserting", "inserted"
#: Who a one-shot request came from (Alpha 6, OD-A6-05): a person asking
#: now, the household's Programming Calendar, or the DJ's own editorial pick
#: (Holiday Surprises). Typed from the start so request-aware hosting never
#: attributes a scheduled or editorial song to a listener's request.
LISTENER_REQUEST, SCHEDULED_REQUEST, DJ_EDITORIAL_SURPRISE = (
    "listener_request", "scheduled_request", "dj_editorial_surprise")
ORIGINS = (LISTENER_REQUEST, SCHEDULED_REQUEST, DJ_EDITORIAL_SURPRISE)
REQ_SONG, REQ_ARTIST, REQ_CATEGORY = "song", "artist", "category"


def _ack(raw: Any) -> dict[str, Any] | None:
    import request_hosting
    return request_hosting.clean_ack(raw)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _at(s: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(s) if s else None
    except (TypeError, ValueError):
        return None


def clock(iso: str) -> str:
    t = datetime.fromisoformat(iso)
    if (t.hour, t.minute) == (0, 0):
        return "midnight"                 # "for the rest of the day" ends there
    return f"{t.hour % 12 or 12}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'}"


# --- preferences ---------------------------------------------------------------

@dataclass(frozen=True)
class Pref:
    id: str
    subject: dict[str, Any]            # mix_subjects subject (kind, key, label, ...)
    mode: str                          # EVERY | SHARE | AVOID
    created_at: str
    expires_at: str
    every: int | None = None           # EVERY: 1..10 (1 = every open slot)
    level: str | None = None           # SHARE: light | normal | heavy
    origin_text: str = ""
    #: songs this preference put in the queue, newest last: {uri,
    #: queue_item_id, at}. Evidence for cadence and repeats, never a schedule.
    inserted: tuple[dict[str, Any], ...] = ()
    #: how many songs it has put in ever (the window above stops at
    #: REPEAT_WINDOW; a share's variation must not stop with it)
    count: int = 0
    #: the on-air acknowledgment of this request (request_hosting):
    #: {"state": "due"} from the moment it was accepted, {"state": "aired",
    #: ...} once a break that said it completed; None for a preference that
    #: is not a new request (a legacy entry, an avoid)
    ack: dict[str, Any] | None = None

    @property
    def key(self) -> str:
        return str(self.subject.get("key"))

    @property
    def adds(self) -> bool:
        return self.mode in (EVERY, SHARE)

    @property
    def only(self) -> bool:
        return self.mode == EVERY and self.every == 1

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "subject": dict(self.subject), "mode": self.mode,
                "every": self.every, "level": self.level,
                "created_at": self.created_at, "expires_at": self.expires_at,
                "origin_text": self.origin_text[:200],
                "inserted": [dict(i) for i in self.inserted][-MD.REPEAT_WINDOW:],
                "count": self.count, **({"ack": dict(self.ack)} if self.ack else {})}

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "Pref":
        if not isinstance(d, dict) or not isinstance(d.get("subject"), dict):
            raise ValueError("preference must be an object with a subject")
        subj = d["subject"]
        if not subj.get("kind") or not subj.get("key"):
            raise ValueError("subject without kind/key")
        if subj.get("kind") == "theme" and subj.get("theme") not in MD.THEMES:
            raise ValueError("unknown theme")
        mode = d.get("mode")
        every, level = d.get("every"), d.get("level")
        if mode == EVERY:
            if isinstance(every, bool) or not isinstance(every, int) \
                    or not MD.EVERY_MIN <= every <= MD.EVERY_MAX:
                raise ValueError("every out of range")
        elif mode == SHARE:
            if level not in LEVELS:
                raise ValueError("unknown level")
        elif mode != AVOID:
            raise ValueError("unknown mode")
        for k in ("id", "created_at", "expires_at"):
            if not isinstance(d.get(k), str) or not d[k]:
                raise ValueError(f"{k} missing")
        for k in ("created_at", "expires_at"):
            if datetime.fromisoformat(d[k]).tzinfo is None:
                raise ValueError(f"{k} must be timezone-aware")
        ins = d.get("inserted") or []
        if not isinstance(ins, list) or not all(isinstance(i, dict) for i in ins):
            raise ValueError("inserted must be a list of objects")
        count = d.get("count")
        if isinstance(count, bool) or not isinstance(count, int) or count < len(ins):
            count = len(ins)
        return Pref(id=d["id"], subject=dict(subj), mode=mode,
                    every=every if mode == EVERY else None,
                    level=level if mode == SHARE else None,
                    created_at=d["created_at"], expires_at=d["expires_at"],
                    origin_text=str(d.get("origin_text") or "")[:200],
                    inserted=tuple(dict(i) for i in ins[-MD.REPEAT_WINDOW:]), count=count,
                    ack=_ack(d.get("ack")) if mode != AVOID else None)


def share_of(p: Pref) -> float:
    """The part of the music a preference claims, for the capacity bound."""
    if p.mode == EVERY:
        return 1.0 / p.every
    if p.mode == SHARE:
        return SHARES[p.level]
    return 0.0


def record_insert(p: Pref, *, uri: str, queue_item_id: str | None,
                  now: datetime) -> Pref:
    entry = {"uri": uri, "queue_item_id": queue_item_id, "at": _iso(now)}
    return replace(p, inserted=(p.inserted + (entry,))[-MD.REPEAT_WINDOW:], count=p.count + 1)


def confirm_insert(p: Pref, *, uri: str, queue_item_id: str) -> Pref:
    """The newest unconfirmed record of `uri`, given the id MA showed."""
    ins = list(p.inserted)
    for i in range(len(ins) - 1, -1, -1):
        if ins[i].get("uri") == uri and not ins[i].get("queue_item_id"):
            ins[i] = dict(ins[i], queue_item_id=queue_item_id)
            break
    return replace(p, inserted=tuple(ins))


def unrecord_insert(p: Pref, *, uri: str) -> Pref:
    """The newest unconfirmed record of `uri` taken back (the write failed)."""
    ins = list(p.inserted)
    for i in range(len(ins) - 1, -1, -1):
        if ins[i].get("uri") == uri and not ins[i].get("queue_item_id"):
            del ins[i]
            return replace(p, inserted=tuple(ins), count=max(0, p.count - 1))
    return p


# --- one-shot requests ---------------------------------------------------------

@dataclass(frozen=True)
class Request:
    id: str
    kind: str                          # REQ_SONG | REQ_ARTIST | REQ_CATEGORY
    uri: str
    title: str
    artist: str
    created_at: str
    expires_at: str
    session_id: str | None
    subject: dict[str, Any] | None = None   # ARTIST/CATEGORY: re-pick from it
    state: str = WAITING
    queue_item_id: str | None = None
    attempt_at: str | None = None
    attempts: int = 0
    #: queue_item_ids this song already had in the queue's history when it
    #: was asked for: a play with any OTHER id is the request playing
    prior_qids: tuple[str, ...] = ()
    why_waiting: str | None = None
    origin_text: str = ""
    #: the on-air acknowledgment (request_hosting), as on Pref
    ack: dict[str, Any] | None = None
    #: ORIGINS; written only when not a listener's (old files round-trip)
    origin_kind: str = LISTENER_REQUEST

    def to_dict(self) -> dict[str, Any]:
        return {**({"ack": dict(self.ack)} if self.ack else {}),
                **({"origin_kind": self.origin_kind}
                   if self.origin_kind != LISTENER_REQUEST else {}),
                "id": self.id, "kind": self.kind, "uri": self.uri,
                "title": self.title, "artist": self.artist,
                "created_at": self.created_at, "expires_at": self.expires_at,
                "session_id": self.session_id, "subject": self.subject,
                "state": self.state, "queue_item_id": self.queue_item_id,
                "attempt_at": self.attempt_at, "attempts": self.attempts,
                "prior_qids": list(self.prior_qids)[-20:],
                "why_waiting": self.why_waiting,
                "origin_text": self.origin_text[:200]}

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "Request":
        if not isinstance(d, dict):
            raise ValueError("request must be an object")
        if d.get("kind") not in (REQ_SONG, REQ_ARTIST, REQ_CATEGORY):
            raise ValueError("unknown request kind")
        if d.get("state") not in (WAITING, INSERTING, INSERTED):
            raise ValueError("unknown request state")
        for k in ("id", "uri", "created_at", "expires_at"):
            if not isinstance(d.get(k), str) or not d[k]:
                raise ValueError(f"{k} missing")
        for k in ("created_at", "expires_at"):
            if datetime.fromisoformat(d[k]).tzinfo is None:
                raise ValueError(f"{k} must be timezone-aware")
        attempts = d.get("attempts") or 0
        if isinstance(attempts, bool) or not isinstance(attempts, int):
            raise ValueError("attempts must be an int")
        subj = d.get("subject")
        return Request(id=d["id"], kind=d["kind"], uri=d["uri"],
                       title=str(d.get("title") or ""), artist=str(d.get("artist") or ""),
                       created_at=d["created_at"], expires_at=d["expires_at"],
                       session_id=d.get("session_id"),
                       subject=dict(subj) if isinstance(subj, dict) else None,
                       state=d["state"], queue_item_id=d.get("queue_item_id"),
                       attempt_at=d.get("attempt_at"), attempts=attempts,
                       prior_qids=tuple(str(q) for q in (d.get("prior_qids") or []) if q),
                       why_waiting=d.get("why_waiting"),
                       origin_text=str(d.get("origin_text") or "")[:200],
                       ack=_ack(d.get("ack")),
                       origin_kind=(d.get("origin_kind") if d.get("origin_kind") in ORIGINS
                                    else LISTENER_REQUEST))


# --- the program -----------------------------------------------------------------

@dataclass(frozen=True)
class Program:
    queue_id: str
    session_id: str | None = None
    prefs: tuple[Pref, ...] = ()
    requests: tuple[Request, ...] = ()
    focus: dict[str, Any] | None = None       # {"ref": id, "at": iso}
    clarify: dict[str, Any] | None = None     # see mix_conversation
    seq: int = 0

    # -- reading ------------------------------------------------------------
    @property
    def adds(self) -> list[Pref]:
        return [p for p in self.prefs if p.adds]

    @property
    def avoids(self) -> list[Pref]:
        return [p for p in self.prefs if p.mode == AVOID]

    @property
    def empty(self) -> bool:
        return not self.prefs and not self.requests and not self.clarify

    def pref(self, pid: str | None) -> Pref | None:
        return next((p for p in self.prefs if p.id == pid), None)

    def request(self, rid: str | None) -> Request | None:
        return next((r for r in self.requests if r.id == rid), None)

    def by_key(self, key: str, *, adds: bool | None = None) -> Pref | None:
        for p in self.prefs:
            if p.key == key and (adds is None or p.adds == adds):
                return p
        return None

    # -- writing (every method returns a new Program) -----------------------
    def next_id(self, prefix: str) -> tuple["Program", str]:
        n = self.seq + 1
        return replace(self, seq=n), f"{prefix}{n}"

    def put_pref(self, p: Pref) -> "Program":
        rest = tuple(x for x in self.prefs if x.id != p.id and x.key != p.key)
        return replace(self, prefs=rest + (p,))

    def drop_pref(self, pid: str) -> "Program":
        return replace(self, prefs=tuple(p for p in self.prefs if p.id != pid))

    def put_request(self, r: Request) -> "Program":
        rest = tuple(x for x in self.requests if x.id != r.id)
        return replace(self, requests=rest + (r,))

    def drop_request(self, rid: str) -> "Program":
        return replace(self, requests=tuple(r for r in self.requests if r.id != rid))

    def with_focus(self, ref: str | None, now: datetime) -> "Program":
        return replace(self, focus={"ref": ref, "at": _iso(now)} if ref else None)

    def with_clarify(self, c: dict[str, Any] | None) -> "Program":
        return replace(self, clarify=c)

    # -- the store's shape --------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return {"v": VERSION, "queue_id": self.queue_id, "session_id": self.session_id,
                "prefs": [p.to_dict() for p in self.prefs],
                "requests": [r.to_dict() for r in self.requests],
                "focus": self.focus, "clarify": self.clarify, "seq": self.seq}

    @staticmethod
    def from_dict(d: Any, *, log: Callable[[str], None] | None = None) -> "Program":
        """A stored program. A V1 entry (one mix_directive.Directive) is
        migrated: the Christmas mix that was running keeps running. A
        malformed preference or request is dropped on its own (and said in
        the log), never read as a different one; a malformed program is
        ValueError."""
        if not isinstance(d, dict):
            raise ValueError("program must be an object")
        if d.get("v") is None and "theme" in d:
            return _migrate_v1(d)
        if d.get("v") != VERSION or not isinstance(d.get("queue_id"), str):
            raise ValueError("not a version 2 program")
        prefs: list[Pref] = []
        for raw in d.get("prefs") or []:
            try:
                prefs.append(Pref.from_dict(raw))
            except (ValueError, TypeError) as exc:
                if log:
                    log(f"preference dropped: {exc}")
        reqs: list[Request] = []
        for raw in d.get("requests") or []:
            try:
                reqs.append(Request.from_dict(raw))
            except (ValueError, TypeError) as exc:
                if log:
                    log(f"request dropped: {exc}")
        seq = d.get("seq") if isinstance(d.get("seq"), int) else 0
        focus = d.get("focus") if isinstance(d.get("focus"), dict) else None
        clar = d.get("clarify") if isinstance(d.get("clarify"), dict) else None
        # MAX_REQUESTS bounds the LISTENER's own requests; a scheduled or
        # editorial one (another owner, ORIGINS) is never counted against
        # them, so it is never the one cut off on read (bounded on its own)
        mine = [r for r in reqs if r.origin_kind == LISTENER_REQUEST][:MAX_REQUESTS]
        other = [r for r in reqs if r.origin_kind != LISTENER_REQUEST][:MAX_REQUESTS]
        reqs = [r for r in reqs if any(r is x for x in mine + other)]
        return Program(queue_id=d["queue_id"], session_id=d.get("session_id"),
                       prefs=tuple(prefs[:MAX_ADDS + MAX_AVOIDS]),
                       requests=tuple(reqs),
                       focus=focus, clarify=clar, seq=seq)


def _migrate_v1(raw: dict[str, Any]) -> Program:
    d = MD.Directive.from_dict(raw)          # strict: raises ValueError
    import mix_subjects
    p = Pref(id="p1", subject=mix_subjects.theme_subject(d.theme), mode=EVERY,
             every=d.every, created_at=d.created_at, expires_at=d.expires_at,
             origin_text=d.origin_text, inserted=d.inserted, count=len(d.inserted))
    return Program(queue_id=d.queue_id, session_id=d.session_id, prefs=(p,),
                   focus={"ref": "p1", "at": d.created_at}, seq=1)


# --- lifetime ------------------------------------------------------------------------

def prune(prog: Program, now: datetime, *, session_id: str | None,
          last_music_at: datetime | None) -> tuple[Program, list[tuple[str, str]]]:
    """The program with everything that is over taken off, and what ended
    and why: [(id, reason)]. A listening session that ended (another
    session on this queue, or SESSION_IDLE_END without music) ends every
    preference AND every request: nothing asked in one session is ever
    played into the next."""
    ended: list[tuple[str, str]] = []
    session_over = None
    if prog.session_id and session_id and session_id != prog.session_id:
        session_over = "session_ended"
    elif last_music_at is not None and now - last_music_at >= SESSION_IDLE_END:
        session_over = "session_idle"
    prefs = []
    for p in prog.prefs:
        if now >= datetime.fromisoformat(p.expires_at):
            ended.append((p.id, "expired"))          # mix_directive.expired's order
        elif session_over:
            ended.append((p.id, session_over))
        else:
            prefs.append(p)
    reqs = []
    for r in prog.requests:
        why = None
        if session_over:
            why = session_over
        elif r.session_id and session_id and r.session_id != session_id:
            why = "session_ended"
        elif r.state == WAITING and now >= datetime.fromisoformat(r.expires_at):
            why = "expired"
        elif now >= datetime.fromisoformat(r.created_at) + REQUEST_TRACK_TTL:
            why = "expired"
        elif r.attempts >= REQUEST_MAX_ATTEMPTS and r.state == WAITING:
            why = "insert_failed"
        if why:
            ended.append((r.id, why))
        else:
            reqs.append(r)
    focus = prog.focus
    if focus and (_at(focus.get("at")) is None or now - _at(focus["at"]) > FOCUS_TTL
                  or not any(x.id == focus.get("ref") for x in (*prefs, *reqs))):
        focus = None
    clar = prog.clarify
    if clar and (_at(clar.get("at")) is None or now - _at(clar["at"]) > CLARIFY_TTL):
        clar = None
    out = replace(prog, prefs=tuple(prefs), requests=tuple(reqs), focus=focus, clarify=clar,
                  session_id=(session_id if session_over == "session_ended"
                              or (prog.session_id is None and session_id) else prog.session_id))
    return out, ended


# --- capacity and conflicts ---------------------------------------------------------------

def capacity_problem(adds: Iterable[Pref]) -> str | None:
    """Why this set of add-preferences cannot run together, or None."""
    adds = list(adds)
    if len(adds) > MAX_ADDS:
        return "too_many"
    if any(p.only for p in adds) and len(adds) > 1:
        return "only_is_exclusive"
    if not any(p.only for p in adds) and sum(share_of(p) for p in adds) > MAX_SHARE + 1e-9:
        return "too_much"
    return None


# --- scheduling ----------------------------------------------------------------------------

def _h(*parts: Any) -> int:
    return int(hashlib.sha256(":".join(map(str, parts)).encode()).hexdigest()[:8], 16)


def share_gap(p: Pref) -> int:
    """How many other songs come before this share's next one: drawn from
    the level's range, fixed until its next song goes in (deterministic, so
    every boundary agrees and a restart does not change it)."""
    lo, hi = GAPS[p.level]
    return lo + _h(p.id, p.count) % (hi - lo + 1)


def _ours(p: Pref, track: dict[str, Any] | None) -> bool:
    if not track:
        return False
    qid, uri = track.get("queue_item_id"), track.get("uri")
    for ins in p.inserted:
        iq = ins.get("queue_item_id")
        if qid and iq:
            if iq == qid:
                return True
        elif uri and ins.get("uri") == uri:
            return True
    return False


def is_member(p: Pref, track: dict[str, Any] | None,
              member: Callable[[dict[str, Any] | None], bool]) -> bool:
    """One of the preference's own inserts always counts; any other song
    counts when the library says it is the subject's."""
    return bool(track) and (_ours(p, track) or member(track))


def cadence_need(p: Pref, played: list[dict[str, Any]],
                 member: Callable[[dict[str, Any] | None], bool]) -> int:
    """Others needed before the next song of an exact cadence. every-1,
    except right after one of THIS preference's songs came late (the
    boundary was not safe): then shorter, back onto the cadence's phase,
    never into two in a row."""
    need = p.every - 1
    pos = [i for i, t in enumerate(played) if is_member(p, t, member)]
    if len(pos) >= 2 and _ours(p, played[pos[-1]]) and _ours(p, played[pos[-2]]):
        gap = pos[-1] - pos[-2]
        if gap > p.every:
            need = max(1, need - (gap - p.every))
    return need


def overdue(p: Pref, played: list[dict[str, Any]], upcoming: dict[str, Any] | None,
            member: Callable[[dict[str, Any] | None], bool]) -> tuple[int, int] | None:
    """(slack, need) when the NEXT music slot is this preference's; None
    when not. `played` ends with the current song."""
    if not p.adds:
        return None
    if upcoming is not None and is_member(p, upcoming, member):
        return None                       # already next: never two in a row
    if p.only:
        return (0, 0)
    others = 0
    for t in reversed(played):
        if is_member(p, t, member):
            break
        others += 1
    need = cadence_need(p, played, member) if p.mode == EVERY else share_gap(p)
    return (others - need, need) if others >= need else None


def promoted(p: Pref, played: list[dict[str, Any]]) -> bool:
    """A share that has waited well past its widest gap SINCE ITS OWN LAST
    SONG goes ahead of exact cadences, so no preference starves behind
    another. A share that has not had a song yet is never promoted: its
    "waiting" would be the whole history, and it would cut in front of an
    exact cadence that is due (found on the acceptance transcript)."""
    if p.mode != SHARE or not p.inserted:
        return False
    since = 0
    for t in reversed(played):
        if _ours(p, t):
            return since >= GAPS[p.level][1] + 2
        since += 1
    return False


def choose(prog: Program, played: list[dict[str, Any]], upcoming: dict[str, Any] | None,
           members: dict[str, Callable[[dict[str, Any] | None], bool]]
           ) -> tuple[str, Any] | None:
    """What gets the next music slot, if anything: ("request", Request) or
    ("pref", Pref). A waiting request first (oldest first); then the due
    preferences, exact cadences before shares unless a share is starving,
    most overdue (relative to its own gap) first, older first."""
    waiting = [r for r in prog.requests if r.state == WAITING]
    if waiting:
        return ("request", sorted(waiting, key=lambda r: (r.created_at, r.id))[0])
    due = ranked(prog, played, upcoming, members)
    return ("pref", due[0]) if due else None


def ranked(prog: Program, played: list[dict[str, Any]], upcoming: dict[str, Any] | None,
           members: dict[str, Callable[[dict[str, Any] | None], bool]]) -> list[Pref]:
    """Every preference due for the next slot, best first (see choose). The
    executor goes down the list: a preference that has run out of fresh
    songs never holds the slot from the next one."""
    if upcoming is not None and any(_ours(p, upcoming) for p in prog.adds):
        return []                         # one of ours is already next
    ranked = []
    for p in prog.adds:
        due = overdue(p, played, upcoming, members.get(p.id) or (lambda t: False))
        if due is None:
            continue
        slack, need = due
        cls = 0 if (p.mode == EVERY or promoted(p, played)) else 1
        ranked.append(((cls, -(slack + 1) / (need + 1), p.created_at, p.id), p))
    ranked.sort(key=lambda x: x[0])
    return [p for _k, p in ranked]


def pick_seed(p: Pref) -> int:
    """The seed of a preference's next pick. Deterministic, so a restart
    picks what it would have picked -- and keyed on WHEN the preference was
    made as well as its id: ids restart at p1 whenever an emptied program
    is dropped, so an id alone gave every separately started mix of the
    same pool the same pick order (A51-MR, 11-27)."""
    return _h(p.id, p.created_at, p.count)


def relaxes(p: Pref, entries: list[dict[str, Any]]) -> bool:
    """May this preference repeat its oldest songs when the windows have
    used its pool up (mix_directive.relaxed_pick)? Only when the listener
    was NOT told the songs would run out (mix_conversation's own rules):
      * "all X" from fewer than POOL_MIN_ONLY songs or POOL_MIN_ONLY_ARTISTS
        artists was told "once they've all played, your own music fills
        in" -- never relaxed;
      * otherwise a theme (never warned) or a pool of at least SMALL_POOL
        (_small_note warns below it)."""
    if p.only:
        artists = {str(e.get("artist") or "").lower() for e in entries}
        if len(entries) < MD.POOL_MIN_ONLY or len(artists) < MD.POOL_MIN_ONLY_ARTISTS:
            return False
    return p.subject.get("kind") == "theme" or len(entries) >= SMALL_POOL


def pick(entries: list[dict[str, Any]], p: Pref, *, recent_uris: Iterable[str] = (),
         avoid_artists: Iterable[str] = (), exclude: Iterable[str] = (),
         last_heard: dict[str, str] | None = None,
         allow_relax: bool = True) -> dict[str, Any] | None:
    """One song for a preference: mix_directive.pick's rules (no repeat
    inside the window, nothing recently played, another artist than the
    ones just heard when there is one, and with `last_heard` the songs
    heard least recently first), deterministic per preference. A pool the
    listener was not warned is small repeats its oldest rather than giving
    the slot up (relaxes) -- unless `allow_relax` is False (the executor's
    strict pass: another due preference with fresh songs goes first)."""
    banned = {u for u in exclude if u}
    relax = allow_relax and relaxes(p, entries)
    entries = [e for e in entries if e.get("uri") not in banned]
    return MD.pick(entries, p, recent_uris=recent_uris, avoid_artists=avoid_artists,
                   seed=pick_seed(p), last_heard=last_heard, relax=relax)


def pick_any(entries: list[dict[str, Any]], *, recent_uris: Iterable[str] = (),
             avoid_artists: Iterable[str] = (), salt: str = "",
             last_heard: dict[str, str] | None = None,
             exclude: Iterable[str] = ()) -> dict[str, Any] | None:
    """One song for a one-shot "any X song": nothing recently played,
    another artist when there is one, with `last_heard` the songs heard
    least recently first (mix_directive.rotation_choice), deterministic for
    a salt. `exclude`: songs never to pick (the listener disliked them)."""
    banned = {u for u in recent_uris if u}
    gone = {u for u in exclude if u}
    fresh = [e for e in entries if e.get("uri") not in banned and e.get("uri") not in gone] or []
    if not fresh:
        return None
    avoid = {str(a or "").lower() for a in avoid_artists if a}
    pref = [e for e in fresh if str(e.get("artist") or "").lower() not in avoid]
    choices = sorted(pref or fresh, key=lambda e: str(e.get("uri")))
    n = _h("any", salt, len(choices))
    if MD.heard_any(choices, last_heard):
        return MD.rotation_choice(choices, random.Random(n), last_heard)
    return choices[n % len(choices)]


# --- how a preference is said ---------------------------------------------------------------

def nth(every: int) -> str:
    return MD._SAY_EVERY[every]


def describe(p: Pref) -> str:
    """'Pearl Jam every third song', 'a Christmas song every third song'
    (the Christmas mix's own words), 'more Pearl Jam', 'a little Beatles',
    'Christmas in every open slot', 'no country'."""
    name = str(p.subject.get("label") or "that")
    theme = p.subject.get("kind") == "theme"
    if p.mode == EVERY:
        if p.only:
            return f"{name} in every open slot"
        if theme:
            return f"a {name} song {nth(p.every)}"
        return f"{name} {nth(p.every)}"
    if p.mode == SHARE:
        amount = name[4:] if name.startswith("the ") and p.subject.get("kind") == "artist" \
            else name
        return {LIGHT: f"a little {amount}", NORMAL: f"more {amount}",
                HEAVY: f"lots of {amount}"}[p.level]
    return f"no {name}"


def summary(prog: Program) -> str:
    """The whole program in one line, for the compact status."""
    adds = [describe(p) for p in prog.adds]
    out = _join(adds)
    avoid = [str(p.subject.get("label")) for p in prog.avoids]
    if avoid:
        out = (out + "; " if out else "") + "keeping " + _join(avoid) + " out"
    return out


def _join(xs: list[str]) -> str:
    xs = [x for x in xs if x]
    if len(xs) <= 1:
        return "".join(xs)
    return ", ".join(xs[:-1]) + " and " + xs[-1]
