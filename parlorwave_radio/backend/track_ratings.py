#!/usr/bin/env python3
"""One rating per song -- liked, not rated, or disliked -- for every source.

The panel's thumbs, the Home Assistant thumbs services and the Request Line
("I really like this song", "clear my rating") all come here. What a rating
DOES depends on where the song comes from:

    a song ParlorWave can pick itself (the Music Assistant library, or a
    local catalog file)
        liked     the station selector draws it a little more often
                  (LIKED_WEIGHT) and keeps it in its artist's better tier
                  (LIKED_SCORE); recency, spacing and artist rotation still
                  apply, so a liked song never crowds out the station
        disliked  ParlorWave never picks it automatically again: stations,
                  refills and "more X" mixes skip it. A song the listener
                  NAMES still plays; nothing is deleted from disk or removed
                  from the Music Assistant library
        cleared   the row goes; selection is exactly what it was before

    a song from a service that takes thumbs through Music Assistant
    (Pandora)
        the rating is sent there with MA's own call
        (music/favorites/set_item: True, False, None to clear). It is
        recorded as `sending` at once. Music Assistant 2.11.0rc3 WAITS for
        the service on a thumbs-up only: its OK makes the rating `sent`, an
        error or timeout puts the previous rating back and keeps the failure
        to show once. A thumbs-down or a clear MA hands to the service in
        the background and answers OK at once, whether or not the service
        ever gets it (Lab 12-07 D3), so those are `unconfirmed`: kept as the
        listener's rating, never shown or said as delivered.

Rating and skipping are separate: a thumbs-down never skips.

WHY A TABLE OF ITS OWN (in the same play_history.db as the catalog). The
catalog's `tracks` rows hold thumb COUNTERS keyed by file path, and only a
local catalog has rows at all -- most installs have none, and their music is
the Music Assistant library, keyed by its library URI. A counter cannot say
"neutral again" either. So the rating lives here, keyed by the identity the
selector already uses (`path`: the MA library URI, or the catalog file
path), with the song's other URIs (provider mappings) as aliases. For a
catalog song, the old counters are kept as a mirror of the rating (0 or 1),
so the artist-level taste readers keep working and clearing really clears.

A rating made on one identity reaches the other source through the song's
normalised artist + title (`match_key`): a song rated while playing from
the MA library is the same song when a catalog lists it by path. Only
ratings ParlorWave keeps itself bridge this way; a Pandora thumb stays
Pandora's.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable

logger = logging.getLogger("musicbrain")

UP, NONE, DOWN = 1, 0, -1
LIKED_WEIGHT = 1.6        # station_selector draw-weight factor for a liked song
LIKED_SCORE = 12          # llm_station_builder.effective_score boost (the tier cut)
FAILURE_SHOWN_S = 600.0   # a service failure is reported for this long, then forgotten

_SCHEMA = """
CREATE TABLE IF NOT EXISTS track_ratings (
    identity       TEXT PRIMARY KEY,
    rating         INTEGER NOT NULL CHECK (rating IN (-1, 1)),
    match_key      TEXT NOT NULL DEFAULT '',
    artist         TEXT,
    title          TEXT,
    aliases        TEXT,
    service        TEXT,
    service_status TEXT,
    updated_at     TEXT NOT NULL
)"""
_INDEX = "CREATE INDEX IF NOT EXISTS idx_track_ratings_key ON track_ratings (match_key)"

_LOCK = threading.Lock()
_FAILED: dict[str, dict[str, Any]] = {}
_UNCONFIRMED: dict[str, dict[str, Any]] = {}     # a clear MA took but the service may not have
#: the favourite values MA awaits the service for (MA 2.11.0rc3, Lab 12-07 D3)
AWAITED = {UP}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _conn() -> sqlite3.Connection:
    import musicdb
    c = musicdb.conn()
    c.execute(_SCHEMA)
    c.execute(_INDEX)
    return c


def match_key(artist: Any, title: Any) -> str:
    import provider_music as PM
    a, t = PM._norm(artist), PM._norm(title)
    return f"{a}|{t}" if a and t else ""


def value_of(word: Any) -> int | None:
    """"up"/"down"/"clear" (and the thumbs actions) -> UP/DOWN/NONE."""
    w = str(word or "").strip().lower()
    return {"up": UP, "thumbs_up": UP, "like": UP, "1": UP,
            "down": DOWN, "thumbs_down": DOWN, "dislike": DOWN, "-1": DOWN,
            "clear": NONE, "none": NONE, "neutral": NONE, "0": NONE}.get(w)


def word_of(value: int) -> str:
    return {UP: "up", DOWN: "down"}.get(value, "none")


# --- reading ------------------------------------------------------------------------

def _row(c: sqlite3.Connection, identity: str) -> dict[str, Any] | None:
    cur = c.execute("SELECT * FROM track_ratings WHERE identity = ?", (identity,))
    r = cur.fetchone()
    return dict(zip([d[0] for d in cur.description], r)) if r else None


def get(identity: str) -> dict[str, Any] | None:
    try:
        c = _conn()
        try:
            return _row(c, identity)
        finally:
            c.close()
    except sqlite3.Error:
        logger.debug("rating read failed", exc_info=True)
        return None


def index() -> dict[str, dict[str, int]]:
    """Every rating ParlorWave keeps for its own selection, by identity and
    alias, and by artist + title. Service ratings (Pandora) are left out:
    they are the service's. Never raises: no index is no ratings."""
    by_uri: dict[str, int] = {}
    by_key: dict[str, int] = {}
    try:
        c = _conn()
        try:
            rows = c.execute("SELECT identity, rating, match_key, aliases FROM track_ratings "
                             "WHERE service IS NULL").fetchall()
        finally:
            c.close()
    except sqlite3.Error:
        logger.debug("rating index failed", exc_info=True)
        return {"by_uri": by_uri, "by_key": by_key}
    for ident, rating, key, aliases in rows:
        by_uri[ident] = rating
        try:
            for a in json.loads(aliases or "[]"):
                by_uri.setdefault(str(a), rating)
        except (TypeError, ValueError):
            pass
        if key:
            # one song rated two ways under two identities: the dislike wins
            by_key[key] = min(by_key.get(key, rating), rating)
    return {"by_uri": by_uri, "by_key": by_key}


def rating_for(track: dict[str, Any], idx: dict[str, dict[str, int]] | None = None) -> int:
    idx = idx if idx is not None else index()
    for u in (track.get("path"), track.get("uri")):
        if u and u in idx["by_uri"]:
            return idx["by_uri"][u]
    key = match_key(track.get("artist"), track.get("title"))
    return idx["by_key"].get(key, NONE) if key else NONE


def merge(scores: dict[str, dict[str, Any]], tracks, idx=None) -> dict[str, dict[str, Any]]:
    """Put each track's rating into the selector's score rows (keyed by
    `path`). A track without one is left untouched."""
    idx = idx if idx is not None else index()
    if not (idx["by_uri"] or idx["by_key"]):
        return scores
    for t in tracks or ():
        path = t.get("path")
        if not path:
            continue
        r = rating_for(t, idx)
        if r:
            scores.setdefault(path, {})["rating"] = r
    return scores


def merge_rows(scores: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """The catalog's own score rows (path -> row with artist/title)."""
    return merge(scores, [{"path": p, "artist": r.get("artist"), "title": r.get("title")}
                          for p, r in scores.items()])


def disliked_uris(entries, idx=None) -> set[str]:
    """The URIs among `entries` ParlorWave must not pick automatically."""
    idx = idx if idx is not None else index()
    if not (idx["by_uri"] or idx["by_key"]):
        return set()
    return {str(e.get("uri")) for e in entries or ()
            if e.get("uri") and rating_for({"uri": e.get("uri"), "path": e.get("path"),
                                             "artist": e.get("artist"),
                                             "title": e.get("title")}, idx) == DOWN}


# --- writing ------------------------------------------------------------------------

def _mirror_catalog(c: sqlite3.Connection, song: dict[str, Any], value: int) -> int:
    """The catalog's thumb counters follow the rating (0/1), for the songs
    a local catalog holds. Returns how many catalog rows that is."""
    try:
        cur = c.execute(
            "UPDATE tracks SET thumbs_up_count = ?, thumbs_down_count = ? "
            "WHERE path = ? OR (lower(artist) = lower(?) AND lower(title) = lower(?))",
            (1 if value == UP else 0, 1 if value == DOWN else 0, song.get("uri") or "",
             song.get("artist") or "", song.get("title") or ""))
        return max(cur.rowcount, 0)
    except sqlite3.Error:            # no catalog table on this install
        return 0


def _write(c: sqlite3.Connection, identity: str, song: dict[str, Any], value: int,
           service: str | None, status: str | None) -> None:
    if value == NONE:
        c.execute("DELETE FROM track_ratings WHERE identity = ?", (identity,))
        return
    c.execute(
        "INSERT INTO track_ratings (identity, rating, match_key, artist, title, aliases, service, "
        "service_status, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(identity) DO UPDATE SET rating=excluded.rating, match_key=excluded.match_key, "
        "artist=excluded.artist, title=excluded.title, aliases=excluded.aliases, "
        "service=excluded.service, service_status=excluded.service_status, updated_at=excluded.updated_at",
        (identity, value, "" if service or song.get("from_display")
         else match_key(song.get("artist"), song.get("title")),
         song.get("artist") or "", song.get("title") or "",
         json.dumps(sorted({a for a in song.get("aliases") or () if a and a != identity})),
         service, status, _now()))


def _restore(identity: str, previous: dict[str, Any] | None) -> None:
    c = _conn()
    try:
        c.execute("DELETE FROM track_ratings WHERE identity = ?", (identity,))
        if previous:
            cols = list(previous)
            c.execute(f"INSERT INTO track_ratings ({', '.join(cols)}) VALUES "
                      f"({', '.join('?' for _ in cols)})", [previous[k] for k in cols])
        c.commit()
    finally:
        c.close()


def _service_done(identity: str, value: int, ok: bool, previous: dict[str, Any] | None,
                  reason: str = "") -> None:
    with _LOCK:
        try:
            if ok:
                status = "sent" if value in AWAITED else "unconfirmed"
                if value != NONE:
                    c = _conn()
                    try:
                        c.execute("UPDATE track_ratings SET service_status = ? "
                                  "WHERE identity = ? AND rating = ?", (status, identity, value))
                        c.commit()
                    finally:
                        c.close()
                else:
                    _UNCONFIRMED[identity] = {"wanted": value, "at": time.monotonic()}
                _FAILED.pop(identity, None)
                return
            _restore(identity, previous)
            _FAILED[identity] = {"wanted": value, "at": time.monotonic(), "reason": reason[:200]}
        except sqlite3.Error:
            logger.warning("rating: the service answer could not be recorded", exc_info=True)


def set_rating(song: dict[str, Any], value: int, *, call: Callable | None = None,
               run: Callable[[Callable[[], None]], Any] | None = None) -> dict[str, Any]:
    """Rate `song` ({uri, title, artist, aliases}). For a service that
    takes thumbs the answer is `sending`; `run` (tests) replaces the
    background thread."""
    import provider_music as PM
    uri = str(song.get("uri") or "")
    key = "" if song.get("from_display") else match_key(song.get("artist"), song.get("title"))
    identity = uri or (("at:" + key) if key else "")
    if not identity:
        return {"ok": False, "reason": "no_identity"}
    dom = PM.domain_of(uri) if uri else None
    service = dom if dom in PM.FEEDBACK_DOMAINS else None
    with _LOCK:
        c = _conn()
        try:
            previous = _row(c, identity)
            _write(c, identity, song, value, service, "sending" if service else None)
            rows = 0 if service else _mirror_catalog(c, song, value)
            c.commit()
        finally:
            c.close()
        _FAILED.pop(identity, None)
        _UNCONFIRMED.pop(identity, None)
    out = {"ok": True, "rating": word_of(value), "identity": identity,
           "service": PM.display(service) if service else None,
           "service_status": "sending" if service else None, "catalog_rows": rows}
    if not service:
        return out
    c_ = call or PM._call
    fav = True if value == UP else False if value == DOWN else None

    def job() -> None:
        try:
            c_("music/favorites/set_item", {"item": uri, "favorite": fav},
               timeout=PM.FEEDBACK_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 - reported, never raised
            logger.warning("rating: %s did not take the %s: %s", service, word_of(value),
                           str(exc)[:200])
            _service_done(identity, value, False, previous, str(exc))
            return
        logger.info("rating: %s %s to %s", word_of(value),
                    "sent" if value in AWAITED else "handed (unconfirmed)", service)
        _service_done(identity, value, True, previous)

    if run is not None:
        run(job)
    else:
        threading.Thread(target=job, name="rating-service", daemon=True).start()
    return out


def view(identity: str) -> dict[str, Any]:
    """{rating, service_status, failed} for one identity: the rating as it
    stands, and a service failure while it is still worth showing."""
    row = get(identity) if identity else None
    out = {"rating": word_of(row["rating"]) if row else "none",
           "service_status": (row or {}).get("service_status")}
    f = _FAILED.get(identity)
    if f and time.monotonic() - f["at"] < FAILURE_SHOWN_S:
        out["failed"] = {"wanted": word_of(f["wanted"])}
    u = _UNCONFIRMED.get(identity)
    if not row and u and time.monotonic() - u["at"] < FAILURE_SHOWN_S:
        out["service_status"] = "unconfirmed"
    return out


def _heal(song: dict[str, Any]) -> None:
    """A rating stored before the queue reader knew the brief shape (Lab
    12-07 D1) has the display string as its title and no artist, so it
    reached its own URI only. When the same song is read properly, give
    the row its artist, title, match key and aliases. A service row stays
    the service's (no match key)."""
    if song.get("from_display") or not (song.get("artist") and song.get("title")):
        return
    try:
        with _LOCK:
            c = _conn()
            try:
                row = _row(c, song["uri"])
                if not row or row.get("artist") or row.get("service"):
                    return
                c.execute("UPDATE track_ratings SET artist = ?, title = ?, match_key = ?, aliases = ? "
                          "WHERE identity = ?",
                          (song["artist"], song["title"], match_key(song["artist"], song["title"]),
                           json.dumps(sorted({a for a in song.get("aliases") or () if a and a != song["uri"]})),
                           song["uri"]))
                c.commit()
                logger.info("rating: repaired the identity of an earlier rating")
            finally:
                c.close()
    except sqlite3.Error:
        logger.debug("rating repair failed", exc_info=True)


# --- the song playing now -----------------------------------------------------------

def _display_split(name: str) -> tuple[str, str]:
    """MA's queue display name "Artist - Title (Version)" as (artist,
    title); ("", name) when it has no " - "."""
    head, sep, tail = name.partition(" - ")
    return (head.strip(), tail.strip()) if sep and head.strip() and tail.strip() else ("", name.strip())


def song_of(item: Any) -> dict[str, Any] | None:
    """The song of a queue item, for ratings and "this album": {uri, title,
    artist (primary), artists, album, album_uri, aliases, from_display} of a
    MUSIC TRACK, else None (nothing, ParlorWave's own audio, a radio stream).

    Reads BOTH shapes a queue item has here: Music Assistant's raw item
    (with `media_item`) and ma_queue's brief (what queue_state() hands every
    reader: `title`, `artist_names`, `album_uri`, `album_name`, `aliases`,
    no media item). A brief from an older build with no `title` falls back
    to splitting the display name; `from_display` says so, and such a song
    gets no artist+title identity (Lab 12-07 D1)."""
    if not isinstance(item, dict):
        return None
    mi = item.get("media_item") if isinstance(item.get("media_item"), dict) else None
    if mi is not None:
        uri = str(mi.get("uri") or item.get("uri") or "")
        kind = mi.get("media_type")
        title = str(mi.get("name") or "")
        arts = [str(a.get("name")) for a in mi.get("artists") or []
                if isinstance(a, dict) and a.get("name")]
        album = mi.get("album") if isinstance(mi.get("album"), dict) else {}
        album_name, album_uri = str(album.get("name") or ""), str(album.get("uri") or "")
        aliases = [f"{m['provider_instance']}://track/{m['item_id']}"
                   for m in mi.get("provider_mappings") or []
                   if isinstance(m, dict) and m.get("provider_instance") and m.get("item_id")]
    else:
        uri = str(item.get("uri") or "")
        kind = item.get("media_type")
        title = str(item.get("title") or "")
        arts = [str(a) for a in item.get("artist_names") or [] if a]
        album_name, album_uri = str(item.get("album_name") or ""), str(item.get("album_uri") or "")
        aliases = [str(a) for a in item.get("aliases") or [] if a]
    if not uri or uri.startswith("builtin://"):
        return None
    if kind not in (None, "", "track"):
        return None
    from_display = False
    if not title:
        artist, title = _display_split(str(item.get("name") or ""))
        from_display = True
        if not arts and artist:
            arts = [artist]
    return {"uri": uri, "title": title, "artist": arts[0] if arts else "",
            "artists": arts, "album": album_name, "album_uri": album_uri,
            "aliases": aliases, "from_display": from_display}


def same_song(shown: str | None, song: dict[str, Any]) -> bool:
    """Is the title the panel showed (Home Assistant's media_title) this
    song? Compared normalised, so a version in parentheses or a display
    "Artist - Title" on either side still matches."""
    import provider_music as PM
    want = PM._norm(shown)
    if not want:
        return True
    have = {PM._norm(song.get("title")),
            PM._norm(_display_split(str(song.get("title") or ""))[1])}
    return want in have or PM._norm(_display_split(str(shown))[1]) in have


def _service_name(uri: str) -> str | None:
    import provider_music as PM
    dom = PM.domain_of(uri)
    return PM.display(dom) if dom in PM.FEEDBACK_DOMAINS else None


def current(queue_id: str, *, state: dict[str, Any]) -> dict[str, Any]:
    """What the panel draws: the song playing on `queue_id` and its rating."""
    song = song_of(state.get("current_item"))
    if not song or state.get("state") not in ("playing", "paused"):
        return {"ok": True, "queue_id": queue_id, "rateable": False, "rating": "none"}
    _heal(song)
    return {"ok": True, "queue_id": queue_id, "rateable": True,
            "song": {"title": song["title"], "artist": ", ".join(song["artists"]),
                     "uri": song["uri"]},
            "service": _service_name(song["uri"]), **view(song["uri"])}


def rate_current(queue_id: str, value: int, *, state: dict[str, Any],
                 expect_title: str | None = None, **kw) -> dict[str, Any]:
    """Rate the song playing on `queue_id`. `expect_title` (the title the
    panel showed) refuses a rating that would land on the next song."""
    import provider_music as PM
    song = song_of(state.get("current_item"))
    if not song or state.get("state") not in ("playing", "paused"):
        return {"ok": False, "reason": "nothing_playing"}
    if expect_title and not same_song(expect_title, song):
        return {"ok": False, "reason": "song_changed"}
    res = set_rating(song, value, **kw)
    res.update(queue_id=queue_id, rateable=True,
               song={"title": song["title"], "artist": ", ".join(song["artists"]),
                     "uri": song["uri"]})
    return res


def _reset_for_test() -> None:
    _UNCONFIRMED.clear()
    _FAILED.clear()
