"""dj.nuggets = "talk": the music_talk Base-DJ composer behind the Music
Nugget hooks. No language model, GPU or network at break time.

Where a nugget joins ONE approved sentence to the floor, talk composes the
whole ordinary break from Music Assistant's own description sentences
(screened, shaped and verified once at catalog sync into a derived cache,
music_talk.knowledge) and the claim-free frames in music_talk.host, then
holds it to the same checks a nugget join gets. On any refusal the break
airs exactly as it would have.

  resolve()   before the writer: a plan, or None and a reason. A plan with
              facts lets render_break skip the free-text writer.
  apply()     after the floor: the talk text if it passes the guard
              OUTRIGHT (no guard -> no talk), loses no obligation the floor
              paid, states the same clock and leaks no internal label;
              else the floor unchanged.
  commit()    on READY: fact rests as rows in the existing dj_context
              nugget ledger (24 h: the 4 h hard rest, kinds, acts); frame
              rotation reads the writer template ids recent_template_ids
              already keeps. The same facts go to talk_memory as PENDING:
              they count as heard only once the break row reaches
              `completed` (settled at the next decision), and from then on
              for good (Fact Memory V1, 2026-11-17).
  contract()  the integration record (Dev contract 6544e21, section 2.7).
  refresh_cache()  at catalog sync: MA library_items with summary=false.

Settings (settings.DEFAULTS["dj"]): nuggets ("talk"), talk_level,
talk_fact_rest_h, talk_album_evidence, talk_max_s. The only environment
override is the existing development-only DJ_NUGGETS."""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from datetime import datetime
from typing import Any

import music_talk
import talk_memory
from music_talk import host as talk_host
from music_talk.text import fold

logger = logging.getLogger("musicbrain")

MODE = "talk"
LEDGER_PREFIX = "mt:"
TEMPLATE_PREFIX = "music_talk:"
SUPPRESS_NOT_SYNCED = "cache_not_ready"
SUPPRESS_CALENDAR = "break_owes_calendar"
SUPPRESS_STORY = "story_break"
#: request-aware hosting: this break owes the listener's request
#: acknowledgment, which Talk sentences never carry; Smart DJ or the floor
#: hosts it (Talk stays eligible for the next break)
SUPPRESS_REQUEST = "break_owes_request_ack"
REFUSE_NO_FACTS = "no_facts"
REFUSE_CHECK = "talk_check"
REFUSE_GUARD = "guard"
REFUSE_GUARD_UNAVAILABLE = "guard_unavailable"
REFUSE_OBLIGATION = "obligation_lost"
REFUSE_CLOCK = "clock_changed"
REFUSE_META = "internal_meta"
REFUSE_ERROR = "error"
#: the composed break is longer than the ceiling it was planned under (the
#: engine's single-call cap, talk_max_s, break_length and the render
#: deadline), or does not end on a sentence: refused BEFORE synthesis, and
#: the floor airs. Spoken text is never cut.
REFUSE_LENGTH = "over_length_ceiling"
REFUSE_UNTERMINATED = "unterminated"

CACHE_REFRESH_S = 24 * 3600.0
#: Music Assistant fills descriptions in slowly after a fresh install (a
#: daily scan of 25 never-refreshed artists, or a client opening an item),
#: so a cache synced early is nearly empty and would stay so for 24 h. While
#: the cache holds fewer airable facts than the library has artists, or the
#: previous sync found new or changed text (MA is still filling in), the
#: artist and album listings are re-read hourly (a LIGHT sync: incremental,
#: no tracks, nothing removed); the full sync stays daily (Lab talk
#: knowledge reality 2026-11-05, E2). A light sync that finds nothing new
#: doubles the wait for the next one, up to SPARSE_REFRESH_MAX_S, so a
#: library MA never describes (home recordings, fictional acts) costs at
#: most six light reads a day instead of twenty-four, while a customer's
#: own lever (opening artists in MA, an MA restart) is still heard within
#: four hours; any sync that finds new text goes back to hourly.
SPARSE_REFRESH_S = 3600.0
SPARSE_REFRESH_MAX_S = 4 * 3600.0
#: The longest talk break on Chatterbox (one call per break). The Lab saw a
#: ~40 s cut on an older server (2026-10-23); on the station's Chatterbox
#: (2026-11-04, idle-gated) 120 / 180 / 240-word scripts rendered 45.6 /
#: 71.6 / 92.6 s whole (ASR recall 0.98-0.99, endings intact) at RTF 0.32,
#: so the bound is render time, not truncation: 55 s renders in ~18 s,
#: inside the ~60 s before MA's prebuffer closes the gate. 55 s is the top of
#: the owner's long-break band (and talk_max_s's default).
CHATTERBOX_SINGLE_CALL_S = 55.0
#: render seconds per audio second, by provider, for the deadline check
#: (Chatterbox ~0.3 measured on the station's own hardware; HA
#: covers a Pi-class Piper, unmeasured, so it is assumed slow)
RENDER_RTF = {"chatterbox": 0.35, "kokoro": 0.15, "home_assistant": 0.6}
#: a fact must also pass music_nugget.screen at this length
FACT_MAX_WORDS = music_talk.knowledge.FACT_MAX_WORDS
#: the dj_context `mt:` rows (written at READY): the hard rest, the recent
#: kinds and act-kinds. What was HEARD, and how often, is talk_memory's.
TALK_LEDGER_HORIZON_H = 24.0

#: Process state. The cache HANDLE is not here: see cache() -- one per
#: thread, kept in thread-local storage. `generation` rises on reset() so
#: every thread's handle is reopened on its next use; `last_sync_error`
#: is the failure of the latest background sync (None after a success),
#: so a cache that never fills is a stated fact, not a silence;
#: `last_break` is what talk did with the latest break it was asked about
#: (talk, or the floor and why), so "every break is the ordinary DJ" is
#: readable from /dj/status rather than only from each break's record.
_STATE: dict[str, Any] = {"sync_thread": None, "generation": 0,
                          "last_sync_error": None, "last_sync_error_at": None, "last_break": None}
#: rest_key -> when the writer guard refused a talk break carrying it. A
#: fact whose own wording the guard reads as, say, a comparison is refused
#: every time it is picked, and each refusal costs the whole break; held
#: out of selection for GUARD_HOLD_S it lets the next break use other
#: material (Lab talk knowledge reality 2026-11-05, E5). Mirrored as
#: `guard_hold:<rest_key>` rows in the cache's own meta table so that a
#: restart does not re-pick and re-refuse it once more (Lab Talk Knowledge
#: V1 acceptance 2026-11-05, O4); loaded once per generation; the cache is
#: derived and disposable, so losing the mirror only costs that one break.
#: The guard still judges every break.
_GUARD_HELD: dict[str, float] = {}
GUARD_HOLD_S = 24 * 3600.0
_HOLD_KEY = "guard_hold:"
_LOCAL = threading.local()
_LOCK = threading.Lock()


# --- configuration -----------------------------------------------------------

def talk_config() -> dict[str, Any]:
    """The dj talk settings; any failure reads as the safe defaults."""
    import settings
    d = settings.DEFAULTS["dj"]
    try:
        dj = settings.load().get("dj") or {}
    except Exception:  # noqa: BLE001
        dj = {}
    return {k: dj.get(k, d[k]) for k in ("talk_level", "talk_fact_rest_h", "talk_album_evidence", "talk_max_s")}


def engine() -> tuple[str, float]:
    """(provider, words per minute) of the voice the next render uses --
    the router's own decision, and the engine's own rate table through
    dj_engine._story_wpm (only dj_engine reaches the story modules)."""
    try:
        import dj_engine
        import tts_router
        provider = str(tts_router.decide(dict(dj_engine.dj_voice().get("refs") or {}),
                                         dj_engine.resolve_tts_voice()).get("provider") or "")
        return provider, float(dj_engine._story_wpm())
    except Exception:  # noqa: BLE001
        return "", 150.0


def words_for_seconds(seconds: float, wpm: float) -> int:
    return int(max(0.0, seconds) * wpm / 60.0)


def settings_for(budget: int | None, render_deadline: float | None = None) -> tuple[music_talk.TalkSettings,
                                                                                    dict[str, Any]]:
    cfg = talk_config()
    provider, wpm = engine()
    max_s = float(cfg["talk_max_s"])
    if provider == "chatterbox":
        max_s = min(max_s, CHATTERBOX_SINGLE_CALL_S)
    ceiling = words_for_seconds(max_s, wpm)
    if cfg["talk_level"] != "extended" and budget:
        ceiling = min(ceiling, int(budget))       # extended is the opt-in that may exceed break_length
    if render_deadline is not None:
        remaining = render_deadline - time.monotonic()
        rtf = RENDER_RTF.get(provider, 0.35)
        ceiling = min(ceiling, words_for_seconds(max(0.0, remaining * 0.6) / rtf, wpm))
    st = music_talk.TalkSettings(level=cfg["talk_level"], rest_hours=float(cfg["talk_fact_rest_h"]),
                                 max_words=max(ceiling, 1), allow_over_budget=False,
                                 album_policy=("trust_tags" if cfg["talk_album_evidence"] == "trust_tags"
                                               else "require_evidence"))
    return st, {"provider": provider, "wpm": wpm, "max_s": max_s, "ceiling_words": st.max_words}


# --- the cache ---------------------------------------------------------------

def _data_dir() -> str:
    import paths
    d = os.path.join(str(paths.BASE_DIR), "music_talk")
    os.makedirs(d, exist_ok=True)
    return d


def cache() -> music_talk.KnowledgeCache:
    """THIS THREAD's handle on the one knowledge.db file, opened on first
    use and kept for the thread's life.

    A sqlite3 connection may only be used by the thread that opened it,
    and the cache is used from more than one: the sync runs on its own
    thread, and the engine resolves a break on whichever thread its pass
    runs on. One shared handle failed every sync and every read from a
    second thread, so talk never aired a fact and nothing said so (Lab
    Alpha 5 candidate acceptance 2026-11-04, B1). Thread-local rather
    than a map keyed by thread id: a thread's handle goes with the thread
    (a finished render thread leaves no open connection behind, and a
    reused id names nothing), and a connection is only ever closed by its
    own thread. Each handle has its own transactions; SQLite's file lock
    orders a sync's commit against readers on other handles."""
    path = os.path.join(_data_dir(), "knowledge.db")
    gen = _STATE["generation"]
    c = getattr(_LOCAL, "cache", None)
    if c is not None and c.path == path and getattr(_LOCAL, "generation", None) == gen:
        return c
    if c is not None:
        _close_quietly(c)
    c = music_talk.KnowledgeCache(path)
    _LOCAL.cache, _LOCAL.generation = c, gen
    return c


def _close_quietly(c: music_talk.KnowledgeCache) -> None:
    try:
        c.close()
    except Exception:  # noqa: BLE001
        pass


def release() -> None:
    """Close this thread's handle now (a sync thread that has finished;
    any thread about to end). Harmless when there is none."""
    c = getattr(_LOCAL, "cache", None)
    _LOCAL.cache = None
    if c is not None:
        _close_quietly(c)


def reset() -> None:
    """Forget every open handle (tests; data-dir change): this thread's
    is closed now, every other thread's is reopened on its next use."""
    with _LOCK:
        _STATE["generation"] += 1
        _STATE.update(last_sync_error=None, last_sync_error_at=None, last_break=None)
        _GUARD_HELD.clear()
        _RETOLD.clear()
    release()


def material(c: music_talk.KnowledgeCache | None = None) -> dict[str, Any]:
    """How much source material the cache holds, as counts: library
    artists and albums, how many carry a description, and airable facts.
    `level` is none (no airable fact: every talk break is the ordinary
    break), sparse (fewer airable facts than artists, or fewer than half
    the artists described: album text alone made a library with none of
    its artists described read `ok`, Lab Talk Knowledge V1 acceptance
    2026-11-05, O1) or ok. The counts are the measure; the level is the
    word for them. Never raises."""
    try:
        c = c or cache()
        kinds = {k: {"items": n, "described": d} for k, n, d in c.db.execute(
            "select kind, count(*), sum(case when n_sentences > 0 then 1 else 0 end) from sources group by kind")}
        facts = c.db.execute("select count(*) from facts where blocked is null").fetchone()[0]
        artists = (kinds.get("artist") or {}).get("items", 0)
        described = (kinds.get("artist") or {}).get("described") or 0
        level = "none" if facts == 0 else ("sparse" if facts < artists or described * 2 < artists else "ok")
        return {"level": level, "facts": facts,
                "artists": artists, "artists_described": described,
                "albums": (kinds.get("album") or {}).get("items", 0),
                "albums_described": (kinds.get("album") or {}).get("described") or 0}
    except Exception as exc:  # noqa: BLE001
        return {"level": "unknown", "error": type(exc).__name__}


def _refresh_due(st: dict[str, Any], now: float, c: music_talk.KnowledgeCache | None = None) -> str | None:
    """'full', 'light' or None: which sync, if any, the cache is owed now."""
    if st.get("extractor") != music_talk.knowledge.EXTRACTOR_VERSION or not st.get("last_sync"):
        return "full"
    meta = dict((c or cache()).db.execute("select key, value from meta").fetchall())
    last_full = float(meta.get("last_full_sync") or st["last_sync"])
    if now - last_full >= CACHE_REFRESH_S:
        return "full"
    # while sparse, or while MA is still filling in (the previous sync found
    # new or changed text), re-read hourly; once a sync finds nothing new,
    # a still-sparse cache waits longer each time (1, 2, 4, 4 ... h) and a
    # settled one waits for the daily full sync
    still_filling = meta.get("last_sync_changed") == "1"
    if (still_filling or material(c).get("level") in ("none", "sparse")) and \
            now - st["last_sync"] >= _light_interval(meta):
        return "light"
    return None


def _light_interval(meta: dict[str, Any]) -> float:
    """Seconds between light syncs: hourly, doubled for every consecutive
    sync that found nothing new, never beyond SPARSE_REFRESH_MAX_S."""
    try:
        idle = max(0, int(meta.get("light_idle") or 0))
    except (TypeError, ValueError):
        idle = 0
    return min(SPARSE_REFRESH_S * (2 ** min(idle, 8)), SPARSE_REFRESH_MAX_S)


def floor_reason(st: dict[str, Any] | None = None, now: float | None = None) -> str | None:
    """Why every talk break would air as the ordinary break right now, or
    None when talk has material to speak from: the cache is not usable
    (`cache_not_ready:<why>`), or it is synced but holds no airable fact
    (`no_facts`: Music Assistant has no descriptions yet). A statement
    about the cache, not a prediction for one break (rests, the shape
    draw and the guard still decide each one). Never raises."""
    try:
        c = cache()
        ok, why = c.is_usable(time.time() if now is None else now)
        if not ok:
            return f"{SUPPRESS_NOT_SYNCED}:{why}"
        if material(c).get("level") == "none":
            return REFUSE_NO_FACTS
        return None
    except Exception as exc:  # noqa: BLE001
        return f"{REFUSE_ERROR}:{type(exc).__name__}"


def _record_break(token: str, outcome: str, reason: str | None, facts: int = 0) -> None:
    """What talk did with the latest break: planned (facts found), applied
    (aired), or floor with the reason. Process memory; never raises."""
    try:
        _STATE["last_break"] = {"at": time.time(), "token": str(token or "")[:8], "outcome": outcome,
                                "reason": reason, "facts": int(facts or 0)}
    except Exception:  # noqa: BLE001
        pass


def status(now: float | None = None) -> dict[str, Any]:
    """The cache and its sync, as facts for /dj/status: whether talk can
    speak from it, when it last synced, and the latest sync failure if
    the last attempt failed. Never raises."""
    out: dict[str, Any] = {"usable": False, "why": "unknown", "last_sync": None, "facts": 0,
                           "sources": 0, "path": None, "material": {"level": "unknown"},
                           "floor_reason": None, "next_sync": None}
    try:
        c = cache()
        st = c.status()
        now = time.time() if now is None else now
        ok, why = c.is_usable(now)
        # `usable` says the cache may be READ FROM (synced by this extractor,
        # not ancient); `material` says whether there is anything in it to
        # say, and `floor_reason` is the one-line answer to "why is every
        # break the ordinary DJ" (Lab talk knowledge reality 2026-11-05: a
        # cache synced from an empty Music Assistant read usable: ok,
        # facts: 0, and nothing said why).
        out.update(usable=ok, why=why, last_sync=st.get("last_sync"), facts=st.get("facts"),
                   sources=st.get("sources"), path=st.get("path"), material=material(c),
                   floor_reason=floor_reason(st, now), next_sync=_refresh_due(st, now, c) or "later")
    except Exception as exc:  # noqa: BLE001
        out["why"] = f"error:{type(exc).__name__}"
    t = _STATE.get("sync_thread")
    out["sync"] = {"running": bool(t is not None and t.is_alive()),
                   "last_error": _STATE.get("last_sync_error"),
                   "last_error_at": _STATE.get("last_sync_error_at")}
    out["last_break"] = _STATE.get("last_break")
    now = time.time() if now is None else now
    out["guard_held"] = len(_guard_holds(now))
    try:
        out["memory"] = {"available": True, **talk_memory.summary(now)}
    except talk_memory.MemoryMissing:
        out["memory"] = {"available": False, "why": "no_dj_memory"}
    except Exception as exc:  # noqa: BLE001
        out["memory"] = {"available": False, "why": f"error:{type(exc).__name__}"}
    try:
        import music_discovery
        out["discovery"] = music_discovery.status()
    except Exception as exc:  # noqa: BLE001
        out["discovery"] = {"error": type(exc).__name__}
    return out


def _guard_holds(now: float) -> dict[str, float]:
    """rest_key -> when the guard refused it, live holds only. The first
    call of a generation also reads the holds mirrored in the cache's meta
    table (a restart, or a test's reset); expired ones are dropped from
    memory here and from the table at the next write. Never raises."""
    with _LOCK:
        gen = _STATE["generation"]
        if _STATE.get("holds_generation") != gen:
            _STATE["holds_generation"] = gen
            try:
                for k, v in cache().db.execute("select key, value from meta where key like ?",
                                               (_HOLD_KEY + "%",)).fetchall():
                    try:
                        _GUARD_HELD.setdefault(k[len(_HOLD_KEY):], float(v))
                    except (TypeError, ValueError):
                        continue
            except Exception:  # noqa: BLE001
                pass
        for k, at in list(_GUARD_HELD.items()):
            if not (0 <= now - at < GUARD_HOLD_S):
                del _GUARD_HELD[k]
        return dict(_GUARD_HELD)


def _persist_holds(held: list[str], now: float) -> None:
    """Mirror new holds into the cache's meta table and drop the expired
    rows (no new table, no migration). Fenced: never costs the break."""
    try:
        db = cache().db
        db.execute("delete from meta where key like ? and cast(value as real) <= ?",
                   (_HOLD_KEY + "%", now - GUARD_HOLD_S))
        db.executemany("insert or replace into meta values (?, ?)", [(_HOLD_KEY + k, str(now)) for k in held])
        db.commit()
    except Exception:  # noqa: BLE001
        logger.debug("music_talk: guard hold not persisted", exc_info=True)


# --- the ledger: the existing nugget ledger + recent template ids -------------

class EngineLedger:
    """music_talk's ledger interface over state the station already keeps:
    fact rests are `mt:` rows in the dj_context nugget ledger; frame and
    shape rotation is read back from the writer template ids of recently
    AIRED breaks (dj_engine.recent_template_ids); what the listener has
    HEARD is talk_memory's confirmed airings (HISTORY_DAYS of times, and a
    lifetime count). `durable` is True only when that memory was read: an
    unreadable memory leaves the 24 h ranking exactly as it was."""

    def __init__(self, rest_hours: float, now_dt: datetime, db_path=None):
        import dj_context
        import dj_engine
        self.rest_hours = rest_hours
        rows = dj_context.recent_nuggets(now_dt) or []
        self._aired = {}
        self._ats: dict[str, list[float]] = {}
        self._kinds: list[tuple[float, str]] = []
        self._act_kinds: list[tuple[str, str, float]] = []
        for r in rows:
            rid = str(r.get("id") or "")
            if rid.startswith(LEDGER_PREFIX):
                try:
                    at = datetime.fromisoformat(str(r.get("at"))).timestamp()
                except Exception:  # noqa: BLE001
                    continue
                key = rid[len(LEDGER_PREFIX):]
                self._aired[key] = max(at, self._aired.get(key, at))
                self._ats.setdefault(key, []).append(at)
                cat = str(r.get("category") or "")
                if cat.startswith("talk_"):
                    self._kinds.append((at, cat[len("talk_"):]))
                    self._act_kinds.append((str(r.get("artist") or ""), cat[len("talk_"):], at))
        self._kinds.sort(key=lambda p: p[0])
        self._frames: list[str] = []
        self._shapes: list[str] = []
        for tid in reversed(dj_engine.recent_template_ids(limit=8, db_path=db_path)):   # oldest first
            if tid.startswith(TEMPLATE_PREFIX):
                parts = tid[len(TEMPLATE_PREFIX):].split(":", 1)
                self._shapes.append(parts[0])
                self._frames += parts[1].split("+") if len(parts) > 1 and parts[1] else []
            else:
                self._shapes.append("other")
        self.durable = False
        self._heard: dict[str, list[float]] = {}
        self._told: dict[str, int] = {}
        try:
            self._heard, self._told = talk_memory.read(now_dt.timestamp(), talk_host.HISTORY_DAYS * 86400.0)
            self.durable = True
        except talk_memory.MemoryMissing:
            logger.debug("music_talk: no DJ memory yet (24 h repetition only)")
        except Exception:  # noqa: BLE001 - the 24 h ranking, as before
            logger.warning("music_talk: fact memory unreadable (24 h repetition only)", exc_info=True)

    def resting(self, rest_key: str, now: float) -> bool:
        if rest_key in _guard_holds(now) or _retold_resting(rest_key, now):
            return True
        at = self._aired.get(rest_key)
        return at is not None and -86400.0 < now - at < self.rest_hours * 3600

    def similar_recent(self, text: str, now: float, names: tuple[str, ...] = ()) -> bool:
        return False      # near-duplicates share a rest_key in the cache (same act)

    def aired_at(self, rest_key: str) -> float | None:
        """When this fact last aired: the 24 h rows or the confirmed memory."""
        ats = [a for a in (self._aired.get(rest_key), *self._heard.get(rest_key, ())) if a is not None]
        return max(ats) if ats else None

    def airings(self, rest_key: str) -> list[float]:
        """Every CONFIRMED airing of this fact (rest key or sentence key)
        inside HISTORY_DAYS; without the memory, the 24 h rows."""
        if self.durable:
            return sorted(self._heard.get(rest_key, []))
        return sorted(self._ats.get(rest_key, []))

    def lifetime(self, rest_key: str) -> int:
        """Confirmed airings of this fact ever kept (folded totals included)."""
        return int(self._told.get(rest_key, 0))

    def recent_categories(self, n: int) -> list[str]:
        """The kinds of the last `n` talk facts aired, oldest first."""
        return [c for _, c in self._kinds[-n:]] if n > 0 else []

    def recent_act_kinds(self) -> list[tuple[str, str, float]]:
        """(act, kind, when) of the talk facts within the horizon."""
        return list(self._act_kinds)

    def recent_frames(self) -> list[str]:
        return self._frames[-music_talk.pacing.AVOID_FRAMES:]

    def recent_shapes(self, n: int = music_talk.pacing.RHYTHM_WINDOW) -> list[str]:
        return self._shapes[-n:]


def template_id(brk) -> str:
    return f"{TEMPLATE_PREFIX}{brk.shape}:" + "+".join(brk.frames())


# --- the hooks ---------------------------------------------------------------

def _fact_gate(names_of: dict[str, tuple[str, ...]]):
    """Every talk fact must ALSO pass music_nugget.screen (review voice,
    stale tense, sombre, broken text, long quotes) at talk length, and the
    Story-First editorial screen (story_complement.editorial_screen): a
    put-down beside its own song, a critic's opinion in the DJ's voice, a
    stale "current" line, a "Similarly, ..." with nothing before it (Lab
    11-07 audit T3/T4/T5; a handful of cached facts)."""
    import music_nugget
    import story_complement

    def gate(f: dict[str, Any]) -> str | None:
        why = music_nugget.screen(f["spoken"], (f.get("subject") or "", f.get("artist") or ""),
                                  max_words=FACT_MAX_WORDS)
        if why:
            return why
        held = story_complement.editorial_screen(f["spoken"])
        return f"editorial_{held}" if held else None
    return gate


def talk_context(token: str, context: dict[str, Any], sides: dict[str, tuple]) -> dict[str, Any]:
    """The station's own resolved values, as music_talk expects them. Clock
    and weather only when the station ruled them due, worded as supplied."""
    out: dict[str, Any] = {"break_id": token}
    ma_side = {"ending": "pre", "next": "post"}
    for about, (artist, title, album, confirmed) in sides.items():
        side = {"artist": artist, "title": title, "album": album, "pack_album": confirmed}
        # The album's own Music Assistant library item, only when the album
        # named IS Music Assistant's (a catalog album that differs keeps the
        # name-and-artist lookup): exact identity, never a homonym (W1).
        pre = ma_side.get(about)
        item = context.get(f"{pre}_album_item") if pre else None
        if item and album and album == context.get(f"{pre}_album_name"):
            side["album_item"] = str(item)
        if pre:
            dom = provider_domain(context.get(f"{pre}_uri"))
            if dom:
                side["provider_domain"] = dom
            # Who the main artist is comes from the side's own album: MA's
            # album credit on the queue item (identities) when it carried
            # one, else the album's artist as the cache holds it (a name).
            credit = None
            if side.get("album_item"):
                ids = context.get(f"{pre}_album_artist_items")
                if isinstance(ids, list) and ids:
                    credit = (ids, context.get(f"{pre}_album_type"))
            side.update(_ma_artist_identity(artist, title, context, pre,
                                            None if credit else _album_artist(side.get("album_item")),
                                            credit))
        out[about] = side
    if context.get("station_time_due") and context.get("station_time"):
        out["clock"] = {"spoken": str(context["station_time"])}
    wx = str(context.get("current_weather") or "").split(";")[0].strip()
    if context.get("weather_due") and wx:
        out["weather"] = {"spoken": wx}
    return out


COMPILATION = "compilation"


def provider_domain(uri: Any) -> str | None:
    """The music service a track uri plays from ('pandora--abc://track/1' ->
    'pandora'), or None for a library uri, a local file or no uri. Only a
    streaming service's own album link counts as album evidence beyond a
    file tag; a library item's provider is never guessed."""
    head, sep, _ = str(uri or "").partition("://")
    if not sep or head in ("library", "file", "http", "https") or head.startswith(("filesystem", "builtin")):
        return None
    return head.split("--", 1)[0] or None


def _album_artist(album_item: str | None) -> str | None:
    """The artist of the side's own Music Assistant library album, as the
    cache holds it (every library album has a source row, described or
    not), or None. A name, not an identity, so it is evidence of the
    track's main artist only when it can name exactly one library artist:
    None for a compilation (its album artist says nothing about who leads
    a track) and when two library artists share the name (a homonym: the
    album could be either's). Never raises."""
    if not album_item:
        return None
    try:
        db = cache().db
        row = db.execute("select artist, album_type from sources where kind = 'album' and item_id = ?",
                         (str(album_item),)).fetchone()
        name = str(row[0] or "").strip() if row else ""
        if not name or str(row[1] or "").strip().lower() == COMPILATION:
            return None
        n = db.execute("select count(*) from sources where kind = 'artist' and name_norm = ?",
                       (fold(name),)).fetchone()[0]
        return name if n <= 1 else None
    except Exception:  # noqa: BLE001
        return None


def _main_by_album_credit(items: list, credit: tuple) -> int | None:
    """Index of the credited artist who is the album's own artist, by
    Music Assistant identity (the album's artists as the queue item
    carried them, library ids only), or None when the album does not
    establish one: a compilation, a joint album (two album artists), an
    album artist MA does not hold as a library item, an album artist who
    is not credited on the track, or one credited twice."""
    ids, album_type = credit
    if str(album_type or "").strip().lower() == COMPILATION:
        return None
    owners = {str(i) for i in ids if i}
    if len(owners) != 1 or len(owners) != len(ids):
        return None
    hits = [i for i, it in enumerate(items) if it and str(it) in owners]
    return hits[0] if len(hits) == 1 else None


def _ma_artist_identity(artist: str, title: str, context: dict[str, Any], pre: str,
                        album_artist: str | None = None, album_credit: tuple | None = None) -> dict[str, Any]:
    """The side's artist and track as Music Assistant's library items, when
    the queue item carried them and they ARE what the scheduler named.

    Only MA's own credit counts: the names must join, in order, to exactly
    the artist the queue name gave (MA writes "A/B - Title"), else nothing
    changes. One library artist: its id (identity, not a name match). Two or
    more: MA 2.10.8 keeps no credit order (its track_artists table has no
    position; a library track lists its artists in library-id order, so a
    guest added to the library first is listed first), so the listing order
    is never read as a role. The main artist is the credited artist who is
    the side's own library album's artist: by MA identity when the queue
    item carried the album's artists (`album_credit`: their library ids and
    the album type), else by the album artist's name as the cache holds it
    (`album_artist`, already None for a compilation or a homonym). That
    artist is spoken with the others as a "with" credit on the title,
    and its id is the identity. When the album establishes no main artist
    (a compilation, a joint album, an album MA does not hold, an album
    artist not credited on the track, no album) the side stays exactly as
    it was: MA's joined name, no identity, no role claimed. No library id
    (a provider-only artist) leaves the side exactly as it was (Lab talk
    knowledge reality 2026-11-05, E1; credit order: Lab Talk Knowledge V1
    acceptance 2026-11-05, F1)."""
    names = context.get(f"{pre}_artist_names")
    items = context.get(f"{pre}_artist_items")
    out: dict[str, Any] = {}
    track = context.get(f"{pre}_track_item")
    if track:
        out["track_item"] = str(track)
    if not (isinstance(names, list) and isinstance(items, list) and names and len(names) == len(items)):
        return out
    names = [str(n or "").strip() for n in names]
    if not all(names) or "/".join(names) != artist:
        return out
    main = 0
    if len(names) > 1:
        if album_credit is not None:
            main = _main_by_album_credit(items, album_credit)
        else:
            key = (album_artist or "").casefold()
            hits = [i for i, n in enumerate(names) if n.casefold() == key]
            main = hits[0] if len(hits) == 1 else None
        if main is None:
            return out
    if not items[main]:
        return out
    out["artist_item"] = str(items[main])
    if len(names) > 1:
        out["artist"] = names[main]
        if not re.search(r"[\(\[](feat|ft|with)\b", title or "", re.I):
            # "with", not "feat.": MA keeps no featuring/joint distinction
            # (its tag parser turns "A feat. B", "A; B" and a multi-value
            # credit into the same two artists), so the album's artist is
            # evidence of who leads, never that the
            # other credited acts are guests (Lab 8433ec9 retest: a
            # co-headliner on the other's album was called "featured").
            guests = [n for i, n in enumerate(names) if i != main]
            out["title"] = f"{title} (with {' & '.join(guests)})"
    return out


def preview(token: str, context: dict[str, Any], sides: dict[str, tuple], now_dt: datetime,
            budget: int | None, db_path=None) -> dict[str, Any]:
    """What Talk would air at this boundary, for the story path's Story-First
    choice (story_complement.decide) -- with no side effect: the same
    _resolve the stage and the render run (deterministic for the token), but
    no status record and no ledger write. Never raises.

    {"facts": [{category, narrative, heard, text, scope, side, rest_key}] --
    exactly the facts Talk would air (empty: Talk would air none);
    "pool": [{rest_key, artist, text, heard_at}] -- every cached fact on
    both sides, for the retelling checks}."""
    out: dict[str, Any] = {"facts": [], "pool": []}
    try:
        from music_talk import grounding as G
        plan, _decision = _resolve(token, context, sides, now_dt, budget, None, db_path)
        st, _limits = settings_for(budget, None)
        led = EngineLedger(st.rest_hours, now_dt, db_path)
        if plan is not None:
            for f in plan["brk"].facts:
                at = led._aired.get(f.rest_key)
                out["facts"].append({"category": f.category, "narrative": bool(G.NARRATIVE.search(f.text)),
                                     "heard": [at] if at is not None else [], "text": f.text,
                                     "scope": f.scope, "side": f.side, "rest_key": f.rest_key})
        if "ending" not in sides or "next" not in sides:
            return out
        tctx = talk_context(token, context, sides)
        c = cache()
        for side in ("ending", "next"):
            t = tctx.get(side) or {}
            if not (t.get("artist") and t.get("title")):
                continue
            sd = c.side(t["artist"], t["title"], t.get("album"), **music_talk._side_args(t, st))
            for f in sd.get("facts") or ():
                out["pool"].append({"rest_key": f.get("rest_key"), "artist": f.get("artist") or t["artist"],
                                    "text": f.get("spoken") or "", "heard_at": led._aired.get(f.get("rest_key"))})
    except Exception:  # noqa: BLE001 - an unknown Talk is no Talk: the story may take the slot
        logger.debug("music_talk preview failed", exc_info=True)
    return out


#: Talk facts a Featured Story retold rest this long (story_complement rule 2, Lab S4)
_RETOLD_KEY = "story_retold:"
_RETOLD: dict[str, float] = {}


def rest_retold(rest_keys: list[str], now: float, seconds: float = 24 * 3600.0) -> None:
    """Rest these Talk facts: a Featured Story just told their event. Mirrored
    into the cache's meta table like the guard holds. Fenced."""
    keys = [k for k in rest_keys or () if k]
    if not keys:
        return
    with _LOCK:
        for k in keys:
            _RETOLD[k] = now + seconds
    try:
        db = cache().db
        db.execute("delete from meta where key like ? and cast(value as real) <= ?", (_RETOLD_KEY + "%", now))
        db.executemany("insert or replace into meta values (?, ?)",
                       [(_RETOLD_KEY + k, str(now + seconds)) for k in keys])
        db.commit()
    except Exception:  # noqa: BLE001
        logger.debug("music_talk: retold rest not persisted", exc_info=True)


def _retold_resting(rest_key: str, now: float) -> bool:
    with _LOCK:
        if _STATE.get("retold_generation") != _STATE["generation"]:
            _STATE["retold_generation"] = _STATE["generation"]
            try:
                for k, v in cache().db.execute("select key, value from meta where key like ?",
                                               (_RETOLD_KEY + "%",)).fetchall():
                    try:
                        _RETOLD.setdefault(k[len(_RETOLD_KEY):], float(v))
                    except (TypeError, ValueError):
                        continue
            except Exception:  # noqa: BLE001
                pass
        until = _RETOLD.get(rest_key)
    return until is not None and now < until


def resolve(token: str, context: dict[str, Any], sides: dict[str, tuple], now_dt: datetime,
            budget: int | None, render_deadline: float | None = None, db_path=None
            ) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """(plan or None, decision). Never raises."""
    plan, decision = _resolve(token, context, sides, now_dt, budget, render_deadline, db_path)
    _record_break(token, "planned" if plan else "floor", decision.get("suppression_reason"),
                  decision.get("facts") or 0)
    return plan, decision


def _resolve(token: str, context: dict[str, Any], sides: dict[str, tuple], now_dt: datetime,
             budget: int | None, render_deadline: float | None = None, db_path=None
             ) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    decision: dict[str, Any] = {"mode": MODE, "selected": False}
    settle(now_dt.timestamp(), db_path)
    try:
        if "ending" not in sides or "next" not in sides:
            return None, {**decision, "suppression_reason": "side_unknown"}
        if (context.get("story_break") or {}).get("text"):
            return None, {**decision, "suppression_reason": SUPPRESS_STORY}      # a Featured Story owns it
        if isinstance(context.get("calendar_event"), dict) and context["calendar_event"].get("title"):
            return None, {**decision, "suppression_reason": SUPPRESS_CALENDAR}
        if isinstance(context.get("request_ack"), dict) and context["request_ack"].get("what"):
            return None, {**decision, "suppression_reason": SUPPRESS_REQUEST}
        c = cache()
        ensure_cache_async()
        ok, why = c.is_usable(time.time())
        if not ok:
            return None, {**decision, "suppression_reason": f"{SUPPRESS_NOT_SYNCED}:{why}"}
        st, limits = settings_for(budget, render_deadline)
        tctx = talk_context(token, context, sides)
        led = EngineLedger(st.rest_hours, now_dt, db_path)
        res = music_talk.talk_break(tctx, c, led, st, now_dt.timestamp(), fact_gate=_fact_gate({}))
        decision.update({"level": st.level, "limits": limits, "reason": res.reason,
                         "shape": res.brk.shape if res.brk else None,
                         "facts": len(res.brk.facts) if res.brk else 0, "problems": res.problems[:6],
                         "words": res.brk.n_words if res.brk else 0, "album": res.decisions.get("album"),
                         "gated": res.decisions.get("gated")})
        if not res.ok:
            return None, {**decision, "suppression_reason": REFUSE_CHECK}
        if not res.brk.facts:
            return None, {**decision, "suppression_reason": REFUSE_NO_FACTS}
        plan = {"mode": MODE, "text": res.brk.text, "brk": res.brk, "tctx": tctx, "settings": st,
                "limits": limits, "template_id": template_id(res.brk),
                "attribution": [{k: a[k] for k in ("item", "sentence_index", "sentence_sha256",
                                                   "description_sha256")} for a in res.brk.attribution()]}
        return plan, {**decision, "selected": True, "attribution": plan["attribution"]}
    except Exception:  # noqa: BLE001
        logger.warning("music_talk resolve failed (the break airs without it)", exc_info=True)
        return None, {**decision, "suppression_reason": REFUSE_ERROR}


def settle(now: float | None = None, db_path=None) -> dict[str, int] | None:
    """Move pending fact airings to heard (the break row reached
    `completed` with completed-airing evidence, whole) or released (any
    other end). Runs at every Talk decision; idempotent. Fenced."""
    try:
        import dj_engine
        return talk_memory.reconcile(lambda t: dj_engine.get_break(t, db_path), dj_engine.airing_evidence,
                                     time.time() if now is None else now)
    except talk_memory.MemoryMissing:
        return None
    except Exception:  # noqa: BLE001
        logger.warning("music_talk: fact memory not settled (retried at the next break)", exc_info=True)
        return None


def verify(composed: str, base: str, plan: dict[str, Any], context: dict[str, Any] | None,
           flags: dict[str, Any] | None, max_words: int | None) -> str | None:
    """Why the talk break may not replace `base`, or None. Never raises."""
    try:
        import dj_context
        import required_hosting
        import writer_guard
        ctx = context or {}
        ceiling = int((plan.get("limits") or {}).get("ceiling_words") or 0)
        if not ceiling or len(str(composed or "").split()) > ceiling:
            return REFUSE_LENGTH
        if not re.search(r"[.!?][\"\u201d\u2019')]*\s*$", str(composed or "")):
            return REFUSE_UNTERMINATED
        if flags is None:
            return REFUSE_GUARD_UNAVAILABLE          # nothing airs unguarded
        spans = {**flags, "authorized_spans": list(flags.get("authorized_spans") or [])
                 + [f.text for f in plan["brk"].facts]}
        cat = writer_guard.check(composed, spans)
        if cat:
            return f"{REFUSE_GUARD}:{cat}"
        lost = set(required_hosting.unmet(composed, ctx, max_words)) - set(
            required_hosting.unmet(base, ctx, max_words))
        if lost:
            return f"{REFUSE_OBLIGATION}:{','.join(sorted(lost))}"
        said = dj_context.spoken_clock(composed, ctx)
        if said and said != dj_context.spoken_clock(base, ctx):
            return REFUSE_CLOCK
        if required_hosting.internal_meta(composed) and not required_hosting.internal_meta(base):
            return REFUSE_META
        return None
    except Exception:  # noqa: BLE001
        logger.warning("music_talk verification failed (the break airs without it)", exc_info=True)
        return REFUSE_ERROR


def apply(plan: dict[str, Any] | None, base: str, context: dict[str, Any] | None,
          flags: dict[str, Any] | None, max_words: int | None) -> tuple[str, dict[str, Any]]:
    """(text to air, record): the talk break, or `base` UNCHANGED."""
    if not plan:
        return base, {"applied": False}
    if not (base or "").strip():
        return base, {"applied": False, "refused": "no_base_text"}
    why = verify(plan["text"], base, plan, context, flags, max_words)
    token = str((plan.get("tctx") or {}).get("break_id") or "")
    if why:
        held = hold_refused(plan, flags=flags) if why.startswith(f"{REFUSE_GUARD}:") else []
        if held:
            logger.info("music_talk: the guard refused a break (%s); %d fact(s) held out of selection for %d h",
                        why, len(held), int(GUARD_HOLD_S // 3600))
        _record_break(token, "floor", why, len(plan["brk"].facts))
        return base, {"applied": False, "refused": why, **({"held": len(held)} if held else {})}
    _record_break(token, "talk", None, len(plan["brk"].facts))
    return plan["text"], {"applied": True, "shape": plan["brk"].shape, "words": plan["brk"].n_words,
                          "contract": contract(plan, context, max_words)}


def hold_refused(plan: dict[str, Any], now: float | None = None, flags: dict[str, Any] | None = None) -> list[str]:
    """The writer guard refused this talk break: hold out of selection, for
    GUARD_HOLD_S, the facts the guard refuses ON THEIR OWN (each checked
    alone under the same flags, with the others authorized); when no single
    fact is refused alone, every fact of the break (E5). Returns the held
    rest keys. Never raises."""
    try:
        import writer_guard
        now = time.time() if now is None else now
        _guard_holds(now)                     # drops the expired, loads the mirrored
        facts = list(plan["brk"].facts)
        culprits = []
        if flags is not None:
            for f in facts:
                others = [g.text for g in facts if g is not f]
                spans = {**flags, "authorized_spans": list(flags.get("authorized_spans") or []) + others}
                try:
                    if writer_guard.check(f.text, spans):
                        culprits.append(f)
                except Exception:  # noqa: BLE001
                    continue
        held = [f.rest_key for f in (culprits or facts)]
        with _LOCK:
            for k in held:
                _GUARD_HELD[k] = now
        _persist_holds(held, now)
        return held
    except Exception:  # noqa: BLE001
        return []


def contract(plan: dict[str, Any], context: dict[str, Any] | None, max_words: int | None) -> dict[str, Any]:
    """The composer record in Dev's integration shape (6544e21 section 2.7),
    without the aired text itself (forensics already capture it)."""
    import required_hosting
    brk, ctx = plan["brk"], context or {}
    owed = required_hosting.obligations(ctx, max_words)
    unmet = required_hosting.unmet(brk.text, ctx, max_words)
    wpm = float(plan.get("limits", {}).get("wpm") or 150.0)
    parts = []
    for s in brk.segments:
        if s["kind"] == "fact":
            f = s["fact"]
            parts.append({"role": "fact", "source": "ma_description", "fact_ref": f.source["fact_id"]})
        else:
            parts.append({"role": {"back_announce": "lead_in", "next_intro": "lead_in"}.get(s["kind"], s["kind"]),
                          "source": "code", "template_id": s.get("frame")})
    return {"parts": parts, "template_ids": brk.frames(), "obligations_owed": owed,
            "obligations_met": [o for o in owed if o not in unmet], "obligations_unmet": unmet,
            "facts": [{"kind": "ma_description", "id": f.source["fact_id"], "source_ref": f.source["item"],
                       "sentence_index": f.source["sentence_index"],
                       "text_sha256": f.source["description_sha256"],
                       "sentence_sha256": f.source["sentence_sha256"]} for f in brk.facts],
            "words": brk.n_words, "spoken_s": round(brk.n_words / (wpm / 60.0) + 0.3 * brk.text.count(". "), 1)}


def _memory_row(f) -> dict[str, Any]:
    return {"rest_key": f.rest_key, "fact_key": f.source.get("fact_key"),
            "artist": f.source.get("artist"), "item_key": f.source.get("item_key"),
            "scope": f.scope, "category": f.category}


def _commit_rows(token: str, rows: list[dict[str, Any]], now_dt: datetime | None) -> None:
    """The nugget-ledger rest and the PENDING talk_memory airing for `rows`
    (each a _memory_row). Fenced: neither failure ever costs the break."""
    if not rows:
        return
    try:
        import dj_context
        dj_context.commit_marks({"nuggets": [{"id": f"{LEDGER_PREFIX}{r['rest_key']}",
                                              "artist": r.get("artist") or "",
                                              "category": f"talk_{r.get('category')}"} for r in rows],
                                 "talk_horizon_h": TALK_LEDGER_HORIZON_H}, now_dt)
    except Exception:  # noqa: BLE001
        logger.warning("music_talk ledger commit failed", exc_info=True)
    try:
        now = now_dt.timestamp() if now_dt is not None else time.time()
        talk_memory.pending(token, rows, now)
        talk_memory.prune(now)
    except talk_memory.MemoryMissing:
        logger.info("music_talk: no DJ memory file; this break's facts are not remembered beyond 24 h")
    except Exception:  # noqa: BLE001
        logger.warning("music_talk: fact memory commit failed", exc_info=True)


def commit(plan: dict[str, Any] | None, now_dt: datetime | None = None) -> None:
    """On READY only: one `mt:` row per fact in the nugget ledger (the hard
    rest), and the same facts PENDING in talk_memory -- heard only once the
    break completes. Fenced: neither failure ever costs the break."""
    if not plan:
        return
    _commit_rows(str((plan.get("tctx") or {}).get("break_id") or ""),
                 [_memory_row(f) for f in plan["brk"].facts], now_dt)


# --- Music Talk as the LLM planner's editorial material (Owner 12-06) ---------
# With a model writer, a break Talk could host is no longer read out as
# Music Assistant's sentences one after another (more than half of the
# breaks in one afternoon's review). The planner is offered the sentences Talk chose, as
# ordinary citable facts, and writes the break; Talk's own composition stays
# the fallback when the planner declines or is refused. Weak material is not
# offered: a sentence that only makes sense inside the article it came from
# ("the set went over well that night", "the guys were signed"),
# release chronology, and the encyclopedia's identity line. Skipped, never
# forced: with nothing worth saying the planner writes without it.
TALK_FACT_ID_PREFIX = "mt:"
#: the classifier's catalogue-scaffolding class ("is an American musician,
#: singer, songwriter", "their sixth album, released in 2013")
_WEAK_CATEGORIES = frozenset({"identity"})
_DANGLING_RE = re.compile(
    r"\bthe\s+(?:festival|show|concert|gig|event|performance|project|tour|session|"
    r"sessions|deal|incident|move|decision|guys|latter|former|"
    r"following\s+(?:year|month|week|day|album|record|spring|summer|fall|autumn|winter)|"
    r"same\s+(?:year|month|time|day)|next\s+(?:year|day|month|week))\b"
    r"|\bthat\s+(?:year|time|point|summer|winter|spring|fall|autumn|month)\b"
    r"|\b(?:had\s+begun|continued|soon|by\s+then|at\s+the\s+time|meanwhile|"
    r"eventually|subsequently|afterwards|once\s+again|ended\s+up)\b", re.IGNORECASE)
_OPENER_RE = re.compile(
    r"^\W*(?:this|these|those|it|they|he|she|his|her|their|however|meanwhile|later|"
    r"soon|eventually|afterwards|subsequently|also|additionally|then|after\s+that|"
    r"following\s+(?:this|that)|despite\s+this|although|though|but|and|so|"
    r"in\s+addition)\b", re.IGNORECASE)
#: the same, for the article's sentence -- less the plain subject pronouns
#: Talk resolves ("They were inducted..." -> "The Lantern Keepers were inducted...",
#: standalone and often the best material there is)
_SOURCE_OPENER_RE = re.compile(
    r"^\W*(?:this|these|those|however|meanwhile|later|soon|eventually|afterwards|"
    r"subsequently|also|additionally|then|after\s+that|following\s+(?:this|that)|"
    r"despite\s+this|although|though|but|and|so|in\s+addition)\b", re.IGNORECASE)
_MONTHS = (r"january|february|march|april|may|june|july|august|september|october|"
           r"november|december")
_CHRONOLOGY_RE = re.compile(
    r"\b(?:released|issued|put\s+out|came\s+out)\b[^.]*\b(?:" + _MONTHS
    + r"|over\s+the\s+course\s+of)\b", re.IGNORECASE)
#: a release verb with a dated YEAR ("in 2013", "mid-2013", "by 1997"), on
#: either side. Only a SHORT sentence is catalogue and nothing else ("In
#: mid-2013, Ines Marlo released her debut single "Paper Moons"." was
#: offered, cited and never said); a longer one carries the story the date
#: belongs to ("...both released in 2006, a quarter-century into her career").
_YEAR = r"(?:in|by|during|of|mid|early|late)[\s-]+(?:the\s+)?(?:1[89]|20)\d\ds?"
_RELEASE = r"(?:released|issued|put\s+out|came\s+out)"
_DATED_RELEASE_RE = re.compile(
    r"\b" + _RELEASE + r"\b[^.]*\b" + _YEAR + r"\b|\b" + _YEAR + r"\b[^.]*\b"
    + _RELEASE + r"\b", re.IGNORECASE)
_DATED_RELEASE_MAX_WORDS = 14
_SCHOOLING_RE = re.compile(
    r"\battended\b[^.]*\b(?:high\s+school|school|college|academy)\b", re.IGNORECASE)
#: longer sentences carry more than one break should take from one source
_TALK_FACT_MAX_WORDS = 40


def weak_reason(text: str, category: str | None = None,
                source_sentence: str | None = None) -> str | None:
    """Why a Music Talk sentence is not worth offering to the planner, or
    None when it stands on its own as something a host would say.
    `source_sentence` is the article's own sentence: Talk rewrites a
    leading "They" into the band's name, so "The Lantern Keepers ended up picking..."
    reads as standalone while the article's "They ended up picking..." is
    the end of a story the listener was never told."""
    t = str(text or "").strip()
    if not t:
        return "empty"
    if category in _WEAK_CATEGORIES:
        return "identity"
    if len(t.split()) > _TALK_FACT_MAX_WORDS:
        return "too_long"
    if _OPENER_RE.search(t) or _SOURCE_OPENER_RE.search(str(source_sentence or "")):
        return "continues_a_story"
    if _DANGLING_RE.search(t):
        return "needs_its_article"
    if _CHRONOLOGY_RE.search(t) or (
            len(t.split()) <= _DATED_RELEASE_MAX_WORDS and _DATED_RELEASE_RE.search(t)):
        return "release_chronology"
    if _SCHOOLING_RE.search(t):
        return "schooling"
    return None


#: words that say nothing about WHICH fact this is: function words, and
#: the catalogue vocabulary every music sentence shares. A value term is
#: never one of these.
_GENERIC = frozenset("""
a about above after again against all almost along already also although always among an and another any
are around as at away back be became because become been before being below between both but by came can
could did does doing down during each early even ever every few first for from further had has have having
he her here hers him his how however into its itself just last late later like made make many more most much
must near never next none nor not now off often once one only onto other our out over own same she should
since some still such than that the their them then there these they this those though through thus till
to too toward under until upon very was were what when where whether which while who whom whose why will
with within without would yet you your
album albums band bands song songs single singles track tracks record records recorded recording release
released releases music musical musician group groups year years time times called named known name title
titled studio debut second third fourth fifth sixth seventh eighth ninth tenth new old later initially
artist artists member members
originally including included various several number radio station tonight today night listen listening
""".split())
#: a title in quotes, straight or curly
_QUOTED_RE = re.compile(r"[\"“”]([^\"“”]{2,60})[\"“”]")
_VALUE_TERMS_MAX = 12


def _value_terms(text: str, names: list[str]) -> list[str]:
    """The words that make this sentence THIS fact, for the planner's
    realization policy (`realize.object`): numbers, quoted titles, and the
    distinctive words, with the fact's subject, its artist and the break's
    own song names taken out first -- naming the band is not stating the
    fact. A copy that cites the fact has to say at least one of them
    (smart_dj.fact_realized), and a copy that says none of them has cited
    it for nothing (smart_dj.citation_unsaid). Words are cut to a stem when
    the stem stays distinctive (>= 5 letters), so "picked at random"
    realizes "picking ... randomly"."""
    import smart_dj
    low = " " + smart_dj._norm(smart_dj.expand_apostrophe_years(text or "")) + " "
    masked = low
    for name in sorted({smart_dj._norm(n) for n in names if n}, key=len, reverse=True):
        if name:
            masked = masked.replace(" " + name + " ", " | ")
    out: list[str] = []

    def add(term: str) -> None:
        if term and term not in out and len(out) < _VALUE_TERMS_MAX:
            out.append(term)
    for q in _QUOTED_RE.findall(text or ""):
        nq = smart_dj._norm(q)
        if nq and (" " + nq + " ") in masked and nq not in _GENERIC:
            add(nq)
    words = [w for w in masked.split() if w != "|"]
    for w in words:
        if w.isdigit() and len(w) >= 2:
            add(w)
    # A term is matched as a SUBSTRING of the copy (stems), so a short
    # word is no evidence at all: "mid" (mid-2013) is inside "middle of
    # the night". Five letters, or four for a proper name ("York", "Brit").
    proper = {w.lower() for w in re.findall(r"\b[A-Z][A-Za-z]{3}\b", text or "")}
    # a word of a name is not the fact either: "Hollis's band members..."
    # left "hollis" behind the masked "Wren Hollis", so naming the
    # artist "said" the fact
    name_words = {w for n in names if n for w in smart_dj._norm(n).split()}
    for w in words:
        if w.isdigit() or w in _GENERIC or w in name_words or len(w) < 4 \
                or (len(w) == 4 and w not in proper):
            continue
        stem = re.sub(r"(?:ingly|edly|ing|ed|ly|es|s)$", "", w)
        add(stem if len(stem) >= 5 else w)
    return out


def _claim_grounds(text: str) -> list[str]:
    """The fact-shaped fragments a sentence states, so citing it licenses
    exactly its own claims (smart_dj's claim scanner masks a cited fact's
    grounds) and nothing beyond them."""
    import smart_dj
    low = smart_dj.expand_apostrophe_years(text or "").lower()
    out: list[str] = []
    for _label, rx in smart_dj._CLAIM_RE:
        for m in rx.finditer(low):
            g = m.group(0).strip()
            if g and g not in out:
                out.append(g)
    return out


def packet_id(rest_key: str) -> str:
    """The id a Talk sentence carries in the planner's packet (`mt:` + the
    rest key's hash): what a citation, the aired record and diagnostics
    name it by."""
    import hashlib
    return TALK_FACT_ID_PREFIX + hashlib.sha256(str(rest_key).encode()).hexdigest()[:12]


def editorial_facts(plan: dict[str, Any] | None) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """(knowledge-fact entries for the planner, {rest_key: why skipped}).
    Entries take the scheduler's `knowledge_facts` shape; `talk` carries
    what commit_aired needs. Never raises."""
    out: list[dict[str, Any]] = []
    skipped: dict[str, str] = {}
    try:
        tctx = (plan or {}).get("tctx") or {}
        songs = [str((tctx.get(side) or {}).get(k) or "")
                 for side in ("ending", "next") for k in ("artist", "title", "album")]
        for f in (plan or {}).get("brk").facts if plan and plan.get("brk") else []:
            why = weak_reason(f.text, f.category, (f.source or {}).get("source_sentence"))
            if why:
                skipped[f.rest_key] = why
                continue
            values = _value_terms(f.text, [f.subject or "", str((f.source or {}).get("artist") or "")]
                                  + songs)
            if not values:
                # nothing in it but names: no fact a listener could be told
                skipped[f.rest_key] = "names_only"
                continue
            out.append({
                "id": packet_id(f.rest_key),
                "about": f.side, "text": f.text, "kind": "talk",
                "anchor": f.subject or "", "grounds": _claim_grounds(f.text),
                "realize": {"object": values}, "fact_id": "",
                "talk": _memory_row(f)})
    except Exception:  # noqa: BLE001
        logger.warning("music_talk: editorial facts unavailable", exc_info=True)
        return [], skipped
    return out, skipped


def commit_aired(token: str, entries: list[dict[str, Any]] | None, cited_ids: list[str] | None,
                 text: str, now_dt: datetime | None = None) -> list[str]:
    """Rest and remember the talk facts the planner's AIRED copy cited AND
    actually said -- what commit() does for a Talk break, for exactly the
    facts the listener heard. Said means the planner's own realization
    test passes: the subject audible and at least one of the fact's value
    terms (smart_dj.fact_realized). Naming the artist is not saying the
    fact (12-06: three cited facts were rested with nothing of them on
    air). Offered-but-unsaid facts stay eligible. Returns the packet ids
    committed."""
    try:
        hit = _said(entries, cited_ids, text)
        _commit_rows(token, [e["talk"] for e in hit], now_dt)
        return [e["id"] for e in hit]
    except Exception:  # noqa: BLE001
        logger.warning("music_talk: aired talk facts not committed", exc_info=True)
        return []


def _distinctive(entry: dict[str, Any]) -> list[str]:
    """The value terms only this fact would put on air: numbers and the
    fact's own proper names (not the subject's or the songs')."""
    import smart_dj
    proper = {smart_dj._norm(w) for w in re.findall(r"\b[A-Z][A-Za-z']+",
                                                    str(entry.get("text") or ""))}
    return [t for t in (entry.get("realize") or {}).get("object") or []
            if t.isdigit() or t in proper]


def _carried(entry: dict[str, Any], text: str) -> bool:
    """Consumption is stricter than the planner's realization test: one
    ordinary word is not the fact. "quietly steered the band" was "said"
    by "a quiet weight" about the other song. When the
    fact has distinctive terms, one of them must be heard, or two of its
    ordinary terms."""
    strong = _distinctive(entry)
    if not strong:
        return True
    import smart_dj
    low = smart_dj._norm(smart_dj.expand_apostrophe_years(text or ""))
    if any(t in low for t in strong):
        return True
    terms = (entry.get("realize") or {}).get("object") or []
    return sum(1 for t in terms if t not in strong and t in low) >= 2


def _said(entries: list[dict[str, Any]] | None, cited_ids: list[str] | None,
          text: str) -> list[dict[str, Any]]:
    import smart_dj
    cited = set(cited_ids or ())
    return [e for e in entries or [] if e.get("id") in cited and e.get("talk")
            and smart_dj.fact_realized({"_anchor": e.get("anchor") or "",
                                        "_realize": dict(e.get("realize") or {})},
                                       text or "") is None
            and _carried(e, text)]


def said_ids(entries: list[dict[str, Any]] | None, cited_ids: list[str] | None,
             text: str) -> list[str]:
    """The packet ids commit_aired WILL rest for this copy -- the same test,
    nothing written. For the forensic record (render time): what the
    accepted copy carries, so a reader of the record sees Talk consumption
    beside the knowledge pack's (Talk facts were rested and remembered but
    were invisible in the aired record and the diagnostics export).
    Never raises."""
    try:
        return [e["id"] for e in _said(entries, cited_ids, text)]
    except Exception:  # noqa: BLE001
        return []


def plan_fact_ids(plan: dict[str, Any] | None) -> list[str]:
    """The packet ids of a Talk break's own facts (the template path, which
    commit() rests): the same id editorial_facts gives the sentence.
    Never raises."""
    try:
        return [packet_id(f.rest_key) for f in (plan or {})["brk"].facts if getattr(f, "rest_key", None)]
    except Exception:  # noqa: BLE001
        return []


# --- catalog sync ------------------------------------------------------------

def refresh_cache(api_fn=None, *, force: bool = False, now: float | None = None) -> dict[str, Any]:
    """Read MA's library listings with summary=false (no refresh side
    effect; never music/*/get) and bring the derived cache in line. Raises
    ma_catalog.CatalogError when MA cannot be read (the old cache stays)."""
    import ma_catalog
    c = cache()
    st = c.status()
    now = time.time() if now is None else now
    due = "full" if force else _refresh_due(st, now, c)
    if due is None:
        return {"skipped": "fresh"}
    args = {"summary": False}
    artists, t1 = ma_catalog._pages("music/artists/library_items", args, ma_catalog.MAX_ARTISTS, api_fn)
    albums, t2 = ma_catalog._pages("music/albums/library_items", args, ma_catalog.MAX_ARTISTS * 4, api_fn)
    tracks, t3 = [], False
    if due == "full":
        tracks, t3 = ma_catalog._pages("music/tracks/library_items", args, ma_catalog.MAX_TRACKS, api_fn)
    items = music_talk.items_from_ma_library(artists, albums, tracks)
    full = due == "full" and not (t1 or t2 or t3)
    rep = c.sync(items, full=full, now=now, ref_year=datetime.fromtimestamp(now).year)
    if due == "full":
        c.db.execute("insert or replace into meta values ('last_full_sync', ?)", (str(now),))
    changed = (rep.get("added", 0) + rep.get("changed", 0) + rep.get("rebuilt_dependency", 0)) > 0
    c.db.execute("insert or replace into meta values ('last_sync_changed', ?)", ("1" if changed else "0",))
    # consecutive syncs that found nothing new, for the light-sync backoff;
    # any new text resets it
    idle = dict(c.db.execute("select key, value from meta").fetchall()).get("light_idle") or 0
    try:
        idle = int(idle)
    except (TypeError, ValueError):
        idle = 0
    c.db.execute("insert or replace into meta values ('light_idle', ?)", (str(0 if changed else idle + 1),))
    c.db.commit()
    rep["kind"] = due
    rep["truncated"] = bool(t1 or t2 or t3)      # a truncated listing cannot prove a removal
    rep["material"] = material(c)
    logger.info("music_talk cache sync: %s", {k: rep[k] for k in ("kind", "items", "added", "changed", "removed",
                                                                  "facts_total", "elapsed_s", "material")})
    return rep


def ensure_cache_async(api_fn=None) -> bool:
    """Start one background sync when the cache is missing or old. Never
    blocks a render and never raises; True when one was started."""
    try:
        st = cache().status()
        fresh = _refresh_due(st, time.time()) is None
        with _LOCK:
            t = _STATE.get("sync_thread")
            if fresh or (t is not None and t.is_alive()):
                return False

            def run():
                try:
                    refresh_cache(api_fn)
                    _STATE.update(last_sync_error=None, last_sync_error_at=None)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("music_talk cache sync failed (old cache kept)", exc_info=True)
                    _STATE.update(last_sync_error=f"{type(exc).__name__}: {str(exc)[:160]}",
                                  last_sync_error_at=time.time())
                finally:
                    release()           # this thread's handle ends with it
            t = threading.Thread(target=run, name="music-talk-sync", daemon=True)
            _STATE["sync_thread"] = t
            t.start()
            return True
    except Exception:  # noqa: BLE001
        return False


__all__ = ["resolve", "apply", "commit", "contract", "refresh_cache", "ensure_cache_async", "cache", "release",
           "reset", "status", "material", "floor_reason", "hold_refused", "talk_host", "EngineLedger",
           "talk_config", "settle"]
