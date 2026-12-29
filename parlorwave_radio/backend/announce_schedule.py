"""Scheduling an announcement by conversation (Owner 2026-12-07).

    "Announce dinner at six tonight."
    "Tomorrow at eight, remind everyone about the appointment."
    "Every weekday at seven, remind the kids to get ready for school."
    "In twenty minutes, tell everyone the pizza is here."

A scheduled announcement is an EVENT on the announcements calendar -- the one
calendar the owner designated in Settings (the integration's calendar_write)
-- and nothing else: the calendar is its record, the observation sync brings
it into the announcement store like any calendar announcement, What's
planned shows it, and the card and conversation change or cancel it through
that same entry (programming_announce, programming_actions.announcement).
No second record is ever made here.

Read here, written by the integration: the answer carries `calendar_write`
{op: create, entity_id, start, summary, rrule?} and the sentence to say once
the calendar has it. Announce Now stays the immediate path: an announcement
with no delivery time is not read here (the Request Line announces it as it
always has; `announce_now` in the answer tells it so).

WHEN THE TIME IS THE DELIVERY TIME, and when it is the words:

  * a time BEFORE the request ("tomorrow at 8, remind everyone ...") or
    straight after the audience ("tell everyone at 6 that ...") is when;
  * a time AFTER the words is when only if the words are a bare thing, not
    a sentence ("announce dinner at six tonight": dinner, at six). Otherwise
    it is what is said, now, exactly as the Request Line always announced it
    (Owner 11-18): "tell everyone the store closes at 9", "remind everyone
    to feed the cat at 6", "tell everyone to come down at 6".

A time that could be morning or evening is ASKED about ("8 in the morning
or the evening?") unless the words or the day settle it: a part of the day
("tonight", "in the morning"), words that belong to one ("dinner",
"school"), an hour no household announces at night (1-5 is afternoon), or,
for today, the only one of the two still ahead. A day with no time is asked
about too. Nothing is stored until the answer comes; a straightforward new
announcement is scheduled at once, read back, and "cancel that" (the very
next sentence) takes it off the calendar again.

Never raises from `handle`; returns None for a sentence that is not a
request to announce.
"""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from typing import Any

_NUMS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
         "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12}
_MINW = {"o'clock": 0, "oclock": 0, "oh five": 5, "oh-five": 5, "ten": 10, "fifteen": 15,
         "twenty": 20, "twenty five": 25, "twenty-five": 25, "thirty": 30, "forty": 40,
         "forty five": 45, "forty-five": 45, "fifty": 50}
_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_BYDAY = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
_REL_NUMS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "ten": 10,
             "fifteen": 15, "twenty": 20, "thirty": 30, "forty-five": 45, "forty five": 45,
             "a few": 3, "a couple of": 2, "a couple": 2}

_H = r"(?:1[0-2]|0?[1-9]|" + "|".join(_NUMS) + r")"
_MW = r"(?:o'?clock|oh[- ]five|twenty[- ]five|forty[- ]five|fifteen|thirty|twenty|forty|fifty|ten)"
_MER = r"(?:a\.?m\.?|p\.?m\.?)"
_PART = r"(?:morning|afternoon|evening|night)"
_CLOCK = (r"(?:(?:at|around|by)\s+)?(?:noon|midnight)"
          r"|(?:at|around|by|after)\s+(?:half\s+past\s+" + _H + r"|quarter\s+(?:past|after|to|till|of)\s+"
          + _H + r"|" + _H + r"(?::[0-5]\d|\s+" + _MW + r")?(?:\s*" + _MER + r")?)"
          r"|(?:1[0-2]|0?[1-9])(?::[0-5]\d)?\s*" + _MER + r"(?![a-z])"
          r"|(?:1[0-2]|0?[1-9]):[0-5]\d")
_DAY = (r"(?:(?:later\s+)?(?:today|tonight|tonite|this\s+" + _PART + r")|tomorrow(?:\s+" + _PART + r")?"
        r"|(?:on\s+|next\s+|this\s+)?(?:" + "|".join(_DAYS) + r")(?:\s+" + _PART + r")?"
        r"|in\s+the\s+" + _PART + r"|at\s+night)")
_REPEAT = (r"(?:every\s+(?:single\s+)?(?:day|morning|afternoon|evening|night|weekday|school\s+day|weeknight"
           r"|weekend|" + "|".join(_DAYS) + r")(?:\s+(?:morning|afternoon|evening|night))?"
           r"|each\s+(?:day|morning|evening|weekday|" + "|".join(_DAYS) + r")"
           r"|(?:on\s+)?weekdays|(?:on\s+)?weeknights|(?:on\s+)?weekends|daily|nightly"
           r"|on\s+(?:" + "|".join(d + "s" for d in _DAYS) + r"))")
_REL = (r"(?:in\s+(?:\d{1,3}|" + "|".join(sorted(_REL_NUMS, key=len, reverse=True)) + r")\s+"
        r"(?:minutes?|mins?|hours?|hrs?)|in\s+half\s+an\s+hour|in\s+an\s+hour\s+and\s+a\s+half)")
_CHUNK = r"(?:" + _REPEAT + r"|" + _REL + r"|" + _DAY + r"|" + _CLOCK + r")"
_CHUNK_START = re.compile(r"^\s*(?:and\s+)?(?P<c>" + _CHUNK + r")(?![\w:])\s*,?", re.I)
_CHUNK_END = re.compile(r"(?:^|(?<=[\s,]))(?:and\s+)?(?P<c>" + _CHUNK + r")\s*[,.!?]*\s*$", re.I)

#: the polite or joined openings before the request. "and" / "also" / "oh and"
#: join it to what was just said ("... for the rest of the day." "And can you
#: add an announcement ..."), and a dictated "can you" often arrives as "and
#: you" or "you" (Owner 12-07: "And you add an announcement at 12:25 ...")
_LEAD = re.compile(r"^\s*(?:(?:ok(?:ay)?|alright|all\s+right|great|thanks|perfect)\s*[,.!]?\s+)?"
                   r"(?:(?:oh,?\s+|and\s+)?(?:also|and|so|then)\s*,?\s+)?"
                   r"(?:(?:hey,?\s+)?dj\s*[,:!]?\s+)?(?:(?:please|can\s+you|could\s+you|would\s+you"
                   r"|will\s+you|you)\s+)?(?:(?:please|also)\s+)?", re.I)
_AUD = r"(?:everyone|everybody|every\s*one|the\s+(?:whole\s+)?(?:house|family|kids|children|boys|girls|household)|us|the\s+\w+)"
_REQ = [
    ("tell", re.compile(r"^(?:tell|let)\s+(?P<aud>everyone|everybody)(?:\s+know)?\b(?P<rest>.*)$", re.I)),
    ("remind", re.compile(r"^remind\s+(?P<aud>" + _AUD + r")\b(?P<rest>.*)$", re.I)),
    ("announce", re.compile(r"^(?:make\s+an\s+announcement|announce)\b(?P<rest>.*)$", re.I)),
    # "add / schedule / set up an announcement at 12:25 that ...": the time
    # right after the noun is when (as after "tell everyone")
    ("add", re.compile(r"^(?:add|schedule|set\s+up|create|put\s+(?:in|on|up)|make|do|queue(?:\s+up)?"
                       r"|plan|book|have)\s+(?:an?|the|one|another)\s+announcement\b(?P<rest>.*)$", re.I)),
]
#: "an announcement that wishes everyone a merry Christmas": the words are the
#: wish itself, said to them ("Merry Christmas, everyone!")
_WISH = re.compile(r"^(?:that\s+|which\s+|to\s+)?(?:wish(?:es|ing)?)\s+(?P<aud>everyone|everybody|every\s+one"
                   r"|all\s+of\s+us|the\s+(?:whole\s+)?(?:house|family|household))\s+(?:a\s+|an\s+)?"
                   r"(?P<wish>.+?)\s*[.!?]*$", re.I)
_SAY = re.compile(r"^say\s+(?P<words>.+?)\s+to\s+(?:everyone|everybody)\b(?P<rest>.*)$", re.I)
#: what may stand between "announce"/the audience and the words
_CONNECT = re.compile(r"^\s*[,:]?\s*(?:(?:saying|to\s+say|that\s+says|which\s+says)\b|(?P<c>that|to|about|of)?)"
                      r"(?:\s+|$)", re.I)
#: "ANNOUNCE NOW ...", "right now": Announce Now's own words, never read here
_URGENT = re.compile(r"^\s*(?:now|right\s+now|immediately|urgently)\b", re.I)
#: "at the next break": Announce Now's own delivery, said as a time
_NB = (r"(?:(?:at|on|in|during|for)\s+the\s+next\s+(?:dj\s+|station\s+)?break"
       r"|(?:the\s+)?next\s+time\s+the\s+dj\s+(?:talks|speaks|comes\s+on))")
_NEXT_BREAK_LEAD = re.compile(r"^\s*,?\s*" + _NB + r"\s*,?", re.I)
_NEXT_BREAK_TAIL = re.compile(r"[\s,]+" + _NB + r"\s*[.!?]*\s*$", re.I)
#: scheduling words before the message, joined to it by "that"/"saying"
#: ("once it's 8 that ...", "before bed that ...", "on Christmas Eve that ...")
_UNREAD_LEAD = re.compile(r"^(?P<lead>(?:[\w',]+\s+){0,5}?[\w',]+)\s+(?:that|saying|to\s+say)\s+(?P<words>\S.*)$",
                          re.I)
_TIMEISH = re.compile(r"\b(?:later|tonight|tonite|today|tomorrow|morning|afternoon|evening|night|noon|midnight"
                      r"|once|when|after|before|until|till|around|by|o'?clock|\w*ish|bed(?:time)?|dinner(?:time)?"
                      r"|lunch(?:time)?|breakfast|supper|soon|bit|while|eve|christmas|thanksgiving|halloween"
                      r"|new\s+year'?s?|birthday|weekend|week|month|" + "|".join(_DAYS) + r"|\d+)\b", re.I)

#: words that make the rest a sentence (its time is part of what is said)
_CLAUSE = re.compile(r"\b(?:is|are|was|were|will|be|been|has|have|had|can|could|should|would|must|"
                     r"starts?|begins?|ends|closes|opens|leaves|comes|arrives|goes|gets|needs|"
                     r"happens|takes|wants|says|do|does|did|isn'?t|aren'?t|won'?t|don'?t)\b"
                     r"|\w+(?:'s|'re|'ll|'ve|n't)\b", re.I)
#: words that belong to one half of the day
_AM_CUES = re.compile(r"\b(?:breakfast|school|bus|wake|waking|get(?:ting)?\s+up|morning|alarm)\b", re.I)
_PM_CUES = re.compile(r"\b(?:dinner|supper|bed|bedtime|bath|bathtime|homework|movie|night|lights\s+out)\b",
                      re.I)

#: an announcement's words at most (announce_copy.MAX_PAYLOAD_CHARS is 500)
MAX_WORDS_CHARS = 240
NOUN_PHRASE_MAX_WORDS = 6
_PICK_AM = re.compile(r"^\s*(?:(?:in\s+the\s+)?morning|a\.?m\.?|(?:the\s+)?(?:first|morning)(?:\s+one)?|"
                      r"(?:\d{1,2}(?::\d\d)?\s*)?a\.?m\.?)\s*[.!?]*\s*$", re.I)
_PICK_PM = re.compile(r"^\s*(?:(?:in\s+the\s+)?(?:evening|afternoon)|(?:at\s+)?night|tonight|p\.?m\.?|"
                      r"(?:the\s+)?(?:second|evening|night)(?:\s+one)?|(?:\d{1,2}(?::\d\d)?\s*)?p\.?m\.?)"
                      r"\s*[.!?]*\s*$", re.I)


@dataclass
class When:
    """What the sentence said about the delivery time."""
    hour: int | None = None
    minute: int = 0
    meridiem: str | None = None          # "am" / "pm" / None
    part: str | None = None              # morning / afternoon / evening / night
    day: str | None = None               # today / tomorrow / a weekday name
    weekday_next: bool = False           # "next friday"
    repeat: tuple[int, ...] | None = None  # weekdays 0..6, all seven = daily
    relative: timedelta | None = None
    after: bool = False                  # "after 8 PM": the first break from then
    said: list[str] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return (self.hour is None and self.day is None and self.repeat is None
                and self.relative is None and self.part is None)


@dataclass
class Request:
    words: str                    # what is said (the calendar summary's payload)
    when: When
    text: str                     # the sentence as asked


def _num(word: str) -> int:
    w = word.lower()
    return int(w) if w.isdigit() else _NUMS[w]


def _read_chunk(chunk: str, w: When) -> bool:
    """Fold one time chunk into `w`. False when it contradicts what is there."""
    c = " ".join(chunk.lower().replace("tonite", "tonight").split())
    w.said.append(c)
    c = re.sub(r"^later\s+", "", c)
    if c.startswith("after "):
        w.after = True
    m = re.match(r"^in\s+(.+?)\s+(minutes?|mins?|hours?|hrs?)$", c)
    if c in ("in half an hour",):
        return _set(w, relative=timedelta(minutes=30))
    if c == "in an hour and a half":
        return _set(w, relative=timedelta(minutes=90))
    if m:
        n = int(m.group(1)) if m.group(1).isdigit() else _REL_NUMS.get(m.group(1))
        if not n:
            return False
        unit = timedelta(hours=1) if m.group(2).startswith("h") else timedelta(minutes=1)
        return _set(w, relative=n * unit)
    rep = _repeat_of(c)
    if rep is not None:
        days, part = rep
        return _set(w, repeat=days) and (part is None or _set(w, part=part))
    if c in ("noon", "at noon", "around noon", "by noon"):
        return _clock_set(w, 12, 0, "pm")
    if c.endswith("midnight"):
        return _clock_set(w, 12, 0, "am")
    # "after 8 PM" is 8 PM: an announcement airs at its first chance from then
    m = re.match(r"^(?:(?:at|around|by|after)\s+)?(?:half\s+past\s+(?P<hp>\S+)|quarter\s+(?P<qd>past|after|to|till|of)"
                 r"\s+(?P<hq>\S+)|(?P<h>\d{1,2}|" + "|".join(_NUMS) + r")(?::(?P<mm>\d\d)|\s+(?P<mw>" + _MW + r"))?)\s*(?P<mer>a\.?m\.?|p\.?m\.?)?$", c)
    if m:
        try:
            if m.group("hp"):
                h, mm = _num(m.group("hp")), 30
            elif m.group("hq"):
                h = _num(m.group("hq"))
                if m.group("qd") in ("to", "till", "of"):
                    h, mm = (h - 1) or 12, 45
                else:
                    mm = 15
            else:
                h = _num(m.group("h"))
                mw = m.group("mw")
                mm = int(m.group("mm")) if m.group("mm") else (_MINW.get(mw.replace("-", " ")) if mw
                                                               else 0)
                if mm is None:
                    return False
        except (KeyError, ValueError):
            return False
        if not 1 <= h <= 12:
            return False
        mer = m.group("mer")
        return _clock_set(w, h, mm, (mer[0].lower() + "m") if mer else None)
    # a day, maybe with its part
    part = None
    pm = re.search(r"\b(morning|afternoon|evening|night)$", c)
    if pm and not c.startswith("every"):
        part = pm.group(1)
    if c in ("tonight",):
        return _set(w, day="today", part="evening")
    if c == "today":
        return _set(w, day="today")
    if c.startswith("this ") and part:
        return _set(w, day="today", part=part)
    if c.startswith("in the ") or c == "at night":
        return _set(w, part=part or "night")
    if c.startswith("tomorrow"):
        return _set(w, day="tomorrow") and (part is None or _set(w, part=part))
    for i, d in enumerate(_DAYS):
        if d in c:
            nxt = c.startswith("next ")
            ok = _set(w, day=d) and (part is None or _set(w, part=part))
            w.weekday_next = w.weekday_next or nxt
            return ok
    return False


def _repeat_of(c: str) -> tuple[tuple[int, ...], str | None] | None:
    if not re.match(r"^(?:every|each|on\s+week|week|daily|nightly|on\s+\w+days$|\w+days$)", c):
        return None
    part = None
    pm = re.search(r"\b(morning|afternoon|evening|night)$", c)
    if pm:
        part = pm.group(1)
    if re.search(r"\b(?:weekdays?|school\s+day)\b", c):
        return (0, 1, 2, 3, 4), part
    if re.search(r"\bweeknights?\b", c):
        return (6, 0, 1, 2, 3), part or "night"
    if re.search(r"\bweekends?\b", c):
        return (5, 6), part
    for i, d in enumerate(_DAYS):
        if re.search(r"\b" + d + r"s?\b", c):
            return (i,), part
    if re.search(r"\b(?:day|daily|morning|afternoon|evening|night|nightly)\b", c):
        if c == "nightly":
            part = "night"
        return tuple(range(7)), part
    return None


def _clock_set(w: When, hour: int, minute: int, meridiem: str | None) -> bool:
    if w.hour is not None and (w.hour, w.minute) != (hour, minute):
        return False
    if not _set(w, meridiem=meridiem):
        return False
    w.hour, w.minute = hour, minute
    return True


def _set(w: When, **kw) -> bool:
    for k, v in kw.items():
        if v is None:
            continue
        have = getattr(w, k)
        if have is not None and have != v:
            return False
        setattr(w, k, v)
    return True


def _take_prefix(s: str, w: When) -> tuple[str, bool]:
    """Consume time chunks from the start of `s` into `w`. (rest, ok)."""
    took = False
    while True:
        m = _CHUNK_START.match(s)
        if not m:
            return s, True
        if not _read_chunk(m.group("c"), w):
            return s, False
        took = True
        s = s[m.end():]


def _take_suffix(s: str, w: When) -> tuple[str, bool]:
    """Consume time chunks from the end of `s` into `w`. (rest, ok)."""
    while True:
        m = _CHUNK_END.search(s)
        if not m or not m.group("c").strip():
            return s, True
        head = s[:m.start()].rstrip(" ,")
        if not head:
            return s, True
        if not _read_chunk(m.group("c"), w):
            return s, False
        s = head


def _clean_words(words: str) -> str:
    words = " ".join(words.split()).strip(" ,:;-")
    q = re.match(r'^["“\'](.+?)["”\']([.!?]*)$', words)
    if q:
        words = q.group(1).strip() + q.group(2)
    words = words.replace("“", "").replace("”", "").replace('"', "")
    return words[:1].upper() + words[1:]


def _is_thing(words: str) -> bool:
    """A thing ("dinner", "the bake sale"), not a sentence."""
    bare = words.strip(" .!?")
    return (bool(bare) and len(bare.split()) <= NOUN_PHRASE_MAX_WORDS
            and not _CLAUSE.search(bare))


@dataclass
class Read:
    """What a sentence asks: a request (timed or not)."""
    words: str
    when: When
    timed: bool                  # the delivery time is in the sentence
    problem: str | None = None   # "contradiction": two different times
    next_break: bool = False     # "at the next break": Announce Now's own delivery
    unread: str | None = None    # scheduling words before the message this cannot read


def read(text: str) -> Read | None:
    """The announcement request in `text`, or None when it is not one."""
    s = " ".join(str(text or "").replace("’", "'").split())
    s = _LEAD.sub("", s, count=1)
    w = When()
    s, ok = _take_prefix(s, w)
    s = re.sub(r"^\s*,?\s*(?:please\s+)?", "", s)
    kind, aud, conn = None, None, ""
    next_break, unread = False, None
    say = _SAY.match(s)
    if say:
        kind, words = "say", say.group("words")
        tail = say.group("rest")
        if tail.strip(" .!?"):
            extra = When()
            r3, ok3 = _take_prefix(tail, extra)
            if extra.empty or r3.strip(" .!?"):
                return None
            ok = ok and ok3 and _merge(w, extra)
    else:
        for k, rx in _REQ:
            m = rx.match(s)
            if m:
                kind, rest = k, m.group("rest")
                aud = m.groupdict().get("aud")
                break
        if kind is None:
            return None
        if kind == "announce" and _URGENT.match(rest):
            return None                      # Announce Now's own words
        if kind == "add":
            # "an announcement for 12:25 saying ...": "for" before a time is "at"
            bare = re.sub(r"^\s*for\s+", " ", rest, count=1, flags=re.I)
            if bare != rest and _CHUNK_START.match(bare):
                rest = bare
        after = When()
        r2, ok2 = _take_prefix(rest, after)
        day_only = after.hour is None and after.relative is None and after.repeat is None
        if not after.empty and kind != "announce" and day_only \
                and not re.match(r"^\s*(?:[,:]|(?:that|to|about)\b)", r2):
            # "tell everyone tomorrow is trash day": the day is the words
            after = When()
        # "announce at 6, dinner": the comma that says the time is when, not
        # words, is consumed with the time itself
        took_comma = "," in rest[:len(rest) - len(r2)] or re.match(r"^\s*,", r2)
        # "announce after 8 PM that the bins go out tonight": a time the
        # words are joined to by "that" / "saying" is when (voice V1)
        joined = re.match(r"^\s*(?:[:]|(?:that|saying|to\s+say)\b)", r2, re.I)
        if not after.empty and (kind != "announce" or took_comma or joined):
            # "tell everyone at 6 that ...", "announce at 6, dinner"
            ok = ok and ok2 and _merge(w, after)
            rest = r2
        nb = _NEXT_BREAK_LEAD.match(rest)
        if nb:
            next_break, rest = True, rest[nb.end():]
        cm = _CONNECT.match(rest)
        conn = (cm.group("c") or "").lower() if cm else ""
        words = rest[cm.end():] if cm else rest
        if w.empty and not conn and not next_break:
            # "announce once it's 8 that ...", "remind the kids before bed
            # that ...": a delivery time before the words that this cannot
            # read. Never an announcement NOW with the time in its words
            # (Owner 12-08, "after 8pm that ..." aired at 7:52): asked.
            lead = _UNREAD_LEAD.match(words)
            if lead and _TIMEISH.search(lead.group("lead")):
                unread, words = lead.group("lead").strip(" ,"), lead.group("words")
    nbt = _NEXT_BREAK_TAIL.search(words)
    if nbt and w.empty:
        next_break, words = True, words[:nbt.start()]
    if w.empty and not unread:
        # a time after the words: when, if the words are a thing ("dinner
        # at six") or a reminder to do something; otherwise what is said
        trail = When()
        head, ok3 = _take_suffix(words, trail)
        if ok3 and not trail.empty and kind != "remind" and not conn and _is_thing(head):
            w, words = trail, head
    if kind == "remind":
        words = _reminder(words, conn, aud)
    wish = _WISH.match(" ".join(words.split()))
    if wish and kind in ("announce", "add", "tell"):
        who = " ".join(wish.group("aud").lower().split())
        words = f"{wish.group('wish').strip()}, {'everyone' if who == 'every one' else who}!"
    words = _clean_words(words)
    timed = not w.empty
    return Read(words, w, timed, problem=None if ok else "contradiction",
                next_break=next_break and not timed, unread=None if timed else unread)


def _merge(w: When, other: When) -> bool:
    if other.hour is not None and not _clock_set(w, other.hour, other.minute, other.meridiem):
        return False
    for k in ("part", "day", "repeat", "relative"):
        v = getattr(other, k)
        if v is not None and not _set(w, **{k: v}):
            return False
    w.weekday_next = w.weekday_next or other.weekday_next
    w.after = w.after or other.after
    w.said.extend(other.said)
    return True


def _reminder(words: str, conn: str, aud: str | None) -> str:
    """The words of "remind <who> to/about/that ...", said as a reminder."""
    who = " ".join((aud or "").split()).lower()
    every = who in ("everyone", "everybody", "every one", "us")
    for_who = "" if every else f" for {who}"
    words = words.strip()
    if not words:
        return ""
    if conn == "about":
        return f"Reminder{for_who} about {words}"
    return f"Reminder{for_who}: {words}"


# --- the time ----------------------------------------------------------------------

def _ampm(w: When, words: str) -> str | None:
    if w.meridiem:
        return w.meridiem
    if w.part:
        return "am" if w.part == "morning" else "pm"
    if w.hour == 12:
        return "pm"
    am, pm = bool(_AM_CUES.search(words)), bool(_PM_CUES.search(words))
    if am != pm:
        return "am" if am else "pm"
    if w.hour is not None and 1 <= w.hour <= 5:
        return "pm"
    return None


def _h24(hour: int, mer: str) -> int:
    return (hour % 12) + (12 if mer == "pm" else 0)


def _day_of(w: When, now: datetime) -> date | None:
    today = now.date()
    if w.day in (None, "today"):
        return today
    if w.day == "tomorrow":
        return today + timedelta(days=1)
    i = _DAYS.index(w.day)
    ahead = (i - today.weekday()) % 7
    if w.weekday_next and ahead == 0:
        ahead = 7
    return today + timedelta(days=ahead)


def _at(d: date, hour: int, minute: int, now: datetime) -> datetime:
    return datetime.combine(d, time(hour, minute), tzinfo=now.tzinfo)


@dataclass
class Plan:
    start: datetime
    rrule: str | None
    rolled: bool = False          # no day said, and today's had passed
    after: bool = False           # "after 8 PM": aired at the first break from then


def resolve(r: Read, now: datetime) -> tuple[Plan | None, str | None]:
    """(the plan, or None and what to ask / refuse: "ampm", "time",
    "passed", "relative_repeat")."""
    w = r.when
    if w.relative is not None:
        if w.repeat or w.day or w.hour is not None:
            return None, "contradiction"
        start = (now + w.relative).replace(second=0, microsecond=0)
        return Plan(start, None), None
    if w.hour is None:
        return None, "time"
    mer = _ampm(w, r.words)
    if w.repeat:
        if mer is None:
            return None, "ampm"
        hh = _h24(w.hour, mer)
        d = now.date()
        for _ in range(8):
            if d.weekday() in w.repeat and _at(d, hh, w.minute, now) > now:
                break
            d += timedelta(days=1)
        start = _at(d, hh, w.minute, now)
        if len(w.repeat) == 7:
            rule = "FREQ=DAILY"
        else:
            rule = "FREQ=WEEKLY;BYDAY=" + ",".join(_BYDAY[i] for i in sorted(w.repeat))
        return Plan(start, rule, after=w.after), None
    d = _day_of(w, now)
    if mer is None:
        if w.day not in (None, "today"):
            return None, "ampm"
        ahead = [m for m in ("am", "pm") if _at(d, _h24(w.hour, m), w.minute, now) > now]
        if len(ahead) != 1:
            return None, "ampm" if ahead else "passed_today"
        mer = ahead[0]
    start = _at(d, _h24(w.hour, mer), w.minute, now)
    if start <= now and w.day in _DAYS and not w.weekday_next:
        # "on Saturday at 10", said on a Saturday afternoon: next Saturday
        start = _at(d + timedelta(days=7), _h24(w.hour, mer), w.minute, now)
    if start <= now:
        if w.day is not None:
            return None, "passed"
        return Plan(start + timedelta(days=1), None, rolled=True, after=w.after), None
    return Plan(start, None, after=w.after), None


def _clock(t: datetime) -> str:
    return t.strftime("%I:%M %p").lstrip("0")


def say_when(plan: Plan, now: datetime) -> str:
    t = plan.start
    if plan.rrule:
        if plan.rrule == "FREQ=DAILY":
            every = "every day"
        else:
            days = plan.rrule.split("BYDAY=")[1].split(",")
            if days == ["MO", "TU", "WE", "TH", "FR"]:
                every = "every weekday"
            elif days == ["SA", "SU"]:
                every = "every weekend day"
            else:
                every = "every " + " and ".join(_DAYS[_BYDAY.index(x)].title() for x in days)
        first = _day_word(t.date(), now)
        return f"{every} {'after' if plan.after else 'at'} {_clock(t)}, starting {first}"
    day = _day_word(t.date(), now)
    if day == "today" and t.hour >= 17:
        day = "tonight"
    return f"{day} {'after' if plan.after else 'at'} {_clock(t)}"


def _day_word(d: date, now: datetime) -> str:
    n = (d - now.date()).days
    if n == 0:
        return "today"
    if n == 1:
        return "tomorrow"
    if 1 < n < 7:
        return _DAYS[d.weekday()].title()
    return d.strftime("%A, %B ") + str(d.day)


# --- the conversation ------------------------------------------------------------------

def _reply(text: str, ok: bool, reason: str | None, **extra) -> dict[str, Any]:
    return {"handled": True, "ok": ok, "reason": reason, "reply": text, **extra}


def _quote(words: Any) -> str:
    import programming_actions
    return programming_actions._quote(words)


class _Undo:
    """The announcement this door just scheduled, for "cancel that" as its
    very next sentence (taken by every sentence, used or not)."""

    def __init__(self):
        self._items: dict[str, tuple[dict[str, Any], datetime]] = {}
        self._lock = threading.Lock()

    def put(self, door: str | None, plan: dict[str, Any], until: datetime) -> None:
        with self._lock:
            self._items[door or "default"] = (plan, until)

    def take(self, door: str | None, now: datetime | None) -> dict[str, Any] | None:
        with self._lock:
            item = self._items.pop(door or "default", None)
        if item is None or now is None or now >= item[1]:
            return None
        return item[0]

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


UNDO = _Undo()
_UNDO_RE = re.compile(r"^\s*(?:(?:no,?\s+)?(?:cancel|undo|scratch|delete|remove|drop)\s+(?:that|it)"
                      r"(?:\s+(?:one|announcement))?|undo|never\s*mind(?:\s+that)?|forget\s+(?:it|that))"
                      r"\s*[.!?]*\s*$", re.I)


def undo(waiting: dict[str, Any] | None, text: str) -> dict[str, Any] | None:
    """"cancel that" right after a new announcement was scheduled: off the
    calendar again (every repeat with it). None when it is not that."""
    if waiting is None or not _UNDO_RE.match(" ".join(str(text or "").split())):
        return None
    write = {"op": "delete", "entity_id": waiting["entity_id"], "start": waiting["start"],
             "payload": waiting["payload"], "scope": "series" if waiting.get("rrule") else "one",
             "said": f"Okay, {_quote(waiting['payload'])} is off the announcements calendar."}
    return _reply("I couldn't change the announcements calendar from here, so it's still "
                  "scheduled.", False, "calendar_write_unavailable", calendar_write=write)


def handle(text: str, local_now: datetime | None, door: str | None) -> dict[str, Any] | None:
    """The answer to a request to announce, or None (not one)."""
    try:
        r = read(text)
    except Exception:  # noqa: BLE001 -- a sentence this cannot read is not its
        import logging
        logging.getLogger("musicbrain").warning("announcement schedule read failed",
                                                exc_info=True)
        return None
    if r is None:
        return None
    if r.unread:
        # a time it cannot read: asked, never announced now (Owner 12-08)
        if not r.words.strip(" .!?") or local_now is None:
            return _reply(f"I couldn't tell when {_quote(r.unread)} is, so nothing was announced or "
                          "scheduled.", False, "clarify_time")
        return _ask(r, "time", local_now, door, unread=r.unread)
    if not r.timed:
        # no delivery time: Announce Now's, as it always was
        return _reply("That's an announcement for right now. Send it from the Request Line and "
                      "it goes out at the next break.", False, "announce_untimed",
                      announce_now=True, message=r.words, next_break=r.next_break)
    if not r.words.strip(" .!?"):
        return _reply("What should the announcement say? Nothing was scheduled.", False,
                      "announce_no_words")
    if r.problem:
        return _reply("I heard two different times there, so nothing was scheduled. When should "
                      "it go out?", False, "clarify_time")
    if local_now is None:
        return _reply("I can't tell the station's time right now, so nothing was scheduled.",
                      False, "station_clock_unknown")
    return _complete(r, local_now, door)


def _complete(r: Read, now: datetime, door: str | None) -> dict[str, Any]:
    import announce_copy
    import announcements as AN
    import programming_intent as PI
    plan, need = resolve(r, now)
    if need in ("ampm", "time"):
        return _ask(r, need, now, door)
    if need == "passed":
        return _reply(f"That time has already passed, so nothing was scheduled. "
                      f"When should {_quote(r.words)} go out?", False, "time_passed")
    if need == "passed_today":
        return _reply(f"Both of today's {r.when.hour} o'clocks have passed, so nothing was "
                      "scheduled. Did you mean tomorrow?", False, "time_passed")
    if need == "contradiction" or plan is None:
        return _reply("I heard two different times there, so nothing was scheduled. When should "
                      "it go out?", False, "clarify_time")
    summary = AN.summary_for(announce_copy.MODE_SMART, r.words)
    parsed = announce_copy.parse_summary(summary)
    if parsed["invalid_reason"] or len(r.words) > MAX_WORDS_CHARS:
        return _reply("Those words are too long for an announcement, so nothing was scheduled.",
                      False, parsed["invalid_reason"] or "payload_too_long")
    try:
        cal = AN.writable_calendar()
    except AN.StoreUnavailable:
        cal = None
    if cal is None:
        return _reply("I can't schedule announcements until an announcements calendar is chosen "
                      "in ParlorWave Settings, under Calendars. Nothing was scheduled.", False,
                      "no_announcement_calendar")
    if not cal.get("create"):
        return _reply("The announcements calendar doesn't let ParlorWave add events, so nothing "
                      "was scheduled. Choose a calendar that does in Settings.", False,
                      "calendar_not_writable")
    when = say_when(plan, now)
    said = f"Scheduled: {_quote(parsed['payload'])} {when}. Say “cancel that” to take it back."
    try:
        import settings as settings_mod
        if not settings_mod.announcements_config().get("enabled", True):
            said += " Announcements are switched off in Settings, so it won't air until they're on."
    except Exception:  # noqa: BLE001
        pass
    write = {"op": "create", "entity_id": cal["entity_id"], "start": plan.start.isoformat(),
             "summary": summary, "payload": parsed["payload"], "rrule": plan.rrule,
             "said": said}
    UNDO.put(door, {"entity_id": cal["entity_id"], "start": write["start"],
                    "payload": parsed["payload"], "rrule": plan.rrule},
             now + PI.PC.PROPOSAL_TTL)
    return _reply("I couldn't reach the announcements calendar from here, so nothing was "
                  "scheduled.", False, "calendar_write_unavailable", calendar_write=write)


def _ask(r: Read, need: str, now: datetime, door: str | None,
         unread: str | None = None) -> dict[str, Any]:
    import programming_intent as PI
    if unread:
        asked = (f"I couldn't read {_quote(unread)} as a time. What time should {_quote(r.words)} go "
                 "out? Nothing is scheduled or announced yet.")
        choices = ({"label": "Never mind", "say": "no"},)
    elif need == "ampm":
        h = f"{r.when.hour}:{r.when.minute:02d}" if r.when.minute else str(r.when.hour)
        asked = f"{h} in the morning or {h} in the evening? Nothing is scheduled yet."
        choices = ({"label": f"{h} AM", "say": "in the morning"},
                   {"label": f"{h} PM", "say": "in the evening"},
                   {"label": "Never mind", "say": "no"})
    else:
        asked = f"What time should {_quote(r.words)} go out? Nothing is scheduled yet."
        choices = ({"label": "Never mind", "say": "no"},)
    PI.CONFIRMS.put(door, {"kind": "announce_schedule", "need": need, "read": r,
                           "question": asked, "choices": choices}, now)
    return _reply(asked, True, "clarify_" + need, question=True)


def answer(waiting: dict[str, Any], text: str, local_now: datetime | None,
           door: str | None) -> dict[str, Any] | None:
    """The asker's next sentence after "morning or evening?" / "what time?";
    None when it is not an answer (the sentence is read as usual)."""
    import programming_intent as PI
    t = " ".join(str(text or "").split())
    r: Read = waiting.get("read")
    if not isinstance(r, Read) or local_now is None:
        return None
    if PI._NO.match(t):
        return _reply("Okay, nothing was scheduled.", True, "dropped")
    w = replace(r.when, said=list(r.when.said))
    if waiting.get("need") == "ampm":
        if _PICK_AM.match(t):
            w.meridiem = "am"
        elif _PICK_PM.match(t):
            w.meridiem = "pm"
        else:
            return None
        return _complete(replace(r, when=w), local_now, door)
    extra = When()
    rest, ok = _take_prefix(t, extra)
    if not ok or extra.empty or rest.strip(" .!?"):
        return None
    if not _merge(w, extra):
        return None
    return _complete(replace(r, when=w), local_now, door)
