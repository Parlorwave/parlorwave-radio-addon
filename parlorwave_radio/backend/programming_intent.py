"""Programming Calendar V1 -- slice 1: reading schedule-shaped sentences.

Two jobs, in this order, ahead of the mix door (mix_api.handle):

1. THE FAIL-CLOSED TEMPORAL GATE (PC-ISS-01, layer 2). A sentence that
   carries calendar or clock words -- "for the next month", "every morning",
   "on Saturdays", "at eleven", "until Christmas", "for 20 hours" -- is never
   handed to the temporary-mix reader, which would quietly turn it into a
   four-hour (or 12-hour) mix. It is either understood here, or answered
   honestly with nothing changed. This gate is ALWAYS on, feature or not.

2. ONE-SHOTS (when programming_calendar.enabled()): "play <song> at <time>"
   and "play a <category> song at <time>", committed at once with a truthful
   read-back and an undo -- when the words mean ONE time. An hour with no
   am/pm and no part of the day ("at 9", "tomorrow at 9") and a day with no
   time ("sometime tomorrow") are ASKED about instead (PC-ACC-09): nothing is
   stored, and the asker's next sentence answers ("at night", "8 pm") or
   drops the question. "What do we have scheduled?"; "cancel that" /
   "cancel the 11 o'clock song". Standing policies ("every morning ...",
   "for the next month", "on Saturdays ...") are recognised and answered
   honestly as not available yet -- never stored, never mixed for 4 h.

Pure apart from the catalog and the store it is handed. Never raises from
`handle` (a failure is "not mine", and the gate still refuses).
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any

import programming_calendar as PC

_NUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
        "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12}
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")

#: Calendar or clock language the temporary-mix reader must never see.
_HORIZON = re.compile(
    r"\b(?:months?|weeks?|fortnight|\d+\s*days?|next\s+(?:day|week|month|year)"
    r"|every\s+(?:day|morning|afternoon|evening|night|weekday|weekend|"
    + "|".join(_WEEKDAYS) + r")"
    r"|weekdays?|weekends?|weeknights?|tomorrow|tonight\s+at|(?:on|this|next)\s+(?:"
    + "|".join(d + "s?" for d in _WEEKDAYS) + r")"
    r"|on\s+(?:christmas|new\s+year|halloween|thanksgiving|the\s+\d{1,2}(?:st|nd|rd|th)\b|(?:january|february"
    r"|march|april|may|june|july|august|september|october|november|december)\s+\d{1,2}(?:st|nd|rd|th)?)"
    r"|(?:from|starting|beginning)\b.*\b(?:through|until|till|to)\b"
    r"|(?:through|until|till)\s+(?:christmas|thanksgiving|new\s+year|halloween|the\s+holidays|"
    r"january|february|march|april|may|june|july|august|september|october|november|december|"
    r"\d{1,2}(?::\d\d)?\s*(?:am|pm)?|noon|midnight|tomorrow|next)"
    r"|(?:at|around)\s+(?:\d{1,2}(?::\d\d)?\s*(?:am|pm|a\.m\.|p\.m\.)?|"
    + "|".join(_NUM) + r"|noon|midnight)\b"
    r"|for\s+(?:the\s+next\s+)?(?:1[3-9]|[2-9]\d|\d{3,})\s+hours?)\b", re.I)


def has_calendar_horizon_words(text: str) -> bool:
    return bool(_HORIZON.search(str(text or "")))


#: The part of the gate's words that can only mean a STANDING policy -- a
#: repeating day or part of the day, a date range, a horizon of weeks or
#: months, over 12 hours -- as opposed to one time ("at 9", "tomorrow").
_STANDING = re.compile(
    r"\b(?:months?|weeks?|fortnight|\d+\s*days|next\s+(?:week|month|year)|daily|nightly"
    r"|every\s+(?:day|morning|afternoon|evening|night|weekday|weekend|"
    + "|".join(_WEEKDAYS) + r")"
    r"|weekdays|weekends|weeknights|on\s+(?:" + "|".join(d + "s" for d in _WEEKDAYS) + r")"
    r"|(?:from|starting|beginning)\b.*\b(?:through|until|till)\b"
    r"|(?:through|until|till)\s+(?:christmas|thanksgiving|new\s+year|halloween|the\s+holidays|"
    r"january|february|march|april|may|june|july|august|september|october|november|december|next)"
    r"|for\s+(?:the\s+next\s+)?(?:1[3-9]|[2-9]\d|\d{3,})\s+hours?)\b", re.I)


def is_standing(text: str) -> bool:
    return bool(_STANDING.search(str(text or "")))


def _ahead(text: str, now: datetime | None) -> bool:
    """Programming for a later day or days that the standing reader reads
    whole ("Tomorrow morning, play jazz", "On Friday play more Beatles",
    "Play a Christmas song every third song until December 25"). The reader
    fails closed, so a sentence it cannot read stays with the gate."""
    if now is None:
        return False
    try:
        import programming_standing
        f = programming_standing.parse(text, now.date())
    except Exception:  # noqa: BLE001
        return False
    return bool(f and f.get("date_start"))


ADMIN_REQUIRED = ("Setting up standing programming takes a Home Assistant administrator, "
                  "so nothing changed.")


@dataclass
class OneShot:
    subject_text: str
    hour: int
    minute: int
    meridiem: str | None        # "am" / "pm" / None
    day_word: str | None        # today / tonight / tomorrow / morning / afternoon / evening


_PLAY = r"(?:can you |could you |please )?(?:play|queue(?: up)?|put on|schedule|line up)\s+(?:me\s+|us\s+)?"
_TIME = (r"(?:at|around)\s+(?P<h>\d{1,2}|" + "|".join(_NUM) + r"|noon|midnight)"
         r"(?::(?P<m>\d\d))?\s*(?P<mer>am|pm|a\.m\.|p\.m\.|o'?clock)?")
_DAY = r"(?:\s+(?P<day>tonight|today|tomorrow(?:\s+(?:morning|afternoon|evening|night))?"
_DAY += r"|this\s+(?:morning|afternoon|evening)|in\s+the\s+(?:morning|afternoon|evening)))?"
_ONE_SHOT = re.compile(r"^\s*" + _PLAY + r"(?P<what>.+?)\s+" + _TIME + _DAY + r"\s*[.!?]*\s*$", re.I)
_ONE_SHOT_DAY_FIRST = re.compile(r"^\s*(?P<day>tonight|tomorrow)\s+" + _TIME + r",?\s+" + _PLAY
                                 + r"(?P<what>.+?)\s*[.!?]*\s*$", re.I)
_DAY_WORDS = (r"(?P<day>tonight|today|tomorrow(?:\s+(?:morning|afternoon|evening|night))?"
              r"|this\s+(?:morning|afternoon|evening))")
#: "Play <song> tomorrow morning at 8": the day named before the time (PC-ACC-07)
_ONE_SHOT_DAY_MID = re.compile(r"^\s*" + _PLAY + r"(?P<what>.+?)\s+" + _DAY_WORDS + r"\s+" + _TIME
                               + r"\s*[.!?]*\s*$", re.I)
#: "Play Wren Hollis sometime tomorrow": a day the gate already holds back, with
#: no time at all (PC-ACC-09 no_time). Only "tomorrow": "tonight" or "this
#: evening" alone are the temporary mix's own words and stay its.
_ONE_SHOT_NO_TIME = re.compile(r"^\s*" + _PLAY + r"(?P<what>.+?)\s+(?:(?:some\s*time|at\s+some\s+point)\s+)?"
                               r"(?P<day>tomorrow(?:\s+(?:morning|afternoon|evening|night))?)"
                               r"\s*[.!?]*\s*$", re.I)
_QUOTES = "\"'\u2018\u2019\u201c\u201d"
_STATUS = re.compile(r"\b(?:what(?:'s| is| do we have)\s+(?:on\s+the\s+)?schedul|"
                     r"what(?:'s| is)\s+(?:coming\s+up|lined\s+up)\s+(?:later|tonight|on\s+the\s+schedule)|"
                     r"show\s+(?:me\s+)?the\s+schedule|"
                     r"what(?:'s| is| do we have| have we got)\s+(?:been\s+)?planned\b|"
                     r"what(?:'s| is)\s+on\s+the\s+(?:schedule|agenda|program(?:me)?)\b|"
                     r"(?:is|was|do we have)\s+anything\s+(?:scheduled|planned)\b|"
                     r"^\s*anything\s+(?:scheduled|planned)\b)", re.I)
_CANCEL = re.compile(r"^\s*(?:cancel|forget|drop|remove)\s+(?:that|the\s+(?P<what>.+?))\s*[.!?]*\s*$", re.I)
#: "cancel the scheduled song": the calendar's own words for its one-shot,
#: the ones the mix conversation points to (it never cancels one itself)
_CANCEL_SCHEDULED = re.compile(r"^\s*(?:cancel|forget|drop|remove)\s+(?:the|my)\s+scheduled\s+"
                               r"(?:song|one|request|tune|track)s?\s*[.!?]*\s*$", re.I)
_SCHEDULED_ONE = "scheduled"


def parse_one_shot(text: str) -> OneShot | None:
    t = " ".join(str(text or "").split())
    m = _ONE_SHOT_DAY_MID.match(t) or _ONE_SHOT.match(t) or _ONE_SHOT_DAY_FIRST.match(t)
    if not m:
        return None
    raw_h = m.group("h").lower()
    if raw_h == "noon":
        h, mer = 12, "pm"
    elif raw_h == "midnight":
        h, mer = 0, "am"
    else:
        h = int(raw_h) if raw_h.isdigit() else _NUM[raw_h]
        mer = (m.group("mer") or "").lower().replace(".", "") or None
        if mer and mer.startswith("o"):
            mer = None
    minute = int(m.group("m") or 0)
    if h > 23 or minute > 59:
        return None
    day = " ".join((m.group("day") or "").lower().split()) or None
    return OneShot(subject_text=_unquote(m.group("what")), hour=h, minute=minute,
                   meridiem=mer, day_word=day)


#: words that make the subject ONE song ("a jazz song", "'Paper Boats'",
#: "Paper Boats by Wren Hollis", "the song ...")
_ONE_SONG = re.compile(r"[\"\u201c\u2018']|\sby\s|\b(?:songs?|tunes?|tracks?)\b", re.I)


def parse_no_time(text: str) -> tuple[str, str] | None:
    """(subject words, day) for a one-shot that names a day but no time.
    "Play jazz tomorrow morning" names a PART of a day for music that is not
    one song: that is programming for those hours (Owner 12-07), read by the
    standing door, not a song waiting for its time."""
    m = _ONE_SHOT_NO_TIME.match(" ".join(str(text or "").split()))
    if not m:
        return None
    day = " ".join(m.group("day").lower().split())
    if " " in day and not _ONE_SONG.search(m.group("what")):
        return None
    return _unquote(m.group("what")), day


def _unquote(what: str) -> str:
    """The subject words without the quotes a typed title often carries
    ("'Paper Moons' by Ines Marlo")."""
    w = what.strip(" ,")
    title, sep, artist = w.partition(" by ")
    title = title.strip().strip(_QUOTES).strip()
    return f"{title}{sep}{artist.strip()}" if sep else title


_DAYPART_PM = ("tonight", "evening", "night", "afternoon")


def needs_meridiem(os_: OneShot, local_now: datetime | None = None) -> bool:
    """An hour from 1 to 12 with neither am/pm nor a part of the day ("at 9",
    "tomorrow at 9", "at 12"): two different times, so it is ASKED, never
    guessed (PC-ACC-09; one-shots commit at once only when unambiguous).
    "Today at 3" said at 2 PM means one time only (3 AM has gone)."""
    if os_.meridiem is not None or not 1 <= os_.hour <= 12:
        return False
    day = os_.day_word or ""
    if any(w in day for w in _DAYPART_PM + ("morning",)):
        return False
    if day == "today" and local_now is not None:
        left = [hh for hh in (os_.hour % 12, os_.hour % 12 + 12)
                if datetime(local_now.year, local_now.month, local_now.day, hh, os_.minute,
                            tzinfo=local_now.tzinfo) > local_now]
        return len(left) != 1
    return True


def resolve_time(os_: OneShot, local_now: datetime) -> datetime | None:
    """The next station-local instant the words mean, or None."""
    h, mer, day = os_.hour, os_.meridiem, os_.day_word or ""
    if mer is None and h <= 12:
        if any(w in day for w in _DAYPART_PM):
            mer = "pm"
        elif "morning" in day:
            mer = "am"
    hours: list[int]
    if mer == "am":
        hours = [h % 12]
    elif mer == "pm":
        hours = [h % 12 + 12]
    elif h > 12:
        hours = [h]
    else:
        hours = sorted({h % 12, h % 12 + 12})
    days = [local_now.date() + timedelta(days=1)] if day.startswith("tomorrow") else \
        [local_now.date(), local_now.date() + timedelta(days=1)]
    if day in ("today", "tonight") or day.startswith("this"):
        days = [local_now.date()]
    for d in days:
        for hh in hours:
            cand = datetime(d.year, d.month, d.day, hh, os_.minute, tzinfo=local_now.tzinfo)
            if cand > local_now:
                return cand
    return None


def _say_clock(dt: datetime) -> str:
    return f"{dt.hour % 12 or 12}:{dt.minute:02d} {'AM' if dt.hour < 12 else 'PM'}"


def _say_day(dt: datetime, local_now: datetime) -> str:
    if dt.date() == local_now.date():
        return "tonight" if dt.hour >= 17 else "today"
    if dt.date() == local_now.date() + timedelta(days=1):
        return "tomorrow"
    return dt.strftime("%A, %B ") + str(dt.day)


def _subject(phrase: str, cat) -> tuple[dict[str, Any] | None, str]:
    """(subject, why): a named song ({"kind": "song", uri, title, artist}) or a
    category/artist subject; why = "" | "ambiguous" | "unknown"."""
    import mix_subjects as MS
    import request_resolver as RR
    p = re.sub(r"^(?:the\s+song\s+)", "", phrase.strip(), flags=re.I)
    low = p.lower()
    m = re.match(r"^(?:a|an|some|something(?:\s+by)?|any)\s+(?P<rest>.+?)(?:\s+(?:song|tune|track))?$",
                 low)
    if m:
        res = MS.resolve(m.group("rest"), cat)
        if res.subject:
            return res.subject, ""
        return None, "ambiguous" if res.candidates else "unknown"
    title, _, artist = p.partition(" by ")
    hit = RR.resolve_local(artist.strip() or None, title.strip(), tracks=cat.tracks)
    if hit["status"] == RR.LOCAL_HIT and (hit.get("track") or {}).get("uri"):
        t = hit["track"]
        return {"kind": "song", "key": f"song:{t['uri']}", "uri": t["uri"],
                "title": t.get("title") or title.strip(), "artist": t.get("artist") or "",
                "label": f"“{t.get('title') or title.strip()}” by {t.get('artist') or ''}".strip()}, ""
    if hit["status"] == RR.AMBIGUOUS:
        return None, "ambiguous"
    if not artist.strip():
        # no song by that name: an artist the library holds ("Play Wren Hollis
        # at 8"), the way "something by Wren Hollis" already reads
        res = MS.resolve(p, cat)
        if res.status == MS.OK and res.subject and res.subject.get("kind") == MS.ARTIST:
            return res.subject, ""
        if res.status == MS.AMBIGUOUS:
            return None, "ambiguous"
    return None, "unknown"


def _label(subject: dict[str, Any]) -> str:
    import mix_subjects as MS
    if subject.get("kind") == "song":
        return subject["label"]
    if subject.get("kind") == "artist":
        return f"something by {MS.label(subject)}"
    return f"a {MS.mass(subject)} song" if subject.get("kind") == "theme" else \
        f"some {MS.mass(subject)}"


def _reply(text: str, ok: bool, reason: str | None) -> dict[str, Any]:
    return {"handled": True, "ok": ok, "reason": reason, "reply": text}


NOT_AVAILABLE = ("I caught a schedule in that, but programming ahead isn't switched on for "
                 "this station, so nothing changed. I can mix it in until midnight instead -- "
                 "say “for the rest of the day”.")
#: the calendar is on, the sentence carries a time, and nothing here read it:
#: never "can't keep standing schedules" (it can), never a guess (Owner 12-07)
NOT_UNDERSTOOD = ("I caught a time in that but couldn't tell what to schedule, so nothing "
                  "changed. For music, try “every Saturday, play more classic rock”; for an "
                  "announcement, “announce dinner at six”.")
#: an announcement asked for at a time that announce_schedule could not read
ANNOUNCE_NOT_READ = ("That sounds like an announcement, but I couldn't read all of it, so "
                     "nothing was scheduled. Try “announce <the words> at <the time>”, like "
                     "“announce dinner's ready at six tonight”.")
_ANNOUNCE_WORD = re.compile(r"\b(?:announce|announcements?)\b", re.I)


def handle(text: str, *, local_now: datetime | None, catalog_fn, store: PC.Store,
           created_by: str = "request_line", created_by_admin: bool = False,
           withdraw_fn=None, mix_focus_fn=None, station_fn=None, agenda_fn=None,
           policy_station_fn=None, player: str | None = None,
           policy_now: datetime | None = None,
           only_station_fn=None) -> dict[str, Any] | None:
    """The calendar's answer to `text`, or None (not a schedule sentence: the
    mix door carries on). Never raises.

    `withdraw_fn(ledger_row) -> "withdrawn" | "queued" | "absent"` (mix_api):
    a cancelled one-shot's request taken back off the mix program while it
    is still waiting there; "queued" when Music Assistant already has it
    (never pulled back out, PC-ISS-05).

    `mix_focus_fn() -> datetime | None` (mix_api): when the mix
    conversation's own focus on the target queue was set. "Cancel that" is
    the calendar's only when the one-shot this door just committed is newer
    (N6 section 3); otherwise it is the mix's.

    `station_fn() -> ("bound", queue_id) | ("ambiguous", [queue ids]) |
    ("any", None)` (mix_api): the station a one-shot is for -- the player the
    caller named, or refused while more than one station plays (Q6b).

    `agenda_fn() -> programming_agenda.gather()`: everything planned, for
    "what's scheduled tonight?" (without it the answer names scheduled songs
    only). `policy_station_fn` is mix_api.station_for_policy and `player`
    the speaker the caller named: where a standing policy an administrator
    sets up by conversation is bound (never guessed: asked)."""
    try:
        return _handle(text, local_now, catalog_fn, store, created_by, created_by_admin,
                       withdraw_fn, mix_focus_fn, station_fn, agenda_fn, policy_station_fn,
                       player, policy_now, only_station_fn)
    except PC.StoreUnavailable:
        return _reply("I can't read the station's schedule right now, so nothing changed.",
                      False, "programming_store_unavailable")
    except Exception:  # noqa: BLE001
        import logging
        logging.getLogger("musicbrain").warning("programming intent failed", exc_info=True)
        if has_calendar_horizon_words(text):
            return _reply("I caught part of a schedule there, so I haven't changed the music. "
                          "What day and time did you mean?", False, "clarify_schedule")
        return None


def _handle(text, local_now, catalog_fn, store, created_by, created_by_admin,
            withdraw_fn=None, mix_focus_fn=None, station_fn=None, agenda_fn=None,
            policy_station_fn=None, player=None, policy_now=None, only_station_fn=None):
    door = {"station_fn": station_fn}
    on = PC.enabled()
    # the policy doors need the clock in the station's NAMED zone
    # (mix_api.policy_clock); a caller whose clock already carries one
    # (tests, the admin services) needs nothing more
    pnow = policy_now or (local_now if getattr(getattr(local_now, "tzinfo", None), "key", None)
                          else None)
    standing = {"catalog_fn": catalog_fn, "store": store, "created_by": created_by,
                "admin": created_by_admin, "station_fn": policy_station_fn, "player": player,
                "only_station_fn": only_station_fn}
    # a proposal or its one question is answered by the asker's very next
    # sentence, or it is dropped. A waiting announcement's change is not the
    # calendar's (programming_announce): it is answered with the calendar off
    # too.
    # "cancel that" as the very next sentence after a new announcement was
    # scheduled: off the calendar again (announce_schedule)
    import announce_schedule
    undo = announce_schedule.undo(announce_schedule.UNDO.take(created_by, local_now), text)
    if undo is not None:
        return undo
    waiting = CONFIRMS.take(created_by, local_now)
    if waiting is not None and str(waiting.get("kind") or "").startswith("announce_"):
        import programming_announce
        got = programming_announce.answer(waiting, text, local_now, created_by,
                                          created_by_admin)
        if got is not None:
            return got
        waiting = None
    if on:
        if waiting is not None:
            got = _confirm_answer(waiting, text, pnow, standing)
            if got is not None:
                return got
        # the one question a one-shot may ask (am/pm, or the time) is
        # answered by the asker's very next sentence, or it is dropped
        pend = PENDING.take(created_by, local_now)
        if pend is not None:
            got = _answer(pend, text, local_now, catalog_fn, store, created_by,
                          created_by_admin, door)
            if got is not None:
                return got
    # "cancel the dinner announcement", "change the dinner announcement to
    # say ...": one waiting announcement, in its own store (calendar or not)
    import programming_announce
    got = programming_announce.handle(text, local_now, created_by, created_by_admin)
    if got is not None:
        return got
    # "announce dinner at six tonight", "every weekday at seven, remind the
    # kids ...": a NEW announcement, on the announcements calendar
    # (announce_schedule), with the Programming Calendar on or off
    got = announce_schedule.handle(text, pnow or local_now, created_by)
    if got is not None:
        return got
    if on and _STATUS.search(text or ""):
        return _status(store, local_now, text, agenda_fn)
    if on:
        got = _rest_or_resume(text, pnow, store, created_by, created_by_admin)
        if got is not None:
            return got
        got = _cancel_standing(text, pnow, standing)
        if got is not None:
            return got
        got = _edit_standing(text, pnow, standing)
        if got is not None:
            return got
    w = _WHY.match(" ".join(str(text or "").split())) if on else None
    if w:
        got = _why(store, local_now, w.group("what") or w.group("what_b"))
        if got is not None:
            return got
    if on and _CANCEL_SCHEDULED.match(text or ""):
        got = _cancel(store, local_now, _SCHEDULED_ONE, withdraw_fn)
        if got is not None:
            return got
    if on:
        c = _CANCEL.match(text or "")
        if c and c.group("what") is None:
            # "cancel that": by FOCUS, never "whatever one-shot is upcoming"
            got = _cancel_focus(store, local_now, created_by, withdraw_fn, mix_focus_fn)
            if got is not None:
                return got
        elif c:
            got = _cancel(store, local_now, c.group("what"), withdraw_fn)
            if got is not None:
                return got
    os_ = parse_one_shot(text) if on else None
    if os_ is not None:
        return _schedule(os_, text, local_now, catalog_fn, store, created_by, created_by_admin,
                         door)
    nt = parse_no_time(text) if on else None
    if nt is not None:
        return _ask_time(nt, text, local_now, catalog_fn, created_by)
    if has_calendar_horizon_words(text):
        ahead = on and (is_standing(text) or _ahead(text, pnow or local_now))
        if _ANNOUNCE_WORD.search(text or ""):
            # an announcement's words are never answered as music programming
            # (Owner 12-07: "add an announcement at 12:25 ..." was told the
            # station can't keep standing schedules)
            return _reply(ANNOUNCE_NOT_READ, False, "announce_not_understood")
        if ahead and PC.authorize("policy_create", caller_is_admin=created_by_admin):
            # OD-A6-01 / PC-ACC-31, 41: standing programming is an
            # administrator's -- an unattributed room voice never is one
            return _reply(ADMIN_REQUIRED, False, "admin_required")
        if ahead:
            # an administrator's standing sentence, or programming for a later
            # day ("Tomorrow morning, play jazz"): read whole, proposed with its
            # read-back, stored only after a yes (OD-A6-03)
            return _propose_standing(text, pnow, standing)
        # never silently a 4- or 12-hour mix (PC-ISS-01); nothing changed
        return _reply(NOT_UNDERSTOOD if on else NOT_AVAILABLE, False, "schedule_not_supported")
    return None


# --- the one question a one-shot may ask (PC-ACC-09) ------------------------------------

@dataclass
class Question:
    """A one-shot that cannot be committed yet: `need` is "ampm" (an hour
    without am/pm) or "no_time" (a day without a time). Never stored in the
    calendar; it lives in memory for PC.PROPOSAL_TTL."""
    need: str
    os_: OneShot
    text: str
    #: what was asked, and the answers a screen may offer (UI-5): each
    #: {"label", "say"}, where "say" is the sentence that answers it
    question: str = ""
    choices: tuple = ()


class _Questions:
    """One open question per caller (the door it came through), answered by
    that caller's next sentence or dropped (take() always removes it)."""

    def __init__(self):
        self._items: dict[str, tuple[Question, datetime]] = {}
        self._lock = threading.Lock()

    def ask(self, key: str | None, q: Question, now: datetime) -> None:
        with self._lock:
            self._items[key or "default"] = (q, now + PC.PROPOSAL_TTL)

    def take(self, key: str | None, now: datetime | None) -> Question | None:
        with self._lock:
            item = self._items.pop(key or "default", None)
        if item is None or now is None or now >= item[1]:
            return None
        return item[0]

    def snapshot(self, now: datetime | None) -> list[dict[str, Any]]:
        """What is waiting, READ ONLY (nothing taken): for the card (UI-5)."""
        with self._lock:
            items = list(self._items.items())
        return [{"door": k, "kind": f"one_shot_{q.need}", "question": q.question,
                 "choices": [dict(c) for c in q.choices], "expires": until}
                for k, (q, until) in items if now is None or now < until]

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


PENDING = _Questions()

#: An answer to the question: a time, a part of the day, or both ("9 pm",
#: "at night", "in the morning", "8:30", "the evening one").
_ANSWER = re.compile(
    r"^\s*(?:(?:at|around)\s+)?(?:the\s+)?"
    r"(?:(?P<h>\d{1,2}|" + "|".join(_NUM) + r"|noon|midnight)(?::(?P<m>\d\d))?\s*)?"
    r"(?P<mer>a\.?m\.?|p\.?m\.?|o'?clock)?\s*"
    r"(?P<part>(?:in\s+the\s+)?(?:morning|afternoon|evening)|(?:at\s+)?night|tonight)?"
    r"(?:\s+one)?\s*[.!?]*\s*$", re.I)


def _read_answer(text: str) -> tuple[int | None, int, str | None] | None:
    """(hour or None, minute, "am"/"pm"/None) when `text` is only a time or
    a part of the day; None otherwise (a new sentence, not an answer)."""
    m = _ANSWER.match(" ".join(str(text or "").split()))
    if not m or not (m.group("h") or m.group("mer") or m.group("part")):
        return None
    raw = (m.group("h") or "").lower()
    mer = (m.group("mer") or "").lower().replace(".", "") or None
    if mer and mer.startswith("o"):
        mer = None
    part = (m.group("part") or "").lower()
    if not mer and part:
        mer = "am" if "morning" in part else "pm"
    if raw == "noon":
        return 12, 0, "pm"
    if raw == "midnight":
        return 0, 0, "am"
    h = (int(raw) if raw.isdigit() else _NUM[raw]) if raw else None
    minute = int(m.group("m") or 0)
    if (h is not None and h > 23) or minute > 59:
        return None
    return h, minute, mer


def _answer(q: Question, text, local_now, catalog_fn, store, created_by, created_by_admin,
            door=None):
    got = _read_answer(text)
    if got is None:
        return None                       # not an answer: the question is dropped
    h, minute, mer = got
    os_ = q.os_
    if q.need == "no_time":
        if h is None:
            PENDING.ask(created_by, q, local_now)
            return _reply(f"What time {os_.day_word} should I play it? Nothing is scheduled yet.",
                          True, "clarify") | {"clarify": "no_time"}
        os_ = replace(os_, hour=h, minute=minute, meridiem=mer)
    else:
        os_ = replace(os_, hour=os_.hour if h is None else h,
                      minute=os_.minute if h is None else minute, meridiem=mer)
    source = f"{q.text} / {' '.join(str(text).split())}"[:200]
    return _schedule(os_, source, local_now, catalog_fn, store, created_by, created_by_admin,
                     door)


def _ampm_choices(os_: OneShot) -> tuple:
    """The two answers to "9:00 AM or 9:00 PM?", as a screen offers them."""
    h, mm = os_.hour, f"{os_.minute:02d}"
    if h == 12:
        return ({"label": f"12:{mm} noon", "say": "noon" if mm == "00" else f"12:{mm} pm"},
                {"label": f"12:{mm} midnight", "say": "midnight" if mm == "00" else f"12:{mm} am"})
    return ({"label": f"{h}:{mm} AM", "say": f"{h}:{mm} am"},
            {"label": f"{h}:{mm} PM", "say": f"{h}:{mm} pm"})


def _both_ways(os_: OneShot) -> str:
    """ "9:00 AM or 9:00 PM" -- the two times the words mean, said the way the
    read-back says a time."""
    h, mm = os_.hour, f"{os_.minute:02d}"
    if h == 12:
        return f"12:{mm} noon or 12:{mm} midnight"
    return f"{h}:{mm} AM or {h}:{mm} PM"


def _ask_time(nt, text, local_now, catalog_fn, created_by):
    words, day = nt
    if local_now is None or local_now.tzinfo is None or not getattr(local_now.tzinfo, "key", None):
        return _reply("I can't tell the station's time right now, so nothing was scheduled.",
                      False, "station_clock_unknown")
    subject, refusal = _resolve_subject(words, catalog_fn)
    if subject is None:
        return refusal
    os_ = OneShot(subject_text=words, hour=0, minute=0, meridiem=None, day_word=day)
    asked = f"What time {day} should I play {_label(subject)}? Nothing is scheduled yet."
    PENDING.ask(created_by, Question("no_time", os_, text, question=asked), local_now)
    return _reply(asked, True, "clarify") | {"clarify": "no_time"}


def _resolve_subject(words, catalog_fn):
    """(subject, None) or (None, the reply that says why nothing was scheduled)."""
    try:
        cat = catalog_fn()
    except Exception:  # noqa: BLE001
        return None, _reply("I can't read your music library right now, so nothing was "
                            "scheduled.", False, "library_unavailable")
    subject, why = _subject(words, cat)
    if subject is None:
        return None, _reply((f"I found more than one match for “{words}”, so "
                             "nothing was scheduled. Which one did you mean?") if why == "ambiguous"
                            else (f"I couldn't find “{words}” in your library, "
                                  "so nothing was scheduled."), False,
                            "ambiguous" if why == "ambiguous" else "not_found")
    return subject, None


def _schedule(os_, text, local_now, catalog_fn, store, created_by, created_by_admin,
              door=None):
    if local_now is None or local_now.tzinfo is None or not getattr(local_now.tzinfo, "key", None):
        return _reply("I can't tell the station's time right now, so nothing was scheduled.",
                      False, "station_clock_unknown")
    subject, refusal = _resolve_subject(os_.subject_text, catalog_fn)
    if subject is None:
        return refusal
    if needs_meridiem(os_, local_now):
        asked = f"Did you mean {_both_ways(os_)}? Nothing is scheduled yet."
        PENDING.ask(created_by, Question("ampm", os_, text, question=asked,
                                         choices=_ampm_choices(os_)), local_now)
        return _reply(asked, True, "clarify") | {"clarify": "ampm"}
    when = resolve_time(os_, local_now)
    if when is None:
        return _reply("I couldn't place that time, so nothing was scheduled. "
                      "What time did you mean?", False, "clarify_time")
    how, bound = ("any", None)
    fn = (door or {}).get("station_fn")
    if fn is not None:
        try:
            how, bound = fn() or ("any", None)
        except Exception:  # noqa: BLE001 - unreadable: no binding, the boundary decides
            how, bound = ("any", None)
    if how == "ambiguous":
        # Owner Q6b: two stations at once -- ownership is ambiguous, so it is
        # refused, never put on a guess
        return _reply("More than one station is playing right now, so I can't tell which "
                      "one that's for, and nothing was scheduled.", False, "ambiguous_station")
    entry = PC.new_one_shot(subject=subject, at_local=when.strftime("%Y-%m-%dT%H:%M"),
                            tz=local_now.tzinfo.key, now=local_now, source_text=text,
                            created_by=created_by, created_by_admin=created_by_admin,
                            queue_id=bound if how == "bound" else None)
    problem = PC.commit_one_shot(store, entry, local_now)
    if problem:
        return _reply("That time has already passed, so nothing was scheduled." if problem == "past"
                      else "That's too far ahead for me to schedule.", False, problem)
    PC.FOCUS.set(created_by, entry["id"], local_now)        # what "cancel that" now means
    return {**_reply(f"Scheduled: {_label(subject)} around {_say_clock(when)} "
                     f"{_say_day(when, local_now)}. If the station is playing then, I'll line it "
                     f"up at the song change nearest that time. Say “cancel that” to undo.",
                     True, None), "scheduled": entry["id"]}


# --- "why didn't X play?" (Owner C, 11-29) -------------------------------------------------

#: "Why didn't my song play (after the news)?", "Why didn't Slow Ferry
#: come on?", "What happened to the 3 o'clock song?"
_WHY = re.compile(
    r"^\s*(?:why\s+(?:didn'?t|did\s+not|hasn'?t|has\s+not|wasn'?t|was\s+not)\s+"
    r"(?P<what>.+?)\s+(?:play(?:ed)?|come\s+on|air(?:ed)?|get\s+played|been\s+played)"
    r"|what\s+happened\s+(?:to|with)\s+(?P<what_b>.+?))"
    r"(?:\s+(?:after|at|around|when|during|before)\b.*?)?\s*[?.!]*\s*$", re.I)
#: words that mean "the scheduled song I asked about", not a title
_GENERIC = re.compile(r"^(?:it|that|that\s+one|my\s+(?:scheduled\s+)?(?:song|one|request|track|tune)"
                      r"|the\s+(?:scheduled\s+)?(?:song|one|request|track|tune)"
                      r"|the\s+song\s+I\s+(?:scheduled|asked\s+for))$", re.I)

#: A recorded miss reason, in plain words (programming_calendar.MISS_REASONS).
_MISSED_BECAUSE = {
    "station_off": "the station wasn't playing then",
    "station_not_playing": "the station wasn't playing then",
    "player_paused": "the music was paused then",
    "no_boundary": "one long song was playing right through that time, and I never cut a "
                   "song short",
    "missed_while_down": "ParlorWave wasn't running then",
    "not_placed": "I couldn't get it in at that song change",
    "queued_not_aired": "it was lined up on time, but playback stopped before it came on",
    "ambiguous_station": "more than one station was playing, and I couldn't tell which one "
                         "it was for",
}
#: What held the song change while a one-shot waited in line (the
#: executor's own reason, recorded as `why`), in plain words.
_HELD_BY = {
    "program_on_air": "the news or a DJ break had that song change",
    "break_prepared": "a DJ break was about to start",
    "player_paused": "the music was paused",
    "nothing_playing": "nothing was playing",
    "next_already_buffered": "the next song was already loading",
    "request_waiting": "another request was ahead of it",
    "request_pending": "another request was ahead of it",
    "dynamic_queue": "an Endless Mix was playing, and it reshuffles anything I add",
}


def _when_said(dt: datetime, local_now: datetime) -> str:
    """ "3:00 PM today", "11:00 PM yesterday", "9:00 AM on Monday, November 23"."""
    clock = _say_clock(dt)
    d = dt.date()
    if d == local_now.date():
        return f"{clock} {'tonight' if dt.hour >= 17 else 'today'}"
    if d == local_now.date() - timedelta(days=1):
        return f"{clock} yesterday"
    if d == local_now.date() + timedelta(days=1):
        return f"{clock} tomorrow"
    return f"{clock} on {dt.strftime('%A, %B ')}{dt.day}"


def _why(store, local_now, what):
    """The recorded outcome of the one-shot `what` names, in plain words; None
    when no scheduled one-shot matches (the words are not the calendar's)."""
    if local_now is None:
        return None
    doc = store.read()
    shots = []
    for e in doc["entries"].values():
        if e.get("kind") != "one_shot":
            continue
        try:
            at = PC.one_shot_instant(e).astimezone(local_now.tzinfo)
        except Exception:  # noqa: BLE001
            continue
        shots.append((e, at, PC.state_of(doc, e["id"])))
    w = " ".join(str(what or "").lower().split())
    if not shots or not w:
        return None
    if _GENERIC.match(w):
        # the one that most recently did not play (else the most recent)
        past = [x for x in shots if x[1] <= local_now + timedelta(minutes=5)]
        missed = [x for x in past if x[2].get("state") in (PC.EXPIRED, PC.CANCELLED)]
        pick = max(missed or past or shots, key=lambda x: x[1])
    else:
        bare = re.sub(r"^(?:the|my)\s+|\s+(?:song|one|tune|track)$", "", w).strip(" '\"")
        hits = [x for x in shots if bare and (
            bare in _label(x[0]["subject"]).lower()
            or re.search(rf"\b{x[1].hour % 12 or 12}\b", bare) and re.search(r"o'?clock|am|pm", w))]
        if not hits:
            return None
        pick = max(hits, key=lambda x: x[1])
    e, at, led = pick
    name, when = _label(e["subject"]), _when_said(at, local_now)
    state, reason = led.get("state", PC.PENDING), led.get("reason")
    out = _reply("", True, None) | {"scheduled": e["id"], "outcome": state, "miss_reason": reason}
    if state == PC.AIRED:
        aired = PC._parse(led.get("aired_at"))
        late = "" if led.get("on_time", True) else (
            " It was lined up on time, but playback was delayed, so it came on late.")
        out["reply"] = (f"{name} did play" + (f", at {_when_said(aired.astimezone(local_now.tzinfo), local_now)}"
                                               if aired else "") + "." + late)
        return out
    if state == PC.CANCELLED:
        out["reply"] = f"{name} for around {when} was cancelled, so it didn't play."
        return out
    if state == PC.EXPIRED:
        # the reason as recorded; a one-shot that waited in line carries the
        # executor's own reason for the song change it never got
        because = _MISSED_BECAUSE.get(reason or "")
        if because is None:
            held = _HELD_BY.get(reason or "") or _HELD_BY.get(led.get("why") or "")
            because = held or ("it never got a song change before its time ran out"
                               if reason == "window_missed" else None)
        out["reply"] = (f"{name} was set for around {when}, but {because or 'it missed its time'}, "
                        "so it didn't play.")
        return out
    out["reply"] = (f"{name} is still scheduled for around {when}." if state == PC.PENDING
                    else f"{name} is lined up for around {when}; it hasn't come on yet.")
    return out


def still_set_note(store: PC.Store, local_now: datetime | None) -> str:
    """One sentence naming the scheduled one-shots in the next 24 hours, for a
    reply that cleared the listener's own mix and requests ("cancel
    everything", "back to normal"): those are the calendar's and still stand
    (PC-ACC-59, OD-A6-01). "" when there are none or the feature is off."""
    try:
        if not PC.enabled() or local_now is None:
            return ""
        items = [e for e in PC.upcoming(store.read(), local_now)
                 if e["_at"] - local_now <= timedelta(hours=24)]
    except Exception:  # noqa: BLE001 - a note never costs the reply
        return ""
    if not items:
        return ""
    named = "; ".join(f"{_label(e['subject'])} around {_say_clock(e['_at'])} "
                      f"{_say_day(e['_at'], local_now)}" for e in items[:3])
    one = len(items) == 1
    return (f"Your scheduled {'song' if one else 'songs'} still {'stands' if one else 'stand'}: "
            f"{named}. Say “cancel the scheduled song” if you don't want "
            f"{'it' if one else 'them'}.")


def _asked_when(text: str, local_now: datetime | None):
    """(from, to, the words for it, now_only) a schedule question names:
    tonight (to 4 AM), today, tomorrow, this week, this weekend, right now.
    (None, None, "", False) = everything coming."""
    t = str(text or "").lower()
    if local_now is None:
        return None, None, "", False
    midnight = (local_now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    if re.search(r"\btomorrow\b", t):
        return midnight, midnight + timedelta(days=1), " tomorrow", False
    if re.search(r"\btonight\b|\bthis\s+evening\b|\blater\b", t):
        return local_now, midnight + timedelta(hours=PC.REST_UNTIL_HOUR), " tonight", False
    if re.search(r"\btoday\b", t):
        return local_now, midnight, " today", False
    if re.search(r"\b(?:this|the)\s+weekend\b", t):
        start = midnight + timedelta(days=(5 - midnight.weekday()) % 7) if local_now.weekday() < 5 \
            else local_now
        end = midnight + timedelta(days=(7 - midnight.weekday()) % 7 or (7 if local_now.weekday() < 5 else 0))
        if end <= start:
            end = start + timedelta(days=2)
        return start, end, " this weekend", False
    if re.search(r"\bthis\s+week\b", t):
        return local_now, local_now + timedelta(days=7), " this week", False
    if re.search(r"\b(?:right\s+now|at\s+the\s+moment|currently)\b", t):
        return None, None, " right now", True
    return None, None, "", False


def _agenda_lines(ag: dict[str, Any], local_now: datetime, lo, hi, now_only: bool) -> list[str]:
    """What else is planned besides scheduled songs, from the one agenda
    (programming_agenda): standing and temporary programming on now, rests,
    and what starts inside the window asked about. An announcement is named
    by its time only: its words are for its own moment, never read out
    here."""
    def at(e, key):
        try:
            return datetime.fromisoformat(e[key]).astimezone(local_now.tzinfo) if e.get(key) else None
        except (TypeError, ValueError):
            return None

    def name(e):
        title = str(e.get("title") or "standing programming")
        return f"{title} kept out" if e.get("mode") == "avoid" else title

    def until(e, key="ends_at"):
        end = at(e, key)
        return f" until {_say_clock(end)} {_say_day(end, local_now)}" if end else ""
    lines = []
    on = [f"{name(e)}{until(e)}" for e in ag.get("on_now") or ()
          if e.get("kind") in ("standing", "temporary")]
    lined_up = len([e for e in ag.get("on_now") or () if e.get("kind") == "request"])
    if on:
        lines.append("On now: " + "; ".join(on[:4]) + ".")
    if lined_up:
        lines.append(f"{lined_up} requested song{'s' if lined_up != 1 else ''} lined up.")
    rest = [f"{name(e)}{until(e, 'resting_until')}" for e in ag.get("resting") or ()
            if e.get("kind") == "standing"]
    if not rest and any(e.get("kind") == "rest" for e in ag.get("resting") or ()):
        rest = ["the standing programming" + until(next(
            e for e in ag["resting"] if e.get("kind") == "rest"))]
    if rest:
        lines.append("Resting: " + "; ".join(rest[:4]) + ".")
    if now_only:
        return lines
    horizon = hi or local_now + timedelta(days=7)
    coming = []
    for e in ag.get("coming_up") or ():
        start = at(e, "starts_at")
        if start is None or start > horizon or (lo and start < lo):
            continue
        when = f"{_say_clock(start)} {_say_day(start, local_now)}"
        if e.get("kind") == "announcement":
            coming.append(f"an announcement at {when}")
        elif e.get("kind") == "standing":
            coming.append(f"{name(e)} from {when}")
    if coming:
        more = f", and {len(coming) - 4} more" if len(coming) > 4 else ""
        lines.append("Coming up: " + "; ".join(coming[:4]) + more + ".")
    return lines


def _status(store, local_now, text: str = "", agenda_fn=None):
    doc = store.read()
    lo, hi, said_when, now_only = _asked_when(text, local_now)
    items = PC.upcoming(doc, local_now) if local_now and not now_only else []
    if lo is not None or hi is not None:
        items = [e for e in items if (lo is None or e["_at"] >= lo) and (hi is None or e["_at"] <= hi)]
    lines = []
    if agenda_fn is not None and local_now is not None:
        try:
            ag = agenda_fn()
            if isinstance(ag, dict) and ag.get("ok"):
                lines = _agenda_lines(ag, local_now, lo, hi, now_only)
        except Exception:  # noqa: BLE001 - the scheduled songs are still answered
            lines = []
    if not items and not lines:
        return _reply(f"Nothing is scheduled{said_when}.", True, None)
    out = []
    if items:
        parts = [f"{_label(e['subject'])} around {_say_clock(e['_at'])} {_say_day(e['_at'], local_now)}"
                 + (" (already lined up)" if e["_state"] == PC.PLACED else "") for e in items[:4]]
        more = f", and {len(items) - 4} more" if len(items) > 4 else ""
        out.append("Scheduled: " + "; ".join(parts) + more + ".")
    return _reply(" ".join(out + lines), True, None)


# --- standing programming by conversation (an administrator's) --------------------------
#
# The Request Line is where programming is said. A standing sentence is read
# whole by programming_standing (or not at all), handed to the calendar's own
# door (programming_admin.save_policy) for its read-back, and stored only
# after the asker's next sentence says yes (OD-A6-03). The station it is for
# is never guessed (Owner Q3): named in the sentence, named by the door, or
# asked. Rests and resumes are any listener's (OD-A6-01) and go through
# programming_actions, the same functions the card's buttons call.

# An answer to a waiting question is the WHOLE sentence ("yes", "okay, do
# it", "no thanks"): a new request that merely starts with "okay" or "no"
# ("Okay, add an announcement at 3:40 ...", "No holiday music on
# weekdays", "cancel the lunch announcement") is read as itself, never as a
# yes or a no to whatever was asked before it (Owner 12-07: context must not
# contaminate routing).
_ANSWER_TAIL = (r"(?:\s*[,.!]?\s*(?:please|thanks|thank\s+you(?:\s+very\s+much)?|do\s+it|go\s+ahead"
                r"|set\s+(?:it|that)\s+up|that'?s\s+(?:right|fine|good|great|perfect|ok(?:ay)?|all)"
                r"|sounds\s+good|never\s*mind|forget\s+(?:it|that)|leave\s+it|not\s+now))*\s*[.!]*\s*$")
_YES = re.compile(r"^\s*(?:yes|yeah|yep|yup|sure|ok(?:ay)?|please\s+do|do\s+it|go\s+ahead|go\s+for\s+it"
                  r"|set\s+(?:it|that)\s+up|confirm(?:ed)?|sounds\s+good|that'?s\s+right|correct"
                  r"|sure\s+thing|absolutely|definitely|please)" + _ANSWER_TAIL, re.I)
_NO = re.compile(r"^\s*(?:no|nope|nah|don'?t|never\s*mind|cancel(?:\s+(?:that|it))?|forget\s+(?:it|that)"
                 r"|stop|leave\s+it|not\s+now|don'?t\s+bother|no\s+thanks?)" + _ANSWER_TAIL, re.I)
_ALL_STATIONS = re.compile(r"\b(?:all|every)\s+(?:the\s+)?(?:stations?|speakers?)\b|\beverywhere\b", re.I)
_THIS_STATION = re.compile(r"^\s*(?:just\s+)?(?:this\s+(?:one|station|speaker)|here|the\s+one\s+(?:that'?s\s+)?"
                           r"playing|the\s+current\s+one)\s*[.!?]*\s*$", re.I)
_EVERYTHING = re.compile(r"^(?:all\s+)?(?:the\s+)?(?:standing\s+|scheduled\s+|recurring\s+)?"
                         r"(?:programming|schedule|program(?:me)?s?)$|^everything\s+scheduled$", re.I)
_TONIGHT = r"(?:\s+(?:for\s+)?(?:tonight|today|now|this\s+evening|the\s+night))?\s*[.!?]*\s*$"
_REST = re.compile(r"^\s*(?:please\s+)?(?:give\s+(?P<a>.+?)\s+a\s+(?:rest|break)|rest\s+(?P<b>.+?)"
                   r"|take\s+a\s+(?:rest|break)\s+from\s+(?P<c>.+?)|pause\s+(?P<d>.+?))" + _TONIGHT, re.I)
_RESUME = re.compile(r"^\s*(?:please\s+)?(?:(?:resume|bring\s+back|restart)\s+(?P<a>.+?)"
                     r"|(?:turn|put|switch)\s+(?P<b>.+?)\s+back\s+on|(?P<c>end\s+the\s+rest))" + _TONIGHT, re.I)
_CANCEL_STANDING = re.compile(r"^\s*(?:please\s+)?(?:cancel|remove|delete|end)\s+the\s+(?:standing|recurring)\s+"
                              r"(?P<what>.+?)(?:\s+(?:programming|policy|schedule|music|rule))?\s*[.!?]*\s*$", re.I)
STANDING_NOT_READ = ("I caught a standing schedule in that but couldn't read all of it, so nothing "
                     "changed. Say it like “play more jazz every morning” or “a Christmas song every "
                     "third song until December 25”, with am or pm on any hours.")


class _Confirms:
    """What an administrator's standing sentence is waiting on, in memory,
    keyed by the door that asked: a yes/no to a proposal, or which station.
    Taken by the very next sentence (answered or dropped); PROPOSAL_TTL."""

    def __init__(self):
        self._items: dict[str, tuple[dict[str, Any], datetime]] = {}
        self._lock = threading.Lock()

    def put(self, key: str | None, item: dict[str, Any], now: datetime) -> None:
        with self._lock:
            self._items[key or "default"] = (item, now + PC.PROPOSAL_TTL)

    def take(self, key: str | None, now: datetime | None) -> dict[str, Any] | None:
        with self._lock:
            got = self._items.pop(key or "default", None)
        if got is None or now is None or now >= got[1]:
            return None
        return got[0]

    def snapshot(self, now: datetime | None) -> list[dict[str, Any]]:
        """What is waiting, READ ONLY (nothing taken): for the card (UI-5)."""
        with self._lock:
            items = list(self._items.items())
        return [{"door": k, "kind": (str(item.get("kind")) if str(item.get("kind") or "")
                                     .startswith("announce_") else f"standing_{item.get('kind')}"),
                 "question": str(item.get("question") or ""),
                 "choices": [dict(c) for c in item.get("choices") or ()], "expires": until}
                for k, (item, until) in items if now is None or now < until]

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


CONFIRMS = _Confirms()

#: The answers a screen offers to a waiting question (UI-5): each is the very
#: sentence a person would type, sent through the same door.
YES_NO = ({"label": "Yes", "say": "yes"}, {"label": "No", "say": "no"})
WHICH_STATION = ({"label": "The one playing", "say": "this one"},
                 {"label": "All stations", "say": "all stations"},
                 {"label": "Never mind", "say": "no"})


def pending_questions(now: datetime | None) -> list[dict[str, Any]]:
    """Every question the Request Line is waiting on an answer to, READ
    ONLY: {door, kind, question, choices, expires (UTC instant)}. `door` is
    who asked (the caller source); only that door's next sentence answers."""
    return [q for q in CONFIRMS.snapshot(now) + PENDING.snapshot(now) if q["question"]]


def _bare_label(label: str) -> str:
    """A subject as it follows "the standing": never "the standing the Beatles"."""
    return re.sub(r"^the\s+", "", str(label), flags=re.I)


def _policies(doc: dict[str, Any], what: str) -> list[dict[str, Any]]:
    """The active standing policies `what` names by their subject."""
    w = re.sub(r"^(?:the|all\s+the|that)\s+", "", " ".join(str(what or "").lower().split()))
    w = re.sub(r"\s+(?:music|songs?|tunes?|programming|stuff|rule)$", "", w).strip(" '\"")
    if not w or w in ("it", "that", "this", "music", "the music"):
        return []
    out = []
    for e in doc.get("entries", {}).values():
        if e.get("kind") != "policy" or e.get("status") != "active":
            continue
        label = str((e.get("subject") or {}).get("label") or "").lower()
        if label and (w == label or w in label.split() or label in w.split() or w == label + "s"):
            out.append(e)
    return out


def _rest_or_resume(text, local_now, store, created_by, created_by_admin):
    """"Give the jazz a rest", "rest the programming tonight", "bring the
    jazz back", "resume the programming". The calendar's only when the words
    name the standing programming as a whole or a subject that IS standing
    programming (resting, for a resume); anything else is the mix's."""
    if local_now is None:
        return None
    import programming_actions as PA
    t = " ".join(str(text or "").split())
    m = _REST.match(t)
    if m:
        what = next((g for g in m.groups() if g), "")
        whole = bool(_EVERYTHING.match(what.strip()))
        if m.group("d") and not whole:
            return None                          # "pause the jazz" is a playback word
        if whole:
            got = PA.back_to_normal(store, now=local_now, caller_is_admin=created_by_admin,
                                    caller_source=created_by)
            return _reply(got["message"], got["ok"], got["reason"])
        hits = _policies(store.read(), what)
        if len(hits) != 1:
            return None
        got = PA.rest_policy(store, hits[0]["id"], now=local_now, caller_is_admin=created_by_admin,
                             caller_source=created_by, confirm=False)
        if got.get("proposal"):
            return _reply(got["message"].replace("Nothing changes until it is confirmed.",
                                                 "Use the What's planned card to confirm it."),
                          False, "confirm_on_card")
        return _reply(got["message"], got["ok"], got["reason"])
    m = _RESUME.match(t)
    if not m:
        return None
    what = (m.group("a") or m.group("b") or "").strip()
    doc = store.read()
    if m.group("c") or _EVERYTHING.match(what):
        ended = PC.resume(store, local_now, target=PC.ALL)
        if not ended:
            return _reply("Nothing is resting.", True, "not_resting") if m.group("c") or \
                _EVERYTHING.match(what) else None
        return _reply("The standing programming is back on.", True, None)
    hits = [e for e in _policies(doc, what) if PC.suspended_by(doc, e["id"], local_now)]
    if len(hits) != 1:
        return None
    got = PA.resume_policy(store, hits[0]["id"], now=local_now)
    return _reply(got["message"], got["ok"], got["reason"])


def _cancel_standing(text, local_now, ctx):
    m = _CANCEL_STANDING.match(" ".join(str(text or "").split()))
    if not m or local_now is None:
        return None
    hits = _policies(ctx["store"].read(), m.group("what"))
    if not hits:
        return None
    if PC.authorize("policy_cancel", caller_is_admin=ctx["admin"]):
        return _reply("Cancelling standing programming for good takes a Home Assistant "
                      "administrator. Anyone can give it a rest for tonight. Nothing changed.",
                      False, "admin_required")
    if len(hits) > 1:
        return _reply("More than one standing entry matches that, so nothing was cancelled. "
                      "Cancel the one you mean from the What's planned card.", False, "ambiguous")
    import programming_admin
    got = programming_admin.cancel_policy(ctx["store"], hits[0]["id"], now=local_now,
                                          caller_source=ctx["created_by"], confirm=False,
                                          attributed_admin=True)
    if not got.get("ok"):
        return _reply(got.get("message") or "Nothing changed.", False, got.get("reason"))
    asked = got["read_back"].replace("Nothing changes until it is confirmed.",
                                     "Nothing changes yet.") + " Shall I cancel it?"
    CONFIRMS.put(ctx["created_by"], {"kind": "cancel", "policy_id": hits[0]["id"],
                                     "question": asked, "choices": YES_NO}, local_now)
    return _reply(asked, True, "confirm")


# --- changing ONE standing entry by conversation (an administrator's) ----------------------
#
# "make the morning jazz start at seven", "move Friday's jazz to the kitchen":
# programming_edit reads the words; the entry they name is found here (asked
# about when more than one fits -- never guessed); the calendar's own door,
# programming_admin.save_policy with the entry's id, validates the change and
# reads it back; it is stored only after the asker's yes, in place (the same
# id, revision + 1), so there is never a second entry.

EDIT_ADMIN_REQUIRED = ("Changing standing programming takes a Home Assistant administrator. "
                       "Anyone can give it a rest for tonight. Nothing changed.")
_ORDINALS = {"first": 0, "1st": 0, "one": 0, "1": 0, "second": 1, "2nd": 1, "two": 1, "2": 1,
             "third": 2, "3rd": 2, "three": 2, "3": 2, "fourth": 3, "4th": 3, "four": 3, "4": 3}
_PICK = re.compile(r"^\s*(?:the\s+)?(?P<n>first|second|third|fourth|1st|2nd|3rd|4th|one|two|three|four|[1-4])"
                   r"(?:\s+one)?\s*[.!?]*\s*$", re.I)
_EDIT_WHICH_MAX = 4


def _brief(entry: dict[str, Any]) -> str:
    """A standing entry in a few words, for telling two apart: its days and hours."""
    s = entry.get("schedule") or {}
    wd = s.get("weekdays") or []
    days = ("every day" if not wd or len(wd) == 7 else "weekdays" if wd == [0, 1, 2, 3, 4]
            else "weekends" if wd == [5, 6] else ", ".join(PC._DAYS[i] for i in wd))
    hours = ("all day" if not s.get("time_start")
             else f"{PC._say_time(s['time_start'])} to {PC._say_time(s['time_end'])}")
    where = (" on every station" if entry.get("scope") == PC.ALL_STATIONS
             else f" on {entry['station_name']}" if entry.get("station_name") else "")
    return f"{days}, {hours}{where}"


def _narrow(hits: list[dict[str, Any]], tgt) -> list[dict[str, Any]]:
    """The entries the target's own words fit. An entry that names the day or
    the hours outright beats one that merely includes them (every day, all
    day): "Friday's jazz" is the Friday entry, when there is one."""
    import programming_edit as PE
    exact, loose = [], []
    for e in hits:
        s = e.get("schedule") or {}
        wd = s.get("weekdays") or []
        fits, named = True, True
        if tgt.weekday is not None:
            fits &= not wd or tgt.weekday in wd
            named &= bool(wd) and tgt.weekday in wd
        if tgt.days is not None:
            fits &= not wd or bool(set(wd) & set(tgt.days))
            named &= bool(wd) and set(wd) <= set(tgt.days)
        if tgt.part is not None:
            a, b = PE.PS._PARTS[tgt.part]
            if s.get("time_start"):
                lo, hi = PE._minutes(s["time_start"]), PE._minutes(s["time_end"])
                hi = hi + 1440 if hi <= lo else hi
                pa, pb = PE._minutes(a), PE._minutes(b)
                fits &= lo < pb and pa < hi
            else:
                named = False
        if fits:
            (exact if named and (tgt.weekday is not None or tgt.days is not None
                                 or tgt.part is not None) else loose).append(e)
    return exact or loose


def _edit_standing(text, local_now, ctx):
    import programming_edit as PE
    if local_now is None:
        return None
    ed = PE.parse(text, local_now.date())
    if ed is None:
        return None
    if ed.kind == "station" and not ed.target.narrowed():
        # "move the jazz to the kitchen" may well be about playback: the
        # standing entry is moved only when the words say which one
        return None
    hits = _policies(ctx["store"].read(), ed.target.subject)
    if not hits:
        if ed.target.standing_word:
            return _reply(f"There's no standing {ed.target.subject} to change, so nothing "
                          "changed.", False, "no_such_policy")
        return None
    if PC.authorize("policy_edit", caller_is_admin=ctx["admin"]):
        return _reply(EDIT_ADMIN_REQUIRED, False, "admin_required")
    hits = _narrow(hits, ed.target)
    if not hits:
        return _reply(f"None of the standing {ed.target.subject} fits that, so nothing "
                      "changed.", False, "no_match")
    if len(hits) > 1:
        return _ask_which(hits, ed, local_now, ctx)
    return _edit_one(hits[0], ed, local_now, ctx)


def _ask_which(hits, ed, local_now, ctx):
    if len(hits) > _EDIT_WHICH_MAX:
        return _reply(f"More than {_EDIT_WHICH_MAX} standing entries match that, so nothing "
                      "changed. Change the one you mean from the What's planned card, or name "
                      "its day or time.", False, "ambiguous")
    hits = sorted(hits, key=lambda e: e["id"])
    names = ["first", "second", "third", "fourth"]
    listed = "; ".join(f"the {names[i]}, {_brief(e)}" for i, e in enumerate(hits))
    asked = (f"There are {len(hits)} standing {ed.target.subject} entries: {listed}. "
             "Which one did you mean? Nothing changed yet.")
    CONFIRMS.put(ctx["created_by"], {
        "kind": "edit_which", "ids": [e["id"] for e in hits], "edit": ed, "question": asked,
        "choices": tuple({"label": _brief(e), "say": f"the {names[i]} one"}
                         for i, e in enumerate(hits)) + ({"label": "Never mind", "say": "no"},)},
        local_now)
    return _reply(asked, True, "which_entry")


def _edit_one(entry, ed, local_now, ctx):
    import programming_edit as PE
    label = str((entry.get("subject") or {}).get("label") or ed.target.subject)
    fields: dict[str, Any] = {"policy_id": entry["id"], "mode": entry.get("mode"),
                              "subject": entry.get("source_text") or label}
    if ed.kind in ("start", "end", "hours"):
        pairs, why = PE.settle_hours(ed, entry.get("schedule") or {})
        if why == "no_hours":
            return _reply(f"The standing {_bare_label(label)} isn't set to hours, so there's no "
                          f"{'start' if ed.kind == 'start' else 'end'} to move. Say the hours, "
                          f"like “change the {label} to 7 am to 11 am”. Nothing changed.",
                          False, "no_hours")
        if not pairs:
            return _reply("Those hours don't fit together, so nothing changed. Say them with "
                          "am or pm, like “from 7 am to 11 am”.", False, "bad_hours")
        if len(pairs) > 1:
            say = [f"{PC._say_time(a)} to {PC._say_time(b)}" for a, b in pairs]
            asked = f"Did you mean {say[0]} or {say[1]}? Nothing changed yet."
            CONFIRMS.put(ctx["created_by"], {
                "kind": "edit_ampm", "policy_id": entry["id"], "pairs": pairs, "base": fields,
                "question": asked,
                "choices": ({"label": say[0], "say": "the first one"},
                            {"label": say[1], "say": "the second one"},
                            {"label": "Never mind", "say": "no"})}, local_now)
            return _reply(asked, True, "clarify")
        fields["time_start"], fields["time_end"] = pairs[0]
    else:
        if ed.kind == "every" and entry.get("mode") == "avoid":
            return _reply(f"The standing {_bare_label(label)} keeps it out, so it has no “every so many "
                          "songs”. Nothing changed.", False, "not_a_cadence")
        fields.update(ed.fields)
    return _propose_edit(entry, fields, local_now, ctx)


def _propose_edit(entry, fields, local_now, ctx):
    import programming_admin
    got = programming_admin.save_policy(
        ctx["store"], fields, now=local_now, catalog_fn=ctx["catalog_fn"],
        caller_source=ctx["created_by"], confirm=False, station_fn=ctx.get("station_fn"),
        attributed_admin=True)
    if not got.get("ok"):
        return _reply(got.get("message") or "Nothing changed.", False, got.get("reason"))
    label = str((entry.get("subject") or {}).get("label") or "programming")
    asked = (f"I'd change the standing {_bare_label(label)} to {got.get('said') or ''} Nothing changes yet. "
             "Shall I make that change?")
    CONFIRMS.put(ctx["created_by"], {"kind": "edit", "fields": fields, "question": asked,
                                     "choices": YES_NO}, local_now)
    return _reply(asked, True, "confirm")


def _edit_answer(waiting, t, local_now, ctx):
    """An answer to "which one?" or "am or pm?" for an edit; None when the
    sentence is not one (the question is dropped)."""
    kind = waiting["kind"]
    if _NO.match(t):
        return _reply("Okay, nothing changed.", True, "dropped")
    doc = ctx["store"].read()
    if kind == "edit_which":
        ids = [i for i in waiting["ids"] if (doc["entries"].get(i) or {}).get("status") == "active"]
        m = _PICK.match(t)
        pick = None
        if m and _ORDINALS[m.group("n").lower()] < len(waiting["ids"]):
            want = waiting["ids"][_ORDINALS[m.group("n").lower()]]
            pick = want if want in ids else None
        else:
            import programming_edit as PE
            tgt = PE._read_target(f"{t} {waiting['edit'].target.subject}")
            if tgt is not None and (tgt.weekday is not None or tgt.days is not None
                                    or tgt.part is not None):
                left = _narrow([doc["entries"][i] for i in ids], tgt)
                pick = left[0]["id"] if len(left) == 1 else None
        if pick is None:
            return None
        return _edit_one(doc["entries"][pick], waiting["edit"], local_now, ctx)
    m = _PICK.match(t)
    idx = _ORDINALS[m.group("n").lower()] if m else None
    if idx is None:
        got = _read_answer(t)
        if got is None or got[2] not in ("am", "pm"):
            return None
        pm = got[2] == "pm"
        idx = next((i for i, (a, _b) in enumerate(waiting["pairs"])
                    if (_hm_minutes(a) >= 720) == pm), None)
    if idx is None or idx >= len(waiting["pairs"]):
        return None
    entry = doc["entries"].get(waiting["policy_id"])
    if not isinstance(entry, dict) or entry.get("status") != "active":
        return _reply("That standing entry isn't active anymore, so nothing changed.", False,
                      "no_such_policy")
    fields = dict(waiting["base"])
    fields["time_start"], fields["time_end"] = waiting["pairs"][idx]
    return _propose_edit(entry, fields, local_now, ctx)


def _hm_minutes(hhmm: str) -> int:
    h, m = str(hhmm).split(":")
    return int(h) * 60 + int(m)


def _propose_standing(text, local_now, ctx, fields=None, bind_queue=None):
    import programming_admin
    import programming_standing
    if local_now is None:
        return _reply("I can't tell the station's time right now, so nothing changed.", False,
                      "station_clock_unknown")
    if fields is None:
        fields = programming_standing.parse(text, local_now.date())
        if fields is None:
            return _reply(STANDING_NOT_READ, False, "standing_not_understood")
        if ctx.get("player") and not fields.get("player") and not fields.get("all_stations"):
            fields["player"] = ctx["player"]
    if (bind_queue is None and not fields.get("player") and not fields.get("all_stations")
            and ctx.get("only_station_fn") is not None):
        # ONE speaker can carry ParlorWave: "which speaker?" has one answer,
        # so it is not asked (12-08). The read-back names that speaker and
        # the proposal still waits for a yes -- never silent, never global.
        try:
            only = ctx["only_station_fn"]()
        except Exception:  # noqa: BLE001 - unknown: the question is asked
            only = None
        if only:
            bind_queue = str(only[0])
            fields = dict(fields, station_name=str(only[1] or ""))
    got = programming_admin.save_policy(
        ctx["store"], fields, now=local_now, catalog_fn=ctx["catalog_fn"],
        caller_source=ctx["created_by"], confirm=False, station_fn=ctx.get("station_fn"),
        attributed_admin=True, bind_queue=bind_queue)
    if got.get("reason") in ("station_required", "ambiguous_station"):
        asked = "Which speaker is that for, or all stations? Nothing is set up yet."
        CONFIRMS.put(ctx["created_by"], {"kind": "scope", "fields": fields, "question": asked,
                                         "choices": WHICH_STATION}, local_now)
        return _reply(asked, False, "which_station")
    if not got.get("ok"):
        return _reply(got.get("message") or "Nothing changed.", False, got.get("reason"))
    asked = got["read_back"].replace("Nothing is stored until it is confirmed.",
                                     "Nothing is scheduled yet.") + " Shall I set that up?"
    CONFIRMS.put(ctx["created_by"], {"kind": "save", "fields": fields, "bind_queue": bind_queue,
                                     "question": asked, "choices": YES_NO}, local_now)
    return _reply(asked, True, "confirm")


def _confirm_answer(waiting, text, local_now, ctx):
    """The asker's next sentence after a proposal or the station question;
    None when it is neither an answer (the wait is over, the sentence is
    read as usual)."""
    import programming_admin
    t = " ".join(str(text or "").split())
    kind = waiting.get("kind")
    if local_now is None:
        return _reply("I can't tell the station's time right now, so nothing changed.", False,
                      "station_clock_unknown")
    if not ctx["admin"]:
        return None                              # a different caller's yes confirms nothing
    if kind in ("edit_which", "edit_ampm"):
        return _edit_answer(waiting, t, local_now, ctx)
    if kind == "scope":
        fields = dict(waiting["fields"])
        if _NO.match(t):
            return _reply("Okay, nothing was set up.", True, "dropped")
        if _YES.match(t):
            # "yes" names no speaker (Owner 12-07 check: it was set up "on
            # yes"); the question stands, said more plainly
            asked = ("Which speaker should it play on: the one playing now, a speaker by name, "
                     "or all stations? Nothing is set up yet.")
            CONFIRMS.put(ctx["created_by"], dict(waiting, question=asked), local_now)
            return _reply(asked, False, "which_station")
        if _ALL_STATIONS.search(t):
            fields["all_stations"] = True
            return _propose_standing(t, local_now, ctx, fields=fields)
        if _THIS_STATION.match(t):
            how, where = ("unknown", None)
            if ctx.get("station_fn") is not None:
                try:
                    how, where = ctx["station_fn"](None)
                except Exception:  # noqa: BLE001 - never guessed
                    how, where = "unknown", None
            if how != "single" or not where:
                return _reply("I can't tell which station is the one playing right now, so "
                              "nothing was set up. Name the speaker, or say all stations.",
                              False, "station_unknown")
            return _propose_standing(t, local_now, ctx, fields=fields, bind_queue=str(where))
        name = re.sub(r"^(?:on|in|for)\s+|^the\s+|\s+(?:speaker|station)$", "", t.strip(" .!?"),
                      flags=re.I).strip()
        if name and len(name.split()) <= 4 and not has_calendar_horizon_words(t):
            fields["player"] = name
            return _propose_standing(t, local_now, ctx, fields=fields)
        return None
    if _NO.match(t):
        return _reply("Okay, nothing was set up." if kind == "save"
                      else "Okay, nothing changed." if kind == "edit" else "Okay, it stays.",
                      True, "dropped")
    if not _YES.match(t):
        return None
    if kind == "cancel":
        got = programming_admin.cancel_policy(ctx["store"], waiting["policy_id"], now=local_now,
                                              caller_source=ctx["created_by"], confirm=True,
                                              attributed_admin=True)
        return _reply(got.get("read_back") or got.get("message") or "", bool(got.get("ok")),
                      got.get("reason"))
    if kind == "edit":
        got = programming_admin.save_policy(
            ctx["store"], waiting["fields"], now=local_now, catalog_fn=ctx["catalog_fn"],
            caller_source=ctx["created_by"], confirm=True, station_fn=ctx.get("station_fn"),
            attributed_admin=True)
        if not got.get("ok"):
            return _reply(got.get("message") or "Nothing changed.", False, got.get("reason"))
        out = _reply(f"Changed. It's now {got.get('said') or ''}", True, None)
        out["policy"] = (got.get("policy") or {}).get("id")
        return out
    got = programming_admin.save_policy(
        ctx["store"], waiting["fields"], now=local_now, catalog_fn=ctx["catalog_fn"],
        caller_source=ctx["created_by"], confirm=True, station_fn=ctx.get("station_fn"),
        attributed_admin=True, bind_queue=waiting.get("bind_queue"))
    if not got.get("ok"):
        return _reply(got.get("message") or "Nothing changed.", False, got.get("reason"))
    label = str(((got.get("policy") or {}).get("subject") or {}).get("label") or "programming")
    out = _reply(f"{got['read_back']} It shows on the What's planned card; to remove it, say "
                 f"“cancel the standing {_bare_label(label)}”.", True, None)
    out["policy"] = (got.get("policy") or {}).get("id")
    return out


#: Words in "cancel the ..." that can only be about the schedule ("the 11
#: o'clock song", "the 3 pm one", "the scheduled song").
_SCHEDULE_WORDS = re.compile(r"\b(?:\d{1,2}(?::\d\d)?\s*(?:o'?clock|am|pm|a\.m\.|p\.m\.)"
                             r"|o'?clock|scheduled)\b", re.I)


def _cancel_focus(store, local_now, created_by, withdraw_fn, mix_focus_fn):
    """"Cancel that" when the conversation's focus is the one-shot this door
    just committed -- and that is newer than the mix conversation's own
    focus. None otherwise: the words are the mix's (N6 section 3: "cancel
    that" about a mix never cancels a calendar one-shot)."""
    foc = PC.FOCUS.get(created_by, local_now)
    if foc is None:
        return None
    entry_id, at = foc
    mix_at = None
    if mix_focus_fn is not None:
        try:
            mix_at = mix_focus_fn()
        except Exception:  # noqa: BLE001 - unreadable: the calendar's focus stands
            mix_at = None
    if mix_at is not None and mix_at > at:
        return None
    got = _cancel(store, local_now, None, withdraw_fn, target_id=entry_id)
    PC.FOCUS.drop(created_by)
    return got


def _cancel(store, local_now, what, withdraw_fn=None, target_id=None):
    doc = store.read()
    items = PC.upcoming(doc, local_now) if local_now else []
    if target_id is not None:
        target = next((e for e in items if e["id"] == target_id), None)
        if target is None:
            return _reply("That one isn't scheduled anymore.", True, None)
    elif not items:
        # only words that can be about the schedule are answered here; any
        # other "cancel the <x>" is the mix's ("cancel the Beatles part")
        if what is None or not _SCHEDULE_WORDS.search(what):
            return None
        return _reply("Nothing is scheduled to cancel.", True, None)
    elif what is None:
        return None
    elif what == _SCHEDULED_ONE:
        if len(items) > 1:
            return _reply("More than one song is scheduled: "
                          + "; ".join(f"{_label(e['subject'])} around {_say_clock(e['_at'])}"
                                      for e in items[:4])
                          + ". Which one should I cancel? Nothing was cancelled.",
                          False, "ambiguous")
        target = items[0]
    else:
        w = what.lower()
        hits = [e for e in items if w.replace("song", "").strip(" '") and (
            w.replace(" song", "").strip() in _label(e["subject"]).lower()
            or re.search(rf"\b{_say_clock(e['_at']).split(':')[0]}\b", w))]
        if len(hits) != 1:
            return None if not hits else _reply(
                "More than one scheduled song matches that, so nothing was cancelled. "
                "Which one?", False, "ambiguous")
        target = hits[0]
    # the calendar first, then the mix program: once the entry is cancelled
    # no boundary projects it again, and a request still WAITING on the
    # program is taken back before the executor can place it (PC-ACC-39).
    # One already handed to Music Assistant stays there (PC-ISS-05).
    if not PC.cancel(store, target["id"], local_now):
        return _reply("That one isn't scheduled anymore.", True, None)
    # the ledger as it is NOW: a boundary may have projected it since `doc`
    led = dict(PC.state_of(store.read(), target["id"]))
    where = "absent"
    if led.get("queue_id") and withdraw_fn is not None:
        try:
            where = withdraw_fn(led) or "absent"
        except Exception:  # noqa: BLE001 - said as lined up: never claim it is gone
            where = "queued"
    if target["_state"] == PC.PLACED or where == "queued":
        return _reply(f"Okay, I've taken {_label(target['subject'])} off the schedule. It's already "
                      "lined up in the queue, so it'll still play.", True, None)
    return _reply(f"Cancelled: {_label(target['subject'])} around {_say_clock(target['_at'])} "
                  f"{_say_day(target['_at'], local_now)}.", True, None)
