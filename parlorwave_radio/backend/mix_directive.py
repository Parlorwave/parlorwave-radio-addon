"""Mix directives: a listener's temporary instruction about the MUSIC MIX,
kept apart from what plays it.

"Add a Christmas song every third song", "make that every other song",
"actually, all Christmas music", "okay, back to normal". None of these asks
for a new station. They ask the station that is already playing -- most
often the listener's own Music Assistant queue -- to let something in at a
cadence, for a while, and then to stop.

This module is the deterministic half of that, and only that:

    Directive        what was asked: a theme, a cadence (every Nth song;
                     every 1 = only the theme), who it belongs to (one
                     queue, one listening session) and when it ends.
    read(text, ...)  the phrase reader for the first slice's sentences.
                     The LLM's job (understanding a free-form request,
                     classifying music it has not seen tagged) sits behind
                     the `interpreter` seam and returns the same Change; a
                     Change is validated here whoever produced it.
    THEMES/classify  which library tracks belong to a theme, with a
                     confidence tier and the reasons. Artist names alone
                     never qualify a track ("Billie Holiday", "Noel ...").
    due(...)         whether the NEXT music slot is the theme's, from the
                     evidence of what actually played -- never a counter,
                     so a restart or a missed boundary cannot drift it.
    pick(...)        which theme track, avoiding repeats and the artist
                     just heard.
    expired(...)     whether the directive is over: its time is up, or the
                     listening session it was made in has ended.

What it does NOT do: read Music Assistant, write a queue, call a model, or
decide whether a boundary is safe to touch. Those belong to the executor
(mix_executor), which consults this module and the queue's own safety
rules (queue_compat, the News/DJ boundary gates) before any write. Pure:
no I/O, no clock -- every `now` is passed in.

NO NEW KNOWLEDGE SOURCE. A theme is recognised from the connected Music
Assistant catalog's own fields (title, album, genre tags). Nothing is
looked up elsewhere.
"""

from __future__ import annotations

import random
import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable

# --- lifetime ---------------------------------------------------------------

#: A directive lasts this long after it was set or last changed. Long
#: enough for an afternoon of cooking; short enough that tomorrow's music
#: is never still Christmas because of something said today.
DEFAULT_TTL = timedelta(hours=4)
#: The longest a listener may ask for in HOURS ("for six hours"). "For the
#: rest of the day" is not a duration: it lasts until the next local midnight
#: (Owner 12-07; rest_of / mix_program.rest_of_end), whatever the hour.
MAX_TTL = timedelta(hours=12)
#: The listening session is over when the queue has played no music for
#: this long. A directive never outlives its session.
SESSION_IDLE_END = timedelta(minutes=20)

#: Cadence bounds. every=1 is "only the theme" (exclusive programming).
EVERY_MIN, EVERY_MAX = 1, 10

#: A theme pool smaller than this cannot keep a cadence without repeats
#: inside an afternoon; "only the theme" needs a real station's worth.
POOL_MIN_CADENCE = 8
POOL_MIN_ONLY = 25
POOL_MIN_ONLY_ARTISTS = 3
#: Never repeat a theme track inside this many theme plays (bounded by
#: the pool: with 12 tracks the window is 11).
REPEAT_WINDOW = 40
#: The shortest theme track the mix puts in, in seconds. Music Assistant
#: buffers the next song 6-20 s into a short one, so the DJ break after a
#: song under two minutes failed in most observed cases; a mix must not
#: cost the DJ the break that follows it. Some holiday albums carry 46-78 s
#: snippets. A track of unknown length is kept.
MIN_TRACK_S = 120

MODES = ("every",)          # weighted ("share") and avoid arrive in phase 3

#: ROTATION ACROSS MIXES (A51-MR, Alpha 5.1). Given the household's actual
#: plays -- {uri: when it last started}, any session on any queue -- a pick
#: draws only from the songs heard LEAST recently: every candidate never
#: heard, then the oldest heard, ROTATION_TIER_MIN of them at least and one
#: in ROTATION_TIER_DIV of the candidates otherwise (8 of 49), ties at the
#: tier's edge kept in. Inside the tier the draw is mildly weighted toward
#: the oldest. History only ORDERS the candidates the existing rules left;
#: it never removes one, so it can never cost a slot or a cadence, and with
#: no history the pick is exactly the seeded choice it always was.
ROTATION_TIER_MIN = 3
ROTATION_TIER_DIV = 6
#: WHEN THE POOL IS TOO SMALL FOR THE WINDOWS (A51-MR). The windows above
#: keep a song out for 60 queue items, so a pool smaller than what a
#: cadence needs in that time ("only Christmas" from 49 songs; every other
#: song from 25) used to give the slot back to the listener's own music --
#: silently, the listener was told nothing would run out. With `relax`, the
#: pick instead repeats the songs this queue played LONGEST ago (the same
#: tier, by queue position), never one of its last RELAX_MIN_GAP songs. The
#: caller relaxes only for a pool the listener was not warned is small.
RELAX_MIN_GAP = 8


@dataclass(frozen=True)
class Directive:
    theme: str
    every: int
    queue_id: str
    session_id: str | None
    created_at: str           # station-clock ISO, aware
    expires_at: str           # station-clock ISO, aware
    origin_text: str = ""
    #: theme tracks this directive put in the queue: [{uri, queue_item_id,
    #: at}], newest last, bounded. The executor appends; it is evidence for
    #: `due` and the repeat window, never a schedule.
    inserted: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    @property
    def only(self) -> bool:
        return self.every == 1

    def to_dict(self) -> dict[str, Any]:
        return {"theme": self.theme, "every": self.every,
                "queue_id": self.queue_id, "session_id": self.session_id,
                "created_at": self.created_at, "expires_at": self.expires_at,
                "origin_text": self.origin_text[:200],
                "inserted": [dict(i) for i in self.inserted][-REPEAT_WINDOW:]}

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "Directive":
        """Strict: anything malformed raises ValueError (the store then
        treats the directive as gone, never as a different one)."""
        if not isinstance(d, dict):
            raise ValueError("directive must be an object")
        theme = d.get("theme")
        every = d.get("every")
        if theme not in THEMES:
            raise ValueError(f"unknown theme {theme!r}")
        if isinstance(every, bool) or not isinstance(every, int) \
                or not EVERY_MIN <= every <= EVERY_MAX:
            raise ValueError(f"every out of range: {every!r}")
        for key in ("queue_id", "created_at", "expires_at"):
            if not isinstance(d.get(key), str) or not d[key]:
                raise ValueError(f"{key} missing")
        for key in ("created_at", "expires_at"):
            if datetime.fromisoformat(d[key]).tzinfo is None:
                raise ValueError(f"{key} must be timezone-aware")
        ins = d.get("inserted") or []
        if not isinstance(ins, list) or not all(isinstance(i, dict) for i in ins):
            raise ValueError("inserted must be a list of objects")
        return Directive(theme=theme, every=every, queue_id=d["queue_id"],
                         session_id=d.get("session_id"),
                         created_at=d["created_at"], expires_at=d["expires_at"],
                         origin_text=str(d.get("origin_text") or "")[:200],
                         inserted=tuple(dict(i) for i in ins[-REPEAT_WINDOW:]))


# --- themes and classification ---------------------------------------------

@dataclass(frozen=True)
class Theme:
    key: str
    words: tuple[str, ...]          # how a listener names it
    #: phrases that, in a TRACK title, make it the theme's
    title_strong: tuple[str, ...]
    #: words that, in an ALBUM title, make its tracks the theme's
    album_strong: tuple[str, ...]
    #: words that only count when a second signal agrees
    weak: tuple[str, ...]
    #: MA genre tags that make a track the theme's
    genres: tuple[str, ...]
    #: phrases that are never the theme, wherever they appear
    never: tuple[str, ...]


CHRISTMAS = Theme(
    key="christmas",
    words=("christmas", "xmas", "holiday", "holidays", "festive", "carols",
           "christmas carols", "holiday music", "christmas music"),
    title_strong=(
        "christmas", "xmas", "christmastime", "santa claus", "jingle bell", "jingle bells",
        "silent night", "o holy night", "holy night", "sleigh ride",
        "let it snow", "winter wonderland", "deck the halls", "feliz navidad",
        "white christmas", "rudolph", "frosty the snowman", "mistletoe",
        "little drummer boy", "joy to the world", "hark the herald",
        "o come all ye faithful", "away in a manger", "the first noel",
        "carol of the bells", "we wish you a merry", "o little town of bethlehem",
        "god rest ye", "angels we have heard", "do you hear what i hear",
        "the christmas song", "chestnuts roasting", "holly jolly",
        "rockin around the christmas tree", "here comes santa",
        "santa baby", "blue christmas", "last christmas", "silver bells",
        "it came upon a midnight clear", "good king wenceslas", "noel",
        "navidad", "nutcracker", "auld lang syne"),
    album_strong=("christmas", "xmas", "noel", "navidad", "carols",
                  "a very special christmas", "holiday collection",
                  "holiday album", "holiday songs", "winter wonderland"),
    weak=("holiday", "holidays", "snow", "winter", "santa", "december",
          "sleigh", "bells", "reindeer", "yule", "season"),
    genres=("christmas", "holiday", "xmas", "christmas music",
            "holiday music"),
    never=("santa monica", "santa fe", "santa cruz", "santa ana",
           "santa barbara", "santa clara", "santa rosa", "santeria",
           "holiday road", "holidays in the sun", "boulevard of broken dreams"),
)

THEMES: dict[str, Theme] = {CHRISTMAS.key: CHRISTMAS}

HIGH, MEDIUM, LOW = "high", "medium", "low"


def _norm(text: Any) -> str:
    return " " + re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip() + " "


def _has(haystack: str, phrase: str) -> bool:
    return f" {phrase} " in haystack


def classify(track: dict[str, Any], theme: Theme) -> tuple[str, list[str]]:
    """(confidence, reasons) for one library track and one theme.

    HIGH: a strong title phrase, a strong album word, or a theme genre tag.
    MEDIUM: two different weak words in two places (a weak title word and
    a DIFFERENT weak album word). A title track whose album repeats its one
    weak word is one signal, not two: an invented "Lantern Season" on the
    album "Lantern Season" is LOW. LOW: anything else, including a match in
    the ARTIST name only, which is never a reason. A `never` phrase anywhere
    in the title or album makes it LOW whatever else matched."""
    title = _norm(track.get("title"))
    album = _norm(track.get("album"))
    genres = [_norm(g) for g in (track.get("genres") or []) if g]
    for bad in theme.never:
        if _has(title, bad) or _has(album, bad):
            return LOW, [f"never:{bad}"]
    reasons: list[str] = []
    for p in theme.title_strong:
        if _has(title, p):
            reasons.append(f"title:{p}")
            break
    for p in theme.album_strong:
        if _has(album, p):
            reasons.append(f"album:{p}")
            break
    for g in genres:
        if any(_has(g, t) for t in theme.genres):
            reasons.append(f"genre:{g.strip()}")
            break
    if reasons:
        return HIGH, reasons
    weak: list[str] = []
    words: set[str] = set()
    places = 0
    for where, text in (("title", title), ("album", album)):
        found = [w for w in theme.weak if _has(text, w)]
        if found:
            weak.append(f"{where}~{found[0]}")
            words.update(found)
            places += 1
    if places >= 2 and len(words) >= 2:
        return MEDIUM, weak
    return LOW, weak


def _too_short(duration: Any) -> bool:
    """Known to be under MIN_TRACK_S. Unknown (None, 0, junk) is not."""
    if isinstance(duration, bool) or not isinstance(duration, (int, float)):
        return False
    return 0 < duration < MIN_TRACK_S


def pool(tracks: Iterable[dict[str, Any]], theme: Theme
         ) -> list[dict[str, Any]]:
    """The theme's playable pool from library tracks: HIGH and MEDIUM only,
    one entry per uri, each carrying its `confidence` and `reasons`, and
    none known to be shorter than MIN_TRACK_S."""
    out: dict[str, dict[str, Any]] = {}
    for t in tracks:
        uri = t.get("uri")
        if not uri or uri in out or _too_short(t.get("duration")):
            continue
        conf, why = classify(t, theme)
        if conf in (HIGH, MEDIUM):
            out[uri] = dict(t, confidence=conf, reasons=why)
    return list(out.values())


def pool_problem(entries: list[dict[str, Any]], every: int) -> str | None:
    """Why this pool cannot carry the cadence asked for, or None."""
    if every == 1:
        artists = {str(e.get("artist") or "").lower() for e in entries}
        if len(entries) < POOL_MIN_ONLY or len(artists) < POOL_MIN_ONLY_ARTISTS:
            return "pool_too_small_for_only"
        return None
    if len(entries) < POOL_MIN_CADENCE:
        return "pool_too_small"
    return None


# --- the phrase reader -------------------------------------------------------

SET, CHANGE, CANCEL = "set", "change", "cancel"


@dataclass(frozen=True)
class Change:
    """What one sentence asks of the mix. `op` is SET (a new directive),
    CHANGE (adjust the active one: a new `every`), or CANCEL. `every` is
    None for CANCEL; `theme` is None when the sentence did not name one
    (a CHANGE of the active directive). `problem` is a refusal code."""
    op: str | None
    theme: str | None = None
    every: int | None = None
    ttl: timedelta | None = None
    problem: str | None = None


_ORDINALS = {"other": 2, "second": 2, "2nd": 2, "third": 3, "3rd": 3,
             "fourth": 4, "4th": 4, "fifth": 5, "5th": 5, "sixth": 6,
             "6th": 6, "seventh": 7, "7th": 7, "eighth": 8, "8th": 8,
             "ninth": 9, "9th": 9, "tenth": 10, "10th": 10}
_NUMBERS = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
            "seven": 7, "eight": 8, "nine": 9, "ten": 10}

_LEAD_RE = re.compile(r"^(?:(?:hey|ok|okay|alright|all right|actually|so|"
                      r"um|uh|dj|please|and|now)[\s,]+)+")
_CANCEL_RE = re.compile(
    r"\b(?:back to normal|go back to normal|return to normal|normal music|"
    r"regular music|cancel (?:that|it|the \w+(?: songs?| music)?)|"
    r"stop (?:the|with the|playing)? ?(?:\w+ )?(?:songs?|music)|"
    r"no more \w+(?: songs?| music)?|enough (?:\w+ )?(?:songs?|music)|"
    r"stop (?:the )?(?:\w+ )?mix(?:ing)?|end the (?:\w+ )?mix|"
    r"turn off the (?:\w+ )?(?:mix|music|songs?)|turn the (?:\w+ )?(?:mix|music|songs?) off|"
    r"that's enough|turn (?:it|that) off)\b")
_EVERY_RE = re.compile(
    r"\bevery\s+(other|second|2nd|third|3rd|fourth|4th|fifth|5th|sixth|6th|"
    r"seventh|7th|eighth|8th|ninth|9th|tenth|10th|\d+(?:st|nd|rd|th)?|two|"
    r"three|four|five|six|seven|eight|nine|ten)\s*(?:songs?|tracks?|tunes?)?\b"
    r"|\b(?:one|1)\s+(?:\w+\s+)?(?:songs?|tracks?)?\s*(?:out of|in)\s+(?:every\s+)?"
    r"(two|three|four|five|six|seven|eight|nine|ten|\d+)\b")
_ONLY_RE = re.compile(
    r"\b(?:all|only|nothing but|just)\s+(?:\w+\s+)?(?:music|songs?|tunes)\b"
    r"|\ball\s+christmas\b|\bonly\s+christmas\b")
_MORE_RE = re.compile(r"\b(?:more often|more of them|more \w+ songs?|a few more)\b")
_LESS_RE = re.compile(r"\b(?:less often|fewer|not so many|less \w+ songs?)\b")
_FEW_RE = re.compile(r"\bevery (?:few|couple(?: of)?|now and (?:then|again)|so often)\b"
                     r"|\bevery so often\b|\bnow and then\b|\boccasional(?:ly)?\b|\bsprinkle\b"
                     r"|\bmix in\b|\bthrow in\b|\badd (?:a|some)\b")
_FOR_RE = re.compile(r"\bfor the rest of the (?:day|afternoon|evening|night)\b"
                     r"|\bfor (?:the next )?(\d+|an?|one|two|three|four|five|six)\s+hours?\b")

# --- other music ---------------------------------------------------------------
#
# A follow-up names no music ("make that every other song", "okay, that's
# enough"), so it is read against the active directive. A sentence that
# names SOME OTHER music is not a follow-up: "no more Pearl Jam" must not end
# a Christmas mix, and "just jazz music" must not make it all Christmas
# (Lab F2, 11-17). The words a steering phrase puts where its music goes are
# its slot; a slot naming music, none of it a theme, means other music.

#: Words a slot may hold without naming music: the mix itself, a word
#: pointing back at it, music in general, the cadence, or filler.
_NOT_MUSIC = frozenset("""
    a an the some any one of that this it them those these all
    mix mixing mixed theme themed extra added special whole thing things stuff
    everything song songs music track tracks tune tunes
    radio playback playing audio sound player speaker speakers
    every other out time times often more less bit little lot few couple
    for now today tonight please thanks thank already then again dj
    and or so too right in on at to with from by until till
    i me my you your we us our
""".split())

_SLOT_END = r"(?=\s*(?:songs?|music|tracks?|tunes?)\b|\s*[,.!?;:]|\s*$)"
#: "no more ___", "that's enough ___", "stop (playing) ___", "cancel ___"
_CANCEL_SLOTS = (re.compile(
    r"\b(?:no more|that's enough|enough|stop playing|stop|cancel)\b"
    r"(?P<s>[a-z0-9' ]*?)" + _SLOT_END),)
#: "fewer ___", "more ___ songs", "just ___ music", "a ___ song every ...",
#: "play ___ every third song"
_CADENCE_SLOTS = (
    re.compile(r"\b(?:fewer|not so many|less|more)\b(?P<s>[a-z0-9' ]*?)" + _SLOT_END),
    re.compile(r"\b(?:all|only|nothing but|just)\s+(?P<s>\w+)\s+(?:music|songs?|tunes)\b"),
    re.compile(r"\b(?:a|an|one|some)\b(?P<s>[a-z0-9' ]*?)(?=\s+(?:songs?|tracks?|tunes?)\b)"),
    re.compile(r"\b(?:add|play|put on|throw in|mix in|slip in|give me)\b(?P<s>[a-z0-9' ]*?)"
               r"(?=\s+(?:(?:songs?|tracks?|tunes?|music)\s+)?(?:every|out of)\b)"),
)


def _plain(word: str) -> bool:
    return (word in _NOT_MUSIC or word in _ORDINALS or word in _NUMBERS
            or re.fullmatch(r"\d+(?:st|nd|rd|th)?", word) is not None)


def _names_other(text: str, slots: tuple[re.Pattern[str], ...]) -> bool:
    """Whether a steering slot of `text` names music that is no theme."""
    for rx in slots:
        for m in rx.finditer(text):
            slot = m.group("s")
            if _theme_named(slot):
                continue
            if any(not _plain(w) for w in re.findall(r"[a-z0-9']+", slot)):
                return True
    return False


# --- playback commands -----------------------------------------------------------
#
# The mix door does not control playback, and a playback command is never a
# mix directive (Owner, 11-17): "stop the music" and "pause the music" leave a
# running mix as it is, and get an honest answer. Only words that name the
# theme or the mix end one ("stop the Christmas music", "stop mixing", "back
# to normal"), or a follow-up that is no playback command ("cancel that",
# "that's enough").

TRANSPORT = "transport_not_supported"

_TRANSPORT_RE = re.compile(
    r"\b(?:stop|pause|unpause|resume|skip|mute|unmute)\b"
    r"|\bturn (?:(?:it|that|this|everything|the music|the radio|the volume|the sound)\s+)?"
    r"(?:up|down|off)\b"
    r"|\b(?:next|previous) (?:song|track)\b|\bgo back a (?:song|track)\b"
    r"|\bvolume\b|\b(?:louder|quieter|softer)\b"
    r"|\b(?:no more|enough|that's enough|cancel)\s+(?:(?:the|all the|any|of the)\s+)?"
    r"(?:music|songs?|tracks?|tunes?|radio|playback|audio|sound)\b")
#: Words naming the mix itself.
_MIX_RE = re.compile(r"\b(?:mix|mixes|mixing|back to normal|normal music|regular music)\b")


def _clean(text: Any) -> str:
    t = _LEAD_RE.sub("", " ".join(str(text or "").lower().split()))
    return t.replace("’", "'")


def _transport(t: str, theme: str | None) -> bool:
    """Whether cleaned `t` is a playback command, about neither a theme nor
    the mix."""
    if theme or _MIX_RE.search(t) or not _TRANSPORT_RE.search(t):
        return False
    if _names_other(t, _CANCEL_SLOTS):
        return False            # "stop playing Pearl Jam": other music (F2)
    return not any(rx.search(t) for rx in
                   (_EVERY_RE, _ONLY_RE, _MORE_RE, _LESS_RE, _FEW_RE))


def _number(tok: str) -> int | None:
    tok = tok.lower()
    if tok in _ORDINALS:
        return _ORDINALS[tok]
    if tok in _NUMBERS:
        return _NUMBERS[tok]
    m = re.match(r"(\d+)", tok)
    return int(m.group(1)) if m else None


def _theme_named(text: str) -> str | None:
    padded = _norm(text)
    for key, theme in THEMES.items():
        if any(_has(padded, w) for w in theme.words):
            return key
    return None


_REST_OF_RE = re.compile(r"\bfor the rest of the (day|afternoon|evening|night)\b", re.I)


def rest_of(text: str) -> str | None:
    """"day" / "afternoon" / "evening" / "night" when the sentence asks for
    the rest of one ("for the rest of the day"), else None. The end is a
    clock time (mix_program.rest_of_end), never a fixed length."""
    m = _REST_OF_RE.search(str(text or ""))
    return m.group(1).lower() if m else None


def _ttl(text: str) -> timedelta | None:
    m = _FOR_RE.search(text)
    if not m:
        return None
    if m.group(1) is None:
        return MAX_TTL
    n = {"a": 1, "an": 1, "one": 1}.get(m.group(1)) or _number(m.group(1)) or 1
    return min(MAX_TTL, timedelta(hours=n))


def read(text: str, active: Directive | None = None) -> Change:
    """The deterministic reader for the first slice's sentences. Never
    raises; anything it cannot read is Change(op=None, problem=...), which
    the caller answers with a question, never a guess."""
    t = _clean(text)
    theme = _theme_named(t)
    if _transport(t, theme):
        return Change(None, problem=TRANSPORT)
    if _CANCEL_RE.search(t):
        if active is None:
            return Change(None, problem="nothing_to_cancel")
        if (theme and theme != active.theme) or _names_other(t, _CANCEL_SLOTS):
            return Change(None, problem="other_theme_not_active")
        return Change(CANCEL)
    if _names_other(t, _CADENCE_SLOTS):
        # a cadence of music this station cannot name: never the active
        # theme's by default -- the same answer as with no mix running
        cadence = _EVERY_RE.search(t) or _FEW_RE.search(t)
        return Change(None, problem="theme_unknown" if cadence else "not_a_mix_request")
    if _ONLY_RE.search(t) and (theme or active):
        return Change(SET if active is None else CHANGE,
                      theme=theme or active.theme, every=1, ttl=_ttl(t))
    m = _EVERY_RE.search(t)
    if m:
        n = _number(m.group(1) or m.group(2))
        if n is None or not EVERY_MIN <= n <= EVERY_MAX:
            return Change(None, problem="cadence_out_of_range")
        if n == 1:
            return Change(None, problem="cadence_out_of_range")
        if theme is None and active is None:
            return Change(None, problem="theme_unknown")
        op = SET if active is None or (theme and theme != active.theme) else CHANGE
        return Change(op, theme=theme or active.theme, every=n, ttl=_ttl(t))
    if active is not None and _MORE_RE.search(t) and theme in (None, active.theme):
        return Change(CHANGE, theme=active.theme, every=max(2, active.every - 1)
                      if active.every > 1 else 1)
    if active is not None and _LESS_RE.search(t) and theme in (None, active.theme):
        if active.every >= EVERY_MAX:
            return Change(CANCEL)
        return Change(CHANGE, theme=active.theme, every=active.every + 1
                      if active.every > 1 else 2)
    if theme and _FEW_RE.search(t):
        # "throw in some Christmas songs": a cadence the listener did not
        # number. Every third is the stated default; the reply says so.
        return Change(SET if active is None else CHANGE, theme=theme,
                      every=3, ttl=_ttl(t))
    if theme is None and (re.search(r"\bevery\b", t) or _FEW_RE.search(t)):
        # a cadence was asked for, of something this station cannot name
        return Change(None, problem="theme_unknown")
    return Change(None, problem="not_a_mix_request")


def interpret(text: str, active: Directive | None = None, *,
              interpreter: Callable[[str, dict[str, Any] | None], Any] | None = None
              ) -> Change:
    """The seam. An installed interpreter (the LLM, run by whoever owns
    model inference) may read the sentence first; its answer must be a
    Change that passes `validate`, or the deterministic reader decides. A
    playback command is answered as one whoever would have read it."""
    t = _clean(text)
    if _transport(t, _theme_named(t)):
        return Change(None, problem=TRANSPORT)
    if interpreter is not None:
        try:
            got = interpreter(text, active.to_dict() if active else None)
            if isinstance(got, Change) and validate(got, active) is None:
                return got
        except Exception:  # noqa: BLE001 - the model boundary
            pass
    return read(text, active)


def validate(change: Change, active: Directive | None) -> str | None:
    """Why this Change cannot be applied, or None."""
    if change.op not in (SET, CHANGE, CANCEL):
        return change.problem or "not_a_mix_request"
    if change.op == CANCEL:
        return None if active is not None else "nothing_to_cancel"
    if change.theme not in THEMES:
        return "theme_unknown"
    if change.every is None or not EVERY_MIN <= change.every <= EVERY_MAX:
        return "cadence_out_of_range"
    if change.op == CHANGE and active is None:
        return "nothing_to_change"
    if change.ttl is not None and not timedelta(0) < change.ttl <= MAX_TTL:
        return "duration_out_of_range"
    return None


def apply(change: Change, active: Directive | None, *, queue_id: str,
          session_id: str | None, now: datetime, text: str = ""
          ) -> Directive | None:
    """The directive after `change`: a new one for SET, the same one with a
    new cadence (and a renewed lifetime) for CHANGE, None for CANCEL. A SET
    over an active directive of the same queue replaces it. `now` must be
    the station clock, aware."""
    problem = validate(change, active)
    if problem:
        raise ValueError(problem)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    if change.op == CANCEL:
        return None
    ttl = change.ttl or DEFAULT_TTL
    expires = (now + ttl).isoformat(timespec="seconds")
    if change.op == CHANGE and active is not None and change.theme == active.theme:
        return replace(active, every=change.every, expires_at=expires,
                       origin_text=text[:200] or active.origin_text)
    return Directive(theme=change.theme, every=change.every, queue_id=queue_id,
                     session_id=session_id,
                     created_at=now.isoformat(timespec="seconds"),
                     expires_at=expires, origin_text=text[:200])


# --- lifetime ----------------------------------------------------------------

def expired(d: Directive, now: datetime, *, session_id: str | None,
            last_music_at: datetime | None) -> str | None:
    """Why this directive is over, or None. `session_id` is the queue's
    CURRENT listening session; `last_music_at` when music last played on
    it (None: unknown, which never ends a directive on its own)."""
    if now >= datetime.fromisoformat(d.expires_at):
        return "expired"
    if d.session_id and session_id and session_id != d.session_id:
        return "session_ended"
    if last_music_at is not None and now - last_music_at >= SESSION_IDLE_END:
        return "session_idle"
    return None


# --- cadence -----------------------------------------------------------------

def is_theme(track: dict[str, Any] | None, d: Directive) -> bool:
    """Does this played or queued item count as one of the theme's songs?
    One the directive inserted always does; any other only at HIGH
    confidence (a natural Christmas song in the listener's own queue
    counts towards "every third")."""
    if not track:
        return False
    uri = track.get("uri")
    qid = track.get("queue_item_id")
    for ins in d.inserted:
        iq = ins.get("queue_item_id")
        if qid and iq:
            if iq == qid:
                return True
        elif uri and ins.get("uri") == uri:
            # an insert MA never confirmed is known by its uri alone
            return True
    return classify(track, THEMES[d.theme])[0] == HIGH


def due(d: Directive, played: list[dict[str, Any]],
        upcoming: dict[str, Any] | None) -> bool:
    """Should the NEXT music slot be the theme's?

    `played` is the queue's music since the directive was set, oldest
    first, ENDING WITH THE CURRENT SONG. `upcoming` is the music item the
    queue will play next as it stands. every=N means one theme song in
    every N: after N-1 others, the next slot is due. Already-due evidence
    -- the next item is a theme song -- means not due (never two in a row
    unless the listener asked for only the theme)."""
    if upcoming is not None and is_theme(upcoming, d):
        return False
    if d.only:
        return True
    others = 0
    for track in reversed(played):
        if is_theme(track, d):
            break
        others += 1
    return others >= d.every - 1


def heard_any(choices: list[dict[str, Any]], last_heard: dict[str, str] | None) -> bool:
    return bool(last_heard) and any(str(e.get("uri")) in last_heard for e in choices)


def rotation_tier(choices: list[dict[str, Any]], last_heard: dict[str, str]
                  ) -> list[tuple[dict[str, Any], int]]:
    """The songs a history-aware pick may draw from, with their weights,
    oldest first: everything never heard (weight highest), then the oldest
    heard until the tier holds max(ROTATION_TIER_MIN, n // ROTATION_TIER_DIV),
    plus any that last played at the same moment as the tier's newest (so
    URI order never decides who is in). A heard song's weight is one more
    than the number of tier songs heard after it. With n songs all heard, a
    song just played cannot return for n - tier picks (41 of 49)."""
    never = [e for e in choices if str(e.get("uri")) not in last_heard]
    heard = sorted((e for e in choices if str(e.get("uri")) in last_heard),
                   key=lambda e: (str(last_heard[str(e.get("uri"))]), str(e.get("uri"))))
    size = max(ROTATION_TIER_MIN, len(choices) // ROTATION_TIER_DIV)
    take = heard[:max(0, size - len(never))]
    if take:
        edge = str(last_heard[str(take[-1].get("uri"))])
        take += [e for e in heard[len(take):] if str(last_heard[str(e.get("uri"))]) == edge]
    at = [str(last_heard[str(e.get("uri"))]) for e in take]
    out = [(e, len(take) + 1) for e in never]
    out += [(e, sum(1 for b in at if b > a) + 1) for e, a in zip(take, at)]
    return out


def rotation_choice(choices: list[dict[str, Any]], rng: random.Random,
                    last_heard: dict[str, str] | None) -> dict[str, Any]:
    """One of `choices` (sorted, non-empty): the seeded choice as always
    when none of them has been heard; otherwise a weighted draw from the
    rotation tier, so randomness never reaches a song heard more recently
    than every song in the tier."""
    if not heard_any(choices, last_heard):
        return rng.choice(choices)
    tier = rotation_tier(choices, last_heard or {})
    return rng.choices([e for e, _w in tier], weights=[w for _e, w in tier], k=1)[0]


def relaxed_pick(entries: list[dict[str, Any]], recent_uris: Iterable[str],
                 avoid_artists: Iterable[str], rng: random.Random,
                 mine: Iterable[str] = ()) -> dict[str, Any] | None:
    """The pick for a pool the windows have used up: never one of the
    queue's last RELAX_MIN_GAP songs (`recent_uris` oldest first, ending
    with the current and the upcoming song) nor of the mix's own latest
    inserts (`mine`, oldest first: one MA never showed may still be in the
    queue), and among the rest the ones the queue played longest ago
    (rotation_tier over queue positions). None when that leaves nothing."""
    recent = [u for u in recent_uris if u]
    pos: dict[str, int] = {}
    for i, u in enumerate(recent):
        pos[u] = i
    cut = len(recent) - RELAX_MIN_GAP
    own = [u for u in mine if u][-min(RELAX_MIN_GAP, len(entries) // 2):] \
        if len(entries) >= 2 else []
    ok = [e for e in entries if pos.get(str(e.get("uri")), -1) < cut
          and e.get("uri") not in own]
    if not ok:
        return None
    avoid = {str(a or "").lower() for a in avoid_artists if a}
    preferred = [e for e in ok if str(e.get("artist") or "").lower() not in avoid]
    choices = sorted(preferred or ok, key=lambda e: str(e.get("uri")))
    order = {str(e.get("uri")): f"{pos[str(e.get('uri'))]:06d}" for e in choices
             if str(e.get("uri")) in pos}
    return rotation_choice(choices, rng, order)


def pick(entries: list[dict[str, Any]], d: Directive, *,
         recent_uris: Iterable[str] = (), avoid_artists: Iterable[str] = (),
         seed: int = 0, last_heard: dict[str, str] | None = None,
         relax: bool = False) -> dict[str, Any] | None:
    """One theme track: never one the directive put in within the repeat
    window, never one the queue played recently, preferring an artist other
    than the ones just heard. Deterministic for a seed. None when the pool
    has nothing left that is not a repeat. With `last_heard` (uri -> when
    it last started playing, any session, any queue), among what is left
    the songs heard least recently come first (rotation_choice). With
    `relax`, a pool the windows have used up repeats what this queue played
    longest ago instead of giving the slot up (relaxed_pick)."""
    if not entries:
        return None
    recent_uris = list(recent_uris)
    window = max(0, min(REPEAT_WINDOW, len(entries) - 1))
    mine = [i.get("uri") for i in d.inserted][-window:] if window else []
    banned = set(mine) | {u for u in recent_uris if u}
    fresh = [e for e in entries if e.get("uri") not in banned]
    if not fresh:
        return relaxed_pick(entries, recent_uris, avoid_artists, random.Random(seed),
                            mine=[i.get("uri") for i in d.inserted]) if relax else None
    avoid = {str(a or "").lower() for a in avoid_artists if a}
    preferred = [e for e in fresh if str(e.get("artist") or "").lower() not in avoid]
    choices = sorted(preferred or fresh, key=lambda e: str(e.get("uri")))
    return rotation_choice(choices, random.Random(seed), last_heard)


def record_insert(d: Directive, *, uri: str, queue_item_id: str | None,
                  now: datetime) -> Directive:
    """The directive with one more inserted theme track on its evidence."""
    entry = {"uri": uri, "queue_item_id": queue_item_id,
             "at": now.isoformat(timespec="seconds")}
    return replace(d, inserted=(d.inserted + (entry,))[-REPEAT_WINDOW:])


# --- what the listener hears back ---------------------------------------------

_SAY_EVERY = {2: "every other song", 3: "every third song",
              4: "every fourth song", 5: "every fifth song",
              6: "every sixth song", 7: "every seventh song",
              8: "every eighth song", 9: "every ninth song",
              10: "every tenth song"}
_SAY_THEME = {"christmas": "Christmas"}


def describe(d: Directive) -> str:
    """'a Christmas song every third song' / 'only Christmas music'."""
    name = _SAY_THEME.get(d.theme, d.theme)
    if d.only:
        return f"only {name} music"
    return f"a {name} song {_SAY_EVERY[d.every]}"


def reply(change: Change, before: Directive | None, after: Directive | None,
          *, pool_size: int | None = None) -> str:
    """The station's answer to the listener, in plain words. It states what
    WILL happen, from the next song the queue has not yet promised, and
    never claims more than the directive does."""
    if change.op == CANCEL:
        name = _SAY_THEME.get(before.theme, before.theme) if before else "that"
        return (f"Okay, no more {name} songs. Your music carries on as it "
                f"was; one already lined up may still play.")
    assert after is not None
    until = datetime.fromisoformat(after.expires_at)
    hour = until.hour % 12 or 12
    clock = f"{hour}:{until.minute:02d} {'AM' if until.hour < 12 else 'PM'}"
    if change.op == CHANGE and before is not None:
        return f"Okay, {describe(after)} from here on, until {clock}."
    base = f"You got it: {describe(after)}, mixed into what's playing, until {clock}."
    if change.problem is None and pool_size:
        base += f" I found {pool_size} to choose from."
    return base
