"""Everyday music nuggets: one approved sentence about the album or artist
on either side of a break, joined to the finished break by code.

The writer is never involved, for the reason dj_callback gives: any fact
the model can see is a fact the model can rewrite. The Lab's 2026-11-03
fidelity check measured it on the production writer and model -- asked to
paraphrase a fact, the production writer model changed its meaning in 30 % of drafts; asked to
copy it, it complied in 44 %; handed a placeholder to leave for code, it
restated the fact around the placeholder in 69 % and dropped the
placeholder in 20 %. So the nugget is chosen before the writer runs, never
shown to it, and inserted after the break has passed every check it would
have aired on. Then the WHOLE text is checked again; on any doubt the
break airs exactly as it would have without the nugget.

What a nugget is (the approved pack, `load_pack`):
  * one sentence, at most NUGGET_MAX_WORDS, that names its own subject
    (the album, the artist or the track it is about), so it can never be
    heard as a claim about a different song;
  * scoped: `album` (only beside a track the catalog places on that
    album, and never beside a demo, live take, remix or other variant),
    `artist`, or `track`;
  * sourced and approved: a Music Assistant description sentence is a
    CANDIDATE, not a fact. An entry airs only with an approval record
    naming who approved it and what corroborated it, and with the hash of
    the source text it was taken from;
  * re-screened here at load (`screen`), so a pack built with a looser
    rule still cannot air review voice, stale tense or a death.

Rest and cadence (`select`): a sentence rests NUGGET_SENTENCE_REST_DAYS,
an act NUGGET_ACT_REST_HOURS, no two nugget breaks in a row share a
category, and the station waits NUGGET_MIN_GAP_MINUTES between nuggets.

This module is pure policy over its arguments: no database, no clock, no
model. dj_engine supplies the pack, the ledger and the time."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import unicodedata
from datetime import datetime
from typing import Any

logger = logging.getLogger("musicbrain")

PACK_FORMAT = "parlorwave.music_nuggets.v1"

NUGGET_MAX_WORDS = 22
NUGGET_SENTENCE_REST_DAYS = 30.0
NUGGET_ACT_REST_HOURS = 3.0
NUGGET_MIN_GAP_MINUTES = 30.0

SCOPE_ALBUM = "album"
SCOPE_ARTIST = "artist"
SCOPE_TRACK = "track"
SCOPES = (SCOPE_ALBUM, SCOPE_ARTIST, SCOPE_TRACK)

ENDING = "ending"
NEXT = "next"

#: Selection order when several nuggets are eligible, from the audition's
#: blind scores (recording circumstance first, a bare session note last).
CATEGORY_ORDER = ("recording", "chart", "lineup", "direction", "award",
                  "label", "production", "career", "length")

# --- decision reasons (every decision leaves one) ---------------------------
SUPPRESS_NO_PACK = "no_pack"
SUPPRESS_NONE_AVAILABLE = "none_available"
SUPPRESS_CADENCE = "cadence"
SUPPRESS_RESTING = "resting"
SUPPRESS_NOT_ORDINARY = "not_ordinary_break"
SUPPRESS_SHARED_BREAK = "break_has_callback_or_announcement"
#: a featured story airs its approved telling and nothing else
SUPPRESS_STORY_BREAK = "story_break"

#: load_pack skip reasons for a second entry with an id or a sentence the
#: pack already holds: the rests are keyed on the id, so a duplicate
#: sentence under a new id would escape the 30-day rest
DUPLICATE_ID = "duplicate_id"
DUPLICATE_SENTENCE = "duplicate_sentence"

REFUSE_EMPTY = "no_writer_text"
REFUSE_RESTATED = "writer_already_said_it"
REFUSE_SIDE_UNNAMED = "side_not_named"
REFUSE_WOVEN = "ending_named_with_handoff"
REFUSE_HEARD_AS_SONG = "album_heard_as_song"
REFUSE_OVER_BUDGET = "over_budget"
REFUSE_GUARD = "guard"
REFUSE_OBLIGATION = "obligation_lost"
REFUSE_CLOCK = "clock_changed"
REFUSE_META = "internal_meta"
REFUSE_ERROR = "error"

# --- the extraction screen (N2) -----------------------------------------------
_REVIEW_VOICE_RE = re.compile(
    r"\b(?:i|i'm|i've|me|my|we|our|us|you can tell|you'll hear|one can|must have|"
    r"sloppy|a blast|masterpiece|underrated|overrated|brilliant|terrible|"
    r"awful|stunning|best|worst|greatest)\b", re.IGNORECASE)
_STALE_RE = re.compile(
    r"\b(?:upcoming|will be|is set for|is due|latest|most recent|currently|"
    r"to date|as of \d{4}|recently|this year|last year|next year)\b",
    re.IGNORECASE)
_SOMBRE_RE = re.compile(
    r"\b(?:died|dies|death|dead|overdose|suicide|drowned|illness|cancer|"
    r"murder|killed|tribute to the late|late (?:singer|guitarist|drummer|"
    r"bassist|frontman))\b", re.IGNORECASE)
_BROKEN_RE = re.compile(r"\[citation needed\]|\[\d+\]|Ã|â\u0080|�")
_QUOTE_RE = re.compile(r"[\"“]([^\"”]+)[\"”]")

#: A title carrying one of these is a variant, and an album sentence beside
#: it would describe a record the take may not be from (the audition's
#: "<title> demo" and "vocal idea" traps).
_VARIANT_RE = re.compile(
    r"\b(?:demo|live|alternate|alt\.? take|take \d+|remix|remixed|interview|"
    r"excerpt|vocal idea|instrumental|version|edit|bonus|acoustic|session|"
    r"rehearsal|mono|reprise)\b", re.IGNORECASE)

_SENTENCE_SPLIT_RE = re.compile(
    r"(?:(?<=[.!?…])|(?<=[.!?…]['\"’”]))\s+")


def _norm(text: str | None) -> str:
    t = unicodedata.normalize("NFKD", (text or "").replace("’", "'")
                              .replace("&", " and "))
    t = "".join(c for c in t if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", t.lower()).strip()


def _grams(text: str, n: int = 4, names: tuple[str, ...] = ()) -> set[str]:
    """Every n-word run, after the given names are reduced to one token
    each: two sentences that share only an invented band's name,
    "Order of the Paper Fox", have not said the same thing."""
    t = f" {_norm(text)} "
    for name in sorted({_norm(x) for x in names if _norm(x)}, key=len,
                       reverse=True):
        t = t.replace(f" {name} ", " § ")
    w = t.split()
    return {" ".join(w[i:i + n]) for i in range(len(w) - n + 1)}


def screen(sentence: str, names: tuple[str, ...] | list[str] = (),
           max_words: int = NUGGET_MAX_WORDS) -> str | None:
    """Why this sentence may not air as a nugget, or None. Deterministic;
    the same rule at pack build and at load. `names` (the subject's own
    artist, album and title) are masked first: an invented
    "Lukewarm at Best" is a title, not a value judgement, and "Vol. 7" does
    not end a sentence.
    music_talk_adapter applies the same screen, at talk length
    (`max_words`), to every Music Assistant sentence it airs."""
    s = (sentence or "").strip()
    if not s:
        return "empty"
    for n in sorted((n for n in names if n), key=len, reverse=True):
        s = re.sub(re.escape(n), "Name", s, flags=re.IGNORECASE)
    # a roman numeral after a capitalised word is a title, not "I"
    s = re.sub(r"(\b[A-Z][\w']*\s+)(?:I{1,3}|IV|VI{0,3})\b", r"\1Num", s)
    if len(s.split()) > max_words:
        return "too_long"
    if s[-1] not in ".!":
        return "unterminated"
    if _BROKEN_RE.search(s):
        return "broken_text"
    if _REVIEW_VOICE_RE.search(s):
        return "review_voice"
    if _STALE_RE.search(s):
        return "stale_tense"
    if _SOMBRE_RE.search(s):
        return "sombre"
    for q in _QUOTE_RE.findall(s):
        if len(q.split()) > 12:
            return "long_quote"
    if len(_SENTENCE_SPLIT_RE.split(s)) > 1:
        return "more_than_one_sentence"
    return None


#: Lower-case claim words a re-said fact keeps ("his top-ten album coming
#: up" re-said "didn't land his first top-ten album until 2006").
_CLAIM_WORDS_RE = re.compile(
    r"\btop[- ](?:ten|five|forty|twenty|\d+)\b|\bnumber one\b|\bgold\b|"
    r"\bplatinum\b|\bopening act\b|\bout of print\b|\bself-released\b|"
    r"\bnaked\b|\bre-recorded\b|\bpulled from\b", re.IGNORECASE)


def key_terms(entry: dict[str, Any]) -> set[str]:
    """The sentence's own claim words -- numbers and capitalised names that
    are not its subject's identity. A writer sentence that says one of
    them has already told (or bent) this fact."""
    ident = {_norm(entry.get(k)) for k in ("artist", "album", "title",
                                           "spoken_subject")}
    ident_words = {w for i in ident for w in i.split()}
    out: set[str] = set()
    for tok in re.findall(r"\b\d[\d,.]*\b|\b[A-Z][\w'’.-]+(?:\s+[A-Z][\w'’.-]+)*",
                          entry.get("sentence") or ""):
        n = _norm(re.sub(r"['\u2019]s$", "", tok))
        if not n or n in ident or all(w in ident_words for w in n.split()):
            continue
        if not tok[0].isdigit() and tok == (entry.get("sentence") or "").split()[0]:
            continue                       # the sentence's first word
        out.add(n)
    out.update(_norm(m) for m in _CLAIM_WORDS_RE.findall(entry.get("sentence") or ""))
    return out


def names_subject(entry: dict[str, Any]) -> bool:
    """The sentence names what it is about, so it cannot be heard as a
    claim about a neighbouring song."""
    s = _norm(entry.get("sentence"))
    scope = entry.get("scope")
    subject = entry.get({SCOPE_ALBUM: "album", SCOPE_ARTIST: "artist",
                         SCOPE_TRACK: "title"}.get(scope, ""))
    subj = _norm(subject)
    if not subj:
        return False
    if f" {subj} " in f" {s} ":
        return True
    # "Marrow Kite's Green Album" for an (invented) album catalogued as
    # "Marrow Kite (Green Album)"
    alias = _norm(entry.get("spoken_subject"))
    return bool(alias) and f" {alias} " in f" {s} "


def validate_entry(entry: dict[str, Any]) -> str | None:
    """Why this pack entry may not air, or None."""
    if entry.get("scope") not in SCOPES:
        return "bad_scope"
    if not _norm(entry.get("artist")):
        return "no_artist"
    if entry.get("scope") == SCOPE_ALBUM and not _norm(entry.get("album")):
        return "no_album"
    if entry.get("scope") == SCOPE_TRACK and not _norm(entry.get("title")):
        return "no_title"
    src = entry.get("source") or {}
    if not (src.get("kind") and src.get("text_sha256")):
        return "no_source"
    appr = entry.get("approval") or {}
    if not (appr.get("by") and appr.get("at") and appr.get("corroboration")):
        return "not_approved"
    why = screen(entry.get("sentence") or "",
                 [str(entry.get(k) or "") for k in
                  ("artist", "album", "title", "spoken_subject")])
    if why:
        return why
    if not names_subject(entry):
        return "subject_not_named"
    return None


def load_pack(path: str, expected_sha256: str | None = None
              ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """(airable entries, load report). A pack whose bytes do not match the
    pinned hash loads nothing; an entry that fails `validate_entry` is
    skipped and counted. Never raises."""
    report: dict[str, Any] = {"path": path, "loaded": 0, "skipped": {}}
    try:
        with open(path, "rb") as f:
            raw = f.read()
        sha = hashlib.sha256(raw).hexdigest()
        report["sha256"] = sha
        if expected_sha256 and sha != expected_sha256:
            report["refused"] = "sha256_mismatch"
            return [], report
        doc = json.loads(raw.decode("utf-8"))
        if doc.get("format") != PACK_FORMAT:
            report["refused"] = "format"
            return [], report
        out = []
        ids: set[str] = set()
        sentences: set[str] = set()
        for e in doc.get("nuggets") or []:
            why = validate_entry(e)
            if not why and str(e.get("id")) in ids:
                why = DUPLICATE_ID
            if not why and _norm(e.get("sentence")) in sentences:
                why = DUPLICATE_SENTENCE
            if why:
                report["skipped"][why] = report["skipped"].get(why, 0) + 1
                continue
            ids.add(str(e.get("id")))
            sentences.add(_norm(e.get("sentence")))
            out.append(e)
        report["loaded"] = len(out)
        return out, report
    except Exception as exc:  # noqa: BLE001 - no pack, no nuggets
        report["refused"] = f"unreadable: {type(exc).__name__}"
        return [], report


def _category_rank(cat: str | None) -> int:
    c = (cat or "").lower()
    for i, key in enumerate(CATEGORY_ORDER):
        if key in c:
            return i
    return len(CATEGORY_ORDER)


def matches(entry: dict[str, Any], artist: str, title: str,
            album: str | None, confirmed_album: str | None = None) -> bool:
    """Is this entry about the given track's act, album or title?

    An album entry needs more than the catalog's album TAG, which is wrong
    often enough to air falsehoods (a B-side tagged with a studio album it
    was never on, an album track tagged with the band's next record). It
    needs `confirmed_album` -- the studio album the
    Library Pack itself links this recording to (music_knowledge.match,
    album_source 'pack') -- or the title listed in the entry's own
    approved `tracks`. And a clean title: a demo, live take or remix may
    not be from the record described."""
    if _norm(entry.get("artist")) != _norm(artist) or not _norm(artist):
        return False
    scope = entry.get("scope")
    if scope == SCOPE_ARTIST:
        return True
    if scope == SCOPE_TRACK:
        return _norm(entry.get("title")) == _norm(title)
    if scope == SCOPE_ALBUM:
        if _VARIANT_RE.search(title or ""):
            return False
        want = _norm(entry.get("album"))
        listed = {_norm(t) for t in entry.get("tracks") or []}
        return bool(want) and (want == _norm(confirmed_album)
                               or (bool(_norm(title)) and _norm(title) in listed))
    return False


def _age_hours(stamp: Any, now: datetime) -> float | None:
    try:
        then = datetime.fromisoformat(str(stamp))
        if then.tzinfo is None and now.tzinfo is not None:
            then = then.replace(tzinfo=now.tzinfo)
        return (now - then).total_seconds() / 3600.0
    except Exception:  # noqa: BLE001
        return None


def _rests(rests: dict[str, Any] | None) -> tuple[float, float, float]:
    """(gap minutes, act rest hours, sentence rest days): each the larger
    of the configured value and the module minimum."""
    r = rests or {}

    def pick(key: str, floor: float) -> float:
        v = r.get(key)
        ok = isinstance(v, (int, float)) and not isinstance(v, bool)
        return max(float(v), floor) if ok else floor
    return (pick("gap_min", NUGGET_MIN_GAP_MINUTES),
            pick("act_rest_h", NUGGET_ACT_REST_HOURS),
            pick("fact_rest_d", NUGGET_SENTENCE_REST_DAYS))


def select(pack: list[dict[str, Any]] | None,
           sides: dict[str, tuple[str, str, str | None, str | None]],
           ledger: list[dict[str, Any]] | None,
           now: datetime, rests: dict[str, Any] | None = None
           ) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """(nugget or None, decision record). `sides` maps ENDING/NEXT to
    (artist, spoken title, catalog album, Pack-confirmed album); `ledger`
    lists earlier aired nuggets as {"id", "artist", "category", "at"},
    newest last. `rests` ({"gap_min", "act_rest_h", "fact_rest_d"}, from
    settings.dj_nuggets) may lengthen the spacing and rests, never
    shorten them below the module's minimums.
    (artist, title, album, confirmed_album): see `matches`."""
    decision: dict[str, Any] = {"considered": 0, "selected": False}
    gap_min, act_h, fact_d = _rests(rests)
    if not pack:
        return None, {**decision, "suppression_reason": SUPPRESS_NO_PACK}
    ledger = list(ledger or [])
    if ledger:
        gap = _age_hours(ledger[-1].get("at"), now)
        if gap is not None and gap * 60.0 < gap_min:
            return None, {**decision, "suppression_reason": SUPPRESS_CADENCE}
    last_cat = _category_rank(ledger[-1].get("category")) if ledger else None
    pool = []
    for about in (NEXT, ENDING):
        if about not in sides:
            continue
        artist, title, album, confirmed = (tuple(sides[about]) + (None,))[:4]
        for e in pack:
            if matches(e, artist, title, album, confirmed):
                pool.append((about, e))
    decision["considered"] = len(pool)
    if not pool:
        return None, {**decision, "suppression_reason": SUPPRESS_NONE_AVAILABLE}
    fresh = []
    for about, e in pool:
        resting = False
        for row in ledger:
            age = _age_hours(row.get("at"), now)
            if age is None:
                continue
            if row.get("id") == e.get("id") and age < fact_d * 24:
                resting = True
            if (_norm(row.get("artist")) == _norm(e.get("artist"))
                    and age < act_h):
                resting = True
        if last_cat is not None and _category_rank(e.get("category")) == last_cat \
                and last_cat < len(CATEGORY_ORDER):
            resting = True
        if not resting:
            fresh.append((about, e))
    if not fresh:
        return None, {**decision, "suppression_reason": SUPPRESS_RESTING}
    # next side first (it is what the listener is about to hear), then the
    # audition's category order, then the pack's own order
    fresh.sort(key=lambda p: (p[0] != NEXT, _category_rank(p[1].get("category"))))
    about, e = fresh[0]
    nugget = {"id": e.get("id"), "about": about, "scope": e.get("scope"),
              "sentence": e["sentence"].strip(), "artist": e.get("artist"),
              "album": e.get("album"), "title": e.get("title"),
              "category": e.get("category"), "key_terms": sorted(key_terms(e))}
    return nugget, {**decision, "selected": True, "id": e.get("id"),
                    "about": about, "scope": e.get("scope")}


# --- deterministic composition -------------------------------------------------

def _names(sentence: str, name: str | None) -> bool:
    import required_hosting
    return bool(name) and required_hosting.names_music(sentence, name)


def compose(nugget: dict[str, Any], writer_text: str,
            context: dict[str, Any] | None,
            max_words: int | None) -> tuple[str | None, dict[str, Any]]:
    """The finished break with the nugget as a sentence of its own, or
    (None, why). Placement: a NEXT nugget follows the last sentence that
    names the next track; an ENDING nugget follows the sentence that names
    the ending track, unless that same sentence already hands off to the
    next one (the nugget would then sound like it is about the next song).
    The writer's words are never edited. Never raises."""
    ctx = context or {}
    info: dict[str, Any] = {"id": nugget.get("id")}
    try:
        text = (writer_text or "").strip()
        sentence = (nugget.get("sentence") or "").strip()
        if not text or not sentence:
            return None, {**info, "refused": REFUSE_EMPTY}
        terms = set(nugget.get("key_terms") or [])
        low = f" {_norm(text)} "
        pre, post = ctx.get("pre_name"), ctx.get("post_name")
        names = tuple(str(nugget.get(k) or "") for k in
                      ("artist", "album", "title", "spoken_subject")) + tuple(
            x for n in (pre, post) if n for x in str(n).split(" - ", 1))
        if (_grams(sentence, names=names) & _grams(text, names=names)
                or any(f" {t} " in low for t in terms)):
            return None, {**info, "refused": REFUSE_RESTATED}
        parts = [p for p in _SENTENCE_SPLIT_RE.split(text) if p]
        side = post if nugget.get("about") == NEXT else pre
        title = side.split(" - ", 1)[1] if side and " - " in side else side
        if heard_as_song(nugget, title):
            return None, {**info, "refused": REFUSE_HEARD_AS_SONG}
        if nugget.get("about") == NEXT:
            idx = [i for i, p in enumerate(parts) if _names(p, post)]
            if not idx:
                return None, {**info, "refused": REFUSE_SIDE_UNNAMED}
            pos = idx[-1] + 1
        else:
            idx = [i for i, p in enumerate(parts) if _names(p, pre)]
            if not idx:
                return None, {**info, "refused": REFUSE_SIDE_UNNAMED}
            if _names(parts[idx[0]], post):
                return None, {**info, "refused": REFUSE_WOVEN}
            pos = idx[0] + 1
        before = parts[pos - 1]
        if before and before[-1] not in ".!?…'\"’”":
            parts[pos - 1] = before + "."
        parts.insert(pos, sentence)
        out = " ".join(parts)
        if max_words and len(out.split()) > int(max_words):
            return None, {**info, "refused": REFUSE_OVER_BUDGET}
        position = "end" if pos == len(parts) - 1 else f"after_sentence_{pos}"
        return out, {**info, "position": position}
    except Exception:  # noqa: BLE001
        logger.warning("nugget composition failed (break airs without it)",
                       exc_info=True)
        return None, {**info, "refused": REFUSE_ERROR}


def reattributes(text: str, nugget: dict[str, Any]) -> bool:
    """True when words OUTSIDE the nugget carry one of its claim words --
    the shape of every re-attribution the Lab saw, as in these invented
    examples ("his top-ten album coming up", "the Paper Larks snagged the
    award", "the Night Ferries were their opening act"): the claim re-said
    about something else. Composition
    already refuses a writer text with a claim word in it; this re-checks
    the final text, after every join."""
    rest = f" {_norm(text)} ".replace(
        f" {_norm(nugget.get('sentence'))} ", " § ")
    return any(f" {t} " in rest for t in nugget.get("key_terms") or [])


_ALBUM_WORD_RE = re.compile(r"\b(?:album|record|LP|debut|EP)\b", re.IGNORECASE)


def heard_as_song(nugget: dict[str, Any], title: str | None) -> bool:
    """An album nugget whose album shares its name with the song beside it
    (a title track) or with the act (a self-titled record) is heard as a
    claim about the song or the act unless it says it is an album."""
    if nugget.get("scope") != SCOPE_ALBUM:
        return False
    album = _norm(nugget.get("album"))
    if album not in (_norm(title), _norm(nugget.get("artist"))):
        return False
    return not _ALBUM_WORD_RE.search(nugget.get("sentence") or "")


def verify(composed: str, base: str, nugget: dict[str, Any],
           context: dict[str, Any] | None, flags: dict[str, Any] | None,
           max_words: int | None) -> str | None:
    """Why the composed break may not air, or None. The composed text must
    pass the authority guard (the nugget itself authorized as a span), owe
    nothing the base break had paid, state the same clock, and leak no
    internal label. Never raises: an error is a refusal."""
    try:
        import dj_context
        import required_hosting
        import writer_guard
        ctx = context or {}
        sentence = nugget.get("sentence") or ""
        if flags:
            spans = {**flags, "authorized_spans":
                     list(flags.get("authorized_spans") or []) + [sentence]}
            # The floor airs over a guard hit on its own closed templates
            # (dj_engine._deterministic_copy: "...from Cold Orchard" reads
            # as an album when the act has a self-titled record). That
            # override is for the template's words alone and must never
            # carry anything added to them: comparing only the category
            # would let a new hit of the SAME category ride on the old one.
            # So a nugget joins only text the guard passes, base and whole.
            cat = writer_guard.check(base, spans) or \
                writer_guard.check(composed, spans)
            if cat:
                return f"{REFUSE_GUARD}:{cat}"
        lost = set(required_hosting.unmet(composed, ctx, max_words)) - set(
            required_hosting.unmet(base, ctx, max_words))
        if lost:
            return f"{REFUSE_OBLIGATION}:{','.join(sorted(lost))}"
        if dj_context.spoken_clock(composed, ctx) != dj_context.spoken_clock(base, ctx):
            return REFUSE_CLOCK
        if required_hosting.internal_meta(composed) and not required_hosting.internal_meta(base):
            return REFUSE_META
        if reattributes(composed, nugget):
            return REFUSE_RESTATED
        return None
    except Exception:  # noqa: BLE001
        logger.warning("nugget verification failed (break airs without it)",
                       exc_info=True)
        return REFUSE_ERROR


def apply(nugget: dict[str, Any] | None, writer_text: str,
          context: dict[str, Any] | None, flags: dict[str, Any] | None,
          max_words: int | None) -> tuple[str, dict[str, Any]]:
    """(text to air, record). The composed break when every check passes,
    else the writer's text UNCHANGED -- which already passed everything it
    would have aired on. The nugget never costs a break."""
    if not nugget:
        return writer_text, {"applied": False}
    composed, info = compose(nugget, writer_text, context, max_words)
    if composed is None:
        return writer_text, {"applied": False, **info}
    why = verify(composed, writer_text, nugget, context, flags, max_words)
    if why:
        return writer_text, {"applied": False, **info, "refused": why}
    return composed, {"applied": True, **info}
