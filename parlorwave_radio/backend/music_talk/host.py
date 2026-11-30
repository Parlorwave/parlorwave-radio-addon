"""Hosting: one transition break from cached facts and claim-free frames.

A break is a sequence of segments, each either
  * a FACT: one cached MA sentence, exactly as shaped and verified at sync
    (only its first letter may be lowered after a connective), or
  * a FRAME: a template from the audited banks below, filled only with
    names from the context (artists, titles, albums when the album link is
    evidenced), the supplied clock and the supplied weather.
`check_break` re-derives every segment from those two sources, so nothing
else can reach the air: no mood, no evaluation, no listener memory, no
causal link between songs, no invented time or weather.

Shape of a break (`pacing.choose_shape`): short (handoff only), brief (one
fact), standard (two), feature (three or more, built as one thread around
the side with the most to say). Facts inside a thread keep their order in
the source description, which is already a written narrative, and a topic
change (album -> artist, or onto the song itself) is marked by a
connective that names only what the next fact is about."""

from __future__ import annotations

import math
import re
import time
import zlib
from dataclasses import dataclass, field
from typing import Any

from . import grounding as G
from .text import cap, fold, mentions, overlap, words

PROFILES = ("low", "normal", "high", "extended")

#: Word ceilings and shape mixes. At Piper's ~2.6 words/s: low <= ~15 s,
#: normal <= ~29 s, high <= ~54 s, extended <= ~77 s (rarely reached:
#: a feature break stops adding facts at its target).
PLANS: dict[str, dict[str, Any]] = {
    "low": {"ceiling": 40, "max_facts": 1, "per_side": 1, "fact_max_words": 24, "target": 34,
            "shapes": {"short": 0.55, "brief": 0.45}},
    "normal": {"ceiling": 75, "max_facts": 2, "per_side": 1, "fact_max_words": 32, "target": 60,
               "shapes": {"short": 0.20, "brief": 0.55, "standard": 0.25}},
    "high": {"ceiling": 140, "max_facts": 3, "per_side": 3, "fact_max_words": 40, "target": 120,
             "shapes": {"short": 0.12, "brief": 0.23, "standard": 0.40, "feature": 0.25}},
    "extended": {"ceiling": 200, "max_facts": 5, "per_side": 4, "fact_max_words": 40, "target": 170,
                 "shapes": {"short": 0.08, "brief": 0.17, "standard": 0.30, "feature": 0.45}},
}
SHAPE_FACTS = {"short": 0, "brief": 1, "standard": 2, "feature": 3}
SHAPES = tuple(SHAPE_FACTS)

ENDING, NEXT = "ending", "next"

# ---------------------------------------------------------------------------
# Frame banks (audited by tests: with the slots removed only service words
# remain). {ea}/{et} ending artist/title, {na}/{nt} next, {album}/{nalbum}
# the evidenced album, {t} the supplied clock, {w}/{W} the supplied weather.
# ---------------------------------------------------------------------------

OPENERS = [
    ("op.that_was", "That was {et} from {ea}."),
    ("op.artist_title", "{ea}, with {et}."),
    ("op.title_artist", "{et}, from {ea}."),
    ("op.you_heard", "You just heard {ea} with {et}."),
    ("op.there", "{ea} there, with {et}."),
    ("op.just_now", "{et} by {ea}, just now."),
    ("op.that_one", "That one was {et}, from {ea}."),
]
OPENERS_ALBUM = [
    ("opa.off", "That was {et} from {ea}, off {album}."),
    ("opa.from_album", "{ea}, {et}, from {album}."),
    ("opa.you_heard", "You just heard {ea} with {et}. That one's from {album}."),
    ("opa.there", "{ea} there, with {et} from {album}."),
    ("opa.track_from", "{et}, a track from {album}, by {ea}."),
]
#: after an ending fact has led the break
OPENERS_AFTER_FACT = [
    ("opf.that_was", "That was {et}, from {album}."),
    ("opf.and", "And from {album}, that was {et}."),
    ("opf.there", "{et}, from {album}, just now."),
]
OPENERS_AFTER_ARTIST_FACT = [
    ("opr.that_was", "That was {ea} with {et}."),
    ("opr.title", "And that was {et}."),
    ("opr.just_now", "{et}, just now, from {ea}."),
]
#: service first, then the back-announce
SERVICE_OPEN = [
    ("so.its", "It's {t}."),
    ("so.time", "{t} right now."),
]
CONTINUE = [("c.none", ""), ("c.and", "And"), ("c.also", "Also,"), ("c.plus", "Plus,")]
#: topic change inside a thread; only when the fact does not already open
#: on its own subject's name
TO_ARTIST = [
    ("ta.background", "Some background on {a}."),
    ("ta.bit", "A bit about {a}."),
    ("ta.about", "About {a}:"),
]
TO_ALBUM = [
    ("tb.as_for", "As for {album}:"),
    ("tb.about", "About {album}:"),
    ("tb.on", "On {album} itself:"),
]
TO_SONG = [
    ("ts.about", "About {t}:"),
    ("ts.on", "On {t} itself:"),
    ("ts.this_one", "And {t} itself?"),
]
NEXT_INTRO = [
    ("ni.coming_up", "Coming up, {na}."),
    ("ni.next", "Next, {na}."),
    ("ni.now", "Now, {na}."),
    ("ni.on_deck", "{na} is next."),
    ("ni.up_next", "Up next, {na}."),
]
NEXT_INTRO_ALBUM = [
    ("nia.from", "Coming up, {na}, from {nalbum}."),
    ("nia.track_from", "Next, {na}, with a track from {nalbum}."),
    ("nia.now", "Now, {na}, and a song from {nalbum}."),
    ("nia.on_deck", "{na} is next, from {nalbum}."),
]
NEXT_INTRO_SAME = [   # the next song is by the act that just played
    ("ns.more", "More from {na} now."),
    ("ns.staying", "Staying with {na}."),
    ("ns.again", "{na} again, next."),
]
HANDOFF = [
    ("ho.heres", "Here's {nt}."),
    ("ho.this_is", "This is {nt}."),
    ("ho.heres_artist", "Here's {na} with {nt}."),
    ("ho.title_now", "{nt}, right now."),
    ("ho.lets_hear", "Let's hear {nt}."),
    ("ho.here_it_is", "Here it is, {nt}."),
    ("ho.this_one", "This one is {nt}."),
    ("ho.here_is_artist", "Here is {nt}, from {na}."),
]
HANDOFF_FULL = [   # the next act has not been named yet
    ("hf.up_next", "Up next, {na} with {nt}."),
    ("hf.heres", "Here's {na} with {nt}."),
    ("hf.coming_up", "Coming up, {nt} from {na}."),
    ("hf.next", "Next up, {nt} by {na}."),
    ("hf.now", "Now, {na}, and {nt}."),
]
#: after a long next-side thread: name the act again with the song
HANDOFF_NAMED = [
    ("hn.heres", "Here's {na} with {nt}."),
    ("hn.this_is", "This is {na}, with {nt}."),
    ("hn.here_is", "Here is {nt}, from {na}."),
    ("hn.so", "So here's {nt}, by {na}."),
]
HANDOFF_SAME = [
    ("hs.heres", "Here's {nt}."),
    ("hs.more", "More {na} now, with {nt}."),
    ("hs.another", "Another from {na}: {nt}."),
]
CLOCK = [("ck.its", "It's {t}."), ("ck.right_now", "Right now it's {t}."), ("ck.on_the_clock", "{t} on the clock."),
         ("ck.time_now", "The time is {t}."), ("ck.its_now", "It's {t} right now."), ("ck.here", "{t} here.")]
WEATHER = [
    ("wx.outside", "Outside it's {w}."),
    ("wx.out_there", "{W} out there."),
    ("wx.currently", "Currently {w}."),
    ("wx.outside_now", "{W} outside right now."),
]
CLOCK_WEATHER = [
    ("cw.its", "It's {t}, and {w} outside."),
    ("cw.right_now", "Right now it's {t}, {w}."),
    ("cw.out_there", "{t} here, and {w} out there."),
    ("cw.time_is", "The time is {t}. Outside, {w}."),
    ("cw.wx_first", "{W} outside, and it's {t}."),
]
ALL_BANKS = {"OPENERS": OPENERS, "OPENERS_ALBUM": OPENERS_ALBUM, "OPENERS_AFTER_FACT": OPENERS_AFTER_FACT,
             "OPENERS_AFTER_ARTIST_FACT": OPENERS_AFTER_ARTIST_FACT, "SERVICE_OPEN": SERVICE_OPEN,
             "CONTINUE": CONTINUE, "TO_ARTIST": TO_ARTIST, "TO_ALBUM": TO_ALBUM, "TO_SONG": TO_SONG,
             "NEXT_INTRO": NEXT_INTRO, "NEXT_INTRO_ALBUM": NEXT_INTRO_ALBUM, "NEXT_INTRO_SAME": NEXT_INTRO_SAME,
             "HANDOFF": HANDOFF, "HANDOFF_FULL": HANDOFF_FULL, "HANDOFF_NAMED": HANDOFF_NAMED, "HANDOFF_SAME": HANDOFF_SAME, "CLOCK": CLOCK,
             "WEATHER": WEATHER, "CLOCK_WEATHER": CLOCK_WEATHER}
FRAMES = {fid: tmpl for bank in ALL_BANKS.values() for fid, tmpl in bank}
#: frames that state the library's album link
ALBUM_LINK_FRAMES = {fid for name in ("OPENERS_ALBUM", "OPENERS_AFTER_FACT", "NEXT_INTRO_ALBUM")
                     for fid, _t in ALL_BANKS[name]} | {fid for fid, _t in TO_ALBUM}

_LOWERABLE = re.compile(r"^(The|A|An|Despite|After|In|On|During|Following|Since|When|While|Before|As|With|"
                        r"Although|Its|Their|Compared|Due|Unlike|For|By|At|From|Over|Under|According|Along|"
                        r"Between|Throughout|Recorded|Released|Produced|Written)\b")


# ---------------------------------------------------------------------------
# Facts as the composer sees them
# ---------------------------------------------------------------------------

@dataclass
class Fact:
    side: str
    scope: str                # 'track' | 'album' | 'artist'
    text: str                 # spoken form, exactly as cached
    category: str
    score: float
    rest_key: str
    subject: str
    source: dict[str, Any]

    @property
    def n_words(self) -> int:
        return len(words(self.text))


def _to_fact(side: str, d: dict[str, Any], track: dict[str, Any]) -> Fact:
    title = track.get("title") or ""
    # The cache stores a category and score from its sync; they are derived
    # again here from the spoken sentence by the same classifier, so a
    # corrected rule reaches the existing cache without a resync (an
    # extractor version bump would make the cache unusable until one).
    category, base = G.classify(d["spoken"], d.get("subject"), d.get("artist"))
    score = float(base)
    if len(fold(title)) >= 4 and (mentions(d["source_sentence"], title) or fold(title) in d.get("mentions", [])):
        score += 4.0               # the sentence is about the song that is playing
    if G.narrative(d.get("source_sentence") or d["spoken"], d.get("subject"), d.get("artist")):
        score += 2.0
    if "stated_reason" in d.get("flags", []):
        score -= 1.0
    score += {"track": 3.0, "album": 1.0}.get(d["scope"], 0.0)
    score -= 0.15 * max(0, d["n_words"] - 24)
    if side == NEXT:
        score += 0.25              # what the listener is about to hear, on a tie
    return Fact(side, d["scope"], d["spoken"], category, round(score, 2), d["rest_key"], d["subject"], {
        "kind": f"music_assistant_{d['scope']}_description", "item": d.get("uri"), "item_key": d["item_key"],
        "subject": d["subject"], "artist": d["artist"], "sentence_index": d["sentence_index"],
        "description_sha256": d["description_sha256"], "sentence_sha256": d["sentence_sha256"],
        "source_sentence": d["source_sentence"], "ops": d["ops"], "removed": d["removed"],
        "subs": [tuple(p) for p in d["subs"]], "album_tier": d.get("album_tier"), "fact_id": d["fact_id"],
        "fact_key": d["fact_key"]})


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------

def _names(ctx: dict[str, Any]) -> tuple[str, ...]:
    e, n = ctx["ending"], ctx["next"]
    return tuple(x for x in (e.get("artist"), e.get("album"), e.get("title"), n.get("artist"), n.get("album"),
                             n.get("title")) if x)


#: The kinds of fact a listener hears as a number read off a sleeve: charts
#: and sales, awards, and "X is an American band" / "their second album".
#: True, and sometimes worth saying, but they lose to anything else the act
#: has (Owner 2026-11-09: one grounded story beats release-date enthusiasm).
STAT_KINDS = frozenset({"chart", "award", "identity"})
#: 5 puts every routine line below any plain fact the act has (chart 6 -> 1,
#: award 5 -> 0, identity <= 3 -> below 0; a plain fact scores 2), while a
#: routine line that tells something (the narrative markers, +2) still beats
#: a plain one. On a replay the routine share fell by about a third,
#: same-day repeats halved, Talk volume unchanged (artifacts/dj-talk-variety-20261109).
STAT_PENALTY = 5.0
#: A kind heard in the last few aired facts (about three breaks) steps back.
KIND_WINDOW = 4
KIND_REPEAT_PENALTY = 2.0
#: The same KIND about the same ACT within RECENT_HOURS steps back too: a
#: second chart line about one band on one day is the same note again, even
#: when the sentence differs.
ACT_KIND_PENALTY = 2.0
#: A fact past its hard rest steps back RECENT_PENALTY for EACH time it was
#: heard within RECENT_HOURS: rotation without making anything ineligible,
#: so the station talks as much as before (a longer HARD rest empties small
#: acts). Once heard, a strong fact still beats a filler line; heard twice
#: today, it waits for anything comparable.
RECENT_HOURS = 24.0
RECENT_PENALTY = 3.0
#: DURABLE MEMORY (Fact Memory V1, 2026-11-17; Lab Expand Knowledge V1).
#: With a ledger that keeps CONFIRMED airings (`durable`: ParlorWave's
#: EngineLedger over talk_memory), the 24 h count above is replaced by:
#:
#:   * every airing inside HISTORY_DAYS steps the fact back HEARD_PENALTY x
#:     exp(-age / HEARD_TAU_DAYS): about 4.3 a day later, 2.2 after three
#:     days, 0.6 after a week. Yesterday's fact is still yesterday's today
#:     (the 24 h ledger forgot it), and the act's other facts come first.
#:     A routine line (chart, award, identity without a story) steps back
#:     ROUTINE_HEARD_FACTOR times as far: "an American band formed in 1986"
#:     is worth hearing once, not again on Thursday;
#:   * LIFETIME_PENALTY x log2(1 + every confirmed airing kept): a fact told
#:     twenty times waits behind one told once, after the recent penalty has
#:     faded;
#:   * a HEARD fact whose rank falls below SPENT_FLOOR sits the break out --
#:     the act's other material, or the ordinary break, rather than the same
#:     biography again. Its penalty fades, so it comes back by itself: a soft
#:     rest, never a ban. An unheard fact is never spent.
#:
#: Tuned on a replay of about two weeks of Talk moments, three passes
#: so the last starts with three weeks of history; judged with one fixed
#: classifier. At that steady state, against the 24 h ledger: repeats inside
#: 24 h 228 -> 46, 24-72 h 422 -> 256, the most-told fact 17 -> 8 airings,
#: distinct facts 305 -> 393; routine share 29.8 -> 30.7 %, story-grade
#: 25.5 -> 23.8 %; breaks carrying a Talk fact 871 -> 796 (the others air the
#: ordinary break). The 30-day flat penalty alone raised routine to 46 %.
HISTORY_DAYS = 30.0
HEARD_PENALTY = 6.0
HEARD_TAU_DAYS = 3.0
ROUTINE_HEARD_FACTOR = 2.0
LIFETIME_PENALTY = 0.5
SPENT_FLOOR = -6.0
#: a history stamp up to this far AHEAD of now (clocks disagreeing) counts as
#: just heard; further ahead it is ignored
CLOCK_SKEW_S = 86400.0
#: An opening that points at a sentence the listener never heard. "There"
#: opening a sentence is a place named earlier ("There they met ..."); the
#: existential "There is/are/was ..." points at nothing (Lab T2).
_UNHEARD_REFERENT = re.compile(r"^(Similarly|Likewise|Consequently|As a result|In turn|In contrast|By contrast|"
                               r"Despite this|Because of this|Thus|Therefore|Hence|Accordingly|Conversely|"
                               r"There(?!'s\b)(?!\s+(?:is|are|was|were|has|have|had|remains?|remained|seems?|seemed|"
                               r"exists?|existed|'s)\b))\b", re.I)
#: ... or inside the sentence: a "however" that turns against nothing the
#: sentence itself says, "this group", "this label", "the subsequent decades",
#: "the solo band" (whose? unless the sentence names it: "the solo project of").
_UNHEARD_INSIDE = re.compile(r"\bthis (group|band|album|record|line-?up|label|tour|song|single)\b|"
                             r"\bthe solo (band|group|project)\b(?! of\b)|"
                             r"\bthe subsequent (years?|months?|decades?)\b", re.I)
#: In a fact ABOUT an album, "this album" is the fact's own subject, not a
#: dangling pointer (Lab T2: an album fact that calls its subject "this album").
_OWN_SUBJECT = {"album": re.compile(r"\bthis (album|record)\b", re.I),
                "track": re.compile(r"\bthis (song|single|track)\b", re.I)}
_HOWEVER = re.compile(r"\bhowever\b(?! (many|much|long|far|often))", re.I)
_CONCESSIVE = re.compile(r"\b(despite|although|though|while|whereas|but|rather than|instead of)\b", re.I)


def _points_at_unheard(text: str, scope: str | None = None) -> bool:
    own = _OWN_SUBJECT.get(scope or "")
    inside = own.sub("", text) if own is not None else text
    return bool(_UNHEARD_REFERENT.match(text) or _UNHEARD_INSIDE.search(inside)
                or (_HOWEVER.search(text) and not _CONCESSIVE.search(text)))


#: A plan or announcement of something still to come (Lab T1). Aired years
#: later it is untrue ("Cold Orchard plan to release a new record in 2015").
#: Narrative past-of-future ("what would eventually become") is history, not
#: a plan, and "planned to" is left alone: it is usually told as history.
_FUTURE_CUE = re.compile(r"\b(plans?|planning) to\b|\b(is|are|am) (currently )?in the process of\b|"
                         r"\b(announced|said|stated|confirmed|revealed)\b[^.]{0,40}\bin the process of\b|\b(is|are|am) (set|scheduled|due) to\b|"
                         r"\bupcoming\b|\bforthcoming\b|\bwill (be )?(release|tour|record|appear|perform|"
                         r"play|return|reunite|headline|launch|publish|issue|drop)\w*\b|"
                         r"\bannounced (?:that )?(?:\w+ ){0,3}(?:would|will|were going to|was going to|plans?)\b",
                         re.I)
_YEAR = re.compile(r"\b(1[89]\d\d|20\d\d)\b")


def _stale_future(text: str, now: float) -> bool:
    """A plan/announcement whose every year is before this one, or that
    names no year at all: not offered (it cannot be true as said today)."""
    if not _FUTURE_CUE.search(text):
        return False
    years = [int(y) for y in _YEAR.findall(text)]
    try:
        this_year = time.localtime(now).tm_year
    except (OverflowError, OSError, ValueError, TypeError):
        return False
    return not years or max(years) < this_year


def _recent_kinds(ledger) -> list[str]:
    fn = getattr(ledger, "recent_categories", None)
    try:
        kinds = fn(KIND_WINDOW) if callable(fn) else []
        return [k for k in kinds if isinstance(k, str)] if isinstance(kinds, (list, tuple)) else []
    except Exception:  # noqa: BLE001 - no history is no penalty
        return []


def _aired_at(ledger, rest_key: str) -> float | None:
    fn = getattr(ledger, "aired_at", None)
    try:
        at = fn(rest_key) if callable(fn) else None
    except Exception:  # noqa: BLE001
        return None
    return float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else None


def _airings(ledger, rest_key: str) -> list[float]:
    """When this fact aired within the ledger's memory (a ledger that only
    knows the last airing answers that one)."""
    fn = getattr(ledger, "airings", None)
    try:
        ats = fn(rest_key) if callable(fn) else None
    except Exception:  # noqa: BLE001
        ats = None
    if isinstance(ats, (list, tuple)):
        return [float(a) for a in ats if isinstance(a, (int, float)) and not isinstance(a, bool)]
    at = _aired_at(ledger, rest_key)
    return [at] if at is not None else []


def _durable(ledger) -> bool:
    """Does this ledger hold confirmed history it could read (Fact Memory
    V1)? One that does not -- TalkLedger, or ParlorWave's when the memory
    is unreadable -- is ranked exactly as before (24 h)."""
    return getattr(ledger, "durable", False) is True and callable(getattr(ledger, "lifetime", None))


def _lifetime(ledger, f: Fact) -> int:
    n = 0
    for key in _keys(f):
        try:
            v = ledger.lifetime(key)
        except Exception:  # noqa: BLE001 - no history is no penalty
            v = 0
        n = max(n, int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0)
    return n


def _keys(f: Fact) -> tuple[str, ...]:
    """The identities a fact's history is kept under: its rest key (shared
    by the same sentence in another of the act's descriptions) and its own
    sentence key, so an unchanged sentence keeps its history when the copy
    it rested with changes in Music Assistant."""
    own = str(f.source.get("fact_key") or "")
    return (f.rest_key, own) if own and own != f.rest_key else (f.rest_key,)


def heard(ledger, f: Fact, now: float) -> tuple[int, float]:
    """(airings, age-weighted airings) of `f` inside HISTORY_DAYS. A stamp up
    to CLOCK_SKEW_S ahead of `now` counts as just heard; further ahead, or
    unreadable, it is ignored (never a block, never an error)."""
    ats: set[float] = set()
    for key in _keys(f):
        ats.update(_airings(ledger, key))
    horizon = HISTORY_DAYS * 86400.0
    n, w = 0, 0.0
    for at in ats:
        age = now - at
        if -CLOCK_SKEW_S < age < horizon:
            n += 1
            w += math.exp(-max(0.0, age) / (HEARD_TAU_DAYS * 86400.0))
    return n, w


def routine(f: Fact) -> bool:
    """A chart, award or identity line that tells no story (STAT_KINDS
    without the narrative markers)."""
    return f.category in STAT_KINDS and not G.narrative(f.source.get("source_sentence") or f.text,
                                                      f.subject, f.source.get("artist"))


def _act_kinds(ledger, now: float) -> set[tuple[str, str]]:
    """(act, kind) pairs heard within RECENT_HOURS."""
    fn = getattr(ledger, "recent_act_kinds", None)
    try:
        rows = fn() if callable(fn) else []
    except Exception:  # noqa: BLE001
        return set()
    out = set()
    for r in rows if isinstance(rows, (list, tuple)) else []:
        try:
            artist, kind, at = r
        except (TypeError, ValueError):
            continue
        if isinstance(artist, str) and isinstance(kind, str) and isinstance(at, (int, float)) \
                and 0 <= now - float(at) < RECENT_HOURS * 3600:
            out.add((fold(artist), kind))
    return out


def _vary(pools: dict[str, list[Fact]], ledger, now: float, log: list[dict[str, Any]]) -> None:
    """Re-rank each side for variety. Verified facts only change ORDER --
    nothing is added or rewritten -- except that with a durable ledger a
    HEARD fact ranked below SPENT_FLOOR sits this break out (a soft rest
    that fades on its own; an unheard fact is never held back)."""
    kinds = set(_recent_kinds(ledger))
    act_kinds = _act_kinds(ledger, now)
    durable = _durable(ledger)
    for side, pool in pools.items():
        other_kind = any(f.category not in STAT_KINDS for f in pool)
        spent: list[Fact] = []
        for f in pool:
            adj, why = 0.0, []
            if other_kind and f.category in STAT_KINDS:
                adj -= STAT_PENALTY
                why.append("stat")
            if f.category in kinds:
                adj -= KIND_REPEAT_PENALTY
                why.append("kind_recent")
            if (fold(f.source.get("artist")), f.category) in act_kinds:
                adj -= ACT_KIND_PENALTY
                why.append("act_kind_today")
            if durable:
                n, w = heard(ledger, f, now)
                if n:
                    adj -= HEARD_PENALTY * w * (ROUTINE_HEARD_FACTOR if routine(f) else 1.0)
                    why.append(f"heard_x{n}")
                total = max(_lifetime(ledger, f), n)
                if total:
                    adj -= LIFETIME_PENALTY * math.log2(1 + total)
                    why.append(f"told_x{total}")
                if n and f.score + adj < SPENT_FLOOR:
                    spent.append(f)
                    log.append({"skip": "spent", "fact": f.rest_key, "heard": n,
                                "score": round(f.score + adj, 2)})
                    continue
            else:
                today = sum(1 for at in _airings(ledger, f.rest_key) if 0 <= now - at < RECENT_HOURS * 3600)
                if today:
                    adj -= RECENT_PENALTY * today
                    why.append(f"heard_today_x{today}")
            if adj:
                f.score = round(f.score + adj, 2)
                log.append({"vary": why, "fact": f.rest_key, "score": f.score})
        if spent:
            out = {id(f) for f in spent}
            pool[:] = [f for f in pool if id(f) not in out]
        pool.sort(key=lambda f: (-f.score, _aired_at(ledger, f.rest_key) or 0.0, f.source["sentence_index"]))


def fresh_pool(ctx: dict[str, Any], sides: dict[str, dict[str, Any]], profile: str, ledger, now: float
               ) -> tuple[dict[str, list[Fact]], list[dict[str, Any]]]:
    """Eligible, unrested facts per side, best first, plus a skip log."""
    plan = PLANS[profile]
    log: list[dict[str, Any]] = []
    names = _names(ctx)
    same_artist = fold(ctx["ending"].get("artist")) == fold(ctx["next"].get("artist"))
    pools: dict[str, list[Fact]] = {ENDING: [], NEXT: []}
    seen: set[str] = set()
    for side in (NEXT, ENDING):
        if profile == "low" and side == ENDING:
            continue                  # a quiet station talks up the next song only
        for d in (sides.get(side) or {}).get("facts") or []:
            f = _to_fact(side, d, ctx[side])
            if f.rest_key in seen:
                continue              # the same fact offered by both sides (same act back to back)
            if same_artist and side == ENDING and f.scope == "artist":
                continue              # talk about the act once, on the side about to play
            if f.n_words > plan["fact_max_words"]:
                log.append({"skip": "long_for_plan", "fact": f.rest_key})
                continue
            if _points_at_unheard(f.text, f.scope):
                log.append({"skip": "opens_on_unheard_referent", "fact": f.rest_key})
                continue
            if _stale_future(f.text, now):
                log.append({"skip": "stale_future_plan", "fact": f.rest_key})
                continue
            if ledger is not None and ledger.resting(f.rest_key, now):
                log.append({"skip": "resting", "fact": f.rest_key})
                continue
            if ledger is not None and ledger.similar_recent(f.text, now, names):
                log.append({"skip": "said_recently_in_other_words", "fact": f.rest_key})
                continue
            seen.add(f.rest_key)
            pools[side].append(f)
        pools[side].sort(key=lambda f: (-f.score, f.source["sentence_index"]))
    _vary(pools, ledger, now, log)
    return pools, log


def _pick_side(pool: list[Fact], n: int, chosen: list[Fact], names: tuple[str, ...]) -> list[Fact]:
    out: list[Fact] = []
    for f in pool:
        if len(out) >= n:
            break
        if any(overlap(f.text, c.text, names) >= 0.5 for c in chosen + out):
            continue
        if f.category == "identity" and any(c.category == "identity" for c in chosen + out):
            continue
        out.append(f)
    return out


def select(pools: dict[str, list[Fact]], shape: str, profile: str, key: str, names: tuple[str, ...]
           ) -> tuple[list[Fact], dict[str, Any]]:
    """Facts for the chosen shape. Feature breaks build around one focus
    side (the one with the most to say), plus at most one fact from the
    other; standard breaks give each side one when both have material."""
    plan = PLANS[profile]
    want = SHAPE_FACTS[shape] if shape != "feature" else plan["max_facts"]
    want = min(want, plan["max_facts"])
    info: dict[str, Any] = {"shape": shape, "wanted": want}
    if want == 0:
        return [], info
    e, n = pools[ENDING], pools[NEXT]
    chosen: list[Fact] = []
    if shape == "feature":
        weight = {s: sum(f.n_words for f in pools[s][:plan["per_side"]]) for s in (ENDING, NEXT)}
        focus = NEXT if weight[NEXT] >= weight[ENDING] else ENDING
        flip = ENDING if focus == NEXT else NEXT
        if len(pools[flip]) >= 3 and zlib.crc32(f"{key}|focus".encode()) % 3 == 0:
            focus = flip                                  # now and then lead with the other side
        other = ENDING if focus == NEXT else NEXT
        # the focus side carries the thread; the other side adds at most one
        chosen += _pick_side(pools[focus], min(plan["per_side"], want), chosen, names)
        if len(chosen) < want:
            chosen += _pick_side(pools[other], 1, chosen, names)
        info["focus"] = focus
    elif shape == "standard" and e and n:
        chosen += _pick_side(n, 1, chosen, names)
        chosen += _pick_side(e, 1, chosen, names)
    else:
        merged = sorted(e + n, key=lambda f: (-f.score, f.side != NEXT))
        by_side_cap = plan["per_side"]
        for f in merged:
            if len(chosen) >= want:
                break
            if sum(1 for c in chosen if c.side == f.side) >= by_side_cap:
                continue
            chosen += _pick_side([f], 1, chosen, names)
    info["chosen"] = len(chosen)
    return chosen, info


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

@dataclass
class Break:
    text: str
    segments: list[dict[str, Any]]
    facts: list[Fact]
    profile: str
    shape: str
    decisions: dict[str, Any] = field(default_factory=dict)

    @property
    def n_words(self) -> int:
        return len(words(self.text))

    def frames(self) -> list[str]:
        return [s["frame"] for s in self.segments if s.get("frame")]

    def attribution(self) -> list[dict[str, Any]]:
        return [{"spoken": f.text, "side": f.side, "scope": f.scope, **{k: f.source[k] for k in (
            "item", "subject", "sentence_index", "description_sha256", "sentence_sha256", "source_sentence",
            "ops", "album_tier")}} for f in self.facts]


def _pick(bank: list[tuple[str, str]], key: str, avoid: set[str]) -> tuple[str, str]:
    fresh = [b for b in bank if b[0] not in avoid] or bank
    return fresh[zlib.crc32(key.encode()) % len(fresh)]


def spoken_weather(w: dict[str, Any] | None) -> str | None:
    """Only values that were supplied. No adjective the data did not give.
    A station that already words its weather passes {"spoken": "..."}."""
    if w and str(w.get("spoken") or "").strip():
        return str(w["spoken"]).strip()
    if not w or w.get("temperature") is None:
        return None
    t = f"{round(float(w['temperature']))} degrees"
    cond = (w.get("condition") or "").replace("partlycloudy", "partly cloudy").replace("-", " ").strip()
    return f"{t} and {cond}" if cond else t


def album_name(album: str, artist: str, title: str = "") -> str:
    """A self-titled record or a title track must be heard as a record."""
    if fold(album) == fold(artist):
        return "the self-titled album"
    return f"the album {album}" if fold(album) == fold(title) else album


def _opens_on(text: str, *names: str | None) -> bool:
    t = fold(text)
    return any(n and len(fold(n)) >= 2 and (t == fold(n) or t.startswith(fold(n) + " ")) for n in names)


def _album_linked(side_info: dict[str, Any] | None, policy: str) -> bool:
    tier = (side_info or {}).get("album_tier")
    return tier == "confirmed" or (tier == "tagged" and policy == "trust_tags")


def render(ctx: dict[str, Any], chosen: list[Fact], sides: dict[str, dict[str, Any]], *, key: str,
           avoid: set[str], policy: str) -> tuple[str, list[dict[str, Any]]]:
    e, n = ctx["ending"], ctx["next"]
    t = (ctx.get("clock") or {}).get("spoken")
    w = spoken_weather(ctx.get("weather"))
    same_artist = fold(e.get("artist")) == fold(n.get("artist"))
    e_link, n_link = _album_linked(sides.get(ENDING), policy), _album_linked(sides.get(NEXT), policy)
    slots = {"ea": e["artist"], "et": e["title"], "na": n["artist"], "nt": n["title"], "t": t or "", "w": w or "",
             "W": cap(w or ""),
             "album": album_name(e.get("album") or "", e["artist"], e["title"]) if e_link else "",
             "nalbum": album_name(n.get("album") or "", n["artist"], n["title"]) if n_link else ""}
    segs: list[dict[str, Any]] = []
    used: set[str] = set()

    def frame(bank: list[tuple[str, str]], kind: str, k: str, side: str | None = None,
              extra: dict[str, str] | None = None) -> None:
        fid, tmpl = _pick(bank, f"{key}|{k}", avoid | used)
        used.add(fid)
        s = dict(slots, **(extra or {}))
        segs.append({"kind": kind, "frame": fid, "side": side, "slots": extra or {},
                     "text": cap(tmpl.format(**s))})

    def fact_seg(f: Fact, lead: str = "") -> None:
        text = f.text
        if lead and _opens_on(text, *_names(ctx)):
            pass                                  # "Saltwater Hymns ..." is a name: keep its capital
        elif lead and _LOWERABLE.match(text):
            text = text[0].lower() + text[1:]
        elif lead:
            lead = ""                             # cannot tell a name from a word: no connective
        segs.append({"kind": "fact", "side": f.side, "lead": lead, "text": f"{lead} {text}".strip(), "fact": f})

    def thread(facts: list[Fact], side: str, title: str, artist: str, album: str | None, linked: bool,
               opened_on_scope: str | None) -> None:
        """One side's facts in a connected order: the song, then the record,
        then the act; each in its source order."""
        rank = {"track": 0, "album": 1, "artist": 2}
        facts = sorted(facts, key=lambda f: (rank[f.scope], f.source["item_key"], f.source["sentence_index"]))
        prev_scope = opened_on_scope
        for i, f in enumerate(facts):
            topic_change = prev_scope is not None and f.scope != prev_scope
            mentions_song = len(fold(title)) >= 4 and mentions(f.text, title)
            if f.scope != "track" and mentions_song and not _opens_on(f.text, title) and \
                    zlib.crc32(f"{key}|song{i}".encode()) % 2 == 0:
                frame(TO_SONG, "connective", f"{side}|ts{i}", side, {"t": title})
                fact_seg(f)
            elif topic_change and f.scope == "artist" and not _opens_on(f.text, artist, f.subject):
                frame(TO_ARTIST, "connective", f"{side}|ta{i}", side, {"a": artist})
                fact_seg(f)
            elif topic_change and f.scope == "album" and linked and not _opens_on(f.text, album, f.subject):
                frame(TO_ALBUM, "connective", f"{side}|tb{i}", side,
                      {"album": album_name(album or "", artist, title)})
                fact_seg(f)
            elif prev_scope is not None and segs and segs[-1]["kind"] == "fact":
                # a continuation word only directly after another fact
                fid, lead = _pick(CONTINUE, f"{key}|{side}|c{i}", used)
                if fid != "c.none":
                    used.add(fid)
                fact_seg(f, lead)
            else:
                fact_seg(f)
            prev_scope = f.scope

    e_facts = [f for f in chosen if f.side == ENDING]
    n_facts = [f for f in chosen if f.side == NEXT]
    e_album_fact = any(f.scope == "album" for f in e_facts)

    # 1. the opening: back-announce first, an ending fact first, or the clock first
    opening = zlib.crc32(f"{key}|open".encode()) % 6
    service_done = False
    if e_facts and opening in (0, 1, 2):
        lead = sorted(e_facts, key=lambda f: ({"track": 0, "album": 1, "artist": 2}[f.scope],
                                              f.source["sentence_index"]))[0]
        fact_seg(lead)
        if lead.scope == "album" and e_link:
            frame(OPENERS_AFTER_FACT, "back_announce", "opf", ENDING)
        else:
            frame(OPENERS_AFTER_ARTIST_FACT, "back_announce", "opr", ENDING)
        thread([f for f in e_facts if f is not lead], ENDING, e["title"], e["artist"], e.get("album"), e_link,
               lead.scope)
    else:
        if t and not w and opening == 3:
            frame(SERVICE_OPEN, "service", "so")
            service_done = True
        frame(OPENERS_ALBUM if (e_link and (e_album_fact or opening == 4)) else OPENERS, "back_announce", "op",
              ENDING)
        thread(e_facts, ENDING, e["title"], e["artist"], e.get("album"), e_link,
               "album" if e_link and e_album_fact else None)

    # 2. service, only with supplied values
    if not service_done:
        if t and w:
            frame(CLOCK_WEATHER, "service", "cw")
        elif t:
            frame(CLOCK, "service", "ck")
        elif w:
            frame(WEATHER, "service", "wx")

    # 3. the next side and the handoff
    if n_facts:
        if same_artist:
            frame(NEXT_INTRO_SAME, "next_intro", "ns", NEXT)
        elif n_link and any(f.scope == "album" for f in n_facts):
            frame(NEXT_INTRO_ALBUM, "next_intro", "nia", NEXT)
        else:
            frame(NEXT_INTRO, "next_intro", "ni", NEXT)
        opened = "album" if (n_link and not same_artist and any(f.scope == "album" for f in n_facts)) else None
        thread(n_facts, NEXT, n["title"], n["artist"], n.get("album"), n_link, opened)
        frame(HANDOFF_SAME if same_artist else (HANDOFF if len(n_facts) < 2 else HANDOFF_NAMED),
              "handoff", "ho", NEXT)
    else:
        frame(HANDOFF_SAME if same_artist else HANDOFF_FULL, "handoff", "hf", NEXT)

    text = re.sub(r"\s+", " ", " ".join(s["text"] for s in segs if s["text"])).strip()
    text = re.sub(r"([?!])[.,]", r"\1", text)
    text = re.sub(r"(?<!\.)\.\.(?!\.)", ".", text)
    return text, segs


def compose(ctx: dict[str, Any], sides: dict[str, dict[str, Any]], profile: str, shape: str, ledger=None,
            now: float = 0.0, policy: str = "require_evidence", ceiling: int | None = None) -> Break:
    """One transition break. `sides` = {ending|next: KnowledgeCache.side()}."""
    if profile not in PLANS:
        raise ValueError(f"profile must be one of {PROFILES}")
    plan = PLANS[profile]
    ceiling = min(ceiling or plan["ceiling"], plan["ceiling"])
    key = str(ctx.get("break_id") or "")
    names = _names(ctx)
    pools, pool_log = fresh_pool(ctx, sides, profile, ledger, now)
    chosen, sel = select(pools, shape, profile, key, names)
    # a feature stops adding facts at the plan's target (it never pads)
    while len(chosen) > SHAPE_FACTS[shape] and 26 + sum(f.n_words + 2 for f in chosen) > plan["target"]:
        weakest = min(chosen, key=lambda f: f.score)
        chosen = [c for c in chosen if c is not weakest]
        sel.setdefault("dropped_over_target", []).append(weakest.rest_key)
    avoid = set(ledger.recent_frames() if ledger is not None else [])
    decisions: dict[str, Any] = {"pool": {s: len(p) for s, p in pools.items()}, "pool_log": pool_log[:40],
                                 "selection": sel, "album": {s: {k: (sides.get(s) or {}).get(k) for k in
                                                                 ("album_tier", "album_why")} for s in pools}}
    # the real text decides the ceiling: over it, the weakest fact goes and
    # the break is composed again (never cut mid-sentence)
    while True:
        text, segs = render(ctx, chosen, sides, key=key, avoid=avoid, policy=policy)
        if len(words(text)) <= ceiling or not chosen:
            break
        weakest = min(chosen, key=lambda f: f.score)
        chosen = [c for c in chosen if c is not weakest]
        decisions.setdefault("dropped_over_ceiling", []).append(weakest.rest_key)
    real_shape = shape if len(chosen) >= SHAPE_FACTS[shape] else \
        ("short", "brief", "standard", "feature")[min(len(chosen), 3)]
    decisions["ceiling"] = ceiling
    return Break(text, segs, chosen, profile, real_shape, decisions)


# ---------------------------------------------------------------------------
# Whole-break checks: any failure -> the caller airs its fallback
# ---------------------------------------------------------------------------

_TIME_RE = re.compile(r"\b\d{1,2}:\d{2}\b|\b(a\.m\.|p\.m\.|AM|PM|o'clock)\b")
_WX_RE = re.compile(r"\b(degrees|sunny|cloudy|rain\w*|snow\w*|clear|fog\w*|windy|storm\w*)\b", re.I)


def check_break(b: Break, ctx: dict[str, Any], sides: dict[str, dict[str, Any]] | None = None,
                policy: str = "require_evidence", ceiling: int | None = None) -> list[str]:
    """Every reason this break may not air. Re-derives each segment from
    its frame template + context slots, or from its verified fact."""
    problems: list[str] = []
    sides = sides or {}
    e, n = ctx["ending"], ctx["next"]
    t = (ctx.get("clock") or {}).get("spoken")
    w = spoken_weather(ctx.get("weather"))
    low = f" {fold(b.text)} "
    if f" {fold(e['title'])} " not in low:
        problems.append("ending_title_unsaid")
    if f" {fold(n['title'])} " not in low:
        problems.append("next_title_unsaid")
    if t and f" {fold(t)} " not in low:
        problems.append("clock_unsaid")
    if w and f" {fold(w)} " not in low:
        problems.append("weather_unsaid")
    links = {ENDING: _album_linked(sides.get(ENDING), policy), NEXT: _album_linked(sides.get(NEXT), policy)}
    allowed_values = {"ea": e["artist"], "et": e["title"], "na": n["artist"], "nt": n["title"], "t": t or "",
                      "w": w or "", "W": cap(w or ""),
                      "album": album_name(e.get("album") or "", e["artist"], e["title"]) if links[ENDING] else "",
                      "nalbum": album_name(n.get("album") or "", n["artist"], n["title"]) if links[NEXT] else ""}
    region = ENDING
    rebuilt: list[str] = []
    for i, seg in enumerate(b.segments):
        if seg["kind"] == "fact":
            f: Fact = seg["fact"]
            if G.verify_shaped(G.Shaped(f.text, f.source["ops"], f.source["removed"], f.source["subs"]),
                               f.source["source_sentence"]):
                problems.append("fact_not_source")
            body = seg["text"][len(seg.get("lead") or ""):].strip()
            if fold(body) != fold(f.text) or (seg.get("lead") and seg["lead"] not in dict(CONTINUE).values()):
                problems.append("fact_altered")
            if f.side != region:
                problems.append("fact_outside_its_side")
            side_ctx = ctx[f.side]
            if not (mentions(f.text, f.subject) or mentions(f.text, side_ctx.get("artist"))
                    or mentions(f.text, side_ctx.get("title")) or G.surname_hit(
                        f.text, G.Subject("artist", side_ctx.get("artist") or "", side_ctx.get("artist") or ""))):
                problems.append("fact_names_no_subject")
            other = ctx[NEXT if f.side == ENDING else ENDING]
            if fold(other.get("artist")) != fold(side_ctx.get("artist")) and \
                    fold(f.source["artist"]) != fold(side_ctx.get("artist")):
                problems.append("fact_from_other_artist")
            if f.scope == "album" and not links[f.side]:
                problems.append("album_fact_without_evidence")
            rebuilt.append(seg["text"])
            continue
        fid = seg.get("frame")
        tmpl = FRAMES.get(fid or "")
        if tmpl is None:
            problems.append("unknown_frame")
            continue
        vals = dict(allowed_values, **(seg.get("slots") or {}))
        for k, v in (seg.get("slots") or {}).items():
            ok = {"a": (e["artist"], n["artist"]), "t": (e["title"], n["title"])}.get(k)
            if k == "album":
                ok = tuple(album_name(x.get("album") or "", x["artist"], x["title"]) for x, s in
                           ((e, ENDING), (n, NEXT)) if links[s])
            if ok is not None and v not in ok:
                problems.append("frame_slot_not_from_context")
        if cap(tmpl.format(**vals)) != seg["text"]:
            problems.append("frame_text_altered")
        if fid in ALBUM_LINK_FRAMES and not links[seg.get("side") or ENDING]:
            problems.append("album_link_without_evidence")
        if seg["kind"] == "next_intro" or (seg["kind"] == "handoff" and region == ENDING):
            region = NEXT
        rebuilt.append(seg["text"])
    if b.segments and b.segments[-1]["kind"] != "handoff":
        problems.append("does_not_end_on_handoff")
    elif b.segments and f" {fold(n['title'])} " not in f" {fold(b.segments[-1]['text'])} ":
        problems.append("handoff_misses_next_title")
    for seg in b.segments:
        # judged on the template (its text is re-derived above): a title
        # like "One" must not be confused with the frame word "one"
        if seg["kind"] == "back_announce" and re.search(r"\{(na|nt|nalbum)\}", FRAMES.get(seg.get("frame") or "", "")):
            problems.append("next_named_in_back_announce")
    frame_text = " ".join(s["text"] for s in b.segments if s["kind"] != "fact")
    if not t and _TIME_RE.search(frame_text):
        problems.append("clock_invented")
    if not w and _WX_RE.search(re.sub("|".join(re.escape(x) for x in _names(ctx)) or "^$", " ", frame_text)):
        problems.append("weather_invented")
    joined = re.sub(r"\s+", " ", " ".join(rebuilt)).strip()
    joined = re.sub(r"([?!])[.,]", r"\1", joined)
    joined = re.sub(r"(?<!\.)\.\.(?!\.)", ".", joined)
    if joined != b.text:
        problems.append("text_not_from_segments")
    facts = [s["fact"] for s in b.segments if s["kind"] == "fact"]
    names = _names(ctx)
    for i in range(len(facts)):
        for j in range(i + 1, len(facts)):
            if facts[i].rest_key == facts[j].rest_key or overlap(facts[i].text, facts[j].text, names) >= 0.5:
                problems.append("facts_repeat")
    if b.n_words > min(ceiling or PLANS[b.profile]["ceiling"], PLANS[b.profile]["ceiling"]):
        problems.append("over_ceiling")
    return sorted(set(problems))
