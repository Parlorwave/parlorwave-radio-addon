"""Observer-side Pandora wiring.

Called once per MA-observer cycle, FENCED by the caller (a failure here is
logged and never disturbs observation). It does two bounded things and adds no
autonomous policy:

  1. Classifies the active session's SOURCE MODE from the snapshot's dynamic
     identity, de-duplicated so the work (and the log line) happen on a real
     change, not on every position tick. An inserted local request or ParlorWave
     break never changes the mode, because the mode is the queue's is_dynamic
     identity, not the current item's provenance.

  2. Fires an ALREADY-ARMED local->Pandora handoff at the right boundary: when
     the intended transition item has PLAYED THROUGH and the queue has gone
     idle (its natural end, autoplay off). A pause, an explicit stop, a skip,
     or a source change cancels the pending handoff instead -- a user Stop can
     never trigger it. Firing is one-shot (source_handoff clears the intent
     before the start runs).
"""

from __future__ import annotations

import logging

import source_capabilities as SC
import source_handoff

logger = logging.getLogger("musicbrain")

# the last observed elapsed before a natural end is within this of the item's
# duration (covers one poll interval + a little slack).
_COMPLETION_SLACK_S = 12.0

_last_mode: dict[str, str] = {}


def snapshot_mode(snap: dict) -> str:
    """Source mode from an observer snapshot (is_dynamic first, item provenance
    as the fallback signal, UNKNOWN when neither proves it)."""
    dyn = snap.get("is_dynamic")
    if dyn is True:
        return SC.PANDORA_DYNAMIC_RADIO
    if dyn is False:
        return SC.LOCAL
    item = snap.get("item") or {}
    prov = SC.item_provenance({"uri": item.get("uri"),
                               "provider": item.get("provider")})
    if prov == SC.PANDORA_PROVIDER_MUSIC:
        return SC.PANDORA_DYNAMIC_RADIO
    return SC.UNKNOWN


def _played_through(item: dict, elapsed) -> bool:
    dur = item.get("duration")
    if not (isinstance(dur, (int, float)) and dur > 0):
        return False
    return isinstance(elapsed, (int, float)) and elapsed >= dur - _COMPLETION_SLACK_S


def _default_start(queue_id: str):
    def start(station_uri: str) -> None:
        import ma_queue
        import provider_music as PM
        import time
        ma_queue.start_station(queue_id, station_uri)
        with PM._LOCK:
            PM._STARTED[queue_id] = {"uri": station_uri, "at": time.time()}
    return start


def observe(prev: dict | None, snap: dict, events: list,
            *, start_fn=None, restart_fn=None) -> dict:
    """Reflect source mode and drive an armed handoff. Returns a bounded status
    for telemetry (no urls/tokens)."""
    qid = snap.get("queue_id")
    mode = snapshot_mode(snap)
    old_mode = _last_mode.get(qid)
    mode_changed = old_mode != mode
    if mode_changed:
        _last_mode[qid] = mode
        logger.info("pandora source_mode change: queue=%s %s -> %s",
                    qid, old_mode, mode)
        # Only LEAVING an already-active Pandora session invalidates a pending
        # handoff. A handoff lives THROUGH the local phase (mode stays local
        # until it fires), so a local/unknown mode must not cancel it.
        if old_mode == SC.PANDORA_DYNAMIC_RADIO:
            source_handoff.on_source_changed(qid)
            try:  # the station ParlorWave started is no longer what plays
                import provider_music as PM
                PM.forget_station(qid)
            except Exception:  # noqa: BLE001
                pass

    handoff_outcome = None
    h = source_handoff.pending(qid)
    if h is not None and prev is not None:
        prev_item = prev.get("item") or {}
        if (prev_item.get("queue_item_id") == h["trigger_qiid"]
                and prev.get("state") == "playing"):
            state = snap.get("state")
            ended = bool(snap.get("ended"))
            played = _played_through(prev_item, prev.get("elapsed_time"))
            start = start_fn or _default_start(qid)
            if played and (state == "idle" or ended):
                # the armed transition item played THROUGH and the queue idled
                # or MA marked it ended -> fire once (robust to a Cast device
                # that keeps reporting 'playing' at the item's duration)
                handoff_outcome = source_handoff.on_transition_completed(
                    qid, prev_item["queue_item_id"], start_fn=start)
            elif (not played) and state in ("idle", "paused", "gone", "missing"):
                # stopped / paused / skipped BEFORE a clean end -> cancel, never
                # fire (a user Stop must not become a handoff). A pause AT the
                # end leaves the intent armed (neither fires nor cancels).
                source_handoff.cancel(qid, reason=f"transition_{state}")
                handoff_outcome = "cancelled"

    # an explicit stop event also cancels (belt and braces)
    stopped = False
    for ev in events:
        if ev.get("kind") == "stop":
            source_handoff.on_stop(qid)
            stopped = True

    recovery = None
    if handoff_outcome is None and not stopped and ran_dry(prev, snap):
        recovery = _recover(qid, restart_fn)

    out = {"source_mode": mode, "mode_changed": mode_changed,
           "handoff": handoff_outcome,
           "provider": _provider_of_snap(snap) or _provider_of_snap(prev or {})}
    if recovery:
        out["recovery"] = recovery
    return out


# --- a service station that ran dry (P4) ------------------------------------------

#: at most one restart per queue in this long: a station that keeps running
#: dry (the account is playing elsewhere) is not fought over
RECOVERY_GAP_S = 600.0
#: a start older than this is not trusted to be the station playing now
RECOVERY_MAX_AGE_S = 12 * 3600.0
_last_recovery: dict[str, float] = {}


def _provider_of_snap(snap: dict) -> str | None:
    item = (snap or {}).get("item") or {}
    try:
        import provider_music as PM
        dom = PM.domain_of(item.get("uri") or item.get("provider"))
        return PM.display(dom) if dom else None
    except Exception:  # noqa: BLE001
        return None


def ran_dry(prev: dict | None, snap: dict) -> bool:
    """A service station's song PLAYED THROUGH and the queue went idle on
    it: the service sent no next song (it is playing on another device of
    the account, or is not answering). A pause, an explicit stop or a skip
    before the end is never this, nor is a queue that moved on."""
    if not prev or prev.get("state") != "playing" or snap.get("state") != "idle":
        return False
    item = prev.get("item") or {}
    if SC.item_provenance({"uri": item.get("uri"),
                           "provider": item.get("provider")}) != SC.PANDORA_PROVIDER_MUSIC:
        return False
    now_item = (snap.get("item") or {}).get("queue_item_id")
    if now_item not in (None, item.get("queue_item_id")):
        return False
    return _played_through(item, prev.get("elapsed_time"))


def _recover(qid: str, restart_fn=None) -> str:
    """Restart the station ParlorWave started on `qid` -- never `resume`,
    which replays old songs, and never MA's "take over stream". Only a
    station ParlorWave itself started here; once per RECOVERY_GAP_S. Only on
    an MA that does not recover a dry station itself: MA 2.11.0rc3+ does,
    and a restart there would race MA's own and replace the queue with a
    fresh station (Lab 12-07 WP7)."""
    import time
    import provider_music as PM
    if PM.native_station_recovery():
        logger.info("provider station ran dry on %s (left to Music Assistant's own recovery)", qid)
        return "left_to_ma"
    rec = PM.started_station(qid)
    if rec and time.time() - rec.get("at", 0) > RECOVERY_MAX_AGE_S:
        rec = None                      # too old to be sure it is still the one
    if not rec:
        logger.info("provider station ran dry on %s (not started here: left alone)", qid)
        return "ran_dry_left_alone"
    now = time.monotonic()
    if now - _last_recovery.get(qid, -1e9) < RECOVERY_GAP_S:
        logger.info("provider station ran dry again on %s (left alone)", qid)
        return "ran_dry_again"
    _last_recovery[qid] = now
    try:
        (restart_fn or PM.start_station)(qid, rec["uri"])
    except Exception as exc:  # noqa: BLE001
        logger.warning("provider station restart failed on %s: %s", qid, str(exc)[:200])
        return "restart_failed"
    logger.info("provider station ran dry on %s: restarted", qid)
    return "restarted"


def source_status_for(queue_id: str) -> dict:
    """The last classified source mode for a queue (diagnostic)."""
    return {"queue_id": queue_id,
            "source_mode": _last_mode.get(queue_id, SC.UNKNOWN)}


def _reset_for_test() -> None:
    _last_mode.clear()
    _last_recovery.clear()
