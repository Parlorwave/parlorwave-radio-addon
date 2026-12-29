"""The programming agenda: ONE representation of everything the station has
planned, read from the stores that already own it.

    scheduled announcements            announcements_state.json   (announcements)
      (every synced calendar occurrence, each occurrence of a recurring
       event within the calendar horizon, and Request Line ones waiting
       for the next song; never an Announce Now)
    one-time scheduled songs           programming_calendar.json  (one_shot)
    recurring programming preferences  programming_calendar.json  (policy)
    seasonal interleaving              programming_calendar.json  (policy with dates)
    rests ("back to normal for ...")   programming_calendar.json  (suspension)
    temporary artist/genre/era mixes   mix_directives.json        (a queue's Program)

A listener's play-next request is the queue's and is not listed (Owner
12-06); `request` stays a known kind for older answers.

THIS IS A VIEW, NOT A SCHEDULER. Nothing here writes, places, times or
decides anything: each owner keeps its store, its executor and its expiry,
exactly as before. What this adds is the one thing they lacked: a single
entry shape, a single state vocabulary and a single clock, so a screen or a
conversation can answer "what is on now, what is coming, what is resting,
when does each end, and who can change it" without knowing three stores.
(Programming Calendar plan section 13.3: "one view of what the station has
planned ... a read-only join for display".)

Every entry is a plain dict:

    id          "<source>:<the owner's own id>"; never invented, so an action
                on an entry is always the owner's own action on its own id
    kind        announcement | scheduled_song | standing | rest | temporary
                | request
    source      announcements | calendar | mix      (which store owns it)
    title       a few words for a row
    said        the owner's own read-back sentence, when it has one
    subject     {kind, label} or None
    state       on_now | coming_up | resting | done | missed | cancelled
                | problem                           (the ONE vocabulary)
    detail      the owner's own state word, unchanged (committed:queued,
                shadowed_by, capacity_deferred, placed, waiting, ...)
    starts_at   station-local ISO, or None (already in force / open start)
    ends_at     station-local ISO of the window in force or next, or None
    expires_at  station-local ISO of when the entry ends BY ITSELF and stops
                existing as programming; None = until someone cancels it
    recurrence  {weekdays, time_start, time_end, date_start, date_end} or None
    scope       {"queue_id": ...} | "all_stations" | None (wherever it plays)
    seasonal    True for a standing entry bounded by dates (a season)
    changed_by  where it can be changed: home_assistant_calendar |
                request_line | admin_service
    note        one plain sentence when two entries meet at one boundary
    after       (a scheduled song with such a note) the id of the entry that
                goes first
    rests       (a rest) the id of the one entry it rests; None = everything
    resting_until  (a standing entry) when its rest ends, station-local ISO
    created_by  (calendar entries) the door that made it
    via         (an announcement) calendar | request_line: where it was made
    aired_at    (a finished announcement or scheduled song) when it actually
                went on the air, station-local ISO; absent when it did not
    actions     what can be done to it from a screen, each the owner's own
                door (programming_actions.act): a list of
                {"action": rest | resume | cancel | edit, "admin": bool,
                 "confirm": bool}. "admin": only a Home Assistant
                administrator may; "confirm": the first call answers with a
                read-back and changes nothing. Empty: nothing to do here.
                An announcement offers cancel and edit while it waits: a
                Request Line one to anyone; a calendar one only on the
                dedicated ParlorWave Announcements calendar, as far as that
                calendar allows, to an administrator
    changes     (a calendar announcement ParlorWave may not change) where it
                is changed: "own_calendar" (a personal calendar: read only)
                or "calendar_not_writable" (the dedicated calendar does not
                allow it); absent otherwise

A scoped entry's `scope` also carries the speaker's `name` when Music
Assistant (or the entry itself) names it, so a screen never shows a queue id.

Beside the groups, the agenda carries `pending` -- every question the Request
Line is waiting on an answer to, with the answers a screen may offer (plan
UI-5) -- and `notices`: one plain sentence per entry that did not play, is
held back or has nothing to play (UI-6). A notice has a stable id, so a
screen can let a person dismiss it once; nothing here stores a dismissal.

Pure: plain data in, plain data out; the caller supplies the documents and
the clock. `gather()` is the one function that reads the stores.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable

import programming_calendar as PC

ON_NOW, COMING_UP, RESTING = "on_now", "coming_up", "resting"
DONE, MISSED, CANCELLED, PROBLEM = "done", "missed", "cancelled", "problem"
STATES = (ON_NOW, COMING_UP, RESTING, DONE, MISSED, CANCELLED, PROBLEM)
KINDS = ("announcement", "scheduled_song", "standing", "rest", "temporary", "request")
GROUPS = (ON_NOW, COMING_UP, RESTING, "recent", "problems")

#: how far ahead a recurring entry's next occurrence is looked for
LOOKAHEAD_DAYS = 370
#: finished entries stay in "recent" this long
RECENT = timedelta(hours=24)

_ANNOUNCEMENT_STATE = {"scheduled": COMING_UP, "committed": ON_NOW, "spent": DONE,
                       "expired": MISSED, "invalid": PROBLEM}
_ONE_SHOT_STATE = {PC.PENDING: COMING_UP, PC.PLACING: ON_NOW, PC.PLACED: ON_NOW,
                   PC.AIRED: DONE, PC.EXPIRED: MISSED, PC.CANCELLED: CANCELLED}


def _aware(value: Any, zone) -> datetime | None:
    """An instant from any ISO stamp the owners write; a naive one is the
    station's wall clock."""
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00")) if value else None
        except (TypeError, ValueError):
            dt = None
    if dt is None:
        return None
    return dt.replace(tzinfo=zone) if dt.tzinfo is None else dt


def _local(dt: datetime | None, zone) -> str | None:
    return None if dt is None else dt.astimezone(zone).isoformat(timespec="seconds")


def _entry(source: str, native_id: str, kind: str, **fields: Any) -> dict[str, Any]:
    base = {"id": f"{source}:{native_id}", "kind": kind, "source": source, "title": "",
            "said": None, "subject": None, "state": COMING_UP, "detail": None,
            "starts_at": None, "ends_at": None, "expires_at": None, "recurrence": None,
            "scope": None, "seasonal": False, "one_day": False, "changed_by": [], "note": None, "actions": []}
    base.update(fields)
    return base


def _do(action: str, *, admin: bool = False, confirm: bool = False) -> dict[str, Any]:
    return {"action": action, "admin": admin, "confirm": confirm}


def _subject(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    return {"kind": raw.get("kind"), "label": raw.get("label") or raw.get("key")}


# --- announcements ----------------------------------------------------------------------

def from_announcements(occurrences: Iterable[dict[str, Any]], *, now: datetime, zone,
                       late_air_minutes: int) -> list[dict[str, Any]]:
    """Calendar announcements. Their window is the announcements engine's
    own: from the event's start until the late-air limit."""
    out = []
    for occ in occurrences:
        typed = occ.get("source") == "request_line"
        if typed and occ.get("delivery") != "next":
            continue                             # ANNOUNCE NOW stays in its own history
        start = _aware(occ.get("start"), zone)
        state_word = str(occ.get("state") or "")
        state = _ANNOUNCEMENT_STATE.get(state_word.split(":")[0], PROBLEM)
        # a typed line waits for the next song change until its own deadline;
        # a calendar one from its start until the late-air limit
        limit = (_aware(occ.get("wait_until"), zone) if typed else None) or (
            start + timedelta(minutes=int(late_air_minutes)) if start else None)
        if state == COMING_UP and start and start <= now:
            state = ON_NOW                       # due, waiting for its boundary
        detail = state_word
        for key in ("waiting_reason", "expire_reason", "invalid_reason"):
            if occ.get(key):
                detail = f"{state_word} ({occ[key]})"
        if state_word == "expired" and occ.get("expire_reason") == "cancelled_by_listener":
            state = CANCELLED
        aired = _aware(occ.get("aired_at"), zone) if state == DONE else None
        waiting = state_word in ("scheduled", "invalid") and state in (COMING_UP, ON_NOW, PROBLEM)
        actions: list[dict[str, Any]] = []
        extra: dict[str, Any] = {}
        if typed:
            if waiting and state_word == "scheduled":
                actions = [_do("cancel"), _do("edit")]
        else:
            writes = occ.get("calendar_write")
            if not isinstance(writes, dict):
                extra["changes"] = "own_calendar"
            else:
                if waiting and writes.get("delete"):
                    actions.append(_do("cancel", admin=True, confirm=True))
                if waiting and writes.get("update"):
                    actions.append(_do("edit", admin=True, confirm=True))
                if not (writes.get("delete") or writes.get("update")):
                    extra["changes"] = "calendar_not_writable"
        out.append(_entry(
            "announcements", str(occ.get("id")), "announcement",
            title=str(occ.get("payload") or "")[:120], state=state, detail=detail,
            starts_at=_local(start, zone), ends_at=_local(limit, zone),
            expires_at=_local(limit, zone), _at=start,
            _ended=aired or limit, via="request_line" if typed else "calendar",
            scope={"queue_id": occ["queue_id"]} if typed and occ.get("queue_id") else None,
            **({"aired_at": _local(aired, zone)} if aired else {}), **extra, actions=actions,
            changed_by=["request_line"] if typed else ["home_assistant_calendar"]))
    return out


# --- the programming calendar -----------------------------------------------------------

def _next_occurrence(entry: dict[str, Any], now: datetime) -> tuple[datetime, datetime] | None:
    """The first occurrence of a policy that has not ended at `now`."""
    try:
        zone = PC.ZoneInfo(entry["tz"])
        sched = entry["schedule"]
        day = max(now.astimezone(zone).date() - timedelta(days=1),
                  date.fromisoformat(sched["date_start"]))
        last = date.fromisoformat(sched["date_end"]) if sched.get("date_end") else None
    except (KeyError, TypeError, ValueError):
        return None
    for _ in range(LOOKAHEAD_DAYS + 2):
        if last and day > last:
            return None
        window = PC.occurrence_window(entry, day)
        if window and window[1] > now:
            return window
        day += timedelta(days=1)
    return None


def _policy_end(entry: dict[str, Any]) -> datetime | None:
    """When a dated policy stops existing as programming: the end of its
    last scheduled day's window. None = until cancelled."""
    sched = entry.get("schedule") or {}
    if not sched.get("date_end"):
        return None
    day = date.fromisoformat(sched["date_end"])
    for _ in range(8):                           # the last scheduled day on or before it
        window = PC.occurrence_window(entry, day)
        if window:
            return window[1]
        day -= timedelta(days=1)
    return None


def _scope(entry: dict[str, Any]) -> Any:
    if entry.get("queue_id"):
        return {"queue_id": entry["queue_id"]}
    return "all_stations" if entry.get("scope") == PC.ALL_STATIONS else None


def from_calendar(doc: dict[str, Any], *, now: datetime, zone,
                  standing: Iterable[dict[str, Any]] = (),
                  station_names: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """One-shots, standing policies and rests. `standing` is
    programming_calendar.standing_status() for the playing station, when
    there is one: it supplies the owner's own word for a policy in force
    (projected, shadowed_by, capacity_deferred, ...). `station_names`
    {queue id: speaker name}: a read-back names the speaker, never its id."""
    words = {row["id"]: row for row in standing}
    names = station_names or {}
    out = []
    for entry in (doc.get("entries") or {}).values():
        if entry.get("queue_id") and not entry.get("station_name") and names.get(entry["queue_id"]):
            entry = {**entry, "station_name": names[entry["queue_id"]]}
        kind, status = entry.get("kind"), entry.get("status")
        ended = _aware(entry.get("cancelled_at") or entry.get("updated_at"), zone)
        if kind == "one_shot":
            ledger = PC.state_of(doc, entry["id"])
            word = ledger.get("state", PC.PENDING)
            try:
                lo, hi = PC.window(entry)
                at = PC.one_shot_instant(entry)
            except (KeyError, TypeError, ValueError):
                out.append(_entry("calendar", entry.get("id", "?"), "scheduled_song",
                                  state=PROBLEM, detail="unreadable entry"))
                continue
            state = CANCELLED if status == "cancelled" else _ONE_SHOT_STATE.get(word, PROBLEM)
            if state == COMING_UP and lo <= now:
                state = ON_NOW if now <= hi else MISSED
            subject = _subject(entry.get("subject"))
            out.append(_entry(
                "calendar", entry["id"], "scheduled_song",
                title=str((subject or {}).get("label") or "a song"), subject=subject,
                said=entry.get("said"), state=state,
                detail=word + (f" ({ledger['reason']})" if ledger.get("reason") else ""),
                starts_at=_local(at, zone), ends_at=_local(hi, zone), expires_at=_local(hi, zone),
                scope=_scope(entry), changed_by=["request_line"],
                actions=[_do("cancel")] if state in (COMING_UP, ON_NOW) else [],
                created_by=entry.get("created_by"), _at=at, _window=(lo, hi),
                **({"aired_at": _local(_aware(ledger.get("aired_at"), zone), zone)}
                   if state == DONE and ledger.get("aired_at") else {}),
                _ended=_aware(ledger.get("aired_at") or ledger.get("at"), zone) or hi))
        elif kind == "policy":
            subject = _subject(entry.get("subject"))
            sched = entry.get("schedule") or {}
            try:
                said = PC.read_back(entry)
                end = _policy_end(entry)
                window = _next_occurrence(entry, now) if status == "active" else None
            except (KeyError, TypeError, ValueError):
                out.append(_entry("calendar", entry.get("id", "?"), "standing",
                                  state=PROBLEM, detail="unreadable entry"))
                continue
            row = words.get(entry["id"]) or {}
            resting = PC.suspended_by(doc, entry["id"], now) if status == "active" else None
            if status == "cancelled":
                state, detail = CANCELLED, "cancelled"
            elif window is None:
                state, detail = DONE, "ended"
            elif window[0] <= now:
                state = RESTING if resting or row.get("state") == "suspended" else ON_NOW
                detail = row.get("state") or ("suspended" if resting else "in its hours")
            else:
                state, detail = COMING_UP, "scheduled"
            # a keep-out on every station is lifted only by an administrator
            # who confirms (Owner 12-01); a rest of everything is ended as
            # one entry (its own row), never policy by policy
            keep_out = entry.get("scope") == PC.ALL_STATIONS and entry.get("mode") == "avoid"
            actions = []
            # "Rest tonight" only where tonight's rest would touch it: on now,
            # or starting before the rest would end anyway (the next 04:00).
            # A Saturday entry seen on a Tuesday is not offered it (12-08).
            if state == ON_NOW or (state == COMING_UP and window is not None and window[0] < (
                    PC._next_rest_end(now.astimezone(PC.ZoneInfo(entry["tz"]))))):
                actions.append(_do("rest", admin=keep_out, confirm=keep_out))
            elif state == RESTING and resting and resting.get("target") != PC.ALL:
                actions.append(_do("resume"))
            if state in (ON_NOW, COMING_UP, RESTING):
                actions.append(_do("cancel", admin=True, confirm=True))
            out.append(_entry(
                "calendar", entry["id"], "standing",
                title=str((subject or {}).get("label") or ""), subject=subject, said=said,
                state=state, detail=detail,
                starts_at=_local(window[0], zone) if window else None,
                ends_at=_local(window[1], zone) if window else None,
                expires_at=_local(end, zone),
                recurrence={k: sched.get(k) for k in
                            ("weekdays", "time_start", "time_end", "date_start", "date_end")},
                scope=_scope(entry), seasonal=bool(sched.get("date_end")),
                one_day=bool(sched.get("date_end")) and sched.get("date_end") == sched.get("date_start"),
                changed_by=["admin_service", "request_line"], actions=actions,
                mode=entry.get("mode"), created_by=entry.get("created_by"),
                resting_until=_local(_aware((resting or {}).get("end_utc"), zone), zone),
                _at=window[0] if window else None, _ended=end or ended))
        elif kind == "suspension":
            start, end = _aware(entry.get("start_utc"), zone), _aware(entry.get("end_utc"), zone)
            if not start or not end:
                continue
            if status != "active":
                state = CANCELLED
            else:
                state = DONE if end <= now else RESTING if start <= now else COMING_UP
            target = entry.get("target")
            out.append(_entry(
                "calendar", entry["id"], "rest",
                title="Back to normal" if target == PC.ALL else "A rest",
                state=state, detail=entry.get("reason") or "rest",
                starts_at=_local(start, zone), ends_at=_local(end, zone),
                expires_at=_local(end, zone), rests=None if target == PC.ALL else f"calendar:{target}",
                changed_by=["request_line", "admin_service"], _at=start,
                actions=[_do("resume")] if state in (RESTING, COMING_UP) else [],
                _ended=ended if state == CANCELLED else end))
    return out


# --- the listener's own program on a queue ----------------------------------------------

def from_program(program: dict[str, Any], *, now: datetime, zone) -> list[dict[str, Any]]:
    """A queue's temporary mix (mix_api.program_view): the artist, genre and
    era preferences a listener asked for through the Request Line for this
    session, each until it ends by itself. Standing overlay rows
    the calendar projects into the executor never appear here: they are the
    calendar's own entries."""
    out = []
    scope = {"queue_id": program.get("queue_id")}
    for pref in program.get("prefs") or ():
        if PC.policy_of(pref.get("id")):
            continue
        end = _aware(pref.get("expires_at"), zone)
        out.append(_entry(
            "mix", f"{program.get('queue_id')}/{pref.get('id')}", "temporary",
            title=str(pref.get("label") or pref.get("subject") or ""),
            subject={"kind": pref.get("kind"), "label": pref.get("subject")},
            state=DONE if end and end <= now else ON_NOW, detail=pref.get("mode"),
            ends_at=_local(end, zone), expires_at=_local(end, zone), scope=scope,
            actions=[] if end and end <= now else [_do("cancel")],
            changed_by=["request_line"], _ended=end))
    # A listener's play-next request is the queue's, not the agenda's (Owner
    # 12-06): it is never listed here. A song asked for AT a time is the
    # calendar's scheduled song, listed from the calendar.
    return out


# --- the join ---------------------------------------------------------------------------

def _meet(entries: list[dict[str, Any]]) -> None:
    """An announcement due inside a scheduled song's window goes first (plan
    section 4.3.5). Said on both rows; nothing is reordered here."""
    songs = [e for e in entries if e["kind"] == "scheduled_song" and e["state"] in (COMING_UP, ON_NOW)]
    asks = [e for e in entries if e["kind"] == "announcement" and e["state"] in (COMING_UP, ON_NOW)]
    for song in songs:
        lo, hi = song["_window"]
        for ask in asks:
            if ask.get("_at") and lo <= ask["_at"] <= hi:
                song["note"] = "An announcement is due at the same time and goes first."
                song["after"] = ask["id"]
                ask["note"] = "A scheduled song is due at the same time and follows it."


def _name_scopes(entries: list[dict[str, Any]], names: dict[str, str],
                 calendar_doc: dict[str, Any] | None) -> None:
    """Put the speaker's name beside every queue id a row is scoped to: Music
    Assistant's name first, else the name the entry was given."""
    given = {}
    for e in ((calendar_doc or {}).get("entries") or {}).values():
        if e.get("queue_id") and e.get("station_name"):
            given.setdefault(e["queue_id"], e["station_name"])
    for e in entries:
        sc = e.get("scope")
        if isinstance(sc, dict) and sc.get("queue_id"):
            name = names.get(sc["queue_id"]) or given.get(sc["queue_id"])
            if name:
                e["scope"] = {**sc, "name": str(name)[:60]}


#: The plain reason a scheduled song did not play (the ledger's word).
_MISSED_WHY = {
    "station_off": "the radio was off", "player_paused": "the radio was paused",
    "no_boundary": "no song change came in time",
    "missed_while_down": "ParlorWave Radio was not running",
    "not_placed": "it could not be put in line", "window_missed": "it could not be placed in time",
    "queued_not_aired": "playback stopped before it played",
    "ambiguous_station": "two stations were playing at once",
    "station_not_playing": "the radio was not playing",
}
#: A standing entry held back, or with nothing to play, said once.
_HELD = {"capacity_deferred": ("deferred", "is waiting for room in the line-up"),
         "shadowed_by": ("deferred", "is waiting behind other programming"),
         "pool_exhausted": ("shortfall", "has nothing left to play right now")}


def _clock_words(iso: str | None) -> str:
    """ "9:05 PM" from a station-local stamp, or ""."""
    try:
        t = datetime.fromisoformat(str(iso))
    except (TypeError, ValueError):
        return ""
    return t.strftime("%I:%M %p").lstrip("0")


def notices(groups: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """UI-6: one notice per entry that did not play or air, is held back, or
    has nothing to play -- a plain sentence and a stable id (the entry's id,
    what happened and when), so the same event is never shown twice once a
    person has dismissed it, and a new one is."""
    out = []
    for e in groups.get("recent", []):
        if e.get("state") != MISSED:
            continue
        title = e.get("title") or ""
        when = _clock_words(e.get("starts_at"))
        if e["kind"] == "scheduled_song":
            why = _MISSED_WHY.get((str(e.get("detail") or "").rpartition("(")[2]).rstrip(")"), "")
            text = (f"{title} didn't play" + (f" at {when}" if when else "")
                    + (f": {why}." if why else "."))
        elif e["kind"] == "announcement":
            text = "An announcement" + (f" due at {when}" if when else "") + " didn't air."
        else:
            text = f"{title} didn't happen" + (f" at {when}" if when else "") + "."
        out.append({"id": f"{e['id']}|missed|{e.get('starts_at') or ''}", "entry": e["id"],
                    "kind": "missed", "text": text})
    for e in groups.get(ON_NOW, []):
        held = _HELD.get(str(e.get("detail") or ""))
        if e.get("kind") == "standing" and held:
            out.append({"id": f"{e['id']}|{held[0]}|{e.get('starts_at') or ''}", "entry": e["id"],
                        "kind": held[0],
                        "text": f"The standing {e.get('title') or 'programming'} {held[1]}."})
    return out


def agenda(*, now: datetime, zone, calendar_doc: dict[str, Any] | None = None,
           standing: Iterable[dict[str, Any]] = (), announcements: Iterable[dict[str, Any]] = (),
           late_air_minutes: int = 40, programs: Iterable[dict[str, Any]] = (),
           sources: dict[str, str] | None = None, station_names: dict[str, str] | None = None,
           pending: Iterable[dict[str, Any]] = (), music: dict[str, Any] | None = None
           ) -> dict[str, Any]:
    """Everything planned, grouped: on_now, coming_up (soonest first),
    resting, recent (finished in the last 24 hours, newest first) and
    problems. `sources` says which owners were readable ("on", "off",
    "unreadable"): an owner that could not be read contributes nothing and
    is named, never guessed at."""
    entries: list[dict[str, Any]] = []
    entries += from_announcements(announcements, now=now, zone=zone, late_air_minutes=late_air_minutes)
    if calendar_doc:
        entries += from_calendar(calendar_doc, now=now, zone=zone, standing=standing,
                                 station_names=station_names)
    for program in programs:
        entries += from_program(program, now=now, zone=zone)
    _name_scopes(entries, station_names or {}, calendar_doc)
    _meet(entries)
    _under_source(entries, music)
    groups: dict[str, list[dict[str, Any]]] = {name: [] for name in GROUPS}
    far = datetime.max.replace(tzinfo=timezone.utc)
    for e in entries:
        if e["state"] in (ON_NOW, COMING_UP, RESTING):
            groups[e["state"]].append(e)
        elif e["state"] == PROBLEM:
            groups["problems"].append(e)
        elif e.get("_ended") and now - RECENT <= e["_ended"] <= now + timedelta(minutes=1):
            groups["recent"].append(e)
    groups[COMING_UP].sort(key=lambda e: (e.get("_at") or far, e["id"]))
    groups[ON_NOW].sort(key=lambda e: (KINDS.index(e["kind"]), e["id"]))
    groups[RESTING].sort(key=lambda e: e["id"])
    groups["recent"].sort(key=lambda e: e["_ended"], reverse=True)
    public = {name: [{k: v for k, v in e.items() if not k.startswith("_")} for e in rows]
              for name, rows in groups.items()}
    asks = [{"door": q.get("door"), "kind": q.get("kind"), "question": q.get("question"),
             "choices": list(q.get("choices") or []),
             "expires_at": _local(q.get("expires"), zone)} for q in pending]
    out = {"ok": True, "now": _local(now, zone), "sources": dict(sources or {}),
           "counts": {name: len(rows) for name, rows in public.items()}, **public,
           "pending": asks, "notices": notices(public)}
    if music and music.get("programming"):
        out["music"] = {k: music.get(k) for k in ("queue_id", "programming", "keeps_next")}
    return out


#: The kinds that put the station's own songs in between the music: under a
#: service's station they go in between ITS songs (MA 2.11.0rc3+ keeps a
#: finite song sent next on a dynamic queue), or wait (older MA rebuilds the
#: station around it). Announcements and News air under any source.
_SONG_KINDS = ("standing", "temporary", "request", "scheduled_song")
_SERVICE_SOURCES = ("service_station", "service_playlist", "station")


def _under_source(entries: list[dict[str, Any]], music: dict[str, Any] | None) -> None:
    """What's Planned says how a song-adding entry runs under the music
    source now playing: `under_source` "active"
    (its songs go in between the service's) or "incompatible" (they wait:
    this Music Assistant rebuilds the station around anything added), with
    the sentence that says so. Local radio: nothing is added. Never moves
    an entry between groups -- the source is a fact about now, not about
    the entry."""
    prog = (music or {}).get("programming") or {}
    if prog.get("kind") not in _SERVICE_SOURCES:
        return
    where = prog.get("label") or "this station"
    keeps = (music or {}).get("keeps_next") is True
    for e in entries:
        if e.get("kind") not in _SONG_KINDS or e.get("state") not in (ON_NOW, COMING_UP):
            continue
        if keeps:
            e["under_source"] = "active"
            e["source_note"] = f"While {where} plays, its songs go in between the station's own."
        else:
            e["under_source"] = "incompatible"
            e["source_note"] = (f"Waits while {where} plays: this Music Assistant version rebuilds "
                                "the station around anything added.")


def gather(now: datetime | None = None, *, calendar_store=None, mix_store=None) -> dict[str, Any]:
    """Read the owners and join them. READ ONLY: every read is the owner's
    own reader, and an owner that fails is reported in `sources`.
    `calendar_store` / `mix_store`: the stores a door was handed (the mix
    door's own, so its answer and its changes read the same files)."""
    import announcements
    import dj_context
    import mix_api

    now = now or mix_api.station_clock()
    zone = dj_context.station_zone()
    if now is None or zone is None:
        return {"ok": False, "reason": "no_station_clock",
                "message": "Waiting for the house clock."}
    sources: dict[str, str] = {}
    occurrences: list[dict[str, Any]] = []
    late = 40
    try:
        snap = announcements.agenda_snapshot()
        late = int(snap.get("late_air_minutes") or late)
        occurrences = list(snap.get("occurrences") or [])
        sources["announcements"] = ("unreadable" if snap.get("store_problem")
                                    else "on" if snap.get("enabled") else "off")
    except Exception:  # noqa: BLE001 -- a view never takes the station down
        sources["announcements"] = "unreadable"
    names: dict[str, str] = {}
    try:
        import ma_queue
        names = {p["player_id"]: p["name"] for p in ma_queue.list_players()
                 if p.get("player_id") and p.get("name") and p["name"] != p["player_id"]}
    except Exception:  # noqa: BLE001 -- unnamed speakers fall back to the entry's own name
        names = {}
    pending: list[dict[str, Any]] = []
    try:
        import programming_intent
        pending = programming_intent.pending_questions(now)
    except Exception:  # noqa: BLE001
        pending = []
    doc, standing = None, []
    if PC.enabled():
        try:
            doc = (calendar_store or mix_api.calendar()).read()
            sources["calendar"] = "on"
        except PC.StoreUnavailable:
            sources["calendar"] = "unreadable"
    else:
        sources["calendar"] = "off"
    programs = []
    try:
        store = mix_store or mix_api.store()
        for queue_id in sorted(store._read()):
            view = mix_api.program_view(queue_id, now, store)
            if view:
                programs.append(view)
        sources["mix"] = "on"
    except Exception:  # noqa: BLE001
        sources["mix"] = "unreadable"
    if doc:
        try:
            tgt = mix_api._target(None)
            if tgt.get("ok"):
                standing = PC.standing_status(
                    doc, now, (mix_store or mix_api.store()).get(tgt["queue_id"]), playing=True)
        except Exception:  # noqa: BLE001 -- the owner's word is optional detail
            standing = []
    music = None
    try:
        tgt = mix_api._target(None)
        if tgt.get("ok") and tgt.get("queue_id"):
            import ma_queue
            import now_playing
            import provider_music as PM
            music = {"queue_id": tgt["queue_id"],
                     "programming": now_playing.programming_of(ma_queue.raw_queue(tgt["queue_id"]) or {}),
                     "keeps_next": bool(PM.finite_next_kept_on_dynamic())}
    except Exception:  # noqa: BLE001 -- the source is optional detail
        music = None
    return agenda(now=now, zone=zone, calendar_doc=doc, standing=standing,
                  announcements=occurrences, late_air_minutes=late, programs=programs,
                  sources=sources, station_names=names, pending=pending, music=music)
