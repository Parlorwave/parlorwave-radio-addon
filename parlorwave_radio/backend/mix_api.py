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
import re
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


def _station_zone(now: datetime | None) -> Any:
    """The station's named zone for "the rest of the day" (its midnight), or
    None (then `now`'s own offset). A clock that already carries a named zone
    (tests, the policy doors) is its own answer."""
    if now is not None and getattr(now.tzinfo, "key", None):
        return now.tzinfo
    try:
        import dj_context
        return dj_context.station_zone()
    except Exception:  # noqa: BLE001 - the offset is the fallback
        return None


def policy_clock(now: datetime | None = None) -> datetime | None:
    """The station clock for the calendar's policy doors: the same instant
    as station_clock(), carried in the station's NAMED zone. station_clock()
    is a fixed offset by design (dj_context._civil); a standing policy is
    stored with its zone's name (it must follow daylight saving), so the
    doors that create, cancel and rest policies need the name. None when
    the clock or the zone is unknown."""
    import dj_context
    now = now or station_clock()
    zone = dj_context.station_zone()
    if now is None or now.tzinfo is None:
        return None
    if getattr(now.tzinfo, "key", None):
        return now
    return now.astimezone(zone) if zone is not None else None


def _target(player: str | None) -> dict[str, Any]:
    import output_target
    return output_target.resolve(player or None, require_playing=True)


def _listener(text: str, player: str | None, tgt: dict[str, Any],
              dp: dict[str, Any]) -> dict[str, Any] | None:
    """listener_actions' answer, or None when the words are not its."""
    import listener_actions as LA
    ask = LA.read(text) or LA.read_bare(text)
    if ask is None:
        return None
    qid = tgt.get("queue_id") if tgt.get("ok") else None
    if qid is None and ask["op"] in ("station", "service_play", "playlist", "named", "maybe_station"):
        # a station may start from silence, on the selected speaker
        try:
            import output_target
            t2 = output_target.resolve(player or None, require_playing=False)
            qid = t2.get("queue_id") if t2.get("ok") else None
        except Exception:  # noqa: BLE001
            qid = None
    return LA.handle(text, qid, state_fn=dp["state_fn"])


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


def _remove(queue_id: str, queue_item_id: str) -> None:
    import ma_queue
    ma_queue.delete_queue_item(queue_id, queue_item_id)


def _deps(over: dict[str, Any] | None) -> dict[str, Any]:
    d = {"state_fn": _queue_state, "insert_fn": _insert, "window_fn": _window,
         "remove_fn": _remove,
         "history_fn": _history, "catalog_fn": _catalog, "heard_fn": _heard,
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
    if ask.op == R.ONE_SHOT and ask.kind == R.SONG and not ask.explicit_next \
            and not ask.resolved:
        return True                    # "put on Jeremy by Pearl Jam": as before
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


_BACK_TO_NORMAL = re.compile(r"\b(?:back|return)\s+to\s+normal\b", re.I)


def _agenda(now: datetime | None, cal, st) -> dict[str, Any] | None:
    import programming_agenda
    return programming_agenda.gather(now, calendar_store=cal, mix_store=st)


def _rest_standing(cal, now: datetime | None, caller_is_admin: bool, caller_source: str) -> str:
    """The sentence to add when "back to normal" rested standing
    programming, else ""."""
    try:
        import programming_actions
        import programming_calendar as PC
        if not PC.enabled() or now is None:
            return ""
        got = programming_actions.back_to_normal(cal, now=now, caller_is_admin=caller_is_admin,
                                                 caller_source=caller_source)
        return got["message"] if got.get("stored") else ""
    except Exception:  # noqa: BLE001
        logger.warning("back to normal: standing programming not rested", exc_info=True)
        return ""


def handle(text: str, *, player: str | None = None,
           now: datetime | None = None,
           interpreter: Callable | None = None,
           target_fn: Callable[[str | None], dict[str, Any]] = _target,
           session_fn: Callable[[str], str | None] = _session_id,
           tracks_fn: Callable[[], list[dict[str, Any]]] | None = None,
           store_obj: MX.FileStore | None = None,
           deps: dict[str, Any] | None = None,
           calendar_store=None, caller_is_admin: bool = False,
           caller_source: str = "request_line") -> dict[str, Any]:
    """Read one sentence and act on the music program (_handle), then the
    last look for "<name> on <service>" when no song had that name either."""
    out = _handle(text, player=player, now=now, interpreter=interpreter,
                  target_fn=target_fn, session_fn=session_fn, tracks_fn=tracks_fn,
                  store_obj=store_obj, deps=deps, calendar_store=calendar_store,
                  caller_is_admin=caller_is_admin, caller_source=caller_source)
    return _named_last_look(text, out, player, target_fn, deps)


def _named_last_look(text: str, out: dict[str, Any], player: str | None, target_fn,
                     deps: dict[str, Any] | None) -> dict[str, Any]:
    """"Play Night Drive on Pandora" is a song when the service has one by that
    name (the mix door); when it has none, the name may be a station saved
    in the service's app a moment ago: listener_actions re-reads the
    stations and answers. Never raises."""
    try:
        if out.get("nothing_playing") or (out.get("handled") and out.get("reason") not in (
                "song_not_found",)):
            return out
        import listener_actions as LA
        ask = LA.read(text)
        if not ask or ask.get("op") != "named" or not ask.get("service"):
            return out
        tgt = target_fn(player)
        qid = tgt.get("queue_id") if tgt.get("ok") else None
        if qid is None:
            import output_target
            t2 = output_target.resolve(player or None, require_playing=False)
            qid = t2.get("queue_id") if t2.get("ok") else None
        names = ("stations_fn", "refresh_fn", "start_fn", "station_live_fn", "stop_fn")
        res = LA.named_last_look(qid, ask["name"], ask["service"],
                                 **{k: v for k, v in (deps or {}).items() if k in names})
        return {"handled": True, **res}
    except Exception:  # noqa: BLE001
        logger.warning("named last look failed", exc_info=True)
        return out


def _handle(text: str, *, player: str | None = None,
            now: datetime | None = None,
            interpreter: Callable | None = None,
            target_fn: Callable[[str | None], dict[str, Any]] = _target,
            session_fn: Callable[[str], str | None] = _session_id,
            tracks_fn: Callable[[], list[dict[str, Any]]] | None = None,
            store_obj: MX.FileStore | None = None,
            deps: dict[str, Any] | None = None,
            calendar_store=None, caller_is_admin: bool = False,
            caller_source: str = "request_line") -> dict[str, Any]:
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
        # Programming Calendar (Alpha 6): schedule-shaped sentences are read
        # here first, and calendar or clock words never reach the temporary
        # mix reader (PC-ISS-01: never a silent 4-hour mix). Always on; the
        # scheduling itself only with programming_calendar.enabled().
        import programming_intent
        cal = programming_intent.handle(
            text, local_now=now or station_clock(), catalog_fn=dp["catalog_fn"],
            store=calendar_store or calendar(), created_by=caller_source,
            created_by_admin=caller_is_admin,
            withdraw_fn=lambda led: calendar_withdraw(led, store_obj=store_obj or store()),
            mix_focus_fn=lambda: _mix_focus_at(player, target_fn, store_obj or store(),
                                               now or station_clock()),
            station_fn=lambda: station_for_one_shot(player, target_fn),
            agenda_fn=lambda: _agenda(now or station_clock(), calendar_store or calendar(),
                                      store_obj or store()),
            policy_station_fn=station_for_policy, player=player,
            policy_now=policy_clock(now or station_clock()),
            only_station_fn=(dp.get("only_station_fn") or only_station) if not player else None)
        if cal is not None:
            return cal
        tgt = target_fn(player)
        queue_id = tgt.get("queue_id") if tgt.get("ok") else None
        # The listener's song and station actions (like/dislike this song,
        # "play my Harbour Lights station", "play this album then back to my
        # station"): provider-independent, answered before the mix reader.
        heard_la = (dp.get("listener_fn") or _listener)(text, player, tgt, dp)
        deferred = None
        if heard_la is not None:
            if not heard_la.pop("defer", False):
                return heard_la
            deferred = heard_la      # "back to my normal radio" with nothing to undo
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
            return deferred or {"handled": False, "ok": False, "reason": "not_a_mix_request",
                                "reply": ""}
        if not queue_id or _idle_fallback(tgt, queue_id, mine, dp):
            if deferred is not None:
                return deferred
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

        heard = MX.once_heard(dp.get("heard_fn"))

        def _talk(cur: MP.Program | None) -> MP.Program | None:
            base = cur or MP.Program(queue_id=queue_id, session_id=session_id)
            base, _gone = MP.prune(base, now, session_id=session_id, last_music_at=None)
            ctx = MC.Ctx(prog=base, now=now, queue=qstate, session_id=session_id,
                         catalog=dp["catalog_fn"], history=history, text=text,
                         heard=heard, zone=_station_zone(now),
                         voice=caller_source.startswith("assist"),
                         upcoming=lambda: _upcoming(queue_id, qstate, dp)[:COMING_UP_WITHIN])
            new, out = MC.converse(asks, ctx)
            said.extend(out)
            if not any(s.handled for s in out):
                return cur                      # not ours: nothing stored
            return new
        st.update(queue_id, _talk)
        if not any(s.handled for s in said):
            return deferred or {"handled": False, "ok": False, "reason": "not_a_mix_request",
                                "reply": ""}
        lines: list[MC.Said] = []
        for s in said:
            if not s.handled:
                continue
            if s.attempt:
                s = _request_now(queue_id, s.attempt, now, session_id, st, dp, text)
            elif s.remove:
                s = _remove_request(queue_id, s.remove, now, st, dp, text)
            lines.append(s)
        prog = st.get(queue_id)
        reply = " ".join(s.reply for s in lines if s.reply).strip()
        ok = all(s.ok for s in lines)
        reason = next((s.reason for s in lines if not s.ok and s.reason), None) or next(
            (s.reason for s in lines if s.reason), None)
        if any(a.op == R.CANCEL_ALL for a in mine) or (
                any(a.op in (R.ADJUST, R.NO) for a in mine)
                and reason in ("nothing_to_cancel", "no_request")):
            # the listener's own mix and requests are gone (or there were
            # none); the calendar's scheduled songs are not theirs to clear,
            # and still stand -- named, with the words that cancel them
            note = programming_intent.still_set_note(calendar_store or calendar(), now)
            if note:
                reply = f"{reply} {note}".strip()
        if any(a.op == R.CANCEL_ALL for a in mine) and _BACK_TO_NORMAL.search(text):
            # a listener's "back to normal" also rests the standing
            # programming until tonight's end (Owner 12-01, Q1: immediate,
            # within the listener's scope; a keep-out on every station
            # stays). The calendar's own function; a failure costs nothing.
            rested = _rest_standing(calendar_store or calendar(), policy_clock(now), caller_is_admin,
                                    caller_source)
            if rested:
                reply = f"{reply} {rested}".strip()
        logger.info("mix program on %s: %s -> %s", queue_id,
                    [a.op for a in asks], MP.summary(prog) if prog else "none")
        out = {"handled": True, "ok": ok, "reason": reason, "reply": reply,
               "mix": status(queue_id, now, st),
               "program": program_view(queue_id, now, st)}
        answers = _answers(prog) if any(s.reason == "clarify" for s in lines) else []
        if answers:
            out["answers"] = answers
        return out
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
                          window_fn=dp["window_fn"], sleep=dp["sleep"], only_request=rid,
                          heard_fn=dp.get("heard_fn"))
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


#: how far past the song playing a request finds its own queue entry
UPCOMING_AHEAD = 8
#: how close a song must be to be "already coming up" (further on, a song
#: asked for is lined up as asked)
COMING_UP_WITHIN = 4


def _upcoming(queue_id: str, qstate: dict[str, Any], dp: dict[str, Any]) -> list[dict[str, Any]]:
    """The few queue items after the one playing, in order. [] when the
    queue cannot be placed (a request then goes ahead as before)."""
    cur = (qstate.get("current_item") or {}).get("queue_item_id")
    if not (queue_id and cur):
        return []
    try:
        w = dp["window_fn"](queue_id, cur, current_index=qstate.get("current_index"),
                            back=0, ahead=UPCOMING_AHEAD) or {}
        items = list(w.get("items") or [])
        at = int(w.get("current_position", 0)) - int(w.get("base_position", 0))
    except Exception:  # noqa: BLE001
        return []
    return items[at + 1:at + 1 + UPCOMING_AHEAD] if 0 <= at < len(items) else []


def _ahead_of(queue_id: str, qstate: dict[str, Any], queue_item_id: str,
              dp: dict[str, Any]) -> int | None:
    """How many places after the song playing this exact queue entry is
    (1 = next), or None when it is not ahead of playback."""
    for n, item in enumerate(_upcoming(queue_id, qstate, dp), start=1):
        if isinstance(item, dict) and item.get("queue_item_id") == queue_item_id:
            return n
    return None


def _remove_request(queue_id: str, rid: str, now: datetime, st: MX.FileStore,
                    dp: dict[str, Any], text: str) -> MC.Said:
    """A listener takes back a request whose song is already in the queue:
    the ONE entry the request itself put there (its queue_item_id, recorded
    at insertion: proven ours) comes back out while Music Assistant has not
    loaded it to play. Never the song playing, never by position, never a
    second try; the queue is read again to prove it went. A prepared break
    that introduced it is withdrawn by dj_engine.pre_air_revalidate (the
    request is gone and the song after it changed)."""
    prog = st.get(queue_id)
    r = prog.request(rid) if prog else None
    if r is None or not r.queue_item_id:
        return MC.Said("I don't have that one lined up.", False, "no_request")
    song = MC._q(r.title)
    stays = MC.Said(f"{song} is about to play, so it'll stay.", False, "already_loaded")
    try:
        qstate = dp["state_fn"](queue_id) or {}
        if (qstate.get("current_item") or {}).get("queue_item_id") == r.queue_item_id:
            return MC.Said(f"{song} is playing now.", False, "playing_now")
        ahead = _ahead_of(queue_id, qstate, r.queue_item_id, dp)
        if ahead is None:
            return MC.Said(f"I can't find {song} coming up, so nothing changed.", False,
                           "not_upcoming")
        ci, ib = qstate.get("current_index"), qstate.get("index_in_buffer")
        if isinstance(ci, int) and isinstance(ib, int) and ahead <= ib - ci:
            return stays
        dp["remove_fn"](queue_id, r.queue_item_id)
        if _ahead_of(queue_id, dp["state_fn"](queue_id) or {}, r.queue_item_id, dp) is not None:
            return stays                      # Music Assistant kept it: already loaded
    except Exception:  # noqa: BLE001 - unknown: it may still play, and we say so
        logger.warning("taking a request back out failed", exc_info=True)
        return MC.Said(f"I couldn't take {song} back out, so it'll still play.", False,
                       "remove_failed")
    st.update(queue_id, lambda c: c.drop_request(rid).with_focus(None, now)
              if c and c.request(rid) else c)
    logger.info("request %s taken back out of %s (%s)", rid, queue_id, r.queue_item_id)
    return MC.Said(MC._v(text, f"Okay, {song} is off.", f"Done, I took {song} back out."), True)


def _answers(prog: MP.Program | None) -> list[str]:
    """The words that answer the question just asked (its options' names),
    for a voice that listens for them (the integration's follow-up)."""
    c = (prog.clarify if prog else None) or {}
    if c.get("kind") != "options":
        return []
    out: list[str] = []
    for o in c.get("options") or []:
        for w in [o.get("label")] + list(o.get("aliases") or []):
            w = str(w or "").strip()
            if w and w.lower() not in (x.lower() for x in out):
                out.append(w)
    return out[:8]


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


#: Lab L1 (11-28): an unreadable play history used to switch rotation off in
#: silence. It now says so -- once per kind of failure per hour, never per
#: pick -- and still returns no history, so a pick is never lost to it.
HEARD_WARN_EVERY_S = 3600.0
_heard_warned: dict[str, float] = {}


def _heard_unreadable(kind: str, exc: BaseException) -> None:
    import time
    now = time.monotonic()
    last = _heard_warned.get(kind)
    if last is not None and now - last < HEARD_WARN_EVERY_S:
        return
    _heard_warned[kind] = now
    logger.warning("music rotation: the play history could not be read (%s: %s); "
                   "picks are not ordered by what was heard until it can be",
                   kind, type(exc).__name__)


def _heard(db_path=None) -> dict[str, str]:
    """The household's actual plays for the rotation: {uri: when it last
    STARTED on a speaker}, over every session on every queue that the
    sessions DB still holds (its own retention, playback.SESSION_TTL_DAYS).
    Started is what makes a play: a song queued or merely picked has no
    start (started_at NULL) and is not here; one playing right now in
    another room is. A song Music Assistant played on its own is here when
    it was recorded (the MA observer feeds the same table); nothing is
    guessed. Keyed by the player's own media identity (media_key and
    media_uri: an MA library uri, as the catalog has it); ParlorWave
    programming audio is never a song. Opened read-only; no DB, no table or
    an error is no history."""
    import sqlite3
    import media_ref
    import playback
    from pathlib import Path
    path = Path(db_path) if db_path is not None else Path(playback.SESSIONS_DB)
    if not path.exists():
        return {}                     # nothing played yet: normal, not a fault
    try:
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    except Exception as exc:  # noqa: BLE001
        _heard_unreadable("open", exc)
        return {}
    try:
        c.execute(f"PRAGMA busy_timeout={playback.BUSY_TIMEOUT_MS}")
        rows = c.execute(
            "SELECT media_key, media_uri, MAX(started_at) FROM session_tracks "
            "WHERE started_at IS NOT NULL AND (media_key != '' OR media_uri != '') "
            "GROUP BY media_key, media_uri").fetchall()
    except Exception as exc:  # noqa: BLE001 - sqlite3.Error and an old schema alike
        _heard_unreadable("query", exc)
        return {}
    finally:
        c.close()
    out: dict[str, str] = {}
    for key, uri, at in rows:
        for u in {str(key or ""), str(uri or "")}:
            if not u or not at or media_ref.programming_ref(u)[0]:
                continue
            if str(at) > out.get(u, ""):
                out[u] = str(at)
    return out


def calendar():
    import paths
    import programming_calendar as PC
    return PC.Store(paths.BASE_DIR)


def calendar_project(queue_id: str, session_id: str | None, now: datetime, *,
                     store_obj: MX.FileStore, cal, dp: dict[str, Any]) -> list[str]:
    """Due scheduled one-shots become waiting requests on this queue's
    program (origin_kind scheduled_request), so the ONE executor places them
    at a safe boundary. A category one-shot picks its song now, the rotation's
    way. Returns the entry ids projected. Never raises.

    Each carries Request-Aware Hosting's due acknowledgment, as every request
    the conversation accepts does (mix_conversation): with origin_kind
    scheduled_request it is said with the schedule wording ("As scheduled,
    ..."), never as someone asking. The acknowledgment's clock starts here,
    at projection, minutes before the song is placed."""
    import programming_calendar as PC
    import request_hosting
    try:
        if not PC.enabled():
            return []
        doc = cal.read()
        # a one-shot bound to the station the listener named plays there only
        due = [e for e in PC.due(doc, now) if e.get("queue_id") in (None, queue_id)]
        if not due:
            return []
        loose = [e["id"] for e in due if not e.get("queue_id")]
        if loose and "station_fn" in dp:
            how, stations = dp["station_fn"]() or ("any", None)
            if how == "ambiguous":
                # Owner Q6b, refused at the boundary too: more than one station
                # is playing, so whose one-shot this is cannot be told
                gone = cal.update(lambda d: PC.refuse_ambiguous(d, loose, now, stations or []))
                if gone:
                    logger.info("programming calendar: one-shot(s) %s refused, more than one "
                                "station playing (%s)", gone, stations)
                due = [e for e in due if e["id"] not in loose]
                if not due:
                    return []
        cat = None
        projected: list[tuple[dict[str, Any], MP.Request]] = []
        for e in due:
            subj = e["subject"]
            _lo, hi = PC.window(e)
            if subj.get("kind") == "song":
                r = MP.Request(id=PC.request_id(e["id"]), kind=MP.REQ_SONG, uri=subj["uri"],
                               title=subj.get("title") or "", artist=subj.get("artist") or "",
                               created_at=MP._iso(now), expires_at=MP._iso(hi),
                               session_id=session_id, origin_kind=MP.SCHEDULED_REQUEST,
                               origin_text=e.get("source_text") or "",
                               ack=request_hosting.ack_due())
            else:
                cat = cat or dp["catalog_fn"]()
                hist = [t for t in (dp["history_fn"](queue_id, "") or []) if t]
                pool = MS.pool(subj, cat)
                song = MP.pick_any(pool, recent_uris=[t.get("uri") for t in hist[-60:]],
                                   salt=e["id"], exclude=MX._disliked(pool),
                                   **({"last_heard": dp["heard_fn"]()}
                                      if "heard_fn" in dp else {}))
                if not song:
                    continue
                r = MP.Request(id=PC.request_id(e["id"]),
                               kind=MP.REQ_ARTIST if subj.get("kind") == "artist" else MP.REQ_CATEGORY,
                               uri=song["uri"], title=song.get("title") or "",
                               artist=song.get("artist") or "", created_at=MP._iso(now),
                               expires_at=MP._iso(hi), session_id=session_id, subject=dict(subj),
                               origin_kind=MP.SCHEDULED_REQUEST,
                               origin_text=e.get("source_text") or "",
                               ack=request_hosting.ack_due())
            projected.append((e, r))
        if not projected:
            return []

        def _add(cur):
            prog = cur or MP.Program(queue_id=queue_id, session_id=session_id)
            for _e, r in projected:
                if prog.request(r.id) is None:
                    prog = prog.put_request(r)
            return prog
        store_obj.update(queue_id, _add)

        kept: list[str] = []

        def _mark(doc):
            # only an entry still active and pending: one cancelled while
            # this pass read the calendar is never marked placing, and its
            # request is taken back below, before the tick can place it
            for e, r in projected:
                cur = doc["entries"].get(e["id"]) or {}
                led = doc["ledger"].get(f"{e['id']}@once") or {}
                if cur.get("status") != "active" or led.get("state", PC.PENDING) != PC.PENDING:
                    continue
                doc["ledger"][f"{e['id']}@once"] = {"state": PC.PLACING, "request_id": r.id,
                                                    "queue_id": queue_id, "uri": r.uri}
                kept.append(e["id"])
        cal.update(_mark)
        for e, r in projected:
            if e["id"] not in kept:
                calendar_withdraw({"queue_id": queue_id, "request_id": r.id},
                                  store_obj=store_obj)
        return kept
    except Exception:  # noqa: BLE001 - the calendar never costs the music
        logger.warning("programming calendar projection failed", exc_info=True)
        return []


def station_for_one_shot(player: str | None, target_fn=_target) -> tuple[str, Any]:
    """Which station a scheduled one-shot is for (Owner Q6b, PC-ACC-35):
    ("bound", queue_id) when the caller named the player; ("ambiguous",
    [queue ids]) when more than one station is playing and none was named --
    refused, never guessed; ("any", None) otherwise (the ONE station playing
    at its time). Read only; unreadable is "any"."""
    try:
        import output_target
        tgt = target_fn(player) or {}
        if tgt.get("ok") and tgt.get("reason") == output_target.EXPLICIT and tgt.get("queue_id"):
            return "bound", tgt["queue_id"]
        cands = [c for c in (tgt.get("candidates") or []) if c]
        if not tgt.get("ok") and tgt.get("reason") == output_target.TARGET_REQUIRED \
                and len(cands) > 1:
            return "ambiguous", sorted(cands)
    except Exception:  # noqa: BLE001
        logger.debug("one-shot station lookup failed", exc_info=True)
    return "any", None


def only_station(*, outputs_fn=None, players_fn=None) -> tuple[str, str] | None:
    """(queue_id, name) of the ONE speaker ParlorWave may DJ on, when the
    allow-list has exactly one that Music Assistant knows; else None (none,
    several, or anything unreadable). A standing entry made with no speaker
    named is bound to it instead of asking "which speaker?" (12-08); the
    read-back names it and the proposal still waits for a yes. Read only."""
    try:
        import ma_queue
        import output_target as OT
        outs = (outputs_fn or OT._load_outputs)() or {}
        try:
            import ma_observer
            outs = ma_observer._listed_outputs(outs) or {}
        except Exception:  # noqa: BLE001 - the mapping fails open, as resolve's
            pass
        enabled = [o for o in (outs.get("enabled") or []) if o]
        if len(enabled) != 1:
            return None
        players = (players_fn or ma_queue.list_players)() or []
        names = {p.get("player_id"): p.get("name") or p.get("display_name")
                 for p in players if isinstance(p, dict) and p.get("player_id")}
        if enabled[0] not in names:
            return None                    # a stale id is never the answer
        return enabled[0], str(names[enabled[0]] or enabled[0])
    except Exception:  # noqa: BLE001 - unknown: the question is asked
        return None


def station_for_policy(player: str | None = None, *, inventory_fn=None,
                       resolve_fn=None) -> tuple[str, Any]:
    """The STRICT station reading for standing policies (Owner Q3, Dev's
    ruling 11-30, E6 review M-1/m-3). Unlike station_for_one_shot it never
    turns a failure into "any":
      ("bound", queue_id)   a named player Music Assistant knows;
      ("none", None)        a named player Music Assistant does not know;
      ("ambiguous", [ids])  none named, more than one station playing;
      ("single", queue_id)  none named, exactly one station is the one
                            (an active station, the one active output, the
                            one enabled output) -- and WHICH one;
      ("idle", None)        none named, no station to name;
      ("unknown", None)     Music Assistant's player list cannot be read, or
                            anything raised: refused, never guessed.
    Read only."""
    try:
        import output_target as OT
        known = (inventory_fn or OT._inventory)(None)
        if known is None:
            return "unknown", None
        tgt = (resolve_fn or OT.resolve)(player or None) or {}
        if player:
            if tgt.get("ok") and tgt.get("reason") == OT.EXPLICIT and tgt.get("queue_id") in known:
                return "bound", tgt["queue_id"]
            return "none", None
        if tgt.get("ok") and tgt.get("queue_id") and tgt.get("reason") in (
                OT.ACTIVE_STATION, OT.SINGLE_ACTIVE_OUTPUT, OT.SINGLE_ENABLED_OUTPUT):
            return "single", tgt["queue_id"]
        cands = [c for c in (tgt.get("candidates") or []) if c]
        if not tgt.get("ok") and tgt.get("reason") == OT.TARGET_REQUIRED and len(cands) > 1:
            return "ambiguous", sorted(cands)
        return "idle", None
    except Exception:  # noqa: BLE001 - refused by the caller, never "any"
        logger.warning("policy station lookup failed (refused, never guessed)", exc_info=True)
        return "unknown", None


def _mix_focus_at(player: str | None, target_fn, st: MX.FileStore,
                  now: datetime | None) -> datetime | None:
    """When the mix conversation's own focus on the target queue was set (the
    preference or request just asked for, mix_program.FOCUS_TTL), or None.
    Read only; "cancel that" weighs it against the calendar's focus."""
    try:
        tgt = target_fn(player)
        qid = tgt.get("queue_id") if tgt.get("ok") else None
        prog = st.get(qid) if qid else None
        f = (prog.focus or {}) if prog else {}
        at = MP._at(f.get("at"))
        if at is None or (prog.pref(f.get("ref")) is None and prog.request(f.get("ref")) is None):
            return None
        if now is not None and now - at > MP.FOCUS_TTL:
            return None
        return at
    except Exception:  # noqa: BLE001
        return None


def calendar_miss_reason(queue_id: str, lo: datetime, hi: datetime,
                         db_path=None) -> str | None:
    """Why a one-shot no boundary picked up missed [lo, hi] on this station,
    from the sessions DB -- the station's own record of what played, kept by
    the MA observer: "station_off" (no ParlorWave listening session there in
    the window), "player_paused" (paused through or into it), "not_placed" (a
    song did start inside it), "no_boundary" (playing, one song right
    through it: PC-ACC-13). None when it cannot be read. Opened read-only;
    stamps are the sessions DB's legacy local time."""
    import sqlite3
    import playback
    from pathlib import Path
    path = Path(db_path) if db_path is not None else Path(playback.SESSIONS_DB)
    if not path.exists():
        return "station_off"                  # nothing has ever played here

    def aw(s):
        try:
            t = datetime.fromisoformat(str(s))
        except (TypeError, ValueError):
            return None
        return t if t.tzinfo else t.astimezone()
    try:
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    except Exception:  # noqa: BLE001
        return None
    try:
        c.execute(f"PRAGMA busy_timeout={playback.BUSY_TIMEOUT_MS}")
        rows = c.execute("SELECT session_id, started_at, ended_at FROM sessions "
                         "WHERE queue_id = ?", (queue_id,)).fetchall()
        cover = [(sid, b) for sid, a, b in rows
                 if aw(a) is not None and aw(a) <= hi and (b is None or (aw(b) or hi) >= lo)]
        if not cover or all(b is not None and (aw(b) or hi) < hi for _sid, b in cover):
            return "station_off"              # none, or stopped before the window closed
        cover = [sid for sid, _b in cover]
        marks = ",".join("?" * len(cover))
        starts = [aw(t) for (t,) in c.execute(
            f"SELECT started_at FROM session_tracks WHERE session_id IN ({marks}) "
            "AND started_at IS NOT NULL", cover).fetchall()]
        events = [(aw(a), k) for a, k in c.execute(
            f"SELECT at, kind FROM session_events WHERE session_id IN ({marks}) "
            "AND kind IN ('paused', 'resumed', 'track_start') ORDER BY at, id",
            cover).fetchall()]
    except Exception:  # noqa: BLE001 - sqlite3.Error and an old schema alike
        return None
    finally:
        c.close()
    if any(t is not None and lo <= t <= hi for t in starts):
        return "not_placed"
    paused = False
    for at, kind in events:
        if at is None:
            continue
        if at > hi:
            break
        if kind == "paused":
            paused = True
            if at >= lo:
                return "player_paused"
        else:
            if paused and at >= lo:
                return "player_paused"          # paused when the window opened
            paused = False
    return "player_paused" if paused else "no_boundary"


def calendar_startup(now: datetime, *, store_obj: MX.FileStore | None = None,
                     cal=None) -> list:
    """Start-up housekeeping (PC-ACC-38): one-shots whose whole window passed
    while this service was down are recorded as missed_while_down, and a
    request one of them left waiting on a mix program is taken back -- so
    nothing is queued late at the first boundary. Off with the feature.
    Never raises."""
    import programming_calendar as PC
    try:
        if not PC.enabled():
            return []
        st, cal = store_obj or store(), cal or calendar()

        def request_state(q, rid):
            prog = st.get(q)
            r = prog.request(rid) if prog else None
            return r.state if r is not None else None
        marked = cal.update(lambda doc: PC.housekeep(doc, now, request_state=request_state))
        for _eid, led in marked:
            if led.get("queue_id"):
                calendar_withdraw(led, store_obj=st)
        if marked:
            logger.info("programming calendar: %d one-shot(s) missed while the service "
                        "was down", len(marked))
        return marked
    except Exception:  # noqa: BLE001 - the calendar never costs the start
        logger.warning("programming calendar start-up housekeeping failed", exc_info=True)
        return []


def calendar_withdraw(led: dict[str, Any], *, store_obj: MX.FileStore) -> str:
    """A cancelled one-shot's projected request, taken back off its queue's
    mix program while it is still WAITING there ("withdrawn"), under the
    store's lock -- the executor's commit holds the same lock, so the song is
    either withdrawn or already marked INSERTING. One Music Assistant has
    ("queued") stays in the queue: nothing is ever pulled back out
    (PC-ISS-05); only its acknowledgment goes, since the listener cancelled
    it and the DJ must not introduce it "as scheduled". "absent": none."""
    queue_id, rid = led.get("queue_id"), led.get("request_id")
    if not queue_id or not rid:
        return "absent"
    out = ["absent"]

    def _take(cur):
        r = cur.request(rid) if cur else None
        if r is None:
            return cur
        if r.state == MP.WAITING:
            out[0] = "withdrawn"
            return cur.drop_request(rid)
        out[0] = "queued"
        return cur.put_request(replace(r, ack=None)) if r.ack else cur
    store_obj.update(queue_id, _take)
    if out[0] != "absent":
        logger.info("programming calendar: cancelled one-shot %s on %s %s", rid, queue_id,
                    out[0])
    return out[0]


def calendar_reconcile(queue_id: str, now: datetime, *, store_obj: MX.FileStore, cal,
                       dp: dict[str, Any], last_reason: str | None = None) -> list:
    """Advance the one-shot ledger from the program and MA's own history."""
    import programming_calendar as PC
    try:
        if not PC.enabled():
            return []
        prog = store_obj.get(queue_id)
        reqs = {r.id: r for r in (prog.requests if prog else ())}
        hist = None

        def played(uri: str, qid: str | None) -> bool:
            nonlocal hist
            if hist is None:
                hist = [t for t in (dp["history_fn"](queue_id, "") or []) if t]
            return any((qid and t.get("queue_item_id") == qid) for t in hist)

        miss_fn = dp.get("miss_reason_fn")

        def why_missed(_e, lo, hi):
            return miss_fn(queue_id, lo, hi) if miss_fn is not None else None

        def _rec(doc):
            for e in doc["entries"].values():
                led = doc["ledger"].get(f"{e['id']}@once") or {}
                if led.get("state") == PC.PLACING and last_reason and not led.get("why"):
                    led["why"] = last_reason
            return PC.reconcile(doc, now, program_requests=reqs, played=played,
                                why_missed=why_missed)
        return cal.update(_rec)
    except Exception:  # noqa: BLE001
        logger.warning("programming calendar reconcile failed", exc_info=True)
        return []


#: an unreadable calendar is said once an hour, never at every boundary
STANDING_WARN_EVERY_S = 3600.0
_standing_warned: list[float] = []


def _standing_unreadable(exc: BaseException) -> None:
    import time
    now = time.monotonic()
    if _standing_warned and now - _standing_warned[0] < STANDING_WARN_EVERY_S:
        return
    _standing_warned[:] = [now]
    logger.warning("programming calendar: standing programming skipped, the schedule "
                   "cannot be read (%s)", type(exc).__name__)


def calendar_standing(cal, *, queue_id: str | None = None,
                      station_fn=None) -> dict[str, Any]:
    """The executor's two calendar doors for one boundary (N6 section 2), as
    mix_executor.tick keyword arguments, or {} with the feature off -- then
    the tick is exactly the listener's own. `standing_fn(now, program)` is
    the calendar's overlay (programming_calendar.standing_overlay; an
    unreadable schedule is no overlay: the calendar never costs the music);
    `standing_record_fn` its occurrence ledger (a write that cannot be made
    is False, and the executor then puts nothing in for that policy).
    With `queue_id` the overlay is this station's (Owner Q3, by each
    policy's recorded scope: programming_calendar.in_station_scope, with
    `station_fn()` the strict station_for_policy reading; boundary_tick
    passes dp["policy_station_fn"]); `station_fn` is read once."""
    import programming_calendar as PC
    if not PC.enabled():
        return {}
    seen: list[Any] = []

    def _scoped(doc):
        if queue_id is None:
            return doc
        if not seen:
            try:
                seen.append(station_fn() if station_fn else None)
            except Exception:  # noqa: BLE001
                seen.append(None)
        return PC.in_station_scope(doc, queue_id, seen[0])

    def standing_fn(now, program):
        try:
            return PC.standing_overlay(_scoped(cal.read()), now, program)
        except Exception as exc:  # noqa: BLE001
            _standing_unreadable(exc)
            return [], []

    def standing_record_fn(pref_id, event, *, uri, now, queue_item_id=None):
        try:
            return PC.record_standing_insert(cal, pref_id, event, uri=uri, now=now,
                                             queue_item_id=queue_item_id)
        except Exception as exc:  # noqa: BLE001
            _standing_unreadable(exc)
            return False
    return {"standing_fn": standing_fn, "standing_record_fn": standing_record_fn}


def calendar_standing_outcome(out: dict[str, Any], *, cal, now: datetime) -> None:
    """A standing policy whose pool had nothing fresh at this boundary is
    remembered on its occurrence (its reported state, N6 section 1.4)."""
    import programming_calendar as PC
    try:
        if not PC.enabled() or out.get("reason") != "pool_exhausted":
            return
        for pid in out.get("standing_dry") or []:
            PC.record_standing_outcome(cal, pid, "pool_exhausted", now)
    except Exception:  # noqa: BLE001
        logger.warning("programming calendar outcome record failed", exc_info=True)


def calendar_claims_boundary(queue_id: str | None, now: datetime | None, *,
                             program: MP.Program | None = None, cal=None,
                             station_fn=None) -> bool:
    """HS-8 (N6 section 2): does the Programming Calendar own the music on
    this queue at `now` -- a standing policy projecting, or a scheduled
    one-shot due, being placed or lined up? Holiday Surprises ask this as
    well as the listener's own program. False with the feature off (exactly
    as before); a schedule that cannot be read is True (a surprise fails
    closed). Never raises. With `queue_id`, only what is in this station's
    scope claims it (Owner Q3/Q4: programming_calendar.in_station_scope; a
    policy bound to another station never holds this one's surprise)."""
    import programming_calendar as PC
    try:
        if not PC.enabled():
            return False
        if now is None:
            return True
        doc = (cal or calendar()).read()
        if queue_id:
            doc = PC.in_station_scope(doc, queue_id, station_fn() if station_fn else None)
        return PC.claims_boundary(doc, now, program)
    except Exception:  # noqa: BLE001
        logger.warning("programming calendar boundary check failed (surprise held)",
                       exc_info=True)
        return True


def boundary_tick(queue_id: str, session_id: str | None, now: datetime, *,
                  st_obj: MX.FileStore, cal, dp: dict[str, Any]) -> dict[str, Any] | None:
    """One boundary's calendar and mix work, on boundary_pass's thread: due
    one-shots projected into the program, the ONE executor tick (with the
    calendar's standing overlay when the feature is on), and the calendar's
    ledgers brought up to date. Returns the tick's result, or None when
    there was nothing to tick."""
    calendar_project(queue_id, session_id, now, store_obj=st_obj, cal=cal, dp=dp)
    standing = calendar_standing(cal, queue_id=queue_id,
                                 station_fn=dp.get("policy_station_fn"))
    if st_obj.get(queue_id) is None and not standing:
        return None
    out = MX.tick(
        queue_id, now, store=st_obj,
        state_fn=dp["state_fn"], insert_fn=dp["insert_fn"],
        catalog_fn=dp["catalog_fn"], history_fn=dp["history_fn"],
        session_fn=lambda _q: (session_id, now),
        break_pending_fn=dp["break_pending_fn"],
        request_pending_fn=dp["request_pending_fn"],
        window_fn=dp["window_fn"], sleep=dp["sleep"],
        heard_fn=dp.get("heard_fn"), **standing)
    calendar_reconcile(queue_id, now, store_obj=st_obj, cal=cal, dp=dp,
                       last_reason=out.get("reason"))
    if standing:
        calendar_standing_outcome(out, cal=cal, now=now)
    if out.get("action") != "none" or out.get("reason") not in (
            "not_due", "no_directive"):
        logger.info("mix tick on %s: %s %s", queue_id,
                    out.get("action"), out.get("reason") or
                    out.get("title") or "")
    return out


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
        import programming_calendar as PC
        if not queue_id or (store().get(queue_id) is None and not PC.enabled()):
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
            dp = _deps({"break_pending_fn": lambda q, c: _break_pending(q, c, db_path),
                        "heard_fn": lambda: _heard(db_path),
                        "miss_reason_fn": lambda q, lo, hi: calendar_miss_reason(
                            q, lo, hi, db_path),
                        "station_fn": lambda: station_for_one_shot(None),
                        "policy_station_fn": lambda: station_for_policy(None)})
            boundary_tick(queue_id, sid, now, st_obj=store(), cal=calendar(), dp=dp)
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


# --- request-aware hosting (Alpha 6): the DJ's side of an accepted request ------------
# The acknowledgment lives on the request itself, in this queue's program
# (request_hosting): offered to a break, said by the writer, and spent only
# when that break completes. These three are the DJ engine's only doors to
# it, each fenced: an acknowledgment never costs a break.

def _aware_now(now: datetime | None) -> datetime | None:
    if now is not None and now.tzinfo is not None:
        return now
    try:
        return station_clock()
    except Exception:  # noqa: BLE001
        return None


def _program_for_break(queue_id: str | None, session_id: str | None,
                       now: datetime | None, store_obj: MX.FileStore | None):
    if not queue_id:
        return None
    prog = (store_obj or store()).get(queue_id)
    if prog is None:
        return None
    if prog.session_id and session_id and prog.session_id != session_id:
        return None                       # another listening session's requests
    if now is not None:
        prog, _gone = MP.prune(prog, now, session_id=session_id, last_music_at=None)
    return prog


def request_ack_due(queue_id: str | None, *, session_id: str | None,
                    pre: dict[str, Any] | None, post: dict[str, Any] | None,
                    now: datetime | None = None,
                    store_obj: MX.FileStore | None = None) -> dict[str, Any] | None:
    """The acknowledgment a break on `queue_id` may carry (request_hosting.due),
    or None. Read-only. Never raises."""
    try:
        import request_hosting
        when = _aware_now(now)
        prog = _program_for_break(queue_id, session_id, when, store_obj)
        return request_hosting.due(prog, pre=pre, post=post, now=when) if prog else None
    except Exception:  # noqa: BLE001
        logger.warning("request acknowledgment lookup failed (none offered)", exc_info=True)
        return None


def request_ack_still_due(queue_id: str | None, rec: dict[str, Any] | None, *,
                          session_id: str | None = None,
                          store_obj: MX.FileStore | None = None) -> bool:
    """Is the request a prepared break acknowledges still there, still the same
    request and still unacknowledged? ("back to normal", a cancel, expiry or
    the session ending say no.) Fails OPEN: unreadable is "still due"."""
    try:
        import request_hosting
        if not rec:
            return True
        when = _aware_now(None)
        prog = _program_for_break(queue_id, session_id, when, store_obj)
        return request_hosting.still_due(prog, rec, None)
    except Exception:  # noqa: BLE001
        logger.warning("request acknowledgment check failed (break kept)", exc_info=True)
        return True


def request_ack_aired(queue_id: str | None, rec: dict[str, Any] | None, *, token: str,
                      at: str, store_obj: MX.FileStore | None = None) -> bool:
    """Spend the acknowledgment: the break that said it completed. True when
    one was spent. Never raises."""
    try:
        import request_hosting
        if not queue_id or not rec:
            return False
        spent: list[bool] = []

        def _spend(cur):
            if cur is None:
                return None
            new = request_hosting.mark_aired(cur, rec, token=token, at=at)
            spent.append(new is not cur)
            return new
        (store_obj or store()).update(queue_id, _spend)
        if spent and spent[0]:
            logger.info("request acknowledgment aired on %s: %s (%s)", queue_id,
                        rec.get("what"), token[:8])
        return bool(spent and spent[0])
    except Exception:  # noqa: BLE001
        logger.warning("request acknowledgment record failed", exc_info=True)
        return False
