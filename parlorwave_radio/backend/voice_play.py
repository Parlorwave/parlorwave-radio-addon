"""Play now, for the voice (Universal Voice Control V1, 2026-12-07).

The family says "Play Lumen Row" to a Home Assistant voice device the
way they would to a smart speaker, and expects it to start. The Request Line
(mix_api) stays the authority for everything it reads -- a mix, a song NEXT,
a rating, a service station, an announcement -- and hands ordinary playback
back as "not mine". This module is that ordinary playback, for a voice:

- a song ("Grey Tide by Pine Harbor", "the song Lantern") plays NOW, and the
  queue that was playing carries on after it;
- an artist, a genre or a mood plays NOW as a short block: the library's own
  station for it (station_resolver, the Request Line's station builder), or
  an artist's songs from a connected service (Pandora) when the library has
  none of theirs; the queue that was playing carries on after the block;
- "go back to my normal radio" skips the rest of that block, or, after a
  service station replaced the queue (listener_actions.station), puts the
  remembered queue back.

Nothing here pauses, stops, skips, seeks or changes volume: those are the
listener's own controls, and Home Assistant performs them on the player.
The one MA write is `player_queues/play_media` with option "play" (insert
after the current item and start it) and, to go back, `play_index` by the
remembered item's id (ma_queue.play_queue_item) or one `replace` with the
remembered songs.
"""
from __future__ import annotations

import json
import logging
import random
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger("musicbrain")

#: how many songs an artist, genre or mood block holds (about an hour)
BLOCK_SIZE = 16
#: how many upcoming songs are remembered before a service station replaces
#: the queue (MA restores them as one `replace`)
REMEMBER_MAX = 150
#: a remembered queue older than this is not "normal" any more
REMEMBER_TTL_S = 24 * 3600.0

_LOCK = threading.Lock()

_VERB = re.compile(
    r"^(?:(?:hey |ok |okay |please |can you |could you |would you |will you |"
    r"go ahead and |i want you to |now )*)"
    r"(?:play|put on|throw on|spin|start|queue up|let'?s hear|let me hear|i want to hear|"
    r"i'?d like to hear|i wanna hear|can i hear|could i hear|give me|how about)\s+"
    r"(?:me\s+|us\s+)?(?:some\s+|a little\s+|a bit of\s+)?")
_TAIL = re.compile(r"(?:\s+(?:please|now|right now|for me|for us|thanks|thank you))+$")
_SONG_MARK = re.compile(r"^(?:the )?(?:song|track|tune|single)\s+(?=\S)")
_BY = re.compile(r"^(?P<t>.+?)\s+by\s+(?P<a>.+)$")
_MORE_LIKE = re.compile(r"^(?:more|something|songs?|music|stuff)\s+like\s+(?:this|that|it|this one|"
                        r"this song|that song|what'?s playing)$")
_MUSIC_WORD = re.compile(r"\s+(?:music|songs|tunes|stuff)$")
#: "... on Pandora" at the end of the words (mix_reader.SERVICES)
_ON_SERVICE = re.compile(r"\s+(?:on|from|off|off of|through|via|using)\s+(?P<svc>pandora)$")

#: moods the library cannot name: the genres that carry them, first found wins
MOODS = {
    "relaxing": ("acoustic", "folk", "jazz", "singer/songwriter", "ambient", "classical",
                 "soft rock", "easy listening", "blues"),
    "upbeat": ("dance", "pop", "disco", "funk", "soul", "pop rock"),
    "energetic": ("hard rock", "punk", "metal", "alternative rock", "rock"),
    "romantic": ("soul", "r&b", "jazz", "singer/songwriter"),
}
MOOD_WORDS = {
    "relaxing": "relaxing", "relaxed": "relaxing", "chill": "relaxing", "chilled": "relaxing",
    "calm": "relaxing", "mellow": "relaxing", "quiet": "relaxing", "soft": "relaxing",
    "peaceful": "relaxing", "soothing": "relaxing", "easy": "relaxing", "laid back": "relaxing",
    "dinner": "relaxing", "background": "relaxing",
    "upbeat": "upbeat", "happy": "upbeat", "party": "upbeat", "dance": "upbeat", "fun": "upbeat",
    "energetic": "energetic", "workout": "energetic", "high energy": "energetic", "loud": "energetic",
    "romantic": "romantic", "love": "romantic",
}


# --- the remembered state ---------------------------------------------------------------

def _state_path() -> Path:
    import paths
    return Path(paths.BASE_DIR) / "voice_play.json"


def _load() -> dict[str, Any]:
    try:
        data = json.loads(_state_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(data: dict[str, Any]) -> None:
    p = _state_path()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    tmp.replace(p)


def _queue_rec(queue_id: str) -> dict[str, Any]:
    return dict(_load().get(queue_id) or {})


def _put_rec(queue_id: str, rec: dict[str, Any] | None) -> None:
    with _LOCK:
        data = _load()
        if rec:
            data[queue_id] = rec
        else:
            data.pop(queue_id, None)
        _save(data)


# --- reading the words -----------------------------------------------------------------

def words_of(text: str) -> str:
    """What is asked for, without the asking: "Can you play Lumen Row
    please" -> "lumen row"."""
    t = re.sub(r"[‘’]", "'", str(text or "")).strip().lower()
    t = re.sub(r"[.!?,;]+$", "", t).strip()
    t = _VERB.sub("", t, count=1)
    t = _TAIL.sub("", t).strip(" ,.")
    return t


#: words that make a "play ..." the Request Line's: a song NEXT, a mix,
#: a station, a schedule, a rating, a stop
_NOT_PLAY_NOW = re.compile(
    r"\b(?:next|after this|after that|later|every|rotation|mix|mixed|only|more(?!\s+like\b)|less|fewer|"
    r"instead|station|stations|pandora|spotify|tidal|youtube|deezer|qobuz|soundcloud|"
    r"tonight|tomorrow|today|morning|afternoon|evening|o'?clock|at \d|until|till|"
    r"for the rest|from now on|keep|no more|don'?t|stop|album|playlist|record)\b")


def is_play_now(text: str) -> bool:
    """Does `text` ask to hear something NOW -- "Play Lumen Row", "Play
    some relaxing music", "Play Grey Tide by Pine Harbor", "Play more like this"
    -- and nothing the Request Line reads (a song next, a mix, a service
    station, a schedule, an album)?"""
    raw = re.sub(r"[\u2018\u2019]", "'", str(text or "")).strip().lower()
    if not _VERB.match(re.sub(r"[.!?,;]+$", "", raw).strip()):
        return False                      # no play verb: not a request to hear something
    words = words_of(raw)
    if not words or words in _NOTHING_NAMED:
        return False
    if _MORE_LIKE.match(words):
        return True
    return not _NOT_PLAY_NOW.search(words)


def mood_of(words: str) -> str | None:
    w = _MUSIC_WORD.sub("", words).strip()
    w = re.sub(r"^(?:something|anything)\s+", "", w)
    return MOOD_WORDS.get(w)


# --- choosing the songs ----------------------------------------------------------------

def _preview(query: str, count: int, preview_fn: Callable | None) -> list[str]:
    import station_resolver
    fn = preview_fn or station_resolver.preview_station
    try:
        res = fn({"kind": "music", "origin": "request_line", "label": query[:40],
                  "query": query}, count=count, variant=random.randint(0, 9999))
    except Exception as exc:  # noqa: BLE001 - an unreadable library is no songs
        logger.info("voice_play preview failed for %r: %s", query, str(exc)[:160])
        return []
    if not (isinstance(res, dict) and res.get("ok")):
        return []
    return [str(t["uri"]) for t in res.get("tracks") or [] if isinstance(t, dict) and t.get("uri")]


def _service_artist_songs(artist: str, count: int, call: Callable | None) -> tuple[list[str], str]:
    """Songs by `artist` from a connected on-demand service (studio first, one
    recording per title), or ([], "") when no service has them."""
    import provider_music as PM
    insts = PM.on_demand_instances(call=call)
    c = call or PM._call
    want = PM._norm(artist)
    for inst in insts:
        try:
            res = c("music/search", {"search_query": artist, "media_types": ["track"],
                                     "limit": 40, "providers": [inst["instance_id"]]},
                    timeout=PM.SEARCH_TIMEOUT_S) or {}
        except Exception:  # noqa: BLE001
            continue
        tracks = res.get("tracks") if isinstance(res, dict) else res
        mine = [t for t in tracks or [] if isinstance(t, dict) and t.get("uri")
                and PM.domain_of(t.get("uri")) == inst["domain"] and PM._artist_ok(t, want)]
        best: dict[str, tuple[int, dict]] = {}
        for t in mine:
            key = PM._norm(t.get("name"))
            g = PM._grade(t)
            if key and (key not in best or g < best[key][0]):
                best[key] = (g, t)
        picked = [t for g, t in sorted(best.values(), key=lambda gt: gt[0]) if g < 2] \
            or [t for _g, t in best.values()]
        if picked:
            uris = [str(t["uri"]) for t in picked[:count]]
            random.shuffle(uris)
            return uris, PM.display(inst["domain"])
    return [], ""


#: _song's answer when the song is several artists' ("Night Drive": Marlow Bay's
#: or Copper Tide's?). Never guessed: the Request Line asks.
AMBIGUOUS_SONG = {"ambiguous": True}


def _song(title: str, artist: str | None, call: Callable | None,
          tracks_fn: Callable | None, domain: str | None = None) -> dict[str, Any] | None:
    """One recording of a named song: the library's, else a service's
    (studio first). None when neither has it; AMBIGUOUS_SONG when several
    artists have a song of that name and none was named. `domain`: that
    service only ("Night Drive on Pandora")."""
    import request_resolver as RR
    import pandora_runtime
    tracks: list = []
    res: dict[str, Any] = {"status": None}
    if not domain:
        try:
            tracks, _src = (tracks_fn or pandora_runtime.request_tracks)()
            res = RR.resolve_local(artist, title, tracks=tracks)
        except Exception:  # noqa: BLE001
            res = {"status": None}
    if res.get("status") == RR.LOCAL_HIT and (res.get("track") or {}).get("uri"):
        t = res["track"]
        return {"uri": str(t["uri"]), "title": t.get("title") or title,
                "artist": t.get("artist") or artist or "", "service": ""}
    if res.get("status") == RR.AMBIGUOUS and res.get("candidates"):
        if res.get("ambiguity") == "artist" and not artist:
            return AMBIGUOUS_SONG
        t = res["candidates"][0]
        if t.get("uri"):
            return {"uri": str(t["uri"]), "title": t.get("title") or title,
                    "artist": t.get("artist") or artist or "", "service": ""}
    import provider_music as PM
    try:
        known = frozenset(RR._track_artist(x) for x in tracks or [] if isinstance(x, dict))
        found = PM.find_track(artist, title, call=call, domain=domain, known=known)
    except Exception:  # noqa: BLE001
        found = {"status": "none"}
    t = None
    if found.get("status") == "found":
        t = found["track"]
    elif found.get("status") == "choose" and found.get("by") == "artist":
        return AMBIGUOUS_SONG
    elif found.get("status") == "choose" and found.get("options"):
        t = found["options"][0]
    if t and t.get("uri"):
        return {"uri": str(t["uri"]), "title": t.get("title") or title,
                "artist": t.get("artist") or artist or "", "service": found.get("service") or ""}
    return None


def _current_artist(queue_id: str, state_fn: Callable | None) -> str:
    import ma_queue
    try:
        st = (state_fn or ma_queue.queue_state)(queue_id) or {}
    except Exception:  # noqa: BLE001
        return ""
    cur = st.get("current_item") or {}
    if PR_program(cur):
        return ""                          # a DJ break or News is not "this"
    names = [n for n in cur.get("artist_names") or [] if n]
    artist = str(names[0] if names else "")
    if not artist and " - " in str(cur.get("name") or ""):
        artist = str(cur["name"]).split(" - ", 1)[0]
    return artist.strip()


# --- playing ---------------------------------------------------------------------------

def _resume_item(queue_id: str, state: dict[str, Any], list_fn: Callable | None) -> str:
    """The first MUSIC item after the current one: where the radio picks up
    again after a block. "" when MA's queue cannot be placed."""
    import ma_queue
    import pandora_runtime as PR
    idx = state.get("current_index")
    if not isinstance(idx, int):
        return ""
    try:
        items = (list_fn or ma_queue.list_queue_items)(queue_id, limit=12, offset=idx + 1)
    except Exception:  # noqa: BLE001
        return ""
    for it in items or []:
        if PR._id_of(it) and not PR._program(it):
            return PR._id_of(it)
    return ""


def _play_now(queue_id: str, uris: list[str], label: str, *, call: Callable | None,
              state_fn: Callable | None, list_fn: Callable | None) -> None:
    """Insert `uris` after the current item and start the first: MA's
    `play`. The radio queue behind them is untouched; where it picks up
    again is remembered for "go back to my normal radio"."""
    import ma_queue
    import provider_music as PM
    try:
        st = (state_fn or ma_queue.queue_state)(queue_id) or {}
    except Exception:  # noqa: BLE001
        st = {}
    rec = _queue_rec(queue_id)
    block = rec.get("block") or {}
    resume = block.get("resume") if block.get("resume") else ""
    if not resume and st.get("state") in ("playing", "paused"):
        resume = _resume_item(queue_id, st, list_fn)
    (call or PM._call)("player_queues/play_media",
                       {"queue_id": queue_id, "media": uris, "option": "play"})
    rec["block"] = {"resume": resume, "label": label, "count": len(uris),
                    "first_uri": uris[0], "at": time.time()}
    _put_rec(queue_id, rec)
    logger.info("voice_play queue=%s label=%r songs=%s resume=%s",
                queue_id, label, len(uris), resume or "-")


def _ok_song(queue_id: str, hit: dict[str, Any], *, call, state_fn, list_fn) -> dict[str, Any]:
    if _playing_now(queue_id, hit, state_fn):
        # "play <the song on now>" restarted it from the top
        return {"ok": True, "reason": "already_playing", "kind": "song", "label": hit["title"],
                "count": 0, "reply": f"“{hit['title']}” is playing right now."}
    _play_now(queue_id, [hit["uri"]], f"{hit['title']} by {hit['artist']}",
              call=call, state_fn=state_fn, list_fn=list_fn)
    via = f" from {hit['service']}" if hit.get("service") else ""
    return {"ok": True, "reason": "song_playing", "kind": "song", "label": hit["title"],
            "count": 1, "reply": f"Playing {hit['title']} by {hit['artist']}{via}."}


def _playing_now(queue_id: str, hit: dict[str, Any], state_fn: Callable | None) -> bool:
    """Is this song the one playing on the queue now (its uri, or the same
    title by the same artist)? Unreadable: no."""
    import ma_queue
    import mix_conversation as MC
    try:
        st = (state_fn or ma_queue.queue_state)(queue_id) or {}
        return st.get("state") == "playing" and MC.same_song(st.get("current_item") or {}, hit)
    except Exception:  # noqa: BLE001
        return False


def play(text: str, queue_id: str, *, call: Callable | None = None,
         preview_fn: Callable | None = None, state_fn: Callable | None = None,
         list_fn: Callable | None = None, tracks_fn: Callable | None = None) -> dict[str, Any]:
    """Start what `text` asks for on `queue_id`, now.
    {"ok", "reason", "reply", "kind", "label"}; ok False changed nothing."""
    words = words_of(text)
    if not queue_id:
        return {"ok": False, "reason": "no_target",
                "reply": "Choose a speaker for ParlorWave first, then ask again."}
    if not words or words in _NOTHING_NAMED:
        return {"ok": False, "reason": "nothing_named",
                "reply": "What would you like to hear? An artist, a song or a kind of music."}
    kw = {"call": call, "state_fn": state_fn, "list_fn": list_fn}
    try:
        return _play(words, queue_id, preview_fn=preview_fn, tracks_fn=tracks_fn, **kw)
    except Exception as exc:  # noqa: BLE001 - MA refused the start
        logger.warning("voice_play start failed: %s", str(exc)[:200])
        return {"ok": False, "reason": "start_failed",
                "reply": "Music Assistant didn't start it, so nothing changed."}


_NOTHING_NAMED = ("music", "something", "anything", "some music", "the radio", "radio",
                  "a song", "songs", "the music", "it", "that", "this", "my music")


def _play(words: str, queue_id: str, *, call, state_fn, list_fn, preview_fn,
          tracks_fn) -> dict[str, Any]:
    kw = {"call": call, "state_fn": state_fn, "list_fn": list_fn}
    # "more like this"
    if _MORE_LIKE.match(words):
        artist = _current_artist(queue_id, state_fn)
        if not artist:
            return {"ok": False, "reason": "nothing_playing",
                    "reply": "Nothing is playing, so I can't tell what this is like."}
        uris = _preview(artist, BLOCK_SIZE, preview_fn)
        if not uris:
            uris, _svc = _service_artist_songs(artist, BLOCK_SIZE, call)
        if not uris:
            return {"ok": False, "reason": "no_match",
                    "reply": f"I couldn't find more like {artist} in your music."}
        _play_now(queue_id, uris, f"more like {artist}", **kw)
        return {"ok": True, "reason": "block_playing", "kind": "more_like",
                "label": f"more like {artist}", "count": len(uris),
                "reply": f"Playing more like {artist}."}

    # a mood the library cannot name
    mood = mood_of(words)
    if mood:
        uris = []
        for genre in MOODS[mood]:
            uris = _preview(genre, BLOCK_SIZE, preview_fn)
            if uris:
                break
        if not uris:
            return {"ok": False, "reason": "no_match",
                    "reply": f"I couldn't find {mood} music in your library."}
        _play_now(queue_id, uris, f"some {mood} music", **kw)
        return {"ok": True, "reason": "block_playing", "kind": "mood",
                "label": f"some {mood} music", "count": len(uris),
                "reply": f"Playing some {mood} music from your library."}

    # "... on Pandora": a song from that service only
    domain = None
    sv = _ON_SERVICE.search(words)
    if sv:
        words, domain = words[:sv.start()].strip(), sv.group("svc")

    # a song: "Grey Tide by Pine Harbor", "the song Lantern"
    named_song = bool(_SONG_MARK.match(words)) or bool(domain)
    bare = _SONG_MARK.sub("", words)
    m = _BY.match(bare)
    if m:
        title, artist = m.group("t").strip(" '\""), m.group("a").strip(" '\"")
        if re.fullmatch(r"(?:something|anything|songs?|music|stuff|a song)", title):
            words = artist  # "something by Queen": their music
        else:
            hit = _song(title, artist, call, tracks_fn, domain)
            if hit is None:
                where = f" on {domain.title()}" if domain else ""
                return {"ok": False, "reason": "song_not_found",
                        "reply": f"I couldn't find {title} by {_title(artist)}{where}."}
            return _ok_song(queue_id, hit, **kw)
    elif named_song:
        hit = _song(bare, None, call, tracks_fn, domain)
        if hit is AMBIGUOUS_SONG:
            return _ask_which()
        if hit is None:
            where = f" on {domain.title()}" if domain else ""
            return {"ok": False, "reason": "song_not_found",
                    "reply": f"I couldn't find a song called {bare}{where}."}
        return _ok_song(queue_id, hit, **kw)

    # an artist or a genre: the library's station for it
    query = _MUSIC_WORD.sub("", words).strip() or words
    uris = _preview(query, BLOCK_SIZE, preview_fn)
    if uris:
        _play_now(queue_id, uris, query, **kw)
        return {"ok": True, "reason": "block_playing", "kind": "station", "label": query,
                "count": len(uris), "reply": f"Playing {_title(query)}."}
    # a song by its title alone ("Play Paper Moons")
    hit = _song(query, None, call, tracks_fn)
    if hit is AMBIGUOUS_SONG:
        return _ask_which()
    if hit is not None and PM_norm(hit["title"]) == PM_norm(query):
        return _ok_song(queue_id, hit, **kw)
    # an artist only a connected service has
    uris, service = _service_artist_songs(query, BLOCK_SIZE, call)
    if uris:
        _play_now(queue_id, uris, query, **kw)
        return {"ok": True, "reason": "block_playing", "kind": "artist_service",
                "label": query, "count": len(uris),
                "reply": f"Playing {_title(query)} from {service}."}
    return {"ok": False, "reason": "no_match",
            "reply": f"I couldn't find {_title(query)} in your music or on your music services."}


def _ask_which() -> dict[str, Any]:
    """Several artists have a song of that name: nothing is played; the
    Request Line (POST /mix) asks which and keeps the answer (`defer`)."""
    return {"ok": False, "reason": "song_ambiguous", "defer": True,
            "reply": "Several artists have a song by that name. Which one?"}


def PR_program(item: Any) -> bool:  # noqa: N802
    import pandora_runtime as PR
    try:
        return PR._program(item)
    except Exception:  # noqa: BLE001
        return False


def PM_norm(s: Any) -> str:  # noqa: N802 - the provider module's normaliser
    import provider_music as PM
    return PM._norm(s)


def _title(s: str) -> str:
    small = {"a", "an", "and", "of", "the", "in", "on", "to", "for", "by", "with"}
    out = []
    for i, w in enumerate(str(s or "").split()):
        out.append(w if (i and w in small) else (w[:1].upper() + w[1:]))
    return " ".join(out)


# --- the normal radio ------------------------------------------------------------------

def remember_before_takeover(queue_id: str, *, state_fn: Callable | None = None,
                             list_fn: Callable | None = None) -> bool:
    """Called just before a service station REPLACES `queue_id`: remember
    the songs that were coming, so "go back to my normal radio" can put them
    back. The earliest remembered queue wins (a second station is not the
    normal radio either). Never raises."""
    import ma_queue
    import pandora_runtime as PR
    try:
        rec = _queue_rec(queue_id)
        normal = rec.get("normal") or {}
        if normal and time.time() - float(normal.get("at") or 0) < REMEMBER_TTL_S:
            return False
        st = (state_fn or ma_queue.queue_state)(queue_id) or {}
        idx = st.get("current_index")
        if not isinstance(idx, int):
            return False
        items = (list_fn or ma_queue.list_queue_items)(queue_id, limit=REMEMBER_MAX,
                                                       offset=idx + 1)
        uris = [PR._uri_of(it) for it in items or [] if PR._uri_of(it) and not PR._program(it)]
        if not uris:
            return False
        rec["normal"] = {"uris": uris, "at": time.time()}
        rec.pop("block", None)
        _put_rec(queue_id, rec)
        logger.info("voice_play remembered %s songs on %s before a station", len(uris), queue_id)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.info("voice_play could not remember the queue: %s", str(exc)[:160])
        return False


def back_to_normal(queue_id: str, *, call: Callable | None = None,
                   state_fn: Callable | None = None, list_fn: Callable | None = None,
                   play_item_fn: Callable | None = None,
                   raw_fn: Callable | None = None) -> dict[str, Any]:
    """Go back to the radio that was playing before a voice request: skip
    the rest of the block, or put back the queue a station replaced."""
    import ma_queue
    import provider_music as PM
    import pandora_runtime as PR
    if not queue_id:
        return {"ok": False, "reason": "no_target",
                "reply": "Choose a speaker for ParlorWave first, then ask again."}
    rec = _queue_rec(queue_id)
    block = rec.get("block") or {}
    normal = rec.get("normal") or {}
    if block.get("resume"):
        try:
            st = (state_fn or ma_queue.queue_state)(queue_id) or {}
            idx = st.get("current_index")
            ahead = (list_fn or ma_queue.list_queue_items)(
                queue_id, limit=BLOCK_SIZE + 40, offset=(idx + 1) if isinstance(idx, int) else 0)
        except Exception:  # noqa: BLE001
            ahead = []
        cur_id = PR._id_of((st or {}).get("current_item")) if isinstance(st, dict) else ""
        if cur_id == block["resume"]:
            rec.pop("block", None)
            _put_rec(queue_id, rec)
            return {"ok": True, "reason": "already_normal", "reply": "You're on your normal radio."}
        if any(PR._id_of(it) == block["resume"] for it in ahead or []):
            (play_item_fn or ma_queue.play_queue_item)(queue_id, block["resume"])
            rec.pop("block", None)
            _put_rec(queue_id, rec)
            logger.info("voice_play back to normal on %s at %s", queue_id, block["resume"])
            return {"ok": True, "reason": "block_skipped", "reply": "Back to your radio."}
        rec.pop("block", None)
        _put_rec(queue_id, rec)
    if normal.get("uris") and time.time() - float(normal.get("at") or 0) < REMEMBER_TTL_S:
        try:
            (call or PM._call)("player_queues/play_media",
                               {"queue_id": queue_id, "media": list(normal["uris"]),
                                "option": "replace"})
        except Exception as exc:  # noqa: BLE001
            logger.warning("voice_play restore failed: %s", str(exc)[:200])
            return {"ok": False, "reason": "restore_failed",
                    "reply": "Music Assistant didn't take your radio back, so nothing changed."}
        PM.forget_station(queue_id)
        rec.pop("normal", None)
        _put_rec(queue_id, rec)
        logger.info("voice_play restored %s songs on %s", len(normal["uris"]), queue_id)
        return {"ok": True, "reason": "normal_restored", "reply": "Back to your normal radio."}
    # nothing remembered: say so only when it is true. A service station or
    # playlist playing now (started elsewhere, or remembered over a day ago)
    # is not "your normal radio" (12-08)
    try:
        import now_playing
        prog = now_playing.programming_of((raw_fn or ma_queue.raw_queue)(queue_id) or {})
    except Exception:  # noqa: BLE001 - unreadable: the old answer
        prog = {}
    if prog.get("kind") in ("service_station", "service_playlist"):
        return {"ok": False, "reason": "normal_not_remembered",
                "reply": (f"{prog.get('label') or 'A music service'} is playing, and I don't have "
                          "the radio from before it saved, so nothing changed. Ask for a station "
                          "or an artist to start your radio again.")}
    return {"ok": True, "reason": "already_normal",
            "reply": "You're already on your normal radio."}


def stations_reply(*, stations_fn: Callable | None = None) -> dict[str, Any]:
    """"What Pandora stations do I have?" -- the account's saved stations
    through Music Assistant, by service. MA is asked to re-read them first
    (provider_music.refresh_stations: its own schedule is every 12 hours, so
    a station saved in the service's app a moment ago was missing, 12-07)."""
    import provider_music as PM
    rows = (stations_fn or PM.refresh_stations)()
    if not rows:
        return {"ok": True, "stations": [],
                "reply": "I don't see any saved stations from your music services."}
    by: dict[str, list[str]] = {}
    for r in rows:
        by.setdefault(PM.display(r.get("domain")), []).append(str(r.get("name")))
    parts = []
    for svc, names in by.items():
        shown = names[:8]
        more = f", and {len(names) - 8} more" if len(names) > 8 else ""
        if len(shown) == 1:
            parts.append(f"one {svc} station: {shown[0]}{more}")
        else:
            parts.append(f"{len(names)} {svc} stations: " + ", ".join(shown[:-1])
                         + f" and {shown[-1]}{more}")
    return {"ok": True, "stations": rows, "reply": "You have " + "; ".join(parts) + "."}
