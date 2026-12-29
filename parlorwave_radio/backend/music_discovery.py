#!/usr/bin/env python3
"""Automatic Music Knowledge Discovery V1: learn about what is about to play.

WHY. Music Talk speaks only from Music Assistant's own artist and album
descriptions, and MA describes only items in its library (MA 2.11
`metadata/update_metadata` refuses anything else; a Pandora artist object
carries no text at all). A station on the household's own files has a
described library; a Pandora station brings artists the library has never
held, so Talk has nothing to say about them and the DJ falls back to filler.
On a streaming station most of the artists played can have no description
anywhere.

WHAT. A small rolling look-ahead. When the observed queue changes (a Pandora
refill, a skip, a new station) the next LOOKAHEAD music tracks are read and,
nearest first, each track's artist and album are checked against the Talk
cache. Knowledge that already exists is reused whatever service the track
comes from: Talk finds a library artist by name, so a streamed track by a
library artist needs nothing. Only when an artist or album has no usable
knowledge does a background job ask MA for it:

  1. the MA library item of that name, when there is exactly one (MA's own
     identity: one library artist per artist, whichever services map to it
     -- never a second copy of the knowledge per provider);
  2. otherwise the track's own provider item is added to MA's library
     (artist or album only, never tracks; Pandora has no library-edit
     feature, so nothing is written to the Pandora account);
  3. MA fetches its description (`metadata/update_metadata`: MusicBrainz,
     TheAudioDB, Wikipedia -- MA's metadata providers, the canonical
     source);
  4. the description goes through Talk's own extraction and qualification
     (KnowledgeCache.sync, the same code the library sync runs), so a
     discovered fact is exactly as grounded as any other.

The next break that meets the artist finds the facts in the cache. The
library sync keeps them from then on (the item is in MA's library now).

SAFETY. One daemon worker thread, one MA job at a time; the observer only
sets a flag. Nothing here touches a queue, a player or a render. No job
starts while ParlorWave's own program (a break, News, an announcement) is
current or about to start, or within QUIET_LEAD_S of a song boundary. No
model is called: Talk's extraction is rule-based, so realtime DJ and Jarvis
inference never wait on discovery. Every outcome is remembered
(`discovery.db` beside the Talk cache): a described artist is not asked
again, a missing description is retried after RETRY_EMPTY_S, an MA failure
backs off (BACKOFF_S), and HOURLY_JOBS / DAILY_ADDS bound the work.

OFF SWITCH. A file `music_discovery.off` in the data directory, or
MUSIC_DISCOVERY=0, stops everything. Library ADDS are opt-in: the setting
dj.talk_library_additions (ParlorWave Settings, off by default) allows
them, and MUSIC_DISCOVERY_ADD=0 forces them off; without adds, existing
library items are still reused and refreshed.

REVERT. `python3 music_discovery.py added` lists what discovery added to
MA's library; `python3 music_discovery.py revert --apply` removes those
items again (non-recursive, and only items with no local-file mapping).
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import sys
import threading
import time
from typing import Any, Callable

logger = logging.getLogger("musicbrain")

#: music tracks looked at, from the one playing now
LOOKAHEAD = 5
#: queue items read to find them (breaks and News sit between songs)
SCAN_ITEMS = 12
#: look again this often even when the queue did not visibly change
RESCAN_S = 180.0
#: no MA job starts this close to the end of the current song
QUIET_LEAD_S = 30.0
#: jobs in one pass; the next pass starts again from the nearest track
MAX_JOBS_PER_PASS = 4
#: MA jobs per rolling hour, and library adds per rolling day
HOURLY_JOBS = 30
DAILY_ADDS = 60
#: a described item that is not in the cache is synced, never re-asked;
#: these are the retry intervals for the other outcomes
RETRY_EMPTY_S = 7 * 86400.0          # MA has no description (yet)
RETRY_NO_FACTS_S = 14 * 86400.0      # described, nothing Talk may say
RETRY_AMBIGUOUS_S = 7 * 86400.0      # two library items of that name
RETRY_NO_SOURCE_S = 86400.0          # not in the library and nothing to add
BACKOFF_S = (900.0, 3600.0, 6 * 3600.0, 24 * 3600.0)
#: MA answers update_metadata only when its lookups are done
METADATA_TIMEOUT_S = 90.0
LIBRARY_TIMEOUT_S = 20.0
#: An album add fetches the album from the service first, and a streamed
#: album add has been seen to take over 30 s and complete after the client
#: gave up.
ADD_TIMEOUT_S = 90.0

OFF_FILE = "music_discovery.off"

S_DONE = "done"              # described, facts now in the cache
S_NO_FACTS = "no_facts"      # described, nothing eligible to say
S_EMPTY = "empty"            # MA holds no description
S_AMBIGUOUS = "ambiguous"    # identity not reliable: two library items
S_NO_SOURCE = "no_source"    # not in the library, no provider item to add
S_FAILED = "failed"          # MA error or timeout: backoff
_RETRY = {S_EMPTY: RETRY_EMPTY_S, S_NO_FACTS: RETRY_NO_FACTS_S,
          S_AMBIGUOUS: RETRY_AMBIGUOUS_S, S_NO_SOURCE: RETRY_NO_SOURCE_S}

_LOCK = threading.Lock()
_WAKE = threading.Event()
_STATE: dict[str, Any] = {"armed": False, "snap": None, "sig": None, "last_scan": 0.0, "thread": None,
                          "last_pass_at": None, "last_error": None, "passes": 0, "jobs": 0}


# --- switches and storage -----------------------------------------------------

def _data_dir() -> str:
    import music_talk_adapter
    return music_talk_adapter._data_dir()


def enabled() -> bool:
    if os.environ.get("MUSIC_DISCOVERY", "1").strip().lower() in ("0", "false", "off", "no"):
        return False
    try:
        import paths
        return not os.path.exists(os.path.join(str(paths.BASE_DIR), OFF_FILE))
    except Exception:  # noqa: BLE001
        return True


def adds_allowed() -> bool:
    """May discovery ADD an item to the Music Assistant library? Only when
    the owner turned it on (settings dj.talk_library_additions, opt-in,
    Owner 2026-12-21). MUSIC_DISCOVERY_ADD=0 still forces it off. Without
    it discovery reuses and refreshes what the library already holds."""
    if os.environ.get("MUSIC_DISCOVERY_ADD", "").strip().lower() in ("0", "false", "off", "no"):
        return False
    try:
        import settings
        return (settings.load().get("dj") or {}).get("talk_library_additions") is True
    except Exception:  # noqa: BLE001 - unreadable settings never permit an add
        return False


_SCHEMA = """
create table if not exists subjects (
    kind text not null, key text not null, name text, artist text,
    state text, attempts integer not null default 0, next_at real, last_at real,
    reason text, library_uri text, added integer not null default 0, facts integer,
    primary key (kind, key));
create table if not exists jobs (at real not null, kind text, key text, state text, added integer);
"""


def _db(path: str | None = None) -> sqlite3.Connection:
    db = sqlite3.connect(path or os.path.join(_data_dir(), "discovery.db"), timeout=5)
    db.executescript(_SCHEMA)
    return db


def subject_key(kind: str, name: str, artist: str = "") -> str:
    from music_talk.text import fold
    return fold(name) if kind == "artist" else f"{fold(artist)}|{fold(name)}"


# --- the observer's side: one flag, nothing else ------------------------------

def arm() -> None:
    """The production observer's start (ma_observer.start_from_env). Until
    then observe() does nothing: an observer a test builds never starts a
    discovery thread."""
    _STATE["armed"] = True


def observe(snap: dict[str, Any]) -> None:
    """Called once per observer cycle (fenced by the caller). Remembers the
    snapshot for the quiet check and wakes the worker when the queue moved
    or RESCAN_S passed. Constant time; never reads MA."""
    if not _STATE.get("armed") or not enabled() or not isinstance(snap, dict):
        return
    now = time.time()
    sig = (snap.get("queue_id"), snap.get("current_index"), snap.get("items"))
    with _LOCK:
        _STATE["snap"] = snap
        moved = sig != _STATE["sig"]
        due = now - _STATE["last_scan"] >= RESCAN_S
        if snap.get("state") != "playing" or not (moved or due):
            return
        _STATE["sig"], _STATE["last_scan"] = sig, now
        t = _STATE["thread"]
        if t is None or not t.is_alive():
            t = threading.Thread(target=_run, name="music-discovery", daemon=True)
            _STATE["thread"] = t
            t.start()
    _WAKE.set()


def _run() -> None:
    while True:
        _WAKE.wait(RESCAN_S)
        _WAKE.clear()
        try:
            if enabled():
                snap = _STATE.get("snap")
                if isinstance(snap, dict) and snap.get("state") == "playing":
                    run_pass(snap)
        except Exception as exc:  # noqa: BLE001 - discovery must never die loudly
            _STATE["last_error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
            logger.warning("music discovery pass failed (nothing done)", exc_info=True)
        finally:
            try:
                import music_talk_adapter
                music_talk_adapter.release()
            except Exception:  # noqa: BLE001
                pass


# --- the quiet check ----------------------------------------------------------

def quiet(snap: dict[str, Any] | None = None, now: float | None = None) -> bool:
    """May an MA job start now? Not while ParlorWave's own program is current
    or about to start, and not within QUIET_LEAD_S of the song's end."""
    snap = snap if snap is not None else _STATE.get("snap")
    if not isinstance(snap, dict):
        return False
    try:
        import ma_observer
        at = time.time() if now is None else now
        if ma_observer.program_near(snap, at):
            return False
        item = snap.get("item") or {}
        dur = float(item.get("duration") or 0)
        el = ma_observer._effective_elapsed(snap, at)
        if dur > 0 and el is not None and dur - el < QUIET_LEAD_S:
            return False
    except Exception:  # noqa: BLE001 - unsure is not quiet
        return False
    return True


# --- reading the look-ahead ---------------------------------------------------

def music_tracks(items: list[dict[str, Any]], limit: int = LOOKAHEAD) -> list[dict[str, Any]]:
    """The first `limit` music tracks of a queue page: what each one names
    as artist and album, and the provider items to add if MA lacks them."""
    out = []
    for it in items or []:
        mi = it.get("media_item") if isinstance(it.get("media_item"), dict) else {}
        if str(mi.get("media_type") or "") != "track":
            continue
        prov = str(mi.get("provider") or "")
        if prov.startswith("builtin"):
            continue
        arts = [a for a in (mi.get("artists") or []) if isinstance(a, dict) and a.get("name")]
        if not arts:
            continue
        alb = mi.get("album") if isinstance(mi.get("album"), dict) else {}
        out.append({"title": str(mi.get("name") or ""), "provider": prov,
                    "artist": str(arts[0]["name"]), "artist_uri": str(arts[0].get("uri") or ""),
                    "album": str(alb.get("name") or ""), "album_uri": str(alb.get("uri") or "")})
        if len(out) >= limit:
            break
    return out


def subjects(track: dict[str, Any]) -> list[dict[str, Any]]:
    out = [{"kind": "artist", "name": track["artist"], "artist": track["artist"],
            "uri": track.get("artist_uri") or ""}]
    if track.get("album"):
        out.append({"kind": "album", "name": track["album"], "artist": track["artist"],
                    "uri": track.get("album_uri") or ""})
    return out


# --- what the Talk cache already knows ----------------------------------------

def talk_knowledge(kind: str, name: str, artist: str) -> tuple[str, str | None]:
    """('known', None): Talk has something to say about it already;
    ('undescribed', library_uri): MA's library holds it with no usable text;
    ('absent', None): not in the cache at all."""
    import music_talk_adapter
    row = music_talk_adapter.cache()._source(kind, name=name, artist=artist)
    if row is None:
        return "absent", None
    if (row[11] or 0) > 0:
        return "known", None
    return "undescribed", f"library://{kind}/{row[2]}"


# --- one pass -----------------------------------------------------------------

def _recent_counts(db: sqlite3.Connection, now: float) -> tuple[int, int]:
    jobs = db.execute("select count(*) from jobs where at > ?", (now - 3600,)).fetchone()[0]
    adds = db.execute("select count(*) from jobs where at > ? and added = 1", (now - 86400,)).fetchone()[0]
    return jobs, adds


def run_pass(snap: dict[str, Any], *, api_fn: Callable | None = None, now: float | None = None,
             quiet_fn: Callable[[], bool] | None = None, db_path: str | None = None) -> list[dict[str, Any]]:
    """One look-ahead pass. Returns the jobs it ran (for status and tests)."""
    api = api_fn or _ma_api
    qid = snap.get("queue_id")
    cur = snap.get("current_index")
    if not qid or not isinstance(cur, int):
        return []
    items = api("player_queues/items", {"queue_id": qid, "limit": SCAN_ITEMS, "offset": cur},
                LIBRARY_TIMEOUT_S)
    tracks = music_tracks(items if isinstance(items, list) else [])
    done: list[dict[str, Any]] = []
    db = _db(db_path)
    try:
        for subj in (s for t in tracks for s in subjects(t)):
            t_now = time.time() if now is None else now
            if len(done) >= MAX_JOBS_PER_PASS:
                break
            if done and _WAKE.is_set():
                break                           # the queue moved: start again from the nearest
            have, lib_uri = talk_knowledge(subj["kind"], subj["name"], subj["artist"])
            if have == "known":
                continue
            key = subject_key(subj["kind"], subj["name"], subj["artist"])
            row = db.execute("select state, next_at, attempts from subjects where kind = ? and key = ?",
                             (subj["kind"], key)).fetchone()
            if row and row[1] and row[1] > t_now:
                continue                        # remembered outcome, not due again yet
            jobs_h, adds_d = _recent_counts(db, t_now)
            if jobs_h >= HOURLY_JOBS:
                break
            if not (quiet_fn or quiet)():
                break                           # a boundary or program is near: next pass
            res = discover(subj, lib_uri, api=api, may_add=adds_allowed() and adds_d < DAILY_ADDS)
            attempts = (row[2] if row else 0) + 1
            if res["state"] == S_FAILED:
                nxt = t_now + BACKOFF_S[min(attempts, len(BACKOFF_S)) - 1]
            elif res["state"] == S_DONE:
                nxt = None
            else:
                nxt = t_now + _RETRY.get(res["state"], RETRY_EMPTY_S)
            prior_added = db.execute("select added, library_uri from subjects where kind = ? and key = ?",
                                     (subj["kind"], key)).fetchone()
            added = 1 if res.get("added") or (prior_added and prior_added[0]) else 0
            db.execute("insert or replace into subjects values (?,?,?,?,?,?,?,?,?,?,?,?)",
                       (subj["kind"], key, subj["name"], subj["artist"], res["state"],
                        0 if res["state"] == S_DONE else attempts, nxt, t_now, res.get("reason"),
                        res.get("library_uri") or (prior_added[1] if prior_added else None), added,
                        res.get("facts")))
            db.execute("insert into jobs values (?,?,?,?,?)",
                       (t_now, subj["kind"], key, res["state"], 1 if res.get("added") else 0))
            db.commit()
            done.append({**subj, **res})
            logger.info("music discovery: %s %r -> %s%s (%s)", subj["kind"], subj["name"], res["state"],
                        " +library" if res.get("added") else "", res.get("reason") or "-")
        db.execute("delete from jobs where at < ?", ((time.time() if now is None else now) - 2 * 86400,))
        db.commit()
    finally:
        db.close()
    with _LOCK:
        _STATE["last_pass_at"] = time.time() if now is None else now
        _STATE["passes"] += 1
        _STATE["jobs"] += len(done)
    return done


# --- one job ------------------------------------------------------------------

def _desc(item: Any) -> str:
    md = item.get("metadata") if isinstance(item, dict) else None
    return str((md or {}).get("description") or "").strip()


def find_library(kind: str, name: str, artist: str, api: Callable) -> list[dict[str, Any]]:
    """MA's library items of exactly this name (and, for an album, credited
    to this artist). Name equality as Talk folds it -- the same identity
    Talk's own lookup uses."""
    from music_talk.text import fold
    got = api(f"music/{kind}s/library_items", {"search": name, "limit": 25}, LIBRARY_TIMEOUT_S)
    out = []
    for it in got if isinstance(got, list) else []:
        if not isinstance(it, dict) or fold(it.get("name")) != fold(name):
            continue
        if kind == "album":
            names = {fold(a.get("name")) for a in (it.get("artists") or []) if isinstance(a, dict)}
            if fold(artist) not in names:
                continue
        out.append(it)
    return out


def discover(subj: dict[str, Any], lib_uri: str | None, *, api: Callable, may_add: bool) -> dict[str, Any]:
    """Resolve one artist or album to an MA library item, have MA describe
    it, and run the description through Talk's extraction. Never raises."""
    kind = subj["kind"]
    added = False
    uri = None
    try:
        item = None
        if lib_uri:
            item = api("music/item_by_uri", {"uri": lib_uri}, LIBRARY_TIMEOUT_S)
        if not isinstance(item, dict):
            found = find_library(kind, subj["name"], subj["artist"], api)
            if len(found) > 1:
                return {"state": S_AMBIGUOUS, "reason": f"{len(found)}_library_items"}
            item = found[0] if found else None
        if item is None:
            uri = subj.get("uri") or ""
            if not uri or uri.startswith("library://"):
                return {"state": S_NO_SOURCE, "reason": "no_provider_item"}
            if not may_add:
                return {"state": S_NO_SOURCE, "reason": "adds_paused"}
            try:
                item = api("music/library/add_item", {"item": uri}, ADD_TIMEOUT_S)
                why = "add_refused"
            except Exception as exc:  # noqa: BLE001
                item, why = None, f"add: {type(exc).__name__}: {str(exc)[:100]}"
            if not isinstance(item, dict) or not item.get("uri"):
                # MA can finish an add after the client gave up. It was not in
                # the library a moment ago, so one that is there now is ours:
                # the ledger has to know, or revert would leave it behind.
                found = find_library(kind, subj["name"], subj["artist"], api)
                if len(found) != 1:
                    return {"state": S_FAILED, "reason": why}
                item = found[0]
            added = True
        uri = str(item.get("uri"))
        if not _desc(item):
            got = api("metadata/update_metadata", {"item": uri}, METADATA_TIMEOUT_S)
            if isinstance(got, dict):
                item = got
        if not _desc(item):
            return {"state": S_EMPTY, "reason": "ma_has_no_description", "library_uri": uri, "added": added}
        n = _sync_into_talk(kind, item)
        return {"state": S_DONE if n > 0 else S_NO_FACTS, "reason": None if n > 0 else "nothing_eligible",
                "library_uri": uri, "added": added, "facts": n}
    except Exception as exc:  # noqa: BLE001 - one failed job is a retry, never a crash
        return {"state": S_FAILED, "reason": f"{type(exc).__name__}: {str(exc)[:120]}", "added": added,
                "library_uri": uri}


def _sync_into_talk(kind: str, item: dict[str, Any]) -> int:
    """The library sync's own path for one item: items_from_ma_library, then
    KnowledgeCache.sync (extraction, qualification, per-artist
    consolidation). Returns how many facts it may now say."""
    from datetime import datetime

    import music_talk
    import music_talk_adapter
    si = music_talk.items_from_ma_library([item] if kind == "artist" else [],
                                          [item] if kind == "album" else [])
    c = music_talk_adapter.cache()
    c.sync(si, full=False, ref_year=datetime.now().year)
    row = c.db.execute("select n_eligible from sources where item_key = ?", (si[0].key,)).fetchone()
    return int(row[0] or 0) if row else 0


def _ma_api(command: str, args: dict[str, Any], timeout: float) -> Any:
    import ma_queue
    return ma_queue._api(command, args, timeout=timeout)


# --- status and revert --------------------------------------------------------

def status() -> dict[str, Any]:
    out: dict[str, Any] = {"enabled": enabled(), "adds_allowed": adds_allowed(),
                           "running": bool(_STATE.get("thread") and _STATE["thread"].is_alive()),
                           "last_pass_at": _STATE.get("last_pass_at"), "passes": _STATE.get("passes"),
                           "last_error": _STATE.get("last_error")}
    try:
        db = _db()
        try:
            out["subjects"] = dict(db.execute("select state, count(*) from subjects group by state").fetchall())
            out["added_to_library"] = db.execute("select count(*) from subjects where added = 1").fetchone()[0]
            jobs_h, adds_d = _recent_counts(db, time.time())
            out["jobs_last_hour"], out["adds_last_day"] = jobs_h, adds_d
            out["recent"] = [dict(zip(("kind", "name", "state", "reason", "facts", "at"), r)) for r in db.execute(
                "select kind, name, state, reason, facts, last_at from subjects order by last_at desc limit 8")]
        finally:
            db.close()
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}"
    return out


def added_items(db_path: str | None = None) -> list[dict[str, Any]]:
    db = _db(db_path)
    try:
        return [dict(zip(("kind", "name", "artist", "library_uri", "state"), r)) for r in db.execute(
            "select kind, name, artist, library_uri, state from subjects where added = 1 order by last_at")]
    finally:
        db.close()


def revert(apply: bool = False, api: Callable | None = None, db_path: str | None = None) -> list[dict[str, Any]]:
    """Remove from MA's library what discovery added -- non-recursive, and
    only an item with no local-file mapping (a household's own files are
    never touched, even if MA merged them into the same artist)."""
    api = api or _ma_api
    out = []
    for it in added_items(db_path):
        uri = it.get("library_uri") or ""
        if not uri.startswith("library://"):
            continue
        kind, _, lib_id = uri[len("library://"):].partition("/")
        try:
            cur = api("music/item_by_uri", {"uri": uri}, LIBRARY_TIMEOUT_S)
        except Exception:  # noqa: BLE001
            out.append({**it, "action": "gone"})
            continue
        maps = (cur or {}).get("provider_mappings") or []
        if any(str(m.get("provider_domain") or "").startswith("filesystem") for m in maps):
            out.append({**it, "action": "kept_has_local_files"})
            continue
        if apply:
            api("music/library/remove_item", {"media_type": kind, "library_item_id": lib_id, "recursive": False},
                LIBRARY_TIMEOUT_S)
            db = _db(db_path)
            try:
                db.execute("update subjects set added = 0, state = 'reverted', next_at = ? where library_uri = ?",
                           (time.time() + 365 * 86400.0, uri))
                db.commit()
            finally:
                db.close()
        out.append({**it, "action": "removed" if apply else "would_remove"})
    return out


def _reset_for_test() -> None:
    with _LOCK:
        _STATE.update(armed=False, snap=None, sig=None, last_scan=0.0, last_pass_at=None, last_error=None, passes=0, jobs=0)
    _WAKE.clear()


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "added":
        print(json.dumps(added_items(), indent=1))
    elif cmd == "revert":
        print(json.dumps(revert(apply="--apply" in sys.argv), indent=1))
    else:
        print(json.dumps(status(), indent=1, default=str))
