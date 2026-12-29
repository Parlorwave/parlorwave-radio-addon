"""Reading a sentence that CHANGES one standing programming entry.

    "make the morning jazz start at seven"
    "have the jazz end at 11 pm"
    "change the weekday jazz to 7 am to 11 am"
    "move Friday's jazz to the kitchen"
    "move the standing jazz to Saturdays"
    "make the Christmas songs every fourth song"
    "make the Christmas songs run until December 31"

Pure: words in, an Edit (or None) out. It never resolves a subject, never
looks at the calendar and never decides anything: programming_intent finds
the entry the words name (asking when more than one fits), and the
calendar's own door (programming_admin.save_policy, with the entry's id)
validates the change, reads it back and stores it only after a yes. So an
edit is the same record changed in place, never a second entry.

Only one kind of change per sentence. A sentence this module does not read
whole is not an edit (None), and the Request Line reads it as before.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import programming_standing as PS

_WORD_HOURS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
               "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12}
#: a clock as a person says it: "7", "7:30", "7 am", "seven", "seven pm", "noon"
CLOCK = (r"(?:(?:\d{1,2}(?::\d\d)?|" + "|".join(_WORD_HOURS) + r")"
         r"(?:\s*(?:am|pm|a\.m\.|p\.m\.|o'?clock))?|noon|midnight)")
_PART_WORDS = ("morning", "afternoon", "evening", "night")
_ALL_DAYS = list(range(7))

_LEAD = (r"^\s*(?:(?:can|could|would)\s+you\s+|please\s+|let'?s\s+)*"
         r"(?P<verb>make|change|move|switch|shift|set|have|let|put)\s+")
#: what names the entry: "the morning jazz", "Friday's jazz", "the standing
#: weekend Christmas songs" -- read later, in Target.read
_TARGET = r"(?P<target>(?:the\s+|my\s+|our\s+)?[\w'’ -]{2,60}?)"


@dataclass
class Target:
    """The words that name the entry: its subject, and what narrows it."""
    subject: str
    weekday: int | None = None           # "Friday's jazz"
    days: list[int] | None = None        # "the weekend jazz", "the weekday jazz"
    part: str | None = None              # "the morning jazz"
    standing_word: bool = False          # "the standing jazz", "the recurring jazz"

    def narrowed(self) -> bool:
        return self.weekday is not None or self.days is not None or self.part is not None \
            or self.standing_word


@dataclass
class Edit:
    """One change to one standing entry.

    kind  start | end | hours | part | days | station | every | until
    For start / end: `clock` = (face minutes, meridiem or None).
    For hours / part: `time_start`, `time_end` ("HH:MM"), or `pair` of two
    clocks whose am/pm the entry's own hours may settle.
    """
    target: Target
    kind: str
    clock: tuple[int, str | None] | None = None
    pair: tuple[tuple[int, str | None], tuple[int, str | None]] | None = None
    fields: dict[str, Any] = field(default_factory=dict)


def _read_clock(words: str) -> tuple[int, str | None] | None:
    """(minutes on a 12-hour face, "am" | "pm" | "24h" | None)."""
    w = " ".join(str(words or "").lower().replace(".", "").split())
    w = re.sub(r"\s*o'?clock$", "", w)
    m = re.match(r"^(" + "|".join(_WORD_HOURS) + r")(?:\s*(am|pm))?$", w)
    if m:
        w = f"{_WORD_HOURS[m.group(1)]} {m.group(2) or ''}".strip()
    return PS._read_clock(w)


def _read_target(words: str) -> Target | None:
    t = " " + " ".join(str(words or "").lower().replace("’", "'").split()) + " "
    out = Target(subject="")
    m = re.search(r"\b(" + "|".join(PS._WEEKDAYS) + r")(?:'s|s'|s)?\b", t)
    if m:
        out.weekday = PS._WEEKDAYS.index(m.group(1))
        t = t[:m.start()] + " " + t[m.end():]
    if re.search(r"\bweekends?(?:'s)?\b", t):
        out.days = [5, 6]
        t = re.sub(r"\bweekends?(?:'s)?\b", " ", t)
    elif re.search(r"\bweekdays?(?:'s)?\b|\bweeknights?\b", t):
        out.days = [0, 1, 2, 3, 4]
        t = re.sub(r"\bweekdays?(?:'s)?\b|\bweeknights?\b", " ", t)
    m = re.search(r"\b(morning|afternoon|evening|night)(?:'s|s)?\b", t)
    if m:
        out.part = m.group(1)
        t = t[:m.start()] + " " + t[m.end():]
    if re.search(r"\b(?:standing|recurring)\b", t):
        out.standing_word = True
        t = re.sub(r"\b(?:standing|recurring)\b", " ", t)
    if out.weekday is not None and out.days is not None:
        return None
    t = re.sub(r"\b(?:the|my|our|every|each)\b", " ", t)
    t = re.sub(r"\b(?:programming|policy|schedule|rule|music|songs?|tunes?|tracks?|stuff|ones?)\b",
               " ", t)
    subject = " ".join(t.split()).strip(" '\".,")
    if not subject or len(subject.split()) > 5 or subject in (
            "it", "that", "this", "them", "those", "one", "all", "everything", "music"):
        return None
    out.subject = subject
    return out


def _days(words: str) -> list[int] | None:
    w = " ".join(str(words or "").lower().split())
    w = re.sub(r"^(?:on|to|for)\s+", "", w)
    w = re.sub(r"\s+only$", "", w)
    w = re.sub(r"^(?:just\s+)?(?:the\s+)?", "", w)
    if re.fullmatch(r"(?:every\s+day|each\s+day|daily|all\s+week)", w):
        return list(_ALL_DAYS)
    if re.fullmatch(r"weekends?", w):
        return [5, 6]
    if re.fullmatch(r"weekdays?|weeknights?", w):
        return [0, 1, 2, 3, 4]
    found = re.findall(r"\b(" + "|".join(PS._WEEKDAYS) + r")s?\b", w)
    left = re.sub(r"\b(?:" + "|".join(PS._WEEKDAYS) + r")s?\b|\band\b|,", " ", w).strip()
    if found and not left:
        return sorted({PS._WEEKDAYS.index(d) for d in found})
    return None


def _part(words: str) -> str | None:
    w = " ".join(str(words or "").lower().split())
    m = re.fullmatch(r"(?:to\s+|in\s+)?(?:the\s+|every\s+)?(morning|afternoon|evening|night)s?"
                     r"(?:\s+instead)?", w)
    return m.group(1) if m else None


_STATION_WORDS = re.compile(r"^(?:to|on|in|onto)\s+(?:the\s+)?(?P<p>[\w' -]{2,40}?)"
                            r"(?:\s+(?:speaker|station|room))?\s*$", re.I)
_ALL = re.compile(r"^(?:to|on)\s+(?:all|every)\s+(?:the\s+)?(?:stations?|speakers?)$|^everywhere$", re.I)


def parse(text: str, today: date) -> Edit | None:
    """The one change `text` makes to one standing entry, or None."""
    s = " ".join(str(text or "").replace("’", "'").split()).rstrip(" .!?")
    m = re.match(_LEAD + _TARGET + r"\s+(?P<rest>.+)$", s, re.I)
    if not m:
        return None
    verb = m.group("verb").lower()
    # the target is the shortest run of words before a change this module
    # reads; try each split point, shortest target first
    words = (m.group("target") + " " + m.group("rest")).split()
    for cut in range(1, min(len(words), 8)):
        target_words, rest = " ".join(words[:cut]), " ".join(words[cut:])
        got = _change(verb, rest, today)
        if got is None:
            continue
        tgt = _read_target(target_words)
        if tgt is None:
            return None
        kind, payload = got
        return Edit(target=tgt, kind=kind, **payload)
    return None


def _change(verb: str, rest: str, today: date) -> tuple[str, dict[str, Any]] | None:
    r = " ".join(rest.lower().split())
    r = re.sub(r"\s+instead$", "", r)
    # start / end at a clock
    m = re.fullmatch(r"(?:to\s+)?(?:start|begin|come\s+on)s?\s+(?:at\s+)?(?P<c>" + CLOCK + r")", r)
    if m and verb in ("make", "have", "let", "change", "set", "move", "shift"):
        c = _read_clock(m.group("c"))
        return ("start", {"clock": c}) if c else None
    m = re.fullmatch(r"(?:to\s+)?(?:end|stop|finish|wrap\s+up)s?\s+(?:at\s+)?(?P<c>" + CLOCK + r")", r)
    if m and verb in ("make", "have", "let", "change", "set", "move", "shift"):
        c = _read_clock(m.group("c"))
        return ("end", {"clock": c}) if c else None
    # hours: "7 am to 11 am", "run from 7 to 11 pm", "between 6 and 9 pm"
    m = re.fullmatch(r"(?:to\s+)?(?:run\s+|go\s+|play\s+|be\s+)?(?:from\s+|between\s+)?(?P<a>" + CLOCK
                     + r")\s*(?:to|until|till|and|-)\s*(?P<b>" + CLOCK + r")", r)
    if m:
        a, b = _read_clock(m.group("a")), _read_clock(m.group("b"))
        if not a or not b:
            return None
        return "hours", {"pair": (a, b)}
    # a part of the day: "to the evening", "an evening thing" is not read
    p = _part(r)
    if p and verb in ("move", "change", "switch", "shift", "make", "set", "put"):
        a, b = PS._PARTS[p]
        return "part", {"fields": {"time_start": a, "time_end": b}}
    # until a date: "run until December 31", "end on January 2", "last through New Year's Day"
    m = re.fullmatch(r"(?:to\s+)?(?:run|last|go|keep\s+going|end|stop)\s+(?:until|till|through|on|after)\s+"
                     r"(?P<d>" + PS._DATE + r")", r)
    if m:
        d = PS._read_date(m.group("d"), today)
        return ("until", {"fields": {"date_end": d.isoformat()}}) if d else None
    # cadence: "every fourth song", "one in every 3 songs"
    m = re.fullmatch(r"(?:to\s+)?(?:be\s+|play\s+)?(?:one\s+(?:song\s+)?in\s+)?every\s+(?P<n>other|\w+)\s+"
                     r"(?:songs?|tunes?|tracks?)", r)
    if m:
        n = PS._ORD.get(m.group("n")) or PS._NUM.get(m.group("n"))
        if n is None and m.group("n").isdigit():
            n = int(m.group("n"))
        if not n or not 2 <= n <= 10:
            return None
        return "every", {"fields": {"mode": "cadence", "every_n": n}}
    # days
    d = _days(r)
    if d is not None and verb in ("move", "change", "switch", "shift", "make", "set", "put"):
        return "days", {"fields": {"weekdays": d}}
    # where: "to all stations", "to the kitchen (speaker)" -- only after
    # "move" / "switch" / "put" / "change": "make the jazz the kitchen" is
    # not English, and is not read
    if verb in ("move", "switch", "put", "change", "shift"):
        if _ALL.match(r):
            return "station", {"fields": {"all_stations": True}}
        m = _STATION_WORDS.match(r)
        if m and m.group(0).lower().startswith(("to ", "onto ", "on ")):
            name = " ".join(m.group("p").split())
            low = name.lower()
            if (low in _PART_WORDS or low.rstrip("s") in _PART_WORDS
                    or _days(low) is not None or _read_clock(low) is not None
                    or re.search(r"\b(?:" + "|".join(PS._MONTHS) + r"|next|song|songs|music)\b", low)):
                return None
            return "station", {"fields": {"player": name}}
    return None


def _minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def _hhmm(total: int) -> str:
    return f"{total // 60:02d}:{total % 60:02d}"


def _choices(face: int, mer: str | None) -> list[int]:
    """The minutes after midnight a clock may mean."""
    if mer == "24h":
        return [face]
    if mer in ("am", "pm"):
        return [face + (720 if mer == "pm" else 0)]
    return [face, face + 720]


def settle_hours(edit: Edit, schedule: dict[str, Any]) -> tuple[list[tuple[str, str]], str | None]:
    """The (time_start, time_end) pairs the edit may mean against the entry's
    own hours: one pair (settled), two (the asker chooses am or pm), none
    (with the reason: "no_hours" -- a start or end alone on an all-day
    entry; "bad_hours" -- nothing that makes sense)."""
    old_a, old_b = schedule.get("time_start"), schedule.get("time_end")
    if edit.kind in ("start", "end"):
        if not old_a or not old_b:
            return [], "no_hours"
        lo, hi = _minutes(old_a), _minutes(old_b)
        if hi <= lo:
            hi += 1440                                  # over midnight
        spans: list[tuple[tuple[str, str], int]] = []   # (the new hours, their length)
        for t in _choices(*edit.clock):
            if edit.kind == "start":
                if t < hi and t != lo % 1440 or t == lo:
                    if 0 < hi - t <= 1440:
                        spans.append(((_hhmm(t), old_b), hi - t))
            else:
                e = t if t > lo else t + 1440           # an end is after the start
                if 0 < e - lo <= 1440:
                    spans.append(((old_a, "24:00" if e % 1440 == 0 else _hhmm(e % 1440)), e - lo))
        # of two readings, the one that keeps the entry to 12 hours or less
        # is the one meant ("the evening jazz ends at eleven": 11 PM)
        short = [s for s in spans if s[1] <= 720]
        if len(spans) == 2 and len(short) == 1:
            spans = short
        out = list(dict.fromkeys(p for p, _ in spans))
        return out, (None if out else "bad_hours")
    (fa, ma), (fb, mb) = edit.pair
    # one side may borrow the other's am/pm (programming_standing._hours)
    if ma is None and mb in ("am", "pm"):
        ma_try = [mb, "am" if mb == "pm" else None]
    else:
        ma_try = [ma]
    out = []
    for m_a in ma_try:
        for a in _choices(fa, m_a):
            for b in _choices(fb, mb if mb else m_a if m_a else None):
                end = 1440 if b == 0 else b
                if a < end and end - a <= 720:
                    out.append((_hhmm(a), "24:00" if end == 1440 else _hhmm(end)))
        if out:
            break
    out = list(dict.fromkeys(out))
    if len(out) > 2:
        return [], "bad_hours"
    return out, (None if out else "bad_hours")
