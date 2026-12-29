"""The listener's song and station actions, read at the ONE door (mix_api).

Provider-independent sentences, whatever the music is coming from:

  * "I really like this song" / "I don't like this song" (and "thumbs
    up/down"): the song playing now is rated in ParlorWave's own library
    feedback, and -- when it is a song from a service that takes thumbs
    through Music Assistant (Pandora) -- sent to that service too, in the
    background. A thumbs-down never skips.
  * "Play my Harbour Lights station": a station from the account's library of a
    connected service (provider_music.stations). Only when one matches:
    otherwise the sentence is not answered here and the Request Line's own
    ParlorWave station flow carries on, as before.
  * "Play this album", "play the album Rust in Peace by Megadeth next",
    "... then go back to my station": the album goes in NEXT, in order, and
    whatever is playing (a station, a Pandora station) carries on after it.
    The library first; a service's album only when the account allows
    on-demand play. On a dynamic queue (a Pandora station, an Endless Mix)
    only on Music Assistant 2.11 or later, which keeps a finite item sent
    next (the V1 rule); 2.10 would rebuild the queue around it.

A single song next stays where it always was (mix_conversation's request,
with the on-demand fallback for a song the library lacks). Nothing here
pauses, skips, seeks or changes a volume.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Callable

import provider_music as PM

logger = logging.getLogger("musicbrain")

_LIKE = re.compile(
    r"^(?:i\s+(?:really\s+|totally\s+|just\s+)?(?:like|love|dig|enjoy)\s+(?:this|that|it)"
    r"(?:\s+(?:one|song|track|tune))?(?:\s+a\s+lot)?|thumbs?\s*up(?:\s+(?:on\s+)?(?:this|that)"
    r"(?:\s+(?:one|song|track))?)?|(?:this|that)\s+(?:song|track|one)\s+(?:is\s+)?"
    r"(?:great|awesome|amazing|so\s+good))$", re.I)
_DISLIKE = re.compile(
    r"^(?:i\s+(?:really\s+)?(?:don'?t|do\s+not)\s+(?:like|love|dig)\s+(?:this|that|it)"
    r"(?:\s+(?:one|song|track|tune))?(?:\s+(?:at\s+all|much))?|i\s+(?:really\s+)?(?:hate|dislike)"
    r"\s+(?:this|that|it)(?:\s+(?:one|song|track|tune))?|thumbs?\s*down(?:\s+(?:on\s+)?(?:this|that)"
    r"(?:\s+(?:one|song|track))?)?)$", re.I)
_CLEAR = re.compile(
    r"^(?:(?:clear|remove|undo|reset|delete|take\s+back|take\s+away)\s+(?:the\s+|my\s+)?"
    r"(?:rating|thumbs?(?:[\s-]*(?:up|down))?)(?:\s+(?:on|for|from)\s+(?:this|that|it)"
    r"(?:\s+(?:song|track|one))?)?|unrate\s+(?:this|that|it)(?:\s+(?:song|track|one))?"
    r"|forget\s+(?:that\s+)?i\s+(?:liked|disliked|loved|hated)\s+(?:this|that|it)"
    r"(?:\s+(?:song|track|one))?)$", re.I)
_STATION = re.compile(
    r"^(?:please\s+)?(?:play|start|put\s+on|switch\s+to|go\s+to|turn\s+on|listen\s+to)\s+"
    r"(?:my\s+)?(?:(?P<pre>pandora)\s+)?(?P<name>.+?)\s+(?:station|radio)"
    r"(?:\s+(?:on|from)\s+(?P<post>pandora))?(?:\s+please)?$", re.I)
_RETURN = re.compile(
    r"[,;]?\s*(?:and\s+)?(?:then\s+)?(?:go\s+|come\s+|get\s+)?back\s+to\s+(?:my|the)\s+"
    r"(?:station|radio|pandora(?:\s+station)?)$|[,;]?\s*(?:and\s+)?then\s+(?:return|resume)"
    r"(?:\s+(?:to\s+)?(?:my|the)\s+(?:station|radio))?$", re.I)
_ALBUM = re.compile(
    r"^(?:please\s+)?(?:play|put\s+on|queue(?:\s+up)?|line\s+up)\s+(?:(?:all\s+of\s+)?"
    r"(?P<this>this|that)\s+album|(?:the\s+)?(?:whole\s+)?album\s+(?P<name>.+?)"
    r"(?:\s+by\s+(?P<artist>.+?))?)(?:\s+(?:next|after\s+this(?:\s+song)?))?$", re.I)


# --- the service's own words ------------------------------
# "Can you", "hey", "please" in front of a request change nothing about it.
_LEAD = re.compile(r"^(?:(?:hey|ok|okay|so|um|uh|alright)[,\s]+)*"
                   r"(?:(?:can|could|would|will)\s+you\s+(?:please\s+)?|please\s+)?", re.I)
_PLAY_VERB = r"(?:play|start|put\s+on|turn\s+on|switch\s+(?:over\s+)?to|change\s+to|go\s+to|listen\s+to)"
# A question about the account's stations or playlists is answered, never
# read as a request to build a ParlorWave station ("How do I start a Pandora
# station?" made a local one, 12-07). "What's playing on Pandora" is not
# about the saved list.
_QUESTION = re.compile(
    r"^(?:how|what|which|where|why|do|does|did|is|are|any|can\s+(?:i|we)|could\s+(?:i|we)|"
    r"list|tell\s+me|show\s+me|remind\s+me|i\s+(?:want|need)\s+to\s+know)\b", re.I)
_SERVICE_WORD = re.compile(r"\bpandora\b", re.I)
_PLAYLIST_WORD = re.compile(r"\bplay\s*lists?\b", re.I)
_STATION_WORD = re.compile(r"\bstations?\b", re.I)
_NOW_WORDS = re.compile(r"\b(?:playing|song|track|on\s+now|right\s+now|this\s+one)\b", re.I)
# "Play Pandora", "put on some Pandora", "start my Pandora station"
_SERVICE_PLAY = re.compile(
    rf"^{_PLAY_VERB}\s+(?:some\s+|my\s+|the\s+)?pandora(?:\s+(?:radio|music|station))?(?:\s+please)?$",
    re.I)
# "Play my Late Shift playlist (on Pandora)", "play the playlist Late Shift"
_PLAYLIST = re.compile(
    rf"^{_PLAY_VERB}\s+(?:my\s+|the\s+|our\s+)?(?:(?P<pre>pandora)\s+)?"
    r"(?:play\s*list\s+(?P<n1>.+?)|(?P<n2>.+?)\s+play\s*list)"
    r"(?:\s+(?:on|from)\s+(?P<post>pandora))?(?:\s+please)?$", re.I)
# "Play my Late Shift on Pandora": a saved station or playlist, by name
_ON_SERVICE = re.compile(
    rf"^{_PLAY_VERB}\s+(?:my\s+|our\s+|the\s+)?(?P<name>.+?)\s+(?:on|from)\s+pandora(?:\s+please)?$",
    re.I)
# "Play Late Shift Radio + more", or the bare name answering "which one?":
# a saved station only when the words ARE its name
_MAYBE_STATION = re.compile(
    rf"^(?:{_PLAY_VERB}\s+)?(?:my\s+|our\s+)?(?P<name>[^,;]+?)(?:\s+please)?$", re.I)
_MAYBE_MAX_WORDS = 8
# "Late Shift Radio on Pandora" with no verb: a saved station by its words
# (the verb-led form is _STATION's)
_BARE_SERVICE_STATION = re.compile(
    r"^(?:my\s+|our\s+|the\s+)?(?P<name>.+?)\s+(?:station|radio)\s+(?:on|from)\s+(?P<post>pandora)$", re.I)
_SERVICE_SUFFIX = re.compile(r"\s+(?:on|from)\s+pandora$", re.I)
# the voice door's own phrases (voice.py "normal")
_NORMAL = re.compile(
    r"^(?:(?:go|switch|get|come)\s+)?back\s+to\s+(?:my|our|the)\s+(?:normal|regular|usual)\s+"
    r"(?:radio(?:\s+station)?|station|music)$|^(?:play|resume|put\s+on)\s+(?:my|our|the)\s+"
    r"(?:normal|regular|usual)\s+(?:radio(?:\s+station)?|station|music)$|^return\s+to\s+(?:my|our|the)\s+"
    r"(?:normal|regular|usual)\s+(?:radio|station)$", re.I)


def _clean(text: str) -> str:
    return " ".join(str(text or "").strip().rstrip(".!?").split())


#: Conversational words around a request that change nothing about WHAT is
#: asked for ("play <a saved station> again please" was not
#: read as that station). Trailing only, repeated: "again please", "now,
#: thanks". The station readers below see the words without them.
_MODIFIERS = re.compile(
    r"(?:[,\s]+(?:again|please|pls|now|right\s+now|for\s+me|for\s+us|thanks|thank\s+you|"
    r"instead|back\s+on|one\s+more\s+time))+$", re.I)


def _plain(t: str) -> str:
    """`t` without trailing conversational modifiers (never emptied)."""
    return _MODIFIERS.sub("", t).strip(" ,") or t


def _service_read(raw: str, t: str) -> dict[str, Any] | None:
    """The account-level asks: questions about saved stations or playlists,
    "play Pandora", a playlist, "<name> on Pandora", back to normal."""
    s = _LEAD.sub("", t, count=1).strip()
    if not s:
        return None
    if _NORMAL.match(s):
        return {"op": "normal"}
    asked = _QUESTION.match(s) or str(raw or "").strip().endswith("?")
    if asked and (_SERVICE_WORD.search(s) or _PLAYLIST_WORD.search(s)) and not _NOW_WORDS.search(s):
        kind = "playlists" if _PLAYLIST_WORD.search(s) and not _STATION_WORD.search(s) else "stations"
        return {"op": "service_info", "kind": kind,
                "service": "pandora" if _SERVICE_WORD.search(s) else None,
                "how": bool(re.match(r"^(?:how|can\s+(?:i|we)|could\s+(?:i|we))\b", s, re.I))}
    if asked:
        return None
    if _SERVICE_PLAY.match(s):
        return {"op": "service_play", "service": "pandora"}
    m = _PLAYLIST.match(s)
    if m:
        name = (m.group("n1") or m.group("n2") or "").strip()
        if name and name.lower() not in ("a", "the", "some", "any", "my"):
            return {"op": "playlist", "name": name,
                    "service": "pandora" if (m.group("pre") or m.group("post")) else None}
    m = _ON_SERVICE.match(s)
    if m and not _STATION_WORD.search(m.group("name")) and not re.search(r"\bradio$", m.group("name"), re.I):
        return {"op": "named", "name": m.group("name").strip(), "service": "pandora"}
    return None


def read(text: str) -> dict[str, Any] | None:
    """What the sentence asks of this module, or None. Pure."""
    t = _clean(text)
    if not t:
        return None
    if _LIKE.match(t):
        return {"op": "rate", "up": True}
    if _DISLIKE.match(t):
        return {"op": "rate", "up": False}
    if _CLEAR.match(t):
        return {"op": "rate", "up": None}
    svc = _service_read(text, _plain(t))
    if svc is not None:
        return svc
    t = _LEAD.sub("", t, count=1).strip() or t
    back = False
    m = _RETURN.search(t)
    if m:
        back, t = True, t[:m.start()].rstrip(" ,;")
    m = _ALBUM.match(t)
    if m:
        return {"op": "album", "this": bool(m.group("this")),
                "name": (m.group("name") or "").strip() or None,
                "artist": (m.group("artist") or "").strip() or None, "back": back}
    if back:
        return None
    t = _plain(t)
    m = _STATION.match(t) or _BARE_SERVICE_STATION.match(t)
    if m:
        name = m.group("name").strip()
        if name.lower() in ("a", "the", "some", "any", "my"):
            return None
        return {"op": "station", "name": name,
                "service": "pandora" if (m.groupdict().get("pre") or m.group("post")) else None}
    return None


def read_bare(text: str) -> dict[str, Any] | None:
    """When read() found nothing: the words might be a saved station's whole
    name ("Play Late Shift Radio + more", or the bare name answering "which
    one?"). Only a candidate -- maybe_station claims it on an exact match
    alone, so "play more Cold Orchard" still reaches the mix reader. Pure."""
    t = _clean(text)
    if not t or read(text) is not None or _QUESTION.match(t):
        return None
    said = _LEAD.sub("", t, count=1).strip() or t
    t = _plain(said)
    service = None
    sv = _SERVICE_SUFFIX.search(t)
    if sv:
        t, service = t[:sv.start()].strip(), "pandora"
    m = _MAYBE_STATION.match(t)
    if m and len(m.group("name").split()) <= _MAYBE_MAX_WORDS:
        out = {"op": "maybe_station", "name": m.group("name").strip()}
        whole = _MAYBE_STATION.match(said)
        if whole and whole.group("name").strip() != out["name"]:
            out["said"] = whole.group("name").strip()    # a name that ends in "again" is still its name
        if service:
            out["service"] = service
        return out
    return None


# --- the current song ------------------------------------------------------------

def _song_of(item: Any) -> dict[str, Any] | None:
    """{uri, title, artist, album, album_uri} of a MUSIC item, or None
    (nothing, or ParlorWave's own audio). The one queue-item reader
    (track_ratings.song_of): it knows ma_queue's brief as well as MA's raw
    item (Lab 12-07 D1: "this album" read a brief as a raw item)."""
    import track_ratings as TR
    song = TR.song_of(item)
    if not song:
        return None
    return {"uri": song["uri"], "title": song["title"], "artist": ", ".join(song["artists"]),
            "album": song["album"], "album_uri": song["album_uri"]}


def rate(queue_id: str, up: bool | None, *, state: dict[str, Any],
         rate_fn: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any]:
    """Rate the song playing now on `queue_id` (True up, False down, None
    clear) through the one rating backend (track_ratings): the panel's
    thumbs and these words are the same act. Rating never skips."""
    import track_ratings as TR
    value = TR.UP if up is True else TR.DOWN if up is False else TR.NONE
    song = TR.song_of(state.get("current_item"))
    if not song or state.get("state") not in ("playing", "paused"):
        return {"ok": False, "reason": "nothing_playing",
                "reply": "Nothing is playing for me to rate right now."}
    name = f"“{song['title']}”" if song["title"] else "this song"
    before = TR.view(song["uri"])["rating"]
    if value == TR.NONE and before == "none":
        return {"ok": True, "reason": "no_rating", "reply": f"{name} has no rating to clear."}
    try:
        res = (rate_fn or TR.rate_current)(queue_id, value, state=state)
    except Exception:  # noqa: BLE001
        logger.warning("rating failed", exc_info=True)
        res = {"ok": False}
    if not res.get("ok"):
        return {"ok": False, "reason": "rating_failed",
                "reply": f"I couldn't record a rating for {name} just now."}
    svc = res.get("service")
    ours = not svc and (song["uri"].startswith("library://") or "://" not in song["uri"])
    # MA waits for the service on a thumbs-up only; a thumbs-down or a clear
    # it passes on unconfirmed (Lab 12-07 D3), and the reply says so
    if value == TR.UP:
        line = (f"Sending a thumbs-up for {name} to {svc}." if svc else
                f"Glad you like {name}. I'll play it a little more often." if ours else
                f"Noted: you like {name}.")
    elif value == TR.DOWN:
        line = (f"Noted your thumbs-down for {name}, and passed it to {svc} through Music Assistant; "
                f"{svc} doesn't confirm thumbs-downs, so I can't promise it got there." if svc else
                f"Noted: not a fan of {name}. I won't pick it for your stations again; "
                "ask for it by name any time." if ours else
                f"Noted: not a fan of {name}.")
        line += " It keeps playing; say skip if you want it gone now."
    else:
        line = (f"Cleared your rating for {name} here and asked {svc} to clear it too; "
                f"{svc} doesn't confirm that, so I can't promise it did." if svc else
                f"Cleared your rating for {name}.")
    return {"ok": True, "reason": {TR.UP: "rated_up", TR.DOWN: "rated_down"}.get(value, "rating_cleared"),
            "reply": line, "rating": {"value": TR.word_of(value), "service": svc,
                                      "service_status": res.get("service_status")}}


# --- stations ---------------------------------------------------------------------

def station(queue_id: str | None, name: str, service: str | None, *,
            stations_fn: Callable[[], list[dict[str, Any]]] | None = None,
            start_fn: Callable[[str, str], Any] | None = None,
            station_live_fn: Callable[[], str | None] | None = None,
            stop_fn: Callable[[], Any] | None = None,
            refresh_fn: Callable[..., list[dict[str, Any]]] | None = None,
            quiet_miss: bool = False, refresh: bool = True) -> dict[str, Any] | None:
    """Start one of the account's service stations, or None when none is
    called that (the Request Line's own station flow then answers; with
    `quiet_miss`, the caller's own next look -- a playlist).

    A name the library lacks makes MA re-read the service's saved stations
    first (provider_music.refresh_stations: MA itself re-reads them only
    every 12 hours, so a station saved in the service's app a moment ago was
    "not found", 12-07). With the service named, the answer waits for that
    re-read; without it, the re-read is only started (a ParlorWave station
    of that name is the likelier meaning, and its flow must not wait).
    `refresh` False: the library's list only (a song of that name is looked
    for first; named_last_look re-reads after it)."""
    import request_resolver as RR
    injected = stations_fn is not None
    if refresh_fn is None and not injected:
        refresh_fn = PM.refresh_stations
    if not refresh:
        refresh_fn = None

    def mine(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [s for s in rows if s.get("domain") == service] if service else rows

    all_st = mine((stations_fn or PM.stations)())
    res = RR.match_pandora_station(name, all_st) if all_st else {"status": RR.STATION_NOT_FOUND}
    if res["status"] == RR.STATION_NOT_FOUND and refresh_fn is not None:
        all_st = mine(refresh_fn(service, **({} if service else {"wait_s": 0.0})) or [])
        res = RR.match_pandora_station(name, all_st) if all_st else {"status": RR.STATION_NOT_FOUND}
    if not all_st:
        if service and not quiet_miss:
            return {"ok": False, "reason": "no_service_stations",
                    "reply": (f"I don't see any {PM.display(service)} stations in Music "
                              f"Assistant. Add {PM.display(service)} there and save a "
                              "station first.")}
        return None
    if res["status"] == RR.STATION_NOT_FOUND:
        if service and not quiet_miss:
            names = sorted(s["name"] for s in all_st)
            return {"ok": False, "reason": "station_not_found", "question": True,
                    "reply": (f"I don't see a {PM.display(service)} station called “{name}”, "
                              f"even after asking Music Assistant to check {PM.display(service)} "
                              f"again. Your {PM.display(service)} stations: {_and(names)}. "
                              f"New stations are made in the {PM.display(service)} app.")}
        return None
    if res["status"] == RR.STATION_AMBIGUOUS:
        names = [c["name"] for c in res["candidates"][:3]]
        return {"ok": False, "reason": "station_ambiguous", "question": True,
                "reply": "Which one: " + ", ".join(f"“{n}”" for n in names[:-1])
                         + f" or “{names[-1]}”?", "answers": names}
    return _take_over(queue_id, res["station"], "station", start_fn=start_fn,
                      station_live_fn=station_live_fn, stop_fn=stop_fn)


def _and(names: list[str]) -> str:
    names = [str(n) for n in names if n]
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def _take_over(queue_id: str | None, item: dict[str, Any], kind: str, *,
               start_fn: Callable[[str, str], Any] | None,
               station_live_fn: Callable[[], str | None] | None,
               stop_fn: Callable[[], Any] | None) -> dict[str, Any]:
    """Start a saved station or a library playlist on `queue_id`, replacing
    its queue: a ParlorWave station there stops programming first, and the
    songs that were coming are remembered for "go back to my normal radio"."""
    if not queue_id:
        return {"ok": False, "reason": "no_target",
                "reply": "Choose the speaker first (Settings, Speakers), then ask again."}
    try:
        import station_live
        live_q = (station_live_fn or station_live.active_queue_id)()
        if live_q and live_q == queue_id:
            # a ParlorWave station on this speaker stops programming first:
            # its refills must never land in the service's queue
            (stop_fn or (lambda: station_live.stop_station(reason="provider_station")))()
        if start_fn is None:
            # "go back to my normal radio" puts these songs back (voice V1)
            import voice_play
            voice_play.remember_before_takeover(queue_id)
            PM.start_station(queue_id, item["uri"], name=item["name"], kind=kind)
        else:
            start_fn(queue_id, item["uri"])
    except Exception as exc:  # noqa: BLE001
        logger.warning("provider %s start failed: %s", kind, str(exc)[:200])
        return {"ok": False, "reason": f"{kind}_start_failed",
                "reply": f"Music Assistant didn't start “{item['name']}”, so nothing changed."}
    dom = item.get("domain")
    svc = PM.display(dom) if dom else None
    if kind == "station":
        reply = f"Starting your {svc} station “{item['name']}”."
    else:
        reply = f"Starting your {svc + ' ' if svc else ''}playlist “{item['name']}”."
    if dom == "pandora":
        reply += " If Pandora was playing on another device, it stops there."
    reply += " Say “go back to my normal radio” to come back."
    logger.info("provider_%s_started queue=%s domain=%s", kind, queue_id, dom)
    out = {"ok": True, "reason": f"{kind}_started", "reply": reply,
           kind: {"name": item["name"], "service": svc}}
    return out


def _service_stations(service: str | None, stations_fn, refresh_fn, *,
                      wait: bool) -> list[dict[str, Any]]:
    rows = (stations_fn or PM.stations)() or []
    if refresh_fn is not None:
        rows = refresh_fn(service, **({} if wait else {"wait_s": 0.0})) or rows
    return [s for s in rows if not service or s.get("domain") == service]


def service_info(kind: str, service: str | None, how: bool, *,
                 stations_fn=None, refresh_fn=None, playlists_fn=None,
                 instances_fn=None) -> dict[str, Any]:
    """"What Pandora stations do I have?", "How do I start a Pandora
    station?", "What playlists do I have?": the saved list as Music
    Assistant has it (re-read now), and the words that start one. Never
    builds anything."""
    if refresh_fn is None and stations_fn is None:
        refresh_fn = PM.refresh_stations
    svc = PM.display(service) if service else None
    if service and not any(i["domain"] == service for i in (instances_fn or PM.instances)()):
        return {"ok": True, "reason": "service_not_connected", "question": True,
                "reply": f"{svc} isn't connected in Music Assistant, so I can't play it yet."}
    st = sorted(s["name"] for s in _service_stations(service, stations_fn, refresh_fn, wait=True))
    lists = [p for p in (playlists_fn or PM.playlists)() if not p.get("generated")]
    if kind == "playlists":
        own = [p["name"] for p in lists if not service or p.get("domain") == service]
        if service == "pandora" and not own:
            line = ("Pandora playlists don't come through Music Assistant, so I can't see or play "
                    "them; only your Pandora stations do")
            line += f": {_and(st)}." if st else "."
            other = [p["name"] for p in lists if not p.get("domain")]
            if other:
                line += f" Music Assistant's own playlists: {_and(sorted(other)[:8])}."
            return {"ok": True, "reason": "service_playlists_unavailable", "question": True,
                    "reply": line, "stations": st, "playlists": []}
        if not own:
            return {"ok": True, "reason": "no_playlists", "question": True,
                    "reply": "I don't see any playlists of yours in Music Assistant.",
                    "playlists": []}
        return {"ok": True, "reason": "playlists_listed", "question": True,
                "reply": (f"Your playlists in Music Assistant: {_and(sorted(own)[:10])}. "
                          "Say “play my” and the playlist's name."),
                "playlists": sorted(own)}
    if not st:
        return {"ok": True, "reason": "no_service_stations", "question": True,
                "reply": (f"I don't see any saved {svc + ' ' if svc else ''}stations in Music "
                          f"Assistant. Stations are made in the {svc or 'service'}'s own app."),
                "stations": []}
    count = "one" if len(st) == 1 else str(len(st))
    noun = "station" if len(st) == 1 else "stations"
    line = f"You have {count} {svc + ' ' if svc else ''}{noun}: {_and(st[:8])}"
    line += f", and {len(st) - 8} more." if len(st) > 8 else "."
    example = st[0] if len(st) == 1 else st[-1]
    if how:
        line += (f" To start one, say “play my {example} station on {svc or 'Pandora'}”, and "
                 "“go back to my normal radio” to come back. New stations are made in the "
                 f"{svc or 'service'} app.")
    else:
        line += f" Say “play” and a station's name to start one."
    return {"ok": True, "reason": "stations_listed", "question": True, "reply": line,
            "stations": st}


def service_play(queue_id: str | None, service: str, *, stations_fn=None, refresh_fn=None,
                 start_fn=None, station_live_fn=None, stop_fn=None) -> dict[str, Any]:
    """"Play Pandora": the station this speaker last had from ParlorWave,
    or the only one; with several, which one (a question)."""
    st = _service_stations(service, stations_fn, None, wait=False)
    if not st and (refresh_fn is not None or stations_fn is None):
        st = _service_stations(service, stations_fn, refresh_fn or PM.refresh_stations, wait=True)
    svc = PM.display(service)
    if not st:
        return {"ok": False, "reason": "no_service_stations",
                "reply": f"I don't see any saved {svc} stations in Music Assistant."}
    last = PM.started_station(queue_id) if queue_id else None
    pick = next((s for s in st if last and s.get("uri") == last.get("uri")), None)
    if pick is None and len(st) == 1:
        pick = st[0]
    if pick is None:
        names = sorted(s["name"] for s in st)
        shown = names[:6]
        return {"ok": False, "reason": "station_which", "question": True,
                "reply": f"Which {svc} station: " + ", ".join(shown[:-1]) + f" or {shown[-1]}?",
                "stations": names, "answers": shown}
    return _take_over(queue_id, pick, "station", start_fn=start_fn,
                      station_live_fn=station_live_fn, stop_fn=stop_fn)


def playlist(queue_id: str | None, name: str, service: str | None, *, playlists_fn=None,
             stations_fn=None, refresh_fn=None, start_fn=None, station_live_fn=None,
             stop_fn=None, allow_station: bool = False,
             song_next: bool = False) -> dict[str, Any] | None:
    """"Play my Late Shift playlist" (Music Assistant's library playlists),
    or "Play my Late Shift on Pandora" (a saved station first, then a
    playlist). A Pandora playlist is not in Music Assistant (MA's Pandora
    provider offers stations only): said plainly, with the stations that
    can play, never a guess or a different list played instead.

    `song_next` ("Play Night Drive on Pandora"): no saved station
    or playlist has that name, so it is None -- the Request Line looks for a
    SONG of that name on the service next (mix_api), and only then re-reads
    the stations (named_last_look). A name is never refused as a playlist
    before the song catalogue is searched."""
    import request_resolver as RR
    if allow_station:
        out = station(queue_id, name, service, stations_fn=stations_fn, start_fn=start_fn,
                      station_live_fn=station_live_fn, stop_fn=stop_fn, refresh_fn=refresh_fn,
                      quiet_miss=True, refresh=not song_next)
        if out is not None:
            return out
    lists = [p for p in (playlists_fn or PM.playlists)()
             if not service or p.get("domain") == service]
    res = RR.match_pandora_station(name, lists) if lists else {"status": RR.STATION_NOT_FOUND}
    if res["status"] == RR.STATION_SELECTED:
        return _take_over(queue_id, res["station"], "playlist", start_fn=start_fn,
                          station_live_fn=station_live_fn, stop_fn=stop_fn)
    if res["status"] == RR.STATION_AMBIGUOUS:
        names = [c["name"] for c in res["candidates"][:3]]
        return {"ok": False, "reason": "playlist_ambiguous", "question": True,
                "reply": "Which one: " + ", ".join(f"“{n}”" for n in names[:-1])
                         + f" or “{names[-1]}”?"}
    if song_next and service:
        return None
    if service == "pandora" or not service:
        st = sorted(s["name"] for s in _service_stations("pandora", stations_fn, None, wait=False))
        if service == "pandora" or st:
            if service == "pandora":
                line = (f"I can't play “{name}”: Pandora playlists don't come through Music "
                        "Assistant, only Pandora stations do")
            else:
                line = (f"I don't see a playlist called “{name}” in Music Assistant. If it's a "
                        "Pandora playlist, those don't come through Music Assistant, only "
                        "Pandora stations do")
            line += f" ({_and(st)})." if st else "."
            line += " Nothing changed."
            return {"ok": False, "reason": "service_playlist_unavailable", "question": True,
                    "reply": line, "stations": st}
    return {"ok": False, "reason": "playlist_not_found", "question": True,
            "reply": f"I don't see a playlist called “{name}” in Music Assistant. Nothing changed."}


def named_last_look(queue_id: str | None, name: str, service: str, *, stations_fn=None,
                    refresh_fn=None, start_fn=None, station_live_fn=None,
                    stop_fn=None) -> dict[str, Any]:
    """"Play <name> on Pandora" after neither a saved station, a playlist
    nor a song of that name was found: the service's stations re-read (one
    saved in its app a moment ago, 12-08), then the honest answer."""
    out = station(queue_id, name, service, stations_fn=stations_fn, start_fn=start_fn,
                  station_live_fn=station_live_fn, stop_fn=stop_fn, refresh_fn=refresh_fn,
                  quiet_miss=True)
    if out is not None:
        return out
    svc = PM.display(service)
    st = sorted(s["name"] for s in _service_stations(service, stations_fn, None, wait=False))
    line = f"I don't see a song or a station called “{name}” on {svc}."
    if st:
        line += f" Your {svc} stations: {_and(st)}."
    return {"ok": False, "reason": "not_on_service", "question": True,
            "reply": line + " Nothing changed.", "stations": st}


def maybe_station(queue_id: str | None, name: str, *, stations_fn=None, instances_fn=None,
                  start_fn=None, station_live_fn=None, stop_fn=None,
                  service: str | None = None, said: str | None = None) -> dict[str, Any] | None:
    """"Play Late Shift Radio + more", or a station's bare name answering
    "which one?": a saved station only when the words are its whole name.
    Anything else is not this module's (None), and costs one library read
    only when a service is connected."""
    import request_resolver as RR
    if stations_fn is None and not (instances_fn or PM.instances)():
        return None
    rows = [s for s in (stations_fn or PM.stations)() if not service or s.get("domain") == service]
    hit = []
    for want in [RR._norm(n) for n in (said, name) if n]:     # the words as said first
        hit = [s for s in rows if RR._norm(s.get("name")) == want]
        if hit:
            break
    if len(hit) != 1:
        return None
    return _take_over(queue_id, hit[0], "station", start_fn=start_fn,
                      station_live_fn=station_live_fn, stop_fn=stop_fn)


def names_saved_station(text: str, *, stations_fn=None, instances_fn=None) -> bool:
    """Do these words name one of the account's saved stations, the way the
    Request Line would start it (read/read_bare, then station's or
    maybe_station's own match)? The voice door asks before playing a library
    block NOW: "Play <a saved station>" is that station, not the library's
    songs by the same artist. False when no service is
    connected (no library read) or the list cannot be read."""
    import request_resolver as RR
    ask = read(text) or read_bare(text)
    if not ask or ask.get("op") not in ("station", "maybe_station"):
        return False
    try:
        if stations_fn is None and not (instances_fn or PM.instances)():
            return False
        rows = [s for s in (stations_fn or PM.stations)()
                if not ask.get("service") or s.get("domain") == ask["service"]]
    except Exception:  # noqa: BLE001 - unreadable: the voice door goes on as before
        return False
    if ask["op"] == "station":
        return bool(rows) and RR.match_pandora_station(ask["name"], rows)["status"] == RR.STATION_SELECTED
    wants = {RR._norm(n) for n in (ask.get("said"), ask["name"]) if n}
    return sum(1 for s in rows if RR._norm(s.get("name")) in wants) == 1


# --- albums -----------------------------------------------------------------------

def _album_norm(s: Any) -> str:
    return PM._norm(s)


def find_album(name: str, artist: str | None, *, call: Callable | None = None
               ) -> dict[str, Any]:
    """The library's album first, then a service's when the account allows
    on-demand play. {"status": "found", "album": {uri, name, artist,
    service}} | {"status": "unavailable", "service"} | {"status": "none"}."""
    c = call or PM._call
    q = f"{artist} {name}".strip() if artist else name
    try:
        res = c("music/search", {"search_query": q, "media_types": ["album"], "limit": 20},
                timeout=PM.SEARCH_TIMEOUT_S) or {}
    except Exception:  # noqa: BLE001
        return {"status": "none"}
    albums = res.get("albums") if isinstance(res, dict) else res
    want, want_a = _album_norm(name), _album_norm(artist)
    hits = []
    for a in albums or []:
        if not isinstance(a, dict) or not a.get("uri") or _album_norm(a.get("name")) != want:
            continue
        arts = " ".join(_album_norm(x.get("name")) for x in a.get("artists") or []
                        if isinstance(x, dict))
        if want_a and want_a not in arts and arts not in want_a:
            continue
        hits.append(a)
    if not hits:
        return {"status": "none"}
    local = [a for a in hits if str(a["uri"]).startswith("library://")]
    pick = local[0] if local else None
    if pick is None:
        svc = [a for a in hits if PM.domain_of(a["uri"]) in PM.ON_DEMAND_DOMAINS]
        if not svc:
            return {"status": "none"}
        dom = PM.domain_of(svc[0]["uri"])
        insts = [i for i in PM.instances(call=call) if i["domain"] == dom]
        if not PM.finite_next_kept_on_dynamic() or any(
                PM.on_demand_known(i["instance_id"]) is False for i in insts):
            return {"status": "unavailable", "service": PM.display(dom)}
        pick = svc[0]
    arts = ", ".join(x.get("name") for x in pick.get("artists") or []
                     if isinstance(x, dict) and x.get("name"))
    return {"status": "found", "album": {"uri": str(pick["uri"]), "name": str(pick.get("name")),
                                         "artist": arts,
                                         "service": PM.domain_of(pick["uri"])}}


def album_next(queue_id: str, album: dict[str, Any], *, state_fn: Callable | None = None,
               insert_fn: Callable | None = None) -> dict[str, Any]:
    """Put a whole album NEXT on `queue_id`, under the same rules as a song
    request (pandora_runtime.request_next): only while playing, never next
    to program audio, MA's buffer still on the current song, no listener
    request waiting, the queue re-read just before the one insert."""
    import ma_queue
    import pandora_runtime as PR
    read = state_fn or ma_queue.queue_state
    try:
        st = read(queue_id) or {}
    except Exception:  # noqa: BLE001
        st = {}
    if st.get("state") != "playing":
        return {"ok": False, "reason": "nothing_playing"}
    if st.get("is_dynamic") is True and not PM.finite_next_kept_on_dynamic():
        return {"ok": False, "reason": "dynamic_queue"}
    if PR._program(st.get("current_item")) or PR._program(st.get("next_item")):
        return {"ok": False, "reason": "program_on_air"}
    if not ma_queue.insertion_gate_open(st):
        return {"ok": False, "reason": "next_already_buffered"}
    if PR._PENDING.get(queue_id):
        return {"ok": False, "reason": "request_pending"}
    again = read(queue_id) or {}
    if (PR._id_of(again.get("current_item")) != PR._id_of(st.get("current_item"))
            or not ma_queue.insertion_gate_open(again)):
        return {"ok": False, "reason": "queue_changed"}
    try:
        (insert_fn or (lambda q, u: ma_queue._api(
            "player_queues/play_media", {"queue_id": q, "media": u, "option": "next"})))(
                queue_id, album["uri"])
    except Exception as exc:  # noqa: BLE001
        if PM.domain_of(album["uri"]):
            PM.refused_on_demand(album["uri"])
        logger.warning("album next refused: %s", str(exc)[:200])
        return {"ok": False, "reason": "insert_failed"}
    return {"ok": True, "reason": "album_next"}


_ALBUM_SAY = {
    "nothing_playing": "Start something playing first; an album goes in after the song playing now.",
    "dynamic_queue": ("This Music Assistant version rebuilds a station around anything I add, "
                      "so I can't line an album up on it."),
    "program_on_air": "A break or the news has the next spot. Ask me again after it.",
    "next_already_buffered": "The next song's already loaded. Ask me again when it starts.",
    "request_pending": "A request is already lined up. Let it play first, then ask again.",
    "queue_changed": "The queue changed while I looked. Ask me again.",
    "insert_failed": "Music Assistant didn't take that album, so nothing changed.",
}


def album(queue_id: str | None, ask: dict[str, Any], *, state: dict[str, Any],
          find_fn: Callable[..., dict[str, Any]] | None = None,
          next_fn: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any]:
    if not queue_id:
        return {"ok": False, "reason": "no_target",
                "reply": "Nothing is playing for me to line an album up on right now."}
    if ask.get("this"):
        song = _song_of(state.get("current_item"))
        if not song or not song["album_uri"]:
            return {"ok": False, "reason": "no_album",
                    "reply": "I can't tell which album this song is from."}
        dom = PM.domain_of(song["album_uri"])
        if dom and (not PM.finite_next_kept_on_dynamic() or any(
                PM.on_demand_known(i["instance_id"]) is False
                for i in PM.instances() if i["domain"] == dom)):
            return {"ok": False, "reason": "on_demand_unavailable",
                    "reply": (f"Your {PM.display(dom)} account doesn't let me play whole "
                              "albums on request, so nothing changed.")}
        alb = {"uri": song["album_uri"], "name": song["album"], "artist": song["artist"],
               "service": dom}
    else:
        found = (find_fn or find_album)(ask.get("name") or "", ask.get("artist"))
        if found["status"] == "unavailable":
            return {"ok": False, "reason": "on_demand_unavailable",
                    "reply": (f"That album isn't in your library, and your "
                              f"{found['service']} account doesn't let me play albums on "
                              "request.")}
        if found["status"] != "found":
            by = f" by {ask['artist']}" if ask.get("artist") else ""
            return {"ok": False, "reason": "album_not_found",
                    "reply": f"I couldn't find the album “{ask.get('name')}”{by}."}
        alb = found["album"]
    out = (next_fn or album_next)(queue_id, alb)
    if not out.get("ok"):
        return {"ok": False, "reason": out.get("reason"),
                "reply": _ALBUM_SAY.get(out.get("reason"), "That didn't work, so nothing changed.")}
    by = f" by {alb['artist']}" if alb.get("artist") else ""
    src = f" from {PM.display(alb['service'])}" if alb.get("service") else ""
    reply = f"Up next{src}: the album “{alb['name']}”{by}, in order."
    reply += (" Your station picks up again after it." if ask.get("back")
              or state.get("is_dynamic") else "")
    return {"ok": True, "reason": "album_next", "reply": reply.strip(),
            "album": {"name": alb["name"], "artist": alb.get("artist"),
                      "service": PM.display(alb["service"]) if alb.get("service") else None}}


# --- the door -----------------------------------------------------------------------

def handle(text: str, queue_id: str | None, *,
           state_fn: Callable[[str], dict[str, Any]] | None = None,
           **deps: Any) -> dict[str, Any] | None:
    """mix_api's first look: an answer {handled, ok, reason, reply} or None."""
    ask = read(text) or read_bare(text)
    if ask is None:
        return None
    op = ask["op"]
    take = ("start_fn", "station_live_fn", "stop_fn")

    def pick(*names: str) -> dict[str, Any]:
        return {k: v for k, v in deps.items() if k in names}

    if op == "maybe_station":
        out = maybe_station(queue_id, ask["name"], service=ask.get("service"), said=ask.get("said"),
                            **pick("stations_fn", "instances_fn", *take))
        return None if out is None else {"handled": True, **out}
    if op == "service_info":
        out = service_info(ask["kind"], ask["service"], ask["how"],
                           **pick("stations_fn", "refresh_fn", "playlists_fn", "instances_fn"))
        return {"handled": True, **out}
    if op == "service_play":
        return {"handled": True, **service_play(queue_id, ask["service"],
                                                **pick("stations_fn", "refresh_fn", *take))}
    if op in ("playlist", "named"):
        out = playlist(queue_id, ask["name"], ask["service"], allow_station=op == "named",
                       song_next=op == "named",
                       **pick("playlists_fn", "stations_fn", "refresh_fn", *take))
        return None if out is None else {"handled": True, **out}
    if op == "normal":
        if not queue_id:
            return {"handled": True, "ok": False, "reason": "no_target",
                    "reply": "Choose a speaker for ParlorWave first, then ask again."}
        import voice_play
        out = (deps.get("normal_fn") or voice_play.back_to_normal)(queue_id)
        # already normal: a running mix may still be what the listener means
        # ("back to normal" ends it) -- the mix reader looks first, and this
        # answer stands only when it has nothing to say
        return {"handled": True, **out, "defer": out.get("reason") == "already_normal"}
    state: dict[str, Any] = {}
    if queue_id:
        try:
            import ma_queue
            state = (state_fn or ma_queue.queue_state)(queue_id) or {}
        except Exception:  # noqa: BLE001
            state = {}
    if ask["op"] == "rate":
        if not queue_id:
            out = {"ok": False, "reason": "no_target",
                   "reply": "Nothing is playing for me to rate right now."}
        else:
            out = rate(queue_id, ask["up"], state=state, **{k: v for k, v in deps.items()
                                                            if k in ("rate_fn",)})
    elif ask["op"] == "station":
        out = station(queue_id, ask["name"], ask["service"],
                      **pick("stations_fn", "refresh_fn", *take))
        if out is None:
            return None
    else:
        out = album(queue_id, ask, state=state,
                    **{k: v for k, v in deps.items() if k in ("find_fn", "next_fn")})
    return {"handled": True, **out}


def mirror_thumb(action: str, artist: str | None, title: str | None, *,
                 target_fn: Callable[[], dict[str, Any]] | None = None,
                 state_fn: Callable[[str], dict[str, Any]] | None = None,
                 rate_fn: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """The Home Assistant thumbs services (POST /feedback): when the song
    playing on the DJ's speaker IS the rated one (same title, same artist
    when given), rate THAT song through track_ratings -- its URI is the
    identity, and a service song goes to its service. Returns the rating
    answer, else None (the caller falls back to artist + title). Never
    raises."""
    import track_ratings as TR
    value = {"thumbs_up": TR.UP, "thumbs_down": TR.DOWN}.get(action)
    if value is None:
        return None
    try:
        import ma_queue
        import output_target
        tgt = (target_fn or (lambda: output_target.resolve(None, require_playing=True)))()
        if not tgt.get("ok"):
            return None
        st = (state_fn or ma_queue.queue_state)(tgt["queue_id"]) or {}
        song = TR.song_of(st.get("current_item"))
        if not song or not TR.same_song(title, song):
            return None
        names = PM._norm(", ".join(song["artists"]))
        if artist and PM._norm(artist) not in names and names not in PM._norm(artist):
            return None
        res = (rate_fn or TR.rate_current)(tgt["queue_id"], value, state=st)
        return res if res.get("ok") else None
    except Exception:  # noqa: BLE001
        logger.debug("rating through the playing song failed", exc_info=True)
    return None