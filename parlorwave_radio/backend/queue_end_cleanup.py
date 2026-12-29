#!/usr/bin/env python3
"""WHEN the ended-queue sweep is asked for a slice (and nothing else).

Music Assistant marks a queue ENDED when its last item has played out. The
observer offers every look at such a queue here. This module decides only
whether NOW is a moment to ask the hygiene engine for ONE bounded slice of
its history sweep (queue_hygiene.sweep_ended, which keeps every gate and
does every read and the only write):

  * not at all unless the sweep is switched on
    (MUSICBRAIN_QUEUE_HYGIENE_ENDED=1; off by default);
  * not before the ending has lasted ENDED_SETTLE_S, so a listener who
    starts the queue again straight away never meets it;
  * not more often than ENDED_SLICE_GAP_S, so the station lock is free
    between slices;
  * and no more for this ending once the queue has been read clean from
    its first item, once the engine has refused for a reason another try
    will not change, or after ENDED_MAX_STALLED slices in a row that
    removed nothing.

It reads no queue, touches no Music Assistant call and no store, starts no
thread or timer and loops over nothing: its clock is the observer's look.

What it remembers -- which ending, when the last slice ran, where the next
may begin reading -- is convenience only. Lost on a restart, the next offer
begins again at the first item, and the engine reads the queue as it is.
"""

from __future__ import annotations

import logging
import threading
from typing import Any

import queue_hygiene

logger = logging.getLogger("musicbrain")

#: Seconds an ending must have lasted before the first slice.
ENDED_SETTLE_S = 120.0
#: Least seconds between two slices of one ending.
ENDED_SLICE_GAP_S = 10.0
#: Slices in a row that removed nothing before this ending is left alone.
ENDED_MAX_STALLED = 3
#: Engine answers another try will not change, for this ending.
ENDED_FINAL = frozenset({"disabled", "latched", "refused", "latch_tripped",
                         "error"})

DONE_CLEAN = "read_clean_from_the_first_item"
DONE_NO_PROGRESS = "no_progress"

_lock = threading.Lock()
_ended: dict[str, Any] | None = None


def reset() -> None:
    """Test seam: forget the current ending."""
    global _ended
    with _lock:
        _ended = None


def status() -> dict[str, Any] | None:
    with _lock:
        return dict(_ended) if _ended is not None else None


def offer(queue_id: str, *, at: float, ended_since: float | None
          ) -> dict[str, Any] | None:
    """One look at an ended queue. Returns the slice's bounded summary
    (counts and words, never item ids or tokens) when the engine was
    asked, else None. An operational refusal is the engine's own answer; a
    programming defect propagates to the observer's fence."""
    global _ended
    if not queue_id or ended_since is None:
        return None
    if not queue_hygiene.ended_cleanup_enabled():
        return None
    with _lock:
        if (_ended is None or _ended["queue_id"] != queue_id
                or _ended["since"] != ended_since):
            _ended = {"queue_id": queue_id, "since": ended_since,
                      "last_at": None, "start": 0, "slices": 0, "deleted": 0,
                      "stalled": 0, "done": ""}
        ep = _ended
        if ep["done"]:
            return None
        if at - ended_since < ENDED_SETTLE_S:
            return None
        if ep["last_at"] is not None and at - ep["last_at"] < ENDED_SLICE_GAP_S:
            return None
        ep["last_at"] = at
        start = ep["start"]
    result = queue_hygiene.sweep_ended(queue_id, start=start)
    outcome = str(result.get("outcome") or "")
    deleted = len(result.get("deleted") or ())
    scan = result.get("scan") or {}
    with _lock:
        if _ended is not ep:
            return None
        ep["slices"] += 1
        ep["deleted"] += deleted
        ep["stalled"] = 0 if deleted else ep["stalled"] + 1
        ep["start"] = int(result.get("next_start") or 0)
        if outcome == "no_candidates" and scan.get("end_reached"):
            if scan.get("from"):
                # clean from where it began reading: confirm from the first item
                ep["start"], ep["stalled"] = 0, 0
            else:
                ep["done"] = DONE_CLEAN
        elif outcome in ENDED_FINAL:
            ep["done"] = "%s:%s" % (outcome, result.get("reason") or "")
        elif ep["stalled"] >= ENDED_MAX_STALLED:
            ep["done"] = DONE_NO_PROGRESS
        summary = {"trigger": "queue_ended", "queue_id": queue_id,
                   "outcome": outcome, "reason": str(result.get("reason") or ""),
                   "deleted": deleted, "slices": ep["slices"],
                   "deleted_total": ep["deleted"], "done": ep["done"],
                   "remaining": int(result.get("remaining") or 0),
                   "lock_held_s": result.get("lock_held_s")}
    if summary["done"]:
        logger.info("queue_hygiene_ended_done queue=%s why=%s slices=%d "
                    "deleted=%d", queue_id, summary["done"], summary["slices"],
                    summary["deleted_total"])
    return summary
