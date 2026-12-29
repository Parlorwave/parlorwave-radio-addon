"""The producer: an editor's plan becomes one playable generated bulletin.

RSS Newsroom V1, milestone M5. Sits between the editor (M4, a plan) and
the News scheduler (M6), and uses only what already exists: the
`generated_briefing` artifact row that news_bulletins reserves, the
persona's TTS route (Chatterbox-compatible engine, with the Home
Assistant TTS entity -- Piper -- as the bounded fallback where one is
configured), ffmpeg for assembly, the audio sanity gate, the artifact
activation seam, and the reservoir's bulletin lifecycle.

WHAT IT PROMISES.
  * A skip or hold plan produces nothing: no row, no audio, no record.
  * Every rendered segment is validated (bytes, decodable, duration,
    audible speech) before assembly; a bulletin is written only whole.
  * The assembled audio is written to the artifact's temp slot and
    activated atomically (os.replace + one database transaction) with a
    `published_at` the existing freshness gate accepts.
  * Reservoir stories are selected and prepared here, never aired: a
    render or insertion failure releases them (`failed`, `release`), and
    only news_schedule.on_music_track_start, through the M3 hook, ever
    marks them aired.
  * One production at a time (its OWN single-flight lock, not the
    publisher download lock: a render that takes minutes must never
    refuse a publisher source its fetch); a second request for the same
    slot answers `duplicate_pending` or `already_current`; a crash leaves
    a stale open record that the next request releases and replaces.
  * Rights are re-checked here: a pick whose article is not eligible, or
    a feature whose source's declared terms do not permit adaptation, is
    refused before any audio exists.
  * Bounded: words per TTS call, calls per bulletin, bytes and seconds
    per segment, one retry per segment, a whole-bulletin render budget.
  * No scheduler lock is taken here. The producer WORKER (M6, below)
    runs this on its own thread, outside news_schedule._pass_lock.

THE SCHEDULER'S SIDE (RSS Newsroom M6). `fetch_for_schedule` is what the
planner calls in place of `news_bulletins.fetch_latest_bulletin` for a
source of kind generated_briefing, under its pass lock, and it must be
FAST: it reads the job registry and the stores, starts (or finds) the one
worker thread, and answers `already_current`, `briefing_preparing` or a
skip reason. The worker fetches the briefing's text feeds through the
vetted seam, feeds the reservoir, asks the editor, and produces -- all
off the planner's lock, bounded by an ingest budget and the render
budget, one slot at a time. No second scheduler: the planner's own
ticks poll the registry.

No panel, no new queue, no model.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import news_bulletins
import news_reservoir as R

logger = logging.getLogger("musicbrain")

SEGMENT_MAX_WORDS = 40
SEGMENT_MAX_CHARS = 600
MAX_SEGMENTS = 80
SEGMENT_MIN_S = 0.3
SEGMENT_MAX_S = 60.0
SEGMENT_MAX_BYTES = 8 * 1024 * 1024
SEGMENT_RETRIES = 1                 # one retry on the same engine, then the fallback
RENDER_BUDGET_S = float(os.environ.get("NEWS_RENDER_BUDGET_S", "420"))
STALE_OPEN_S = 900.0                # an open record this old with no artifact is a crash leftover
SAMPLE_RATE = 24000
#: The scheduler's side (M6). A briefing is prepared from GENERATED_LEAD_S
#: before its target (news_schedule.GENERATED_LEAD_S, 10 min: prepare at
#: :50). No preparation may START later than LAST_START_LEAD_S before the
#: target (:55): a render begun later would not be ready for the on-time
#: window, and the slot is given up instead of chased. One retry after a
#: failed attempt, if it still fits. A bulletin that finishes after its
#: slot has expired is released unaired: its stories stay eligible.
LAST_START_LEAD_S = 300.0
MAX_ATTEMPTS = 2
#: Reading the briefing's feeds is bounded as a whole: once this many
#: seconds have gone to feeds, the remaining ones are recorded as skipped
#: for this slot rather than fetched. Five feeds at the network seam's own
#: worst case would otherwise exceed the lead.
INGEST_BUDGET_S = float(os.environ.get("NEWS_INGEST_BUDGET_S", "180"))
#: The floor below which a bulletin is HELD rather than aired: the
#: artifact gate refuses audio under 30 s (news_bulletins.MIN_DURATION_S),
#: and at ~0.4 s a spoken word that is about 75 words. Nothing is ever
#: added to reach it; the stories wait for the next slot.
MIN_BULLETIN_WORDS = 75
#: Tests run the worker inline (no thread) so a simulated day is
#: deterministic; production never sets this.
RUN_INLINE = False
#: Test seams for the worker: the feed fetch (news_text_feeds.inspect's
#: fetch_fn shape) and the TTS engines. None means the real ones.
FEED_FETCH: Callable[[str], dict[str, Any]] | None = None
TTS_FOR_TESTS: Callable[[str], bytes] | None = None
FALLBACK_FOR_TESTS: Callable[[str], bytes] | None = None
DEPS_FOR_TESTS: dict[str, Any] | None = None
#: Pauses after a paragraph, by role (seconds). Frames carry no pause of
#: their own: they are spoken in the same breath as what follows.
GAPS = {"open": 0.7, "lead": 0.55, "update": 0.55, "headline": 0.45, "tech": 0.5,
        "feature": 0.45, "credit": 0.5, "close": 0.0}
DEFAULT_GAP = 0.4
MP3_ARGS = ["-ac", "1", "-ar", str(SAMPLE_RATE), "-codec:a", "libmp3lame",
            "-b:a", "64k", "-f", "mp3"]

# result reasons
SKIPPED, CHECKS_FAILED, NO_PICKS, INELIGIBLE_PICK = "skipped", "checks_failed", "no_picks", "ineligible_pick"
BULLETIN_ON_AIR, PRODUCTION_IN_PROGRESS = "bulletin_on_air", "production_in_progress"
DUPLICATE_PENDING, ALREADY_CURRENT = "duplicate_pending", "already_current"
RENDER_FAILED, RENDER_BUDGET_EXCEEDED = "render_failed", "render_budget_exceeded"
AUDIO_INVALID, ACTIVATION_FAILED = "audio_invalid", "activation_failed"
# the scheduler's answers (M6)
BRIEFING_PREPARING = "briefing_preparing"        # the worker is on it; ask again next tick
BRIEFING_FAILED = "briefing_failed"              # every attempt failed; the slot is given up
BRIEFING_TOO_LATE = "briefing_too_late"          # too late to start a render for this slot
TOO_SHORT_HELD = "too_short_held"                # under the 30 s floor: held, never padded
DEADLINE_MISSED = "deadline_missed"              # produced after the slot expired: released
#: Reasons that end the slot: the planner records them as the hour's skip.
TERMINAL_REASONS = frozenset((
    "nothing_new", "single_thin_story_held", "no_airable_copy", "all_feeds_failed",
    CHECKS_FAILED, NO_PICKS, INELIGIBLE_PICK, TOO_SHORT_HELD, BRIEFING_FAILED,
    BRIEFING_TOO_LATE, DEADLINE_MISSED, "station_clock_unknown"))

# One production at a time, process-wide, and a lock of its OWN: the
# publisher download lock stays free for a publisher source's fetch while
# a bulletin renders (M6 scope 6). The artifact switch itself is per-source
# and transactional, so the two never touch the same row or file.
_produce_lock = threading.Lock()


class ProductionError(Exception):
    def __init__(self, reason: str, detail: str = ""):
        super().__init__(detail or reason)
        self.reason, self.detail = reason, detail


# --- segments ------------------------------------------------------------------------

def _sentences(text: str) -> list[str]:
    return R.split_sentences(text)


def _chunks(text: str, max_words: int = SEGMENT_MAX_WORDS) -> list[str]:
    """Sentence-bounded chunks of at most max_words; a single sentence
    longer than that is split at commas or, failing that, by words."""
    out: list[str] = []
    cur: list[str] = []
    for s in _sentences(text):
        if len(s.split()) > max_words:
            if cur:
                out.append(" ".join(cur))
                cur = []
            parts = re.split(r"(?<=,)\s+", s)
            buf: list[str] = []
            for p in parts:
                if buf and len(" ".join(buf + [p]).split()) > max_words:
                    out.append(" ".join(buf))
                    buf = []
                buf.append(p)
            if buf:
                words = " ".join(buf).split()
                for i in range(0, len(words), max_words):
                    out.append(" ".join(words[i:i + max_words]))
            continue
        if cur and len(" ".join(cur + [s]).split()) > max_words:
            out.append(" ".join(cur))
            cur = []
        cur.append(s)
    if cur:
        out.append(" ".join(cur))
    return [c for c in out if c.strip()]


def segments(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """The TTS calls for a plan: [{text, gap_after, roles}]. A frame is
    merged into the first chunk of the paragraph it introduces (a call's
    first word is the one an engine most often garbles), paragraphs are
    chunked at sentence boundaries, and the pause after each paragraph
    follows its role."""
    out: list[dict[str, Any]] = []
    pending_frame = ""
    for p in plan["script"]["paras"]:
        text = (p.get("text") or "").strip()
        if not text:
            continue
        if p.get("frame"):
            pending_frame = (pending_frame + " " + text).strip()
            continue
        chunks = _chunks(text)
        if pending_frame:
            chunks[0] = (pending_frame + " " + chunks[0]).strip() if chunks else pending_frame
            if not chunks:
                chunks = [pending_frame]
            pending_frame = ""
        gap = GAPS.get(p["role"], DEFAULT_GAP)
        for i, c in enumerate(chunks):
            out.append({"text": c[:SEGMENT_MAX_CHARS], "roles": [p["role"]],
                        "gap_after": gap if i == len(chunks) - 1 else 0.25})
    if pending_frame:
        out.append({"text": pending_frame, "roles": ["frame"], "gap_after": DEFAULT_GAP})
    if len(out) > MAX_SEGMENTS:
        raise ProductionError(RENDER_FAILED, f"{len(out)} segments exceed {MAX_SEGMENTS}")
    return out


# --- audio (ffmpeg, argv only) ---------------------------------------------------------

def _run(args: list[str], data: bytes, timeout: float = 120) -> bytes:
    proc = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", *args],
                          input=data, capture_output=True, timeout=timeout)
    if proc.returncode != 0 or not proc.stdout:
        raise RuntimeError(f"ffmpeg failed: {proc.stderr[:200]!r}")
    return proc.stdout


def to_mp3(audio: bytes) -> bytes:
    """Any ffmpeg-readable audio -> the pinned MP3 contract."""
    return _run(["-i", "pipe:0", *MP3_ARGS, "pipe:1"], audio)


def to_pcm(audio: bytes) -> bytes:
    """Any ffmpeg-readable audio -> raw s16le mono at SAMPLE_RATE."""
    return _run(["-i", "pipe:0", "-f", "s16le", "-ac", "1", "-ar", str(SAMPLE_RATE), "pipe:1"], audio)


def pcm_to_mp3(pcm: bytes) -> bytes:
    return _run(["-f", "s16le", "-ac", "1", "-ar", str(SAMPLE_RATE), "-i", "pipe:0",
                 *MP3_ARGS, "pipe:1"], pcm, timeout=300)


def silence(seconds: float) -> bytes:
    return b"\x00" * (int(SAMPLE_RATE * max(0.0, seconds)) * 2)


def probe_bytes(mp3: bytes) -> float | None:
    import audio_probe
    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as f:
        f.write(mp3)
        path = Path(f.name)
    try:
        return audio_probe.duration(path)
    finally:
        path.unlink(missing_ok=True)


def assemble(mp3_segments: list[tuple[bytes, float]], deps: dict[str, Any]) -> bytes:
    """One MP3 from validated segments and their pauses: decode each to
    PCM, join with digital silence, encode once."""
    pcm = bytearray()
    for mp3, gap in mp3_segments:
        pcm += deps["to_pcm"](mp3)
        pcm += silence(gap)
    return deps["pcm_to_mp3"](bytes(pcm))


# --- rendering -----------------------------------------------------------------------------

def _validate_segment(audio: bytes, deps: dict[str, Any]) -> tuple[bytes, float]:
    """(mp3, seconds) for one rendered segment, or ProductionError."""
    if not audio:
        raise ProductionError(AUDIO_INVALID, "empty audio")
    if len(audio) > SEGMENT_MAX_BYTES:
        raise ProductionError(AUDIO_INVALID, f"segment of {len(audio)} bytes exceeds the cap")
    try:
        mp3 = deps["to_mp3"](audio)
    except Exception as exc:  # noqa: BLE001 - ffmpeg boundary
        raise ProductionError(AUDIO_INVALID, f"undecodable audio: {str(exc)[:120]}")
    seconds = deps["probe"](mp3)
    if seconds is None or seconds < SEGMENT_MIN_S or seconds > SEGMENT_MAX_S:
        raise ProductionError(AUDIO_INVALID, f"segment duration {seconds}")
    ok, stats = deps["sanity"](mp3)
    if not ok:
        raise ProductionError(AUDIO_INVALID, "audio sanity: " + ",".join(stats.get("reasons", [])))
    return mp3, seconds


def render_segments(segs: list[dict[str, Any]], tts: Callable[[str], bytes],
                    fallback: Callable[[str], bytes] | None, deps: dict[str, Any],
                    station_name: str | None = None) -> dict[str, Any]:
    """Every segment rendered and validated, or ProductionError. Each
    segment gets one retry on the primary engine, then the fallback
    (once); the whole render has a time budget."""
    clock = deps.get("clock", time.monotonic)
    started = clock()
    out: list[tuple[bytes, float]] = []
    retries = fallbacks = 0
    try:
        import speech
        norm = lambda t: speech.normalize_for_tts(t, station_name)  # noqa: E731
    except Exception:  # noqa: BLE001
        norm = lambda t: t  # noqa: E731
    for i, seg in enumerate(segs):
        if clock() - started > RENDER_BUDGET_S:
            raise ProductionError(RENDER_BUDGET_EXCEEDED,
                                  f"segment {i + 1}/{len(segs)} after {clock() - started:.0f} s")
        text = norm(seg["text"])
        last: Exception | None = None
        done = None
        for attempt in range(1 + SEGMENT_RETRIES):
            try:
                done = _validate_segment(tts(text), deps)
                break
            except Exception as exc:  # noqa: BLE001 - engine or validation
                last = exc
                if attempt < SEGMENT_RETRIES:
                    retries += 1
        if done is None and fallback is not None:
            try:
                done = _validate_segment(fallback(text), deps)
                fallbacks += 1
            except Exception as exc:  # noqa: BLE001
                last = exc
        if done is None:
            reason = last.reason if isinstance(last, ProductionError) else RENDER_FAILED
            raise ProductionError(reason, f"segment {i + 1}: {str(last)[:160]}")
        mp3, seconds = done
        out.append((mp3, seg["gap_after"]))
    return {"segments": out, "retries": retries, "fallbacks": fallbacks,
            "render_s": round(clock() - started, 1),
            "audio_s": round(sum(deps["probe"](m) or 0 for m, _ in out), 1)}


# --- the default engines --------------------------------------------------------------------

def default_tts() -> Callable[[str], bytes]:
    """The persona's route: the Chatterbox-compatible engine the station
    already speaks with (dj_engine.default_tts)."""
    import dj_engine
    return dj_engine.default_tts


def default_fallback() -> Callable[[str], bytes] | None:
    """The Home Assistant TTS entity (Piper on most installations) when
    the persona's refs name one; otherwise no fallback."""
    try:
        import settings
        refs = settings.load()["dj"]["persona"]["voice"].get("refs") or {}
    except Exception:  # noqa: BLE001
        return None
    entity = (refs.get("ha_tts_entity") or "").strip()
    if not entity:
        return None
    import providers

    def ha(text: str) -> bytes:
        return providers.ha_tts_synthesize(text, entity)
    return ha


def default_deps() -> dict[str, Any]:
    import audio_sanity
    return {"to_mp3": to_mp3, "to_pcm": to_pcm, "pcm_to_mp3": pcm_to_mp3,
            "probe": probe_bytes, "sanity": audio_sanity.check_speech,
            "clock": time.monotonic}


# --- rights ------------------------------------------------------------------------------

def check_rights(plan: dict[str, Any], res: R.Reservoir) -> None:
    """Every pick's article must still be eligible; a feature's article
    must be feature-capable under its source's declared terms. Raises
    ProductionError(INELIGIBLE_PICK)."""
    for story, aid, role in plan.get("picks") or []:
        a = res.db.execute("SELECT eligible, feature_ok, licence, story FROM articles WHERE aid=?",
                           (aid,)).fetchone()
        if a is None or a["story"] != story:
            raise ProductionError(INELIGIBLE_PICK, f"pick {aid} is not an article of {story}")
        if not a["eligible"]:
            raise ProductionError(INELIGIBLE_PICK, f"pick {aid} is not eligible")
        if role == "feature" and not (a["feature_ok"] and a["licence"] in R.FEATURE_LICENCES):
            raise ProductionError(INELIGIBLE_PICK, f"pick {aid}: terms do not permit a feature")


# --- the production ----------------------------------------------------------------------------

def _open_record_for_slot(res: R.Reservoir, slot: str, db_path, now: datetime) -> dict[str, Any] | None:
    """An OPEN reservoir bulletin for this slot, with the state of its
    artifact row: {bid, state, created, row_state, has_audio}."""
    row = res.db.execute(
        "SELECT bid, state, created FROM bulletins WHERE slot=? AND state IN (?,?,?) "
        "ORDER BY created DESC LIMIT 1", (slot, *R.OPEN_STATES)).fetchone()
    if row is None:
        return None
    art = news_bulletins.get_bulletin(row["bid"], db_path)
    has_audio = bool(art and art.get("state") == "cached" and art.get("audio_path")
                     and Path(art["audio_path"]).exists())
    return {"bid": row["bid"], "state": row["state"], "created": row["created"],
            "row_state": (art or {}).get("state"), "has_audio": has_audio}


def _on_air_blocks(source_id: str, db_path) -> tuple[bool, str]:
    """Is a bulletin of THIS source committed to air right now?

    news_schedule.bulletin_locked is the authority for "an artifact is
    queued or playing", and it exists because activating a replacement
    expires the previous cached row OF THE SAME SOURCE and deletes its
    file -- a queued URL turning into silence mid-event. That is the only
    hazard, and it is per source: another newsroom's bulletin on air is
    no reason to delay preparing ours (the :50 preparation would
    otherwise lose every hour a publisher bulletin airs at :45). A locked
    token whose row cannot be read is treated as ours: fail closed."""
    try:
        import news_schedule
        locked, token = news_schedule.bulletin_locked()
    except Exception:  # noqa: BLE001 - no state file: nothing on air
        return False, ""
    if not locked:
        return False, ""
    try:
        row = news_bulletins.get_bulletin(token, db_path)
    except Exception:  # noqa: BLE001
        row = None
    if row is None or row.get("source_id") == source_id:
        return True, token
    return False, token


def produce(plan: dict[str, Any], source: dict[str, Any], now: datetime, *,
            db_path=None, reservoir_path=None,
            tts: Callable[[str], bytes] | None = None,
            fallback: Callable[[str], bytes] | None = None,
            station_name: str | None = None,
            deps: dict[str, Any] | None = None,
            stale_open: bool = False) -> dict[str, Any]:
    """Render and activate the bulletin a plan describes, for the briefing
    `source` (an M2 generated_briefing entry: id, name). `now` is an aware
    datetime; the bulletin's `published_at` is this instant in UTC.

    `stale_open` says the caller KNOWS no production is running for this
    slot (the worker, which is the only producer in the process, holds
    the single-flight lock): an open record without audio is then a
    leftover of a crash or a failed attempt and is released at once,
    rather than after STALE_OPEN_S.

    Returns {"ok", "reason"/"result", "token", ...}. Never raises for an
    expected outcome; a failed production leaves a `failed` artifact row,
    a `failed` reservoir record, no temp file, and every story eligible."""
    if now.tzinfo is None:
        raise ValueError("now must be aware")
    if plan.get("kind") not in ("roundup", "feature"):
        return {"ok": False, "reason": SKIPPED, "skip_reason": plan.get("reason_code"),
                "produced": False}
    if plan.get("checks"):
        return {"ok": False, "reason": CHECKS_FAILED, "checks": plan["checks"], "produced": False}
    if not plan.get("picks"):
        return {"ok": False, "reason": NO_PICKS, "produced": False}
    source_id = str(source.get("id") or "")
    if not source_id:
        raise ValueError("source needs an id")
    slot = str(plan.get("slot") or plan.get("at") or now.isoformat(timespec="minutes"))
    locked, token = _on_air_blocks(source_id, db_path)
    if locked:
        return {"ok": False, "reason": BULLETIN_ON_AIR, "token": token, "produced": False}
    if not _produce_lock.acquire(blocking=False):
        return {"ok": False, "reason": PRODUCTION_IN_PROGRESS, "produced": False}
    deps = {**default_deps(), **(deps or {})} if deps is not None else default_deps()
    tts = tts or default_tts()
    fallback = fallback if fallback is not None else default_fallback()
    try:
        with R.Reservoir(reservoir_path) as res:
            try:
                check_rights(plan, res)
            except ProductionError as exc:
                return {"ok": False, "reason": exc.reason, "error": exc.detail, "produced": False}
            open_rec = _open_record_for_slot(res, slot, db_path, now)
            if open_rec is not None:
                if open_rec["has_audio"]:
                    return {"ok": True, "result": ALREADY_CURRENT, "token": open_rec["bid"],
                            "produced": False}
                age = (now - R._when(open_rec["created"])).total_seconds() \
                    if R._when(open_rec["created"]) else STALE_OPEN_S + 1
                stale_row = open_rec["row_state"] in (None, "failed", "expired")
                if stale_open or age > STALE_OPEN_S or stale_row:
                    res.release(open_rec["bid"], now, "crash_recovered")
                    news_bulletins._transition(open_rec["bid"], ("discovered", "downloading"),
                                               "failed", now, db_path, error="crash_recovered")
                    logger.warning("news producer: released stale open bulletin %s (%s, row %s)",
                                   open_rec["bid"][:8], open_rec["state"], open_rec["row_state"])
                else:
                    return {"ok": False, "reason": DUPLICATE_PENDING, "token": open_rec["bid"],
                            "produced": False}
            title = f"{plan.get('station') or 'ParlorWave News'} {slot}"[:200]
            published_at = now.astimezone(timezone.utc).isoformat(timespec="seconds")
            row = news_bulletins.create_generated_row(source_id, title, now, db_path,
                                                      published_at=published_at)
            token = row["token"]
            res.select(token, slot, plan["kind"], plan["picks"], now,
                       words=int(plan.get("words") or 0), script=plan.get("script"))
            news_bulletins._transition(token, ("discovered",), "downloading", now, db_path)
            tmp = news_bulletins._tmp_path(token)
            try:
                segs = segments(plan)
                rendered = render_segments(segs, tts, fallback, deps, station_name)
                mp3 = assemble(rendered["segments"], deps)
                pres = news_bulletins.presentation_for(source_id, "", title,
                                                       str(source.get("name") or ""))
                tag = b""
                try:
                    tag = news_bulletins._presentation_tag(pres)
                except Exception:  # noqa: BLE001 - a tag is never load-bearing
                    tag = b""
                tmp.parent.mkdir(parents=True, exist_ok=True)
                with tmp.open("wb") as f:
                    f.write(tag + mp3)
                    f.flush()
                    os.fsync(f.fileno())
                duration = news_bulletins._validate_audio(tmp)
                duration = news_bulletins.append_tail_silence(tmp)
                if news_bulletins._program_audio_as_sound_effect():
                    duration = news_bulletins.level_for_sound_effect(tmp, token, pres, duration)
                size = tmp.stat().st_size
                activated = news_bulletins.activate_artifact(token, tmp, size, duration, now, db_path)
                if not activated.get("ok"):
                    raise ProductionError(ACTIVATION_FAILED, activated.get("reason", "failed"))
            except ProductionError as exc:
                _fail(res, token, tmp, now, db_path, exc.reason, exc.detail)
                return {"ok": False, "reason": exc.reason, "error": exc.detail, "token": token,
                        "produced": False}
            except news_bulletins.FeedError as exc:
                _fail(res, token, tmp, now, db_path, AUDIO_INVALID, str(exc))
                return {"ok": False, "reason": AUDIO_INVALID, "error": str(exc)[:200],
                        "token": token, "produced": False}
            except Exception as exc:  # noqa: BLE001 - the failure boundary
                _fail(res, token, tmp, now, db_path, RENDER_FAILED, str(exc))
                logger.warning("news producer: bulletin %s failed: %s", token[:8], exc)
                return {"ok": False, "reason": RENDER_FAILED, "error": str(exc)[:200],
                        "token": token, "produced": False}
            res.prepared(token, now)
            # Housekeeping under the publisher's download lock, briefly and
            # only if it is free soon: cleanup reaps files the state
            # machine does not name, and a publisher download in flight
            # keeps its own temp (TMP_GRACE_S) -- but one sweeper at a time
            # is the discipline the publisher path keeps, so it is kept.
            if news_bulletins._download_lock.acquire(timeout=5):
                try:
                    news_bulletins.cleanup(now, db_path)
                except Exception:  # noqa: BLE001 - housekeeping
                    pass
                finally:
                    news_bulletins._download_lock.release()
            return {"ok": True, "result": "produced", "token": token, "produced": True,
                    "duration_s": duration, "size_bytes": size, "segments": len(segs),
                    "retries": rendered["retries"], "fallback_segments": rendered["fallbacks"],
                    "render_s": rendered["render_s"], "published_at": published_at,
                    "kind": plan["kind"], "words": plan.get("words")}
    finally:
        _produce_lock.release()


def _fail(res: R.Reservoir, token: str, tmp: Path, now: datetime, db_path,
          reason: str, detail: str) -> None:
    tmp.unlink(missing_ok=True)
    news_bulletins._transition(token, ("downloading", "discovered"), "failed", now, db_path,
                               error=f"{reason}: {detail}"[:300])
    try:
        res.failed(token, now, reason)
    except R.ReservoirError:
        pass


# --- the scheduler's side (M6 calls these; tests prove them) ---------------------------------

def mark_queued(token: str, now: datetime, reservoir_path=None) -> bool:
    """The scheduler inserted the bulletin into the queue. Still not aired."""
    if not R.exists(reservoir_path):
        return False
    with R.Reservoir(reservoir_path) as res:
        try:
            res.queued(token, now)
            return True
        except R.ReservoirError:
            return False


def release(token: str, now: datetime, reason: str, reservoir_path=None) -> bool:
    """Insertion failed, the slot was missed, or the bulletin was discarded:
    the stories go back to the pool. The artifact row is left as it is
    (a cached file can still be reused by a retry)."""
    if not R.exists(reservoir_path):
        return False
    with R.Reservoir(reservoir_path) as res:
        return res.release(token, now, reason)


# --- the scheduler's fast path and the one worker (M6) ---------------------------------------
#
# The planner (news_schedule._plan) calls fetch_for_schedule under its pass
# lock, on every tick inside the check window until the slot's bulletin is
# cached. The call reads; it never renders. The render runs on ONE worker
# thread, bounded, outside every lock the planner holds; the planner's own
# next tick sees what it did. A process restart loses the registry and
# nothing else: the reservoir records which attempts failed (bounding the
# retries), the artifact row and file say whether the bulletin exists, and
# a half-finished record is released on sight (stale_open).

_job_lock = threading.Lock()
_worker_lock = threading.Lock()         # one worker thread at a time
_JOBS: dict[str, dict[str, Any]] = {}   # slot -> {state, attempt, result, started, ...}
JOB_HISTORY = 12                        # bounded: a day of slots


def _job(slot: str) -> dict[str, Any] | None:
    with _job_lock:
        j = _JOBS.get(slot)
        return dict(j) if j else None


def _put_job(slot: str, **fields: Any) -> dict[str, Any]:
    with _job_lock:
        j = _JOBS.setdefault(slot, {"slot": slot, "attempt": 0, "state": "idle",
                                    "result": None})
        j.update(fields)
        while len(_JOBS) > JOB_HISTORY:
            oldest = next(iter(_JOBS))
            if oldest == slot or _JOBS[oldest].get("state") == "running":
                break
            del _JOBS[oldest]
        return dict(j)


def reset_jobs() -> None:
    """Tests: a process restart forgets the registry (and only the registry)."""
    with _job_lock:
        _JOBS.clear()


def _attempts_recorded(res: R.Reservoir, slot: str) -> int:
    """Failed attempts the reservoir remembers for this slot: the bound
    that survives a restart."""
    row = res.db.execute("SELECT COUNT(*) AS n FROM bulletins WHERE slot=? AND state IN (?,?)",
                         (slot, R.FAILED, R.RELEASED)).fetchone()
    return int(row["n"] or 0)


def _cached_for_slot(res: R.Reservoir, slot: str, db_path) -> str | None:
    """The token of a prepared or queued bulletin for this slot whose
    audio is on disk, else None."""
    rec = _open_record_for_slot(res, slot, db_path, datetime.now(timezone.utc))
    if rec and rec["has_audio"] and rec["state"] in (R.PREPARED, R.QUEUED):
        return rec["bid"]
    return None


def _target(cfg: dict[str, Any]) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(cfg.get("target_at") or ""))
    except ValueError:
        return None
    return t if t.tzinfo is not None else None


def fetch_for_schedule(bulletins: dict[str, Any] | None = None,
                       now: datetime | None = None, db_path=None,
                       reservoir_path=None) -> dict[str, Any]:
    """The planner's fetch for a generated briefing, in the shape of
    news_bulletins.fetch_latest_bulletin's answer. `bulletins` is the
    briefing's view (news_sources.as_feed_config) with the planner's
    `slot` (the target-hour key) and `target_at` (aware, station-local)
    added. Fast by construction: no network, no render.

      {"ok": True,  "result": "already_current", "token": ...}  cached for this slot
      {"ok": False, "reason": "briefing_preparing"}              the worker is on it
      {"ok": False, "reason": <terminal>}                        the slot is given up
    """
    import service_clock
    cfg = bulletins or {}
    slot = str(cfg.get("slot") or "")
    source_id = str(cfg.get("source_id") or "")
    target_at = _target(cfg)
    if not slot or not source_id or target_at is None:
        return {"ok": False, "reason": "source_unconfigured",
                "error": "a briefing fetch needs slot, source_id and target_at"}
    now_inst = service_clock.instant(now)
    # 1. The bulletin for THIS slot already exists: the planner's
    #    freshness and retirement checks take it from here.
    if R.exists(reservoir_path):
        with R.Reservoir(reservoir_path) as res:
            token = _cached_for_slot(res, slot, db_path)
            attempts = _attempts_recorded(res, slot)
    else:
        token, attempts = None, 0
    if token:
        return {"ok": True, "result": ALREADY_CURRENT, "token": token}
    # 2. The registry: what this process already did for the slot.
    job = _job(slot)
    if job and job["state"] == "running":
        return {"ok": False, "reason": BRIEFING_PREPARING, "attempt": job["attempt"]}
    if job and job["state"] == "done":
        res_ = job.get("result") or {}
        reason = res_.get("reason")
        if res_.get("ok") and res_.get("token"):
            # produced, but no longer cached for the slot (retired, superseded)
            return {"ok": False, "reason": "bulletin_retired", "token": res_["token"]}
        if reason in TERMINAL_REASONS:
            return {"ok": False, "reason": reason, "error": res_.get("error")}
        attempts = max(attempts, int(job.get("attempt") or 0))
    # 3. Another slot's worker is still running: wait for it (one worker).
    other = _running_job()
    if other is not None and other["slot"] != slot:
        return {"ok": False, "reason": BRIEFING_PREPARING, "busy_with": other["slot"]}
    # 4. Bounds: attempts and the last-start deadline.
    if attempts >= MAX_ATTEMPTS:
        return {"ok": False, "reason": BRIEFING_FAILED, "attempts": attempts}
    if now_inst > target_at.astimezone(timezone.utc) - timedelta(seconds=LAST_START_LEAD_S):
        return {"ok": False, "reason": BRIEFING_TOO_LATE, "attempts": attempts}
    # 5. Start the one worker.
    started = _start_job(cfg, slot, target_at, attempts + 1, db_path, reservoir_path)
    if not started:
        return {"ok": False, "reason": BRIEFING_PREPARING, "busy": True}
    if RUN_INLINE:
        # the job ran to completion in this call: answer from its outcome
        job = _job(slot) or {}
        res_ = job.get("result") or {}
        if res_.get("ok") and res_.get("token"):
            return {"ok": True, "result": ALREADY_CURRENT, "token": res_["token"],
                    "produced": True, "attempt": job.get("attempt")}
        reason = res_.get("reason") or RENDER_FAILED
        if reason in TERMINAL_REASONS:
            return {"ok": False, "reason": reason, "error": res_.get("error")}
        # a failed attempt with a retry still possible: ask again next tick
        return {"ok": False, "reason": BRIEFING_PREPARING, "attempt": job.get("attempt"),
                "last_error": reason}
    return {"ok": False, "reason": BRIEFING_PREPARING, "attempt": attempts + 1}


def _running_job() -> dict[str, Any] | None:
    with _job_lock:
        for j in _JOBS.values():
            if j.get("state") == "running":
                return dict(j)
    return None


def _start_job(cfg: dict[str, Any], slot: str, target_at: datetime, attempt: int,
               db_path, reservoir_path) -> bool:
    """Claim the worker and run the slot's job on it (inline in tests).
    False when a worker is already busy."""
    if not _worker_lock.acquire(blocking=False):
        return False
    _put_job(slot, state="running", attempt=attempt, result=None,
             started=datetime.now(timezone.utc).isoformat(timespec="seconds"))

    def run() -> None:
        try:
            try:
                result = _run_job(cfg, slot, target_at, attempt, db_path, reservoir_path)
            except Exception as exc:  # noqa: BLE001 - the worker's failure boundary
                logger.warning("news briefing worker failed for %s: %s", slot, exc,
                               exc_info=True)
                result = {"ok": False, "reason": RENDER_FAILED, "error": str(exc)[:200]}
            _put_job(slot, state="done", result=result,
                     finished=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        finally:
            _worker_lock.release()

    if RUN_INLINE:
        run()
        return True
    try:
        threading.Thread(target=run, name=f"news-briefing-{slot[-12:]}", daemon=True).start()
    except Exception:  # noqa: BLE001 - never leak the claim
        _worker_lock.release()
        _put_job(slot, state="done", result={"ok": False, "reason": RENDER_FAILED,
                                             "error": "worker thread could not start"})
        raise
    return True


def _feed_fetch() -> Callable[[str], dict[str, Any]] | None:
    return FEED_FETCH


def _ingest(cfg: dict[str, Any], res: R.Reservoir, now: datetime) -> dict[str, Any]:
    """Read every text feed the briefing names into the reservoir, within
    INGEST_BUDGET_S. Each feed's outcome is a feed_run row; the editor's
    `all_feeds_failed` reads them. A feed that fails leaves what it gave
    earlier in the reservoir (stories hold across a bad fetch)."""
    import news_text_feeds
    out: dict[str, Any] = {"ok": 0, "failed": 0, "skipped": 0, "new": 0}
    started = time.monotonic()
    for feed in cfg.get("feeds") or []:
        fid = str(feed.get("id") or "")
        if not fid or not feed.get("feed_url"):
            continue
        if time.monotonic() - started > INGEST_BUDGET_S:
            res.feed_run(fid, "skipped", now, reason="ingest_budget")
            out["skipped"] += 1
            continue
        source = {"id": fid, "name": feed.get("name") or fid,
                  "short": feed.get("name") or fid, "site": feed.get("name") or fid,
                  "licence": feed.get("licence") or "unknown"}
        rules = {"licence": source["licence"], "name": source["name"],
                 "short": source["short"], "site": source["site"],
                 "skip_notices": feed.get("skip_notices") is True}
        try:
            _got, _feed, items = news_text_feeds.inspect(
                feed["feed_url"], rules, now, fetch_fn=_feed_fetch())
        except news_text_feeds.TextFeedError as exc:
            state = "blocked" if exc.code == "blocked_address" else "failed"
            res.feed_run(fid, state, now, code=exc.code, message=str(exc)[:160])
            out["failed"] += 1
            continue
        except Exception as exc:  # noqa: BLE001 - parse of any shape
            res.feed_run(fid, "failed", now, code="unreadable", message=str(exc)[:160])
            out["failed"] += 1
            continue
        stats = res.ingest(source, items, now)
        res.feed_run(fid, "ok", now, **stats)
        out["ok"] += 1
        out["new"] += int(stats.get("new") or 0)
    return out


def _release_other_slots(res: R.Reservoir, source_id: str, slot: str, now: datetime,
                         db_path) -> int:
    """A bulletin this source prepared for an EARLIER slot that never
    reached the queue is not this slot's bulletin: its spoken clock is
    that hour's. It is retired (the serving gate answers silence for it)
    and its stories go back to the pool. A queued one is the planner's
    lifecycle's to release; an aired one is already spent."""
    n = 0
    rows = res.db.execute(
        "SELECT bid, slot FROM bulletins WHERE state=? AND slot!=?",
        (R.PREPARED, slot)).fetchall()
    for row in rows:
        art = news_bulletins.get_bulletin(row["bid"], db_path)
        if art is None or art.get("source_id") != source_id:
            continue
        try:
            import program_tokens
            program_tokens.retire([row["bid"]], program_tokens.KIND_NEWS, None, db_path)
        except Exception:  # noqa: BLE001 - best effort; the row is superseded anyway
            pass
        res.release(row["bid"], now, "slot_missed")
        n += 1
    return n


def _run_job(cfg: dict[str, Any], slot: str, target_at: datetime, attempt: int,
             db_path, reservoir_path) -> dict[str, Any]:
    """One attempt at one slot: feeds -> reservoir -> editor -> producer.
    Returns the fetch-shaped outcome the registry keeps."""
    import service_clock
    source_id = str(cfg.get("source_id") or "")
    now = service_clock.now()
    try:
        import settings
        station = f"{settings.resolved_station_name()} News"
    except Exception:  # noqa: BLE001
        station = "ParlorWave News"
    source_entry = {"id": source_id, "name": cfg.get("source_name") or "",
                    "kind": news_bulletins.ORIGIN_GENERATED}
    import news_editor
    with R.Reservoir(reservoir_path) as res:
        _release_other_slots(res, source_id, slot, now, db_path)
        ingest = _ingest(cfg, res, now)
        views = {}
        for feed in cfg.get("feeds") or []:
            fid = str(feed.get("id") or "")
            if fid:
                views[fid] = {"name": feed.get("name") or fid, "short": feed.get("name") or fid,
                              "site": feed.get("name") or fid,
                              "licence": feed.get("licence") or "unknown"}
        # Planned FOR the slot: the spoken clock is the slot's and ages
        # are judged at airtime, as the Lab's day was.
        length = str(cfg.get("length") or "medium")
        if length not in news_editor.DURATIONS:
            length = "medium"
        try:
            import settings as _settings
            reuse_h = _settings.story_reuse_hours()
        except Exception:  # noqa: BLE001 - a settings read never stops News
            reuse_h = 0.0
        plan = news_editor.plan(res, views, target_at, length, station=station,
                                reuse_after_h=reuse_h)
        plan["slot"] = slot
    if plan.get("kind") == "skip":
        return {"ok": False, "reason": plan.get("reason_code") or "nothing_new",
                "error": plan.get("reason"), "ingest": ingest, "attempt": attempt}
    if plan.get("checks"):
        return {"ok": False, "reason": CHECKS_FAILED, "error": "; ".join(
            str(c) for c in plan["checks"])[:200], "ingest": ingest, "attempt": attempt}
    if int(plan.get("words") or 0) < MIN_BULLETIN_WORDS:
        return {"ok": False, "reason": TOO_SHORT_HELD,
                "error": f"{plan.get('words')} words is under the {MIN_BULLETIN_WORDS}-word floor; held",
                "ingest": ingest, "attempt": attempt}
    out = produce(plan, source_entry, now, db_path=db_path, reservoir_path=reservoir_path,
                  tts=TTS_FOR_TESTS, fallback=FALLBACK_FOR_TESTS,
                  station_name=station.removesuffix(" News"),
                  deps=DEPS_FOR_TESTS, stale_open=True)
    out["ingest"] = ingest
    out["attempt"] = attempt
    if out.get("ok") and out.get("token"):
        # THE DEADLINE. A bulletin finished after its slot expired will not
        # air as this slot and must not air as the next: released, retired.
        import news_schedule
        done = service_clock.now()
        if done > news_schedule.expiry_for(target_at).astimezone(timezone.utc):
            release(out["token"], done, DEADLINE_MISSED, reservoir_path)
            try:
                import program_tokens
                program_tokens.retire([out["token"]], program_tokens.KIND_NEWS, None, db_path)
            except Exception:  # noqa: BLE001
                pass
            logger.warning("news briefing for %s finished after the slot expired; released",
                           slot)
            return {"ok": False, "reason": DEADLINE_MISSED, "token": out["token"],
                    "attempt": attempt}
        logger.info("news briefing for %s prepared: %s words, %.0f s audio, %s segments, "
                    "render %.0f s (attempt %d)", slot, plan.get("words"),
                    out.get("duration_s") or 0, out.get("segments"),
                    out.get("render_s") or 0, attempt)
    elif (out.get("reason") == AUDIO_INVALID
          and "implausible bulletin duration" in str(out.get("error") or "")):
        # under the artifact floor (news_bulletins.MIN_DURATION_S): a
        # hold, never a retry and never padding
        out["reason"] = TOO_SHORT_HELD
    else:
        logger.warning("news briefing for %s attempt %d: %s (%s)", slot, attempt,
                       out.get("reason"), str(out.get("error") or "")[:120])
    return out


# --- what the Newsroom screen asks (M7) -----------------------------------------
# One generated briefing's WORK as facts, for newsroom.py to put into
# sentences: is the worker on it, is a bulletin prepared and playable for a
# coming slot, what did the last record of this source become. Read-only,
# bounded (one registry read, two small queries), and fenced: a status
# screen must never be the failure. The words live in newsroom.py beside
# every other Newsroom sentence, so this answers in states, not prose.

def briefing_work(source_id: str, db_path=None, reservoir_path=None) -> dict[str, Any]:
    """{"running": {slot, attempt, started} | None,
        "prepared": {bid, slot, kind, words, created, prepared, state, has_audio} | None,
        "latest": {bid, slot, kind, words, state, created, prepared, queued,
                   aired, closed, reason, stories} | None}"""
    out: dict[str, Any] = {"running": None, "prepared": None, "latest": None}
    sid = str(source_id or "")
    if not sid:
        return out
    try:
        with _job_lock:
            for j in _JOBS.values():
                if j.get("state") == "running" and str(j.get("slot") or "").endswith("#" + sid):
                    out["running"] = {"slot": j.get("slot"), "attempt": j.get("attempt"),
                                      "started": j.get("started")}
                    break
        if not R.exists(reservoir_path):
            return out
        like = "%#" + sid
        # a READER: /news/status asks this on every poll, and a status read
        # must neither write the reservoir nor wait behind the producer
        with R.Reservoir.read_only(reservoir_path) as res:
            row = res.db.execute(
                "SELECT bid, slot, kind, words, created, prepared, state FROM bulletins "
                "WHERE slot LIKE ? AND state IN (?, ?) ORDER BY created DESC LIMIT 1",
                (like, R.PREPARED, R.QUEUED)).fetchone()
            if row is not None:
                try:
                    art = news_bulletins.get_bulletin(row["bid"], db_path)
                except Exception:  # noqa: BLE001
                    art = None
                has_audio = bool(art and art.get("state") == "cached" and art.get("audio_path")
                                 and Path(art["audio_path"]).exists())
                out["prepared"] = {"bid": row["bid"], "slot": row["slot"], "kind": row["kind"],
                                   "words": row["words"], "created": row["created"],
                                   "prepared": row["prepared"], "state": row["state"],
                                   "has_audio": has_audio}
            last = res.db.execute(
                "SELECT bid, slot, kind, words, state, created, prepared, queued, aired, "
                "closed, reason FROM bulletins WHERE slot LIKE ? ORDER BY created DESC LIMIT 1",
                (like,)).fetchone()
            if last is not None:
                n = res.db.execute("SELECT COUNT(*) AS n FROM bulletin_items WHERE bid=?",
                                   (last["bid"],)).fetchone()
                out["latest"] = {k: last[k] for k in last.keys()}
                out["latest"]["stories"] = int((n["n"] if n else 0) or 0)
    except Exception:  # noqa: BLE001 - reporting must not break airing
        logger.debug("briefing_work unavailable for %s", sid, exc_info=True)
    return out
