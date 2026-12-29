"""The music program's hands: at a music boundary, when the program says the
next slot is a request's or a preference's and the queue says it is safe
to touch, put ONE song next. Nothing else.

THE LISTENER'S OWN QUEUE. A listener may never start a ParlorWave station
and listen to their own Music Assistant queue instead. So this works the
way a song request already does (pandora_runtime.request_next): one
library track inserted NEXT, the queue's own upcoming songs left exactly
where they were behind it. Cancelling therefore restores the listener's
music by itself -- the songs that were coming still are -- and nothing is
ever removed, moved or replaced. (That is also why "only X" can never be
promised as exclusive, and why "less X" about the listener's own songs can
only keep X out of what the station adds.)

WHEN IT REFUSES TO TOUCH THE QUEUE (and the program simply waits for the
next boundary, where it is found still due):
  * not playing, or paused;
  * a DYNAMIC queue (an MA "Endless Mix"): MA rebuilds its upcoming songs
    around additions; refused until a separate qualification says
    otherwise (`dynamic_queue`);
  * ParlorWave programming current or next (a News bulletin, a DJ break,
    an announcement): a song inserted next would jump in front of it;
  * the flow buffer already holds the next item (the insertion gate is
    shut: the next song is committed);
  * a DJ break is already rendered or rendering for this boundary: a new
    next song would make it stale and cost the break (asked again at the
    last look; a DJ that has only PLANNED waits for the tick instead, see
    mix_api.settle, so it reads the queue after the insert, and its
    introduction names the song that really comes next);
  * a song request is in the queue and still waiting to play (another song
    "next" would go in front of it);
  * the queue moved between the look and the write (the last look).
A write is said to have happened only when MA's queue shows the song next
(the read-back); only then is it recorded as delivered.

ONE-SHOT REQUESTS survive a backend restart without being played twice or
lost: a request is marked INSERTING (durably) before the one write, and a
request found INSERTING later is reconciled against MA's own queue and
history -- in the queue: delivered; played since it was asked: done;
neither: waiting again -- before anything is written.

Every dependency is injected; the module reads no settings, no clock and
no network of its own.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import mix_directive as MD
import mix_program as MP

logger = logging.getLogger("musicbrain")

READBACK_TRIES = 4
READBACK_GAP_S = 0.5
STORE_FILE = "mix_directives.json"
AHEAD = 12
#: An insert MA never confirmed is looked for this long, then let go.
UNCONFIRMED_TRACK = timedelta(minutes=15)


# --- the store: one program per queue, written only when it changes ------------

_STORE_LOCK = threading.RLock()


class FileStore:
    """Durable across a backend restart inside the session (so a restart
    does not silently drop what the listener asked for), and never beyond
    it: `tick` drops whatever mix_program.prune says is over. An unreadable
    or malformed file is an empty store, never a different program. A
    version 1 entry (the Christmas mix before V2) is read as a program with
    that one preference.

    Every change is a read-modify-write under one lock (`update`), so the
    conversation and a boundary tick can never lose each other's write."""

    def __init__(self, base_dir: str | Path):
        self.path = Path(base_dir) / STORE_FILE

    def _read(self) -> dict[str, Any]:
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return doc if isinstance(doc, dict) else {}

    def get(self, queue_id: str | None) -> MP.Program | None:
        if not queue_id:
            return None
        raw = self._read().get(queue_id)
        if raw is None:
            return None
        try:
            prog = MP.Program.from_dict(raw, log=lambda m: logger.warning(
                "mix program for %s: %s", queue_id, m))
        except (ValueError, TypeError):
            logger.warning("mix program for %s unreadable: dropped", queue_id)
            return None
        return prog if prog.queue_id == queue_id else replace(prog, queue_id=queue_id)

    def put(self, prog: MP.Program) -> None:
        with _STORE_LOCK:
            doc = self._read()
            if prog.empty:
                doc.pop(prog.queue_id, None)
            else:
                doc[prog.queue_id] = prog.to_dict()
            self._write(doc)

    def drop(self, queue_id: str) -> None:
        with _STORE_LOCK:
            doc = self._read()
            if queue_id in doc:
                doc.pop(queue_id)
                self._write(doc)

    def update(self, queue_id: str,
               fn: Callable[[MP.Program | None], MP.Program | None]) -> MP.Program | None:
        """Apply `fn` to the CURRENT program and store what it returns
        (None or an empty program: dropped). Returns the stored program."""
        with _STORE_LOCK:
            old = self.get(queue_id)
            new = fn(old)
            if new is None or new.empty:
                if old is not None:
                    self.drop(queue_id)
                return None
            if old is None or new.to_dict() != old.to_dict():
                self.put(new)                 # unchanged is never rewritten
            return new

    def _write(self, doc: dict[str, Any]) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path)


# --- reading MA's queue items ---------------------------------------------------

def _media(item: Any) -> dict[str, Any]:
    if not isinstance(item, dict):
        return {}
    m = item.get("media_item")
    return m if isinstance(m, dict) else {}


def as_track(item: Any) -> dict[str, Any] | None:
    """An MA queue item as the fields the program reads, or None."""
    if not isinstance(item, dict):
        return None
    m = _media(item)
    artists = m.get("artists") or []
    artist = (artists[0].get("name") if artists and isinstance(artists[0], dict)
              else item.get("artist"))
    album = m.get("album")
    return {"uri": str(m.get("uri") or item.get("uri") or ""),
            "queue_item_id": item.get("queue_item_id"),
            "title": m.get("name") or item.get("name") or item.get("title"),
            "artist": artist,
            "album": album.get("name") if isinstance(album, dict) else album,
            "genres": list(m.get("genres") or [])}


def _program_kind(item: Any) -> str:
    import media_ref
    if not isinstance(item, dict):
        return ""
    uri = _media(item).get("uri") or item.get("uri") or ""
    return media_ref.programming_ref(str(uri))[0]


def _is_program(item: Any) -> bool:
    return bool(_program_kind(item))


def _gate_open(st: dict[str, Any]) -> bool:
    cur, buf = st.get("current_index"), st.get("index_in_buffer")
    return cur is not None and buf is not None and cur == buf


def _qid(item: Any) -> str:
    return str((item or {}).get("queue_item_id") or "") if isinstance(item, dict) else ""


def _ahead(queue_id: str, st: dict[str, Any], window_fn) -> list[dict[str, Any]] | None:
    """The items after the current one, by identity; None when MA's queue
    cannot be placed (then nothing is concluded from it)."""
    if window_fn is None:
        return None
    cur = _qid(st.get("current_item"))
    if not cur:
        return None
    try:
        win = window_fn(queue_id, cur, current_index=st.get("current_index"),
                        back=0, ahead=AHEAD)
    except Exception:  # noqa: BLE001 - unplaceable is unknown
        return None
    items = list((win or {}).get("items") or [])
    for i, it in enumerate(items):
        if _qid(it) == cur:
            return items[i + 1:i + 1 + AHEAD]
    return None


# --- the slot: is the NEXT music slot safe to give away? --------------------------

def _dynamic_keeps_next() -> bool:
    import provider_music as PM
    return bool(PM.finite_next_kept_on_dynamic())


def slot_problem(queue_id: str, st: dict[str, Any], *,
                 break_pending_fn: Callable[[str, str | None], bool],
                 request_pending_fn: Callable[[str], bool]) -> tuple[str, str] | None:
    """(reason, detail) when the next slot must not be touched now, or
    None. `detail` names what owns the slot: news | break | request |
    buffer, for the DJ to say so."""
    state = st.get("state")
    if state == "paused":
        return ("player_paused", "")
    if state != "playing":
        return ("nothing_playing", "")
    if st.get("is_dynamic") is True:
        # MA 2.11.0rc3+ keeps a finite item sent next on a dynamic queue
        # (V1, Lab 12-06; Pandora PR3); before it the queue rebuilds
        import provider_music as PM
        if not PM.finite_next_kept_on_dynamic():
            return ("dynamic_queue",
                    "pandora" if PM.domain_of(st.get("current_item")) == "pandora" else "")
    cur, nxt = st.get("current_item"), st.get("next_item")
    for it in (nxt, cur):
        kind = _program_kind(it)
        if kind:
            return ("program_on_air", "news" if kind == "news" else "break")
    if not _gate_open(st):
        return ("next_already_buffered", "buffer")
    if as_track(cur) is None:
        return ("nothing_playing", "")
    if break_pending_fn(queue_id, _qid(cur) or None):
        return ("break_prepared", "break")
    if request_pending_fn(queue_id):
        return ("request_pending", "request")
    return None


# --- requests: reconciliation -------------------------------------------------------

def _played_since(r: MP.Request, history: list[dict[str, Any]]) -> bool:
    return any(t.get("uri") == r.uri and t.get("queue_item_id")
               and str(t.get("queue_item_id")) not in r.prior_qids for t in history)


def reconcile(prog: MP.Program, st: dict[str, Any], ahead: list[dict[str, Any]] | None,
              history: list[dict[str, Any]], now: datetime
              ) -> tuple[MP.Program, list[tuple[str, str]]]:
    """Each request brought up to date with what MA's queue really holds.
    Returns (program, [(request id, what happened)])."""
    events: list[tuple[str, str]] = []
    cur = as_track(st.get("current_item")) or {}
    ahead_known = ahead is not None
    ahead_tracks = [as_track(i) or {} for i in (ahead or [])]
    out = prog
    for r in prog.requests:
        if r.state == MP.WAITING:
            if r.kind == MP.REQ_SONG and (_played_since(r, history) or (
                    cur.get("uri") == r.uri and str(cur.get("queue_item_id")) not in r.prior_qids)):
                out = out.drop_request(r.id)
                events.append((r.id, "played_on_its_own"))
            continue
        playing = (cur.get("queue_item_id") and r.queue_item_id
                   and cur.get("queue_item_id") == r.queue_item_id) or (
            not r.queue_item_id and cur.get("uri") == r.uri
            and str(cur.get("queue_item_id")) not in r.prior_qids)
        if playing or _played_since(r, history):
            out = out.drop_request(r.id)
            events.append((r.id, "played"))
            continue
        there = next((t for t in ahead_tracks if (r.queue_item_id and t.get("queue_item_id")
                                                  == r.queue_item_id)
                      or (not r.queue_item_id and t.get("uri") == r.uri)), None)
        if there:
            if r.state != MP.INSERTED or not r.queue_item_id:
                out = out.put_request(replace(r, state=MP.INSERTED,
                                              queue_item_id=there.get("queue_item_id")))
                events.append((r.id, "found_in_queue"))
            continue
        if not ahead_known:
            continue                                   # cannot tell: keep it
        if r.state == MP.INSERTING:
            # the write may never have happened (a restart between the mark
            # and the read-back): it is not in the queue and did not play
            out = out.put_request(replace(r, state=MP.WAITING, attempt_at=None))
            events.append((r.id, "reinstated"))
        elif r.queue_item_id or (
                MP._at(r.attempt_at) and now - MP._at(r.attempt_at) > UNCONFIRMED_TRACK):
            out = out.drop_request(r.id)               # removed by hand, or MA let it go
            events.append((r.id, "left_the_queue"))
    return out, events


def _request_ahead(prog: MP.Program) -> MP.Request | None:
    return next((r for r in prog.requests if r.state in (MP.INSERTED, MP.INSERTING)), None)


# --- choosing the song ------------------------------------------------------------------

def _avoid_filter(prog: MP.Program, subject: dict[str, Any], cat, entries):
    """Avoids keep their music out of what the station adds -- except out of
    an explicitly named ARTIST (specific beats general: "more Johnny Cash"
    is not emptied by "less country")."""
    import mix_subjects as MS
    if subject.get("kind") == MS.ARTIST:
        return entries
    for a in prog.avoids:
        is_member = MS.member_fn(a.subject, cat)
        entries = [e for e in entries if not is_member(e)]
    return entries


def _song_for_request(prog: MP.Program, r: MP.Request, cat, played, upcoming,
                      heard: Callable[[], dict[str, str]] = lambda: {},
                      ahead: Callable[[], list[str]] = lambda: []
                      ) -> tuple[dict[str, Any] | None, str | None]:
    """(song, None), or (None, why): "already_next" (the song is the queue's
    own next one: it plays next anyway) or "no_fresh" (any-song requests
    only). A song the listener NAMED is never refused for having played
    before it was asked for (review, 11-17); one that played SINCE was
    taken off by reconcile."""
    import mix_subjects as MS
    if upcoming and upcoming.get("uri") == r.uri:
        return None, "already_next"
    mine = {"uri": r.uri, "title": r.title, "artist": r.artist}
    if r.kind == MP.REQ_SONG or not r.subject:
        return mine, None
    if not _played_since(r, played):
        return mine, None                 # the pick, made against recent plays
    recent = {t.get("uri") for t in played[-60:]} | ({upcoming.get("uri")} if upcoming else set())
    recent |= set(ahead())
    entries = MS.pool(r.subject, cat)
    if r.kind == MP.REQ_CATEGORY:
        entries = _avoid_filter(prog, r.subject, cat, entries)
    # salted with when it was asked as well as its id: ids restart at r1
    song = MP.pick_any(entries, recent_uris=recent,
                       avoid_artists=[t.get("artist") for t in played[-2:]],
                       salt=f"{r.id}|{r.created_at}", last_heard=heard(),
                       exclude=_disliked(entries))
    return (song, None) if song else (None, "no_fresh")


def _disliked(entries) -> set[str]:
    """Songs the listener disliked (track_ratings): ParlorWave's own picks
    leave them out. A song the listener names is never filtered here."""
    try:
        import track_ratings
        return track_ratings.disliked_uris(entries)
    except Exception:  # noqa: BLE001 - a rating read never stops the music
        return set()


def _song_for_pref(prog: MP.Program, p: MP.Pref, cat, played, upcoming,
                   heard: Callable[[], dict[str, str]] = lambda: {},
                   ahead: Callable[[], list[str]] = lambda: [],
                   allow_relax: bool = True) -> dict[str, Any] | None:
    import mix_subjects as MS
    entries = _avoid_filter(prog, p.subject, cat, MS.pool(p.subject, cat))
    recent = [t.get("uri") for t in played[-60:]] + ([upcoming["uri"]] if upcoming else [])
    avoid = [t.get("artist") for t in played[-2:]] + (
        [upcoming.get("artist")] if upcoming else [])
    # never a song already coming up further down the queue: the least
    # recently heard songs are exactly what a station runway holds
    return MP.pick(entries, p, recent_uris=recent, avoid_artists=avoid,
                   exclude=[r.uri for r in prog.requests] + ahead() + sorted(_disliked(entries)),
                   last_heard=heard(), allow_relax=allow_relax)


def once_ahead(queue_id: str, st: dict[str, Any], window_fn,
               known: list[dict[str, Any]] | None = None) -> Callable[[], list[str]]:
    """The uris queued after the current item (_ahead), read at most once
    and only if a pick needs them; unplaceable is none."""
    memo: list[list[str]] = []

    def _get() -> list[str]:
        if not memo:
            items = known if known is not None else _ahead(queue_id, st, window_fn)
            memo.append([u for u in (str((as_track(i) or {}).get("uri") or "")
                                     for i in items or []) if u])
        return memo[0]
    return _get


def once_heard(heard_fn: Callable[[], dict[str, str]] | None) -> Callable[[], dict[str, str]]:
    """`heard_fn` read at most once, and only if a pick needs it; anything
    unreadable is no history (the pick it would have made without it)."""
    memo: list[dict[str, str]] = []

    def _get() -> dict[str, str]:
        if not memo:
            try:
                got = heard_fn() if heard_fn else {}
            except Exception:  # noqa: BLE001 - history only orders; never a reason to fail
                logger.warning("mix play history unreadable: picking without it",
                               exc_info=True)
                got = {}
            memo.append(dict(got) if isinstance(got, dict) else {})
        return memo[0]
    return _get


# --- standing programming (the Programming Calendar's overlay, N6 section 2) ----------

def _overlay(standing_fn, now: datetime, prog: MP.Program | None) -> list[MP.Pref]:
    """The calendar's overlay for this tick; anything unreadable is none
    (the calendar never costs the listener's music)."""
    try:
        prefs, _held = standing_fn(now, prog)
        return [p for p in prefs or [] if isinstance(p, MP.Pref)]
    except Exception:  # noqa: BLE001
        logger.warning("standing programming unavailable at this boundary", exc_info=True)
        return []


def _view(queue_id: str, session_id: str | None, prog: MP.Program | None,
          overlay: list[MP.Pref]) -> MP.Program | None:
    """The per-tick view the choice is made over: the listener's program
    plus the overlay. Never stored."""
    if not overlay:
        return prog
    base = prog or MP.Program(queue_id=queue_id, session_id=session_id)
    return replace(base, prefs=base.prefs + tuple(overlay))


def _ranked_standing(view: MP.Program, order: dict[str, int], played, upcoming,
                     members) -> list[MP.Pref]:
    """N6 section 4 among the due preferences: the listener's own mix first
    (in mix_program.ranked's order), then the calendar's policies, most
    specific first (the overlay's own order)."""
    due = MP.ranked(view, played, upcoming, members)
    return ([p for p in due if p.id not in order]
            + sorted((p for p in due if p.id in order), key=lambda p: order[p.id]))


def _choose_standing(view: MP.Program, order: dict[str, int], played, upcoming,
                     members) -> tuple[str, Any] | None:
    """mix_program.choose with N6 section 4's precedence: a listener's own
    waiting request, then any other waiting request (a due scheduled
    one-shot), each oldest first; then _ranked_standing."""
    waiting = [r for r in view.requests if r.state == MP.WAITING]
    if waiting:
        return ("request", sorted(waiting, key=lambda r: (
            r.origin_kind != MP.LISTENER_REQUEST, r.created_at, r.id))[0])
    due = _ranked_standing(view, order, played, upcoming, members)
    return ("pref", due[0]) if due else None


def _record_standing(standing_record_fn, pref_id: str, event: str, **kw) -> bool:
    try:
        return bool(standing_record_fn(pref_id, event, **kw))
    except Exception:  # noqa: BLE001
        logger.warning("standing programming record failed (%s %s)", event, pref_id,
                       exc_info=True)
        return False


# --- one boundary -----------------------------------------------------------------

def tick(queue_id: str, now: datetime, *, store,
         state_fn: Callable[[str], dict[str, Any] | None],
         insert_fn: Callable[[str, list[str]], None],
         catalog_fn: Callable[[], Any],
         history_fn: Callable[[str, str], list[dict[str, Any]]],
         session_fn: Callable[[str], tuple[str | None, datetime | None]],
         break_pending_fn: Callable[[str, str | None], bool] = lambda q, c: False,
         request_pending_fn: Callable[[str], bool] = lambda q: False,
         window_fn: Callable[..., dict[str, Any]] | None = None,
         sleep: Callable[[float], None] = time.sleep,
         only_request: str | None = None,
         heard_fn: Callable[[], dict[str, str]] | None = None,
         standing_fn: Callable[[datetime, MP.Program | None],
                               tuple[list[MP.Pref], list[dict[str, Any]]]] | None = None,
         standing_record_fn: Callable[..., bool] | None = None) -> dict[str, Any]:
    """Consult the program for `queue_id` at `now` (the station clock,
    aware) and insert at most one song. Returns {action, reason, ...};
    `action` is "inserted", "expired" or "none". With `only_request`, the
    one request the listener just asked for is the only candidate (the
    conversation's immediate attempt). `heard_fn` is the household's actual
    plays, {uri: when it last started} (mix_api._heard); a pick prefers the
    songs heard least recently, and without it picks as before. Never
    raises.

    STANDING PROGRAMMING (the Programming Calendar, N6 section 2), only when
    the caller wires both doors: `standing_fn(now, program)` is the
    calendar's overlay for this queue and instant, ([Pref], [held]), built
    with the listener's program read only; `standing_record_fn(pref_id,
    event, uri=, now=, queue_item_id=)` records a song put in for an overlay
    preference in the CALENDAR's ledger -- "inserted" durably before the one
    write, then "confirmed" or "failed". The choice is made over a per-tick
    view, the listener's program plus the overlay, in N6 section 4's order:
    the listener's request, a due scheduled one-shot, the listener's own
    mix, then the calendar's policies. The same gates, the same one insert
    next and the same read-back apply to every song. Only the listener's
    program is ever written to `store`; an overlay preference never is. The
    overlay plays no part in `only_request`'s immediate attempt. Without
    `standing_fn` every step is exactly as before."""
    try:
        heard = once_heard(heard_fn)
        prog = store.get(queue_id)
        standing = (standing_fn is not None and standing_record_fn is not None
                    and not only_request)
        if prog is None and not standing:
            return {"action": "none", "reason": "no_directive"}
        session_id, last_music_at = session_fn(queue_id)
        ended: list[tuple[str, str]] = []

        def _prune(cur):
            if cur is None:
                return None
            new, gone = MP.prune(cur, now, session_id=session_id, last_music_at=last_music_at)
            ended.extend(gone)
            return new
        # `idle`: what this tick says when nothing of the listener's is left
        # and nothing standing runs either
        idle = {"action": "none", "reason": "no_directive"}
        if prog is not None:
            prog = store.update(queue_id, _prune)
            if ended:
                logger.info("mix program on %s: ended %s", queue_id, ended)
            if prog is None:
                idle = {"action": "expired", "reason": ended[0][1] if ended else "expired"}
                if not standing:
                    return idle
        overlay = _overlay(standing_fn, now, prog) if standing else []
        if prog is None and not overlay:
            return idle
        order = {p.id: i for i, p in enumerate(overlay)}

        st = state_fn(queue_id) or {}
        history = [t for t in (history_fn(queue_id, "") or []) if t]
        ahead = None
        if prog is not None and prog.requests:
            ahead = _ahead(queue_id, st, window_fn)
            events: list[tuple[str, str]] = []

            def _rec(cur):
                if cur is None:
                    return None
                new, ev = reconcile(cur, st, ahead, history, now)
                events.extend(ev)
                return new
            prog = store.update(queue_id, _rec)
            if events:
                logger.info("mix requests on %s: %s", queue_id, events)
            if prog is None and not overlay:
                return {"action": "none", "reason": "no_directive"}
        view = _view(queue_id, session_id, prog, overlay)

        if only_request and prog.request(only_request) is None:
            return {"action": "none", "reason": "request_gone"}
        if only_request and prog.request(only_request).state != MP.WAITING:
            return {"action": "none", "reason": "request_waiting", "detail": "request"}
        waiting = [r for r in view.requests if r.state == MP.WAITING]
        if not view.adds and not waiting:
            return {"action": "none", "reason": "not_due"}
        problem = slot_problem(queue_id, st, break_pending_fn=break_pending_fn,
                               request_pending_fn=request_pending_fn)
        if problem is None and _request_ahead(view) is not None:
            problem = ("request_waiting", "request")
        if problem:
            return {"action": "none", "reason": problem[0], "detail": problem[1]}

        cur, nxt = st.get("current_item"), st.get("next_item")
        cur_t = as_track(cur)
        played = list(history)
        if not played or played[-1].get("queue_item_id") != cur_t.get("queue_item_id"):
            played.append(cur_t)
        upcoming = as_track(nxt)
        try:
            cat = catalog_fn()
        except Exception:  # noqa: BLE001 - ma_catalog.CatalogError and friends
            return {"action": "none", "reason": "library_unavailable"}

        if only_request:
            r = prog.request(only_request)
            if r.state != MP.WAITING:
                return {"action": "none", "reason": "request_waiting", "detail": "request"}
            choice = ("request", r)
        else:
            import mix_subjects as MS
            members = {p.id: MS.member_fn(p.subject, cat) for p in view.adds}
            choice = (_choose_standing(view, order, played, upcoming, members) if standing
                      else MP.choose(prog, played, upcoming, members))
        if choice is None:
            return {"action": "none", "reason": "not_due"}
        kind, what = choice
        if kind == "request":
            song, why = _song_for_request(prog, what, cat, played, upcoming, heard,
                                          once_ahead(queue_id, st, window_fn, ahead))
            if song is None:
                store.update(queue_id, lambda c: c.drop_request(what.id) if c else None)
                return {"action": "none", "request": what.id, "title": what.title,
                        "artist": what.artist,
                        "reason": ("request_already_next" if why == "already_next"
                                   else "request_unavailable")}
        else:
            song, dry = None, []
            coming = once_ahead(queue_id, st, window_fn, ahead)
            due = (_ranked_standing(view, order, played, upcoming, members) if standing
                   else MP.ranked(prog, played, upcoming, members))
            # a STRICT pass first: a due preference with fresh songs takes
            # the slot before another one repeats its oldest (relaxed)
            for relax in (False, True):
                for p in due:
                    song = _song_for_pref(view, p, cat, played, upcoming, heard,
                                          coming, allow_relax=relax)
                    if song is not None:
                        what = p
                        break
                    if not relax:
                        dry.append(p.id)
                if song is not None:
                    break
            if song is None:
                out = {"action": "none", "reason": "pool_exhausted", "pref": dry[0] if dry
                       else what.id}
                if standing:
                    out["standing_dry"] = [x for x in dry if x in order]
                return out

        # THE LAST LOOK: the library read above can take a while. A DJ
        # break that started rendering for this boundary meanwhile has
        # already read the next song; a new one now would cost it.
        if break_pending_fn(queue_id, cur_t.get("queue_item_id")):
            return {"action": "none", "reason": "break_prepared", "detail": "break"}
        again = state_fn(queue_id) or {}
        # the last look applies slot_problem's own dynamic rule: on MA
        # 2.11.0rc3+ a finite item sent next survives a dynamic queue (a
        # Pandora station is always dynamic), so only a queue that BECAME
        # dynamic between the two reads, or an older MA, stops the insert
        # (Lab 12-07 D4: the last look refused every station request)
        if again.get("is_dynamic") is True and (st.get("is_dynamic") is not True
                                                 or not _dynamic_keeps_next()):
            return {"action": "none", "reason": "queue_changed", "detail": "busy"}
        if (again.get("state") != "playing"
                or _qid(again.get("current_item")) != _qid(cur)
                or _qid(again.get("next_item")) != _qid(nxt)
                or not _gate_open(again)
                or _is_program(again.get("current_item"))
                or _is_program(again.get("next_item"))):
            return {"action": "none", "reason": "queue_changed", "detail": "busy"}

        uri = song["uri"]
        # THE COMMIT, under the store's lock: the request or preference must
        # still be there (a "cancel that song" or "back to normal" said during
        # the library read wins), and it is marked durably BEFORE the one
        # write -- a request as INSERTING (a restart after it is reconciled,
        # never written twice), a preference with the song recorded by uri
        # (so a "back to normal" said now knows one is lined up).
        with _STORE_LOCK:
            live = store.get(queue_id)
            if kind == "request":
                rr = live.request(what.id) if live else None
                if rr is None or rr.state != MP.WAITING:
                    return {"action": "none", "reason": "request_gone", "request": what.id}
                store.put(live.put_request(replace(
                    rr, state=MP.INSERTING, uri=uri, title=song.get("title") or rr.title,
                    artist=song.get("artist") or rr.artist, attempt_at=MP._iso(now))))
            elif what.id in order:
                # STANDING: asked again under the lock (a rest, a cancel or a
                # listener's own mix said during the library read wins), and
                # recorded in the CALENDAR's occurrence ledger before the one
                # write -- never in the listener's program
                if what.id not in {p.id for p in _overlay(standing_fn, now, live)}:
                    return {"action": "none", "reason": "pref_gone", "pref": what.id}
                if not _record_standing(standing_record_fn, what.id, "inserted", uri=uri,
                                        now=now, queue_item_id=None):
                    return {"action": "none", "reason": "standing_unrecorded", "pref": what.id}
            else:
                pp = live.pref(what.id) if live else None
                if pp is None:
                    return {"action": "none", "reason": "pref_gone", "pref": what.id}
                store.put(live.put_pref(MP.record_insert(pp, uri=uri, queue_item_id=None,
                                                         now=now)))
            try:
                insert_fn(queue_id, [uri])
            except Exception as exc:  # noqa: BLE001 - one play_media call
                logger.warning("mix insert on %s failed: %s", queue_id, exc)
                if kind == "request":
                    store.update(queue_id, lambda c: c.put_request(replace(
                        c.request(what.id), state=MP.WAITING, attempt_at=None,
                        attempts=c.request(what.id).attempts + 1))
                        if c and c.request(what.id) else c)
                elif what.id in order:
                    _record_standing(standing_record_fn, what.id, "failed", uri=uri, now=now)
                else:
                    store.update(queue_id, lambda c: c.put_pref(MP.unrecord_insert(
                        c.pref(what.id), uri=uri)) if c and c.pref(what.id) else c)
                return {"action": "none", "reason": "insert_failed"}
        got_qid, confirmed = None, False
        for attempt in range(READBACK_TRIES):
            if attempt:
                sleep(READBACK_GAP_S)
            after = state_fn(queue_id) or {}
            if _qid(after.get("current_item")) != _qid(cur):
                break
            got = as_track(after.get("next_item"))
            if got and got.get("uri") == uri:
                got_qid, confirmed = got.get("queue_item_id"), True
                break
        if kind == "request":
            store.update(queue_id, lambda c: c.put_request(replace(
                c.request(what.id), state=MP.INSERTED, queue_item_id=got_qid,
                why_waiting=None)) if c and c.request(what.id) else c)
        elif what.id in order:
            if got_qid:
                _record_standing(standing_record_fn, what.id, "confirmed", uri=uri, now=now,
                                 queue_item_id=got_qid)
        elif got_qid:
            store.update(queue_id, lambda c: c.put_pref(MP.confirm_insert(
                c.pref(what.id), uri=uri, queue_item_id=got_qid))
                if c and c.pref(what.id) else c)
        out = {"uri": uri, "title": song.get("title"), "artist": song.get("artist"),
               "kind": kind, ("request" if kind == "request" else "pref"): what.id}
        if kind != "request" and what.id in order:
            out["standing"] = True
        if confirmed:
            return dict(out, action="inserted", reason=None)
        # Not shown next, but possibly there: recorded by uri, so the next
        # boundary cannot put a second song behind it.
        return dict(out, action="none", reason="insert_unconfirmed")
    except Exception:  # noqa: BLE001 - a mix is never a reason for an outage
        logger.warning("mix tick on %s failed", queue_id, exc_info=True)
        return {"action": "none", "reason": "error"}
