"""Can this queue carry ParlorWave's program audio without touching the
listener's music?

A Music Assistant DYNAMIC queue (an Endless Mix, a similar dynamic mix, a
provider station: MA's `is_dynamic`) takes a play-next item literally only
when it is a TRACK. A sound effect sent there becomes a new pool source; the
new source rebuilds the whole upcoming tail and then resolves to nothing, so
the call succeeds, the break never airs and the listener's next songs were
replaced (MA 2.10.0 through 2.10.15, queue_loader `plays_next_track`;
Lab 2026-11-08, re-proven on 2.10.14 by the Lab 2026-12-06). MA 2.11.0rc3
fixed it upstream: any finite item sent next on a dynamic queue is inserted
literally and kept through refills and listener adds (Lab 2026-12-06,
`lab-inbound/endless-mix-2-10-14-lab-20261206`). A track would stay, and be analysed
into MA's Sonic Similarity and recommended back as music. So on such a
queue ParlorWave neither renders nor inserts anything, and says why.

ONE question, `blocks(state)`, asked at every door before audio exists or
reaches MA: the DJ pass before it plans or renders, try_insert before its
claim, the News planner before its feed check and intro, News's final gate
and, last, ma_queue.insert_next_many before the call. It answers only for a
queue MA CONFIRMS is dynamic (`is_dynamic is True` on a fresh read); a
queue that does not say (older MA, a field missing) keeps the old path and
its read-back (dj_engine.verify_placement). Nothing here writes to MA or
probes a queue: the only MA read is GET /info for the server's identity.

Whether this MA keeps a sound effect sent next on a dynamic queue, in
order:
  1. the setting playback.dynamic_queue_sound_effects: 'unsupported' always
     blocks; 'supported' lets inserts through until a read-back made under
     'supported' on THIS server proves otherwise (a verdict learned under
     'auto' does not overrule the owner: a locally patched MA reports the
     same identity as the build it patched, Lab 2026-11-08);
  2. what a read-back on this server identity (server_id + server_version)
     learned: a sound effect found where it was put, or not (`learn`);
  3. a release known to carry the fix (FIXED_IN_MA: 2.11.0rc3, the release
     candidate the Lab tested, and every later RC, 2.11.0 itself and later
     releases; earlier 2.11 pre-releases are not trusted);
  4. otherwise unsupported (every 2.10 release).
An upgrade or a replaced server is a new identity, so nothing learned about
the old one carries over.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Any

import paths

logger = logging.getLogger("musicbrain")

#: The reason every door reports when it refuses.
BLOCK_REASON = "queue_incompatible"

#: The first MA build that keeps a sound effect sent "next" on a dynamic
#: queue. 2.11.0rc3 is the release candidate the Lab qualified (2026-12-06:
#: started and appended mixes, News order, refills, listener adds, Flow on
#: and off); later RCs, 2.11.0 and later releases compare above it, earlier
#: 2.11 pre-releases (dev, alpha, beta, rc1, rc2) below it. A hint only: a
#: read-back on the server still overrides it (`learn`).
#: RECHECK on 2.11.0 final (Lab, one grep): queue_loader's `plays_next`
#: must still read `option == NEXT and (TRACK or (already_dynamic and not
#: is_dynamic_source(item)))`; tests/test_queue_compat.py pins this value.
FIXED_IN_MA: str | None = "2.11.0rc3"

SETTING_VALUES = ("auto", "supported", "unsupported")

#: How long a door's last answer for a queue stays on the status screen.
STATUS_TTL_S = 180.0

#: The listener's words (Owner, 2026-11-09). The panel shows the same three
#: parts; the backend's copy is for API answers and status.
LISTENER_TITLE = "DJ & News unavailable for this mix."
LISTENER_DETAIL = ("Music Assistant doesn't support ParlorWave announcements "
                   "in this playback mode. Your music will continue "
                   "uninterrupted.")
LISTENER_GUIDANCE = ("Start an album, a playlist or a ParlorWave station to "
                     "bring the DJ and News back.")
LISTENER_MESSAGE = f"{LISTENER_TITLE} {LISTENER_DETAIL} {LISTENER_GUIDANCE}"

#: What an owner setting 'supported' must be told (PUT /settings/playback
#: answers it; the log repeats it the first time the override lets audio
#: into a dynamic queue on a server).
SUPPORTED_WARNING = (
    "playback.dynamic_queue_sound_effects is 'supported': ParlorWave will "
    "insert DJ breaks and News into Music Assistant dynamic queues (an "
    "Endless Mix). If this Music Assistant does not really keep them, the "
    "first insert can rebuild or destroy the listener's upcoming music queue "
    "(once per server version; ParlorWave then stops trying). Set it only "
    "for a Music Assistant build known to carry the fix; 'auto' is the safe "
    "default.")

_lock = threading.Lock()
_last: dict[str, dict[str, Any]] = {}
_override_warned: set[str] = set()


def _learned_path():
    return paths.BASE_DIR / "queue_compat_learned.json"


def _identity_key(identity: dict[str, Any] | None) -> str | None:
    if not identity or not identity.get("server_id") \
            or not identity.get("server_version"):
        return None
    return f"{identity['server_id']}@{identity['server_version']}"


def _read_learned() -> dict[str, Any]:
    try:
        with open(_learned_path(), encoding="utf-8") as fh:
            doc = json.load(fh)
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


#: Pre-release stages, lowest first: a dev build comes before an alpha, a
#: beta, a release candidate and the final release of the same number.
_STAGES = {"dev": 0, "a": 1, "alpha": 1, "b": 2, "beta": 2, "rc": 3}
_FINAL = 4
_VERSION_RE = re.compile(
    r"\s*v?(\d+)\.(\d+)(?:\.(\d+))?"
    r"(?:[.\-_]?(dev|alpha|a|beta|b|rc)[.\-_]?(\d*))?"
    r"(?:\+[0-9A-Za-z.\-]*)?\s*")


def parse_ma_version(raw: Any) -> tuple[int, int, int, int, int] | None:
    """A Music Assistant server_version as a comparable
    (major, minor, patch, stage, number): '2.10.14' -> (2, 10, 14, 4, 0),
    '2.11.0rc3' -> (2, 11, 0, 3, 3), '2.11.0.dev20261201' -> (2, 11, 0, 0,
    20261201). A final release sorts above every pre-release of the same
    number. Anything else is None (unknown: no release hint applies)."""
    if raw is None or isinstance(raw, bool):
        return None
    m = _VERSION_RE.fullmatch(str(raw))
    if not m:
        return None
    major, minor, patch, stage, num = m.groups()
    rank = _FINAL if stage is None else _STAGES[stage]
    return (int(major), int(minor), int(patch or 0), rank,
            int(num) if num else 0)


def is_prerelease(raw: Any) -> bool:
    v = parse_ma_version(raw)
    return v is not None and v[3] != _FINAL


def version_at_least(raw: Any, floor: Any) -> bool:
    """True when `raw` parses and is at or above `floor` (a version string or
    an already parsed / (major, minor, patch) tuple). Unknown is False."""
    v = parse_ma_version(raw)
    if v is None or floor is None:
        return False
    if isinstance(floor, tuple):
        f = floor if len(floor) == 5 else (tuple(floor) + (0, 0, 0))[:3] + (_FINAL, 0)
    else:
        f = parse_ma_version(floor)
    return f is not None and v >= f


def _version_tuple(raw: Any) -> tuple[int, ...] | None:
    """(major, minor, patch) of a server_version, pre-release suffixes
    tolerated ('2.11.0rc3' -> (2, 11, 0)); None when unreadable."""
    v = parse_ma_version(raw)
    return v[:3] if v else None


def _setting() -> str:
    try:
        import settings
        return settings.dynamic_queue_sound_effects()
    except Exception:  # noqa: BLE001 - unreadable settings: decide on evidence
        return "auto"


def _identity() -> dict[str, Any] | None:
    try:
        import ma_queue
        return ma_queue.ma_server_identity()
    except Exception:  # noqa: BLE001 - an unknown server learned nothing
        return None


def sound_effects_supported() -> tuple[bool, str, dict[str, Any] | None]:
    """(supported, how it is known, server identity) for the connected MA.
    'how' is one of setting / learned / release / release_candidate /
    presumed (release_candidate: a pre-release at or above the tested RC)."""
    mode = _setting()
    if mode == "unsupported":
        return False, "setting", None
    identity = _identity()
    key = _identity_key(identity)
    record = (_read_learned().get(key) or {}) if key else {}
    learned = record.get("supported")
    if mode == "supported":
        if learned is False and record.get("mode") == "supported":
            return False, "learned", identity
        return True, "setting", identity
    if isinstance(learned, bool):
        return learned, "learned", identity
    raw = (identity or {}).get("server_version")
    if FIXED_IN_MA and version_at_least(raw, FIXED_IN_MA):
        # a tested release candidate says so: 2.11 final is still to recheck
        return True, ("release_candidate" if is_prerelease(raw)
                      else "release"), identity
    return False, "presumed", identity


def _track_path_on() -> bool:
    try:
        import settings
        return settings.program_audio_track_on_dynamic()
    except Exception:  # noqa: BLE001
        return False


def blocks(state: dict[str, Any] | None, queue_id: str | None = None
           ) -> str | None:
    """BLOCK_REASON when `state` (a fresh ma_queue.queue_state) is a queue
    MA confirms is dynamic and ParlorWave's audio would not stay in it;
    None otherwise, and None whenever the queue does not say. Never raises.

    The owner's track switch (playback.program_audio_track_on_dynamic) is
    the one way past it on an unsupported MA: that path keeps the break and
    feeds MA's similarity index, and is the owner's call (held for now).
    `queue_id` records the answer for the status screen."""
    try:
        dynamic = isinstance(state, dict) and state.get("is_dynamic") is True
        if not dynamic:
            reason = None
            how, identity = None, None
        elif _track_path_on():
            reason, how, identity = None, "track_setting", None
        else:
            ok, how, identity = sound_effects_supported()
            reason = None if ok else BLOCK_REASON
            if ok and how == "setting":
                _warn_override(identity)
    except Exception:  # noqa: BLE001 - unsure is the old path
        logger.debug("queue compatibility check failed", exc_info=True)
        return None
    if queue_id:
        _note(queue_id, reason, how, identity)
    return reason


def _warn_override(identity: dict[str, Any] | None) -> None:
    """The owner's 'supported' is letting audio into a dynamic queue: say
    so, loudly, once per server identity (Dev port)."""
    key = _identity_key(identity) or "unknown-server"
    with _lock:
        if key in _override_warned:
            return
        _override_warned.add(key)
    logger.warning("%s (Music Assistant %s)", SUPPORTED_WARNING,
                   (identity or {}).get("server_version") or "?")


def _note(queue_id: str, reason: str | None, how: str | None,
          identity: dict[str, Any] | None) -> None:
    with _lock:
        if reason is None:
            if _last.pop(queue_id, None) is not None:
                logger.info("queue %s can carry ParlorWave again", queue_id)
            return
        if queue_id not in _last:
            logger.info(
                "queue %s is a Music Assistant dynamic queue that drops "
                "ParlorWave's audio (%s, MA %s): DJ and News stay quiet on it",
                queue_id, how, (identity or {}).get("server_version") or "?")
        _last[queue_id] = {"reason": reason, "how": how,
                           "server_version": (identity or {}).get("server_version"),
                           "at": time.monotonic()}


def status_for(queue_id: str | None) -> dict[str, Any] | None:
    """What the status screen says for a queue a door refused recently, or
    None. Read only."""
    if not queue_id:
        return None
    with _lock:
        row = dict(_last.get(queue_id) or {})
    if not row or time.monotonic() - row.pop("at") > STATUS_TTL_S:
        return None
    row["message"] = LISTENER_MESSAGE
    row["title"], row["detail"], row["guidance"] = (
        LISTENER_TITLE, LISTENER_DETAIL, LISTENER_GUIDANCE)
    return row


def learn(state: dict[str, Any] | None, kept: bool) -> None:
    """Record what a read-back proved: a sound effect inserted next into a
    queue that `state` (the read just before the insert) confirms was
    dynamic was found where it was put (`kept`), or the queue no longer held
    it. Keyed by the server identity; best effort, never raises. A track
    sent by the owner's track switch proves nothing about sound effects."""
    try:
        if not (isinstance(state, dict) and state.get("is_dynamic") is True):
            return
        if _track_path_on():
            return
        identity = _identity()
        key = _identity_key(identity)
        if key is None:
            return
        mode = _setting()
        with _lock:
            doc = _read_learned()
            old = doc.get(key) or {}
            if old.get("supported") is bool(kept) and old.get("mode") == mode:
                return
            doc[key] = {"supported": bool(kept), "mode": mode,
                        "learned_at": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                    time.gmtime())}
            path = _learned_path()
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(doc, sort_keys=True), encoding="utf-8")
            tmp.replace(path)
        logger.info("Music Assistant %s %s a sound effect sent next on a "
                    "dynamic queue", identity.get("server_version"),
                    "keeps" if kept else "drops")
    except Exception:  # noqa: BLE001
        logger.debug("queue compatibility learn failed", exc_info=True)


def _reset_for_test() -> None:
    with _lock:
        _last.clear()
        _override_warned.clear()
