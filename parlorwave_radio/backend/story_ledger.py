"""The editorial ledger: a reviewer's verdicts on stored stories, loaded into
the DJ memory's canary allowlist (dj_memory.ALLOWLIST_REQUIRED).

Nothing here decides what may air. A ledger is a reviewed document (the Lab's
editorial review of a story store); this module only checks that it
was reviewed against THIS memory, exactly, and then records its verdicts:

    {"ledger": "<id>",
     "reviewed_corpus": {"count": 184, "sha256": "<dj_memory.corpus_fingerprint>"},
     "stories": [{"story_id": "...", "telling_sha256": "...",
                  "verdict": "air" | "revise" | "withhold" | "veto",
                  "note": "..."}]}

All or nothing: a corpus that differs from the reviewed one, an unknown story,
a telling that changed since review, a duplicate or an unknown verdict refuses
the WHOLE ledger and records nothing. `air` makes a story eligible (for that
exact telling only); `veto` also sets the story's status to vetoed; `revise`
and `withhold` are recorded and keep the story off the air.

Two optional fields (featured stories, 2026-11-04):

    "authorization": {"scope": "individual" | "cohort", "by": "owner", ...}
        who approved the ledger, as the ledger states it -- recorded verbatim
        in ledger_imports with the document's hash, never inferred;
    "correction": {"telling": "<reviewed text>", "sha256": "<its sha256>",
                   "why": "..."}     (on an `air` row only)
        replaces the stored telling (whose hash is the row's telling_sha256)
        with the reviewed text, which must pass the station's own factual
        check against the cited passage (story_prep.check_telling, the same
        one every story break runs) and must not be sombre. The `air` then
        binds to the corrected text; the old one is kept in `corrections`.

Re-sending a ledger that was applied, with the corpus unchanged since, is
`already_applied` and changes nothing (a correction moves the fingerprint,
so the same document can never apply twice).

INSERTS (2026-11-15). A row may instead bring a NEW story a reviewer
curated from Music Assistant -- one album's own description, or an act's:

    {"story_id": "sa:<12 hex>", "verdict": "air", "telling_sha256": "...",
     "note": "...",
     "insert": {"artist": "<act>", "kind": "story", "telling": "<exact text>",
                "sentences": [2, 3], "hook": "...", "surprise": 4,
                "source": {"kind": "album", "provider": "music_assistant",
                           "field": "album.metadata.description",
                           "ref": "<MA album uri>", "album": "<title>",
                           "album_mbid": "", "artist_mbid": "",
                           "document": "<the whole description>",
                           "document_sha256": "<its sha256>",
                           "passage": "<the cited sentences, verbatim>",
                           "support": "<other sentences the check needs, verbatim:
                                       the album-title sentence, a fuller name>",
                           "source_sha256": "<dj_memory.source_sha256>"}}}

An ARTIST source is the same with "kind": "artist", "field":
"artist.metadata.description", the MA artist ref, no album, and an `sr:` id.
The id must be dj_memory.imported_story_id(kind, act, album, telling) and
new to this memory. The document's hash must match; the passage must be a
run of WHOLE consecutive sentences of it and each support sentence a whole
sentence of it (a fragment can cut away a negation, an attribution or the
album it is about); `sentences`, when given, must be the passage's sentence
indices (0-based, story_prep.sentences of the document), which are stored.
For an album, its title must appear in the passage or support (a
description that never names its own album is how swapped metadata looks)
and in the telling (an album fact heard beside another album's song must
say which album it is about). The telling must pass the station's own
factual check against passage + support -- the call every story break makes
(dj_engine._story_integrity) -- and must be true to the COMPLETE description
(fidelity: negation, attribution and uncertainty, approximate counts,
near-misses, which record, every retold sentence cited, a qualifying
sentence beside it cited and kept), pass the Story-First editorial screen,
not be sombre, and not repeat any stored story about the act (same words,
or a retelling of it: story_complement.retells), vetoed ones included. A
correction on an insert row is refused: the insert's telling is the
reviewed text.

The verdict is recorded bound to the telling AND the source (dj_memory
record_approval); only `air` makes the story airable. A later ledger row on
an imported story must state the source it reviewed (`source_sha256`), and
a correction of one must stay true to every cited sentence (fidelity).
check() also answers `corpus_after_projected`; an optional top-level
`expected_corpus_after` {count, sha256} must equal it, so a kit can pin the
result before anything is written. The document itself is private (it
carries Music Assistant text): only its hash enters ledger_imports.

    python3 story_ledger.py check LEDGER.json [--memory PATH]
    python3 story_ledger.py apply LEDGER.json [--memory PATH]

`check` records no verdict (opening the memory adds the empty `approvals`
table to an older file, as any open does). Without --memory the
installation's memory is used; a path with no memory file is refused.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

import dj_memory


#: what a ledger's `authorization` may say about who approved it; recorded
#: as stated (ledger_imports), never inferred
AUTHORIZATION_SCOPES = ("individual", "cohort")


def document_sha256(ledger: dict[str, Any]) -> str:
    """The identity of a ledger document: sha256 of its canonical JSON."""
    return hashlib.sha256(json.dumps(ledger, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def _already_applied(ledger: dict[str, Any], memory: dj_memory.DJMemory,
                     here: dict[str, Any]) -> bool:
    """This very document was applied and the corpus is still what it left."""
    doc = document_sha256(ledger)
    return any(r["document_sha256"] == doc and r["corpus_after"] == here["sha256"]
               for r in memory.ledger_imports(50))


def _verify(artist: str, kind: str, telling: str, sentences: list[int],
            passage: str, support: str) -> list[str]:
    """The station's factual check, called EXACTLY as every story break
    calls it (dj_engine._story_integrity): the telling against its cited
    passage and its stored support, no knowledge pack."""
    import story_prep
    st = story_prep.Story(artist=artist, kind=kind, telling=telling,
                          sentences=list(sentences or []),
                          source_text=(passage + " " + support).strip())
    return story_prep.check_telling(st, passage + " " + support, None)


def _check_correction(sid: str, row: dict[str, Any], memory: dj_memory.DJMemory,
                      stored: str) -> list[str]:
    """Problems with one row's `correction`: it must be bound to its own text
    by hash, belong to an `air` verdict, and pass the SAME factual check the
    station runs before every story break (story_prep.check_telling against
    the cited passage and its name support) -- and must not be sombre. An
    album-source story's correction must still name its album."""
    import story_prep
    corr = row.get("correction")
    if not isinstance(corr, dict):
        return [f"bad_correction:{sid}"]
    text = str(corr.get("telling") or "").strip()
    if row.get("verdict") != "air":
        return [f"correction_without_air:{sid}"]
    if not text:
        return [f"correction_empty:{sid}"]
    if dj_memory.telling_sha256(text) != str(corr.get("sha256") or "").lower():
        return [f"correction_hash_mismatch:{sid}"]
    if text == stored:
        return [f"correction_unchanged:{sid}"]
    src = memory.source_of(sid) or {}
    passage = str(src.get("passage") or "")
    support = str(src.get("support") or "")
    meta = memory._c.execute("SELECT artist, kind, sentences, surprise FROM stories "
                             "WHERE story_id=?", (sid,)).fetchone()
    if not passage.strip():
        return [f"correction_no_source:{sid}"]
    why = _verify(meta["artist"], meta["kind"], text, json.loads(meta["sentences"] or "[]"),
                  passage, support)
    if why:
        return [f"correction_refused:{sid}:{why[0]}"]
    if story_prep.selection_flags({"telling": text, "kind": meta["kind"],
                                   "surprise": meta["surprise"]})["sombre"]:
        return [f"correction_sombre:{sid}"]
    if src.get("source_kind") == dj_memory.SOURCE_ALBUM and \
            not names_album(text, src.get("album") or ""):
        return [f"correction_album_not_named:{sid}"]
    if dj_memory.binds_source(src):
        # an imported story's store keeps the cited sentences, not the whole
        # description: the correction is held to every one of them
        cited_text = (passage + " " + support).strip()
        bad = fidelity(text, cited_text, list(range(len(story_prep.sentences(cited_text)))),
                       meta["artist"], src.get("album") or "")
        if bad:
            return [f"correction_unfaithful:{sid}:{bad[0]}"]
    return []


# --- album-source inserts ------------------------------------------------------------

#: title words that do not identify an album on their own (the Lab's
#: album_title_check, 2026-10-25: 0 false positives over 304 albums)
_TITLE_STOP = {"the", "a", "an", "of", "and", "to", "in", "on", "for"}


def _words_of(text: str) -> list[str]:
    from music_talk.text import fold
    import story_prep
    return re.findall(r"[a-z0-9]+", fold(story_prep.plain_apostrophes(text))
                      .replace("'", ""))


def names_album(text: str, album: str) -> bool:
    """Does the text name this album? Its whole title as words (case,
    accents, punctuation and apostrophe forms aside: an invented
    "Rock 'Em Slow" for "Rock ’Em Slow"), or -- for a title of two or more
    significant words -- its first two significant words in a row
    ("Lantern Weather" for "Lantern Weather for the Ferry", as MA
    descriptions shorten titles)."""
    have = " " + " ".join(_words_of(text)) + " "
    title = _words_of(album)
    if not title:
        return False
    if f" {' '.join(title)} " in have:
        return True
    sig = [w for w in title if w not in _TITLE_STOP]
    if len(sig) < 2:
        return False
    tight = " " + " ".join(w for w in _words_of(text) if w not in _TITLE_STOP) + " "
    return f" {sig[0]} {sig[1]} " in tight


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _source_fields() -> dict[str, str]:
    """The Music Assistant field each insertable source kind is cut from."""
    import story_prep
    return {dj_memory.SOURCE_ARTIST: story_prep.SOURCE_FIELD,
            dj_memory.SOURCE_ALBUM: story_prep.ALBUM_SOURCE_FIELD}


# --- MA fidelity (Owner, 2026-11-15: Music Assistant is authoritative) -------------
#
# A story passes grounding when it is true to its COMPLETE Music Assistant
# description: negation, attribution, uncertainty, approximate counts and
# which record it is. These checks run where the whole description is in
# hand -- a ledger insert -- in addition to the on-air check
# (story_prep.check_telling), which they never replace or loosen. They are
# lexical and conservative: a refusal names a code, never text, and a
# reviewer fixes it by citing more of the description or rewording.
#
# The matcher (Lab HOLD on 39aff55, round 3): a telling sentence is held to
# the description sentences it RETELLS, never to the whole description at
# once. Before, a VERBATIM retelling of a real MA sentence was refused about
# one time in ten -- another sentence shared its words (uncited_sentence),
# or lent it a negation, a hedge, an "almost" or a count it never had.

#: every negation (wider than story_prep.NEG, which the on-air check keeps
#: as it is): any negative contraction, "cannot", "none", "nobody" ... but not
#: a bound ("no more than 500", "not least")
_NEGATION = re.compile(
    r"\b(?:not(?!\s+(?:only|just|merely|least|more\s+than|less\s+than|fewer\s+than)\b)|never|"
    r"no(?!\.?\s*\d)(?!\s+(?:doubt|less|more\s+than|fewer\s+than|later\s+than|sooner)\b)|"
    r"nor|neither|none|nobody|nothing|nowhere|without(?!\s+(?:a\s+)?doubt\b)|cannot|unable|"
    r"failed|refused|[a-z]+n't)\b", re.I)
#: a negation that only delays ("was not released until 1975"): the event
#: happened, later
_DELAY = re.compile(r"(?:\s+[\w'-]+){0,5}?\s+(?:until|till)\b", re.I)
#: words that MEAN a negation ("disliked", "shelved", "then-unreleased"): a
#: telling's "didn't like" keeps the description's "disliked", and the other
#: way round -- they satisfy a negation, they never demand one
_NEGATIVE_MEANING = re.compile(
    r"\b(?:dislik\w*|refus\w*|reject\w*|declin\w*|forgo\w*|forwent|avoid\w*|lack\w*|"
    r"absen\w*|abandon\w*|skip\w*|quit|stopp?\w*|ceas\w*|halt\w*|den(?:y|ies|ied)|"
    r"un(?:released|finished|known|seen|heard|signed|recorded|titled|able|happy|"
    r"successful|available|credited|official|aware|willing)|without|"
    r"shelv\w*|scrap(?:ped|ping|s)?|cancell?(?:ed|ing|ation)|banned|flopp?(?:ed|s)?|failures?|"
    r"ignored|overlooked|lost|missing|missed|rarely|seldom|hardly|barely|out\s+of\s+print)\b",
    re.I)
#: a claim someone REPORTS: who says so. Not a song's subject ("the song
#: tells the story of ...", "tells of"), fame ("best remembered for"), a
#: place won ("claimed the top spot"), a resolve ("insisted on") or an entry
#: ("admitted to the Hall of Fame")
_ATTRIBUTION = (
    r"according\s+to|reportedly|the\s+story\s+goes|story\s+has\s+it|legend\s+has\s+it|"
    r"(?:is|was|are|were)\s+said|said\s+to|said|says|(?<!all\s)told|"
    r"tells(?!\s+(?:(?:the|a|an|his|her|their|its)\s+)?(?:[\w-]+\s+)?(?:story|stories|tale|tales|of)\b)|"
    r"recall(?:s|ed)?|remember(?:s|ed)?(?!\s+(?:for|as)\b)|"
    r"claim(?:s|ed)?(?!\s+(?:the|a|an|its|their|his|her)\s+(?:top|number|no|first|title|crown|"
    r"spot|position|prize|award|place)\b)|insist(?:s|ed)?(?!\s+on\b)|"
    r"admit(?:s|ted)?(?!\s+(?:to|into)\s+the\b)|maintain(?:s|ed)?(?=\s+that\b)")
#: a claim nobody is sure of, or someone disputes
_DOUBT = (
    r"allegedly|supposedly|purportedly|apparently|seemingly|rumou?r(?:s|ed)?|myths?|apocryphal|"
    r"believed(?!\s+in\b)|thought\s+to|is\s+thought|may\s+(?:have|be|not|well|never|also)|"
    r"might|possibly|perhaps|probably|likely|unlikely|unclear|unconfirmed|uncertain|"
    r"disputed|disputes?\s+(?:the|that|this|it|his|her|their|these|those)\b|contested|(?<!no\s)(?<!a\s)doubt(?:s|ed|ful)?|den(?:y|ies|ied)|debunked|"
    r"untrue|exaggerat\w*|embellish\w*")
_HEDGE = re.compile(r"\b(?:" + _ATTRIBUTION + "|" + _DOUBT + r")\b", re.I)
#: what a NEIGHBOURING sentence says about a claim's truth when it denies,
#: disputes or doubts it ("The band later denied ..."). Another sentence's
#: own report ("..., Hale said.") or modal guess ("may", "likely") is a claim
#: of its own, not a qualifier of the one beside it
_RETRACTION = re.compile(
    r"\b(?:den(?:y|ies|ied)|disputed|disputes?\s+(?:the|that|this|it|his|her|their|these|those)|"
    r"contested|debunked|untrue|exaggerat\w*|embellish\w*|(?<!no\s)(?<!a\s)doubt(?:s|ed|ful)?|"
    r"unconfirmed|unclear|uncertain|apocryphal|myths?|rumou?r(?:s|ed)?|allegedly|supposedly|"
    r"purportedly)\b", re.I)
#: what a telling may say instead to keep a claim reported ("as the drummer
#: tells it", "so they say")
_HEDGE_TELLING = re.compile(
    _HEDGE.pattern + r"|\bas\s+(?:\w+\s+){0,3}(?:tells?|told|puts?|has|remembers?|recalls?)"
    r"\s+it\b|\bthe\s+way\s+(?:\w+\s+){0,3}tells?\s+it\b|\bso\s+they\s+say\b|"
    r"\bin\s+(?:his|her|their)\s+(?:words|telling|account|version)\b|\bheard\b|"
    r"\bfound\s+out\b|\blearn(?:ed|t)\b|\bword\s+(?:got|reached|is)\b|\bgrapevine\b|"
    r"\bsaying\b|\bsay\b|\bestimated?\b|\bsw(?:ear|ears|ore|orn)\b|\bdescrib\w*|"
    r"\bcredit(?:s|ed)?\b", re.I)
_COUNT = (r"\d[\d,.]*|a\s+(?:dozen|hundred|thousand|million)|one|two|three|four|five|six|"
          r"seven|eight|nine|ten|eleven|twelve|fifteen|twenty|thirty|forty|fifty|sixty|"
          r"seventy|eighty|ninety|dozens?|hundreds?|thousands?|millions?")
_APPROX_WORDS = (r"about|around|roughly|approximately|circa|nearly|almost|some|more\s+than|"
                 r"fewer\s+than|less\s+than|up\s+to|at\s+least|close\s+to|upwards\s+of|"
                 r"just\s+over|just\s+under|well\s+over|an\s+estimated|estimated|"
                 r"no\s+(?:more|fewer|less)\s+than|not\s+(?:more|fewer|less)\s+than")
#: an approximate count ("about 40 shows", "nearly a thousand copies")
_APPROX = re.compile(r"\b(?:" + _APPROX_WORDS + r")\s+(" + _COUNT + r")\b", re.I)
#: how a telling may keep one ("over 40 shows" for "more than 40")
_APPROX_TELLING = re.compile(r"\b(?:" + _APPROX_WORDS + r"|over|above|under|below|"
                             r"upward\s+of|at\s+most)\s+(" + _COUNT + r")\b", re.I)
#: a near-miss ("almost broke up", "nearly quit") -- not before a count, and
#: not a quantifier ("almost any", "nearly all")
_ALMOST = re.compile(r"\b(?:almost|nearly|all\s+but)\b(?!\s+(?:" + _COUNT + r"|any|every\w*|"
                     r"all|always|entirely|completely|exclusively)\b)", re.I)
_ALMOST_TELLING = re.compile(_ALMOST.pattern + r"|\bcame\s+close\b|\bclose\s+to\b|"
                             r"\bwithin\s+an\s+inch\b|\bvery\s+nearly\b", re.I)
#: which record, in what order: a telling may not add one. An ordinal is a
#: record's only where it says so: "debut", "sophomore", an ordinal before a
#: release noun ("their third studio album"), or a possessive one standing
#: alone ("Lantern Static, their third, ..."). "Final" and "last" need the
#: possessive: "only one survived to the final album" is the finished record, not
#: the band's last. "The first time", "a second take" are not orders.
_ORDINALS = {"debut": {"debut", "first", "1st", "earliest"},
             "first": {"first", "debut", "1st", "earliest"},
             "second": {"second", "2nd", "sophomore"}, "sophomore": {"second", "2nd", "sophomore"},
             "third": {"third", "3rd"}, "fourth": {"fourth", "4th"}, "fifth": {"fifth", "5th"},
             "sixth": {"sixth", "6th"}, "seventh": {"seventh", "7th"},
             "eighth": {"eighth", "8th"}, "ninth": {"ninth", "9th"}, "tenth": {"tenth", "10th"},
             "final": {"final", "last"}}
_ORDINAL_KEY = {"1st": "first", "2nd": "second", "3rd": "third", "4th": "fourth", "5th": "fifth",
                "6th": "sixth", "7th": "seventh", "8th": "eighth", "9th": "ninth",
                "10th": "tenth", "last": "final"}
_RELEASE = (r"(?:albums?|records?|lps?|eps?|singles?|releases?|efforts?|outings?|"
            r"full[\s-]lengths?|offerings?|studio|sets?|collections?|discs?|cds?|mixtapes?)")
_ORDINAL_WORD = (r"first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|"
                 r"1st|2nd|3rd|4th|5th|6th|7th|8th|9th|10th")
_POSSESSIVE = r"(?:\b(?:their|his|her|its|our|my)\s+|['\u2019]s\s+)"
_ORDINAL_USE = re.compile(
    r"\b(debut|sophomore)\b|"
    r"\b(" + _ORDINAL_WORD + r")\s+(?:[\w-]+\s+){0,2}?" + _RELEASE + r"\b|"
    + _POSSESSIVE + r"(final|last)\s+(?:[\w-]+\s+){0,2}?" + _RELEASE + r"\b|"
    + _POSSESSIVE + r"(" + _ORDINAL_WORD + r"|final|last)\b(?=\s*(?:[,.;:)\u2014\u2013]|$))",
    re.I)
#: a following sentence that qualifies the one before it ("But the band
#: later said ...", "Or so the story goes.")
_QUALIFIES_PREVIOUS = re.compile(
    r"^[\s\"\u201c'(]*(?:but|however|yet|in\s+fact|actually|in\s+truth|"
    r"or\s+so|others|other\s+accounts|some\s+(?:say|accounts|sources)|not\s+everyone|"
    r"none\s+of\s+(?:this|that|it)|(?:the|that|this)\s+(?:story|claim|tale|account|"
    r"rumou?r|legend|myth|anecdote|report))\b", re.I)
#: ... or turns on it anywhere ("Hale, however, said ..."), when it is about
#: the same thing (two shared words) -- not a "however" about another track
_CONTRAST = re.compile(r"\b(?:however|in\s+fact|in\s+truth|on\s+the\s+contrary|"
                       r"contrary\s+to)\b", re.I)
#: a short sentence right after a claim, carrying a hedge or a negation and
#: saying nothing new but about the claim's truth, is that claim's qualifier
#: ("Or so they say.", "Nobody has confirmed it.") -- "It did not chart." is
#: a fact of its own
_SHORT_QUALIFIER_WORDS = 8
_META_TEXT = """story stories tale tales account accounts version claim claims rumour rumor
legend myth say says said saying tell tells told goes went go true untrue truth accurate
exactly entirely quite really actually confirm confirmed confirms verified verify proven
proof evidence happened happen happens deny denies denied dispute disputes disputed doubt
doubted doubts exaggerated exaggeration embellished believe believed sure certain clear
unclear remember remembers remembered recall recalls recalled differently otherwise others
case fact source sources report reports reported nobody anyone everyone someone none
nothing never not did does didn doesn wasn isn aren weren hasn haven hadn couldn wouldn
cannot can won don ever"""
#: a piece no sentence ends with -- "According to Supt." -- left by an
#: abbreviation the splitter does not know: what follows is not where a
#: sentence starts (D1)
_FRAGMENT = re.compile(r"\b[A-Z][a-z]{0,4}\.$")
_FRAGMENT_WORDS = 4
#: what opens a quoted title or a starred one
_QUOTES = "\"'*\u201c\u2018"
#: a capitalised word after a capitalised negation or hedge: a title's ("No
#: Harbour", "Nobody's Pilot"), and the quotation closing right after one
_TITLE_NEXT = re.compile("(?:['\u2019]s)?\\s+[A-Z]|[\"*\u201d]|['\u2019](?!\\w)")


def _named(text: str, m: re.Match, titles: frozenset[str] | set[str]) -> bool:
    """Is the capitalised negation or hedge at `m` a name, not the word? A
    title this text names ("Nowhere Bells", the album; "Whispers of Rain"), a word inside a
    clause ("the song No Harbour", "with Nobody's Pilot"), or a title-cased
    phrase after a quote or a comma ("No Harbour"). Opening a sentence or a
    clause it is the word -- "No recordings were used.", "None of the takes
    made it," Hale said (D2: until 2026-11-15 a capitalised one was never
    counted at the start of a clause)."""
    word = m.group(0)
    if not word[:1].isupper():
        return False
    rest = text[m.start():].lower()
    if any(rest.startswith(t) and not rest[len(t):len(t) + 1].isalnum() for t in titles):
        return True
    lead = text[:m.start()].rstrip()
    if not lead or lead[-1] in ".!?:;\u2014\u2013(":
        return False
    if lead[-1] in _QUOTES or lead[-1] == ",":
        return _TITLE_NEXT.match(text, m.end()) is not None
    return True


def _titles(texts: list[str], *names: str) -> set[str]:
    """Titles and names this text uses (lower case): the act's and the
    album's, a quoted one, and a capitalised run of two words or more inside
    a sentence ("the album Nowhere Bells")."""
    out = {n.lower() for n in names if n and n.strip()}
    for t in texts:
        for q in re.findall("[\"\u201c\u2018*]([^\"\u201d\u2019*]{1,60})[\"\u201d\u2019*]", t):
            # title-shaped only: quoted SPEECH ("No recordings were used,")
            # is not a name
            q = q.strip()
            if not re.search(r"[.!?,;]", q) and all(
                    w[:1].isupper() or len(w) <= 3 or not w[:1].isalpha() for w in q.split()):
                out.add(q.lower())
        for run in re.findall(r"(?<=[a-z0-9] )[A-Z][\w'-]*(?: [A-Z][\w'-]*)+", t):
            out.add(run.lower())
    return {x for x in out if x}


def _negation(clause: str, titles: frozenset[str] | set[str] = frozenset()) -> re.Match | None:
    """The clause's first negation, or None. Not a title's ("No Harbour",
    _named) and not a delay ("not released until 1975")."""
    for m in _NEGATION.finditer(clause):
        if _named(clause, m, titles) or _DELAY.match(clause, m.end()):
            continue
        return m
    return None


def _negated(clause: str, titles: frozenset[str] | set[str] = frozenset()) -> bool:
    return _negation(clause, titles) is not None


def _hedge(text: str, titles: frozenset[str] | set[str] = frozenset(),
           pattern: re.Pattern = _HEDGE) -> re.Match | None:
    """The text's first hedge, or None: not a title's ("Maybe Tomorrow",
    "Probably Fine")."""
    for m in pattern.finditer(text):
        if not _named(text, m, titles):
            return m
    return None


def _plain(text: str) -> str:
    import story_prep
    return story_prep.plain_apostrophes(_flat(text))


#: where a clause ends: punctuation, a quotation that closes a sentence, and
#: the conjunctions that start a new claim ("..., but never played it live")
_CLAUSE_END = re.compile("[,;:()\u2014\u2013]|\\s-\\s|(?<=[.!?][\"\u201d\u2019'])\\s+|"
                         "\\s(?:but|and\\s+that|while|whereas|although|though)\\s", re.I)


def _clauses(sentence: str) -> list[str]:
    return [c.strip() for c in _CLAUSE_END.split(sentence) if c and c.strip()]


#: how a description refers to the act without naming it
_ACT_REFERENCE = re.compile(r"\b(?:the\s+)?(?:band|group|duo|trio|quartet|four-piece|"
                            r"five-piece|outfit)\b", re.I)
_ACT = "\x00act"


def _names_in(texts: list[str]) -> set[str]:
    """Content words that are names here: capitalised where no sentence
    begins, or two capitalised words in a row ("Ines Marlo ..." opening a
    sentence). Every sentence about a person shares the name, so a shared
    name alone never makes two sentences say the same thing."""
    import story_prep
    out: set[str] = set()
    for t in texts:
        for sent in story_prep.sentences(t) or [t]:
            for w in re.findall(r"(?<=\s)[A-Z][\w'-]*", sent):
                out |= story_prep.content_words(w)
            for run in re.findall(r"\b[A-Z][\w'-]*(?:\s+[A-Z][\w'-]*)+", sent):
                out |= story_prep.content_words(run)
    return out


def _overlap(a: set[str], b: set[str], own: set[str]) -> int:
    """How much two units share: the shared content words that are not the
    act's or the album's own (every sentence about the record shares
    those) nor a name (_names_in), and 0 unless two words in all are
    shared."""
    both = a & b
    return len(both - own) if len(both) >= 2 else 0


def _best(words: set[str], units: list[set[str]], own: set[str]) -> int | None:
    """Index of the unit sharing the most words with `words` (_overlap),
    ties to the tighter unit; None when nothing matches."""
    best, key = None, (0, 0.0)
    for i, w in enumerate(units):
        n = _overlap(words, w, own)
        if n and (n, n / max(1, len(w))) > key:
            best, key = i, (n, n / max(1, len(w)))
    return best


#: words a negation's scope shares with any sentence: modals and fillers
_WEAK_TEXT = "would could should must shall will may might also still even ever yet well much"


def _denied(clause: str, words: set[str], own: set[str],
            titles: frozenset[str] | set[str]) -> set[str]:
    """What of `words` the clause negates: the shared words of what its
    negation governs (what follows the negation; the whole clause when
    nothing does). "recorded it without a producer" negates the producer, not
    the recording: a telling of the recording alone drops nothing."""
    import story_prep
    m = _negation(clause, titles)
    if m is None:
        return set()
    weak = own | story_prep.content_words(_WEAK_TEXT)
    scope = story_prep.content_words(clause[m.end():]) - weak
    return (scope or story_prep.content_words(clause) - weak) & words


def _denies(clause: str, words: set[str], own: set[str],
            titles: frozenset[str] | set[str]) -> bool:
    return bool(_denied(clause, words, own, titles))


def citation(document: str, passage: str, support: str
             ) -> tuple[list[str], list[int]]:
    """(problems, the passage's sentence indices). The passage must be a run
    of WHOLE consecutive sentences of the document and every support
    sentence a whole sentence of it -- never a fragment, which can cut away
    a negation, an attribution or the album it is about (B2). What a
    sentence is, is story_prep.sentences (D1: an abbreviation, an initial or
    a quotation no longer ends one)."""
    import story_prep
    doc = story_prep.sentences(document)
    want = _flat(passage)
    run: list[int] = []
    for i in range(len(doc)):
        acc, j = doc[i], i
        while acc != want and j + 1 < len(doc) and want.startswith(acc + " " + doc[j + 1]):
            j += 1
            acc = acc + " " + doc[j]
        if acc == want:
            run = list(range(i, j + 1))
            break
    problems = [] if run else ["passage_not_whole_sentences"]
    if any(s not in doc for s in story_prep.sentences(support)):
        problems.append("support_not_whole_sentences")
    return problems, run


def fidelity(telling: str, document: str, cited: list[int], act: str,
             album: str = "") -> list[str]:
    """Codes for every way the telling departs from its complete Music
    Assistant description; [] when it is true to it. `cited`: the indices
    of the document's sentences the source cites (passage and support).

    Each telling sentence, and each of its clauses, RETELLS one description
    sentence: its best match -- an uncited one only when the telling carries
    words no cited sentence has (otherwise the cited text already says it).
    Polarity and near-misses are compared with the clauses of the sentences
    it retells, never with the whole description.

      uncited_sentence    the telling carries what only an uncited sentence says
      context_not_cited   a sentence beside a retold one that qualifies it (a
                          short "Or so they say.", a "But ..."/"however", a
                          denial or doubt about it, a negation of what it
                          says, or a fragment an unknown abbreviation left
                          before it) is not cited
      context_dropped     ... or is cited but its qualification is not kept
      dropped_negation    what the description negates, told without it
      added_negation      a clause the description affirms, told negated
      dropped_hedge       a reported claim (who says so, how sure) told as fact
      dropped_approximation  "about 40" told as "40"
      dropped_almost      "almost broke up" told as "broke up"
      ordinal_not_in_source:<w>  a record's "debut", "third", "final" the
                          cited text lacks"""
    import story_prep
    act_words = story_prep.content_words(act)

    def cw(text: str) -> set[str]:
        # "the band" and the act's name are one participant
        words = story_prep.content_words(text)
        if words & act_words or _ACT_REFERENCE.search(text):
            words = words | {_ACT}
        return words
    doc = [_plain(s) for s in story_prep.sentences(document)]
    tell = [_plain(s) for s in story_prep.sentences(telling)] or [_plain(telling)]
    titles = _titles(doc + tell, _plain(act), _plain(album))
    own = act_words | {_ACT} | cw(album) | _names_in(doc + tell)
    meta = story_prep.content_words(_META_TEXT)
    dwords = [cw(s) for s in doc]
    twords = [cw(s) for s in tell]
    cited_set = {i for i in cited if 0 <= i < len(doc)}
    cited_words = set().union(*(dwords[i] for i in cited_set))
    only_cited = [w if i in cited_set else set() for i, w in enumerate(dwords)]
    out: list[str] = []

    def add(code: str) -> None:
        if code not in out:
            out.append(code)

    def retells(words: set[str]) -> tuple[int | None, bool]:
        best = _best(words, dwords, own)
        if best is None or best in cited_set:
            return best, False
        if (words & dwords[best]) - own - cited_words:
            return best, True
        return _best(words, only_cited, own), False

    # which description sentences each telling sentence retells: the match
    # for the sentence and for each of its clauses (one telling sentence
    # often joins two of the description's)
    told_by: list[set[int]] = []
    uncited = False
    for k, w in enumerate(twords):
        told: set[int] = set()
        for unit in [w] + [cw(c) for c in _clauses(tell[k])]:
            d, novel = retells(unit)
            if d is not None:
                told.add(d)
                uncited |= novel
        told_by.append(told)
        hedged = any(_hedge(tell[i], titles, _HEDGE_TELLING) for i in (k - 1, k, k + 1)
                     if 0 <= i < len(tell))
        for d in told:
            if _hedge(doc[d], titles) and not hedged:
                add("dropped_hedge")
            for m in _APPROX.finditer(doc[d]):
                n = m.group(1).lower()
                if re.search(rf"\b{re.escape(n)}\b", tell[k], re.I) and not any(
                        t.group(1).lower() == n for t in _APPROX_TELLING.finditer(tell[k])):
                    add("dropped_approximation")
    retold = set().union(*told_by)
    if uncited:
        add("uncited_sentence")
    # clause by clause, against the clauses of the sentences it retells: the
    # same polarity and the same near-miss (every clause sharing two words
    # beyond names: one clause often joins two)
    dcl, dsent = [], []
    for si, sent in enumerate(doc):
        for c in _clauses(sent):
            dcl.append(c)
            dsent.append(si)
    dclw = [cw(c) for c in dcl]
    for k, s in enumerate(tell):
        mine = [dclw[i] if dsent[i] in told_by[k] else set() for i in range(len(dcl))]
        for c in _clauses(s):
            w = cw(c)
            near = [i for i, dw in enumerate(mine) if _overlap(w, dw, own)]
            if not near:
                continue
            strong = [i for i in near if _overlap(w, mine[i], own) >= 2]

            def said(flagged) -> set[str]:
                # what the best clause NOT flagged already says: a verbatim
                # affirmative clause explains its own words; a join of two
                # ("toured the coast and played it live") does not
                j = _best(w, [m if not flagged(i) else set() for i, m in enumerate(mine)], own)
                return mine[j] if j is not None else set()
            neg_t = _negated(c, titles)
            if not neg_t and not _NEGATIVE_MEANING.search(c):
                have = said(lambda i: _negated(dcl[i], titles))
                if any(_denied(dcl[i], w, own, titles) - have for i in strong):
                    add("dropped_negation")
            elif neg_t and not any(_negated(doc[dsent[i]], titles) or
                                   _NEGATIVE_MEANING.search(doc[dsent[i]]) for i in near):
                # an added negation: no sentence it retells negates at all
                add("added_negation")
            if not _ALMOST_TELLING.search(c):
                have = said(lambda i: bool(_ALMOST.search(dcl[i])))
                if any(_ALMOST.search(dcl[i]) and (w & mine[i]) - own - have
                       for i in {_best(w, mine, own), *strong} - {None}):
                    add("dropped_almost")

    def qualifies(q: int, d: int) -> bool:
        """Does sentence q, beside retold sentence d, qualify it?"""
        if not (_negated(doc[q], titles) or _hedge(doc[q], titles)):
            return False
        if q == d + 1 and len(doc[q].split()) <= _SHORT_QUALIFIER_WORDS and \
                not dwords[q] - dwords[d] - own - meta:
            return True                    # "Or so they say."
        if q == d + 1 and ((_QUALIFIES_PREVIOUS.search(doc[q]) and (dwords[q] & dwords[d]) - own)
                           or (_CONTRAST.search(doc[q]) and _overlap(dwords[q], dwords[d], own) >= 2)):
            return True                    # "But the band later said ..."
        if q == d - 1 and len(doc[q].split()) <= _FRAGMENT_WORDS and _FRAGMENT.search(doc[q]):
            return True                    # "According to Supt." (D1)
        if _overlap(dwords[q], dwords[d], own) < 2:
            return False
        if _hedge(doc[q], titles, _RETRACTION):
            return True                    # "The band later denied recording it there."
        # a negation of what d says: governing two of its words ("None of
        # the lighthouse recordings made the album"), not one shared word
        # of a different fact ("... has none of the songs of their first tour")
        return any(_overlap(cw(c), dwords[d], own) >= 2 and
                   len(_denied(c, dwords[d], own, titles)) >= 2 for c in _clauses(doc[q]))

    # a qualifier beside a retold sentence travels with it
    whole = " ".join(tell)
    for d in sorted(retold):
        for q in (d - 1, d + 1):
            if q < 0 or q >= len(doc) or q in retold or not qualifies(q, d):
                continue
            if q not in cited_set:
                add("context_not_cited")
                continue
            neg_q, hedge_q = _negated(doc[q], titles), _hedge(doc[q], titles)
            if len(doc[q].split()) <= _SHORT_QUALIFIER_WORDS:
                kept = [whole]
            else:
                kept = [tell[k] for k, w in enumerate(twords) if (w & dwords[q]) - own]
            if not any((neg_q and (_negated(t, titles) or _NEGATIVE_MEANING.search(t)))
                       or (hedge_q and _hedge(t, titles, _HEDGE_TELLING)) for t in kept):
                add("context_dropped")
    # which record it was, and in what order
    cited_tokens = set(re.findall(r"[a-z0-9]+", " ".join(doc[i] for i in cited_set).lower()))
    for m in _ORDINAL_USE.finditer(whole):
        w = next(g for g in m.groups() if g).lower()
        if not (_ORDINALS[_ORDINAL_KEY.get(w, w)] & cited_tokens):
            add(f"ordinal_not_in_source:{w}")
    return out


def _check_insert(sid: str, row: dict[str, Any], memory: dj_memory.DJMemory,
                  earlier: list[tuple[str, str, str]]) -> tuple[list[str], dict[str, Any] | None]:
    """(problems, the insert ready for dj_memory.insert_reviewed_story) for
    one `insert` row. `earlier`: (story_id, act, telling) of the inserts
    already accepted from this document, for the duplicate checks."""
    import story_complement
    import story_prep
    ins = row.get("insert")
    if not isinstance(ins, dict):
        return [f"bad_insert:{sid}"], None
    if row.get("correction") is not None:
        return [f"correction_on_insert:{sid}"], None
    src = ins.get("source")
    if not isinstance(src, dict):
        return [f"bad_source:{sid}"], None
    kind = src.get("kind")
    fields = _source_fields()
    if kind not in fields:
        return [f"unsupported_source_kind:{sid}"], None
    telling = ins.get("telling")
    artist = str(ins.get("artist") or "").strip()
    album = str(src.get("album") or "").strip()
    problems: list[str] = []
    if not isinstance(telling, str) or not telling.strip() or telling != telling.strip():
        return [f"telling_not_exact:{sid}"], None
    if ins.get("kind", story_prep.KIND_STORY) != story_prep.KIND_STORY:
        problems.append(f"kind_not_on_air:{sid}")
    required = [("artist", artist), ("provider", str(src.get("provider") or "").strip()),
                ("ref", str(src.get("ref") or "").strip()),
                ("passage", str(src.get("passage") or "").strip())]
    if kind == dj_memory.SOURCE_ALBUM:
        required.insert(1, ("album", album))
    elif album:
        problems.append(f"album_on_artist_source:{sid}")
    for key, val in required:
        if not val:
            problems.append(f"missing_{key}:{sid}")
    if src.get("field") != fields[kind]:
        problems.append(f"bad_source_field:{sid}")
    if problems:
        return problems, None
    if dj_memory.telling_sha256(telling) != str(row.get("telling_sha256") or "").lower():
        problems.append(f"telling_hash_mismatch:{sid}")
    want = dj_memory.imported_story_id(kind, artist, album, telling)
    if sid != want:
        problems.append(f"story_id_mismatch:{sid}:{want}")
    elif memory._c.execute("SELECT 1 FROM stories WHERE story_id=?", (sid,)).fetchone():
        problems.append(f"story_exists:{sid}")
    # provenance: the exact text, cut from the exact document in whole
    # sentences (B2: a fragment can cut away a negation or an attribution)
    document = src.get("document")
    passage, support = str(src["passage"]), str(src.get("support") or "")
    cited: list[int] | None = None
    run: list[int] = []
    if not isinstance(document, str) or not document.strip():
        problems.append(f"missing_document:{sid}")
    elif hashlib.sha256(document.encode("utf-8")).hexdigest() != \
            str(src.get("document_sha256") or "").lower():
        problems.append(f"document_hash_mismatch:{sid}")
    else:
        whole = _flat(document)
        verbatim = True
        for part, label in ((passage, "passage"), (support, "support")):
            if any(_flat(s) not in whole for s in story_prep.sentences(part)):
                problems.append(f"{label}_not_in_document:{sid}")
                verbatim = False
        if verbatim:
            bad, run = citation(document, passage, support)
            problems.extend(f"{b}:{sid}" for b in bad)
            if not bad:
                doc = story_prep.sentences(document)
                cited = sorted(set(run) | {doc.index(s) for s in story_prep.sentences(support)})
    given = ins.get("sentences")
    if run and given is not None and given != run:
        problems.append(f"sentences_mismatch:{sid}")
    source = {"kind": kind, "provider": str(src["provider"]),
              "field": str(src["field"]), "ref": str(src["ref"]), "artist": artist,
              "artist_mbid": str(src.get("artist_mbid") or ""), "album": album,
              "album_mbid": str(src.get("album_mbid") or ""),
              "document_sha256": str(src.get("document_sha256") or "").lower(),
              "passage": passage, "support": support}
    if dj_memory.source_sha256(source) != str(src.get("source_sha256") or "").lower():
        problems.append(f"source_hash_mismatch:{sid}")
    # the album context the listener needs
    if kind == dj_memory.SOURCE_ALBUM:
        if not names_album(passage + " " + support, album):
            problems.append(f"album_title_not_in_source:{sid}")
        if not names_album(telling, album):
            problems.append(f"album_not_named:{sid}")
    # true to its source, as every break will check it ...
    sentences = run
    why = _verify(artist, story_prep.KIND_STORY, telling, sentences, passage, support)
    if why:
        problems.append(f"refused:{sid}:{why[0]}")
    # ... and to its COMPLETE description, which only an insert has in hand
    if cited is not None:
        problems.extend(f"unfaithful:{sid}:{code}"
                        for code in fidelity(telling, document, cited, artist, album))
    surprise = ins.get("surprise")
    surprise = max(1, min(5, int(surprise))) if isinstance(surprise, int) else 3
    flags = story_prep.selection_flags({"telling": telling, "kind": story_prep.KIND_STORY,
                                        "surprise": surprise})
    if flags["sombre"]:
        problems.append(f"sombre:{sid}")
    screen = story_complement.editorial_screen(telling)
    if screen:
        problems.append(f"editorial:{sid}:{screen}")
    # no second id for a fact the station already holds (any source, any status)
    key = dj_memory.norm(telling)
    act = dj_memory.norm(artist)
    stored = [(r[0], artist, r[1]) for r in memory._c.execute(
        "SELECT story_id, telling FROM stories WHERE artist_norm=?", (act,))]
    for other, label in ((stored, "stored"), (
            [e for e in earlier if dj_memory.norm(e[1]) == act], "in_document")):
        for osid, _a, otell in other:
            if dj_memory.norm(otell) == key:
                problems.append(f"duplicate_telling_{label}:{sid}:{osid}")
            elif story_complement.retells(telling, otell, artist):
                problems.append(f"retells_{label}:{sid}:{osid}")
    if problems:
        return problems, None
    return [], {"story": {"story_id": sid, "artist": artist, "kind": story_prep.KIND_STORY,
                          "telling": telling, "sentences": sentences,
                          "hook": str(ins.get("hook") or "")[:80], "surprise": surprise,
                          **flags},
                "source": source, "source_sha256": dj_memory.source_sha256(source)}


def _check(ledger: dict[str, Any], memory: dj_memory.DJMemory
           ) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """check()'s answer, and the inserts it accepted, ready to store."""
    problems: list[str] = []
    if not isinstance(ledger, dict):
        return {"ok": False, "problems": ["not_an_object"], "verdicts": {}}, {}
    lid = str(ledger.get("ledger") or "").strip()
    if not lid:
        problems.append("no_ledger_id")
    here = memory.corpus_fingerprint()
    if lid and _already_applied(ledger, memory, here):
        return {"ok": True, "problems": [], "verdicts": {}, "corrections": 0,
                "inserts": 0, "ledger": lid, "corpus": here,
                "already_applied": True}, {}
    auth = ledger.get("authorization")
    if auth is not None and (not isinstance(auth, dict)
                             or auth.get("scope") not in AUTHORIZATION_SCOPES
                             or not str(auth.get("by") or "").strip()):
        problems.append("bad_authorization")
    reviewed = ledger.get("reviewed_corpus") or {}
    if reviewed.get("sha256") != here["sha256"] or reviewed.get("count") != here["count"]:
        problems.append(f"corpus_mismatch: reviewed {reviewed.get('count')}/"
                        f"{str(reviewed.get('sha256'))[:12]}, here {here['count']}/"
                        f"{here['sha256'][:12]}")
    rows = ledger.get("stories")
    if not isinstance(rows, list) or not rows:
        problems.append("no_stories")
        rows = []
    seen: set[str] = set()
    verdicts: dict[str, int] = {}
    corrections = 0
    inserts: dict[str, dict[str, Any]] = {}
    earlier: list[tuple[str, str, str]] = []
    projected = memory.corpus_lines()
    for i, row in enumerate(rows):
        row = {} if row is None else row
        if not isinstance(row, dict):
            problems.append(f"bad_row:{i}")
            continue
        sid = str(row.get("story_id") or "")
        verdict = row.get("verdict")
        if sid in seen:
            problems.append(f"duplicate:{sid}")
        seen.add(sid)
        if verdict not in dj_memory.VERDICTS:
            problems.append(f"bad_verdict:{i}")
            continue
        verdicts[verdict] = verdicts.get(verdict, 0) + 1
        if row.get("insert") is not None:
            bad, ready = _check_insert(sid, row, memory, earlier)
            problems.extend(bad)
            if ready is not None:
                inserts[sid] = ready
                earlier.append((sid, ready["story"]["artist"], ready["story"]["telling"]))
                projected[sid] = dj_memory.corpus_line(sid, ready["story"]["telling"],
                                                       ready["source_sha256"])
            continue
        stored = memory._c.execute("SELECT telling FROM stories WHERE story_id=?",
                                   (sid,)).fetchone()
        if stored is None:
            problems.append(f"unknown_story:{sid}")
            continue
        if dj_memory.telling_sha256(stored[0]) != str(row.get("telling_sha256") or "").lower():
            problems.append(f"telling_changed:{sid}")
            continue
        src = memory.source_of(sid) or {}
        if dj_memory.binds_source(src):
            # a verdict on an imported story binds the source it reviewed
            stated = str(row.get("source_sha256") or "").lower()
            if not stated:
                problems.append(f"source_hash_required:{sid}")
                continue
            if stated != dj_memory.stored_source_sha256(src):
                problems.append(f"source_changed:{sid}")
                continue
        if row.get("correction") is not None:
            bad = _check_correction(sid, row, memory, stored[0])
            problems.extend(bad)
            corrections += not bad
            if not bad and sid in projected:
                projected[sid] = dj_memory.corpus_line(
                    sid, str(row["correction"]["telling"]).strip(),
                    dj_memory.stored_source_sha256(src)
                    if dj_memory.binds_source(src) else None)
    after = dj_memory.fingerprint_of(projected, here["kinds"])
    if "expected_corpus_after" in ledger:
        exp = ledger["expected_corpus_after"]
        exp = exp if isinstance(exp, dict) else {}
        if exp.get("sha256") != after["sha256"] or exp.get("count") != after["count"]:
            problems.append(f"corpus_after_mismatch: expected {exp.get('count')}/"
                            f"{str(exp.get('sha256'))[:12]}, projected {after['count']}/"
                            f"{after['sha256'][:12]}")
    return {"ok": not problems, "problems": problems, "verdicts": verdicts,
            "corrections": corrections, "inserts": len(inserts), "ledger": lid,
            "corpus": here, "corpus_after_projected": after}, inserts


def check(ledger: dict[str, Any], memory: dj_memory.DJMemory) -> dict[str, Any]:
    """{ok, problems, verdicts, corrections, inserts, corpus_after_projected}:
    every reason the ledger cannot be applied. A document already applied to
    this memory, with the corpus unchanged since, is ok with
    `already_applied` (applying it is a no-op). Nothing in the answer
    carries a telling or source text."""
    return _check(ledger, memory)[0]


def apply(ledger: dict[str, Any], memory: dj_memory.DJMemory,
          now: float | None = None) -> dict[str, Any]:
    """check(), then record every insert, correction and verdict in ONE
    transaction -- or nothing at all. An insert stores the story and its
    source first and a correction replaces the stored telling first, so the
    verdict binds to the text (and, for an album source, the source) as it
    is stored."""
    res, inserts = _check(ledger, memory)
    if not res["ok"]:
        return {**res, "applied": 0}
    if res.get("already_applied"):
        return {**res, "applied": 0}
    now = float(now if now is not None else time.time())
    applied = corrected = inserted = 0
    try:
        for row in ledger["stories"]:
            sid, h = row["story_id"], row["telling_sha256"]
            source_hash = row.get("source_sha256")
            if sid in inserts:
                ready = inserts[sid]
                why = memory.insert_reviewed_story(ready["story"], ready["source"],
                                                   ledger=res["ledger"], now=now, commit=False)
                if why:               # cannot happen after check(); never silent
                    raise RuntimeError(f"{sid}: insert {why}")
                source_hash = ready["source_sha256"]
                inserted += 1
            corr = row.get("correction")
            if corr is not None:
                why = memory.correct_telling(sid, h, corr["telling"], res["ledger"],
                                             str(corr.get("why") or row.get("note") or ""),
                                             now=now, commit=False)
                if why:               # cannot happen after check(); never silent
                    raise RuntimeError(f"{sid}: correction {why}")
                h = dj_memory.telling_sha256(corr["telling"].strip())
                corrected += 1
            why = memory.record_approval(sid, row["verdict"], h, res["ledger"],
                                         row.get("note") or "", now=now, commit=False,
                                         source_hash=source_hash)
            if why:                   # cannot happen after check(); never silent
                raise RuntimeError(f"{sid}: {why}")
            applied += 1
        after = memory.corpus_fingerprint()     # read inside the transaction
        if after != res["corpus_after_projected"]:
            # check() and apply() disagree: write nothing
            raise RuntimeError(f"corpus after {after['sha256'][:12]} is not the projected "
                               f"{res['corpus_after_projected']['sha256'][:12]}")
    except BaseException:
        memory._c.rollback()
        raise
    memory._c.commit()
    memory.note_ledger(res["ledger"], document_sha256(ledger), res["corpus"]["sha256"],
                       after["sha256"], ledger.get("authorization"), applied, corrected,
                       now=now, inserted=inserted)
    return {**res, "applied": applied, "corrected": corrected, "inserted": inserted,
            "corpus_after": after}


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[0] not in ("check", "apply"):
        print(__doc__.strip().splitlines()[-4], file=sys.stderr)
        return 2
    ledger = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
    mem_path = argv[argv.index("--memory") + 1] if "--memory" in argv else None
    if mem_path is None:
        import story_job
        mem_path = str(story_job.memory_path())
    if not Path(mem_path).is_file():
        print(f"no DJ memory at {mem_path}", file=sys.stderr)
        return 2
    memory = dj_memory.DJMemory(mem_path)
    try:
        res = (apply if argv[0] == "apply" else check)(ledger, memory)
    finally:
        memory.close()
    print(json.dumps(res, indent=1, sort_keys=True))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
