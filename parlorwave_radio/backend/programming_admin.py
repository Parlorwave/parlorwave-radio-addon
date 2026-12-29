"""Programming Calendar E6: the administrator's three doors (OD-A6-01, PC-5).

    programming_save_policy   create a standing policy, or replace one (an
                              edit: the same id, revision + 1)
    programming_cancel        cancel a standing policy for good (scheduled
                              one-shots stand)
    programming_suspend       rest one policy, or every one ("*"), until a
                              time up to seven days on

Home Assistant registers them with async_register_admin_service, and only
when this backend says the calendar is on (status()): a person reaches them
only as an administrator, an unknown user id is refused before the backend
is asked, and an automation -- which only an administrator can write --
reaches them with no user ("ha_automation"). Assist's conversation never
calls a structured admin service; a room voice uses the mix door, where
standing programming is refused (E6, mix_api.handle).

This module holds the line as well, failing closed:
  * the feature off: every operation refuses "programming_calendar_off" and
    stores nothing;
  * a caller_source other than ADMIN_SOURCES is refused "admin_required";
  * creating, editing and cancelling are explicit (OD-A6-03): without
    `confirm` the call is a proposal -- the read-back's four dimensions
    (what, which dates, which days, which hours) and NOTHING stored; with
    `confirm` it is stored and the reply says how to undo it. A rest is
    temporary and reversible, so it needs no confirmation -- EXCEPT one that
    lifts a keep-out on every station (Owner 12-01, review N-5): a rest of
    "*" (it covers every policy, all-stations keep-outs included, even one
    created during the rest) or of one all-stations keep-out is, without
    `confirm`, a proposal: the read-back and nothing stored;
  * a stored policy runs only through the standing overlay (E3), never in a
    listener's program; one-shots are never touched by any of the three;
  * the station is never guessed and a policy is never silently global
    (Owner Q3, 11-30; Dev's rule of the same day): a new policy RECORDS its
    scope -- `player` binds it to that speaker's station (`queue_id`),
    `all_stations: true` makes it global (`scope` "all_stations") -- and a
    create naming neither is refused ("station_required", or
    "ambiguous_station" while more than one station is playing); a name that
    is no station is refused "unknown_station", a station lookup that fails
    "station_unknown", both at once "scope_conflict". An edit keeps the
    recorded scope unless it names a new one; an edit of a row with no
    recorded scope must name one.

Pure apart from the calendar store and the library it is handed; `now` is
the station clock (aware, with its zone's key). Never raises for a refusal:
every answer is {"ok": bool, "reason": str | None, ...}.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Callable

import programming_calendar as PC

#: who may reach these doors: Home Assistant's admin services only
ADMIN_SOURCES = ("ha_automation", "ha_admin")
SERVICES = ("programming_save_policy", "programming_cancel", "programming_suspend")
_WEEKDAY_NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def status() -> dict[str, Any]:
    """Whether the doors exist on this backend: the integration registers
    the services only when `enabled` is True."""
    on = PC.enabled()
    return {"ok": True, "enabled": on, "services": list(SERVICES) if on else []}


def _refuse(reason: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "reason": reason, "message": message, **extra}


def _unwritable() -> dict[str, Any]:
    """A store that failed AFTER the read (E6 review m-6): refused in the
    doors' own shape, never a 500. Store.write is atomic (os.replace), so
    nothing was stored."""
    return _refuse("programming_store_unavailable",
                   "I can't write the station's schedule right now, so nothing changed.")


def _gate(caller_source: str, now: datetime | None, *,
          attributed_admin: bool = False) -> dict[str, Any] | None:
    """`attributed_admin`: the caller is a person Home Assistant itself named
    as an administrator at a door that carries who is asking -- the Request
    Line and the panel's card (app.MIX_ADMIN_CALLERS). Only programming_intent
    and programming_actions pass it, and only from that attribution; the
    three HTTP doors never do, so they stay the admin services' own."""
    if not PC.enabled():
        return _refuse("programming_calendar_off",
                       "The Programming Calendar is off on this station, so nothing changed.")
    if caller_source not in ADMIN_SOURCES and not attributed_admin:
        return _refuse("admin_required",
                       "Only a Home Assistant administrator can change standing programming.")
    if now is None or now.tzinfo is None or not getattr(now.tzinfo, "key", None):
        return _refuse("station_clock_unknown",
                       "I can't tell the station's time right now, so nothing changed.")
    return None


def _view(entry: dict[str, Any]) -> dict[str, Any]:
    keep = ("id", "kind", "status", "revision", "mode", "every_n", "level", "schedule",
            "created_at", "created_by", "edited_at", "edited_by", "cancelled_at",
            "cancelled_by", "target", "start_utc", "end_utc", "queue_id", "scope")
    out = {k: entry[k] for k in keep if k in entry}
    if isinstance(entry.get("subject"), dict):
        out["subject"] = {k: entry["subject"].get(k) for k in ("kind", "key", "label")}
    return out


def _weekdays(raw: Any) -> list[int] | None:
    if raw in (None, [], ""):
        return None
    if not isinstance(raw, list):
        raise PC.PolicyInvalid("bad_weekdays")
    out = []
    for x in raw:
        if isinstance(x, bool):
            raise PC.PolicyInvalid("bad_weekdays")
        if isinstance(x, int):
            out.append(x)
        elif isinstance(x, str) and x.strip().lower().rstrip("s") in _WEEKDAY_NAMES:
            out.append(_WEEKDAY_NAMES.index(x.strip().lower().rstrip("s")))
        else:
            raise PC.PolicyInvalid("bad_weekdays")
    return out


def _subject(words: str, catalog_fn: Callable[[], Any]) -> tuple[dict[str, Any] | None,
                                                                   dict[str, Any] | None]:
    """(subject, None) or (None, refusal): the words resolved against the
    library exactly as the mix door resolves them -- never a guess."""
    import mix_subjects as MS
    if not str(words or "").strip():
        return None, _refuse("subject_required", "Say what the policy is about.")
    try:
        cat = catalog_fn()
    except Exception:  # noqa: BLE001 - ma_catalog.CatalogError and friends
        return None, _refuse("library_unavailable",
                             "I can't read the music library right now, so nothing changed.")
    res = MS.resolve(str(words), cat)
    if res.status == MS.OK and res.subject and res.subject.get("kind") in PC.POLICY_SUBJECT_KINDS:
        return dict(res.subject), None
    if res.status == MS.FOLDED and res.subject and res.subject.get("kind") in PC.POLICY_SUBJECT_KINDS:
        # "classic rock" in a library that files it all under Rock: ONE
        # candidate, said in the read-back the administrator confirms -- the
        # temporary mix asks the same thing ("filed under Rock") before it
        # acts (Owner 12-07: "Every Saturday, play more classic rock.")
        return dict(res.subject, _folded={"asked": str(words).strip(), "parent": res.note}), None
    if res.status in (MS.AMBIGUOUS, MS.FOLDED):
        return None, _refuse("ambiguous", f"“{words}” could mean more than one thing here, "
                             "so nothing changed.", candidates=list(res.candidates)[:5])
    return None, _refuse("not_found", f"I couldn't find “{words}” in the library, "
                         "so nothing changed.")


def _one_shots_standing(doc: dict[str, Any], now: datetime) -> int:
    return len(PC.upcoming(doc, now))


def save_policy(store: PC.Store, fields: dict[str, Any], *, now: datetime | None,
                catalog_fn: Callable[[], Any], caller_source: str,
                confirm: bool = False, station_fn: Callable[[str | None], Any] | None = None,
                attributed_admin: bool = False, bind_queue: str | None = None
                ) -> dict[str, Any]:
    """Create a standing policy, or (with `policy_id`) replace an active one.
    `fields`: subject (words), mode (cadence | prefer | avoid), every_n
    (cadence, 2..10), level (prefer: light | normal | heavy), date_start,
    date_end ("YYYY-MM-DD"), weekdays (0 = Monday .. 6, or day names),
    time_start, time_end ("HH:MM"), and its scope: player (the speaker whose
    station it is for) OR all_stations (true). An edit keeps every field it
    does not name (dates, days, hours, the cadence or level of an unchanged
    mode, and its recorded scope). Without `confirm`: a proposal, nothing
    stored. Capacity is checked against the overlapping standing policies
    (PC-ISS-07), never the listener's own mix. `station_fn(player)` is
    mix_api.station_for_policy (Owner Q3; strict: "unknown" when Music
    Assistant's player list cannot be read -> station_unknown, E6 review
    M-1); without it a named player cannot be bound (station_unknown).
    `bind_queue`: the station's queue id itself, for a create that names
    neither a player nor all stations -- only the conversation passes it,
    after the asker answered "this one" to the station question and
    station_for_policy said which one is the single station playing."""
    refused = _gate(caller_source, now, attributed_admin=attributed_admin)
    if refused:
        return refused
    pid = str(fields.get("policy_id") or "")
    try:
        doc = store.read()
    except PC.StoreUnavailable:
        return _refuse("programming_store_unavailable",
                       "I can't read the station's schedule right now, so nothing changed.")
    old = doc["entries"].get(pid) if pid else None
    if pid and (not isinstance(old, dict) or old.get("kind") != "policy"
                or old.get("status") != "active"):
        return _refuse("no_such_policy", "There is no active standing policy with that id.")
    player = str(fields.get("player") or "").strip()
    everywhere = fields.get("all_stations") is True
    if player and everywhere:
        return _refuse("scope_conflict", "Name the speaker it's for, or say all stations, "
                       "not both, so nothing changed.")
    bound = old.get("queue_id") if old is not None else None
    scope = old.get("scope") if old is not None else None
    unknown = _refuse("station_unknown", "I can't tell which stations are playing right now, "
                      "so nothing changed.")
    if everywhere:
        bound, scope = None, PC.ALL_STATIONS
    elif player:
        if station_fn is None:
            return unknown
        try:
            how, where = station_fn(player) or (None, None)
        except Exception:  # noqa: BLE001 - a failed lookup is refused, never "any"
            return unknown
        if how == "unknown":
            return unknown
        if how != "bound" or not where:
            return _refuse("unknown_station", f"I can't tell which station “{player}” is, "
                           "so nothing changed.")
        bound, scope = str(where), None
    elif old is None and bind_queue:
        bound, scope = str(bind_queue), None
    elif old is None or (not bound and scope != PC.ALL_STATIONS):
        # a create, or an edit of a row with no recorded scope: the scope is
        # never assumed (never silently global)
        if old is None and station_fn is not None:
            try:
                how, where = station_fn(None) or (None, None)
            except Exception:  # noqa: BLE001
                return unknown
            if how == "unknown":
                return unknown
            if how == "ambiguous":
                return _refuse("ambiguous_station", "More than one station is playing right "
                               "now, so I can't tell which one that's for, and nothing "
                               "changed. Name the speaker it's for, or say all stations.",
                               stations=list(where or [])[:4])
        return _refuse("station_required", "Name the speaker it's for, or say all stations, "
                       "so nothing changed.")
    subject, why = _subject(fields.get("subject") or "", catalog_fn)
    if why:
        return why
    folded = subject.pop("_folded", None)
    sched = {k: fields.get(k) for k in ("date_start", "date_end", "time_start", "time_end")
             if fields.get(k) not in (None, "")}
    mode = str(fields.get("mode") or "")
    every_n, level = fields.get("every_n"), fields.get("level")
    if old is not None:
        # an edit changes what it names and keeps the rest: never a silent
        # restart today (new_policy's default start), which would also move
        # the policy's dates and its specificity rank
        was = old.get("schedule") or {}
        if "time_start" not in sched and "time_end" not in sched and was.get("time_start"):
            sched.update(time_start=was["time_start"], time_end=was["time_end"])
        for k in ("date_start", "date_end"):
            if k not in sched and was.get(k):
                sched[k] = was[k]
        if fields.get("weekdays") in (None, [], "") and was.get("weekdays"):
            sched["weekdays"] = list(was["weekdays"])
        if mode == old.get("mode"):
            every_n = old.get("every_n") if every_n is None else every_n
            level = old.get("level") if level is None else level
    try:
        wd = _weekdays(fields.get("weekdays"))
        if wd is not None and sorted(set(wd)) == list(range(7)):
            sched.pop("weekdays", None)              # every day of the week is every day
        elif wd is not None:
            sched["weekdays"] = wd
        entry = PC.new_policy(subject=subject, mode=mode, schedule=sched, tz=now.tzinfo.key,
                              now=now, created_by=caller_source, created_by_admin=True,
                              every_n=every_n, level=level,
                              source_text=str(fields.get("subject") or ""))
    except PC.PolicyInvalid as exc:
        return _refuse(str(exc.args[0]), "That policy can't be kept as stated, so nothing "
                       "changed.")
    if bound:
        entry["queue_id"] = str(bound)
        # the speaker as the administrator named it, for the read-back (an
        # edit that names none keeps the recorded name)
        name = player or (old.get("station_name") if old is not None
                          and old.get("queue_id") == bound else "") or (
            str(fields.get("station_name") or "") if bind_queue and bound == str(bind_queue) else "")
        if name:
            entry["station_name"] = str(name)[:60]
    if scope:
        entry["scope"] = scope
    if old is not None:
        entry.update(id=old["id"], created_at=old["created_at"], created_by=old["created_by"],
                     revision=int(old.get("revision") or 1) + 1, edited_at=PC._iso_utc(now),
                     edited_by=caller_source)
    problem = PC.commit_conflict(doc, entry, now)
    if problem:
        return _refuse("capacity", "That would run beside other standing programming at the "
                       "same time and ask for more than the station can mix in, so nothing "
                       "changed.", detail=problem)
    said = PC.read_back(entry)
    if not confirm:
        filed = (f"Your library files {folded['asked']} under {folded['parent']}, so it's "
                 f"{folded['parent']}. " if folded else "")
        return {"ok": True, "reason": None, "stored": False, "proposal": True,
                "read_back": f"{filed}Here's what I'd set up: {said} Nothing is stored until it "
                             "is confirmed.", "said": said, "policy": _view(entry)}
    stored: list[str] = []
    rests_ended: list[str] = []

    def _put(d):
        cur = d["entries"].get(entry["id"]) if old is not None else None
        if old is not None and (not isinstance(cur, dict) or cur.get("status") != "active"
                                or cur.get("revision") != old.get("revision")):
            return                                         # changed meanwhile: refused below
        if PC.commit_conflict(d, entry, now):
            return
        was_keep_out = old is not None and _lifts_all_stations_keep_out(d, entry["id"])
        d["entries"][entry["id"]] = entry
        stored.append(entry["id"])
        # Owner 12-01 (delta review M-1): a rest set on this policy's id
        # without confirm cannot go on lifting it once the edit makes it a
        # keep-out on every station -- the edit ends that rest, here, in the
        # same write, and says so. A "*" rest needed confirm, and so did a
        # rest of a policy that already was an all-stations keep-out.
        if old is not None and not was_keep_out and _lifts_all_stations_keep_out(d, entry["id"]):
            for s in d["entries"].values():
                if (s.get("kind") == "suspension" and s.get("status") == "active"
                        and s.get("target") == entry["id"]):
                    s.update(status="cancelled", end_utc=PC._iso_utc(now),
                             revision=int(s.get("revision") or 1) + 1)
                    rests_ended.append(s["id"])
    try:
        store.update(_put)
    except (PC.StoreUnavailable, OSError):
        return _unwritable()
    if not stored:
        return _refuse("changed_meanwhile", "The schedule changed while this was being set "
                       "up, so nothing changed. Try again.")
    undo = ({"service": "programming_cancel", "policy_id": entry["id"]} if old is None
            else {"service": "programming_save_policy", "previous": _view(old)})
    ended = (" Its rest has ended, so it holds on every station now." if rests_ended else "")
    return {"ok": True, "reason": None, "stored": True,
            "read_back": f"Programming set: {said}{ended}", "said": f"{said}{ended}",
            "policy": _view(entry), "undo": undo,
            **({"rests_ended": rests_ended} if rests_ended else {})}


def cancel_policy(store: PC.Store, policy_id: str, *, now: datetime | None,
                  caller_source: str, confirm: bool = False,
                  attributed_admin: bool = False) -> dict[str, Any]:
    """Cancel a standing policy for good (status cancelled, revision + 1).
    Scheduled one-shots are never touched. Without `confirm`: a proposal."""
    refused = _gate(caller_source, now, attributed_admin=attributed_admin)
    if refused:
        return refused
    try:
        doc = store.read()
    except PC.StoreUnavailable:
        return _refuse("programming_store_unavailable",
                       "I can't read the station's schedule right now, so nothing changed.")
    e = doc["entries"].get(str(policy_id or ""))
    if not isinstance(e, dict) or e.get("kind") != "policy" or e.get("status") != "active":
        return _refuse("no_such_policy", "There is no active standing policy with that id.")
    said, n = PC.read_back(e), _one_shots_standing(doc, now)
    tail = (f" {n} scheduled song{'s' if n != 1 else ''} still stand{'s' if n == 1 else ''}."
            if n else "")
    if not confirm:
        return {"ok": True, "reason": None, "stored": False, "proposal": True,
                "read_back": f"This would cancel: {said} Nothing changes until it is "
                             f"confirmed.{tail}", "policy": _view(e)}
    done: list[dict[str, Any]] = []

    def _cancel(d):
        cur = d["entries"].get(e["id"])
        if not isinstance(cur, dict) or cur.get("status") != "active":
            return
        cur.update(status="cancelled", revision=int(cur.get("revision") or 1) + 1,
                   cancelled_at=PC._iso_utc(now), cancelled_by=caller_source)
        done.append(dict(cur))
    try:
        store.update(_cancel)
    except (PC.StoreUnavailable, OSError):
        return _unwritable()
    if not done:
        return _refuse("no_such_policy", "That policy isn't active anymore.")
    return {"ok": True, "reason": None, "stored": True,
            "read_back": f"Cancelled: {said}{tail}", "policy": _view(done[0]),
            "one_shots_standing": n}


def _lifts_all_stations_keep_out(doc: dict[str, Any], target: str) -> bool:
    """Whether a rest of `target` lifts a keep-out on every station: "*"
    always (a suspension of ALL matches every policy, including an
    all-stations keep-out created while it lasts), or the id of a policy
    whose recorded scope is all stations and whose mode is avoid."""
    if target == PC.ALL:
        return True
    e = doc.get("entries", {}).get(target) or {}
    return e.get("scope") == PC.ALL_STATIONS and e.get("mode") == "avoid"


def suspend(store: PC.Store, target: str, *, now: datetime | None, caller_source: str,
            until: str | None = None, hours: float | None = None,
            confirm: bool = False) -> dict[str, Any]:
    """Rest one policy (its id) or every one ("*") until `until` (an aware
    ISO time) or for `hours`, or -- neither -- until tonight's end; an
    administrator may rest up to seven days (ADMIN_SUSPEND_MAX). Pending
    one-shots are never rested (OD-A6-01); the reply says which stand.
    A rest that lifts a keep-out on every station ("*", or an all-stations
    keep-out by its id) is only a proposal without `confirm` (Owner 12-01)."""
    refused = _gate(caller_source, now)
    if refused:
        return refused
    target = str(target or "").strip() or PC.ALL
    end = None
    if until not in (None, "") and hours is not None:
        return _refuse("until_or_hours", "Give either an end time or a number of hours.")
    if until not in (None, ""):
        try:
            end = datetime.fromisoformat(str(until))
        except ValueError:
            return _refuse("bad_time", "That end time can't be read, so nothing changed.")
        if end.tzinfo is None:
            return _refuse("bad_time", "The end time needs its zone, so nothing changed.")
    elif hours is not None:
        try:
            h = float(hours)
        except (TypeError, ValueError):
            return _refuse("bad_time", "That number of hours can't be read.")
        if not 0 < h <= PC.ADMIN_SUSPEND_MAX.total_seconds() / 3600:
            return _refuse("too_long" if h > 0 else "past",
                           "A rest can be at most seven days, so nothing changed.")
        end = now + timedelta(hours=h)
    try:
        doc = store.read()
        sus = PC.new_suspension(doc, target=target, now=now, tz=now.tzinfo.key,
                                caller_is_admin=True, created_by=caller_source, until=end)
    except PC.StoreUnavailable:
        return _refuse("programming_store_unavailable",
                       "I can't read the station's schedule right now, so nothing changed.")
    except PC.PolicyInvalid as exc:
        return _refuse(str(exc.args[0]), "That rest can't be set as stated, so nothing changed.")
    n = len([e for e in PC.upcoming(doc, now) if e["_at"] - now <= timedelta(hours=24)])
    tail = (f" {n} scheduled song{'s' if n != 1 else ''} in the next day still "
            f"stand{'s' if n == 1 else ''}." if n else "")
    label = ("All standing programming" if target == PC.ALL else
             f"The {doc['entries'][target]['subject'].get('label') or 'standing'} programming")
    local_end = datetime.fromisoformat(sus["end_utc"]).astimezone(now.tzinfo)
    if _lifts_all_stations_keep_out(doc, target) and not confirm:
        return {"ok": True, "reason": None, "stored": False, "proposal": True,
                "read_back": f"This would rest {label[0].lower() + label[1:]} until "
                             f"{PC._say_date(local_end.date())}, "
                             f"{PC._say_time(local_end.strftime('%H:%M'))}, keep-outs on every "
                             f"station included. Nothing changes until it is confirmed.{tail}"}
    lifted_meanwhile: list[bool] = []

    def _rest(d):
        # re-checked inside the write (delta review M-1): a confirmed edit
        # that made the target an all-stations keep-out since it was read
        if not confirm and _lifts_all_stations_keep_out(d, target):
            lifted_meanwhile.append(True)
            return
        d["entries"][sus["id"]] = sus
    try:
        store.update(_rest)
    except (PC.StoreUnavailable, OSError):
        return _unwritable()
    if lifted_meanwhile:
        return _refuse("changed_meanwhile", "That programming became a keep-out on every "
                       "station while this was being set up, so nothing changed. Rest it "
                       "again with confirm.")
    return {"ok": True, "reason": None, "stored": True, "suspension": _view(sus),
            "resting_until": sus["end_utc"], "one_shots_standing": n,
            "read_back": f"{label} is resting until {PC._say_date(local_end.date())}, "
                         f"{PC._say_time(local_end.strftime('%H:%M'))}.{tail}"}
