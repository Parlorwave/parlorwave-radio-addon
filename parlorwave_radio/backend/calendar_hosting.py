"""How the station says one entry from the listener's calendar.

A calendar title is the listener's own shorthand, written for themselves:
"Dr Okafor", "Team mtg", "Choir 1830-2000" (invented examples). Read out
exactly as typed, a speech engine spells "Dr" as letters, stops dead at
"Dr." as if it ended a sentence, and reads "1830-2000" as a subtraction: a
reminder for "Dr Okafor" is heard as "D R ... Okafor".

Three separate things live here, and they must stay separate:

    spoken_title(title)   HOW the title is voiced. Pronunciation only, for
                          the speech copy at the TTS boundary
                          (speech.normalize_for_tts). The written title --
                          what is stored, shown, anchored and marked aired --
                          is never changed. "Dr" is voiced "Doctor";
                          "appt" "appointment"; "1830-2000" "eighteen
                          thirty to twenty hundred".
    reading(title)        WHAT the shorthand probably means, as a GUESS.
                          Only from a small, fixed glossary, only for the
                          title's own words, and always said as a guess
                          ("I'm assuming that's ..."). It never adds a
                          place, a person, a purpose or a time the title
                          does not already carry. When a title has a
                          second honest parse (a doctor's abbreviation
                          before the one ambiguous appointment word in
                          _AMBIGUOUS_APPT, which also reads as a name: an
                          appointment, or a meeting with a doctor of that
                          name) that parse is the only material a joke
                          may use.
    line(event, ...)      the floor's sentence for one DUE entry: the title
                          as written, the supplied start time, and -- when
                          the gates allow -- the guess and the deadpan
                          aside. Deterministic, budget-aware, never a model.

GATES ON THE ASIDE (all must hold):
  * the title has a second parse (`reading.alternate`);
  * nothing in the title is sensitive (SENSITIVE: health crises, grief,
    legal trouble...). A sensitive title gets no guess at all;
  * chattiness is not "low" (the listener asked for less talk);
  * this is the entry's FIRST mention (the guess and the joke air once,
    not at 4 h, 2 h and 1 h; later reminders say the title plainly);
  * the entry is not imminent (more than IMMINENT_MIN away): close to the
    time, the time comes first and nothing is played for laughs;
  * the whole break still fits its word budget.
Each gate that fails steps down -- aside -> guess -> the plain clause the
floor has always used -- and the title and time are in every step, so a
due entry is never dropped for being talked about at length.

Pure: no I/O, no clock, no model. Never raises from `line`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

#: Within this many minutes the entry is said plainly, time first.
IMMINENT_MIN = 30

#: Words that make a title off-limits for a guess or a joke. Matched as
#: whole words (or word stems ending in *), case-insensitively, on the
#: title. Deliberately broad: a missed joke costs nothing.
SENSITIVE = (
    "funeral*", "memorial*", "wake", "vigil", "burial", "bury", "cemetery",
    "hospice", "obituar*", "condolence*", "grief", "griev*", "mourn*",
    "death", "died", "dying", "passed",
    "hospital*", "surgery", "surgeon", "surgical", "operation", "biopsy",
    "chemo*", "oncolog*", "cancer", "radiation", "dialysis", "infusion",
    "icu", "er", "emergency", "ambulance", "mri", "ct", "scan", "scans",
    "results", "diagnosis", "prognosis", "test", "tests", "screening",
    "therapy", "therapist", "counsel*", "psych*", "rehab", "recovery",
    "aa", "na", "sponsor", "ivf", "fertility", "ob", "obgyn", "ultrasound",
    "pregnan*", "miscarriage", "court", "hearing", "trial", "lawyer",
    "attorney", "legal", "divorce", "custody", "probation", "parole",
    "bail", "arraignment", "deposition", "police", "eviction", "bankrupt*",
    "layoff", "fired", "severance", "euthan*", "put down", "sick", "ill",
)

#: Shorthand voiced as a word. Keys are lowercase, without a full stop.
#: Only expansions with ONE reading belong here: "apt" (apartment,
#: appointment, or the word) and "St" (Saint, Street) are left as written.
_SAY = {
    "appt": "appointment", "appts": "appointments",
    "mtg": "meeting", "mtgs": "meetings", "mtng": "meeting",
    "bday": "birthday", "b-day": "birthday",
    "dept": "department", "vs": "versus",
    "w/": "with", "w/o": "without", "&": "and", "@": "at",
}
#: Courtesy titles, voiced only directly before another word, and only in
#: the capitalisation a title is written in ("MS" is not "Ms").
_HONORIFIC = {"Mr": "Mister", "Mrs": "Missus", "Ms": "Miz"}
#: Words that, directly before a final "Dr", still make it Doctor
#: ("appt w/ Dr", "see Dr", "call the Dr"); any other capitalised word
#: before a final "Dr" reads as a street ("Elm Dr") and is left alone.
_DR_LEADS = {"w/", "with", "see", "call", "the", "to", "at", "@"}

#: Appointment kinds the guess knows: token -> how the guess says it.
_KINDS = {
    "dr": "a doctor's appointment", "doctor": "a doctor's appointment",
    "doc": "a doctor's appointment",
    "dentist": "a dentist appointment", "dental": "a dental appointment",
    "vet": "a vet appointment", "eye": "an eye appointment",
    "hair": "a hair appointment", "haircut": "a haircut appointment",
}
#: The tokens that mean appointment. "apt" also means other things.
_APPT = {"appt", "appointment"}
_AMBIGUOUS_APPT = {"apt"}

_TOKEN_RE = re.compile(r"\S+")
_RANGE_24H_RE = re.compile(r"^([01]\d|2[0-3])([0-5]\d)[-–]([01]\d|2[0-3])([0-5]\d)$")

_ONES = ("zero", "one", "two", "three", "four", "five", "six", "seven",
         "eight", "nine", "ten", "eleven", "twelve", "thirteen", "fourteen",
         "fifteen", "sixteen", "seventeen", "eighteen", "nineteen")
_TENS = {2: "twenty", 3: "thirty", 4: "forty", 5: "fifty"}


def _words(n: int) -> str:
    if n < 20:
        return _ONES[n]
    tens, ones = divmod(n, 10)
    return _TENS[tens] + (f"-{_ONES[ones]}" if ones else "")


def _say_24h(hh: str, mm: str) -> str:
    """'2000' -> 'twenty hundred', '0645' -> 'oh six forty-five',
    '0705' -> 'oh seven oh five', '0000' -> 'zero hundred'. How a
    four-digit clock is read aloud; it is not converted to AM/PM, because
    that would be the station deciding what the listener meant."""
    h, m = int(hh), int(mm)
    head = ("oh " + _ONES[h]) if hh.startswith("0") and h else _words(h)
    if m == 0:
        return f"{head} hundred"
    return f"{head} {('oh ' + _ONES[m]) if m < 10 else _words(m)}"


def _bare(token: str) -> str:
    """The token without trailing punctuation or a full stop, lowercased."""
    return token.rstrip(".,;:!?").lower()


def _keep_case(original: str, spoken: str) -> str:
    return spoken[:1].upper() + spoken[1:] if original[:1].isupper() else spoken


def spoken_title(title: str) -> str:
    """The title as it should be VOICED. Pronunciation only: every word of
    the written title is still said, in order; shorthand is voiced as the
    word it stands for, and nothing is added. Unknown shorthand is left
    exactly as written. Pure; never raises."""
    try:
        text = str(title or "")
        tokens = [(m.start(), m.end(), m.group(0)) for m in _TOKEN_RE.finditer(text)]
        out: list[str] = []
        last = 0
        for i, (a, b, tok) in enumerate(tokens):
            out.append(text[last:a])
            last = b
            out.append(_say_token(tok, i, tokens))
        out.append(text[last:])
        return "".join(out)
    except Exception:  # noqa: BLE001 - speech polish is never load-bearing
        return str(title or "")


def _say_token(tok: str, i: int, tokens: list[tuple[int, int, str]]) -> str:
    trail = tok[len(tok.rstrip(",;:!?")):]
    core = tok[:len(tok) - len(trail)] if trail else tok
    bare = core.rstrip(".")
    low = bare.lower()
    has_next = i + 1 < len(tokens)
    # a glued "w/Dr" -> "with Dr" (then judged on its own)
    if low.startswith("w/") and len(low) > 2 and low != "w/o":
        rest = core[2:]
        return "with " + _say_token(rest + trail, i, tokens)
    if low == "dr":
        if has_next:
            return "Doctor" + trail if bare[:1].isupper() else "doctor" + trail
        prev = _bare(tokens[i - 1][2]) if i else ""
        prev_raw = tokens[i - 1][2] if i else ""
        if i == 0 or prev in _DR_LEADS or not prev_raw[:1].isupper():
            return _keep_case(bare, "doctor") + trail
        return tok                      # "Elm Dr": a street, not a guess
    if bare in _HONORIFIC and has_next:
        return _HONORIFIC[bare] + trail
    if low in _SAY:
        return _keep_case(bare, _SAY[low]) + trail
    m = _RANGE_24H_RE.match(core)
    if m:
        return f"{_say_24h(m.group(1), m.group(2))} to {_say_24h(m.group(3), m.group(4))}{trail}"
    return tok


@dataclass(frozen=True)
class Reading:
    """A guess at what a shorthand title means. `guess` is said as a guess;
    `alternate` is the title's second honest parse, the only joke
    material, or None."""
    guess: str
    alternate: str | None = None


def sensitive(title: str) -> bool:
    """Does the title touch anything a guess or a joke must stay away from?
    Errs towards True: an unmade joke costs nothing."""
    low = " " + re.sub(r"[^a-z0-9/&@' -]+", " ", str(title or "").lower()) + " "
    words = set(low.split())
    for w in SENSITIVE:
        if " " in w:
            if f" {w} " in low:
                return True
        elif w.endswith("*"):
            stem = w[:-1]
            if any(t.startswith(stem) for t in words):
                return True
        elif w in words:
            return True
    return False


def reading(title: str) -> Reading | None:
    """The glossary's guess for a shorthand title, or None. Only titles of
    exactly two words, an appointment KIND and an appointment word, are
    read ("Doc appt", or a kind such as "Haircut" before the ambiguous
    abbreviation); anything longer or
    unknown is said as written and not interpreted. A sensitive title is
    never read."""
    try:
        raw = [t for t in str(title or "").split() if t]
        if len(raw) != 2 or sensitive(title):
            return None
        kind, appt = (_bare(t).rstrip(".") for t in raw)
        kind = kind.removesuffix("'s")
        if kind not in _KINDS or appt not in (_APPT | _AMBIGUOUS_APPT):
            return None
        if appt in _APPT and kind not in ("dr", "doc"):
            return None                 # "Vet appointment" needs no guess
        alternate = None
        if appt in _AMBIGUOUS_APPT and kind in ("dr", "doctor"):
            # Dr + one more word is also how a NAME is written
            name = raw[1].rstrip(".,;:!?")
            alternate = f"a meeting with a doctor named {name[:1].upper()}{name[1:]}"
        return Reading(guess=_KINDS[kind], alternate=alternate)
    except Exception:  # noqa: BLE001
        return None


#: The guessing lines. {title} is the written title, {start} the supplied
#: start time, {guess}/{alternate} from `reading`. Every member names the
#: title and the time.
ASIDE = (
    ("cal.reading_aside",
     "You've got something at {start} labeled {title}. I'm assuming that's "
     "{guess}, although I suppose it could be {alternate}. Either way, "
     "{start}."),
    ("cal.reading_aside_either",
     "Your calendar says {title} at {start}. I'm going to guess that's "
     "{guess}, and not {alternate}. Either way, {start}."),
)
GUESS = (
    ("cal.reading_guess",
     "You've got something at {start} labeled {title}. I'm assuming that's "
     "{guess}."),
    ("cal.reading_guess_on",
     "On your calendar at {start}: {title}. I'm guessing that's {guess}."),
)
GUESS_ALLDAY = (
    ("cal.reading_guess_allday",
     "You've got something {lead} labeled {title}. I'm assuming that's "
     "{guess}."),
)


def _fits(sentence: str, words_left: int | None) -> bool:
    return words_left is None or len(sentence.split()) <= words_left


def line(event: dict[str, Any] | None, *, seed: int = 0,
         chattiness: str | None = None, words_left: int | None = None,
         avoid_ids: tuple[str, ...] = ()) -> tuple[str, str] | None:
    """(template_id, sentence) for a DUE entry when a guessing line applies
    and fits, else None -- and None means the caller's plain clause, which
    always carries the title and time. `words_left` is what the break can
    still afford; None means no budget is known. Never raises."""
    try:
        ev = event or {}
        title = str(ev.get("title") or "").strip()
        if not title:
            return None
        r = reading(title)
        if r is None:
            return None
        if ev.get("first_mention") is not True:
            # the guess is said once per entry; the 2 h and 1 h reminders
            # (and a record from before this field existed) say it plainly
            return None
        if ev.get("all_day"):
            lead = str(ev.get("lead") or "").strip()
            if not lead:
                return None
            pools = [(GUESS_ALLDAY, {"lead": lead})]
        else:
            start = str(ev.get("start_time") or "").strip()
            if not start:
                return None
            pools = []
            minutes = ev.get("minutes_until")
            imminent = isinstance(minutes, (int, float)) and minutes <= IMMINENT_MIN
            if imminent:
                return None             # close to the time: the time, plainly
            aside_ok = r.alternate is not None and chattiness != "low"
            if aside_ok:
                pools.append((ASIDE, {"start": start}))
            pools.append((GUESS, {"start": start}))
        values = {"title": title, "guess": r.guess, "alternate": r.alternate or ""}
        for pool, extra in pools:
            ordered = sorted(range(len(pool)),
                             key=lambda k: ((k - seed) % len(pool),))
            ordered = ([k for k in ordered if pool[k][0] not in avoid_ids]
                       + [k for k in ordered if pool[k][0] in avoid_ids])
            for k in ordered:
                tid, tpl = pool[k]
                sentence = tpl.format(**values, **extra)
                if _fits(sentence, words_left):
                    return tid, sentence
        return None
    except Exception:  # noqa: BLE001 - the plain clause is always there
        return None
