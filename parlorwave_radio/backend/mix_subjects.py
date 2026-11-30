"""What a listener's words NAME in this library: an artist, a genre, an era
or a theme -- and which library tracks belong to it.

Conversational Music Programming V2. "More Pearl Jam", "mix in some 90s
alternative", "less country", "pick a Christmas song": every one of these
names music, and this module says what that music is in the household's
own Music Assistant library, or that the library has none.

NO NEW KNOWLEDGE SOURCE, NO SECOND MATCHER. The reading is the Station
Programmer's (station_resolver): the same normalisation, the same
exact-artist -> MA genre (exact, then MA's own alias search) -> partial
artist -> broadened genre order, the same album-year eras, the same
stray-tag rule for genres, the same non-radio and duplicate-recording
filters. A station start and a mix therefore never disagree about what
"90s alternative" is. Christmas stays mix_directive's theme classifier,
byte for byte.

A genre MA folds into a parent ("grunge" -> Rock) or a genre the words
only contain ("classic rock" where the library has Rock) is NEVER used
silently: it comes back FOLDED, and the caller asks the listener first.

Two additions over the Station Programmer's order, both about how a name is
TYPED, never what it means: the same letters spaced or dotted differently
("pearljam", "REM" for R.E.M.) are that artist; and `suggest` names the one
artist or genre a misspelling is close to ("beetles"), for the caller to
ASK about -- it is never used without the listener's yes.

Reads only (ma_catalog's allowlist). Every MA call is injectable.
"""

from __future__ import annotations

import difflib
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

import ma_catalog
import mix_directive as MD
import station_resolver as SR

logger = logging.getLogger("musicbrain")

# --- subject kinds -------------------------------------------------------------

THEME, ARTIST, GENRE, ERA = "theme", "artist", "genre", "era"

OK, AMBIGUOUS, UNKNOWN, FOLDED, UNAVAILABLE = (
    "ok", "ambiguous", "unknown", "folded", "unavailable")

#: The shortest track a mix or a request puts in (mix_directive's rule: the
#: DJ break after a song under two minutes fails in practice).
MIN_TRACK_S = MD.MIN_TRACK_S


# --- the catalog ------------------------------------------------------------------

@dataclass
class Catalog:
    """One library read, shared by every subject of one request or tick."""
    snap: ma_catalog.Snapshot
    api_fn: Callable[[str, dict[str, Any]], Any] | None = None
    _playable: list[dict[str, Any]] | None = field(default=None, repr=False)
    _by_uri: dict[str, dict[str, Any]] | None = field(default=None, repr=False)

    @property
    def tracks(self) -> list[dict[str, Any]]:
        if self._playable is None:
            self._playable = [t for t in self.snap.tracks if t.get("playable", True)]
        return self._playable

    @property
    def by_uri(self) -> dict[str, dict[str, Any]]:
        if self._by_uri is None:
            self._by_uri = {t["uri"]: t for t in self.snap.tracks if t.get("uri")}
        return self._by_uri

    def artists(self) -> list[str]:
        return sorted({t["artist"] for t in self.tracks if t.get("artist")})

    def genre_uris(self, genre_id: str) -> set[str]:
        return ma_catalog.genre_track_uris(self.snap, genre_id, self.api_fn)


def load(api_fn=None) -> Catalog:
    """The library, from ma_catalog's shared snapshot (a full read is about
    a second in practice and is cached for SNAPSHOT_TTL_S). Raises
    ma_catalog.CatalogError."""
    snap, _cached = ma_catalog.snapshot(api_fn)
    return Catalog(snap=snap, api_fn=api_fn)


def catalog_from_tracks(tracks: Iterable[dict[str, Any]]) -> Catalog:
    """A catalog from a plain track list (a local catalog, or a test):
    those tracks, their artists, no genres."""
    rows = []
    for t in tracks or []:
        if not isinstance(t, dict) or not t.get("uri"):
            continue
        r = dict(t)
        r.setdefault("artist", str(r.get("artist") or ""))
        r.setdefault("artists", [r["artist"]] if r["artist"] else [])
        r.setdefault("playable", True)
        r.setdefault("title", str(r.get("title") or ""))
        rows.append(r)
    snap = ma_catalog.Snapshot(tracks=rows, artists=[], genres=[], fetched_at=0.0)
    return Catalog(snap=snap, api_fn=lambda c, a: [] if c.endswith("library_items") else {})


# --- naming ----------------------------------------------------------------------

def _era_short(era: dict[str, Any] | None) -> str:
    if not era:
        return ""
    start = int(era["start"])
    return f"{start % 100:02d}s" if 1900 <= start < 2000 else f"{start}s"


def _genre_word(name: str) -> str:
    """'Alternative' -> 'alternative'; 'R&B', 'EDM' kept as MA spells them."""
    return name if any(c.isupper() for c in name[1:]) else name.lower()


def label(subject: dict[str, Any]) -> str:
    """How the DJ names a subject: 'Pearl Jam', '90s alternative',
    '80s music', 'Christmas'."""
    kind = subject.get("kind")
    era = subject.get("era")
    if kind == THEME:
        return {"christmas": "Christmas"}.get(subject.get("theme"), str(subject.get("theme")))
    if kind == ARTIST:
        name = str(subject.get("artist") or "")
        if name.startswith("The ") and len(name) > 4:
            name = "the " + name[4:]           # "every fourth song will be the Beatles"
        return f"{name} from the {_era_short(era)}" if era else name
    if kind == GENRE:
        word = _genre_word(str(subject.get("genre") or ""))
        return f"{_era_short(era)} {word}".strip()
    if kind == ERA:
        return f"{_era_short(era)} music"
    return "that"


def mass(subject: dict[str, Any]) -> str:
    """The label as an amount: 'a little Beatles', 'more Beatles'."""
    name = label(subject)
    return name[4:] if subject.get("kind") == ARTIST and name.startswith("the ") else name


def cap(text: str) -> str:
    return text[:1].upper() + text[1:] if text else text


def short(subject: dict[str, Any]) -> str:
    """The label without the word 'music' ('80s' for an era), for phrases
    like 'a little less 80s'."""
    if subject.get("kind") == ERA:
        return _era_short(subject.get("era"))
    return label(subject)


def _subject(kind: str, key: str, **spec: Any) -> dict[str, Any]:
    s = {"kind": kind, "key": key, **{k: v for k, v in spec.items() if v is not None}}
    s["label"] = label(s)
    return s


def theme_subject(theme: str) -> dict[str, Any]:
    return _subject(THEME, f"theme:{theme}", theme=theme)


# --- resolution ---------------------------------------------------------------------

@dataclass
class Resolved:
    status: str                         # OK | AMBIGUOUS | UNKNOWN | FOLDED | UNAVAILABLE
    subject: dict[str, Any] | None = None
    candidates: list[str] = field(default_factory=list)
    asked: str = ""                     # the listener's words, cleaned
    note: str = ""                      # FOLDED: the parent genre's name


_FILLER_TAIL = ("music", "songs", "song", "tunes", "tracks", "stuff", "hits",
                "radio", "station", "track", "tune", "please", "too", "now")


def clean_phrase(text: str) -> str:
    """The music words of a phrase, without articles and trailing filler."""
    words = SR.norm(text).split()
    while words and words[0] in ("some", "any", "a", "an", "the", "of", "more",
                                 "little", "bit", "few", "lot", "lots"):
        words.pop(0)
    while words and words[-1] in _FILLER_TAIL:
        words.pop()
    return " ".join(words)


def resolve(text: str, cat: Catalog) -> Resolved:
    """What `text` names in this library. Never guesses: several artists is
    AMBIGUOUS, a genre MA only folds or a genre the words merely contain is
    FOLDED (ask first), nothing is UNKNOWN."""
    raw = str(text or "")
    theme = MD._theme_named(raw)
    if theme:
        return Resolved(OK, theme_subject(theme), asked=raw)
    era, rest = SR.parse_era(raw)
    desc = clean_phrase(SR._descriptor(rest))
    asked = clean_phrase(raw) or raw
    if not desc:
        if era:
            return Resolved(OK, _subject(ERA, f"era:{era['start']}", era=era), asked=asked)
        return Resolved(UNKNOWN, asked=asked)
    artists = cat.artists()
    artist, how, artist_cands = SR._match_artist(desc, artists)
    if how == "exact":
        return Resolved(OK, _artist(artist, era), asked=asked)
    same = _same_letters(desc, artists)
    if same is not None:
        return Resolved(OK, _artist(same, era), asked=asked)
    genres, ghow, genre_cands = SR._match_genre(desc, cat.snap, cat.api_fn)
    if ghow == "exact":
        return Resolved(OK, _genre(genres[0], era, ghow, desc), asked=asked)
    if ghow == "alias":
        g = genres[0]
        s = _genre(g, era, ghow, desc)
        if SR.norm(g["name"]) == desc:
            return Resolved(OK, s, asked=asked)
        return Resolved(FOLDED, s, asked=asked, note=g["name"])
    if artist is not None:                       # a unique partial name
        return Resolved(OK, _artist(artist, era), asked=asked)
    if ghow == "broadened":
        if artist_cands:
            return Resolved(AMBIGUOUS, candidates=artist_cands[:4], asked=asked)
        return Resolved(FOLDED, _genre(genres[0], era, ghow, desc), asked=asked,
                        note=genres[0]["name"])
    cands = artist_cands or genre_cands
    if cands:
        return Resolved(AMBIGUOUS, candidates=cands[:4], asked=asked)
    return Resolved(UNKNOWN, asked=asked)


def _squash(text: str) -> str:
    return SR.norm(text).replace(" ", "")


def _same_letters(desc: str, artists: list[str]) -> str | None:
    """The ONE artist whose name is these exact letters, spaced or dotted
    differently ("pearljam" -> Pearl Jam, "rem" -> R.E.M.)."""
    want = desc.replace(" ", "")
    if len(want) < 3:
        return None
    same = sorted({a for a in artists if _squash(a) == want})
    return same[0] if len(same) == 1 else None


def suggest(text: str, cat: Catalog) -> dict[str, Any] | None:
    """The one artist or genre a misspelt name is close to ("beetles" ->
    the Beatles), or None. A SUGGESTION for a question, never a match."""
    era, rest = SR.parse_era(str(text or ""))
    desc = clean_phrase(SR._descriptor(rest))
    if len(desc) < 4:
        return None
    names: dict[str, tuple[str, Any]] = {}
    for a in cat.artists():
        names.setdefault(SR.norm(a), ("artist", a))
    for g in cat.snap.genres:
        if g.get("tracks", 1) > 0:
            names.setdefault(SR.norm(g["name"]), ("genre", g))
    close = difflib.get_close_matches(desc, list(names), n=2, cutoff=0.8)
    if len(close) != 1:
        return None
    kind, what = names[close[0]]
    if kind == "artist":
        return _artist(what, era)
    return _genre(what, era, "suggested", desc)


def _artist(name: str, era: dict[str, Any] | None) -> dict[str, Any]:
    key = f"artist:{SR.norm(name)}" + (f"@{era['start']}" if era else "")
    return _subject(ARTIST, key, artist=name, era=era)


def _genre(g: dict[str, Any], era: dict[str, Any] | None, how: str,
           asked: str) -> dict[str, Any]:
    key = f"genre:{g['id']}" + (f"@{era['start']}" if era else "")
    return _subject(GENRE, key, genre_id=str(g["id"]), genre=g["name"], era=era,
                    match=how, asked=asked)


# --- pools and membership --------------------------------------------------------------

def _too_short(t: dict[str, Any]) -> bool:
    return MD._too_short(t.get("duration"))


def _radio(tracks: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    out = [t for t in tracks if not _too_short(t)
           and not SR._NON_RADIO.search(SR.norm(f"{t['title']} {t.get('version') or ''}"))]
    kept, _dupes = SR._dedupe(out)
    return kept


def _artist_matches(track_artist: Any, artists: Any, name: str) -> bool:
    want = SR.norm(name)
    names = [track_artist] + list(artists or [])
    return any(SR.norm(n) == want for n in names if n)


def _genre_uris(subject: dict[str, Any], cat: Catalog) -> set[str]:
    """The library tracks the genre describes: MA's own genre mapping, then
    the Station Programmer's stray-tag rule (an artist with only a stray tag
    is not of the genre)."""
    uris = cat.genre_uris(subject["genre_id"])
    tagged = [t for t in cat.tracks if t["uri"] in uris]
    members, _strays = SR._genre_members(tagged, cat.tracks)
    return {t["uri"] for t in members}


def pool(subject: dict[str, Any], cat: Catalog) -> list[dict[str, Any]]:
    """The playable library tracks a mix or a request may choose from for
    `subject`: at least two minutes long, radio programming (no interviews
    or demos), one recording per song. Raises ma_catalog.CatalogError."""
    kind = subject.get("kind")
    era = subject.get("era")
    if kind == THEME:
        return MD.pool(cat.tracks, MD.THEMES[subject["theme"]])
    if kind == ARTIST:
        rows = [t for t in cat.tracks
                if _artist_matches(t.get("artist"), t.get("artists"), subject["artist"])]
    elif kind == GENRE:
        uris = _genre_uris(subject, cat)
        rows = [t for t in cat.tracks if t["uri"] in uris]
    elif kind == ERA:
        rows = list(cat.tracks)
    else:
        return []
    rows = [t for t in rows if SR._in_era(t, era)]
    return _radio(rows)


def member_fn(subject: dict[str, Any], cat: Catalog
              ) -> Callable[[dict[str, Any] | None], bool]:
    """Does a played or queued item (mix_executor.as_track shape) count as
    one of this subject's songs? A natural Pearl Jam song in the listener's
    own queue counts towards "every third song"; for a genre or an era the
    library's own record of the track decides (an item MA does not know as a
    library track is not counted, never guessed)."""
    kind = subject.get("kind")
    era = subject.get("era")
    if kind == THEME:
        theme = MD.THEMES[subject["theme"]]
        return lambda t: bool(t) and MD.classify(t, theme)[0] == MD.HIGH

    def _year_ok(t: dict[str, Any]) -> bool:
        if not era:
            return True
        lib = cat.by_uri.get(str(t.get("uri") or ""))
        return bool(lib) and SR._in_era(lib, era)

    if kind == ARTIST:
        name = subject["artist"]

        def is_artist(t):
            if not t:
                return False
            lib = cat.by_uri.get(str(t.get("uri") or "")) or {}
            hit = _artist_matches(t.get("artist") or lib.get("artist"),
                                  lib.get("artists"), name)
            return hit and _year_ok(t)
        return is_artist
    if kind == GENRE:
        uris = _genre_uris(subject, cat)
        return lambda t: bool(t) and str(t.get("uri") or "") in uris and _year_ok(t)
    if kind == ERA:
        return lambda t: bool(t) and bool(era) and _year_ok(t) and str(
            t.get("uri") or "") in cat.by_uri
    return lambda t: False


def overlaps(general: dict[str, Any], specific: dict[str, Any], cat: Catalog) -> float:
    """The share of `specific`'s pool that is also `general`'s members (how
    much of the Johnny Cash a 'less country' would take away). 0..1."""
    rows = pool(specific, cat)
    if not rows:
        return 0.0
    is_member = member_fn(general, cat)
    return sum(1 for t in rows if is_member(t)) / len(rows)
