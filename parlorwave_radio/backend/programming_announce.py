"""Cancelling, rewording or moving ONE waiting announcement by conversation.

    "cancel the dinner announcement"
    "cancel tonight's dinner announcement"
    "cancel the announcement about the bake sale"
    "cancel the 6 pm announcement"
    "change the dinner announcement to say Dinner is at seven"
    "move the dinner announcement to six thirty"
    "move the school reminder to 7:15 every weekday"

Read here, acted on by the same door the What's planned card uses
(programming_actions.announcement), so a conversation and a button can never
disagree about who may do what:

  * a Request Line announcement waiting for the next song: anyone, as anyone
    may ask for one (it has no time, so it is never moved);
  * a calendar announcement: only one on the designated announcements
    calendar, by an administrator; every other calendar is read only and is
    said to be.

Nothing is guessed: two announcements that fit are asked about ("which
one?"); an occurrence of a repeating one is asked about ("just that one, or
every one after it?") unless the words said it ("tonight's", "every");
and every change is read back and made only after a yes, on the asker's very
next sentence (the calendar's proposal store, CONFIRMS, keyed by the door
that asked; PROPOSAL_TTL). A day word ("tonight's", "tomorrow's",
"Friday's") narrows which occurrence is meant. A new time with no am/pm
keeps the half of the day the announcement had ("six thirty" for a 6 PM
dinner is 6:30 PM).

Scheduling a NEW announcement ("announce dinner at six") is
announce_schedule's.

Only waiting announcements are offered: one on its way to the speaker, or
finished, is left exactly as it is. Never raises; returns None for a
sentence that is not about changing an announcement.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

_LEAD = r"^\s*(?:(?:hey,?\s+)?dj\s*[,:]?\s+)?(?:(?:please|can\s+you|could\s+you|would\s+you)\s+)?"
_CANCEL = re.compile(_LEAD + r"(?:cancel|delete|remove|drop|skip|scrap|call\s+off)\s+"
                     r"(?P<what>(?:.+?\s)?announcements?\b.*?)\s*(?:,?\s*please)?[.!?]*\s*$", re.I)
_WHAT = r"(?P<what>(?:.+?\s)?announcement(?:\s+(?:about|for|on)\s+.+?)?)"
_EDIT_SAY = re.compile(_LEAD + r"(?:change|edit|reword|update|make|set)\s+" + _WHAT
                       + r"\s+(?:to\s+)?(?:say|read)\s*[:,]?\s*(?P<words>.+?)\s*$", re.I)
_EDIT_TO = re.compile(_LEAD + r"(?:change|edit|reword|update)\s+" + _WHAT
                      + r"\s+to\s*[:,]?\s*(?P<words>.+?)\s*$", re.I)
_MOVE = re.compile(_LEAD + r"(?:move|reschedule|push|shift|change|switch|put)\s+" + _WHAT
                   + r"\s+(?:back\s+|forward\s+|up\s+)?(?:to|for|until|till)\s+(?P<when>.+?)\s*[.!?]*\s*$",
                   re.I)
_STOP = {"the", "a", "an", "my", "our", "your", "that", "this", "these", "those", "about", "for",
         "on", "says", "saying", "say", "one", "announcement", "announcements", "all", "every",
         "next", "upcoming", "scheduled", "waiting", "pending", "today's", "tonight's", "is",
         "to", "of", "at", "it", "today", "tonight", "tomorrow", "tomorrow's", "reminder",
         "reminders", "each", "whole", "series", "repeating", "recurring", "just", "only"}
_DAY_NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_DAY_OF = re.compile(r"\b(?P<d>today|tonight|tomorrow|" + "|".join(_DAY_NAMES) + r")(?:'s|s)?\b", re.I)
#: the words that say which occurrences of a repeating one
_SERIES_WORDS = re.compile(r"\b(?:every|all|each|whole|series|repeating|recurring|from\s+now\s+on|for\s+good"
                           r"|always|daily|weekday|weekdays|weekly)\b", re.I)
_ONE_WORDS = re.compile(r"\b(?:today'?s|tonight'?s|tomorrow'?s|(?:" + "|".join(_DAY_NAMES)
                        + r")'s|just|only|this\s+one|next\s+one|once)\b", re.I)
_PICK_ONE = re.compile(r"^\s*(?:just\s+|only\s+)?(?:(?:that|this|the\s+next|the\s+first)\s+one|that|this|it"
                       r"|once|just\s+(?:today|tonight|tomorrow|the\s+once)|only\s+(?:today|tonight|tomorrow))"
                       r"(?:\s+(?:one|time))?\s*[.!?]*\s*$", re.I)
_PICK_ALL = re.compile(r"^\s*(?:(?:every|each)(?:\s+(?:one|time|day|week))?|all(?:\s+of\s+them)?|both|the\s+whole"
                       r"(?:\s+(?:thing|series))?|from\s+now\s+on|for\s+good|every\s+one(?:\s+after\s+(?:it|that))?"
                       r"|that\s+one\s+and\s+(?:every|all)\s+.*|always)\s*[.!?]*\s*$", re.I)
_CLOCK = re.compile(r"\b(?P<h>1[0-2]|0?[1-9])(?::(?P<m>[0-5]\d))?\s*(?P<ap>a\.?m\.?|p\.?m\.?)(?!\w)"
                    r"|\b(?P<word>noon|midnight)\b", re.I)
_ONLY_A_TIME = re.compile(
    r"^(?:at\s+|for\s+|until\s+)?(?:(?:1[0-2]|0?[1-9])(?::[0-5]\d)?|one|two|three|four|five|six|seven"
    r"|eight|nine|ten|eleven|twelve|noon|midnight|tonight|today|tomorrow|later)"
    r"(?:\s*(?:o'?clock|a\.?m\.?|p\.?m\.?|tonight|today|tomorrow|in the (?:morning|evening|afternoon)))*"
    r"\s*[.!?]*$", re.I)
_PICK_WORDS = {"first": 0, "1st": 0, "one": 0, "1": 0, "second": 1, "2nd": 1, "two": 1, "2": 1,
               "third": 2, "3rd": 2, "three": 2, "3": 2, "fourth": 3, "4th": 3, "four": 3, "4": 3}
_PICK = re.compile(r"^\s*(?:the\s+)?(?P<n>first|second|third|fourth|1st|2nd|3rd|4th|one|two|three"
                   r"|four|[1-4])(?:\s+one)?\s*[.!?]*\s*$", re.I)
WHICH_MAX = 4
_NAMES = ("first", "second", "third", "fourth")


def read(text: str) -> tuple[str, str, str | None] | None:
    """("cancel" | "edit" | "move", the words naming the announcement, the
    new words or the new time, or None), or None when the sentence is not
    about changing one."""
    t = " ".join(str(text or "").split())
    m = _CANCEL.match(t)
    if m:
        return "cancel", m.group("what"), None
    m = _MOVE.match(t)
    if m and _new_time(m.group("when")) is not None:
        return "move", m.group("what"), m.group("when").strip()
    for rx in (_EDIT_SAY, _EDIT_TO):
        m = rx.match(t)
        if m:
            words = m.group("words").strip()
            q = re.match(r'^["“\'](.+?)["”\']([.!?]*)$', words)
            if q:
                words = q.group(1).strip() + q.group(2)
            return "edit", m.group("what"), words
    return None


def _tokens(s: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9']+", str(s or "").lower()) if w not in _STOP]


def _clock_of(what: str) -> tuple[int, int] | None:
    m = _CLOCK.search(what or "")
    if not m:
        return None
    if m.group("word"):
        return (12, 0) if m.group("word").lower() == "noon" else (0, 0)
    h, mm = int(m.group("h")), int(m.group("m") or 0)
    pm = m.group("ap").lower().startswith("p")
    return ((h % 12) + (12 if pm else 0), mm)


def _fits(row: dict[str, Any], what: str, local_now: datetime | None = None) -> bool:
    clock = _clock_of(what)
    rest = _CLOCK.sub(" ", what or "")
    try:
        t = datetime.fromisoformat(str(row.get("start")))
    except (TypeError, ValueError):
        t = None
    if clock is not None:
        if t is None or (t.hour, t.minute) != clock:
            return False
    day = _DAY_OF.search(rest)
    if day and local_now is not None and row.get("source") != "request_line":
        if t is None or t.astimezone(local_now.tzinfo).date() != _date_of(day.group("d"),
                                                                           local_now):
            return False
    rest = _DAY_OF.sub(" ", rest)
    want = _tokens(rest)
    have = set(_tokens(row.get("payload")))
    have |= {w.rstrip("s") for w in have}
    return all(w in have or w.rstrip("s") in have for w in want)


def _date_of(word: str, local_now: datetime):
    w = word.lower()
    today = local_now.date()
    if w in ("today", "tonight"):
        return today
    if w == "tomorrow":
        return today + timedelta(days=1)
    return today + timedelta(days=(_DAY_NAMES.index(w) - today.weekday()) % 7)


def _new_time(words: str | None):
    """The When a move's words name (announce_schedule's reading), or None
    when they are not wholly a time."""
    import announce_schedule as AS
    for cand in (words or "", "at " + (words or "")):
        w = AS.When()
        rest, ok = AS._take_prefix(cand.strip(), w)
        if ok and not w.empty and not rest.strip(" .!?") and w.relative is None:
            return w
    return None


def _move_to(row: dict[str, Any], w, local_now: datetime) -> datetime | None:
    """Where a move puts this occurrence: its own day unless one is named;
    with no am/pm, the half of the day nearest to where it was."""
    import announce_schedule as AS
    try:
        t0 = datetime.fromisoformat(str(row.get("start"))).astimezone(local_now.tzinfo)
    except (TypeError, ValueError):
        return None
    d = AS._day_of(w, local_now) if w.day else t0.date()
    if w.hour is None:
        h, m = t0.hour, t0.minute
    else:
        mer = w.meridiem or (("am" if w.part == "morning" else "pm") if w.part else None)
        if mer is None:
            was = t0.hour * 60 + t0.minute
            mer = min(("am", "pm"), key=lambda x: abs(AS._h24(w.hour, x) * 60 + w.minute - was))
        h, m = AS._h24(w.hour, mer), w.minute
    return AS._at(d, h, m, local_now)


def _when(row: dict[str, Any]) -> str:
    if row.get("source") == "request_line":
        return " waiting for the next song"
    try:
        t = datetime.fromisoformat(str(row.get("start")))
    except (TypeError, ValueError):
        return ""
    return " at " + t.strftime("%I:%M %p").lstrip("0")


def _quote(words: Any) -> str:
    import programming_actions
    return programming_actions._quote(words)


def _reply(text: str, ok: bool, reason: str | None) -> dict[str, Any]:
    return {"handled": True, "ok": ok, "reason": reason, "reply": text}


def _rows() -> list[dict[str, Any]]:
    import announcements
    return list(announcements.agenda_snapshot().get("occurrences") or [])


def handle(text: str, local_now: datetime | None, door: str | None,
           admin: bool) -> dict[str, Any] | None:
    """The answer to a sentence about changing an announcement, or None."""
    got = read(text)
    if got is None:
        return None
    op, what, words = got
    if op == "edit" and _ONLY_A_TIME.match(words or ""):
        if _new_time(words) is None:
            return _reply("I can change an announcement's words or its time; I couldn't tell "
                          "which time that is. Nothing changed.", False, "time_not_words")
        op = "move"
    if local_now is None:
        return _reply("I can't tell the station's time right now, so nothing changed.", False,
                      "station_clock_unknown")
    try:
        rows = _rows()
    except Exception:  # noqa: BLE001 -- a store that cannot be read changes nothing
        return _reply("I can't read the announcements right now, so nothing changed.", False,
                      "announcements_store_unavailable")
    fits = [r for r in rows if _fits(r, what, local_now)]
    waiting = [r for r in fits if str(r.get("state")) in ("scheduled", "invalid")
               and (r.get("source") != "request_line" or str(r.get("state")) == "scheduled")]
    if not waiting:
        if any(str(r.get("state")).startswith("committed") for r in fits):
            return _reply("That announcement is already on its way to the speaker, so it can't "
                          "be changed now.", False, "on_its_way")
        about = " ".join(_tokens(_DAY_OF.sub(" ", _CLOCK.sub(" ", what))))
        return _reply("I don't see a waiting announcement" + (f" about {about}" if about else "")
                      + ", so nothing changed.", False, "no_such_announcement")
    waiting = _one_per_series(waiting)
    if len(waiting) > WHICH_MAX:
        return _reply(f"More than {WHICH_MAX} announcements fit that, so nothing changed. Name "
                      "it by its words or its time, or use the What's planned card.", False,
                      "ambiguous")
    if len(waiting) > 1:
        return _ask_which(waiting, op, words, local_now, door, text)
    return _propose(waiting[0], op, words, local_now, door, admin, said=text)


def _one_per_series(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The occurrences of ONE repeating calendar announcement are one thing
    to ask about: its next one stands for them (a day word already chose)."""
    rows = sorted(rows, key=lambda r: (str(r.get("start") or ""), str(r.get("id"))))
    seen: set[tuple[str, str]] = set()
    out = []
    for r in rows:
        if r.get("recurring") is True:
            key = (str(r.get("source")), str(r.get("payload")))
            if key in seen:
                continue
            seen.add(key)
        out.append(r)
    return out


def _ask_which(rows, op, words, local_now, door, said=""):
    import programming_intent as PI
    rows = sorted(rows, key=lambda r: (str(r.get("start") or ""), str(r.get("id"))))
    listed = "; ".join(f"the {_NAMES[i]}, {_quote(r.get('payload'))}{_when(r)}"
                       for i, r in enumerate(rows))
    asked = (f"There are {len(rows)} announcements that fit: {listed}. Which one did you mean? "
             "Nothing changed yet.")
    PI.CONFIRMS.put(door, {
        "kind": "announce_which", "ids": [str(r["id"]) for r in rows], "op": op,
        "words": words, "said": said, "question": asked,
        "choices": tuple({"label": f"{_quote(r.get('payload'))}{_when(r)}",
                          "say": f"the {_NAMES[i]} one"} for i, r in enumerate(rows))
        + ({"label": "Never mind", "say": "no"},)}, local_now)
    return _reply(asked, True, "which_entry")


def _scope_of(said: str) -> str | None:
    if _SERIES_WORDS.search(said or ""):
        return "series"
    if _ONE_WORDS.search(said or ""):
        return "one"
    return None


def _propose(row, op, words, local_now, door, admin, scope=None, said=""):
    """Validate with the card's own door (nothing is changed), then read the
    change back and wait for a yes."""
    import announcements as AN
    import programming_actions as PA
    import programming_intent as PI
    oid = str(row["id"])
    try:
        occ = AN.action_view(oid)
    except AN.StoreUnavailable:
        occ = None
    if occ is None:
        return _reply("That announcement isn't scheduled anymore.", False, "no_such_announcement")
    if occ["typed"]:
        if op == "move":
            return _reply("That announcement waits for the next song, so it has no time to "
                          "move. Nothing changed.", False, "not_offered")
        why = AN.changeable(occ)
        if why:
            return _reply(PA._WHY_NOT[why], False, why)
        if op == "edit":
            new, bad = AN.new_words(occ, words)
            if bad:
                return _reply(f"{PA._BAD_WORDS} Nothing changed.", False, bad)
            if new == occ.get("payload"):
                return _reply(PA._WHY_NOT["unchanged"], False, "unchanged")
            words = new
        asked = (f"I'd cancel the announcement {_quote(occ.get('payload'))}{_when(row)}."
                 if op == "cancel" else
                 f"I'd change the announcement{_when(row)} from {_quote(occ.get('payload'))} to "
                 f"{_quote(words)}.") + " Nothing changes yet. Shall I?"
        PI.CONFIRMS.put(door, {"kind": f"announce_{op}", "oid": oid, "text": words,
                               "question": asked, "choices": PI.YES_NO}, local_now)
        return _reply(asked, True, "confirm")
    new_start = None
    if op == "move":
        w = _new_time(words)
        moved = _move_to(row, w, local_now) if w is not None else None
        if moved is None:
            return _reply("I couldn't tell which time that is, so nothing changed.", False,
                          "time_not_words")
        new_start = moved.isoformat()
        if w.repeat and scope is None:
            scope = "series"
    if scope is None and occ.get("recurring"):
        scope = _scope_of(said)
    action = {"cancel": PA.CANCEL, "edit": PA.EDIT, "move": PA.MOVE}[op]
    check = PA.announcement(oid, action, now=local_now, caller_is_admin=admin, text=words,
                            confirm=False, scope=scope or "one", new_start=new_start)
    if not check.get("ok"):
        return _reply(check.get("message") or "Nothing changed.", False, check.get("reason"))
    if scope is None and occ.get("recurring"):
        when = _when(row)
        day = ""
        try:
            day = " on " + datetime.fromisoformat(str(row.get("start"))).strftime("%A")
        except (TypeError, ValueError):
            pass
        asked = (f"{_quote(occ.get('payload'))} repeats. Just the one{day}{when}, or that one "
                 "and every one after it? Nothing changed yet.")
        PI.CONFIRMS.put(door, {"kind": "announce_scope", "oid": oid, "op": op, "words": words,
                               "question": asked,
                               "choices": ({"label": "Just that one", "say": "just that one"},
                                           {"label": "Every one", "say": "every one"},
                                           {"label": "Never mind", "say": "no"})}, local_now)
        return _reply(asked, True, "which_scope")
    if op == "edit":
        words, _ = AN.new_words(occ, words)
    asked = str(check.get("message") or "").replace(" Nothing changes until it is confirmed.",
                                                    "") + " Nothing changes yet. Shall I?"
    PI.CONFIRMS.put(door, {"kind": f"announce_{op}", "oid": oid, "text": words,
                           "scope": scope or "one", "new_start": new_start,
                           "question": asked, "choices": PI.YES_NO}, local_now)
    return _reply(asked, True, "confirm")


def answer(waiting: dict[str, Any], text: str, local_now: datetime | None, door: str | None,
           admin: bool) -> dict[str, Any] | None:
    """The asker's next sentence after "which one?", "just that one?" or a
    read-back; None when it is not an answer (the sentence is read as usual)."""
    import programming_actions as PA
    import programming_intent as PI
    t = " ".join(str(text or "").split())
    kind = waiting.get("kind")
    if kind == "announce_schedule":
        import announce_schedule
        return announce_schedule.answer(waiting, text, local_now, door)
    if kind in ("announce_which", "announce_scope"):
        if PI._NO.match(t):
            return _reply("Okay, nothing changed.", True, "dropped")
        scope = None
        if kind == "announce_which":
            m = _PICK.match(t)
            ids = waiting.get("ids") or []
            if not m or _PICK_WORDS[m.group("n").lower()] >= len(ids):
                return None
            oid = ids[_PICK_WORDS[m.group("n").lower()]]
        else:
            if _PICK_ALL.match(t):
                scope = "series"
            elif _PICK_ONE.match(t):
                scope = "one"
            else:
                return None
            oid = str(waiting.get("oid"))
        try:
            row = next((r for r in _rows() if str(r.get("id")) == oid), None)
        except Exception:  # noqa: BLE001
            row = None
        if row is None:
            return _reply("That announcement isn't scheduled anymore.", False,
                          "no_such_announcement")
        return _propose(row, waiting.get("op"), waiting.get("words"), local_now, door, admin,
                        scope=scope, said=str(waiting.get("said") or ""))
    if kind not in ("announce_cancel", "announce_edit", "announce_move"):
        return None
    if PI._NO.match(t):
        return _reply("Okay, nothing changed.", True, "dropped")
    if not PI._YES.match(t):
        return None
    action = {"announce_cancel": PA.CANCEL, "announce_edit": PA.EDIT,
              "announce_move": PA.MOVE}[kind]
    got = PA.announcement(str(waiting["oid"]), action, now=local_now, caller_is_admin=admin,
                          text=waiting.get("text"), confirm=True,
                          scope=waiting.get("scope"), new_start=waiting.get("new_start"))
    out = _reply(got.get("message") or "Nothing changed.", bool(got.get("ok")), got.get("reason"))
    if got.get("calendar_write"):
        # the integration makes the calendar change and answers in this
        # reply's place; without it, this honest refusal stands
        out["calendar_write"] = got["calendar_write"]
    return out
