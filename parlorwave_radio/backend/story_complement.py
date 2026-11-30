"""Story-First selection: when a verified Featured Story takes a break from Talk.

Built from the 2026-11-09 complement prototype (Lab design review of 48fe313,
S1-S4) and the Lab's 11-10 editorial audit: on 11-07 only 12 % of aired facts
were story-grade, 43 % routine metadata. The story path's own gates (allowlist,
vetoes, quarantine, sombre, act rest, story rest, the daily budget, the guard
at air time) stay exactly as they are; this module only decides, for a
candidate those gates already passed, whether it should take THIS break from
the Talk that would otherwise air, and screens what a story says.

A story break replaces that break's Talk (music_talk_adapter: a story owns the
break). The rules, all about the order and placement of verified material;
none invents, rewrites or unlocks anything:

  1. NOT TWICE IN A DAY. A story waits while Talk has aired, within
     RECENT_S, a fact the story retells.
  2. ONCE TOLD, TALK DOES NOT RETELL. After a story airs, the Talk facts it
     retells rest for TALK_RETELL_REST_S (Lab S4: "not again that day"; the
     story's own 30-day rest would starve a shallow act's Talk).
  3. STORY FIRST. A story takes the break unless Talk would air a fresh,
     STORY-GRADE fact: an event (a title's origin, a recording circumstance,
     a connection) or a line the narrative markers flag. Identity lines,
     dates, charts, awards, credits, line-ups and tour lines are routine
     metadata: a verified story beats them. (The prototype's bar treated
     everything outside chart/award/identity as substantive, so "formed in
     1991" or "produced by" kept a story off the air.) The bar reads the
     sentence's structure, not Talk's topic category: a certification,
     release, chart, credit, label or sequence line is routine even when its
     category says "recording" or "connection" (story_grade, Lab C1).
  4. THE ALBUM PLAYING WINS. A story about the album actually on air (its
     telling names that album) takes the break even beside story-grade Talk,
     unless that Talk fact is itself about this album or track.
  5. NEVER FORCED. A story that keeps meeting strong Talk keeps waiting (Lab
     S3: no WAIT_LIMIT take); the next day and the 30-day rest give it
     another chance. No interval ever makes a story air.

`editorial_screen` holds a telling (or makes a Talk fact count as not
story-grade) when it carries a put-down, a critic's opinion in the DJ's
voice, a stale "current" line-up or plan, or an internal dangling reference.
`opening_dangles` tells the assembler that a telling opens on "They"/"The
band"/"Her ..." and so must be preceded by the act's name.

"Retells" is word overlap with the act's name taken out: at least
RETELL_SHARED content words in common and RETELL_OVERLAP of the shorter
sentence's content (music_talk.text.overlap). Calibrated on a small set of approved
stories against a Talk cache; lexical, so it misses
paraphrases -- re-calibrate on each new cohort (Lab watch-item).
"""

from __future__ import annotations

import re
from typing import Any, Iterable

from music_talk.text import content_bag, fold, overlap

RETELL_OVERLAP = 0.4
RETELL_SHARED = 4
RECENT_S = 24 * 3600.0
#: Lab S4: a fact a story retold rests this long in Talk (not the story's 30 d)
TALK_RETELL_REST_S = 24 * 3600.0
#: Talk categories that are events, not metadata (music_talk.grounding)
STORY_GRADE = frozenset({"title", "recording", "connection"})
#: the prototype's narrower routine set (selection "complement")
ROUTINE = frozenset({"chart", "award", "identity"})
#: selection policies (settings dj.stories_selection)
STORY_FIRST, COMPLEMENT, FIRST_ELIGIBLE = "story_first", "complement", "first_eligible"
POLICIES = (STORY_FIRST, COMPLEMENT, FIRST_ELIGIBLE)

STRONG, WEAK, NONE = "strong", "weak", "none"

# --- editorial screens ---------------------------------------------------------

_PUT_DOWN = re.compile(
    r"\b(commercial (disappointment|failure|flop)|flopped|a flop|poorly received|badly received|"
    r"panned|critical (failure|flop)|mediocre|forgettable|overrated|declined in popularity|"
    r"(don't|doesn't|didn't) age (well|gracefully)|the worst)\b", re.I)
_CRITIC = re.compile(
    r"\b(regarded as|considered (one of|to be|among|the)|widely (seen|regarded|considered)|"
    r"one of the (greatest|best|finest|most (influential|important))|critics (called|hailed|praised)|"
    r"(were|was|is|are) great as)\b", re.I)
_STALE_CURRENT = re.compile(
    r"\b((is|are) (still |currently |now )?(the band's|their|its|the group's) (lead |current )?"
    r"(singer|vocalist|guitarist|drummer|bassist|keyboardist|frontman|frontwoman)|"
    r"currently (a member|in the band|with the band|plays?|tours?|working on)|to this day|"
    r"(will|is set to|are set to|plans? to) (release|tour|record|embark)|upcoming|forthcoming|"
    r"(has|have) been (a )?member)\b", re.I)
#: "the latter"/"the former" only where they open a sentence or clause: "...at
#: Studio X and Studio Y, the latter of which..." resolves inside its sentence
_INNER_DANGLE = re.compile(r"((^|[.;:]\s+)(the latter|the former)\b|"
                           r"\b(as mentioned|similarly|likewise|as noted|the aforementioned)\b)", re.I)
_LEAD_DANGLE = re.compile(
    r"^[\W_]*(?:(?:originally|later|eventually|then|still|also|however|similarly|meanwhile|but|and|so|"
    r"in fact|actually),?\s+)?"
    r"(they|their|them|he|his|him|she|her|it|its|this|that|these|those|"
    r"the (band|group|duo|trio|quartet|singer|frontman|frontwoman|guitarist|drummer|latter|former)"
    r"(?!\s*[\"'“‘*]))\b", re.I)
_NAMED_THING = re.compile(r"^[\W_]*the (album|record|song|single|track|ep|video)\s+[\"'“‘*]", re.I)


def editorial_screen(text: str) -> str | None:
    """Why this text should not air as the break's story (or count as
    story-grade Talk), or None. Screens only what the words do on air: they
    never judge the facts' truth (the cited passage and the guard do)."""
    t = str(text or "")
    if _PUT_DOWN.search(t):
        return "put_down"
    if _CRITIC.search(t):
        return "critic_opinion"
    if _STALE_CURRENT.search(t):
        return "stale_current"
    if _INNER_DANGLE.search(t):
        return "dangling_reference"
    return None


def opening_dangles(telling: str) -> bool:
    """Does the telling open on a reference the listener cannot resolve yet
    ("They toured...", "The band asked...", "Her album...")? Then the act
    must be named BEFORE it, whatever the telling names later."""
    t = str(telling or "").strip()
    return bool(_LEAD_DANGLE.match(t)) and not _NAMED_THING.match(t)


# --- album relevance ------------------------------------------------------------

def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", fold(s).replace("’", "'")).strip()


def on_album(telling: str, album: str | None, act: str = "") -> bool:
    """Does the telling name THIS album? A marked title (*Album*, quoted) or,
    for a title of two or more words, the plain words. A self-titled album or
    a title of fewer than four letters never matches on the plain words."""
    if not album:
        return False
    a = _norm(album)
    if not a or len(a.replace(" ", "")) < 4:
        return False
    marked = re.findall(r"[*\"“‘'](.+?)[*\"”’']", str(telling or ""))
    if any(_norm(m) == a for m in marked):
        return True
    if a == _norm(act) or len(a.split()) < 2:
        return False
    return f" {a} " in f" {_norm(telling)} "


# --- retelling --------------------------------------------------------------------

def retells(telling: str, fact_text: str, act: str) -> bool:
    """Does the story tell this fact's content again?"""
    names = (act,) if act else ()
    shared = content_bag(telling, names) & content_bag(fact_text, names)
    return len(shared) >= RETELL_SHARED and overlap(telling, fact_text, names) >= RETELL_OVERLAP


def retold_by(telling: str, act: str, facts: Iterable[tuple[str, str, str]]) -> list[str]:
    """Rest keys of the Talk facts about `act` that the story retells.
    `facts` = (rest_key, artist, text)."""
    return [k for k, artist, text in facts if fold(artist) == fold(act) and retells(telling, text, act)]


# --- Talk strength ------------------------------------------------------------------

# --- the story-grade bar --------------------------------------------------------
#
# Talk's category (music_talk.grounding.classify) names the TOPIC a sentence
# touches -- "recording" for any studio word, "connection" for any
# collaborator -- not whether it tells anything that happened. A
# certification, a release line, a producer or mastering credit, a label, a
# "sixth studio album" or "first record in five years" touches those topics
# and tells no event (Lab 11-10 C1: about a third of "story-grade" facts).
#
# So the bar reads the sentence's STRUCTURE. It takes out what a catalogue
# entry is made of -- names (acts, titles, studios, labels, people,
# organisations, months), dates and quantities, the record's place in a
# sequence, the catalogue relations themselves (released, certified,
# charted, produced, mixed, mastered, engineered, signed; made at a NAMED
# place) and the words that qualify them ("double" platinum, a "frequent"
# collaborator) -- and counts the content words left. A fact that states a
# catalogue relation and leaves fewer than EVENT_WORDS is metadata, whatever
# its category or a weak narrative word ("almost five years"). A fact with
# no catalogue relation keeps the category bar exactly as before.
#
# Three shapes are events by themselves and keep a fact story-grade:
#   - a counterfactual or a conflict: something meant, refused, scrapped,
#     stolen or lost ("originally titled", "the plant refused to print");
#   - a title's origin ("named after", "took its name from");
#   - a making circumstance: a record made in an ordinary place, a common
#     noun ("cut inside a disused lighthouse"), where a credit names a
#     studio or a city.

#: content words a catalogue line must leave to count as an event
EVENT_WORDS = 3

_NUMBER_WORDS = ("one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
                 "sixteen seventeen eighteen nineteen twenty thirty forty fifty hundred thousand million "
                 "billion dozen half double triple quadruple multi")
_ORDINALS = ("first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth "
             "debut sophomore final last previous next latest follow-up followup")
_QUANT = re.compile(r"\b(nearly|almost|about|around|roughly|over|more than|some|just|close to)\s+"
                    r"(?=(\d|(" + _NUMBER_WORDS.replace(" ", "|") + r")\b))", re.I)
#: catalogue relations (each one alone makes the sentence a catalogue line)
_RELATION = re.compile(
    r"\b(re-?released|released|releases?|releasing|re-?issued|issued|put out|came out|comes out|debuted|"
    r"certif\w*|platinum|diamond|copies|units|sold|sales|peaked|charted|charts?|billboard|"
    r"co-?produced|produced|producers?|production|mixed|mixing|mastered|mastering|engineered|"
    r"engineer(s|ing)?|tracked|co-?wr(ote|iter|itten)|written by|credited|labels?|signed|imprint|"
    r"full-length|gap of|hiatus|number (one|two|\d+)|top (five|ten|twenty|forty|\d+)|consecutive)\b|"
    r"\b(" + _ORDINALS.replace(" ", "|") + r"|\d+(st|nd|rd|th)) (\w+ ){0,2}"
    r"(album|record|release|lp|ep|collaboration|work)s?\b|"
    # made at a NAMED place or in studios: a location credit
    r"\b(recorded|tracked|mixed|cut|made)\b[^.;]{0,40}?\b(at|in|around|across)\s+"
    r"(([A-Z][\w'’&-]*)|((\w+\s+){0,2}studios?\b))|"
    r"\b[A-Z][\w'’&-]* (Records|Recordings|Music Group)\b", re.I)
_CATALOGUE_WORDS = frozenset((
    "album albums record records lp lps ep eps single singles song songs track tracks studio studios session "
    "sessions version versions edition editions release releases released reissue reissued issued issue put "
    "came comes out debuted certified certification platinum gold diamond copies units sold sales peaked charted "
    "chart charts produced producer producers production co-produced co-producer mixed mixing mixer mastered "
    "mastering engineered engineer engineers engineering tracked recorded recording co-wrote co-writer co-written "
    "written credited credit credits collaborator collaborators label labels signed imprint full-length length "
    "full studio gap hiatus band group duo trio quartet act year years month months week weeks day days "
    "time times number top hit hits "
    # the record's reception and commercial outcome (a sales line by other words)
    "success successes successful commercially commercial popularity popular breakout worldwide reached reach "
    "topped received status spot certifications contract contracts career "
    # editions and sequences
    "anniversary deluxe remastered expanded bonus installment installments series trilogy compilation "
    "feature features featured featuring material extra live package remaster audio commentary "
    "tour tours toured promotional work "
    # the line-up (a line-up line is routine; a member's EVENT keeps its verbs)
    "collaboration collaborations member members keyboardist bassist drummer guitarist vocalist singer "
    "frontman frontwoman lineup line-up touring "
    + _NUMBER_WORDS + " " + _ORDINALS).split())
_STOP = frozenset((
    "a an the and or but nor of in on at to for from with by as into onto inside upon after before during "
    "while when then than that this these those which who whom whose it its they them their theirs he him "
    "his she her hers herself himself themselves itself we us our was were is are be been being had has have "
    "having did does do done not no also only both each all own so such about over under up more most some "
    "any other another again there where here would could should will can may might just very too until since "
    "between through via per i s "
    # copulas, aspect and sentence connectives: they carry no event of their own
    "became become becomes remained remains began begin begun started start eventually following despite "
    "although though because however later earlier still throughout across around").split())
#: an event by its shape (see above); quantities ("nearly two million") are
#: taken out first, so "nearly" and "almost" count only as a counterfactual
_COUNTERFACTUAL = re.compile(
    r"\b(originally|intended|meant to|planned to|instead|scrapped|abandon\w*|shelved|refus\w*|reject\w*|"
    r"banned|sued|lawsuit|stol(e|en)|lost|destroyed|secret\w*|accidental\w*|by (chance|accident)|prank\w*|"
    r"nearly|almost|tried to|failed to|argu(ed|ing|ments?)|fought|fight\w*|clash\w*|conflicts?|quarrel\w*|"
    r"feud\w*|dispute\w*|walked out)\b", re.I)
_TITLE_ORIGIN = re.compile(r"\b(named (after|for)|(took|takes|take|taking|chose|picked|adopted|got) "
                           r"(its|their|his|her|the) name|"
                           r"(name|title) (comes|came|was taken|refers|derives|derived)|titled after)\b", re.I)
_MAKING = r"(recorded|recording|cut|tracked|made|wrote|written|demoed|mixed)"
#: a making verb in a place named by an ordinary noun: "...in a disused
#: lighthouse", "at her grandmother's kitchen table"; a studio is the default
#: place, and a capitalised name is a credit
_PLACE = re.compile(rf"\b{_MAKING}\b[^.;]{{0,60}}?\b(in|inside|at|on|aboard)\s+"
                    r"(a|an|the|their|his|her|its|an old|one)\s+(?P<place>(?:[a-z][\w'’-]*\s+){0,3}[a-z][\w'’-]*)")
_GENERIC_PLACE = re.compile(r"\b(studios?|sessions?|labels?|series|number|couple|variety|range|handful|locations?|places?|venues?|same|time|year|years|months?|weeks?|days?|end|process|"
                            r"course|meantime|way|style|vein|form|summer|winter|spring|autumn|fall|wake|"
                            r"span|space of|period|city|country|state|town|area|region|world)\b", re.I)
_TOKEN = re.compile(r"[^\W\d_][\w'’&.-]*|\d[\d,.]*(?:st|nd|rd|th|s)?")


def _event_words(text: str) -> list[str]:
    """The content words a sentence keeps once its catalogue structure is
    taken out (names, quantities, sequence, relations and their qualifiers,
    function words)."""
    t = _QUANT.sub(" ", str(text or ""))
    toks = [m.group(0).rstrip(".,") for m in _TOKEN.finditer(t)]
    kinds = []
    for i, w in enumerate(toks):
        low = re.sub(r"['’]s$", "", w.lower())
        if w[0].isdigit() or low in _NUMBER_WORDS.split():
            kinds.append("num")
        elif w[0].isupper() and (i > 0 or not (low in _STOP or low in _CATALOGUE_WORDS or low.endswith("ly"))):
            # a capital opens a name anywhere but at the head of the sentence,
            # where it is a name unless it is a function word or an adverb
            kinds.append("name")
        elif low in _STOP:
            kinds.append("stop")
        elif low in _CATALOGUE_WORDS or low.split("-")[-1] in _CATALOGUE_WORDS:
            kinds.append("cat")
        else:
            kinds.append("word")
    out = []
    for i, (w, k) in enumerate(zip(toks, kinds)):
        if k != "word":
            continue
        if i + 1 < len(kinds) and kinds[i + 1] in ("cat", "num"):
            continue                      # "frequent collaborator", "double platinum"
        out.append(w.lower())
    return out


#: two more circumstances by shape: made WHILE doing something else ("wrote
#: and recorded it while touring"), and made somewhere it never was before
#: ("the first album not made in <place>")
_MADE_WHILE = re.compile(rf"\b{_MAKING}\b[^.;]{{0,50}}?\bwhile\s+[a-z]+ing\b")
_MADE_ELSEWHERE = re.compile(rf"\b(not|never)\s+(been\s+)?{_MAKING}\s+(in|at|outside)\b", re.I)


def _made_in_a_place(text: str) -> bool:
    """A making circumstance (see the bar's notes): an ordinary place, made
    while doing something else, or made away from the usual place."""
    t = str(text or "")
    if _MADE_WHILE.search(t) or _MADE_ELSEWHERE.search(t):
        return True
    for m in _PLACE.finditer(t):
        if not _GENERIC_PLACE.search(m.group("place")):
            return True
    return False


_RELEASE_HISTORY = re.compile(r"\boriginally (re-?released|released|issued|recorded|credited|distributed|"
                              r"published|appeared)\b|\blost (out )?to\b", re.I)


def _own_words(text: str) -> str:
    """The sentence without its names: what it SAYS, as opposed to what it
    names ("National Recording Registry" is no recording, "Lost John" no
    loss). A capital opens a name anywhere but at the head of the sentence,
    where it is a name unless it is a function word or an adverb."""
    toks = [m.group(0) for m in _TOKEN.finditer(str(text or ""))]
    return " ".join(w for i, w in enumerate(toks)
                    if not (w[0].isupper() and (i > 0 or not (w.lower() in _STOP or w.lower().endswith("ly")))))


def _counterfactual(text: str) -> bool:
    """A counterfactual or conflict said in the sentence's own words: names
    (invented: "Secret Lanterns", "Lost Harbor Waltz") do not count, nor
    release history
    ("originally released in") or a contest result ("lost to")."""
    return bool(_COUNTERFACTUAL.search(_own_words(_RELEASE_HISTORY.sub(" ", _QUANT.sub(" ", str(text or ""))))))


def _topic_is_its_own(fact: dict[str, Any], text: str) -> bool:
    """Is the story-grade topic (Talk's category, or a narrative marker) in
    the sentence's own words rather than inside a name?"""
    from music_talk import grounding as G
    own = _own_words(text)
    if G.NARRATIVE.search(own):
        return True
    pattern = dict((name, pat) for name, pat, _ in G.CATEGORIES).get(fact.get("category"))
    return bool(pattern and re.search(pattern, own, re.I))


def catalogue_only(text: str) -> bool:
    """A catalogue line and nothing more: it states a catalogue relation and
    leaves fewer than EVENT_WORDS content words, with no counterfactual,
    title origin or making circumstance."""
    t = str(text or "")
    q = _QUANT.sub(" ", t)
    if not _RELATION.search(q):
        return False
    if _counterfactual(t) or _TITLE_ORIGIN.search(t) or _made_in_a_place(t):
        return False
    return len(_event_words(t)) < EVENT_WORDS


def story_grade(fact: dict[str, Any]) -> bool:
    """An event, not metadata, and nothing the editorial screen holds: a
    title's origin or a making circumstance; otherwise a story-grade
    category or a narrative marker, unless the sentence is a catalogue line
    (catalogue_only)."""
    text = fact.get("text") or ""
    if text and editorial_screen(text):
        return False
    if text and (_TITLE_ORIGIN.search(text) or _made_in_a_place(text)):
        return True
    if not (fact.get("category") in STORY_GRADE or bool(fact.get("narrative"))):
        return False
    if text and not _topic_is_its_own(fact, text):
        return False                      # the topic word is part of a name
    return not (text and catalogue_only(text))


def _substantive(fact: dict[str, Any], policy: str) -> bool:
    if policy == COMPLEMENT:
        return fact.get("category") not in ROUTINE or bool(fact.get("narrative"))
    return story_grade(fact)


def _fresh(fact: dict[str, Any], now: float) -> bool:
    return not any(0 <= now - float(at) < RECENT_S for at in fact.get("heard") or ())


def talk_strength(preview: list[dict[str, Any]], now: float, policy: str = STORY_FIRST) -> str:
    """How much the Talk this break would air is worth.

    `preview` = the facts Talk would air here, each {"category", "narrative",
    "heard": [epoch, ...], "text"?, "scope"?, "side"?}. STRONG when one of them
    is substantive (story-grade under STORY_FIRST; outside chart/award/identity
    under COMPLEMENT) and not heard within RECENT_S; WEAK when Talk would air
    only routine lines or repeats; NONE when it would air no fact."""
    if not preview:
        return NONE
    for f in preview:
        if _substantive(f, policy) and _fresh(f, now):
            return STRONG
    return WEAK


def decide(story: dict[str, Any], preview: list[dict[str, Any]], recent_talk: Iterable[dict[str, Any]],
           now: float, waits_today: int = 0, *, policy: str = STORY_FIRST,
           album: str | None = None) -> tuple[bool, str]:
    """(take this break?, why) for one candidate story the story path has
    already found eligible here.

    `story` = {"act", "telling", "about"?}; `recent_talk` = aired Talk facts
    {"at", "artist", "text"}; `album` = the album on air on the story's side
    (its telling naming it makes the story about the music playing).
    `waits_today` is kept for callers of the prototype and never forces a take."""
    del waits_today                       # rule 5: no forced take
    if policy == FIRST_ELIGIBLE:
        return True, "first_eligible"
    act, telling = story.get("act") or "", story.get("telling") or ""
    for row in recent_talk:
        try:
            age = now - float(row["at"])
        except (KeyError, TypeError, ValueError):
            continue
        if 0 <= age < RECENT_S and fold(row.get("artist")) == fold(act) and \
                retells(telling, row.get("text") or "", act):
            return False, "retold_by_talk_today"
    strength = talk_strength(preview, now, policy)
    if strength != STRONG:
        return True, f"talk_{strength}"
    if policy == STORY_FIRST and on_album(telling, album, act):
        side = story.get("about")
        rival = [f for f in preview if _substantive(f, policy) and _fresh(f, now)
                 and f.get("scope") in ("album", "track") and (not side or f.get("side") == side)]
        if not rival:
            return True, "story_on_album"
    return False, "talk_is_story_grade" if policy == STORY_FIRST else "talk_is_strong"
