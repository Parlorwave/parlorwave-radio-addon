"""Station Sign-On & Welcome Back: the first two breaks after a listener
comes back.

After SIGN_ON_IDLE_S (one hour) with nothing playing, resumed playback is a
new listening session, and its first two DJ breaks re-establish the
station: who it is, the time and the day, the weather now and the day's
forecast, and what is left on today's calendar. The first break opens
with a welcome; the calendar spreads across both (calendar_choice: every
entry left today is covered -- the soonest named first, the nearest few
by name, the rest as a count). They are short radio breaks between two
songs, never a morning report: the next song's introduction stays the
last thing said.

Nothing here is a new pipeline. The obligations ride the existing ledger
(required_hosting: SIGN_ON for the welcome, STATION_TIME / WEATHER /
FORECAST / CALENDAR for the rest), so the floor completes or takes a draft
that falls short exactly as it does for any required hosting.

GENUINE INACTIVITY is measured from what the sessions database already
records, read only (`last_heard`): the latest moment any ParlorWave
session was heard playing -- a session's last observed progress, held back
to the moment it was paused when a pause followed its last start or
resume, and carried on to the end of a track still in progress. A pause,
a track change, an announcement that pauses the queue, News, a queue
refill, a hand-over to another speaker or a restart all leave that moment
minutes old, so none of them opens a sign-on. A restart reads the same
database, never the process's uptime. Nothing is written while the
station plays: the only write is the record of a sign-on opening.

The SIGN-ON RECORD is one meta row ({opened_at, idle_s, queue_id,
session_id}). Its budget is counted from break telemetry, the way the
service ledger credits airings: a break counts only once it has COMPLETED
on air uncut and its words carried the welcome it owed; a revoked, failed,
missed or cut-short break leaves the welcome owed. Whatever started the
break -- the schedule or a manual Talk Now the built-in host writes --
the aired row is what counts, never the trigger.
It lapses after SIGN_ON_BREAKS aired breaks, SIGN_ON_WINDOW_S after it
opened, or when a later hour of quiet opens a new one.

Fact and story history are never reset here, and News is never touched.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta
from typing import Any

import service_clock

logger = logging.getLogger("musicbrain")

#: How long nothing must have played before playback is a new listening
#: session (Owner: one hour, not four).
SIGN_ON_IDLE_S = float(os.environ.get("DJ_SIGN_ON_IDLE_MIN", "60")) * 60.0
#: How many aired breaks a sign-on shapes.
SIGN_ON_BREAKS = 2
#: A welcome that has not aired within this long after it opened is stale
#: (DJ speech was off, nothing could host): the station hosts normally.
SIGN_ON_WINDOW_S = 90 * 60
#: The extra words a welcome-back break may use, at most: the welcome, an
#: owed forecast and the calendar entries it names. A named entry that
#: would go past it waits for the next welcome-back break, or -- on the
#: last one -- joins the count.
SIGN_ON_ROOM_MAX = 50
#: Calendar coverage (Owner 12-04): at most this many of today's remaining
#: entries are NAMED in one welcome-back break (the soonest leads). The
#: first break names about half of what is left (at least one), the last
#: names what it can and gives the rest as a count ("and two more on your
#: calendar today") -- a DJ break, never a calendar report.
SIGN_ON_CAL_NAMED = 3
#: What one named calendar entry adds to the break besides its title:
#: the lead entry its own sentence, each further one its time and a joint.
_CAL_LEAD_WORDS = 6
_CAL_MORE_WORDS = 4
#: The words the count of the rest adds ("Plus two more on your calendar
#: today.").
_CAL_REST_WORDS = 7
#: Optional enrichment a welcome-back break sheds (its history is untouched).
SHED_KEYS = ("knowledge_facts", "knowledge_reference", "album_run",
             "album_sequence", "ending_track_character",
             "next_track_character", "transition_character",
             "semantic_reason", "semantic_themes", "semantic_tone")

META_KEY = "station_sign_on"
#: The other sessions read for evidence, newest progress first.
_SESSIONS_READ = 8
_EVENTS_READ = 20


def _dt(value: Any) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value)) if value else None
    except (TypeError, ValueError):
        return None
    if dt is not None and dt.tzinfo is not None:
        dt = service_clock.to_legacy(dt)
    return dt


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _age_s(then: datetime | None, now: datetime) -> float | None:
    """The certain (minimum) seconds since `then`: across a repeated hour
    the shorter reading, so a clock change never manufactures an hour."""
    b = service_clock.age_bounds(then, now) if then is not None else None
    return b[0] if b is not None else None


def _connect(db_path=None):
    import playback
    return playback._connect(db_path)


# --- genuine inactivity ------------------------------------------------------

def _heard(row: dict[str, Any], events: list[tuple[str, str]],
           now: datetime) -> datetime | None:
    """When ONE session was last heard playing, or None (it never played).

    `events` are its track_start / resumed / paused rows before `now`,
    newest first. Its last progress is the base; a pause after the last
    start or resume holds it at the pause (a resolution later -- a stop, a
    replacement -- restamps progress, but nothing played after the pause);
    a track still in progress on an active session played on to its
    natural end, and with no duration to measure that by, it is taken as
    still playing (never a sign-on from missing evidence)."""
    on = pause = None
    for at, kind in events:
        if kind == "paused":
            pause = at                       # the first pause after `on`
        else:
            on = at
            break
    stamp = _dt(row.get("last_progress_at"))
    playing = row.get("current_seq") is not None
    if on is None and pause is None and not playing:
        return None                          # born, never played
    if stamp is None:
        stamp = _dt(on) or _dt(pause)
    if stamp is None:
        return None
    if row.get("paused_at"):
        paused = _dt(row["paused_at"])
        return min(stamp, paused) if paused else stamp
    if pause is not None and _dt(pause) is not None:
        return min(stamp, _dt(pause))
    if playing and row.get("status", "active") == "active":
        try:
            left = float(row["last_duration"]) - float(row.get("last_position") or 0)
        except (KeyError, TypeError, ValueError):
            return now                       # unknown length: still playing
        return min(now, stamp + timedelta(seconds=max(0.0, left)))
    return stamp


def _events(c, session_id: str, now: datetime) -> list[tuple[str, str]]:
    return [(r[0], r[1]) for r in c.execute(
        "SELECT at, kind FROM session_events WHERE session_id = ? AND kind IN "
        "('track_start', 'resumed', 'paused') AND at < ? "
        "ORDER BY id DESC LIMIT ?", (session_id, _iso(now), _EVENTS_READ))]


def last_heard(session: dict[str, Any] | None, now: datetime,
               db_path=None) -> datetime | None:
    """The latest moment any ParlorWave session was heard playing BEFORE this
    observation, or None when there is no such evidence. `session` is the
    observed session as it stood before the event was applied (its own
    progress stamp is not yet this event's). Read only."""
    cur = dict(session or {})
    sid = str(cur.get("session_id") or "")
    best: datetime | None = None
    c = _connect(db_path)
    try:
        if sid:
            best = _heard(cur, _events(c, sid, now), now)
        cols = ("session_id", "status", "last_progress_at", "paused_at",
                "current_seq", "last_position", "last_duration")
        rows = c.execute(
            f"SELECT {', '.join(cols)} FROM sessions WHERE session_id != ? "
            "AND last_progress_at IS NOT NULL "
            "ORDER BY last_progress_at DESC LIMIT ?",
            (sid, _SESSIONS_READ)).fetchall()
        for r in rows:
            row = dict(zip(cols, r))
            h = _heard(row, _events(c, row["session_id"], now), now)
            if h is not None and (best is None or h > best):
                best = h
    finally:
        c.close()
    return best


def _continuous(session: dict[str, Any], now: datetime) -> bool:
    """The observed session itself proves recent listening: a track in
    progress, not paused, progress inside the hour. No database read."""
    if session.get("paused_at") or session.get("current_seq") is None:
        return False
    age = _age_s(_dt(session.get("last_progress_at")), now)
    return age is not None and age < SIGN_ON_IDLE_S


def load(db_path=None) -> dict[str, Any] | None:
    try:
        c = _connect(db_path)
        try:
            row = c.execute("SELECT value FROM meta WHERE key = ?",
                            (META_KEY,)).fetchone()
        finally:
            c.close()
        rec = json.loads(row[0]) if row else None
        return rec if isinstance(rec, dict) and rec.get("opened_at") else None
    except Exception:  # noqa: BLE001 - unreadable: no sign-on
        return None


def observe(session: dict[str, Any] | None, queue_id: str, now: datetime,
            db_path=None) -> dict[str, Any] | None:
    """Music was just heard on `session` (a music track started, playback
    advanced, or a pause ended). Opens a sign-on -- one meta write -- when
    nothing had played for SIGN_ON_IDLE_S before it, and returns the new
    record; else None. A station with no evidence of earlier listening at
    all (a fresh install) opens nothing: there is nothing to come back to.
    Never raises."""
    try:
        snap = dict(session or {})
        if _continuous(snap, now):
            return None
        heard = last_heard(snap, now, db_path)
        rec = load(db_path)
        if heard is None:
            # every session purged (long gone): an earlier sign-on is the
            # evidence that this station was listened to before
            heard = _dt((rec or {}).get("opened_at"))
            if heard is None:
                return None
        elif rec and (_dt(rec["opened_at"]) or heard) >= heard:
            return None                      # this quiet already opened one
        idle = _age_s(heard, now)
        if idle is None or idle < SIGN_ON_IDLE_S:
            return None
        new = {"opened_at": _iso(now), "idle_s": int(idle),
               "queue_id": str(queue_id or ""),
               "session_id": str(snap.get("session_id") or "")}
        c = _connect(db_path)
        try:
            c.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                      (META_KEY, json.dumps(new)))
            c.commit()
        finally:
            c.close()
        logger.info("station sign-on opened: %d min without listening, queue %s",
                    int(idle // 60), queue_id)
        return new
    except Exception:  # noqa: BLE001 - a welcome is never worth a lost event
        logger.warning("station sign-on observation failed (ignored)",
                       exc_info=True)
        return None


# --- the open sign-on ---------------------------------------------------------

def _aired(rec: dict[str, Any], db_path=None) -> list[dict[str, Any]]:
    """The sign-on breaks of THIS sign-on that completed on air uncut, from
    break telemetry (a coverage verdict means not heard, as in the service
    ledger), and whose words carried the welcome they owed: a break bound
    to the welcome whose aired words did not say it (`welcomed` false)
    spends nothing. Counted by delivery, never by what started the break."""
    c = _connect(db_path)
    try:
        rows = c.execute(
            "SELECT telemetry FROM dj_breaks WHERE state = 'completed' "
            "AND telemetry LIKE ? ORDER BY rowid DESC LIMIT 20",
            ('%"sign_on"%',)).fetchall()
    finally:
        c.close()
    out = []
    for (raw,) in rows:
        try:
            tel = json.loads(raw or "{}")
        except (TypeError, ValueError):
            continue
        so = tel.get("sign_on") if isinstance(tel, dict) else None
        if not isinstance(so, dict) or so.get("opened_at") != rec["opened_at"]:
            continue
        if (tel.get("coverage") or {}).get("verdict"):
            continue
        if so.get("welcomed") is False:
            continue                         # owed the welcome, did not say it
        out.append(so)
    return out


def current(now: datetime, db_path=None) -> dict[str, Any] | None:
    """The open sign-on this break belongs to, or None: {opened_at, idle_s,
    queue_id, session_id, n (1 or 2: which sign-on break this is),
    calendar_said [event ids this welcome session already aired]}. Never
    raises."""
    try:
        rec = load(db_path)
        if not rec:
            return None
        age = _age_s(_dt(rec["opened_at"]), now)
        if age is None or age < -60 or age > SIGN_ON_WINDOW_S:
            return None
        aired = _aired(rec, db_path)
        if len(aired) >= SIGN_ON_BREAKS:
            return None
        said: list[str] = []
        for a in aired:
            for cid in list(a.get("calendar_ids") or ()) + [a.get("calendar_id")]:
                if cid and str(cid) not in said:
                    said.append(str(cid))
        return {**rec, "n": len(aired) + 1, "calendar_said": said}
    except Exception:  # noqa: BLE001
        logger.warning("station sign-on read failed (ordinary break)",
                       exc_info=True)
        return None


def first_target(now: datetime, db_path=None) -> datetime | None:
    """When the FIRST welcome-back break may air: the moment the sign-on
    opened, i.e. the first boundary after playback resumed. None when no
    first welcome is owed (ordinary cadence)."""
    rec = current(now, db_path)
    if not rec or rec["n"] != 1:
        return None
    return _dt(rec["opened_at"])


def fresh_ledger(state: dict[str, Any], rec: dict[str, Any] | None
                 ) -> dict[str, Any]:
    """The service ledger as THIS listening session heard it: an airing from
    before the sign-on opened was not heard by the listener coming back, so
    the clock, the weather and the forecast are judged from the sign-on on
    (their gaps reopen at once; the readings record stays whole)."""
    if not rec:
        return state
    opened = _dt(rec.get("opened_at"))
    if opened is None:
        return state
    out = dict(state or {})
    for key, sig in (("clock_at", None), ("weather_at", "weather_sig")):
        ts = out.get(key)
        if ts is None or ts < opened:
            out[key] = None
            if sig:
                out[sig] = None
    for key in ("forecast", "forecast_sessions"):
        out[key] = [row for row in (out.get(key) or [])
                    if row and row[0] is not None and row[0] >= opened]
    return out


def owe(service: dict[str, Any], fresh: dict[str, Any]) -> None:
    """After service_presence.apply on the fresh ledger: what the listener
    has not heard since the sign-on is OWED, whatever the word budget --
    the reading (weather_overdue: due() requires it) and the forecast the
    policy chose (forecast_owed). Only what apply offered: never invented."""
    if service.get("weather_due") and service.get("current_weather") and \
            fresh.get("weather_at") is None:
        service["weather_overdue"] = True
    if service.get("weather_forecast") and not fresh.get("forecast"):
        service["forecast_owed"] = True


def calendar_choice(rec: dict[str, Any] | None, dj_settings: dict[str, Any],
                    now: datetime, event: dict[str, Any] | None,
                    marks: dict[str, Any] | None
                    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None,
                               list[dict[str, Any]], int]:
    """(lead, marks, more, rest): the calendar this welcome-back break
    carries. Every relevant entry left today is covered across the welcome
    session (Owner 12-04), soonest first:

      * `lead` -- the soonest of today's remaining entries not yet said in
        this welcome session (the break's `calendar_event`);
      * `more` -- the next ones by name, so that the break names at most
        SIGN_ON_CAL_NAMED: about half of what is left on the first break
        (the rest wait for the second), all it can on the last;
      * `rest` -- on the last break only, how many remain beyond those,
        said as a count.

    A sign-on mention spends NO timing band -- even when the entry sits in
    one right now -- so the ordinary reminders closer to its time still
    fire; an all-day entry, which has no later reminder, is marked as
    mentioned once its words air (`more_marks` for the named ones after
    the lead). An all-day entry already mentioned earlier today is eligible
    again in a NEW welcome session (dj_context.calendar_today, `again`),
    once per session. An ordinary band entry stays the lead (with its mark)
    only when it is sooner than anything left today (an entry after
    midnight). An entry this welcome session already said is not repeated
    inside it (its band stays open). Selection, privacy and eligibility are
    calendar_today's and calendar_packet's, unchanged."""
    if not rec:
        return event, marks, [], 0
    import dj_context
    said = set(rec.get("calendar_said") or ())
    if isinstance(event, dict) and event.get("id") in said:
        event, marks = None, None
    picks = dj_context.calendar_today(dj_settings, now, exclude=said,
                                      again=True)
    if not picks:
        return event, marks, [], 0
    if isinstance(event, dict) and event.get("id") != picks[0]["id"] \
            and _sooner(event, picks[0]):
        lead, lead_marks = event, marks
        picks = [c for c in picks if c["id"] != event.get("id")]
    else:
        lead = picks.pop(0)
        key = lead.pop("_key")
        lead_marks = ({"calendar": {key: lead["timing_band"]}}
                      if lead.get("all_day") else None)
    total = 1 + len(picks)
    last = int(rec.get("n") or 1) >= SIGN_ON_BREAKS
    named = min(SIGN_ON_CAL_NAMED, total if last else (total + 1) // 2)
    more = picks[:named - 1]
    rest = total - named if last else 0
    return lead, lead_marks, more, rest


def _sooner(a: dict[str, Any], b: dict[str, Any]) -> bool:
    if a.get("all_day"):
        return bool(b.get("all_day"))
    if b.get("all_day"):
        return True
    try:
        return int(a.get("minutes_until")) <= int(b.get("minutes_until"))
    except (TypeError, ValueError):
        return False


def bind(context: dict[str, Any], rec: dict[str, Any],
         local: datetime | None) -> None:
    """Put the sign-on on the render context: for the first break, the
    welcome (greeting for the daypart, station, day) and its sentence --
    worded per welcome session (deterministic_writer.sign_on_line, seeded
    by when the session opened); for any break, the calendar entries named
    after the lead and the count of the rest (calendar_choice)."""
    import deterministic_writer
    info: dict[str, Any] = {"n": int(rec["n"]), "opened_at": rec["opened_at"]}
    if rec["n"] == 1:
        import dj_context
        daypart = context.get("daypart") or (
            dj_context._daypart(local.hour) if local is not None else "")
        weekday = local.strftime("%A") if local is not None else ""
        station = str(context.get("station_name") or "").strip()
        if station:
            key = str(rec.get("opened_at") or "")
            info.update(
                greeting=deterministic_writer.sign_on_greeting(daypart, key),
                daypart=str(daypart or ""),
                weekday=weekday, station=station,
                line=deterministic_writer.sign_on_line(station, daypart,
                                                       weekday, key))
    if isinstance(context.get("calendar_event"), dict):
        more = [dict(e) for e in rec.get("calendar_more") or ()
                if isinstance(e, dict) and e.get("title")]
        if more:
            info["calendar_more"] = more
        if int(rec.get("calendar_rest") or 0) > 0:
            info["calendar_rest"] = int(rec["calendar_rest"])
    context["sign_on"] = info


def holds(context: dict[str, Any]) -> bool:
    """Does this break carry welcome-back material (the welcome, an owed
    reading, forecast or calendar entry)? Then optional enrichment yields
    and a prepared story or Talk waits for a later break."""
    so = context.get("sign_on")
    if not isinstance(so, dict):
        return False
    return bool(so.get("line") or context.get("calendar_event")
                or so.get("calendar_more") or context.get("forecast_owed")
                or context.get("weather_overdue"))


def room(context: dict[str, Any]) -> None:
    """A welcome-back break sheds optional enrichment (knowledge, album and
    character notes -- their histories are untouched) and gets room for the
    welcome, an owed forecast and the calendar it names, bounded by
    SIGN_ON_ROOM_MAX. A named entry past that bound is not named here: on
    the first break it waits for the second, on the last it joins the
    count. Required hosting is never removed."""
    if not holds(context):
        return
    for key in SHED_KEYS:
        context.pop(key, None)
    so = context.get("sign_on") or {}
    extra = len(str(so.get("line") or "").split())
    if context.get("forecast_owed"):
        extra += len(str(context.get("weather_outlook") or "").split()) + 2
    cal = context.get("calendar_event")
    if isinstance(cal, dict) and cal.get("title"):
        extra += len(str(cal["title"]).split()) + _CAL_LEAD_WORDS
    more = list(so.get("calendar_more") or ())
    rest = int(so.get("calendar_rest") or 0)
    kept: list[dict[str, Any]] = []
    for e in more:
        cost = len(str(e.get("title") or "").split()) + _CAL_MORE_WORDS
        if extra + cost + (_CAL_REST_WORDS if rest else 0) > SIGN_ON_ROOM_MAX:
            if int(so.get("n") or 1) >= SIGN_ON_BREAKS:
                rest += len(more) - len(kept)
            break
        kept.append(e)
        extra += cost
    if more:
        if kept:
            so["calendar_more"] = kept
        else:
            so.pop("calendar_more", None)
    if rest:
        so["calendar_rest"] = rest
        extra += _CAL_REST_WORDS
    if extra:
        import dj_engine
        context["max_words"] = int(context.get("max_words")
                                   or dj_engine.MAX_WORDS) + min(
                                       SIGN_ON_ROOM_MAX, extra)


def record(context: dict[str, Any], aired_text: str) -> dict[str, Any]:
    """The break's telemetry: which sign-on, which of its breaks, the
    calendar entries the words actually said (`calendar_ids`; the lead's
    also as `calendar_id`) -- the next welcome-back break does not repeat
    them -- and, when it owed the welcome, whether the words said it
    (`welcomed`; a break that did not spends no budget). Counted only once
    the break completes on air."""
    so = context.get("sign_on") or {}
    out: dict[str, Any] = {"opened_at": so.get("opened_at"), "n": so.get("n")}
    import smart_dj
    import required_hosting
    # the DJ's own words: a riding announcement read word for word neither
    # says a calendar entry nor pays the welcome
    aired_text = required_hosting.dj_own_text(aired_text, context)
    ids: list[str] = []
    cal = context.get("calendar_event")
    for i, e in enumerate([cal] + list(so.get("calendar_more") or ())):
        if isinstance(e, dict) and e.get("id") and \
                smart_dj.calendar_spoken(aired_text, {"calendar": e}):
            ids.append(str(e["id"]))
            if i == 0:
                out["calendar_id"] = str(e["id"])
    if ids:
        out["calendar_ids"] = ids
    if so.get("line"):
        out["welcomed"] = required_hosting.sign_on_spoken(aired_text, context)
    return out


def more_marks(context: dict[str, Any], aired_text: str) -> dict[str, str]:
    """The suppression marks of the all-day entries named after the lead
    that the aired words actually said ({key: band}), so ordinary listening
    does not mention them again today. Timed entries spend no band."""
    so = context.get("sign_on") or {}
    out: dict[str, str] = {}
    import smart_dj
    import required_hosting
    aired_text = required_hosting.dj_own_text(aired_text, context)
    for e in so.get("calendar_more") or ():
        if isinstance(e, dict) and e.get("all_day") and e.get("_key") and \
                smart_dj.calendar_spoken(aired_text, {"calendar": e}):
            out[str(e["_key"])] = str(e.get("timing_band") or "allday")
    return out
