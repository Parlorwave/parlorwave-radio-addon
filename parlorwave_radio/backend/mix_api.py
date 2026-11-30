"""The ONE door to the listener's music programming, for every surface.

The panel's Request Line (typed) and Home Assistant Assist (spoken) both
send the listener's words here, through the integration's
`parlorwave_radio/mix` command and `parlorwave_radio.mix` service. There
is no second implementation: the reading (mix_reader, or an installed
interpreter checked by `_valid`), the conversation (mix_conversation:
library resolution, conflicts, the DJ's answer), the store and the
immediate attempt at a requested song all happen behind `handle`.

Conversational Music Programming V2: "play more Pearl Jam", "make it
every third song", "mix in some Beatles too", "less country", "play Jeremy
by Pearl Jam next", "what are you mixing in right now?", "back to normal".
The Christmas mix ("add a Christmas song every third song") is one case
of it and reads exactly as before.

A sentence that is not about the music programming is answered
`handled: False` (`not_a_mix_request`): the panel then carries on with its
own Request Line flow (stations, what's playing), unchanged; Assist says it
did not understand.

PLAYBACK IS NOT PROGRAMMING (MXR, Owner 11-17): "stop the music", "pause",
"turn it off" are answered honestly and change nothing.

THE SPEAKER IS NEVER GUESSED: the queue is the one the DJ is on now
(output_target.resolve, as the Request Line's single song does), unless
the caller names a player. Everything asked is stored on THAT queue's
program and delivered only there. The station clock comes from the HA
snapshot (dj_context.station_now); without it nothing is set -- a
preference's lifetime is on the listener's clock or not at all.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import replace
from datetime import datetime
from typing import Any, Callable

import mix_conversation as MC
import mix_directive as MD
import mix_executor as MX
import mix_program as MP
import mix_reader as R
import mix_subjects as MS

logger = logging.getLogger("musicbrain")

_PASS_LOCK = threading.Lock()

#: queue_id -> set when that queue's mix tick is over. The DJ's scheduling
#: pass waits on it (settle) before it reads the queue: a DJ that read the
#: next song while the mix was putting another one there would write a
#: break for a successor that is no longer next, and lose it at its claim
#: (successor_mismatch). Process memory only; a restart has no tick in flight.
_IN_FLIGHT: dict[str, list[threading.Event]] = {}
_FLIGHT_LOCK = threading.Lock()
#: The longest the DJ waits for a mix tick. A tick is one queue read, one
#: cached library read and at most one insert with its read-back (about a
#: second in practice); past this the DJ goes ahead on its own evidence.
SETTLE_MAX_S = 10.0
#: The longest a conversation waits for a boundary tick before it lines a
#: request up for the next boundary instead of trying it now.
NOW_LOCK_S = 5.0
#: How long a boundary tick waits for a conversation's attempt to finish.
BOUNDARY_LOCK_S = 3.0


def settle(queue_id: str | None, timeout: float = SETTLE_MAX_S) -> bool:
    """Wait, bounded, for a mix tick in flight on `queue_id`. True when
    none is in flight (or it finished in time). Never raises."""
    try:
        with _FLIGHT_LOCK:
            flags = list(_IN_FLIGHT.get(queue_id or "") or [])
        deadline = time.monotonic() + timeout
        for flag in flags:                # a boundary tick AND a conversation's attempt
            if not flag.wait(max(0.0, deadline - time.monotonic())):
                return False
        return True
    except Exception:  # noqa: BLE001 - the DJ is never stopped by the mix
        return True


def _mark(queue_id: str) -> Callable[[], None]:
    """Mark a tick in flight on `queue_id` (on the CALLER's thread, before
    any thread starts); returns the function that clears it."""
    flag = threading.Event()
    with _FLIGHT_LOCK:
        _IN_FLIGHT.setdefault(queue_id, []).append(flag)

    def _clear():
        flag.set()
        with _FLIGHT_LOCK:
            flags = _IN_FLIGHT.get(queue_id) or []
            if flag in flags:
                flags.remove(flag)
            if not flags:
                _IN_FLIGHT.pop(queue_id, None)
    return _clear


def store() -> MX.FileStore:
    import paths
    return MX.FileStore(paths.BASE_DIR)


def station_clock() -> datetime | None:
    """The station's own aware wall time (dj_context.station_now reads the
    service clock itself), or None when the HA snapshot has no clock."""
    import dj_context
    return dj_context.station_now()


def _target(player: str | None) -> dict[str, Any]:
    import output_target
    return output_target.resolve(player or None, require_playing=True)


def _session_id(queue_id: str) -> str | None:
    import playback
    s = playback.get_active_for_queue(queue_id) or {}
    return s.get("session_id")


def _catalog() -> MS.Catalog:
    return MS.load()


def _queue_state(queue_id: str) -> dict[str, Any]:
    import ma_queue
    return ma_queue.queue_state(queue_id) or {}


def _insert(queue_id: str, uris: list[str]) -> None:
    import ma_queue
    ma_queue.insert_next_many(queue_id, uris)


def _window(queue_id: str, current: str, **kw) -> dict[str, Any]:
    import ma_queue
    return ma_queue.read_window_items(queue_id, current, **kw)


def _deps(over: dict[str, Any] | None) -> dict[str, Any]:
    d = {"state_fn": _queue_state, "insert_fn": _insert, "window_fn": _window,
         "history_fn": _history, "catalog_fn": _catalog,
         "break_pending_fn": lambda q, c: _break_pending(q, c, None),
         "request_pending_fn": lambda q: _request_pending(q, _queue_state(q)),
         "sleep": time.sleep}
    d.update(over or {})
    return d


# --- reading -------------------------------------------------------------------------------

_KNOWN_OPS = {R.TRANSPORT, R.STATUS, R.CANCEL_ALL, R.CANCEL_REQUEST, R.SET, R.MORE, R.LESS,
              R.REMOVE, R.ADJUST, R.ONE_SHOT, R.EXTEND, R.YES, R.NO, R.NOT_MINE}


def _valid(a: R.Ask) -> bool:
    """An interpreter's Ask is used only when it is well formed: a known op,
    words where words go, a cadence and a level in range. Its subject is
    still only WORDS -- what they name is decided by the library."""
    if a.op not in _KNOWN_OPS or a.resolved is not None:
        return False
    for k in ("subject", "title", "artist", "text"):
        v = getattr(a, k)
        if v is not None and (not isinstance(v, str) or len(v) > 200):
            return False
    if a.every is not None and (isinstance(a.every, bool) or not isinstance(a.every, int)
                                or not 1 <= a.every <= MD.EVERY_MAX):
        return False
    if a.level is not None and a.level not in MP.LEVELS:
        return False
    if a.ttl_s is not None and (isinstance(a.ttl_s, bool) or not isinstance(a.ttl_s, int)
                                or not 0 < a.ttl_s <= MP.MAX_TTL.total_seconds()):
        return False
    if a.op in (R.SET, R.MORE, R.LESS, R.REMOVE) and not a.subject:
        return False
    if a.op == R.ONE_SHOT and not (a.subject or a.title):
        return False
    return True


def interpret(text: str, prog: MP.Program | None = None, *,
              interpreter: Callable[[str, dict[str, Any] | None], Any] | None = None
              ) -> list[R.Ask]:
    """The seam. An installed interpreter (a model, run by whoever owns
    model inference) may read the sentence first and return a list of Ask
    dicts; they are used only when every one is well formed (`_valid`),
    and they are then applied exactly like the reader's -- subjects
    resolved against the library, every rule checked. A model never names a
    track, a queue or an insert. A playback command is answered as one
    whoever would have read it (MXR)."""
    t = R._clean(text)
    if R._is_transport(t):
        return [R.Ask(R.TRANSPORT, text=t)]
    if interpreter is not None:
        try:
            got = interpreter(text, prog.to_dict() if prog else None)
            asks = [R.Ask.from_dict(a) if isinstance(a, dict) else a for a in (got or [])]
            if asks and all(isinstance(a, R.Ask) and _valid(a) for a in asks) \
                    and not any(a.op == R.TRANSPORT for a in asks):
                return [replace(a, text=a.text or t) for a in asks]
        except Exception:  # noqa: BLE001 - the model boundary
            pass
    return R.read(text)


# --- status --------------------------------------------------------------------------------

def _live(prog: MP.Program | None, now: datetime | None) -> MP.Program | None:
    if prog is None or now is None:
        return prog
    out, _ = MP.prune(prog, now, session_id=None, last_music_at=None)
    return out


def status(queue_id: str | None, now: datetime | None = None,
           store_obj: MX.FileStore | None = None) -> dict[str, Any] | None:
    """The compact active-mix indication for one queue, or None. READ ONLY:
    anything expired reads as gone (the next tick drops it). The first
    fields are the Christmas mix's own (label, until, theme, every, only,
    played), so a panel from before V2 shows a V2 program correctly."""
    if not queue_id:
        return None
    prog = _live((store_obj or store()).get(queue_id), now or station_clock())
    if prog is None or not prog.prefs:
        return None
    adds = prog.adds
    until = min((p.expires_at for p in prog.prefs), key=datetime.fromisoformat)
    first = adds[0] if adds else None
    theme = next((p for p in adds if p.subject.get("kind") == MS.THEME), None)
    return {"queue_id": queue_id, "label": MP.summary(prog),
            "theme": theme.subject.get("theme") if theme else None,
            "every": first.every if first is not None and first.mode == MP.EVERY else None,
            "only": any(p.only for p in adds),
            "expires_at": until, "until": MP.clock(until),
            "played": sum(len(p.inserted) for p in adds),
            "prefs": [_pref_view(p) for p in prog.prefs]}


def _pref_view(p: MP.Pref) -> dict[str, Any]:
    return {"id": p.id, "label": MP.describe(p), "subject": p.subject.get("label"),
            "kind": p.subject.get("kind"), "mode": p.mode, "every": p.every,
            "level": p.level, "until": MP.clock(p.expires_at), "expires_at": p.expires_at,
            "played": len(p.inserted)}


def program_view(queue_id: str | None, now: datetime | None = None,
                 store_obj: MX.FileStore | None = None) -> dict[str, Any] | None:
    """Everything the listener has asked for on this queue, for a panel to
    show: preferences, keep-outs and the requests lined up. READ ONLY."""
    if not queue_id:
        return None
    now = now or station_clock()
    prog = _live((store_obj or store()).get(queue_id), now)
    if prog is None or (not prog.prefs and not prog.requests):
        return None
    return {"queue_id": queue_id, "summary": MP.summary(prog),
            "line": MC.status_line(prog, now) if now else MP.summary(prog),
            "prefs": [_pref_view(p) for p in prog.prefs],
            "requests": [{"id": r.id, "title": r.title, "artist": r.artist,
                          "state": r.state, "waiting_for": r.why_waiting,
                          "until": MP.clock(r.expires_at)} for r in prog.requests],
            "asking": (prog.clarify or {}).get("question")}


# --- the door -------------------------------------------------------------------------------

def _plain_start(ask: R.Ask) -> bool:
    """With NOTHING playing, is this ask simply "play X" -- music for the
    panel to start -- rather than words about a mix? A bare "play X" (the
    same asks converse hands back as ordinary playback), or a "play / give
    me / put on some X" share with no cadence. "Mix in some X", "add a
    Christmas song every 3rd song" and every other mix word stay the
    reader's, and are refused honestly while nothing plays."""
    if MC._bare(ask):
        return True
    if ask.op != R.SET or ask.every or not ask.subject:
        return False
    # _SOME_RE is anchored on its own play verbs ("play / give me / put on
    # some X", or a bare "some X"); "mix in / throw in some X" never match it
    return bool(R._SOME_RE.match(R._clean(ask.text or "")))


def _idle_fallback(tgt: dict[str, Any], queue_id: str, mine: list,
                   dp: dict[str, Any]) -> bool:
    """Plain play words, and the queue resolved ONLY because it is the one
    allowed speaker Music Assistant lists -- not a station, not a choice --
    and that queue is not playing: nothing is playing, exactly as when no
    queue resolves, so the words are handed back the same way.

    Lab 2026-11-25 (X3, F3): with two DJ speakers and the Next station
    speaker gone from Music Assistant, the one left resolved by
    output_target's single-enabled-output rule while idle, and "play some
    Copper Lantern" became a mix on a silent queue ("I don't have any ... I
    can play right now") instead of the station question that says why the
    Next station speaker cannot take it. Words about a mix, a paused or
    unreadable queue and every other resolution are unchanged.

    Also the queue resolved because a listening session is still attached
    to it (output_target's ACTIVE_STATION), but only when Music Assistant
    shows it idle AND EMPTY -- stopped and cleared, nothing to resume (Lab
    5930afc F10: "play some rock" 8 s after Stop + Clear was answered "Can
    do. More rock on the way." on silence). The observer ends that session
    once the queue has stayed empty for half a minute
    (ma_observer.EMPTY_DEBOUNCE_S); this answers correctly at once, before
    it does. An attached queue that still holds
    music -- paused, stopped with Play to come, between songs -- is
    unchanged: words there stay about that queue's mix."""
    import output_target
    reason = tgt.get("reason")
    if reason not in (output_target.SINGLE_ENABLED_OUTPUT,
                      output_target.ACTIVE_STATION):
        return False
    if not mine or not all(_plain_start(a) for a in mine):
        return False
    try:
        st = dp["state_fn"](queue_id) or {}
    except Exception:  # noqa: BLE001 - unreadable is not "nothing playing"
        return False
    if st.get("state") != "idle":
        return False
    if reason == output_target.SINGLE_ENABLED_OUTPUT:
        return True
    items = st.get("items")
    return isinstance(items, int) and not isinstance(items, bool) and items == 0


def handle(text: str, *, player: str | None = None,
           now: datetime | None = None,
           interpreter: Callable | None = None,
           target_fn: Callable[[str | None], dict[str, Any]] = _target,
           session_fn: Callable[[str], str | None] = _session_id,
           tracks_fn: Callable[[], list[dict[str, Any]]] | None = None,
           store_obj: MX.FileStore | None = None,
           deps: dict[str, Any] | None = None) -> dict[str, Any]:
    """Read one sentence and act on the music program. Returns
    {handled, ok, reply, reason, mix, program} where `mix` is `status`
    after the change and `program` is `program_view`. Never raises.

    `tracks_fn` (tests, and callers with a plain track list) stands in for
    the library: those tracks, with no genres."""
    try:
        text = " ".join(str(text or "").split())[:300]
        if not text:
            return {"handled": False, "ok": False, "reason": "empty", "reply": ""}
        dp = _deps(deps)
        if tracks_fn is not None and "catalog_fn" not in (deps or {}):
            dp["catalog_fn"] = lambda: MS.catalog_from_tracks(tracks_fn() or [])
        tgt = target_fn(player)
        queue_id = tgt.get("queue_id") if tgt.get("ok") else None
        st = store_obj or store()
        existing = st.get(queue_id) if queue_id else None
        asks = interpret(text, existing, interpreter=interpreter)
        if asks[0].op == R.TRANSPORT and MC.answers_clarify(existing, text):
            asks = [R.Ask(R.NOT_MINE, text=text)]      # an answer to the DJ's question
        if asks[0].op == R.TRANSPORT:
            # a playback command: answered, never acted on, and the program
            # left exactly as it is (Owner, 11-17)
            reply = MC._refusal(MD.TRANSPORT)
            running = status(queue_id, now or station_clock(), st)
            if running:
                reply += (f" Your mix is still on: {running['label']}."
                          f" Say \"back to normal\" to end it.")
            return {"handled": True, "ok": False, "reason": MD.TRANSPORT,
                    "reply": reply}
        mine = [a for a in asks if a.op != R.NOT_MINE]
        if not mine and not (existing and existing.clarify):
            return {"handled": False, "ok": False, "reason": "not_a_mix_request",
                    "reply": ""}
        if not queue_id or _idle_fallback(tgt, queue_id, mine, dp):
            if all(_plain_start(a) for a in mine):
                # Nothing is playing, so "play <artist>" / "play some 90s
                # rock" cannot be about a mix: it is the listener asking for
                # music. Handed back, so the Request Line can offer to START
                # it (its own two-press station question) instead of
                # refusing (Radio Experience V1, 2026-11-25). Words that are
                # really about a mix are still answered here.
                return {"handled": False, "ok": False,
                        "reason": "not_a_mix_request", "reply": "",
                        "nothing_playing": True}
            return {"handled": True, "ok": False,
                    "reason": tgt.get("reason") or "no_target",
                    "reply": "Nothing is playing for me to mix into right now. "
                             "To start music, ask for an artist or a style, "
                             "like \"play some 90s rock\"."}
        now = now or station_clock()
        if now is None:
            return {"handled": True, "ok": False, "reason": "station_clock_unknown",
                    "reply": "I can't tell the time right now, so I can't set that."}
        session_id = session_fn(queue_id)
        try:
            qstate = dp["state_fn"](queue_id) or {}
        except Exception:  # noqa: BLE001 - unreadable is "not known to be dynamic"
            qstate = {}
        hist_cache: list[list[dict[str, Any]]] = []

        def history() -> list[dict[str, Any]]:
            if not hist_cache:
                try:
                    hist_cache.append([t for t in (dp["history_fn"](queue_id, "") or []) if t])
                except Exception:  # noqa: BLE001
                    hist_cache.append([])
            return hist_cache[0]

        said: list[MC.Said] = []

        def _talk(cur: MP.Program | None) -> MP.Program | None:
            base = cur or MP.Program(queue_id=queue_id, session_id=session_id)
            base, _gone = MP.prune(base, now, session_id=session_id, last_music_at=None)
            ctx = MC.Ctx(prog=base, now=now, queue=qstate, session_id=session_id,
                         catalog=dp["catalog_fn"], history=history, text=text)
            new, out = MC.converse(asks, ctx)
            said.extend(out)
            if not any(s.handled for s in out):
                return cur                      # not ours: nothing stored
            return new
        st.update(queue_id, _talk)
        if not any(s.handled for s in said):
            return {"handled": False, "ok": False, "reason": "not_a_mix_request",
                    "reply": ""}
        lines: list[MC.Said] = []
        for s in said:
            if not s.handled:
                continue
            if s.attempt:
                s = _request_now(queue_id, s.attempt, now, session_id, st, dp, text)
            lines.append(s)
        prog = st.get(queue_id)
        reply = " ".join(s.reply for s in lines if s.reply).strip()
        ok = all(s.ok for s in lines)
        reason = next((s.reason for s in lines if not s.ok and s.reason), None) or next(
            (s.reason for s in lines if s.reason), None)
        logger.info("mix program on %s: %s -> %s", queue_id,
                    [a.op for a in asks], MP.summary(prog) if prog else "none")
        return {"handled": True, "ok": ok, "reason": reason, "reply": reply,
                "mix": status(queue_id, now, st),
                "program": program_view(queue_id, now, st)}
    except Exception:  # noqa: BLE001 - a mix request never breaks the station
        logger.warning("mix request failed", exc_info=True)
        return {"handled": True, "ok": False, "reason": "error",
                "reply": "Something went wrong setting that up; nothing changed."}


def _request_now(queue_id: str, rid: str, now: datetime, session_id: str | None,
                 st: MX.FileStore, dp: dict[str, Any], text: str) -> MC.Said:
    """The new request's one immediate attempt: through the SAME executor
    and guards as a boundary, single flight with it, and marked in flight
    so the DJ reads the queue after it. A slot someone else owns (the
    news, a break, the buffer, another request) lines it up instead."""
    out: dict[str, Any]
    asked = (st.get(queue_id) or MP.Program(queue_id=queue_id)).request(rid)
    if _PASS_LOCK.acquire(timeout=NOW_LOCK_S):
        clear = _mark(queue_id)
        try:
            out = MX.tick(queue_id, now, store=st, state_fn=dp["state_fn"],
                          insert_fn=dp["insert_fn"], catalog_fn=dp["catalog_fn"],
                          history_fn=dp["history_fn"],
                          session_fn=lambda _q: (session_id, None),
                          break_pending_fn=dp["break_pending_fn"],
                          request_pending_fn=dp["request_pending_fn"],
                          window_fn=dp["window_fn"], sleep=dp["sleep"], only_request=rid)
        finally:
            _PASS_LOCK.release()
            clear()
    else:
        out = {"action": "none", "reason": "queue_changed", "detail": "busy"}
    prog = st.get(queue_id) or MP.Program(queue_id=queue_id)
    r = prog.request(rid) or asked
    if r is None:
        r = MP.Request(id=rid, kind=MP.REQ_SONG, uri=str(out.get("uri") or ""),
                       title=str(out.get("title") or "that song"),
                       artist=str(out.get("artist") or ""), created_at=MP._iso(now),
                       expires_at=MP._iso(now), session_id=session_id)
    elif out.get("title"):
        r = replace(r, title=out.get("title") or r.title, artist=out.get("artist") or r.artist)
    if out.get("action") != "inserted" and out.get("reason") != "insert_unconfirmed" \
            and r.state != MP.WAITING:
        # a boundary got to it first: say where it really is
        try:
            nxt = MX.as_track((dp["state_fn"](queue_id) or {}).get("next_item")) or {}
        except Exception:  # noqa: BLE001
            nxt = {}
        out = ({"action": "inserted", "reason": None} if nxt.get("uri") == r.uri
               else {"action": "none", "reason": "insert_unconfirmed"})
    said = MC.say_request(r, out, prog, text)
    reason = out.get("reason")
    if reason in ("player_paused", "nothing_playing", "dynamic_queue", "library_unavailable"):
        st.update(queue_id, lambda c: c.drop_request(rid) if c else None)
        if reason == "library_unavailable":
            said = MC.Said("I can't read your music library right now, so nothing changed.",
                           False, reason)
    elif out.get("action") != "inserted" and reason != "insert_unconfirmed":
        st.update(queue_id, lambda c: c.put_request(replace(
            c.request(rid), why_waiting=out.get("detail") or reason))
            if c and c.request(rid) else c)
    return said


def _refusal(code: str, pool: int | None = None) -> str:
    return MC._refusal(code, pool)


# --- the boundary pass ----------------------------------------------------------

def _break_pending(queue_id: str, _current_qid: str | None, db_path=None) -> bool:
    """A DJ break rendering, ready or queued on this queue: a new next song
    would make it stale."""
    import dj_engine
    c = dj_engine._connect(db_path)
    try:
        row = c.execute("SELECT 1 FROM dj_breaks WHERE queue_id = ? AND state "
                        "IN ('rendering', 'ready', 'queued') LIMIT 1",
                        (queue_id,)).fetchone()
        return row is not None
    finally:
        c.close()


def _request_pending(queue_id: str, state: dict[str, Any]) -> bool:
    import pandora_runtime
    return pandora_runtime._pending_still_waiting(queue_id, state, None,
                                                   time.time()) is not None


def _history(queue_id: str, _since: str) -> list[dict[str, Any]]:
    """MA's own record of the music this queue played, oldest first,
    ending with the current song. Best effort: unreadable is empty."""
    import ma_queue
    import station_live
    try:
        st = ma_queue.queue_state(queue_id) or {}
        behind, now = station_live._history(queue_id, st)
    except Exception:  # noqa: BLE001
        return []
    items = list(reversed(behind)) + ([now] if now else [])
    return [t for t in (MX.as_track(i) for i in items) if t]


def boundary_pass(session: dict[str, Any] | None, queue_id: str,
                  db_path=None, *, synchronous: bool = False) -> None:
    """One mix tick at a real music boundary (dj_engine.on_music_track_start,
    after News and announcements, before the DJ plans). Single flight and
    off the ingestion thread; nothing to do without a program. Never
    raises.

    BEFORE THE DJ, FOR REAL: the tick is marked in flight here, on the
    caller's thread, before any thread starts -- so the DJ's boundary pass
    (started after this returns) and any position tick (same ingestion
    thread) find it in `settle` and read the queue only once the insert,
    if any, is there."""
    try:
        if not queue_id or store().get(queue_id) is None:
            return
    except Exception:  # noqa: BLE001
        return
    _finish = _mark(queue_id)

    def _run():
        # A conversation's immediate attempt may hold the lock for a moment;
        # wait for it (bounded) rather than skip this boundary's slot.
        if not _PASS_LOCK.acquire(timeout=BOUNDARY_LOCK_S):
            _finish()
            return
        try:
            now = station_clock()
            if now is None:
                return
            sid = (session or {}).get("session_id")
            dp = _deps({"break_pending_fn": lambda q, c: _break_pending(q, c, db_path)})
            out = MX.tick(
                queue_id, now, store=store(),
                state_fn=dp["state_fn"], insert_fn=dp["insert_fn"],
                catalog_fn=dp["catalog_fn"], history_fn=dp["history_fn"],
                session_fn=lambda _q: (sid, now),
                break_pending_fn=dp["break_pending_fn"],
                request_pending_fn=dp["request_pending_fn"],
                window_fn=dp["window_fn"], sleep=dp["sleep"])
            if out.get("action") != "none" or out.get("reason") not in (
                    "not_due", "no_directive"):
                logger.info("mix tick on %s: %s %s", queue_id,
                            out.get("action"), out.get("reason") or
                            out.get("title") or "")
        except Exception:  # noqa: BLE001
            logger.warning("mix boundary pass failed (music unaffected)",
                           exc_info=True)
        finally:
            _PASS_LOCK.release()
            _finish()

    if synchronous:
        _run()
        return
    try:
        threading.Thread(target=_run, daemon=True).start()
    except Exception:  # noqa: BLE001 - never leave the DJ waiting on nothing
        _finish()
        logger.warning("mix boundary pass could not start (music unaffected)",
                       exc_info=True)
