"""ANNOUNCE NOW (V1, Lab prototype): speak an operator's exact words on the
station right away -- not at a song boundary -- then give the music back.

THE TRANSPORT IS MUSIC ASSISTANT'S OWN. Music Assistant 2.10.4 already has
an announcement command, players/cmd/play_announcement(player_id, url): it
marks the player busy, stops the queue, plays the URL, waits for its length,
restores volume and mute, and resumes the queue (player_queues.resume ->
play_index(current item, whole-second position)). Players with native
announcement support (Sonos, AirPlay...) duck instead; squeezelite, single
Cast devices and Cast groups all take that generic stop/play/resume path.
This module does not invent a second interruption mechanism: it prepares
the audio, hands MA a URL, watches, and reports what it saw.

THE HOLD (Lab finding, MA 2.10.4). MA's own resume after the announcement
is not position-safe: with Flow mode on (as Cast groups often run
it) the queue's elapsed time is recomputed from the player's stream clock
WHILE the announcement plays, so MA resumed -9 to +45 s away from where it
stopped, once onto the next song; with Flow off it lands a few seconds off,
growing with the clip's length. So when the queue is playing, this module
first PAUSES the queue -- MA records the queue's own resume point at that
moment -- lets MA play the announcement on the paused player (MA then has
nothing to resume), and resumes the queue itself: same item, the position
MA saved at the pause. The obligation to resume is persisted before the
pause and honoured at start-up, and a resume is only issued while the queue
is still paused on the same item (a listener who changed it wins). If the
pause is not confirmed, MA's own stop/resume is left to do the job and the
record says so (hold.confirmed false).

THE SONG BOUNDARY (Lab, Delta 8: 3 of 17 left the music stopped,
skipped:item_changed). The item is read at the send gate, BEFORE the fade;
MA reports the queue paused a second or more later (the fade, the gate's
read, the player's own pause latency). A song that ends in between is
followed by the next one, and MA pauses THAT -- while the resume point its
pause command saved can still be the ended song's clock (reproduced on MA
2.10.6: paused on the next song at 1.07 s, resume_pos 27). So the hold is
anchored to the item MA reports when it shows the queue PAUSED. When that
is the item read at the send gate, the resume is MA's own, exactly as
before; when the song had already moved on (hold.advanced_before_pause,
hold.sent_item_id), the paused song is started over
(player_queues/play_index, position 0) -- it began only seconds earlier,
under the fade, and no position MA reports for it at that moment can be
trusted. Either way it is what this module paused, and only that: a change
made AFTER the pause (a listener's) still wins.

Every other Music Brain module only observes MA's transport (queue_recovery
holds the one play_index exception). This module is the second deliberate
exception, for an explicit operator request only. It pauses and resumes the
queue it is about to speak over (the hold) -- and, only to give back a song
that began just before its pause landed, plays that one paused item again
(player_queues/play_index, THE SONG BOUNDARY). It never skips, clears,
reorders or replaces anything: MA's announcement command does the rest.

PIPELINE, per request (one worker thread, strictly one at a time):
    requested -> rendering -> rendered -> sending -> started -> completed
    side exits: failed (nothing reached MA, or MA refused), unconfirmed (MA
    may have played it but we could not see it), cancelled, expired;
    not_repeated is closed at intake (the same words had just aired, D7-1)
    waiting: REQUESTED (nothing rendered yet) or RENDERED (audio kept; the
    send gate, B1, sent it back from `sending` before MA was touched)
1. The text is the operator's, verbatim (whitespace collapsed, bounded):
   only the existing speech copy (speech.normalize_for_tts: clocks and the
   station's frequency in words) is applied, as for every announcement.
2. RENDER FIRST: the audio is synthesized and written before the music is
   touched, so the interruption lasts only as long as MA's own handover.
   Voice precedence is the announcement chain: the requested voice if it is
   AUTHORIZED for announcements, then station.announcements.default_voice_id,
   then the station's DJ voice. A voice that cannot speak falls to the next
   one, and every attempt is recorded. No language model is involved.
   The clip is LEVELLED (program_loudness, -14 LUFS) before it is written,
   because Music Assistant plays an announcement unlevelled (_level; a
   failure airs it as rendered). Readiness warns when the speaker is set
   above Music Assistant's announce-volume cap (volume_cap_problem).
3. Optional fade (settings.station.announcements.now_fade, default on): the
   player volume is stepped down before the hold, and stepped back up once
   the queue plays again. The listener's volume is persisted in the
   record first and put back in a finally block -- and at the next start if
   the process died in between -- so a fade can never leave the station quiet.
4. MA's command is called with a timeout covering the clip and the restore.
   Evidence, not hope, decides the outcome:
     started    the player played the announcement, seen by polling MA
                every 0.25 s (_observe): the player playing while the
                queue is held or idle (only the announcement can be
                playing then), else -- MA's own stop/resume of an
                unheld queue -- the first play after MA's stop. MA 2.10.4
                does not expose announcement_in_progress over its API;
                if a later MA does, that flag is used first. The kind is
                recorded as start_evidence.
     delivered  MA fetched the whole audio file (served by this process)
     completed  MA returned OK and the start was seen
     unconfirmed  MA returned OK (or timed out) without a seen start
     failed     MA refused or was unreachable before anything started
   Nothing is ever replayed on its own: a request is spoken at most once.

SWITCH. station.announcements.now_enabled, OFF by default: while it is
off every new request is refused (REFUSED_DISABLED) and a waiting one is
cancelled before it renders or reaches MA. Start-up duties -- resuming a
held queue, giving a faded volume back -- run whatever the switch says.

SAFETY. Requests are authorized at the route (API key). Each carries an
optional idempotency key (request_id): the same key returns the first
request, never a second airing. The same words for the same speaker within
DEDUPE_WINDOW_S of a live request are a duplicate, not a second
announcement: the caller is handed that request (duplicate_of) and shares
its outcome -- its airing is still to come, after both were asked. Within
DEDUPE_WINDOW_S of a request that already AIRED them (completed) they are
not aired again either, but they are not that request: they get a record
of their own, closed at once as NOT_REPEATED (already_announced,
repeat_of), so nobody is told a repeat was announced when nothing aired
after it was asked for (D7-1). At most MAX_PENDING requests wait PER SPEAKER (an "urgent"
one has a slot of its own and waits ahead of "normal" ones, never cutting
into one already under way): requests waiting on one speaker -- an Endless
Mix can hold them for their whole window -- never make another speaker busy
or take its words (B2, Lab Part A on Delta 4).

ONE DEADLINE (B3, Lab Part A on Delta 4). Every request carries `expires_at`:
REQUEST_TTL_S from intake for the API and the HA service, and for what the
announcement scheduler hands over (a calendar ANNOUNCE NOW, a typed Request
Line announcement) what is LEFT of that occurrence's own window -- never a
fresh ten minutes from the hand-over. It is enforced at every stage: while
waiting, before rendering, at the gate after rendering, at the send gate
immediately before Music Assistant is handed the announcement, and at
start-up. Past it, nothing is sent: the request expires saying why
(its waiting_reason, else not_started_in_time). A cancel works until the
audio is handed to MA -- also one that arrives while the voice renders. A cancel works until the audio is handed to MA. On start-up every
request that was in flight becomes unconfirmed (it may have aired; it will
not air again) and an interrupted fade's volume is restored.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger("musicbrain")

MAX_CHARS = 240
DEDUPE_WINDOW_S = 60.0
MAX_PENDING = 3
REQUEST_TTL_S = 600.0
FADE_OUT_S, FADE_IN_S, FADE_FLOOR = 0.6, 1.2, 0.15
POLL_S = 0.25
RESTORE_MARGIN_S = 90.0
HOLD_CONFIRM_S = 3.0
RESUME_TIMEOUT_S = 30.0   # MA serializes a resume behind an announcement still playing
ANNOUNCE_TAIL_S = 6.0     # MA: ~1.5 s to start the clip, then its own 2 s wait after it

REQUESTED, RENDERING, RENDERED, SENDING, STARTED = "requested", "rendering", "rendered", "sending", "started"
COMPLETED, FAILED, UNCONFIRMED, CANCELLED, EXPIRED = "completed", "failed", "unconfirmed", "cancelled", "expired"
#: D7-1 (Lab, Delta 7): the same words for the same speaker within
#: DEDUPE_WINDOW_S of a request that AIRED them (completed). Its own record,
#: closed at intake: never rendered, never sent, never `completed` -- the
#: airing it was not repeated for is named in `repeat_of`, reason
#: ALREADY_ANNOUNCED. (It used to be bound to that request as a
#: `duplicate_of` and adopted its `completed`: a Request Line repeat 38 s
#: after an airing was said as "Announced.")
NOT_REPEATED = "not_repeated"
ALREADY_ANNOUNCED = "already_announced"
LIVE = (REQUESTED, RENDERING, RENDERED, SENDING, STARTED)
TERMINAL = (COMPLETED, FAILED, UNCONFIRMED, CANCELLED, EXPIRED, NOT_REPEATED)

INVALID_EMPTY, INVALID_TOO_LONG, INVALID_CONTROL = "empty", "too_long", "control_characters"
INVALID_PRIORITY, INVALID_REQUEST_ID = "bad_priority", "bad_request_id"
NORMAL, URGENT = "normal", "urgent"
MAX_REQUEST_ID = 128
REFUSED_BUSY, REFUSED_NO_TARGET = "busy", "no_active_station"
#: station.announcements.now_enabled is off (the default): nothing may
#: interrupt the music. Also the reason a waiting request is cancelled
#: when the switch goes off before its audio reaches Music Assistant.
REFUSED_DISABLED = "disabled"
#: B3: the occurrence's deadline had already passed when it was handed over.
REFUSED_LATE = "deadline_passed"
#: The reason a request that reached its deadline without a waiting_reason
#: expires with.
LATE = "not_started_in_time"

#: R-1 (owner, 11-18 final Lab review): on a queue Music Assistant CONFIRMS is
#: dynamic (is_dynamic True: an Endless Mix, a similar dynamic mix, a provider
#: station) Announce Now holds it only on a Music Assistant release where a
#: pause -> announcement -> resume of a dynamic queue has been VERIFIED. The
#: setting playback.dynamic_queue_sound_effects is NOT evidence of it -- it is
#: about inserting audio into such a queue, not about holding one -- so it is
#: not read here. On any other release (or when the server's version cannot be
#: read) the request waits (waiting_reason, re-checked every
#: DYNAMIC_RECHECK_S, nothing rendered) and, if the listener is still on the
#: mix when REQUEST_TTL_S runs out, expires saying why. A queue that does not
#: say (older MA, the field missing) keeps the old path, as queue_compat does.
#: Verified (Lab 2026-12-06, `endless-mix-2-10-14-lab-20261206` §5, solo
#: squeezelite players, Flow on; started and appended mixes; same current
#: song, upcoming kept, playing after): 2.10.14 and 2.10.15 (identical queue,
#: stream and player code), and the 2.11 line from 2.11.0rc3. An entry is an
#: exact release, or "X+" for X and every later build of the same
#: major.minor (later RCs and the final release; earlier pre-releases are
#: not covered). Cast speaker groups are not part of that verification.
DYNAMIC_PAUSE_RESUME_VERIFIED: tuple[str, ...] = ("2.10.14", "2.10.15", "2.11.0rc3+")


def dynamic_hold_verified(version: Any = None) -> bool:
    """True when the connected Music Assistant (or `version`, a
    server_version string) is one on which holding a dynamic queue has been
    verified (DYNAMIC_PAUSE_RESUME_VERIFIED). Unknown is False. Never raises."""
    try:
        import queue_compat
        if version is None:
            version = (queue_compat._identity() or {}).get("server_version")
        v = queue_compat.parse_ma_version(version)
        if v is None:
            return False
        for spec in DYNAMIC_PAUSE_RESUME_VERIFIED:
            line = spec.endswith("+")
            floor = queue_compat.parse_ma_version(spec.rstrip("+"))
            if floor is None:
                continue
            if (v[:2] == floor[:2] and v >= floor) if line else v == floor:
                return True
    except Exception:  # noqa: BLE001 - unsure is the waiting path
        return False
    return False


DYNAMIC_RECHECK_S = 5.0
WAIT_DYNAMIC = "dynamic_queue_unverified"
#: B1 (Lab Part A, Delta 4): R-1's one read before rendering was not enough --
#: a listener can start an Endless Mix while the voice renders (seconds; a slow
#: engine, up to a minute), and the hold then paused the mix. The ACTUAL queue
#: is read again immediately before playback: before the first write (the
#: fade), before each pause and before Music Assistant is handed the
#: announcement. A queue MA confirms is dynamic is never touched; the request
#: goes back to waiting with its audio kept (state RENDERED, waiting_reason,
#: retry_at) and plays without a second render once the listener leaves the
#: mix, or expires saying why. A queue that cannot be read at that moment is
#: not evidence that it is safe: nothing is touched and it is read again.
WAIT_UNREADABLE = "queue_unreadable"
#: The source a typed Request Line announcement arrives with (the scheduler's
#: announcements.REQUEST_SOURCE). E3 hands one over only once no News or
#: program audio is ahead; one that then waited (a mix, an unreadable queue)
#: is asked that again before it plays, so the wait cannot cost the ordering.
SOURCE_REQUEST_LINE = "request_line"
#: A calendar ANNOUNCE NOW the scheduler hands over (Alpha 7): the same rule
#: as a typed line -- it never cuts into ParlorWave speech on the air.
SOURCE_CALENDAR = "calendar"
SPEECH_WAITING_SOURCES = (SOURCE_REQUEST_LINE, SOURCE_CALENDAR)

#: LISTENER ACTIONS (Owner, 11-19, after the Lab's CONDITIONAL Delta 9 verdict:
#: a listener's Pause and Stop overridden during an announcement are Alpha 5
#: release blockers; a Next lost during the fade and an overwritten volume go
#: with them). Music Assistant 2.10.6, read and reproduced on the Dev rig
#: (artifacts/alpha5-announce-listener-actions-20261119/README.md):
#:   * play_announcement holds the player's playback lock for the whole clip.
#:     Every queue play action -- Next, play_index, resume, stop -- waits for it;
#:     player_queues/pause does not, and pauses the CLIP itself.
#:   * the queue's state is frozen while the clip plays, and players/get does
#:     not expose announcement_in_progress: only the player's own state moves.
#:   * player_queues/next moves the queue's item at once but starts the song a
#:     second later from a timer -- which player_queues/pause cancels.
#: So, wherever the listener's action is SAFELY distinguishable from this
#: module's own hold, it wins; where it is not, the limitation is documented:
#:   * stopped or paused BEFORE the hold (the fade): nothing of ours has touched
#:     the transport yet, so a queue or player that no longer plays -- read
#:     twice, LISTENER_CONFIRM_S apart -- is the listener's (the player first:
#:     after a Pause MA 2.10.6 still reports the queue playing for ~1 s). No hold is taken, nothing
#:     is resumed (hold.listener: paused_before_hold | stopped_before_hold); the
#:     announcement still airs. The Delta 9 rig's 115 trials never showed a
#:     queue or player off "playing" in that window, boundaries included.
#:   * a song MA is moving to (a Next during the fade) is let start -- up to
#:     NEXT_SETTLE_S -- before the hold pauses it, so the pause no longer cancels
#:     it. The hold's anchor is unchanged: the song MA pauses is given back
#:     from its start exactly as THE SONG BOUNDARY gives back a moved-on song.
#:     C1 (Lab, Delta 10 qualification on MA 2.10.9, 11-20): while MA starts
#:     that song on a sync group, the queue reads "paused" -- showing the
#:     queue's first item, elapsed 0 -- for about a second, with nothing sent
#:     by this module. Delta 10 took that read for a Pause and left the group
#:     stopped (11 of 16). Not playing while a moved song settles is therefore
#:     not taken as evidence of the listener: it is waited through
#:     (hold.moved_before_hold.not_playing_seen), and only a queue still not
#:     playing after NEXT_SETTLE_S reaches the listener check below -- which is
#:     where a Pause or Stop the listener pressed after their Next (the same
#:     state: MA's pause and stop cancel the start) is still kept, later.
#:     The same start can meet the pre-hold check when the Next was pressed
#:     just before the send gate (independent review, 11-20): the gate read the
#:     song MA was moving to, and the first pre-hold read shows not playing on
#:     ANOTHER item. A listener's Pause or Stop never changes the item, so that
#:     too is waited through, until a song plays (moved_before_hold.first_read;
#:     .settled_on when it is not the gate's). A song that ended naturally in
#:     the fade on a non-flow player can show the same read: then the hold
#:     waits only until the next song plays, and gives it back from its start
#:     as THE SONG BOUNDARY does, instead of taking the read for a listener (R7).
#:   * the clip paused for PAUSE_PERSIST_S or longer, the pause beginning while
#:     the clip was still playing (never MA's own: MA plays the clip through;
#:     a sync group's start-up flicker lasts ~0.2 s) is the listener's: the
#:     hold is not resumed (hold.resume skipped:listener_paused).
#:     C2 (Lab, Delta 10 qualification on MA 2.10.9, 11-20): a Play the
#:     listener then sends through MA (its app, Home Assistant's media_play)
#:     waits behind the announcement's lock and runs as MA ends the
#:     announcement -- on the clip, which plays again while the held queue
#:     still reads paused on its song. MA never plays a paused clip on its
#:     own. So the player read playing, within LISTENER_PLAY_WAIT_S of the
#:     announcement's end, over a queue still paused on the held song, is the
#:     listener's Play (hold.listener_play): the clip is ended as before and
#:     the song is given back, as their Play does after it. Delta 10 ended the
#:     clip their Play had just restarted and left silence until a second Play
#:     (17 of 17 on these routes). Not distinguishable, documented: a Pause
#:     pressed again after that Play, while the announcement is still held
#:     (a pause of a paused player changes nothing; the held Play still runs).
#:   * a volume the listener set during the hold or the clip (MA gives back the
#:     level it found when the clip began) is kept instead of the level faded
#:     from (fade.listener_volume).
#: NOT distinguishable on MA 2.10.6, documented: a Stop during the clip (MA
#: runs it after the clip, on a queue its own announcement already stopped);
#: a Pause in the silent second between the hold and the clip (the queue is
#: already paused: the command changes nothing visible); a volume change
#: inside the 0.6 s fade-out or the 1.2 s fade-in ramp.
LISTENER_CONFIRM_S = 0.3
NEXT_SETTLE_S = 4.0
FOLLOW_FRESH_S = 3.0
PAUSE_PERSIST_S = 2.0
LISTENER_PLAY_WAIT_S = 1.5
LISTENER_PLAY_POLL_S = 0.1
VOLUME_TOLERANCE = 2
LISTENER_PAUSED_BEFORE = "paused_before_hold"
LISTENER_STOPPED_BEFORE = "stopped_before_hold"
LISTENER_PAUSED = "listener_paused"

_lock = threading.RLock()
_wake = threading.Event()
_worker: threading.Thread | None = None
_deps: dict[str, Any] = {}


class Refused(ValueError):
    """A request that will not be accepted (bad text, busy, no station)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


# --- store --------------------------------------------------------------------

def _dir() -> Path:
    import paths
    d = Path(paths.BASE_DIR) / "announce_now"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _state_path() -> Path:
    return _dir() / "state.json"


def _load() -> dict[str, Any]:
    try:
        return json.loads(_state_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"schema": 1, "requests": {}, "keys": {}}


def _save(state: dict[str, Any]) -> None:
    p = _state_path()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)


def _now() -> float:
    return (_deps.get("clock") or time.time)()


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="milliseconds")


def _mark(rec: dict[str, Any], state: str, **kw: Any) -> None:
    t = _now()
    rec["state"] = state
    rec.setdefault("times", {})[state] = _iso(t)
    rec.update(kw)


def _update(rid: str, state: str | None = None, **kw: Any) -> dict[str, Any]:
    with _lock:
        st = _load()
        rec = st["requests"][rid]
        if state:
            _mark(rec, state, **kw)
        else:
            rec.update(kw)
        _save(st)
        return dict(rec)


# --- intake -------------------------------------------------------------------

def clean_text(text: Any) -> str:
    """The operator's words, verbatim but for whitespace. Raises Refused."""
    if not isinstance(text, str):
        raise Refused(INVALID_EMPTY)
    if any(unicodedata.category(ch) == "Cc" and ch not in "\t\n\r" for ch in text):
        raise Refused(INVALID_CONTROL)
    words = re.sub(r"\s+", " ", text).strip()
    if not words:
        raise Refused(INVALID_EMPTY)
    if len(words) > MAX_CHARS:
        raise Refused(INVALID_TOO_LONG)
    return words


def _fingerprint(words: str) -> str:
    return hashlib.sha1(re.sub(r"\W+", " ", words.casefold()).strip().encode()).hexdigest()[:16]


def submit(text: Any, *, voice_id: str | None = None, request_id: str | None = None,
           source: str = "api", queue_id: str | None = None, priority: str = NORMAL,
           expires_in: float | None = None,
           target_check: Callable[[str], str | None] | None = None) -> dict[str, Any]:
    """Accept one ANNOUNCE NOW request and wake the worker. Returns the
    record (with `replayed: True` for a repeated request_id, or
    `duplicate_of` for the same words already live), or -- the same words
    having AIRED on this speaker within DEDUPE_WINDOW_S -- this request's own
    record, already closed as NOT_REPEATED (reason already_announced,
    repeat_of the request that aired them; D7-1). Raises Refused.

    expires_in (B3): seconds left of the caller's own deadline -- the
    announcement scheduler's NOW window -- capped at REQUEST_TTL_S; None is
    REQUEST_TTL_S. Kept as the record's `expires_at`, the one deadline every
    stage enforces. A deadline already past is refused (deadline_passed).

    priority "urgent" waits ahead of every "normal" request and has one
    slot of its own beyond MAX_PENDING; it never cuts into an announcement
    already being prepared or spoken.

    target_check: for a target the caller did not name (a remembered
    speaker), a check returning a refusal reason or None
    (output_target.announcement_problem). It runs for a NEW request only,
    after the replay and same-words answers, so a resend of an accepted
    request still gets that request back."""
    words = clean_text(text)
    if priority not in (NORMAL, URGENT):
        raise Refused(INVALID_PRIORITY)
    if request_id is not None and (not isinstance(request_id, str) or not 0 < len(request_id) <= MAX_REQUEST_ID):
        raise Refused(INVALID_REQUEST_ID)
    target = queue_id or _active_queue()
    if not target:
        raise Refused(REFUSED_NO_TARGET)
    fp = _fingerprint(words)
    now = _now()
    with _lock:
        st = _load()
        if request_id and request_id in st["keys"]:
            first = st["requests"].get(st["keys"][request_id])
            if first:
                return dict(first) | {"replayed": True}
        # B2: both rules are per speaker (the target queue). The same words for
        # another speaker are that speaker's own announcement -- bound to A's
        # request they never aired on B and adopted A's outcome -- and
        # requests waiting on A never fill B's slots.
        live = _twin(st, fp, target, now, LIVE)
        if live is not None:
            return dict(live) | {"duplicate_of": live["id"]}
        aired = _twin(st, fp, target, now, (COMPLETED,))
        if aired is not None:
            # D7-1: already aired -- its own record, closed now, never that
            # request's `completed`
            rid = "now_" + secrets.token_hex(8)
            rec = {"id": rid, "text": words, "fingerprint": fp, "source": source, "request_id": request_id,
                   "voice_request": voice_id, "queue_id": target, "player_id": target, "t_requested": now,
                   "priority": priority, "repeat_of": aired["id"], "times": {}, "evidence": {}}
            _mark(rec, NOT_REPEATED, reason=ALREADY_ANNOUNCED)
            st["requests"][rid] = rec
            if request_id:
                st["keys"][request_id] = rid
            _prune(st, now)
            _save(st)
            logger.info("announce_now %s: not repeated (%s) -- %s aired the same words on %s",
                        rid, source, aired["id"], target)
            return dict(rec)
        if not enabled():
            raise Refused(REFUSED_DISABLED)
        if target_check is not None:
            why = target_check(target)
            if why:
                raise Refused(why)
        ttl = REQUEST_TTL_S if expires_in is None else min(REQUEST_TTL_S, float(expires_in))
        if ttl <= 0:
            raise Refused(REFUSED_LATE)
        waiting = [r for r in st["requests"].values()
                   if r["state"] in (REQUESTED, RENDERING, RENDERED) and r.get("queue_id") == target]
        if len(waiting) >= MAX_PENDING and not (
                priority == URGENT and len(waiting) == MAX_PENDING
                and not any(r.get("priority") == URGENT for r in waiting)):
            raise Refused(REFUSED_BUSY)
        rid = "now_" + secrets.token_hex(8)
        rec = {"id": rid, "text": words, "fingerprint": fp, "source": source, "request_id": request_id,
               "voice_request": voice_id, "queue_id": target, "player_id": target, "t_requested": now,
               "expires_at": now + ttl, "priority": priority, "times": {}, "evidence": {}}
        _mark(rec, REQUESTED)
        st["requests"][rid] = rec
        if request_id:
            st["keys"][request_id] = rid
        _prune(st, now)
        _save(st)
    _ensure_worker()
    _wake.set()
    logger.info("announce_now %s: requested (%s, %d chars) for %s", rid, source, len(words), target)
    return dict(rec)


def _twin(st: dict[str, Any], fp: str, target: str, now: float,
          states: tuple[str, ...]) -> dict[str, Any] | None:
    """The oldest request with these words for this speaker, in one of
    `states`, accepted within DEDUPE_WINDOW_S."""
    for rec in st["requests"].values():
        if rec["fingerprint"] == fp and rec.get("queue_id") == target \
                and rec["state"] in states and now - rec["t_requested"] <= DEDUPE_WINDOW_S:
            return rec
    return None


def recently_aired(text: Any, queue_id: str | None) -> dict[str, Any] | None:
    """D7-1: the request that aired these words on this speaker within
    DEDUPE_WINDOW_S -- the one submit() would now answer NOT_REPEATED for --
    else None (also while the same words are still live there: submit()
    binds to that one). For the Request Line, which says so at intake.
    Never raises: words that would be refused are None."""
    if not queue_id:
        return None
    try:
        fp = _fingerprint(clean_text(text))
    except Refused:
        return None
    now = _now()
    with _lock:
        st = _load()
        if _twin(st, fp, queue_id, now, LIVE) is not None:
            return None
        rec = _twin(st, fp, queue_id, now, (COMPLETED,))
        return dict(rec) if rec else None


def cancel(rid: str) -> dict[str, Any]:
    """Cancel a request that has not been handed to Music Assistant yet."""
    with _lock:
        st = _load()
        rec = st["requests"].get(rid)
        if rec is None:
            raise KeyError(rid)
        if rec["state"] in (REQUESTED, RENDERING, RENDERED):
            _mark(rec, CANCELLED)
            _save(st)
        return dict(rec)


def get(rid: str) -> dict[str, Any] | None:
    with _lock:
        rec = _load()["requests"].get(rid)
        return dict(rec) if rec else None


def status(limit: int = 20) -> dict[str, Any]:
    with _lock:
        recs = sorted(_load()["requests"].values(), key=lambda r: r["t_requested"], reverse=True)
    public = ("id", "text", "state", "source", "priority", "voice", "queue_id", "times", "started_at", "evidence",
              "reason", "waiting_reason", "expires_at", "repeat_of",
              "audio_s", "latency", "fade", "hold", "start_evidence")
    return {"ok": True, "max_chars": MAX_CHARS, "requests": [{k: r.get(k) for k in public} for r in recs[:limit]]}


def _prune(st: dict[str, Any], now: float) -> None:
    """Keep a day of history; idempotency keys live as long as their request."""
    old = [rid for rid, r in st["requests"].items() if r["state"] in TERMINAL and now - r["t_requested"] > 86400]
    for rid in old:
        st["requests"].pop(rid, None)
    st["keys"] = {k: v for k, v in st["keys"].items() if v in st["requests"]}


def _deadline(rec: dict[str, Any]) -> float:
    """The one deadline (B3). A record written before it existed keeps the
    TTL it was accepted under."""
    at = rec.get("expires_at")
    return float(at) if at is not None else rec["t_requested"] + REQUEST_TTL_S


def _overdue(rec: dict[str, Any], now: float) -> bool:
    return now > _deadline(rec)


def _expire(rec: dict[str, Any]) -> None:
    """Close a request that reached its deadline unsent, saying why."""
    _mark(rec, EXPIRED, reason=rec.get("waiting_reason") or LATE)


def _active_queue() -> str | None:
    """The queue to interrupt when the caller named none: the queue the MA
    observer is currently the authority for, else none. (The route passes
    the active station's queue: station state belongs to the station path.)"""
    if "active_queue" in _deps:
        return _deps["active_queue"]()
    try:
        # no ParlorWave station: the queue the observer is the authority for
        import ma_observer
        st = ma_observer.status()
        return st.get("resolved_queue_id") if st.get("feeding") else None
    except Exception:  # noqa: BLE001 - nothing to interrupt
        return None


# --- start-up -----------------------------------------------------------------

def startup() -> dict[str, int]:
    """After a restart: in-flight requests become unconfirmed (never replayed),
    stale waiting ones expire, a held queue is resumed (if still paused on the
    same item) and an interrupted fade's volume is put back.

    MA's announcement outlives this process, and MA puts back the volume it
    found (the faded one) when it ends -- so for a request that was in
    flight, the resume and the volume wait until that announcement must be
    over (_await_announcement_end), off the start-up path."""
    out = {"unconfirmed": 0, "expired": 0, "volume_restored": 0, "resume_pending": 0, "deferred": 0,
           "rerender": 0}
    now = _now()
    with _lock:
        st = _load()
        for rec in st["requests"].values():
            in_flight = rec["state"] in (SENDING, STARTED)
            if in_flight:
                _mark(rec, UNCONFIRMED, reason="restarted_in_flight")
                out["unconfirmed"] += 1
            elif rec["state"] in (REQUESTED, RENDERING, RENDERED) and _overdue(rec, now):
                _expire(rec)
                out["expired"] += 1
            elif rec["state"] == RENDERING:
                # the render died with the process; nothing reached MA, so it
                # is rendered again rather than stranded half-way (a RENDERED
                # one keeps its audio and is picked up as it is)
                rec["state"] = REQUESTED
                rec.setdefault("times", {})["render_interrupted"] = _iso(now)
                out["rerender"] += 1
            hold, fade = rec.get("hold") or {}, rec.get("fade") or {}
            if hold.get("resume_pending"):
                out["resume_pending"] += 1
            if hold.get("resume_pending") or (in_flight and fade.get("restore_pending")):
                rec["restore_deferred"] = True
                out["deferred"] += 1
                continue
            if fade.get("restore_pending"):
                try:
                    _volume_set(rec["player_id"], int(fade["volume"]))
                    fade["restore_pending"] = False
                    fade["restored_at_startup"] = True
                    out["volume_restored"] += 1
                except Exception:  # noqa: BLE001 - keep it pending, try next start
                    logger.warning("announce_now %s: volume restore at start-up failed", rec["id"])
        _save(st)
    if out["deferred"]:
        # off the start-up path: MA may still be playing the announcement
        if _deps.get("inline"):
            out["volume_restored"] += _startup_release()
        else:
            threading.Thread(target=_startup_release, name="announce-now-release", daemon=True).start()
    if any(r["state"] in (REQUESTED, RENDERING, RENDERED) for r in _load()["requests"].values()):
        _ensure_worker()
        _wake.set()
    return out


def _ts(iso: str | None) -> float | None:
    try:
        return datetime.fromisoformat(iso).timestamp() if iso else None
    except ValueError:
        return None


def _await_announcement_end(rec: dict[str, Any]) -> None:
    """MA 2.10.4 does not expose announcement_in_progress, so the end is
    inferred: not before hand-off + clip + MA's tail, and not while the
    player is still playing over the held queue (bounded)."""
    sent = _ts((rec.get("times") or {}).get(SENDING)) or rec["t_requested"]
    not_before = sent + (rec.get("audio_s") or 30) + ANNOUNCE_TAIL_S
    give_up = max(not_before, _now()) + RESTORE_MARGIN_S
    qid = (rec.get("hold") or {}).get("queue_id") or rec.get("queue_id") or rec["player_id"]
    while _now() < give_up:
        if _now() >= not_before:
            try:
                if not (_player(rec["player_id"]).get("playback_state") == "playing"
                        and _queue(qid).get("state") == "paused"):
                    return
            except Exception:  # noqa: BLE001 - MA not back yet: keep waiting
                pass
        _sleep(POLL_S)


def _startup_release() -> int:
    """Deferred start-up duties: resume the held queue, then give the volume
    back -- after MA's announcement (and its own volume restore) is over."""
    restored = 0
    for rid, rec in list(_load()["requests"].items()):
        if not rec.get("restore_deferred"):
            continue
        _await_announcement_end(rec)
        hold, fade = dict(rec.get("hold") or {}), dict(rec.get("fade") or {})
        if hold.get("resume_pending"):
            _release(rid, hold)
            hold["at_startup"] = True
        if fade.get("restore_pending"):
            try:
                _volume_set(rec["player_id"], int(fade["volume"]))
                fade.update(restore_pending=False, restored_at_startup=True)
                restored += 1
            except Exception:  # noqa: BLE001 - keep it pending, try next start
                logger.warning("announce_now %s: volume restore at start-up failed", rid)
        _update(rid, hold=hold, fade=fade, restore_deferred=False)
    return restored


# --- worker -------------------------------------------------------------------

def _ensure_worker() -> None:
    global _worker
    if _deps.get("inline"):
        return
    with _lock:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_run, name="announce-now", daemon=True)
            _worker.start()


def _next_request() -> str | None:
    with _lock:
        st = _load()
        now = _now()
        waiting = sorted((r for r in st["requests"].values() if r["state"] in (REQUESTED, RENDERED)),
                         key=lambda r: (r.get("priority") != URGENT, r["t_requested"]))
        for rec in waiting:
            if _overdue(rec, now):
                # a request that waited on a dynamic queue says so (R-1)
                _expire(rec)
                continue
            if rec.get("retry_at", 0) > now:
                continue                     # waiting (a dynamic queue, B1's gate): not yet
            _save(st)
            return rec["id"]
        _save(st)
    return None


def _next_wait() -> float:
    """Seconds until the worker must look again: at most 30, sooner when a
    request waiting on a dynamic queue is due its re-check."""
    try:
        with _lock:
            due = [r.get("retry_at") for r in _load()["requests"].values()
                   if r["state"] in (REQUESTED, RENDERED) and r.get("retry_at")]
        if due:
            return max(0.5, min(30.0, min(due) - _now()))
    except Exception:  # noqa: BLE001 - the ordinary cadence
        pass
    return 30.0


def _dynamic_unverified(rec: dict[str, Any]) -> str | None:
    """WAIT_DYNAMIC when Music Assistant confirms the target queue is dynamic
    and no verified release covers holding it; None otherwise, and None when
    the queue cannot be read (the hold's own reads then decide). Never raises."""
    qid = rec.get("queue_id") or rec.get("player_id")
    if not qid:
        return None
    try:
        q = _queue(qid)
    except Exception:  # noqa: BLE001
        return None
    return _unsafe(q)


def _unsafe(q: dict[str, Any]) -> str | None:
    """WAIT_DYNAMIC for a queue MA confirms is dynamic when no verified
    release covers holding one (dynamic_hold_verified); None for any other
    answer, including a queue that does not say (older MA, the field missing:
    the old path, as queue_compat)."""
    if q.get("is_dynamic") is True and not dynamic_hold_verified():
        return WAIT_DYNAMIC
    return None


def _park(rid: str, why: str, *, from_sending: bool = False) -> dict[str, Any]:
    """Back to waiting, saying why, re-checked in DYNAMIC_RECHECK_S. A request
    not yet rendered stays REQUESTED; a rendered one keeps its audio. One that
    was at the send gate (B1) returns to RENDERED: nothing reached Music
    Assistant, so it is neither in flight nor unconfirmed after a restart."""
    with _lock:
        st = _load()
        rec = st["requests"].get(rid)
        if rec is None:
            return {}
        if from_sending and rec["state"] == SENDING:
            _mark(rec, RENDERED)
            rec["deferred_at_send"] = int(rec.get("deferred_at_send") or 0) + 1
        if rec["state"] in (REQUESTED, RENDERED):
            rec["waiting_reason"] = why
            rec["retry_at"] = _now() + DYNAMIC_RECHECK_S
            _save(st)
        return dict(rec)


#: The send-gate waits that are ParlorWave speech on the air (the scheduler's
#: announcements.SPEECH_WAITS; _program_playing answers break_ahead).
SPEECH_WAITS = ("news_ahead", "break_ahead", "announcement_ahead")


def speech_ended(queue_id: str | None) -> int:
    """Alpha 7: music has just started on `queue_id` (dj_engine's music-start
    hook, after it completed the speech that aired). A request parked behind
    speech there is re-checked now, not at its retry_at (DYNAMIC_RECHECK_S
    later); its send gate still decides, from MA's current item and the
    rows. Only that: nothing else waits less. How many were woken; never
    raises."""
    try:
        import paths
        if not queue_id or not (Path(paths.BASE_DIR) / "announce_now" / "state.json").exists():
            return 0
        now = _now()
        with _lock:
            st = _load()
            woken = [r for r in st["requests"].values()
                     if r.get("queue_id") == queue_id and r["state"] in (REQUESTED, RENDERED)
                     and r.get("waiting_reason") in SPEECH_WAITS
                     and float(r.get("retry_at") or 0) > now]
            for r in woken:
                r["retry_at"] = now
            if woken:
                _save(st)
        if woken:
            _ensure_worker()
            _wake.set()
            logger.info("announce_now: music started on %s; %d request(s) parked behind speech go now",
                        queue_id, len(woken))
        return len(woken)
    except Exception:  # noqa: BLE001 - its own re-check still comes
        logger.warning("announce_now: speech-ended wake failed", exc_info=True)
        return 0


def _run() -> None:
    while True:
        _wake.wait(timeout=_next_wait())
        _wake.clear()
        while (rid := _next_request()) is not None:
            try:
                process(rid)
            except Exception:  # noqa: BLE001 - one request never stops the next
                logger.exception("announce_now %s: unexpected failure", rid)
                try:
                    if (get(rid) or {}).get("state") in LIVE:
                        _update(rid, FAILED, reason="internal_error")
                except Exception:  # noqa: BLE001
                    pass


def process(rid: str) -> dict[str, Any]:
    """Render, then deliver, one request. Public for tests (inline mode).

    A waiting request is REQUESTED (nothing rendered yet) or RENDERED (its
    audio kept: B1 sent it back from the send gate); either may carry a
    waiting_reason and a retry_at."""
    first = get(rid) or {}
    if first.get("state") in (REQUESTED, RENDERED) and enabled() and not _overdue(first, _now()):
        # R-1: no hold of a queue MA confirms is dynamic -- it waits; nothing
        # (more) is rendered and nothing reaches MA
        why = _dynamic_unverified(first)
        if why:
            return _park(rid, why)
    with _lock:   # only a waiting request starts: a cancel that came first wins
        st = _load()
        rec = st["requests"].get(rid)
        if rec is None or rec["state"] not in (REQUESTED, RENDERED):
            return dict(rec) if rec else {}
        if not enabled():   # switched off while it waited: nothing renders
            _mark(rec, CANCELLED, reason=REFUSED_DISABLED)
            _save(st)
            return dict(rec)
        if _overdue(rec, _now()):   # B3: its deadline came while it waited
            _expire(rec)
            _save(st)
            return dict(rec)
        rec.pop("retry_at", None)
        rec.pop("waiting_reason", None)
        ready = audio_path(rec.get("audio_token") or "") if rec["state"] == RENDERED else None
        if ready is None:
            _mark(rec, RENDERING)
        _save(st)
        rec = dict(rec)
    if ready is None:
        try:
            ready, voice, seconds, loudness = _render(rec)
        except Exception as exc:  # noqa: BLE001 - nothing reached MA
            with _lock:
                st = _load()
                cur = st["requests"][rid]
                if cur["state"] == RENDERING:
                    _mark(cur, FAILED, reason=f"render_failed:{type(exc).__name__}")
                    _save(st)
                return dict(cur)
        with _lock:
            st = _load()
            cur = st["requests"][rid]
            if cur["state"] != RENDERING:
                # cancelled while the voice rendered (a person, a deselected
                # calendar, the scheduler at the deadline): the cancel stands
                # -- it used to be overwritten here, and the request sent
                return dict(cur)
            _mark(cur, RENDERED, voice=voice, audio_s=seconds, audio_token=ready.stem,
                  **({"loudness": loudness} if loudness is not None else {}))
            _save(st)
            rec = dict(cur)
    with _lock:   # the last moment a cancel, the switch or the deadline can win
        st = _load()
        cur = st["requests"][rid]
        if cur["state"] != RENDERED:     # cancelled (or closed) while it rendered
            return dict(cur)
        if not enabled():
            _mark(cur, CANCELLED, reason=REFUSED_DISABLED)
            _save(st)
            return dict(cur)
        if _overdue(cur, _now()):        # B3: a render that ran past the deadline
            _expire(cur)
            _save(st)
            return dict(cur)
        _mark(cur, SENDING)
        _save(st)
    _deliver(get(rid) or rec, ready)
    return get(rid) or rec   # as stored, after the delivery's finally (volume given back)


# --- render -------------------------------------------------------------------

def _render(rec: dict[str, Any]
            ) -> tuple[Path, dict[str, Any], float | None, dict[str, Any] | None]:
    """(audio path, voice, seconds, loudness record) for one request."""
    import speech
    # the operator's own words: literal for the V1 pronunciation passes
    text = speech.normalize_for_tts(rec["text"], station_name=_station_name(),
                                    literal=True)
    if "render" in _deps:
        audio, voice = _deps["render"](text, rec)
    else:
        audio, voice = _speak(text, rec)
    import dj_engine
    try:
        # the same fixed lead-in, tail and edge fades as a break
        # (speech_edges); untouched on any failure
        import speech_edges
        if not dj_engine._is_mp3(audio):     # never a second lossy encode
            audio = speech_edges.shape(audio)[0]
    except Exception:  # noqa: BLE001 - edge polish is never load-bearing
        logger.debug("announce_now: speech edges failed", exc_info=True)
    mp3 = audio if dj_engine._is_mp3(audio) else dj_engine._wav_to_mp3(audio)
    token = secrets.token_hex(16)
    mp3, loudness = _level(token, mp3)
    path = _dir() / f"{token}.mp3"
    path.write_bytes(mp3)
    seconds = None
    try:
        import audio_probe
        seconds = audio_probe.duration(path)
    except Exception:  # noqa: BLE001 - unknown length: MA measures its own render
        logger.debug("announce_now: probe failed", exc_info=True)
    return path, voice, (round(seconds, 2) if seconds else None), loudness


#: ANNOUNCE NOW LEVELLING (Owner D2, 2026-12-06). Music Assistant does not
#: level an announcement: its announcement stream only decodes and
#: transcodes the clip, then plays it at the player's volume clamped to the
#: player's announce-volume range (Lab Audio Experience V1, 12-05). So the
#: clip is levelled here exactly as a break bound for the sound-effect path
#: is (program_loudness.level: -14 LUFS, -1 dBTP, mono measured as dual
#: mono), whatever voice engine spoke it, before MA is handed its URL.
#: Unlike a break it does not depend on playback.program_audio_as_sound_
#: effect: an announcement is never a queue item. `off` turns it off
#: (rollback: the clip airs exactly as rendered, as before).
LEVELLING_ENV = "ANNOUNCE_NOW_LEVELLING"


def _level(token: str, mp3: bytes) -> tuple[bytes, dict[str, Any] | None]:
    """(audio, loudness record). Levelled: the levelled frames and the
    record program_loudness keeps for a break. Not levelled, for any reason
    (ffmpeg missing or failing, a clip too short or unmeasurable, a result
    off plan): the clip exactly as rendered and a record saying why -- the
    announcement still airs, as before. Switched off: as rendered, no
    record."""
    if os.environ.get(LEVELLING_ENV, "").strip().lower() == "off":
        return mp3, None
    import program_loudness as PL
    level = _deps.get("level") or PL.level
    try:
        frames, report = level(mp3)
    except Exception as exc:  # noqa: BLE001 - the unlevelled clip still airs
        return mp3, PL.log_outcome("announce_now", token, None, exc)
    if not frames:
        return mp3, PL.log_outcome("announce_now", token, None,
                                   PL.LevelError(PL.R_TOOL_FAILED, "no audio"))
    return frames, PL.log_outcome("announce_now", token, report)


def _station_name() -> str | None:
    try:
        import settings
        return settings.resolved_station_name()
    except Exception:  # noqa: BLE001
        return None


def _speak(text: str, rec: dict[str, Any]) -> tuple[bytes, dict[str, Any]]:
    """The announcement voice chain: requested (authorized) -> default
    announcement voice -> the station's DJ voice. Every attempt recorded."""
    import dj_engine
    import tts_router
    attempts: list[dict[str, Any]] = []
    chain: list[tuple[str, str]] = []
    requested = rec.get("voice_request")
    if requested:
        try:
            import voice_library
            res = voice_library.resolve_announcement_voice(requested)
            if res.get("voice_id"):
                chain.append(("request", res["voice_id"]))
            else:
                attempts.append({"source": "request", "voice": requested, "refused": res.get("reason")})
        except Exception as exc:  # noqa: BLE001 - a registry fault is a recorded refusal
            attempts.append({"source": "request", "voice": requested, "refused": type(exc).__name__})
    try:
        import settings
        default = settings.announcements_config().get("default_voice_id")
        if default and default not in [v for _, v in chain]:
            chain.append(("default", default))
    except Exception:  # noqa: BLE001
        pass
    for source, vid in chain:
        refused = dj_engine._recheck_announcement_voice("event" if source == "request" else "default", vid, None)
        if refused:
            attempts.append({"source": source, "voice": vid, "unavailable": refused})
            continue
        try:
            audio = tts_router.synthesize_voice(text, vid)
            return audio, {"source": source, "voice_id": vid, "attempts": attempts,
                           "provider": tts_router.provider_for(vid)}
        except Exception as exc:  # noqa: BLE001 - next voice
            attempts.append({"source": source, "voice": vid,
                             "unavailable": str(getattr(exc, "reason", type(exc).__name__))[:64]})
    audio = dj_engine.default_tts(text)
    ident = dj_engine.voice_identity()
    return audio, {"source": "station", "voice_id": ident.get("id"), "provider": ident.get("provider"),
                   "attempts": attempts, "fallback": bool(chain or requested)}


# --- delivery -----------------------------------------------------------------

def audio_url(token: str) -> str:
    import config
    return f"{config.current().advertise_url}/announcements/now/audio/{token}.mp3"


def audio_path(token: str) -> Path | None:
    if not re.fullmatch(r"[0-9a-f]{32}", token or ""):
        return None
    p = _dir() / f"{token}.mp3"
    return p if p.exists() else None


def note_served(token: str) -> None:
    """MA fetched the whole file: DELIVERY evidence, not proof of air."""
    with _lock:
        st = _load()
        for rec in st["requests"].values():
            if rec.get("audio_token") == token:
                rec["evidence"]["delivered"] = _iso(_now())
                _save(st)
                return


def _api(command: str, args: dict[str, Any], timeout: float | None = None) -> Any:
    if "api" in _deps:
        return _deps["api"](command, args, timeout)
    import ma_queue
    return ma_queue._api(command, args, timeout=timeout)


def _player(player_id: str) -> dict[str, Any]:
    r = _api("players/get", {"player_id": player_id})
    return r if isinstance(r, dict) else {}


def _volume_set(player_id: str, level: int) -> None:
    _api("players/cmd/volume_set", {"player_id": player_id, "volume_level": int(level)})


def _queue(queue_id: str) -> dict[str, Any]:
    r = _api("player_queues/get", {"queue_id": queue_id})
    return r if isinstance(r, dict) else {}


def _queue_item_id(q: dict[str, Any]) -> str | None:
    return (q.get("current_item") or {}).get("queue_item_id")


def _wait_queue_paused(queue_id: str, seconds: float) -> dict[str, Any] | None:
    """The queue as MA reports it the first time it shows paused; None if it
    does not within `seconds`."""
    end = _now() + seconds
    while _now() < end:
        try:
            q = _queue(queue_id)
            if q.get("state") == "paused":
                return q
        except Exception:  # noqa: BLE001
            pass
        _sleep(POLL_S)
    return None


class _Deferred(Exception):
    """B1: the send gate found the queue unsafe to touch (why)."""

    def __init__(self, why: str):
        super().__init__(why)
        self.why = why


def _gate(qid: str, *, held: bool = False, deadline: float | None = None) -> dict[str, Any] | None:
    """B1: one fresh read of the ACTUAL queue, immediately before a write that
    could interrupt it. Raises _Deferred for a queue MA confirms is dynamic,
    and for a queue that cannot be read -- unless this module already holds it
    (paused it a moment ago and saw it paused): then an unanswered read is no
    evidence of a mix, and abandoning a held queue is the greater risk.
    Past the deadline (B3) nothing is sent either: _Deferred(LATE).
    Returns the queue it read (None: held and unreadable)."""
    if deadline is not None and _now() > deadline:
        raise _Deferred(LATE)
    try:
        q = _queue(qid)
    except Exception:  # noqa: BLE001
        if held:
            return None
        raise _Deferred(WAIT_UNREADABLE) from None
    why = _unsafe(q)
    if why:
        raise _Deferred(why)
    return q


def _wait_settled(qid: str, item: str, seconds: float, deadline: float | None,
                  origin: str | None = None, note: dict[str, Any] | None = None) -> bool:
    """LISTENER ACTIONS: a song Music Assistant is moving to (`item`) is let
    START before the hold pauses -- player_queues/pause cancels MA's pending or
    starting play_index of a Next. Started = the queue playing that item with
    its clock moving (two reads POLL_S apart) or already past a second. While
    MA starts it, the queue shows the song it came from (`origin`) again for
    about half a second (MA 2.10.6, Dev rig: Next at 0 s, the old song back at
    1.03 s, the new one playing at 1.55 s): that is waited through, never taken
    as settled. Another song (a second Next) becomes the one waited for. Each
    read is a send-gate read (B1: a mix is never waited into). False when it
    has not started in `seconds`.
    C1: a queue that is not playing meanwhile is waited through as well -- on
    a sync group MA 2.10.9 shows its start as "paused", on the queue's first
    item, for about a second (Lab, 11-20); the item shown then is ignored. The
    first such state is noted (note.not_playing_seen), and a song other than
    `item` that settles is noted as note.settled_on. A song followed to counts
    only as a fresh start -- its clock under FOLLOW_FRESH_S and moving -- never
    on a clock already past a second: a song read again with its old clock
    (the one the listener left) is not the song MA is starting (review, 11-20)."""
    end, last, first = _now() + seconds, None, item
    while _now() < end:
        q = _gate(qid, deadline=deadline)
        if q is None:
            return False
        if q.get("state") != "playing":
            if note is not None:
                note.setdefault("not_playing_seen", q.get("state"))
            last = None                      # C1: MA (re)starting the stream; not evidence of a listener
            _sleep(POLL_S)
            continue
        cur = _queue_item_id(q)
        if cur and cur not in (item, origin):
            item, last = cur, None          # moved on again: follow it
        if cur == item:
            el = q.get("elapsed_time")
            if isinstance(el, (int, float)):
                moving = last is not None and el > last + 0.05
                if item == first:
                    started = el > 1.0 or moving
                else:
                    started = moving and el < FOLLOW_FRESH_S
                if started:
                    if note is not None and item != first:
                        note["settled_on"] = item
                    return True
                last = el
        else:
            last = None                      # MA still starting it: the old song shows meanwhile
        _sleep(POLL_S)
    return False


def _not_playing(q: dict[str, Any] | None, pid: str | None) -> str | None:
    """LISTENER ACTIONS: "paused" / "stopped" when the queue OR its player has
    stopped playing, else None. The player is read too: after a listener's
    Pause, MA 2.10.6 shows the PLAYER paused at once while the queue still says
    "playing" for about a second (Dev rig; a Stop changes both at once)."""
    qs = q.get("state") if q is not None else None
    ps = None
    if pid:
        try:
            ps = _player(pid).get("playback_state")
        except Exception:  # noqa: BLE001 - unread is no evidence of a listener
            ps = None
    for state in (qs, ps):
        if state == "paused":
            return "paused"
        if state in ("idle", "stopped", "off"):
            return "stopped"
    return None


def _before_hold(qid: str, hold: dict[str, Any], deadline: float | None, pid: str | None = None) -> str | None:
    """LISTENER ACTIONS, before this module has touched the transport (the fade
    only moved the volume). A song MA is moving to is let start first
    (_wait_settled; recorded as hold.moved_before_hold, the anchor untouched).
    A queue or player that no longer plays, on two reads LISTENER_CONFIRM_S
    apart, was paused or stopped by someone else -- the listener: the hold is
    not taken. Returns LISTENER_PAUSED_BEFORE / LISTENER_STOPPED_BEFORE, or None."""
    q = _gate(qid, deadline=deadline)
    item = _queue_item_id(q) if q else None
    gate_item = hold.get("item_id")
    if q is not None and item and gate_item and item != gate_item:
        if q.get("state") == "playing":
            # a Next during the fade: let the song MA moved to start
            moved, target, origin = {"from": gate_item, "to": item}, item, gate_item
        else:
            # C1: not playing on ANOTHER item -- MA starting a song (the one the
            # gate read, after a Next just before the gate; or, at a natural end
            # in the fade, the next one); a listener's Pause or Stop never
            # changes the item. Whichever song MA starts is let start (no
            # origin: the item shown meanwhile is only ever shown not playing).
            moved = {"gate": gate_item, "shown": item, "first_read": q.get("state")}
            target, origin = gate_item, None
        hold["moved_before_hold"] = moved      # on the record even if a gate read defers the wait
        moved["settled"] = _wait_settled(qid, target, NEXT_SETTLE_S, deadline, origin=origin, note=moved)
        q = _gate(qid, deadline=deadline)
    if not _not_playing(q, pid):
        return None
    _sleep(LISTENER_CONFIRM_S)
    q = _gate(qid, deadline=deadline)
    kind = _not_playing(q, pid)
    if kind is None:
        return None
    return LISTENER_PAUSED_BEFORE if kind == "paused" else LISTENER_STOPPED_BEFORE


def _program_playing(rec: dict[str, Any], q: dict[str, Any]) -> str | None:
    """OWNER 12-03: a typed announcement never cuts into ParlorWave audio that
    Music Assistant is ACTUALLY playing (a DJ break, News, another
    announcement), whatever the rows say yet; since Alpha 7 a calendar one
    neither. Read from the queue the send gate already holds. Other
    sources: None (unchanged)."""
    if rec.get("source") not in SPEECH_WAITING_SOURCES or q.get("state") != "playing":
        return None
    item = q.get("current_item")
    if not isinstance(item, dict):
        return None
    try:
        import source_capabilities
        return "break_ahead" if source_capabilities.is_program_item(item) else None
    except Exception:  # noqa: BLE001 - unreadable is on air: wait, bounded by the deadline
        return "break_ahead"


def _ahead(rec: dict[str, Any], qid: str) -> str | None:
    """A typed Request Line announcement (since Alpha 7 a calendar one too)
    plays only with nothing ahead of it on the air on its queue
    (announcements._program_ahead). Recheck after rendering or waiting,
    before touching playback. Other sources: None."""
    if rec.get("source") not in SPEECH_WAITING_SOURCES:
        return None
    try:
        if "program_ahead" in _deps:
            return _deps["program_ahead"](qid)
        import announcements
        return announcements._program_ahead(qid)
    except Exception:  # noqa: BLE001 - unreadable is ahead: wait, bounded by the deadline
        logger.warning("announce_now: program-ahead check failed (typed announcement waits)",
                       exc_info=True)
        return "program_check_failed"


def _hold(rid: str, qid: str, hold: dict[str, Any], deadline: float | None = None,
          pid: str | None = None) -> None:
    """Pause the queue before the announcement: MA saves the resume point.
    Each pause is preceded by the send gate's read (B1): a listener who
    started an Endless Mix during the fade is not paused."""
    listener = _before_hold(qid, hold, deadline, pid)
    if listener:
        # the listener stopped or paused the music during the fade: theirs to
        # keep -- no pause of ours, so nothing for this module to give back
        hold.update(confirmed=False, resume_pending=False, listener=listener)
        return
    for attempt in (1, 2):    # a pause racing a stream (re)start can be overridden
        _gate(qid, deadline=deadline)
        if not hold.get("resume_pending"):
            hold["resume_pending"] = True
            _update(rid, hold=hold)   # persisted BEFORE the queue is paused
        try:
            _api("player_queues/pause", {"queue_id": qid})
        except Exception as exc:  # noqa: BLE001
            hold["error"] = str(exc)[:120]
            break
        paused = _wait_queue_paused(qid, HOLD_CONFIRM_S)
        if paused is not None:
            hold["confirmed"], hold["pause_attempts"] = True, attempt
            _anchor(hold, paused)
            return
    # not held: MA's announcement stops and resumes the queue itself
    hold.update(confirmed=False, resume_pending=False)


def _anchor(hold: dict[str, Any], paused: dict[str, Any]) -> None:
    """The hold is on what MA PAUSED (THE SONG BOUNDARY, module doc): the
    item MA reports in the first read that shows the queue paused. If the
    song had moved on since the send gate's read, the item read there is
    kept as sent_item_id and the hold says advanced_before_pause; _release
    then starts the paused song over. A read without an item keeps the send
    gate's item (the hold as before)."""
    item = _queue_item_id(paused)
    if item and item != hold.get("item_id"):
        hold.update(sent_item_id=hold.get("item_id"), item_id=item, advanced_before_pause=True)


def _release(rid: str, hold: dict[str, Any]) -> None:
    """Resume the held queue, but only where it was left: paused -- or idle,
    which MA reports a moment after the announcement (its resume point from
    the pause survives that) -- on the item MA paused (_anchor). A queue
    someone else set playing again, or moved to another item, is left alone.
    A hold whose song had moved on before the pause landed starts the paused
    song over: it began at most the few seconds of that window earlier (under
    the fade), while every position MA offers for it then can be the previous
    song's clock -- its resume point (27 for a song paused at 1.07 s), and
    even the elapsed time of the first paused read (29.83 for a 30 s song's
    successor), both seen on MA 2.10.6. Resuming at either would skip the
    song.
    LISTENER ACTIONS: a clip the listener paused (hold.listener
    listener_paused, from _listener_seen) is not resumed: the listener asked
    for silence, and this module's own pause is the same state.
    C2: unless their Play has since restarted the clip (hold.listener_play,
    _listener_played): then the clip is ended as before and, only once this
    module has stopped it (hold.clip_stopped), the song is given back below
    exactly as without a listener -- their Play asked for the music."""
    if hold.get("listener") == LISTENER_PAUSED:
        _end_paused_clip(hold)
        if not (hold.get("listener_play") and hold.get("clip_stopped")):
            hold.update(resume=f"skipped:{LISTENER_PAUSED}", resume_pending=False)
            return
    try:
        q = _queue(hold["queue_id"])
        # evidence only (LISTENER ACTIONS): MA 2.10.6 on the Dev rig shows "paused" here after
        # its own announcement and "idle" after a listener's Stop -- but MA 2.10.4 was seen
        # reporting idle on its own, so idle is still given back (a Stop during the clip is a
        # documented limitation); acceptance on a Cast group records what it shows.
        hold["release_state"] = q.get("state")
        if q.get("state") not in ("paused", "idle"):
            hold["resume"] = f"skipped:queue_{q.get('state')}"
        elif _queue_item_id(q) != hold.get("item_id"):
            hold["resume"] = "skipped:item_changed"
        else:
            if hold.get("advanced_before_pause"):
                _api("player_queues/play_index",
                     {"queue_id": hold["queue_id"], "index": hold["item_id"], "seek_position": 0},
                     timeout=RESUME_TIMEOUT_S)
                hold["resume_via"] = "play_index_from_start"
            else:
                _api("player_queues/resume", {"queue_id": hold["queue_id"]}, timeout=RESUME_TIMEOUT_S)
            hold["resume"] = "resumed"
            hold["resumed_at"] = _iso(_now())
        hold["resume_pending"] = False
    except Exception as exc:  # noqa: BLE001 - left pending for start-up
        hold["resume"] = f"error:{type(exc).__name__}"
        if hold.get("listener_play"):
            # C2: a Play pressed now is no Play for a later start-up -- never retried
            hold["resume_pending"] = False
            logger.warning("announce_now %s: resume after the listener's Play failed; not retried", rid)
        else:
            logger.warning("announce_now %s: resume failed; retried at start-up", rid)


def _end_paused_clip(hold: dict[str, Any]) -> None:
    """LISTENER ACTIONS: after the listener paused the CLIP, Music Assistant
    leaves the player paused on the announcement stream, so the listener's
    next Play would finish the clip and stop -- the music stays off until a
    second Play (MA 2.10.6, Dev rig). This module ends its own paused clip
    instead: player_queues/stop, only on a queue still paused on the held
    song (a listener who did anything else since is left alone). MA keeps the
    queue's resume point on a stop of a queue that is not playing, so the
    listener's Play then continues the song where it was -- the state MA
    itself leaves after a Pause made during the fade. Never a Play or a resume
    here (hold.clip_stopped); C2's give-back is _release's, after their Play."""
    try:
        q = _queue(hold["queue_id"])
        if q.get("state") == "paused" and _queue_item_id(q) == hold.get("item_id"):
            _api("player_queues/stop", {"queue_id": hold["queue_id"]})
            hold["clip_stopped"] = True
    except Exception:  # noqa: BLE001 - the listener's Play then finishes the clip first
        logger.warning("announce_now: could not end the clip the listener paused", exc_info=True)


def _listener_played(qid: str, pid: str, hold: dict[str, Any]) -> str | None:
    """C2: the listener's Play after their Pause of the clip, sent through MA
    while the announcement was still held -- MA ran it behind the
    announcement's lock as the announcement ended, restarting the paused clip
    (Lab, MA 2.10.9: 17 of 17 by the player's Play or play/pause, and through
    Home Assistant's media_play). Seen as the PLAYER playing while the held
    queue still reads paused on the held song, read every
    LISTENER_PLAY_POLL_S for up to LISTENER_PLAY_WAIT_S. One read decides:
    MA never plays a paused clip on its own (its restore under a hold plays
    nothing; every Pause-only trial stayed paused until this module's stop),
    and it must be fast -- MA brings the queue in line with the player 0.5 s
    after each player update (players controller, call_later 0.5), after which
    the clip's queue reads "playing" and cannot be told from music (independent
    review, 11-20); Delta 10's stop landed 0.12-0.2 s after the Play. The time
    it was seen, or None: a queue that left "paused" on the held song is
    something else the listener did (theirs, left alone as before) -- or MA's
    update won that race, which leaves Delta 10's outcome before 460ebf7 --
    and an unreadable one is no evidence of a Play."""
    end = _now() + LISTENER_PLAY_WAIT_S
    while _now() < end:
        try:
            q = _queue(qid)
            ps = _player(pid).get("playback_state")
        except Exception:  # noqa: BLE001
            return None
        if q.get("state") != "paused" or _queue_item_id(q) != hold.get("item_id"):
            return None
        if ps == "playing":
            return _iso(_now())
        _sleep(LISTENER_PLAY_POLL_S)
    return None


def _sleep(s: float) -> None:
    (_deps.get("sleep") or time.sleep)(s)


def enabled() -> bool:
    """station.announcements.now_enabled. Fails closed: a settings problem
    (announcements_config's `problem`) or any fault reads as off."""
    try:
        import settings
        cfg = settings.announcements_config()
        return bool(cfg.get("now_enabled")) and not cfg.get("problem")
    except Exception:  # noqa: BLE001
        return False


#: THE ANNOUNCE-VOLUME CAP (Owner D2, 2026-12-06). Music Assistant clamps
#: an announcement's volume to the player's "Maximum announcement volume"
#: (config entry announce_volume_max, 75 by default in MA 2.10,
#: controllers/players/announcements.py), even when ParlorWave passes the
#: listener's own level. A listener above the cap hears Announce Now
#: quieter than the music around it: at 100 the Lab measured it 15.5 LU
#: below the music (Lab Audio Experience V1, 12-05). Readiness says so;
#: ParlorWave never changes Music Assistant's settings itself.
VOLUME_CAP_PROBLEM = "announce_volume_above_cap"
#: MA's own default for announce_volume_max, used when the player's config
#: does not report the entry: MA then clamps with this default too.
MA_ANNOUNCE_VOLUME_MAX_DEFAULT = 75
#: Bound on each read-only MA call the hint makes (it runs inside /health).
HINT_TIMEOUT_S = 5.0


def announce_volume_cap(player_id: str) -> tuple[int, str]:
    """(cap, source) for one player, READ ONLY: its announce_volume_max from
    Music Assistant's player config (`config/players/get`, the same read
    ma_queue.player_flow_mode makes) -- the entry's value, else its
    default_value -- with source "player_config"; MA's default
    (MA_ANNOUNCE_VOLUME_MAX_DEFAULT) with source "ma_default" when the
    config has no usable entry. Raises when the config cannot be read."""
    conf = _api("config/players/get", {"player_id": player_id}, HINT_TIMEOUT_S)
    values = conf.get("values") if isinstance(conf, dict) else None
    entry = values.get("announce_volume_max") if isinstance(values, dict) else None
    if isinstance(entry, dict):
        for key in ("value", "default_value"):
            v = entry.get(key)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 100:
                return int(v), "player_config"
    return MA_ANNOUNCE_VOLUME_MAX_DEFAULT, "ma_default"


def _hint_speaker() -> str | None:
    """The speaker an Announce Now would interrupt now: the active
    station's queue (as the route picks it), else the queue the observer
    follows (_active_queue)."""
    if "active_queue" not in _deps:
        try:
            import station_live
            qid = station_live.active_queue_id()
            if qid:
                return qid
        except Exception:  # noqa: BLE001 - fall through to the observer
            pass
    return _active_queue()


def volume_cap_problem() -> dict[str, Any] | None:
    """The readiness WARNING `announce_volume_above_cap`, or None: Announce
    Now is on, and the speaker it would interrupt is set above its
    announce-volume cap. Two read-only MA calls (the player, its config);
    no speaker, an unreadable volume or config, or any fault is no hint.
    Never raises."""
    try:
        if not enabled():
            return None
        pid = _hint_speaker()
        if not pid:
            return None
        vol = _player(pid).get("volume_level")
        if not isinstance(vol, (int, float)) or isinstance(vol, bool):
            return None
        cap, source = announce_volume_cap(pid)
        if vol <= cap:
            return None
        import config as _config
        out = _config.problem(
            VOLUME_CAP_PROBLEM, _config.SEVERITY_WARNING, "announcements",
            f"Announcements may play quieter than your music: Music "
            f"Assistant caps announcement volume at {cap}% on {pid}, and the "
            f"speaker is set to {int(vol)}%"
            + ("" if source == "player_config" else
               " (Music Assistant's default cap; this speaker's own was not "
               "reported)"),
            "raise Maximum announcement volume for this speaker in Music "
            "Assistant's player settings, or turn the speaker down; "
            "ParlorWave Radio never changes Music Assistant's settings")
        # the numbers the readiness copy says, beside the usual five keys
        out.update(announce_volume_max=cap, volume=int(vol), cap_source=source)
        return out
    except Exception:  # noqa: BLE001 - a hint never breaks the report
        logger.debug("announce_now: volume cap hint failed", exc_info=True)
        return None


def _fade_enabled() -> bool:
    try:
        import settings
        return bool(settings.announcements_config().get("now_fade", True))
    except Exception:  # noqa: BLE001
        return True


def _ramp(player_id: str, start: int, end: int, seconds: float) -> None:
    steps = max(2, int(seconds / 0.1))
    for i in range(1, steps + 1):
        _volume_set(player_id, round(start + (end - start) * i / steps))
        _sleep(seconds / steps)


def _listener_level(cur: Any, vol: int, seen: dict[str, Any]) -> int | None:
    """LISTENER ACTIONS: the volume the listener chose while this module held
    the station quiet, or None (fade back to `vol`, the level faded from).
    A level seen while the clip played (_listener_seen) is theirs. Otherwise
    Music Assistant gives back, after the clip, the level it found when the
    clip began: that is this module's floor -- unless the listener set
    another one during the hold. The level Music Assistant played the clip
    at (seen.clip_volume) is MA's own too: MA clamps an announcement to the
    player's announce-volume range (15..75 by default), so for a listener
    above or below it the clip level is neither the floor nor `vol` -- and a
    speaker that reports its volume late (Cast) can still show it after MA's
    restore. Taking it for the listener's would leave the music at MA's
    announcement level, or (nothing set: mine == cur) at the floor MA really
    restored. Anything beyond VOLUME_TOLERANCE of the floor, `vol` and the
    clip's level is therefore the listener's."""
    lv = seen.get("listener_volume")
    if isinstance(lv, int) and not isinstance(lv, bool):
        return lv
    if not isinstance(cur, int) or isinstance(cur, bool) or not isinstance(vol, int):
        return None
    ours = [max(1, round(vol * FADE_FLOOR)), vol]
    clip = seen.get("clip_volume")
    if isinstance(clip, int) and not isinstance(clip, bool):
        ours.append(clip)
    if all(abs(cur - level) > VOLUME_TOLERANCE for level in ours):
        return cur
    return None


def _deliver(rec: dict[str, Any], path: Path) -> dict[str, Any]:
    rid, pid = rec["id"], rec["player_id"]
    try:
        before = _player(pid)
    except Exception as exc:  # noqa: BLE001 - MA unreachable: nothing was touched
        return _update(rid, FAILED, reason=f"ma_unreachable:{type(exc).__name__}")
    was_playing = before.get("playback_state") == "playing"
    now_vol = before.get("volume_level")
    # A request sent back from the gate (B1) whose volume restore failed still
    # owes the listener their level: that level, not the faded one MA reports
    # now, is the one this attempt fades from and gives back.
    prior = rec.get("fade") or {}
    owed = prior.get("volume") if prior.get("restore_pending") and isinstance(prior.get("volume"), int) else None
    vol = owed if owed is not None else now_vol
    fade = {"enabled": _fade_enabled() and was_playing and isinstance(vol, int) and vol > 0,
            "volume": vol, "restore_pending": owed is not None}
    qid = rec.get("queue_id") or pid
    deadline = _deadline(rec)
    # B1, the send gate: the ACTUAL queue, read before anything is written.
    # A mix (or an unreadable queue) sends the request back to waiting with
    # its audio kept; so does News or program audio now ahead of a typed one.
    try:
        q = _queue(qid)
    except Exception:  # noqa: BLE001 - unknown is not safe: nothing touched
        return _park(rid, WAIT_UNREADABLE, from_sending=True)
    why = _unsafe(q) or _ahead(rec, qid) or _program_playing(rec, q)
    if why:
        return _park(rid, why, from_sending=True)
    hold: dict[str, Any] = {"enabled": was_playing and q.get("state") == "playing", "queue_id": qid,
                            "item_id": _queue_item_id(q), "elapsed": q.get("elapsed_time"),
                            "resume_pending": False}
    on_air = _airing_break(qid) if was_playing else None
    _update(rid, hold=hold, before={"playback_state": before.get("playback_state"), "volume": vol,
                                    "queue_item_id": (before.get("current_media") or {}).get("queue_item_id")},
            interrupted_break=on_air)
    seen: dict[str, Any] = {"stopped": not was_playing}
    if isinstance(rec.get("audio_s"), (int, float)) and rec["audio_s"] > 0:
        seen["clip_s"] = float(rec["audio_s"])     # LISTENER ACTIONS: a pause while the clip still plays
    done = threading.Event()

    def watch() -> None:
        while not done.is_set():
            try:
                _observe(seen, _player(pid), _queue(qid).get("state"), bool(hold.get("confirmed")))
            except Exception:  # noqa: BLE001 - a missed poll is not evidence
                pass
            _sleep(POLL_S)

    t_send = _now()
    watcher = None if _deps.get("inline") else threading.Thread(target=watch, daemon=True)
    deferred: str | None = None
    try:
        if fade["enabled"]:
            fade["restore_pending"] = True
            _update(rid, fade=fade)   # persisted BEFORE the volume moves
            start = now_vol if isinstance(now_vol, int) else vol
            _ramp(pid, start, max(1, round(vol * FADE_FLOOR)), FADE_OUT_S)
        if hold["enabled"]:
            try:
                _hold(rid, qid, hold, deadline, pid=pid)
            finally:
                _update(rid, hold=hold)
        # the last read, immediately before MA is handed the announcement
        _gate(qid, held=bool(hold.get("confirmed")), deadline=deadline)
        if watcher:
            watcher.start()
        timeout = (rec.get("audio_s") or 30) + RESTORE_MARGIN_S
        args = {"player_id": pid, "url": audio_url(path.stem), "pre_announce": False}
        if fade["enabled"]:
            args["volume_level"] = vol   # announce at the listener's level, not the faded one
        if "inline_watch" in _deps:
            _deps["inline_watch"](seen)
        try:
            _api("players/cmd/play_announcement", args, timeout=timeout)
            ok, err = True, None
        except Exception as exc:  # noqa: BLE001
            ok, err = False, str(exc)[:200]
        done.set()
        if watcher:
            watcher.join(timeout=2)
        if hold.get("confirmed") and seen.get("listener_paused"):
            hold["listener"] = LISTENER_PAUSED
            _update(rid, hold=hold)   # persisted: a restart before the release does not resume it either
        t_ret = _now()
        latency = {"send_to_return_s": round(t_ret - t_send, 2)}
        if "started" in seen:
            latency["send_to_started_s"] = round(seen["started"] - t_send, 2)
            _update(rid, STARTED, latency=latency, started_at=_iso(seen["started"]),
                    start_evidence=seen.get("start_evidence"))
        if ok and "started" in seen:
            state, reason = COMPLETED, None
        elif ok:
            state, reason = UNCONFIRMED, "returned_without_seen_start"
        elif "started" in seen or "timed out" in (err or "").lower():
            state, reason = UNCONFIRMED, f"ma_error_after_start:{err}"
        else:
            state, reason = FAILED, f"ma_refused:{err}"
        return _update(rid, state, reason=reason, latency=latency)
    except _Deferred as gate:
        # B1: found unsafe after the fade or the pause; MA was not handed the
        # announcement. The finally gives back the pause (only if the queue is
        # still paused on the same item) and the volume; the request waits.
        deferred = gate.why
    finally:
        done.set()
        if hold.get("resume_pending"):
            if hold.get("listener") == LISTENER_PAUSED:
                # C2: acted on at once and stored with the release, never before it -- a
                # restart in between does Delta 10's (no resume), never a Play for later
                played = _listener_played(qid, pid, hold)
                if played:
                    hold["listener_play"] = played
            _release(rid, hold)
            _update(rid, hold=hold)
        if on_air and (deferred is None or hold.get("confirmed")):
            _note_interruption(on_air, rid, hold)
        if fade.get("restore_pending"):
            # music comes back if we resumed it, or MA did (an unheld playing queue
            # that no listener stopped or paused)
            music_back = hold.get("resume") == "resumed" or (
                was_playing and not hold.get("confirmed") and not hold.get("listener"))
            try:
                if fade["enabled"] and music_back:
                    _wait_playing(pid, 8.0)
                    cur = _player(pid).get("volume_level")
                    mine = _listener_level(cur, vol, seen)
                    if mine is None:
                        _ramp(pid, int(cur) if isinstance(cur, int) else 1, vol, FADE_IN_S)
                    else:
                        fade["listener_volume"] = mine
                        if mine != cur:
                            _volume_set(pid, mine)
                else:
                    try:
                        cur = _player(pid).get("volume_level")
                    except Exception:  # noqa: BLE001 - unknown: the level faded from, as before
                        cur = None
                    mine = _listener_level(cur, vol, seen)
                    if mine is not None:
                        fade["listener_volume"] = mine
                    if mine != cur or mine is None:
                        _volume_set(pid, vol if mine is None else mine)
                fade["restore_pending"] = False
            except Exception:  # noqa: BLE001 - left pending for start-up
                logger.warning("announce_now %s: volume restore failed; retried at start-up", rid)
            _update(rid, fade=fade)
    if deferred == LATE:
        # B3: the deadline passed during the fade or the pause; nothing was
        # sent and the pause and the volume were given back
        logger.info("announce_now %s: not sent -- its deadline passed", rid)
        return _update(rid, EXPIRED, reason=LATE)
    logger.info("announce_now %s: not sent -- %s; waiting with its audio kept", rid, deferred)
    return _park(rid, deferred or WAIT_DYNAMIC, from_sending=True)


def _airing_break(queue_id: str) -> str | None:
    """The DJ break (or News intro) on air on this queue, if any: the
    interruption is recorded on it afterwards (_note_interruption)."""
    try:
        if "airing_break" in _deps:
            return _deps["airing_break"](queue_id)
        import dj_engine
        return dj_engine.airing_token(queue_id)
    except Exception:  # noqa: BLE001 - bookkeeping never blocks the announcement
        return None


def _note_interruption(token: str, rid: str, hold: dict[str, Any]) -> None:
    """Tell the break we cut into how it went on: resumed by our hold at
    the position MA saved (`resumed`), or not -- then dj_engine marks its
    coverage unverified and nothing it said counts as heard."""
    resume = hold.get("resume") if hold.get("confirmed") else (hold.get("listener") or "ma_own_resume")
    evidence = {"by": rid, "at": _iso(_now()), "resume": resume or "none"}
    try:
        if "note_interruption" in _deps:
            _deps["note_interruption"](token, evidence)
            return
        import dj_engine
        dj_engine.note_interruption(token, evidence)
    except Exception:  # noqa: BLE001
        logger.warning("announce_now %s: could not note the interrupted break", rid)


def _observe(seen: dict[str, Any], player: dict[str, Any], queue_state: str | None, held: bool) -> None:
    """One poll of MA while the announcement is under way: record when the
    player was seen stopped and when it then played the announcement; after
    that, what only a listener does to the clip (_listener_seen)."""
    ps = player.get("playback_state")
    if "started" in seen and held:
        _listener_seen(seen, player, ps)
    if ps != "playing":
        seen["stopped"] = True
        return
    if "started" in seen or not seen.get("stopped"):
        return
    if (player.get("extra_data") or {}).get("announcement_in_progress"):
        kind = "announcement_in_progress"
    elif queue_state in ("paused", "idle"):
        kind = f"player_playing_queue_{queue_state}"
    elif not held and queue_state == "playing":
        kind = "first_play_after_stop"   # MA's own stop -> announcement -> resume
    else:
        return
    seen.update(started=_now(), start_evidence=kind)


def _listener_seen(seen: dict[str, Any], player: dict[str, Any], ps: str | None) -> None:
    """LISTENER ACTIONS while the clip plays on a HELD queue (module constants):
    the queue is held, so the player playing is the clip. MA itself never
    pauses the clip, and never changes the volume between setting the
    announcement level and its own restore after the clip (made while the
    player is idle). So:
      paused  a pause that began while the clip was still playing
              (seen.clip_s known) and lasted PAUSE_PERSIST_S -- never the
              ~0.2 s flicker a sync group shows as the clip starts, and never
              the "paused" a group reports after the clip -- is the listener's
              (seen.listener_paused). Playing again clears it: the listener
              resumed the clip.
      volume  the first level read while the clip plays is MA's announcement
              level. A level read twice in a row while it plays is where the
              listener left it: beyond VOLUME_TOLERANCE of MA's level it is the
              listener's (seen.listener_volume); back at MA's level, it is not.
    An UNHELD queue is never judged: MA resumes the music itself before its
    command returns, and the music and the clip cannot be told apart."""
    now = _now()
    if ps == "paused":
        since = seen.setdefault("paused_since", now)
        clip_s = seen.get("clip_s")
        if (clip_s and since < seen["started"] + clip_s and now - since >= PAUSE_PERSIST_S
                and "listener_paused" not in seen):
            seen["listener_paused"] = since
        return
    seen.pop("paused_since", None)
    if ps != "playing":
        return
    seen.pop("listener_paused", None)
    vol = player.get("volume_level")
    if not isinstance(vol, int) or isinstance(vol, bool):
        return
    if "clip_volume" not in seen:
        seen["clip_volume"] = vol
    prev, seen["last_clip_volume"] = seen.get("last_clip_volume"), vol
    if prev == vol:
        if abs(vol - seen["clip_volume"]) > VOLUME_TOLERANCE:
            seen["listener_volume"] = vol
        else:
            seen.pop("listener_volume", None)


def _wait_playing(pid: str, seconds: float) -> None:
    end = _now() + seconds
    while _now() < end:
        try:
            if _player(pid).get("playback_state") == "playing":
                return
        except Exception:  # noqa: BLE001
            pass
        _sleep(POLL_S)


def configure_for_test(**deps: Any) -> None:
    """Tests only: inject collaborators (clock, sleep, api, render, active_queue, inline)."""
    global _deps
    _deps = dict(deps)
