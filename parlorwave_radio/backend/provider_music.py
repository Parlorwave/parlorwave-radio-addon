"""Music services Music Assistant connects ParlorWave to (Pandora first).

ParlorWave never signs in to a music service, streams from one, or enforces
or works around any subscription rule. Everything here goes through Music
Assistant's own API, and only what MA exposes is used:

  * which services are configured (`providers`), and their display names;
  * the account's library stations (`music/radios/library_items`), started
    with `player_queues/play_media` (`replace`);
  * which services take thumbs (FEEDBACK_DOMAINS); the thumb itself is
    track_ratings' (`music/favorites/set_item`, in the background: MA answers
    OK even when the service did not take it, so it is "sent to Pandora",
    never "Pandora confirmed");
  * on-demand songs and albums (`music/search`), which a service may allow
    only on some plans. Whether THIS account allows them is learned from
    the answers (a search that returns the service's own tracks: yes; one
    that returns none without an error: no), cached per provider instance,
    and asked again at most once a day after a "no";
  * the account's best stream quality, read only
    (`config/providers/get_entries` / `get_value`). ParlorWave writes no MA
    configuration and never reloads a provider: after a plan change the
    Owner reloads the service in MA.

Provider-independent by construction: the service-specific facts are the
tables below (which domains forward thumbs, which may allow on-demand play,
what to call them and what to disclose). A new service is a table row.

Pandora (Owner, 2026-12-07): supported as an optional Music Assistant
provider. Music Assistant's Pandora integration is unofficial; a paid
Pandora subscription is recommended. ParlorWave says nothing about, and
does nothing with, advertising or skip limits.
"""
from __future__ import annotations

import logging
import threading
import time
import unicodedata
import re
from typing import Any, Callable

logger = logging.getLogger("musicbrain")

#: Domains whose thumbs MA forwards to the service (favorites/set_item with
#: True / False / None).
FEEDBACK_DOMAINS = ("pandora",)
#: Domains whose catalogue MA can search for on-demand play, when the
#: account's plan allows it.
ON_DEMAND_DOMAINS = ("pandora",)
DISPLAY = {"pandora": "Pandora"}
#: Shown wherever the service is shown (Settings, help). Plain facts only.
DISCLOSURE = {
    "pandora": ("Pandora reaches ParlorWave through Music Assistant's Pandora "
                "provider, which is unofficial: it is not made or supported by "
                "Pandora. A paid Pandora subscription is recommended. Songs "
                "and albums on request need a plan that includes them."),
}
#: How to make MA notice a plan change (ParlorWave never does it itself).
PLAN_CHANGE_HELP = {
    "pandora": ("After changing your Pandora plan, reload the Pandora provider "
                "in Music Assistant (Settings, Providers, Pandora) and pick the "
                "quality there."),
}

PROVIDERS_TTL_S = 300.0
ON_DEMAND_RETRY_S = 24 * 3600.0
SEARCH_TIMEOUT_S = 6.0
FEEDBACK_TIMEOUT_S = 180.0       # the stand-in took 140 s for a thumbs up
SEARCH_LIMIT = 10

_LOCK = threading.Lock()
_PROVIDERS: tuple[float, list[dict[str, Any]]] | None = None
#: instance_id -> {"on_demand": bool, "at": monotonic seconds}
_ON_DEMAND: dict[str, dict[str, Any]] = {}


def _call(command: str, args: dict[str, Any] | None = None,
          timeout: float | None = None) -> Any:
    import ma_queue
    return ma_queue._api(command, args, timeout=timeout)


def reset() -> None:
    """Forget every cache (tests, and a provider reload the Owner made)."""
    global _PROVIDERS
    with _LOCK:
        _PROVIDERS = None
        _ON_DEMAND.clear()
        _STARTED.clear()
        _SYNC_AT.clear()


# --- identity ---------------------------------------------------------------------

def domain_of(value: Any) -> str | None:
    """The service domain a uri, provider instance id or item belongs to:
    'pandora' for `pandora://track/..`, `pandora--x1://..` or
    'pandora--x1'; None for the library, files, ParlorWave's own audio or
    anything unknown."""
    if isinstance(value, dict):
        mi = value.get("media_item") if isinstance(value.get("media_item"), dict) else {}
        value = mi.get("uri") or value.get("uri") or mi.get("provider") or value.get("provider")
    s = str(value or "").strip().lower()
    if not s:
        return None
    head = s.split("://", 1)[0]
    dom = head.split("--", 1)[0]
    known = set(FEEDBACK_DOMAINS) | set(ON_DEMAND_DOMAINS) | set(DISPLAY)
    return dom if dom in known else None


def display(domain: str | None) -> str:
    return DISPLAY.get(domain or "", (domain or "the music service").title())


def finite_next_kept_on_dynamic() -> bool:
    """Does the connected MA keep a finite item sent NEXT on a dynamic queue
    (a Pandora station, an Endless Mix)? The V1 rule: MA 2.11.0rc3 or later
    (queue_compat.FIXED_IN_MA). On 2.10 such an item rebuilds the queue.
    Unknown server: no."""
    try:
        import queue_compat
        raw = (queue_compat._identity() or {}).get("server_version")
        return bool(queue_compat.FIXED_IN_MA
                    and queue_compat.version_at_least(raw, queue_compat.FIXED_IN_MA))
    except Exception:  # noqa: BLE001
        return False


def native_station_recovery() -> bool:
    """Does the connected MA bring a dry service station back by itself?
    MA 2.11.0rc3 does, within about six seconds of the service answering
    again, even after the queue went idle (Lab 12-07, WP7 B and C), so
    ParlorWave's own restart would only race it. Same version line as
    finite_next_kept_on_dynamic; unknown server: no."""
    return finite_next_kept_on_dynamic()


# --- which services are connected ---------------------------------------------------

def instances(*, call: Callable | None = None, fresh: bool = False) -> list[dict[str, Any]]:
    """The connected music-service instances this module knows how to use:
    [{instance_id, domain, name, available}]. Cached PROVIDERS_TTL_S; an
    unreadable MA is an empty list (nothing offered, nothing broken)."""
    global _PROVIDERS
    now = time.monotonic()
    with _LOCK:
        if not fresh and _PROVIDERS and now - _PROVIDERS[0] < PROVIDERS_TTL_S:
            return list(_PROVIDERS[1])
    try:
        rows = (call or _call)("providers") or []
    except Exception:  # noqa: BLE001
        return []
    known = set(FEEDBACK_DOMAINS) | set(ON_DEMAND_DOMAINS)
    out = []
    for p in rows if isinstance(rows, list) else []:
        if not isinstance(p, dict) or p.get("type") not in (None, "music"):
            continue
        dom = str(p.get("domain") or "")
        if dom not in known:
            continue
        out.append({"instance_id": str(p.get("instance_id") or dom), "domain": dom,
                    "name": str(p.get("name") or display(dom)),
                    "available": p.get("available") is not False})
    with _LOCK:
        _PROVIDERS = (now, out)
    return list(out)


def on_demand_known(instance_id: str) -> bool | None:
    """What this account was last seen to allow (None: not learned yet, or a
    "no" older than a day, which is worth asking again)."""
    with _LOCK:
        rec = _ON_DEMAND.get(instance_id)
    if not rec:
        return None
    if rec["on_demand"] is False and time.monotonic() - rec["at"] > ON_DEMAND_RETRY_S:
        return None
    return rec["on_demand"]


def learn_on_demand(instance_id: str, allowed: bool) -> None:
    with _LOCK:
        old = _ON_DEMAND.get(instance_id)
        _ON_DEMAND[instance_id] = {"on_demand": bool(allowed), "at": time.monotonic()}
    if not old or old["on_demand"] != bool(allowed):
        logger.info("provider_on_demand instance=%s allowed=%s", instance_id, allowed)


def quality(instance_id: str, domain: str, *, call: Callable | None = None) -> dict[str, Any]:
    """{"high_allowed": bool|None, "in_use": str|None}, read only. The
    account allows High when MA's `quality` entry offers `high` not
    disabled; the provider's own value says what is in use."""
    c = call or _call
    out: dict[str, Any] = {"high_allowed": None, "in_use": None}
    try:
        entries = c("config/providers/get_entries",
                    {"provider_domain": domain, "instance_id": instance_id}) or []
        for e in entries if isinstance(entries, list) else []:
            if isinstance(e, dict) and e.get("key") == "quality":
                for opt in e.get("options") or []:
                    if isinstance(opt, dict) and opt.get("value") == "high":
                        out["high_allowed"] = opt.get("disabled") is not True
                if e.get("value") is not None:
                    out["in_use"] = str(e.get("value"))
    except Exception:  # noqa: BLE001
        return out
    if out["in_use"] is None:
        try:
            v = c("config/providers/get_value", {"instance_id": instance_id, "key": "quality"})
            out["in_use"] = None if v is None else str(v)
        except Exception:  # noqa: BLE001
            pass
    return out


def status(*, call: Callable | None = None) -> dict[str, Any]:
    """The Settings view: every connected service with its disclosure, what
    the account was seen to allow and its stream quality. Read only."""
    rows = []
    for inst in instances(call=call):
        dom = inst["domain"]
        rows.append({**inst, "display": display(dom),
                     "disclosure": DISCLOSURE.get(dom, ""),
                     "plan_change_help": PLAN_CHANGE_HELP.get(dom, ""),
                     "on_demand": on_demand_known(inst["instance_id"]),
                     "quality": quality(inst["instance_id"], dom, call=call),
                     "finite_next_kept": finite_next_kept_on_dynamic()})
    return {"ok": True, "services": rows}


# --- stations ---------------------------------------------------------------------

def stations(*, call: Callable | None = None) -> list[dict[str, Any]]:
    """The account's library stations of every connected service:
    [{name, uri, domain}]. Never creates or seeds one (no service offers it
    through MA)."""
    try:
        rows = (call or _call)("music/radios/library_items", {"limit": 500}) or []
    except Exception:  # noqa: BLE001
        return []
    if isinstance(rows, dict):
        rows = rows.get("items") or []
    out = []
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict) or not r.get("name"):
            continue
        dom = None
        uri = ""
        for m in r.get("provider_mappings") or []:
            d = domain_of(m.get("provider_instance") or m.get("provider_domain"))
            if d:
                dom = d
                uri = f"{m.get('provider_instance')}://radio/{m.get('item_id')}" \
                    if m.get("provider_instance") and m.get("item_id") else ""
                break
        if not dom:
            continue
        out.append({"name": str(r["name"]), "uri": str(r.get("uri") or uri),
                    "domain": dom})
    return out


#: Music Assistant re-reads a service's saved stations on its own schedule
#: (every 12 hours for Pandora on MA 2.11), so a station saved in the
#: service's own app is not in MA's library until then. When a listener asks
#: for one that is not there, or asks which they have, ParlorWave asks MA to
#: re-read that service's stations now (`music/sync`, radios only -- MA's own
#: task, the same one its schedule runs) and reads the library again. At most
#: once a minute per service instance.
SYNC_MIN_INTERVAL_S = 60.0
SYNC_WAIT_S = 6.0
SYNC_POLL_S = 1.5
#: instance_id -> monotonic seconds of the last sync ParlorWave asked for
_SYNC_AT: dict[str, float] = {}


def refresh_stations(domain: str | None = None, *, call: Callable | None = None,
                     wait_s: float = SYNC_WAIT_S, poll_s: float = SYNC_POLL_S,
                     sleep: Callable[[float], Any] = time.sleep,
                     clock: Callable[[], float] = time.monotonic) -> list[dict[str, Any]]:
    """The library's stations after asking MA to re-read `domain`'s (every
    connected service's when None). Waits up to `wait_s` for the list to
    change, then returns whatever the library holds. A sync MA refuses, or
    one asked for under a minute ago, is simply not asked again: the list
    read is still returned. Never raises."""
    c = call or _call
    before = stations(call=c)
    try:
        inst = [i["instance_id"] for i in instances(call=c)
                if domain is None or i["domain"] == domain]
    except Exception:  # noqa: BLE001
        inst = []
    now = clock()
    with _LOCK:
        due = [i for i in inst if now - _SYNC_AT.get(i, -1e9) >= SYNC_MIN_INTERVAL_S]
        for i in due:
            _SYNC_AT[i] = now
    if not due:
        return before
    try:
        c("music/sync", {"media_types": ["radio"], "providers": due})
    except Exception as exc:  # noqa: BLE001
        logger.info("station sync not taken: %s", str(exc)[:160])
        return before
    logger.info("station sync asked for %s", ",".join(due))
    names = sorted(s["name"] for s in before)
    waited = 0.0
    latest = before
    while waited < wait_s:
        sleep(poll_s)
        waited += poll_s
        latest = stations(call=c)
        if sorted(s["name"] for s in latest) != names:
            break
    return latest


def playlists(*, call: Callable | None = None) -> list[dict[str, Any]]:
    """The playlists in Music Assistant's library: [{name, uri, domain,
    generated}]. `domain` is the service a playlist comes from (None for
    MA's own and local files); `generated` marks MA's built-in generated
    lists ("Recently played tracks", ...). Pandora's MA provider exposes no
    playlists (MA 2.11: stations only), so a Pandora playlist is never here
    -- callers say so instead of guessing. Never raises."""
    try:
        rows = (call or _call)("music/playlists/library_items", {"limit": 500}) or []
    except Exception:  # noqa: BLE001
        return []
    if isinstance(rows, dict):
        rows = rows.get("items") or []
    out = []
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict) or not r.get("name") or not r.get("uri"):
            continue
        dom = None
        for m in r.get("provider_mappings") or []:
            dom = domain_of(m.get("provider_instance") or m.get("provider_domain")) or dom
        out.append({"name": str(r["name"]), "uri": str(r["uri"]), "domain": dom,
                    "generated": str(r.get("owner") or "") == "Music Assistant"})
    return out


#: queue_id -> {"uri", "at"}: the service station ParlorWave started there
#: (the only stations it may restart when they run dry). Process memory.
_STARTED: dict[str, dict[str, Any]] = {}


def start_station(queue_id: str, uri: str, *, call: Callable | None = None,
                  name: str | None = None, kind: str = "station") -> None:
    """Play a service's station on `queue_id`, replacing what is queued
    there (P3). Raises on MA's refusal; nothing else is touched. `name` and
    `kind` ("station" | "playlist") are remembered for Now Playing's
    programming line."""
    if not (queue_id and uri):
        raise ValueError("queue_id and uri required")
    (call or _call)("player_queues/play_media",
                    {"queue_id": queue_id, "media": uri, "option": "replace"})
    with _LOCK:
        _STARTED[queue_id] = {"uri": uri, "at": time.time(), "name": name, "kind": kind}


def started_station(queue_id: str) -> dict[str, Any] | None:
    with _LOCK:
        rec = _STARTED.get(queue_id)
    return dict(rec) if rec else None


def forget_station(queue_id: str) -> None:
    with _LOCK:
        _STARTED.pop(queue_id, None)


# --- on demand -----------------------------------------------------------------------

# an album that is itself a live, demo or session record: every song on it
# is an alternate whatever its own label says
_ALT_ALBUM = re.compile(r"\b(live|unplugged|demos?|sessions?|rehearsals?|outtakes?|"
                        r"karaoke|instrumentals?)\b", re.I)
# a parenthesis that credits people, not a recording
_CREDIT = re.compile(r"^(feat|ft|featuring|with)\b", re.I)
# among alternates: a studio derivative, then a performance, then a work tape
_WORK_TAPE = re.compile(r"\b(demo|takes?|rehearsal|rough mix|writing|riff tapes?|outtake|work(ing)? tape)\b", re.I)
_PERFORMANCE = re.compile(r"\b(live|acoustic|unplugged|session)\b", re.I)
# what a listener may ask for by name ("the live version of ...")
ASKABLE = ("live", "acoustic", "unplugged", "demo", "remix", "instrumental", "radio edit")
# a recording made to sound like someone else's: a cover, a tribute, karaoke,
# a lullaby or 8-bit rendition. A search by title alone lists them beside the
# real thing (a covers album, a tribute album and lullaby
# versions sat beside the original); they are never
# offered when the listener named no artist, unless nothing else is there.
_IMITATION = re.compile(r"\b(covers?|covered|tributes?|karaoke|lullab(?:y|ies)|in the style of|"
                        r"originally performed|made famous|as performed|8[- ]?bit|emulation|"
                        r"arr\.|arranged for|guitar version|piano version)\b", re.I)


def _norm(s: Any) -> str:
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode()
    s = re.sub(r"\s*[\(\[].*?[\)\]]", " ", s.lower())
    s = re.sub(r"\s+-\s+.*$", " ", s)
    s = s.replace("&", " and ")
    return " ".join(re.findall(r"[a-z0-9]+", s))


_SUBTITLE_SEP = re.compile(r"\.{2,}|…|:|\s[-–—]\s")


def _main_title(name: Any) -> str:
    """The title before a subtitle separator ("Salt Road...The Long Way
    Round" -> "salt road"), normalised; "" when there is no subtitle."""
    parts = _SUBTITLE_SEP.split(str(name or ""), maxsplit=1)
    return _norm(parts[0]) if len(parts) == 2 else ""


def _artists(t: dict[str, Any]) -> str:
    arts = t.get("artists") or []
    return " ".join(_norm(a.get("name")) for a in arts if isinstance(a, dict))


def _labels(t: dict[str, Any]) -> list[str]:
    """What names this recording apart from the song: MA's `version`, every
    parenthesis of the name, and a " - " tail ("Take 15 - January 21st,
    1991"), credits left out."""
    name = str(t.get("name") or "")
    out = [str(t.get("version") or "")]
    out += re.findall(r"[\(\[]([^\)\]]*)[\)\]]", name)
    tail = re.split(r"\s+-\s+", re.sub(r"\s*[\(\[].*?[\)\]]", "", name), maxsplit=1)
    if len(tail) == 2:
        out.append(tail[1])
    return [x.strip() for x in out if x.strip() and not _CREDIT.match(x.strip())]


def _grade(t: dict[str, Any]) -> int:
    """0 the plain recording, 1 a remaster of it (the same recording), 2 an
    alternate: live, demo, acoustic, a take, a rough mix, a remix, an edit
    (the selector's own rule, station_resolver.is_alternate_version, on
    every label; Lab 12-07 D2)."""
    import station_resolver as SR
    album = (t.get("album") or {}) if isinstance(t.get("album"), dict) else {}
    labels = _labels(t)
    if _ALT_ALBUM.search(str(album.get("name") or "")) or any(SR.is_alternate_version(x) for x in labels):
        return 2
    return 1 if labels else 0


def _alternate(t: dict[str, Any]) -> bool:
    return _grade(t) == 2


def _alt_rank(t: dict[str, Any]) -> int:
    album = (t.get("album") or {}) if isinstance(t.get("album"), dict) else {}
    text = " ".join(_labels(t) + [str(album.get("name") or "")])
    return 2 if _WORK_TAPE.search(text) else 1 if _PERFORMANCE.search(text) else 0


def label_of(t: dict[str, Any]) -> str:
    """The recording's own label as a listener would hear it ("Radio
    Edit", "Live", "2017 Remaster"), or ""."""
    labels = _labels(t)
    return labels[0] if labels else ""


def _artist_ok(t: dict[str, Any], want_a: str) -> bool:
    """The asked artist is one of the credited artists (a band named "We Are
    Not Ines Marlo" is not Ines Marlo), or a whole name inside a joint credit
    ("Mara Quill & The Lantern Keepers")."""
    if not want_a:
        return True
    # a leading "the" on neither side: the reader hands on "cranberries"
    # for "by The Lantern Keepers" (found in Lab qualification)
    want_a = re.sub(r"^the ", "", want_a)
    names = [re.sub(r"^the ", "", _norm(a.get("name")))
             for a in t.get("artists") or [] if isinstance(a, dict)]
    if want_a in names or want_a == " ".join(names):
        return True
    return any(re.search(rf"(^| and | with | x |, )(?:the )?{re.escape(want_a)}($| and | with | x |, )", n)
               for n in names if re.search(r" and | with | x ", n))


def _imitation(t: dict[str, Any]) -> bool:
    album = (t.get("album") or {}) if isinstance(t.get("album"), dict) else {}
    arts = [str(a.get("name") or "") for a in t.get("artists") or [] if isinstance(a, dict)]
    text = " ".join([str(t.get("name") or ""), str(t.get("version") or ""),
                     str(album.get("name") or "")] + arts)
    return bool(_IMITATION.search(text))


def _by_artist(hits: list[dict[str, Any]], known: frozenset[str],
               favor: Callable[[dict[str, Any]], int] | None = None) -> list[dict[str, Any]]:
    """One recording per artist, for "which one?" when the listener named
    no artist: each artist's best entry (studio first), then the
    household's own evidence -- `favor`, a recording played here or rated
    up before (a thumbs down below none) -- then the artists the household
    already has in its library, then the service's own order (one title,
    two well-known artists). Evidence orders the question; it
    never answers it (two artists are still two recordings)."""
    best: dict[str, tuple[int, int, int, dict[str, Any]]] = {}
    for i, t in enumerate(hits):
        a = _artists(t)
        g = _grade(t)
        f = _favor(favor, t)
        if a and (a not in best or (g, -f) < (best[a][0], -best[a][1])):
            best[a] = (g, max(f, best[a][1]) if a in best else f,
                       best[a][2] if a in best else i, t)
    ranked = sorted(best.items(), key=lambda kv: (kv[1][0] >= 2, -kv[1][1],
                                                  kv[0] not in known, kv[1][2]))
    return [t for _a, (_g, _f, _i, t) in ranked]


def _favor(favor: Callable[[dict[str, Any]], int] | None, t: dict[str, Any]) -> int:
    if favor is None:
        return 0
    try:
        return int(favor(t) or 0)
    except Exception:  # noqa: BLE001 - evidence is a nicety, never a failure
        return 0


def _wants(t: dict[str, Any], prefer: str) -> bool:
    album = (t.get("album") or {}) if isinstance(t.get("album"), dict) else {}
    text = " ".join(_labels(t) + [str(album.get("name") or "")]).lower()
    return prefer in text


def match_track(results: list[dict[str, Any]], artist: str | None,
                title: str, *, prefer: str | None = None,
                known: frozenset[str] | set[str] = frozenset(),
                favor: Callable[[dict[str, Any]], int] | None = None) -> dict[str, Any]:
    """PR2's match, pure: {"status": "found", "track"} | {"status":
    "choose", "options": [two candidates]} | {"status": "none"}.
    Same normalised title AND (when given) the artist; other songs that
    share the name are dropped. Each album counts once, by its BEST entry
    (plain, then a remaster, then an alternate; not the first listed). One
    album with the studio recording is found; two are a question. When only
    alternates exist the listener is asked, unless there is just one entry
    in all (Lab 12-07 D2: a rehearsal take was played unasked, and a demo
    hid the 2017 remaster on the same album). `prefer` (one of ASKABLE: the
    listener asked for "the live version") keeps only the recordings that
    say so, and among them the first album's is found.

    With NO artist named, the same title by different artists is a
    different recording, never a choice between albums ("Play
    Night Drive": Marlow Bay's or Copper Tide's?): covers, tributes and
    karaoke are set aside, and two or more artists left are {"status":
    "choose", "by": "artist", "options": one recording per artist},
    ordered by `favor` (the household's own evidence, _by_artist) and then
    `known` artists (normalised library names). A full title that runs on
    past the words ("Holy Ground...The Long Road Home") joins that choice
    only when `favor` speaks for it, so a title that found one recording
    before still does."""
    want_t, want_a = _norm(title), _norm(artist)
    hits = []
    for t in results:
        if not isinstance(t, dict) or not t.get("uri"):
            continue
        if _norm(t.get("name")) != want_t:
            continue
        if not _artist_ok(t, want_a):
            continue
        hits.append(t)
    if not any(_grade(t) < 2 for t in hits):
        # No studio recording under the exact title: the song's full title
        # may run on past it ("Salt Road...The Long Way Round", "Title:
        # Subtitle"). Without this, a live album that prints the short title
        # was the only hit and played unasked. Only when the
        # exact title found no studio take, so a plain title still wins.
        hits += [t for t in results
                 if isinstance(t, dict) and t.get("uri") and t not in hits
                 and _main_title(t.get("name")) == want_t
                 and _artist_ok(t, want_a)]
    if not want_a and hits:
        real = [t for t in hits if not _imitation(t)] or hits
        if prefer:
            real = [t for t in real if _wants(t, prefer)] or real
        if favor is not None:
            real = real + [t for t in results
                           if isinstance(t, dict) and t.get("uri") and t not in real
                           and _main_title(t.get("name")) == want_t
                           and not _imitation(t) and _favor(favor, t) > 0]
        per_artist = _by_artist(real, frozenset(_norm(k) for k in known), favor)
        if len(per_artist) >= 2:
            return {"status": "choose", "by": "artist", "options": per_artist[:2]}
        hits = real
    if prefer:
        asked = [t for t in hits if _wants(t, prefer)]
        if asked:
            return {"status": "found", "track": asked[0]}
    if not hits:
        return {"status": "none"}
    by_album: dict[str, tuple[int, dict[str, Any]]] = {}
    for t in hits:
        album = (t.get("album") or {}) if isinstance(t.get("album"), dict) else {}
        key = _norm(album.get("name")) or str(t.get("uri"))
        g = _grade(t)
        if key not in by_album or g < by_album[key][0]:
            by_album[key] = (g, t)
    ranked = sorted(by_album.values(), key=lambda gt: gt[0])          # stable: the service's order within a grade
    studio = [t for g, t in ranked if g < 2]
    if len(studio) == 1:
        return {"status": "found", "track": studio[0]}
    if len(studio) > 1:
        return {"status": "choose", "options": studio[:2]}
    if len(hits) == 1:
        return {"status": "found", "track": hits[0]}
    alts = sorted(hits, key=_alt_rank)                                # an edit before a live take before a demo
    return {"status": "choose", "options": alts[:2]}


def track_view(t: dict[str, Any]) -> dict[str, Any]:
    """A service track as the request layer's track dict."""
    album = (t.get("album") or {}) if isinstance(t.get("album"), dict) else {}
    arts = [a.get("name") for a in t.get("artists") or [] if isinstance(a, dict) and a.get("name")]
    return {"uri": str(t["uri"]), "title": str(t.get("name") or ""),
            "artist": ", ".join(arts), "album": str(album.get("name") or ""),
            "version": str(t.get("version") or ""), "label": label_of(t),
            "provider": domain_of(t["uri"]),
            "duration": t.get("duration")}


def on_demand_instances(*, call: Callable | None = None) -> list[dict[str, Any]]:
    """Connected services that may play on demand and were not seen to
    refuse it in the last day. Never asks MA anything but `providers`."""
    return [i for i in instances(call=call)
            if i["domain"] in ON_DEMAND_DOMAINS and i["available"]
            and on_demand_known(i["instance_id"]) is not False]


def find_track(artist: str | None, title: str, *, call: Callable | None = None,
               prefer: str | None = None, domain: str | None = None,
               known: frozenset[str] | set[str] = frozenset(),
               favor: Callable[[dict[str, Any]], int] | None = None) -> dict[str, Any]:
    """A song the local library does not have, from a connected service the
    account can play on demand (PR1/PR2). {"status": "found", "track"} |
    {"status": "choose", "options"} | {"status": "none"} (the service has
    no such song) | {"status": "unavailable", "service"} (the account's
    plan does not include on-demand play, or MA is older than 2.11) |
    {"status": "no_service"}. Always MA 2.11 or later. `domain`: only that
    service (the listener named it: "Night Drive on Pandora"). A choice between
    artists carries "by": "artist" (match_track)."""
    insts = [i for i in instances(call=call) if i["domain"] in ON_DEMAND_DOMAINS
             and i["available"] and (domain is None or i["domain"] == domain)]
    if not insts:
        return {"status": "no_service"}
    if not finite_next_kept_on_dynamic():
        return {"status": "unavailable", "service": display(insts[0]["domain"]),
                "why": "ma_version"}
    usable = [i for i in insts if on_demand_known(i["instance_id"]) is not False]
    if not usable:
        return {"status": "unavailable", "service": display(insts[0]["domain"]),
                "why": "plan"}
    c = call or _call
    q = f"{artist} {title}".strip() if artist else str(title)
    for inst in usable:
        try:
            res = c("music/search", {"search_query": q, "media_types": ["track"],
                                     "limit": SEARCH_LIMIT,
                                     "providers": [inst["instance_id"]]},
                    timeout=SEARCH_TIMEOUT_S) or {}
        except Exception:  # noqa: BLE001 - unreadable: not learned either way
            continue
        tracks = res.get("tracks") if isinstance(res, dict) else res
        own = [t for t in tracks or [] if isinstance(t, dict)
               and domain_of(t.get("uri")) == inst["domain"]]
        learn_on_demand(inst["instance_id"], bool(own))
        if not own:
            continue
        m = match_track(own, artist, title, prefer=prefer, known=known, favor=favor)
        if m["status"] == "found":
            return {"status": "found", "track": track_view(m["track"]),
                    "service": display(inst["domain"])}
        if m["status"] == "choose":
            return {"status": "choose", "options": [track_view(t) for t in m["options"]],
                    "by": m.get("by") or "album", "service": display(inst["domain"])}
        return {"status": "none", "service": display(inst["domain"])}
    if all(on_demand_known(i["instance_id"]) is False for i in usable):
        return {"status": "unavailable", "service": display(usable[0]["domain"]),
                "why": "plan"}
    return {"status": "none", "service": display(usable[0]["domain"])}


def refused_on_demand(uri: str) -> None:
    """PR6: MA refused or skipped an on-demand song this account was
    thought to allow. Forget the "yes", so the next request asks again."""
    dom = domain_of(uri)
    if not dom:
        return
    with _LOCK:
        for iid, rec in list(_ON_DEMAND.items()):
            if iid.split("--", 1)[0] == dom or iid == dom:
                _ON_DEMAND.pop(iid, None)
    logger.info("provider_on_demand_refused domain=%s (re-probe)", dom)
