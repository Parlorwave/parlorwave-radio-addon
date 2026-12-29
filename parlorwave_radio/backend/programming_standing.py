"""Reading a STANDING programming sentence into the fields the calendar's
own door takes (programming_admin.save_policy).

    "Play more jazz every morning."
    "On Saturdays play an 80s song every third song, from 9 am to noon."
    "No Christmas music until December 1 on all stations."
    "For the next two weeks, play a lot more Copper Lantern in the evening."

THIS IS A READER, NOT A SCHEDULER. It turns words into
{subject, mode, every_n, level, date_start, date_end, weekdays, time_start,
time_end, all_stations, player} and nothing else: the subject is resolved,
validated, checked for capacity, read back and stored by save_policy, and
run by the one standing overlay. Nothing here touches a store or a clock
other than the `today` it is handed.

FAIL CLOSED. Every schedule phrase it recognises is cut out of the sentence;
what is left must be exactly one "play <more | no | a ... every Nth song>
<subject>" with no calendar or clock word remaining. Anything else is
`None`: the conversation answers honestly and stores nothing. A sentence is
never half understood (an hour with no am/pm, "less", "only", a second
subject, an unreadable date -> None).

What it reads
    days     every day / daily; weekdays; weekends; weeknights; "on
             Saturdays", "every Monday and Friday"
    hours    "from 7 am to 9 am", "between 5 and 8 pm", "after 8 pm" (to
             midnight), "before 9 am" (from midnight); mornings 6-12,
             afternoons 12-17, evenings 17-22, nights 20-24
    one day  "tomorrow (morning / afternoon / evening / night)", "on / this
             Friday (evening)", "next Friday" (the coming one), "on <date>"
             (Owner 12-07: "Tomorrow morning, play jazz"). A weekday said
             in the plural or after "every" is weekly, as before.
    dates    "until / through <date>", "from <date> to <date>", "starting
             <date>", "for the next N days / weeks / months", "for a week",
             "in December", "this month"; a date is "<month> <day>",
             Christmas, Christmas Eve, New Year's (Day), New Year's Eve,
             Halloween, Thanksgiving, "the end of the month / year"
    where    "on all stations", "everywhere"; "on the <name> speaker"
    what     more / a little / a lot more <subject>; no <subject>; a
             <subject> song every other / third / Nth song; bare "play
             <subject>" is "more <subject>"
"""
from __future__ import annotations

import calendar as _cal
import re
from datetime import date, timedelta
from typing import Any

_NUM = {"one": 1, "a": 1, "an": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
        "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12}
_ORD = {"other": 2, "second": 2, "2nd": 2, "third": 3, "3rd": 3, "fourth": 4, "4th": 4,
        "fifth": 5, "5th": 5, "sixth": 6, "6th": 6, "seventh": 7, "7th": 7, "eighth": 8,
        "8th": 8, "ninth": 9, "9th": 9, "tenth": 10, "10th": 10}
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august",
           "september", "october", "november", "december")
_WD = "(?:" + "|".join(_WEEKDAYS) + ")"
_MON = "(?:" + "|".join(_MONTHS) + ")"
_PARTS = {"morning": ("06:00", "12:00"), "afternoon": ("12:00", "17:00"),
          "evening": ("17:00", "22:00"), "night": ("20:00", "24:00")}

_CLOCK = r"(?:\d{1,2}(?::\d\d)?\s*(?:am|pm|a\.m\.|p\.m\.)?|noon|midnight)"
_DATE = (r"(?:christmas\s+eve|christmas(?:\s+day)?|new\s+year'?s?\s+eve|new\s+year'?s?(?:\s+day)?"
         r"|halloween|thanksgiving|the\s+end\s+of\s+(?:the|this)\s+(?:month|year)"
         r"|" + _MON + r"\s+\d{1,2}(?:st|nd|rd|th)?|(?:the\s+)?\d{1,2}(?:st|nd|rd|th)\s+of\s+" + _MON + r")")


def _thanksgiving(year: int) -> date:
    first = date(year, 11, 1)
    return first + timedelta(days=(3 - first.weekday()) % 7 + 21)


def _read_date(words: str, today: date, *, not_before: date | None = None) -> date | None:
    """The next such date on or after `not_before` (default today)."""
    w = " ".join(words.lower().replace("'", "").split())
    floor = not_before or today

    def _next(month: int, day: int) -> date | None:
        for year in (floor.year, floor.year + 1):
            try:
                d = date(year, month, day)
            except ValueError:
                return None
            if d >= floor:
                return d
        return None
    if w.startswith("christmas eve"):
        return _next(12, 24)
    if w.startswith("christmas"):
        return _next(12, 25)
    if re.match(r"new years? eve", w):
        return _next(12, 31)
    if re.match(r"new years?", w):
        return _next(1, 1)
    if w == "halloween":
        return _next(10, 31)
    if w == "thanksgiving":
        d = _thanksgiving(floor.year)
        return d if d >= floor else _thanksgiving(floor.year + 1)
    if re.match(r"the end of (?:the|this) month", w):
        return date(today.year, today.month, _cal.monthrange(today.year, today.month)[1])
    if re.match(r"the end of (?:the|this) year", w):
        return date(today.year, 12, 31)
    m = re.match(rf"({_MON}) (\d{{1,2}})(?:st|nd|rd|th)?$", w) or None
    if m:
        return _next(_MONTHS.index(m.group(1)) + 1, int(m.group(2)))
    m = re.match(rf"(?:the )?(\d{{1,2}})(?:st|nd|rd|th) of ({_MON})$", w)
    if m:
        return _next(_MONTHS.index(m.group(2)) + 1, int(m.group(1)))
    return None


def _read_clock(words: str) -> tuple[int, str | None] | None:
    """(minutes after midnight on a 12-hour face, meridiem or None)."""
    w = words.lower().replace(".", "").strip()
    if w == "noon":
        return 0, "pm"
    if w == "midnight":
        return 0, "am"
    m = re.match(r"(\d{1,2})(?::(\d\d))?\s*(am|pm)?$", w)
    if not m:
        return None
    h, mins, mer = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if mins > 59 or h > 23 or (mer and not 1 <= h <= 12):
        return None
    if mer is None and h > 12:
        return h * 60 + mins, "24h"
    return (h % 12) * 60 + mins, mer


def _hhmm(face: int, mer: str) -> str:
    if mer == "24h":
        return f"{face // 60:02d}:{face % 60:02d}"
    total = face + (12 * 60 if mer == "pm" else 0)
    return f"{total // 60:02d}:{total % 60:02d}"


def _hours(a: str, b: str) -> tuple[str, str] | None:
    """"7 to 9 am", "5 pm to 8", "10 pm to 2 am": one side may borrow the
    other's am/pm; neither having one is not read."""
    x, y = _read_clock(a), _read_clock(b)
    if x is None or y is None or (x[1] is None and y[1] is None):
        return None
    xm, ym = x[1] or y[1], y[1] or x[1]
    if x[1] is None and ym in ("am", "pm") and x[0] > y[0] and ym == "pm":
        xm = "am"                                # "11 to 2 pm" is 11 AM to 2 PM
    start, end = _hhmm(x[0], xm), _hhmm(y[0], ym)
    if end == "00:00":
        end = "24:00"
    return (start, end) if start != end else None


class _Cut:
    """The sentence, with each recognised phrase cut out as it is read."""

    def __init__(self, text: str):
        self.text = " " + " ".join(str(text or "").split()) + " "

    def take(self, pattern: str) -> re.Match | None:
        m = re.search(pattern, self.text, flags=re.I)
        if m:
            self.text = self.text[:m.start()] + " " + self.text[m.end():]
        return m

    def rest(self) -> str:
        t = re.sub(r"\s*,\s*", " ", self.text)
        t = re.sub(r"^\s*(?:and|then|also|so)\b", " ", t, flags=re.I)
        return " ".join(t.split()).strip(" .!?,;")


_LEFT_OVER_TIME = re.compile(
    r"\b(?:every|daily|nightly|weekly|until|till|through|starting|beginning|tonight|today|tomorrow"
    r"|morning|afternoon|evening|night|noon|midnight|week|weeks|month|months|year|day|days|hours?"
    r"|weekdays?|weekends?|weeknights?|\d{1,2}\s*(?:am|pm)|\d{1,2}:\d\d"
    r"|(?:at|around|by)\s+(?:\d{1,2}|" + "|".join(k for k in _NUM if len(k) > 2) + r")|"
    + "|".join(_WEEKDAYS) + "|" + "|".join(d + "s" for d in _WEEKDAYS) + "|" + "|".join(_MONTHS)
    + r")\b", re.I)
_POLITE = r"(?:(?:can|could|would)\s+you\s+|please\s+|i(?:'d| would)\s+like\s+(?:you\s+)?to\s+|let'?s\s+)*"
_PLAY = _POLITE + r"(?:play|have|add|mix\s+in|put\s+on|schedule|program|i\s+want|we\s+want|give\s+(?:us|me))?\s*"


def _what(rest: str) -> dict[str, Any] | None:
    """mode + subject words out of what is left of the sentence."""
    t = rest.strip()
    nth = "|".join(_ORD) + r"|\d{1,2}(?:st|nd|rd|th)?"
    m = re.match(rf"^{_PLAY}(?:(?:an|a|one|some)\s+)?(?P<subj>.+?)\s*(?:songs?|tunes?|tracks?)?\s+"
                 rf"every\s+(?P<n>{nth})\s+(?:song|tune|track)$", t, re.I) or \
        re.match(rf"^every\s+(?P<n>{nth})\s+(?:song|tune|track)\s*,?\s*{_PLAY}(?:(?:an|a|one|some)\s+)?"
                 rf"(?P<subj>.+?)\s*(?:songs?|tunes?|tracks?)?$", t, re.I)
    if m:
        raw = m.group("n").lower()
        n = _ORD.get(raw) or (int(re.sub(r"\D", "", raw)) if re.sub(r"\D", "", raw) else None)
        if not n or not 2 <= n <= 10:
            return None
        return {"mode": "cadence", "every_n": n, "subject": m.group("subj")}
    m = re.match(rf"^{_POLITE}(?:(?:play\s+)?no|don'?t\s+play(?:\s+any)?|do\s+not\s+play(?:\s+any)?"
                 r"|never\s+play(?:\s+any)?|skip|keep)\s+(?P<subj>.+?)"
                 r"(?:\s+(?:out|off)(?:\s+of\s+(?:it|the\s+(?:mix|music|rotation)))?)?$", t, re.I)
    if m:
        return {"mode": "avoid", "subject": m.group("subj")}
    m = re.match(rf"^{_PLAY}(?P<lvl>a\s+lot\s+more|a\s+lot\s+of|lots\s+(?:more|of)|much\s+more|way\s+more"
                 r"|a\s+little(?:\s+more)?|a\s+bit(?:\s+more)?(?:\s+of)?|some\s+more|a\s+touch\s+of"
                 r"|more|some|extra)?\s*(?P<subj>.+)$", t, re.I)
    if not m or not m.group("subj"):
        return None
    lvl = " ".join((m.group("lvl") or "").lower().split())
    level = ("heavy" if lvl.startswith(("a lot", "lots", "much", "way")) else
             "light" if lvl.startswith(("a little", "a bit", "a touch")) else "normal")
    if re.match(r"^(?:only|just|less|fewer|nothing\s+but)\b", m.group("subj"), re.I):
        return None                              # not a standing mode the station keeps
    return {"mode": "prefer", "level": level, "subject": m.group("subj")}


def parse(text: str, today: date) -> dict[str, Any] | None:
    """The fields of a standing policy, or None (not fully understood)."""
    c = _Cut(text)
    out: dict[str, Any] = {}
    # where
    if c.take(r"\b(?:on|for|at)\s+(?:all|every)\s+(?:the\s+)?(?:stations?|speakers?)\b|\beverywhere\b"):
        out["all_stations"] = True
    else:
        m = c.take(r"\b(?:on|in|for)\s+the\s+(?P<p>[\w' ]{2,40}?)\s+(?:speaker|station)\b")
        if m:
            out["player"] = " ".join(m.group("p").split())
    # one day (read first: "on Friday" is one day, "on Fridays" every week)
    one, one_part = None, None
    m = c.take(r"\btomorrow(?:\s+(?P<p>morning|afternoon|evening|night))?\b")
    if m:
        one, one_part = today + timedelta(days=1), m.group("p")
    else:
        m = c.take(rf"\b(?P<how>next|this|on)\s+(?P<wd>{_WD})(?:\s+(?P<p>morning|afternoon|evening|night))?\b")
        if m:
            ahead = (_WEEKDAYS.index(m.group("wd").lower()) - today.weekday()) % 7
            if m.group("how").lower() == "next" and ahead == 0:
                ahead = 7
            one, one_part = today + timedelta(days=ahead), m.group("p")
        else:
            m = c.take(rf"\bon\s+(?P<d>{_DATE})")
            if m:
                one = _read_date(m.group("d"), today)
                if one is None:
                    return None
    if one is not None:
        out["date_start"] = out["date_end"] = one.isoformat()
    # dates
    m = c.take(rf"\b(?:from|starting|beginning)\s+(?P<a>{_DATE})\s+(?:to|through|until|till)\s+(?P<b>{_DATE})")
    if m:
        a = _read_date(m.group("a"), today)
        b = _read_date(m.group("b"), today, not_before=a) if a else None
        if not a or not b or one is not None:
            return None
        out["date_start"], out["date_end"] = a.isoformat(), b.isoformat()
    else:
        m = c.take(rf"\b(?:starting|beginning|from)\s+(?P<a>{_DATE})")
        if m:
            a = _read_date(m.group("a"), today)
            if not a or one is not None:
                return None
            out["date_start"] = a.isoformat()
        m = c.take(rf"\b(?:until|till|through|up\s+to)\s+(?P<b>{_DATE})")
        if m:
            floor = date.fromisoformat(out["date_start"]) if out.get("date_start") else None
            b = _read_date(m.group("b"), today, not_before=floor)
            if not b or one is not None:
                return None
            out["date_end"] = b.isoformat()
        m = c.take(r"\bfor\s+(?:the\s+)?(?:next\s+|coming\s+)?(?P<n>\d{1,3}|" + "|".join(_NUM) + r")?\s*"
                   r"(?P<u>days?|weeks?|months?|fortnight)\b")
        if m:
            if out.get("date_end"):
                return None
            n = m.group("n")
            n = 1 if n is None else _NUM.get(n.lower()) or int(n)
            unit = m.group("u").lower()
            start = date.fromisoformat(out["date_start"]) if out.get("date_start") else today
            if unit.startswith("month"):
                y, mo = divmod(start.month - 1 + n, 12)
                end = date(start.year + y, mo + 1,
                           min(start.day, _cal.monthrange(start.year + y, mo + 1)[1])) - timedelta(days=1)
            else:
                days = n * (14 if unit == "fortnight" else 7 if unit.startswith("week") else 1)
                end = start + timedelta(days=days - 1)
            if not 1 <= (end - start).days + 1 <= 370:
                return None
            out["date_end"] = end.isoformat()
        m = c.take(rf"\b(?:in|during|all|throughout)\s+(?P<mon>{_MON})\b|\b(?P<this>this\s+month)\b")
        if m:
            if out.get("date_start") or out.get("date_end"):
                return None
            mo = today.month if m.group("this") else _MONTHS.index(m.group("mon").lower()) + 1
            year = today.year if mo >= today.month else today.year + 1
            first, last = date(year, mo, 1), date(year, mo, _cal.monthrange(year, mo)[1])
            out["date_start"], out["date_end"] = max(first, today).isoformat(), last.isoformat()
    # hours
    m = c.take(rf"\b(?:from|between)\s+(?P<a>{_CLOCK})\s*(?:to|and|until|till|-)\s*(?P<b>{_CLOCK})")
    if m:
        hours = _hours(m.group("a"), m.group("b"))
        if not hours:
            return None
        out["time_start"], out["time_end"] = hours
    else:
        m = c.take(rf"\bafter\s+(?P<a>{_CLOCK})")
        if m:
            x = _read_clock(m.group("a"))
            if x is None or x[1] is None:
                return None
            out["time_start"], out["time_end"] = _hhmm(*x), "24:00"
        m = c.take(rf"\b(?:before|until|till)\s+(?P<a>{_CLOCK})")
        if m:
            x = _read_clock(m.group("a"))
            if x is None or x[1] is None or out.get("time_start"):
                return None
            out["time_start"], out["time_end"] = "00:00", _hhmm(*x)
            if out["time_end"] == "00:00":
                return None
    if one_part:
        if out.get("time_start"):
            return None                          # hours said twice, two ways
        out["time_start"], out["time_end"] = _PARTS[one_part.lower()]
    # days
    days: list[int] = []
    if c.take(r"\b(?:on\s+|every\s+)?weeknights?\b"):
        days = [0, 1, 2, 3, 4]
        if not out.get("time_start"):
            out["time_start"], out["time_end"] = "18:00", "24:00"
    elif c.take(r"\b(?:on\s+|every\s+|during\s+the\s+)?weekdays?\b|\bduring\s+the\s+week\b"):
        days = [0, 1, 2, 3, 4]
    elif c.take(r"\b(?:on\s+|every\s+|at\s+|during\s+)?(?:the\s+)?weekends?\b"):
        days = [5, 6]
    else:
        m = c.take(rf"\b(?:on|every)\s+(?P<d>{_WD}s?(?:(?:\s*,\s*|\s+and\s+|\s*,\s*and\s+){_WD}s?)*)\b")
        if m:
            days = sorted({_WEEKDAYS.index(d.rstrip("s")) for d in
                           re.findall(_WD + "s?", m.group("d").lower())})
    part = c.take(r"\b(?:every|each|in\s+the|during\s+the)\s+(?P<p>morning|afternoon|evening|night)s?\b"
                  r"|\bat\s+(?P<q>night)\b|\b(?P<r>mornings|afternoons|evenings|nights|nightly)\b")
    if part:
        word = (part.group("p") or part.group("q") or part.group("r") or "").lower()
        word = "night" if word == "nightly" else word.rstrip("s")
        if out.get("time_start"):
            return None                          # hours said twice, two ways
        out["time_start"], out["time_end"] = _PARTS[word]
    c.take(r"\b(?:every\s+day|each\s+day|daily|all\s+day|every\s+single\s+day)\b")
    if days:
        if one is not None:
            return None                          # one day and a weekly day: which?
        out["weekdays"] = days
    rest = c.rest()
    if not rest or _LEFT_OVER_TIME.search(rest) and not re.search(
            r"every\s+(?:other|\w+)\s+(?:song|tune|track)", rest, re.I):
        return None
    cadence_cut = re.sub(r"every\s+(?:other|\w+)\s+(?:song|tune|track)", " ", rest, flags=re.I)
    if _LEFT_OVER_TIME.search(cadence_cut):
        return None
    what = _what(rest)
    if what is None:
        return None
    subj = re.sub(r"\s+(?:music|songs?|tunes?|tracks?|stuff)$", "", what["subject"].strip(" '\""),
                  flags=re.I).strip()
    subj = re.sub(r"^(?:the|any|some)\s+", "", subj, flags=re.I)
    if not subj or re.search(r"\b(?:and|or|but|then)\b", subj, re.I) and len(subj.split()) > 6:
        return None
    out.update(what)
    out["subject"] = subj
    return out
