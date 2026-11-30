"""Grounding: which Music Assistant sentences may air, in what shape.

The rule that keeps this safe:
**facts are never written, only selected.** A fact on air is one MA
description sentence, edited only by a closed list of recorded deletions
and substitutions (`shape`), then re-checked against its source
(`verify_shaped`).

What a deterministic screen can and cannot do. It rejects sentences whose
*form* is a known hazard: review voice, critic opinion, puffery, stale
tense, unanchored chronology, unresolvable pronouns, world-first records,
legacy and causal claims, sombre or private material, broken text. It
also rejects whole descriptions that are not about the item they are
attached to, and claims two MA texts disagree on. It does NOT verify that
a plain historical statement is true: MA's text can be wrong and still
pass. Every aired fact therefore carries its exact source sentence and
description hash, so a bad sentence is one hash away from being withdrawn.

Pure: no database, clock, network or model."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable

from .text import TRUNCATED, cap, fold, mentions, sentences, words

# ---------------------------------------------------------------------------
# Subjects
# ---------------------------------------------------------------------------

_GROUP_WORDS = re.compile(r"\b(band|group|duo|trio|quartet|quintet|ensemble|orchestra|collective|brothers|sisters)\b",
                          re.I)


@dataclass
class Subject:
    """What one description is about. `kind` is 'album', 'artist' or 'track'."""
    kind: str
    name: str            # album title, track title, or artist name
    artist: str
    group: bool = False
    pronoun: str | None = None   # 'he' / 'she' when the artist text uses one consistently

    def pronoun_forms(self) -> tuple[str, ...]:
        return {"he": ("he", "his", "him"), "she": ("she", "her", "hers")}.get(self.pronoun or "", ())


def describe_subject(kind: str, name: str, artist: str, artist_text: str | None,
                     entity_type: str | None = None) -> Subject:
    """Group-or-person and the pronoun, decided from MA's own data only."""
    first = (sentences(artist_text) or [""])[0]
    group = ((entity_type or "").lower() in ("group", "band", "orchestra", "choir")
             or bool(_GROUP_WORDS.search(first)))
    low = f" {fold(artist_text)} "
    he = low.count(" he ") + low.count(" his ")
    she = low.count(" she ") + low.count(" her ")
    pronoun = None
    if not group and max(he, she) >= 3 and min(he, she) * 4 <= max(he, she):
        pronoun = "he" if he > she else "she"
    return Subject(kind, name, artist, group, pronoun)


# ---------------------------------------------------------------------------
# Description-level checks: is this text about this item at all?
# ---------------------------------------------------------------------------

_REVIEW = re.compile(r"\b(I|I'm|I've|me|my|we|our|you|you're|your|we should|one longs|one can tell|hard to deny|"
                     r"can't deny|undoubtedly|charming|bland|masterpiece|gem|stunning|lazy|brilliant|sloppy|"
                     r"hackneyed|forgettable|undisputed|must have|a blast|arguably|is not a great departure|"
                     r"no exception|strange beast|incredibly|ambitious|sophomore effort|showcas\w+|remarkabl\w+|"
                     r"impressive|superb|excellent|terrific|mediocre|tedious|dull|lifeless|captivating|compelling|"
                     r"gorgeous|haunting|catchy|infectious|soaring|finds \w+ \w+ing)\b")
_QUOTE = re.compile(r"[\"“]([^\"”]*)[\"”]")
_NOT_MUSIC = re.compile(r"^[^.]{0,120}?\b(is|was|are|were) (a|an|the) [^.]{0,60}?\b(city|town|village|county|river|"
                        r"mountain|island|footballer|soccer player|basketball player|politician|novel|film|"
                        r"television series|tv series|video game|company|corporation|brand|species|genus|"
                        r"ship|newspaper|magazine)\b", re.I)
_MUSIC_ROLE = re.compile(r"\b(band|group|duo|trio|quartet|singer|rapper|musician|artist|singer-songwriter|"
                         r"songwriter|player|guitarist|pianist|ensemble|act|producer|DJ|composer|saxophonist|"
                         r"trumpeter|collective|orchestra|vocalist|drummer|bassist|album|record|EP|song|single)\b",
                         re.I)
_BY_OTHER = re.compile(r"\b(?:album|EP|record|LP|compilation|release) (?:\w+ ){0,3}?by (?:the )?"
                       r"(?:[a-z-]+ ){0,4}([A-Z][\w'’.&-]*(?: [A-Z&][\w'’.&-]*){0,4})")


def review_document(text: str) -> bool:
    """A whole description that is review prose, not encyclopedic text."""
    sents = sentences(text)
    first = " ".join(sents[:2])
    body = _QUOTE.sub(" ", " ".join(sents))
    encyclopedic = re.search(r"\b(is|was|are|were) (the|a|an|one) ", first, re.I)
    return not encyclopedic and len(_REVIEW.findall(body)) >= 2


def _name_forms(name: str) -> list[str]:
    n = fold(name)
    out = [n]
    if n.startswith("the "):
        out.append(n[4:])
    return [x for x in out if x]


def description_problem(kind: str, name: str, artist: str, text: str | None) -> str | None:
    """Why a whole description may not be used for this item, or None.

    MA attaches descriptions by name match (Wikipedia lead, TheAudioDB),
    so a homonym can carry another act's biography, and a generic album
    title ("Greatest Hits") another act's record. A description that does
    not identify its own subject is dropped whole, and the station talks
    about something it can identify instead."""
    if not (text or "").strip():
        return "empty"
    if review_document(text or ""):
        return "review_prose"
    sents = sentences(text)
    if not sents:
        return "empty"
    first = sents[0]
    head = " ".join(sents[:2])
    if _NOT_MUSIC.search(first) and not _MUSIC_ROLE.search(first):
        return "not_music_entity"
    if kind == "artist":
        if any(f" {f} " in f" {fold(first)} " for f in _name_forms(artist)):
            return None
        # a person introduced by full legal name ("Alanis Nadine Morissette"):
        # the first and last of the stage name, in order, in the first sentence
        parts = fold(artist).split()
        if len(parts) >= 2 and len(parts[-1]) >= 4 and re.search(
                rf"\b{re.escape(parts[0])}\b(?: \w+){{0,2}} {re.escape(parts[-1])}\b", fold(first)):
            return None
        # a biography that opens on the surname ("DiFranco was born in
        # Buffalo") and names the full stage name further on
        if len(parts) >= 2 and len(parts[-1]) >= 5 and f" {parts[-1]} " in f" {fold(first)} " \
                and f" {fold(artist)} " in f" {fold(' '.join(sents[:4]))} ":
            return None
        return "identity_mismatch"
    # album / track: the description must name its own artist somewhere,
    # and must not open by crediting the record to somebody else
    names_artist = any(f" {f} " in f" {fold(text)} " for f in _name_forms(artist))
    m = _BY_OTHER.search(head)
    if m and not mentions(head, artist):
        other = m.group(1)
        if fold(other) and fold(other) not in fold(artist) and fold(artist) not in fold(other):
            return "credited_to_other_artist"
    if not names_artist:
        return "artist_not_named"
    if kind == "album" and not any(f" {f} " in f" {fold(text)} " for f in _name_forms(name)) \
            and not re.search(r"\b(the|this) (album|record|EP|LP)\b", text or "", re.I):
        return "album_not_named"
    return None


# ---------------------------------------------------------------------------
# Sentence screen: reason codes; any code = never airs
# ---------------------------------------------------------------------------

_MOJIBAKE = re.compile(r"Ã|â€|Â|�")
_CITE = re.compile(r"\[(citation needed|who\?|according to whom\?|dubious|clarification needed)[^\]]*\]", re.I)
_STALE = re.compile(r"\b(will (be|embark|release|tour|feature)|scheduled (for|to)|is set to|upcoming|forthcoming|"
                    r"is expected to|are expected to|to date|currently|recently|this year|next year|to this day|"
                    r"their current|his current|her current|still|latest|most recent|so far|ongoing|"
                    r"as of( \w+)?( \d{1,2},?)? \d{4}|remains?|nowadays|at present|in recent years|"
                    r"(has|have) continued|continues to|continue to)\b", re.I)
#: present-perfect exact counts go stale ("They have released five EPs");
#: lower bounds ("more than 1,600", "at least 1 million") do not.
_STALE_COUNT = re.compile(r"\b(has|have) (released|sold|won|recorded|issued|played|made|put out)\b"
                          r"(?!.*\b(more than|over|at least)\b)", re.I)
_SOMBRE = re.compile(r"\b(died|dies|death|deaths|dead|overdose\w*|suicide|cancer|rehab\w*|addict\w*|heroin|"
                     r"psychiatric|killed|murder\w*|funeral|memorial|the late|passed away|terminal|illness|abuse\w*|"
                     r"leuk(a)?emia|hospital\w*|tumou?r|stroke|coma|accident\w*|arrest\w*|prison|jail\w*|"
                     r"sentenced|assault\w*|rape\w*|shooting|nude|obese|drug use|depression|grief|mourn\w*)\b",
                     re.I)
_PRIVATE = re.compile(r"\b(ex-?girlfriend|girlfriend|ex-?wife|ex-?husband|boyfriend|divorce\w*|affair)\b", re.I)
_HEDGE = re.compile(r"\b(reportedly|apparently|allegedly|rumou?r(ed|s)?|supposedly|speculat\w*|alleg\w*|"
                    r"(is|was|were|are) (said|thought|believed|rumou?red) to|thought to have|believed to|"
                    r"may have|might have|probably|likely|perhaps|controvers\w*)\b", re.I)
_PROFANE = re.compile(r"(fuck|shit|cunt|bitch|nigg|whore|slut|pussy|asshole|bastard|\bcock\b|\bdick\b)", re.I)
#: puffery and critic opinion said as fact ("one of the most influential
#: bands", "hailed as a classic")
_EVALUATIVE = re.compile(r"\b(regarded as|considered (one|to be|the|among|a|an)|one of the (most|greatest|best|finest)|"
                         r"most (influential|important|successful|acclaimed|celebrated|popular)|critically acclaimed|"
                         r"widely acclaimed|legendary|iconic|dominant|seminal|landmark|greatest|genius|of all time|"
                         r"extensive body|body of work|described as|described (it|them|him|her|the album|the record) as|"
                         r"mixed reviews|positive reviews|negative reviews|favou?rable reviews|"
                         r"critical(ly)? (acclaim|reception|response|praise|success)|received (praise|acclaim)|"
                         r"critics|reviewers|panned|critici[sz]ed|well received|poorly received|"
                         r"(is|are|was|were) known for|(is|are|was|were) famous for|staples?|hailed|lauded|praised|"
                         r"acclaim\w*|classic|cult (following|classic|favou?rite|status)|fan favou?rite|beloved|"
                         r"revered|renowned|masterpiece|magnum opus|definitive|quintessential|highly regarded|"
                         r"ground-?breaking|innovative|influential|underrated|overrated|signature (song|sound|style)|"
                         r"trademark|hallmark|virtuos\w+|prolific|notabl[ey]|critical and commercial|"
                         r"(substantial|considerable|great|huge|massive|enormous|major|widespread|immense) "
                         r"(commercial |critical |mainstream )?(success|acclaim|popularity))\b", re.I)
#: an opinion attributed to a critic or publication is still an opinion
_CRITIC = re.compile(r"\b(AllMusic|Rolling Stone|Pitchfork|NME|Spin|Kerrang!?|Q magazine|Mojo|Uncut|"
                     r"The Guardian|The New York Times|critic\w*|reviewer\w*|journalist\w*|writer)\b"
                     r"[^.]{0,80}?\b(called|referred to|described|wrote|said|praised|named|declared|deemed|"
                     r"considered|labell?ed|dubbed)\b", re.I)
#: superlatives and verdicts, judged only inside quotation marks
_QUOTE_OPINION = re.compile(r"\b(best|finest|greatest|most|biggest|favou?rite|perfect|triumph|classic|essential|"
                            r"worst|genius|brilliant|beautiful|great)\b", re.I)
#: characterisations of how the music sounds (MA's or a critic's ear, not
#: a fact the listener can check)
_SOUND = re.compile(r"\b(heavier|darker|lighter|softer|mellower|harsher|rawer|grittier|"
                    r"more (mature|melodic|aggressive|polished|experimental|accessible|commercial|personal|"
                    r"introspective|upbeat|stripped)|less (aggressive|polished|commercial)|gritty|lush|"
                    r"introspective|melanchol\w+|brooding|moody|aggressive|atmospheric|"
                    r"energetic|emotional|anthemic|hypnotic|dreamy|ethereal)\b", re.I)
#: "the first Welsh brass band to play in Greenland": world-first and
#: world-only records outside the chart/award record book. MA's own texts
#: disagreed on exactly this (an album text and its act's biography).
_PRECEDENCE = re.compile(r"\b(the|one of the|among the) (first|only|last|earliest) (?:(?:[A-Z][\w-]*|[a-z][\w-]*) ){0,4}?"
                         r"(band|group|artist|act|musician|rapper|singer|performer|woman|man|person|bands|groups|"
                         r"artists|acts|musicians|rappers|singers|performers|women|men|people|album|record)s? "
                         r"(ever )?to\b")
_RECORD_BOOK = re.compile(r"\b(billboard|chart\w*|number[- ]one|number \d+|hot 100|grammy|award\w*|oscar|"
                          r"certified|platinum|diamond|gold|views|streams|debut(ed)? at|top (ten|\d+)|uk singles)\b",
                          re.I)
#: legacy and influence claims: interpretation, never a checkable event
_LEGACY = re.compile(r"\b(help(ed|s|ing)? (to )?(define|shape|pioneer|populari[sz]e|launch|establish|create|bring|"
                     r"usher|spark|start|invent|birth|develop)|paved? the way|paving the way|influenced (a|an|the|"
                     r"many|countless|generations?|numerous)|inspired (a|an|many|countless|generations?|numerous)|"
                     r"responsible for (the|popularizing|popularising)|credited (with|as)|pioneer\w*|spawn\w*|"
                     r"ushered|revolutioni[sz]\w+|changed the (face|sound|course)|set the (standard|template|tone))\b",
                     re.I)
#: interpretive causal links (MA's text asserting why something happened)
_CAUSAL = re.compile(r"\b(led to|leading to|lead to|resulted in|resulting in|as a result|thanks to|owing to|"
                     r"prompt(ed|ing)|contributed to|sparked|fuel(l)?ed|which helped|helping (to )?make|"
                     r"in turn|consequently|therefore|hence)\b", re.I)
#: stated reasons: kept, but flagged so selection prefers plain events
_REASON = re.compile(r"\b(because|due to|in response to|in order to)\b", re.I)
#: words that point at context the listener did not hear ("was then mixed",
#: "again worked with", "two years later"); "the latter of which" points
#: inside the sentence
_CONTEXT = re.compile(r"\b(then|again|the latter(?! of which)|the former|the following (year|month|week|day|album|"
                      r"tour|spring|summer|autumn|fall|winter)|that year|the same year|"
                      r"the next (year|month|day|album)|the previous (year|month|album)|this time|afterwards|"
                      r"thereafter|as well|also|later|earlier|previously|prior to (this|that)|at the time|"
                      r"at that time|by then|by that time|by this time|shortly (after|before|thereafter)|"
                      r"soon after|once again|in the meantime|that same|"
                      r"the same (accolades|awards?|honou?rs|year|month|day|label|producer|studio|team))\b", re.I)
#: membership and line-up said in the present perfect goes stale
_STALE_STATE = re.compile(r"\b((has|have) been (a |an )?(member|part|signed|based|active|working|touring)|"
                          r"consists? of|comprises?|(is|are) composed of|(is|are) made up of|line-?up (is|consists)|"
                          r"tours|performs|lives|resides|is married|are married|is signed|are signed|records for|"
                          r"works with|hosts|no longer|since been|on the list of|is number \w+ on)\b",
                          re.I)
#: "5tory", "Ænema 2": letters fused to digits read badly on any engine
_TTS_HOSTILE = re.compile(r"\b(?!\d+(st|nd|rd|th|s)\b)\w*\d+[A-Za-z]+\w*\b")
_WIKI = re.compile(r"\b(this article|see also|disambiguation|wikipedia)\b", re.I)
_NON_LATIN = re.compile(r"[^\u0000-ɏḀ-ỿ -⁯₠-⃏℀-⅏]")
_NUMTOK = re.compile(r"\b\d[\d,.]*\b")
_YEAR = re.compile(r"\b(1[89]\d\d|20\d\d)\b")
_MARKER = re.compile(r"^(However|Nevertheless|Meanwhile|Additionally|In addition|Furthermore|Moreover|Ultimately|"
                     r"Eventually|Subsequently),\s+")
_MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"

#: openers whose referent cannot be resolved from the subject alone
_LEAD_UNRESOLVABLE = re.compile(r"^[\"“]?(this|that|these|those|which|but|then|both|the (song|track|single|video|"
                                r"title|latter|former|concert|tour|label|producer|film|book|show|series|"
                                r"lyrics?|cover|artwork|remix|ep)|after (that|this)|also|later|"
                                r"instead|there)\b", re.I)
LEAD_ALBUM = re.compile(r"^(It|Its|The album|The record|This album|The LP)\b")
LEAD_TRACK = re.compile(r"^(It|Its|The song|The track|The single)\b")
LEAD_GROUP = re.compile(r"^(They|Their|The band|The group|The duo|The trio|The quartet)\b")
LEAD_PERSON = re.compile(r"^(He|She|His|Her)\b")
#: a previous sentence that introduces another singular thing "It" could mean
_OTHER_THING = re.compile(r"[\"“]|\b(single|song|track|EP|video|tour|film|book|label|remix|compilation|"
                          r"previous album|follow-up|debut album|first album)\b", re.I)
_PRON_PERSON = re.compile(r"\b(he|him|his|she|her|hers)\b")
_ROLE_NAME = re.compile(r"\b(drummer|guitarist|singer|vocalist|bassist|producer|frontman|frontwoman|keyboardist|"
                        r"member|engineer|manager|keyboard player|songwriter|rapper|saxophonist|pianist|violinist)"
                        r" ([A-Z][\w'’.-]+)")


def _referent(body: str, prev: list[str], subj: Subject) -> str | None:
    """(None = no referent opener) | 'ok' | 'unresolved'. The opener is
    accepted only when the sentence before it is still about the subject."""
    last = prev[-1] if prev else ""
    if _LEAD_UNRESOLVABLE.search(body):
        return "unresolved"
    if subj.kind == "track" and LEAD_TRACK.search(body):
        if not prev:
            return "unresolved"
        about = mentions(last, subj.name) or re.search(r"\b(the song|the track|the single|it)\b", last, re.I)
        return "ok" if about and not re.search(r"\b(album|EP|record|video|tour)\b", last, re.I) else "unresolved"
    if LEAD_ALBUM.search(body):
        if subj.kind != "album" or not prev:
            return "unresolved"
        about = mentions(last, subj.name) or re.search(r"\b(the album|it)\b", last, re.I)
        return "ok" if about and not _OTHER_THING.search(last) else "unresolved"
    if LEAD_GROUP.search(body):
        if subj.kind != "artist" or not subj.group or not prev:
            return "unresolved"
        return "ok" if (mentions(last, subj.artist) or LEAD_GROUP.search(last)) else "unresolved"
    if LEAD_PERSON.search(body):
        if subj.kind != "artist" or subj.group or not subj.pronoun:
            return "unresolved"
        if body.split()[0].lower() not in subj.pronoun_forms():
            return "unresolved"
        for p in reversed(prev[-3:]):       # chain back to a sentence that names them
            head = p.split(",")[0]
            if mentions(head, subj.artist) or surname_hit(head, subj):
                return "ok"
            if p.split()[0].lower() not in subj.pronoun_forms():
                return "unresolved"
        return "unresolved"
    return None


FULLNAME = re.compile(r"\b([A-Z][\w'’.-]+(?: [A-Z][\w'’.-]+)+)")
_NOT_NAME_START = {"The", "In", "On", "At", "A", "An", "After", "Before", "During", "His", "Her", "Their", "Its",
                   "This", "That", "When", "While", "Since", "As", "By", "For", "From", "With", "And", "But", "It",
                   "They", "He", "She", "Following", "Despite", "Although", "Upon", "Of", "To", "Grammy", "Billboard"}
_MONTH_SET = set(_MONTHS.split("|"))


def _surnames(prev: list[str], subj: Subject) -> dict[str, str | None]:
    """surname -> the one full name it belongs to in this description
    (None when two people share it, so it cannot be expanded)."""
    own = set(fold(f"{subj.name} {subj.artist}").split())
    out: dict[str, str | None] = {}
    for p in prev:
        for full in FULLNAME.findall(p):
            parts = full.split()
            if parts[0] in _NOT_NAME_START or parts[-1] in _MONTH_SET or len(parts) > 4:
                continue
            last = re.sub(r"(['’]s)$", "", parts[-1].strip(".,"))
            if len(last) < 3 or fold(last) in own:
                continue
            full = " ".join(parts[:-1] + [last])
            out[last] = full if out.get(last, full) == full else None
    return out


def _standalone(s: str, last: str) -> int | None:
    """Index of the first token that is `last` used as a person's surname:
    no capitalised word either side of it (so "Stone Ashby" is not
    "Rolling Stone"), not after an article, and not opening a phrase like
    "Rock and Roll" ("the Rock and Roll Hall of Fame" is not Bob Rock)."""
    toks = s.split()
    for i, t in enumerate(toks):
        if re.sub(r"(['’]s)?[.,;:]*$", "", t) != last:
            continue
        before = i > 0 and toks[i - 1][:1].isupper() and not toks[i - 1].endswith((",", ".", ";"))
        after = i + 1 < len(toks) and toks[i + 1][:1].isupper() and not t.endswith((",", ".", ";"))
        article = i > 0 and toks[i - 1].lower() in ("the", "a", "an")
        phrase = (i + 2 < len(toks) and toks[i + 1].lower() in ("and", "&", "'n'", "n'", "'n")
                  and toks[i + 2][:1].isupper())
        if not before and not after and not article and not phrase:
            return i
    return None


def _partial_name(s: str, prev: list[str], subj: Subject) -> bool:
    """A surname shared by two people met earlier ("mixed by Ames" when
    Wendell and Clara Ames both appear). Unique ones are expanded by
    `shape` instead."""
    for last, full in _surnames(prev, subj).items():
        if full is None and _standalone(s, last) is not None:
            return True
    return False


def surname_hit(s: str, subj: Subject) -> bool:
    parts = fold(subj.artist).split()
    return (subj.kind == "artist" and not subj.group and len(parts) >= 2 and len(parts[-1]) >= 4
            and f" {parts[-1]} " in f" {fold(s)} ")


def _ambiguous_pronoun(s: str, subj: Subject) -> bool:
    """A he/she/his/her inside the sentence with nobody it can mean: no
    person named earlier in the same sentence, and the subject is a band,
    a record, or a person of the other pronoun. ("After the sessions,
    drummer Jay Ziskrout left and was replaced by his friend" is fine.)"""
    own = {fold(subj.artist), fold(subj.name)}
    for m in _PRON_PERSON.finditer(s):
        if m.start() == 0:
            continue                  # a lead pronoun is _referent's business
        before = s[:m.start()]
        people = [n for n in FULLNAME.findall(before)
                  if n.split()[0] not in _NOT_NAME_START and fold(n) not in own
                  and not any(fold(n) in o or o in fold(n) for o in own if o)]
        people += [n for _r, n in _ROLE_NAME.findall(before)]
        if people:
            continue
        if subj.kind == "artist" and not subj.group and subj.pronoun and m.group(1) in subj.pronoun_forms():
            continue
        return True
    return False


def screen(sentence: str, prev: list[str], subj: Subject, ref_year: int | None = None) -> list[str]:
    """Reasons this sentence may not air (empty = eligible). `prev` is the
    description's earlier sentences; `ref_year` (the current year, when
    known) rejects sentences about years that have not happened yet."""
    s, why = sentence, []
    masked = _QUOTE.sub(" ", s)
    for name in (subj.name, subj.artist):     # "I and Love and You" is a title, not review voice
        if name:
            masked = re.sub(re.escape(name), " ", masked, flags=re.I)
    if _MOJIBAKE.search(s): why.append("mojibake")
    if TRUNCATED.search(s): why.append("truncated")
    if s.count('"') % 2 or s.count("“") != s.count("”") or re.search(r'^[^"“]*[.!?]["”]$', s):
        why.append("unbalanced_quote")        # a review excerpt whose opening quote is elsewhere
    if _CITE.search(s): why.append("citation_flag")
    if _NON_LATIN.search(s): why.append("non_latin_script")
    if _WIKI.search(s): why.append("wiki_meta")
    if _REVIEW.search(masked): why.append("review_voice")
    if _STALE.search(masked) or _STALE_COUNT.search(masked): why.append("stale_tense")
    if ref_year and any(int(y) > ref_year for y in _YEAR.findall(s)): why.append("stale_tense")
    if _SOMBRE.search(s): why.append("sombre")
    if _PRIVATE.search(s): why.append("private_life")
    if _HEDGE.search(masked): why.append("hedge_or_rumour")
    if _EVALUATIVE.search(masked): why.append("evaluative")
    if _CRITIC.search(s): why.append("critic_opinion")
    quoted = " ".join(_QUOTE.findall(s))
    if quoted and (_EVALUATIVE.search(quoted) or _REVIEW.search(quoted) or _QUOTE_OPINION.search(quoted)) and \
            not any(fold(q) in (fold(subj.name), fold(subj.artist)) for q in _QUOTE.findall(s)):
        why.append("evaluative")                # the opinion is inside the quotation marks
    if _SOUND.search(masked): why.append("sound_judgement")
    if _PRECEDENCE.search(masked) and not _RECORD_BOOK.search(masked): why.append("historical_precedence")
    if _LEGACY.search(masked): why.append("legacy_claim")
    if _CAUSAL.search(masked): why.append("causal_claim")
    if _CONTEXT.search(masked): why.append("context_word")
    if _STALE_STATE.search(masked): why.append("stale_tense")
    if _TTS_HOSTILE.search(s) or re.search(r"@\w|[:;]-?[)(DP]|https?:|www\.|#[A-Za-z]", s): why.append("tts_hostile")
    if re.search(rf"\b(On|on|By|by) ({_MONTHS}) \d{{1,2}}(?!,? \d{{4}})\b", s):
        why.append("context_word")            # a day with no year: "On August 23, ..."
    if _partial_name(s, prev, subj): why.append("partial_name")
    if _ambiguous_pronoun(_MARKER.sub("", s), subj): why.append("ambiguous_pronoun")
    if _PROFANE.search(s): why.append("explicit")
    if any(len(words(q)) > 12 for q in _QUOTE.findall(s)): why.append("long_quote")
    if len(_QUOTE.findall(s)) >= 4 or masked.count(",") >= 4: why.append("list")
    if len(_NUMTOK.findall(re.sub(r"\([^()]*\)", "", s))) > 3: why.append("number_dense")
    body = _MARKER.sub("", s)
    ref = _referent(body, prev, subj)
    if ref == "unresolved":
        why.append("unresolved_referent")
    elif ref is None and not (mentions(s, subj.name) or mentions(s, subj.artist) or surname_hit(s, subj)):
        why.append("off_subject")
    return sorted(set(why))


def soft_flags(sentence: str) -> list[str]:
    """Not reasons to refuse, but reasons to prefer something else."""
    out = []
    if _REASON.search(sentence):
        out.append("stated_reason")
    return out


# ---------------------------------------------------------------------------
# Shape: the ONLY edits a source sentence may receive, each one recorded
# ---------------------------------------------------------------------------

_NATION = (r"(?:American|English|British|Scottish|Welsh|Irish|Canadian|Australian|Swedish|Norwegian|Danish|"
           r"Icelandic|Finnish|German|French|Dutch|Belgian|Italian|Spanish|Mexican|Brazilian|Cuban|Jamaican|"
           r"Japanese|South Korean|Korean|Nigerian|Malian|Senegalese|Beninese|Cape Verdean|Colombian|Argentine|"
           r"New Zealand|Puerto Rican)")
_ROLE = (r"(?:band|group|duo|trio|quartet|act|musician|singer|singer-songwriter|songwriter|rapper|artist|DJ|"
         r"producer|outfit|ensemble|guitarist|pianist|saxophonist|trumpeter|composer|bandleader|vocalist|"
         r"supergroup|collective|player)")


@dataclass
class Shaped:
    text: str
    ops: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)            # spans deleted
    subs: list[tuple[str, str]] = field(default_factory=list)  # (source phrase, spoken phrase), first occurrence


def shape(sentence: str, subj: Subject, prev: list[str] | None = None) -> Shaped:
    out = Shaped(sentence)

    def edit(op: str, pattern: str, fn: Callable[[re.Match], tuple[str, str, tuple[str, str] | None]],
             count: int = 0) -> None:
        def sub(m: re.Match) -> str:
            new, gone, pair = fn(m)
            if gone:
                out.removed.append(gone)
            if pair:
                out.subs.append(pair)
            return new
        new_text = re.sub(pattern, sub, out.text, count=count)
        if new_text != out.text:
            out.ops.append(op)
            out.text = new_text

    drop = lambda m: ("", m.group(0), None)  # noqa: E731
    edit("strip_citation", r"\s*\[[^\]]*\]|\]", drop)
    edit("strip_parenthetical", r"\s*\([^()]*\)", drop)
    a = re.escape(subj.artist) if subj.artist else None
    if a:
        # "by (the) Canadian folk rock band The Harbor Lights" -> "by The Harbor Lights".
        # Only after a preposition and only with a nationality, so a verb
        # ("joined the band The Harbor Lights") can never be swallowed.
        edit("drop_descriptor",
             rf"\b(by|of|from|with|and) ((?:the |an? )?{_NATION}[ -](?:[a-z-]+ ){{0,3}}{_ROLE} )(?={a}\b)",
             lambda m: (m.group(1) + " ", m.group(2), None))
        edit("drop_descriptor", rf"(?<={a})(, (?:an?|the) {_NATION} (?:[a-z-]+ ){{0,3}}{_ROLE},)",
             lambda m: ("", m.group(1), None))
    edit("month_year", rf"\b(?:(on|in) )?({_MONTHS}) (\d{{1,2}})(?:st|nd|rd|th)?, (\d{{4}})",
         lambda m: ((f"in {m.group(2)} {m.group(4)}" if m.group(1) else f"{m.group(2)} {m.group(4)}"),
                    m.group(3), (f"{m.group(1)} {m.group(2)}", f"in {m.group(2)}") if m.group(1) else None))
    edit("month_year", rf"\b(?:(on|in) )?(\d{{1,2}}) ({_MONTHS}) (\d{{4}})",
         lambda m: ((f"in {m.group(3)} {m.group(4)}" if m.group(1) else f"{m.group(3)} {m.group(4)}"),
                    m.group(2), (f"{m.group(1)} {m.group(2)}", "in") if m.group(1) else None))
    edit("drop_discourse_marker", _MARKER.pattern, drop, count=1)
    edit("number_word", r"#(\d+)\b", lambda m: (f"number {m.group(1)}", "", (f"#{m.group(1)}", f"number {m.group(1)}")))
    edit("number_word", r"\bNo\.\s?(\d+)\b",
         lambda m: (f"number {m.group(1)}", "", (f"No. {m.group(1)}", f"number {m.group(1)}")))
    # a surname whose full name this description gave earlier, said in full
    full_here = {fold(m) for m in FULLNAME.findall(out.text)}
    for last, full in _surnames(prev or [], subj).items():
        if full and fold(full) not in full_here and _standalone(out.text, last) is not None:
            toks = out.text.split()
            i = _standalone(out.text, last)
            toks[i] = toks[i].replace(last, full, 1)
            out.text = " ".join(toks)
            out.subs.append((last, full))
            out.ops.append("expand_surname")
    t = out.text[:1].upper() + out.text[1:]
    if out.text != t:
        out.text = t
    # a referent opener the screen accepted becomes the subject's name
    name = subj.artist if subj.kind == "artist" else subj.name
    if subj.kind == "album" and fold(subj.name) == fold(subj.artist):
        name = f"the album {subj.name}"
    lead_re = {"album": LEAD_ALBUM, "track": LEAD_TRACK}.get(subj.kind) or (LEAD_GROUP if subj.group else LEAD_PERSON)
    lead = lead_re.match(out.text)
    if lead:
        old = lead.group(1)
        poss = old in ("Its", "Their", "His", "Her")
        if not poss and re.match(r"['’]s\b", out.text[len(old):]):
            old, poss = out.text[:len(old) + 2], True        # "The band's" -> "The Harbor Lights'"
        new = (f"{name}'" if name.endswith("s") else f"{name}'s") if poss else name
        out.text = cap(new) + out.text[len(old):]
        out.subs.append((old, new))
        out.ops.append("resolve_referent")
    t = re.sub(r"\s+([,.;:])", r"\1", re.sub(r"\s{2,}", " ", out.text)).strip()
    t = t.replace(" — ", ", ").replace("—", ", ").replace(" – ", ", ")
    if t and t[-1] not in ".!?\"”":
        t += "."
    out.text = cap(t)
    return out


_NEG = re.compile(r"\b(not|never|no|n't|without|neither|nor|none|nothing|failed|refused|unable)\b", re.I)


def _toks(s: str) -> list[str]:
    s = s.replace("’", "'").replace("—", " ").replace("–", " ")
    s = re.sub(r"(?<=\w)'s\b", " 's", s)           # a possessive is its own token
    s = re.sub(r"#(\d)", r"# \1", s)
    return [t for t in (re.sub(r"^[^\w#]+|[^\w#]+$", "", w).lower() for w in s.split()) if t]


def verify_shaped(shaped: Shaped, source: str) -> list[str]:
    """Independent re-check that `shape` only deleted recorded spans and made
    recorded substitutions. Empty list = the spoken fact IS the source."""
    src = _toks(source)
    for old, new in shaped.subs:            # apply each recorded substitution once
        o, n = _toks(old), _toks(new)
        for i in range(len(src) - len(o) + 1):
            if src[i:i + len(o)] == o:
                src[i:i + len(o)] = n
                break
        else:
            return [f"substitution_not_found:{old}"]
    out, problems, i, deleted = _toks(shaped.text), [], 0, []
    for w in out:
        while i < len(src) and src[i] != w:
            deleted.append(src[i])
            i += 1
        if i == len(src):
            return problems + [f"not_in_source:{w}"]
        i += 1
    deleted += src[i:]
    budget: dict[str, int] = {}
    for span in shaped.removed:
        for t in _toks(span):
            budget[t] = budget.get(t, 0) + 1
    for t in deleted:
        if budget.get(t, 0) <= 0:
            problems.append(f"unrecorded_deletion:{t}")
        else:
            budget[t] -= 1
    no_num = re.compile(r"\bNo\.\s?(?=\d)")                # "No. 1" is a number, not a negation
    if len(_NEG.findall(no_num.sub(" ", shaped.text))) != \
            len(_NEG.findall(no_num.sub(" ", re.sub(r"\([^()]*\)", "", source)))):
        problems.append("negation_changed")
    for n in _NUMTOK.findall(shaped.text):
        if n.strip(".,") not in source:
            problems.append(f"number_not_in_source:{n}")
    return problems


# ---------------------------------------------------------------------------
# Classify + score (selection order: recording circumstance and title stories first)
# ---------------------------------------------------------------------------

_IDENTITY = re.compile(r"\b(is|was) (the|a|an) (\w+[- ])?(\w+ )?(studio |full-length |live |compilation |debut |"
                       r"major-label |self-titled |eponymous |solo )*(album|ep|record|lp|release|compilation)\b", re.I)
CATEGORIES = [
    ("title", r"\b(named (after|for)|title (comes|came|was taken|refers)|takes its name|combination of the words|"
              r"name (comes|came|was)|titled after)\b", 9),
    ("recording", r"\b(recorded|recording|sessions?|studio|tapes?|demos?|mixed|engineer\w*|living room|bedroom|"
                  r"garage|basement|kitchen|apartment|naked)\b", 8),
    ("connection", r"\b(collaborat\w*|featur(ed|ing)|guest|duet|cover(ed)?|soundtrack|film|sampl\w*|tribute|"
                   r"opened for|toured with|alongside)\b", 7),
    ("chart", r"\b(billboard|charts?|chart(ed)?|number (one|two|\d+)|debuted|peaked|platinum|gold|sold|copies|"
              r"top (ten|five|\d+)|hit single)\b", 6),
    ("lineup", r"\b(joined|left the band|formed|founded|members?|drummer|bassist|guitarist|vocalist|keyboardist|"
               r"line-up|lineup|replaced|brothers|sisters|reunit\w*)\b", 6),
    ("award", r"\b(grammy|awards?|nominat\w*|won|inducted|hall of fame)\b", 5),
    ("direction", r"\b(sound|style|influenc\w*|elements of|experimental|departure|acoustic|electronic|genre|"
                  r"blend\w*|fus(ion|ed|ing))\b", 5),
    ("origin", r"\b(born|grew up|raised|based in|hometown|native)\b", 5),
    ("label", r"\b(label|signed|records? (company|deal)|independent\w*|self-released)\b", 4),
    ("production", r"\b(produced|producer)\b", 4),
    ("career", r"\b(tour\w*|concerts?|festival|headlin\w*|perform\w*|career)\b", 3),
]
NARRATIVE = re.compile(r"\b(originally|intended|instead|scrapped|abandon\w*|quit|sued|refus\w*|banned|"
                       r"secret|inspired by|wrote|bought|found|discovered|naked|nickname|first time|last time|"
                       r"only (time|song|album)|nearly|almost|tried to|replaced|stolen|lost|taxi|contest|"
                       r"accidentally|by chance|unlike)\b", re.I)
_IDENTITY_HOOK = re.compile(r"\b(debut|first|last|final|only|number (one|two|\d+)|billboard|chart|grammy|award|"
                            r"platinum|gold|recorded|produced by|follow-up)\b", re.I)
_ARTIST_IDENTITY = re.compile(r"^[^,]{2,60}? (is|are|was|were) (a|an|the) [^.]{0,80}?\b(band|group|duo|trio|quartet|"
                              r"singer|rapper|musician|artist|singer-songwriter|player|guitarist|pianist|ensemble|"
                              r"act|producer|DJ|composer|saxophonist|trumpeter|collective)\b")


#: "studio album" names a KIND of album, not where it was made: on its own
#: it is no recording story (observed: more than half of the aired
#: "recording" facts were "their second studio album" biography lines).
_STUDIO_ALBUM = re.compile(r"\bstudio (albums?|LPs?|records?)\b", re.I)
#: an album's place in a discography, however the sentence is built ("was
#: released as their second album", "the band's debut LP")
_ORDINAL_ALBUM = re.compile(r"\b(debut|first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|"
                            r"eleventh|twelfth|thirteenth|fourteenth|fifteenth|\d+(st|nd|rd|th)|final|last|"
                            r"latest)( \w+)?( studio| full-length| solo| live)? (album|LP|record)\b", re.I)


#: Industry bodies whose NAMES hold a category word (a recording industry
#: association that certified a record: that is a sales line, not a
#: recording story).
_BODIES = re.compile(r"\b(Recording Industry Association of America|Recording Academy|"
                     r"Country Music Association|Academy of Country Music)\b", re.I)
#: A release with nothing else said: when, and through which label.
_RELEASE_ONLY = re.compile(r"\b(was|were|is) (\w+ly |first |later )?(released|issued)\b", re.I)


def _masked(text: str, *names: str | None) -> str:
    """The sentence with its own subject's names and industry-body names
    blanked: a word inside a name is no evidence of what the sentence is
    about (an album called "Secret ..." is no secret; a band called "The ...
    Brothers" is no lineup)."""
    out = _BODIES.sub("the industry body", text)
    for n in sorted({n for n in names if n and len(n.strip()) >= 2}, key=len, reverse=True):
        out = re.sub(rf"(?<!\w){re.escape(n.strip())}(?!\w)", "Subject", out, flags=re.I)
    return out


def narrative(text: str, subject: str | None = None, artist: str | None = None) -> bool:
    """Does the sentence tell something that happened (the narrative markers),
    with the subject's own names left out of the evidence?"""
    return bool(NARRATIVE.search(_masked(text, subject, artist)))


def is_definition(text: str) -> bool:
    """"X is the third studio album by Y" / "Y is an American band": a
    definition sentence. Extraction keeps one only as a description's lead.
    This is exactly the identity test classify() made before 2026-11-09, so
    which sentences a sync keeps does not move when the ranking does."""
    return bool((_ARTIST_IDENTITY.search(text) or _IDENTITY.search(text)) and not NARRATIVE.search(text))


def classify(text: str, subject: str | None = None, artist: str | None = None) -> tuple[str, int]:
    """(category, base score) of one spoken fact, by what it says. The same
    function runs at sync (stored) and at read (host._to_fact), so a stored
    category never outlives a corrected rule. Pass the fact's subject and
    artist so their names are not read as content words."""
    probe = _masked(text, subject, artist)
    narr = NARRATIVE.search(probe)
    if _ARTIST_IDENTITY.search(probe) and not narr:
        return ("identity", 2)
    # The album-definition SHAPE is read on the sentence as written: masking
    # turns "the only <Artist> album on which ..." into a two-word slot the
    # pattern then fits (Lab T3). The names stay out of the narrative test.
    if _IDENTITY.search(text) and not narr:
        return ("identity", 3 if _IDENTITY_HOOK.search(probe) else 1)
    probe = _STUDIO_ALBUM.sub(lambda m: m.group(1), probe)
    for name, pat, score in CATEGORIES:
        if re.search(pat, probe, re.I):
            return (name, score)
    if (_ORDINAL_ALBUM.search(probe) or _RELEASE_ONLY.search(probe)) and not narr \
            and len(catalogue_residue(probe)) < RESIDUE_WORDS:
        # nothing but the album's number in the catalogue, or when and
        # through whom it came out: identity. A sentence that goes on to say
        # something (a plan for the record, a turn in the band's fortunes)
        # keeps its plain rank (Lab T3).
        return ("identity", 3 if _IDENTITY_HOOK.search(probe) else 1)
    return ("general", 2)


#: content words a release/ordinal line must say beyond its catalogue
#: scaffolding to be more than identity (Lab T3)
RESIDUE_WORDS = 2
_SCAFFOLD = frozenset((
    "a an the of in on at by to for from with through via and or as is are was were be been being its it "
    "their his her they them which that this these those who whom also both each then than after before "
    "since until up out into over under across later initially originally first eventually just "
    "album albums record records lp lps ep eps studio single singles lead release released releases "
    "re-released reissued issued issue label labels music entertainment material new full-length solo live "
    "debut final last latest follow-up follows followed following band group act year years month months "
    "week weeks day days decade decades early late mid "
    "one two three four five six seven eight nine ten eleven twelve twenty thirty hundred thousand million "
    "second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth").split())


def catalogue_residue(probe: str) -> list[str]:
    """The content words a (masked) sentence says beyond catalogue
    scaffolding: names, dates, numbers, ordinals, release and label words.
    A capitalised word counts as a name (the subject is already masked)."""
    t = _ORDINAL_ALBUM.sub(" ", probe)
    t = _RELEASE_ONLY.sub(" ", t)
    t = _NUMTOK.sub(" ", t)
    out = []
    for w in re.findall(r"[A-Za-z][A-Za-z'’-]*", t):
        w = re.sub(r"['’]s?$", "", w)
        if w[:1].isupper() or len(w) < 3 or w.lower() in _SCAFFOLD or w in _MONTH_SET:
            continue
        out.append(w.lower())
    return out


# ---------------------------------------------------------------------------
# Cross-source checks: claims two MA texts (or MA's own metadata) disagree on
# ---------------------------------------------------------------------------

_CLAIM_PATTERNS = [
    ("formed", re.compile(r"\b(formed|founded|got together)\b[^.]{0,40}?\bin (?:\w+ )?(1[89]\d\d|20\d\d)\b", re.I)),
    ("released", re.compile(r"\b(released|issued|came out)\b[^.]{0,30}?\b(?:in |on )?(?:(?:%s) )?(?:\d{1,2}, )?"
                            r"(1[89]\d\d|20\d\d)\b" % _MONTHS, re.I)),
    ("born", re.compile(r"\b(born)\b[^.]{0,40}?\b(1[89]\d\d|20\d\d)\b", re.I)),
]
_REISSUE = re.compile(r"\b(re-?issue\w*|re-?master\w*|re-?release\w*|anniversary|deluxe|expanded edition|"
                      r"vinyl|box set|demo|bootleg|single|ep|video|dvd)\b", re.I)


def year_claims(sentence: str) -> list[tuple[str, int]]:
    """(predicate, year) pairs a sentence states about its own subject.
    Sentences about reissues, singles or videos are left out: they state
    another release's year, not this record's."""
    if _REISSUE.search(sentence):
        return []
    out = []
    for pred, pat in _CLAIM_PATTERNS:
        for m in pat.finditer(sentence):
            out.append((pred, int(m.group(2))))
    return out


def claim_is_about_subject(sentence: str, pred: str, kind: str, name: str, artist: str) -> bool:
    """A year claim counts against this item only when the item is the
    sentence's subject: "<Album>/It/The album ... released in 1995", or
    "<Artist>/The band/They ... formed in 1990". "follows up Northern Static,
    which was released in 2009" is about another record."""
    s = _MARKER.sub("", sentence.strip())
    if pred == "released":
        if kind != "album":
            return kind == "artist"            # resolved per album at consolidation
        head = rf"^(?:{re.escape(name)}|It|The album|The record|The LP)\b"
    else:
        head = rf"^(?:(?:The )?{re.escape(artist)}|The band|The group|They|He|She)\b"
    m = re.match(head + r"(?P<mid>[^.]{0,90}?)\b(released|issued|came out|formed|founded|got together|born)\b", s,
                 re.I)
    return bool(m) and not re.search(r"\b(since|follow\w*|after|before|which|whose|previous|prior|than)\b",
                                     m.group("mid"), re.I)
