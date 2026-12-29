"""The agenda's controls: Rest, Resume and Cancel on ONE entry of the
programming agenda (programming_agenda), by its id.

THIS IS A SWITCHBOARD, NOT A SCHEDULER. An agenda id is
"<source>:<the owner's own id>", so every action here is the owner's own
function on its own id, with the owner's own rules:

    calendar  scheduled song   cancel   programming_intent._cancel (the same
                                        words-free path "cancel that" takes:
                                        the calendar first, then the request
                                        taken back off the mix program)
    calendar  standing         rest     programming_calendar.new_suspension
                                        (a listener: until tonight's end)
                               resume   programming_calendar.resume
                               cancel   programming_admin.cancel_policy
                                        (an administrator, with confirmation)
    calendar  rest             resume   programming_calendar.resume
    mix       temporary        cancel   Program.drop_pref on that queue
    mix       request          cancel   Program.drop_request while it is still
                                        waiting (one Music Assistant already
                                        has is never pulled back out)
    announcements  typed (Request Line, next song)
                               cancel   announcements.cancel_waiting (anyone,
                               edit     .edit_waiting   as anyone may make one)
    announcements  calendar    cancel   the integration deletes THAT occurrence
                               edit     / rewrites its summary on the dedicated
                                        ParlorWave Announcements calendar, then
                                        calls again with calendar_written and
                                        this store follows (an administrator,
                                        confirmed; every other calendar is
                                        read only)
    *         (everything)     back_to_normal
                                        programming_calendar.back_to_normal:
                                        every standing policy rests until
                                        tonight's end

A calendar announcement is never written here: this module answers with the
write the integration is to make (`calendar_write`) and an honest refusal as
its message, so an integration that cannot make it changes nothing and says
so. Nothing in this module stores anything of its own, starts a timer, or
decides when music plays.

Who may do what is the calendar's own table (programming_calendar
.PERMISSIONS): anyone may cancel a scheduled song, rest tonight and resume;
cancelling a standing policy, and any rest that lifts a keep-out on every
station, take an administrator and a confirmation (Owner 12-01). Every
answer is {"ok", "reason", "message", "stored", ...}; a refusal changes
nothing and says so. Never raises.
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

import programming_calendar as PC

logger = logging.getLogger("musicbrain")

REST, RESUME, CANCEL, BACK_TO_NORMAL, EDIT = "rest", "resume", "cancel", "back_to_normal", "edit"
#: an announcement's new time (conversation only; the card has no clock field)
MOVE = "move"
ACTIONS = (REST, RESUME, CANCEL, BACK_TO_NORMAL, EDIT)
#: the id the card sends for "everything" (back_to_normal)
EVERYTHING = "*"


def _answer(ok: bool, reason: str | None, message: str, **extra: Any) -> dict[str, Any]:
    return {"ok": ok, "reason": reason, "message": message, "stored": False, **extra}


def _refuse(reason: str, message: str, **extra: Any) -> dict[str, Any]:
    return _answer(False, reason, message, **extra)


def _until(sus: dict[str, Any], now: datetime) -> str:
    end = datetime.fromisoformat(sus["end_utc"]).astimezone(now.tzinfo)
    day = "" if end.date() == now.date() else (
        " tomorrow" if (end.date() - now.date()).days == 1 else f" on {PC._say_date(end.date())}")
    return f"{PC._say_time(end.strftime('%H:%M'))}{day}"


def _label(entry: dict[str, Any]) -> str:
    return str((entry.get("subject") or {}).get("label") or "that programming")


# --- the calendar's entries -------------------------------------------------------------

def rest_policy(store: PC.Store, policy_id: str, *, now: datetime, caller_is_admin: bool,
                caller_source: str, confirm: bool = False) -> dict[str, Any]:
    """Rest one standing policy until tonight's end. A keep-out on every
    station is lifted only by an administrator who confirms."""
    doc = store.read()
    entry = doc["entries"].get(policy_id)
    if not isinstance(entry, dict) or entry.get("kind") != "policy" or entry.get("status") != "active":
        return _refuse("no_such_entry", "That programming isn't on the schedule anymore.")
    if PC.suspended_by(doc, policy_id, now):
        return _answer(True, "already_resting", f"{_label(entry).capitalize()} is already resting.")
    keep_out = entry.get("scope") == PC.ALL_STATIONS and entry.get("mode") == "avoid"
    if keep_out and not caller_is_admin:
        return _refuse("admin_required", "That one keeps music off every station, so resting it "
                       "takes a Home Assistant administrator. Nothing changed.")
    try:
        sus = PC.new_suspension(doc, target=policy_id, now=now, tz=now.tzinfo.key,
                                caller_is_admin=caller_is_admin, created_by=caller_source)
    except PC.PolicyInvalid as exc:
        return _refuse(str(exc.args[0]), "That rest can't be set, so nothing changed.")
    if keep_out and not confirm:
        return _answer(True, None, f"This would rest the rule keeping {_label(entry)} off every "
                       f"station until {_until(sus, now)}. Nothing changes until it is confirmed.",
                       proposal=True)
    done: list[bool] = []

    def _put(d):
        cur = d["entries"].get(policy_id)
        if isinstance(cur, dict) and cur.get("status") == "active" \
                and not PC.suspended_by(d, policy_id, now):
            d["entries"][sus["id"]] = sus
            done.append(True)
    store.update(_put)
    if not done:
        return _refuse("changed_meanwhile", "The schedule changed just then, so nothing changed. "
                       "Try again.")
    return _answer(True, None, f"{_label(entry).capitalize()} is resting until {_until(sus, now)}. "
                   "It comes back by itself.", stored=True, resting_until=sus["end_utc"],
                   suspension=sus["id"])


def resume_policy(store: PC.Store, policy_id: str, *, now: datetime) -> dict[str, Any]:
    doc = store.read()
    entry = doc["entries"].get(policy_id)
    if not isinstance(entry, dict) or entry.get("kind") != "policy":
        return _refuse("no_such_entry", "That programming isn't on the schedule anymore.")
    sus = PC.suspended_by(doc, policy_id, now)
    if sus is None:
        return _answer(True, "not_resting", f"{_label(entry).capitalize()} isn't resting.")
    if sus.get("target") == PC.ALL:
        # one policy cannot be taken out of a rest of everything: the rest is
        # one entry, and ending it brings all of it back -- said, not done
        return _refuse("rest_covers_everything", "Everything is resting together, so it comes "
                       "back together: end the “Back to normal” rest instead. Nothing changed.",
                       rest=f"calendar:{sus['id']}")
    ended = PC.resume(store, now, suspension_id=sus["id"])
    if not ended:
        return _refuse("changed_meanwhile", "That rest had already ended.")
    return _answer(True, None, f"{_label(entry).capitalize()} is back on.", stored=True,
                   resumed=ended)


def end_rest(store: PC.Store, suspension_id: str, *, now: datetime) -> dict[str, Any]:
    doc = store.read()
    sus = doc["entries"].get(suspension_id)
    if not isinstance(sus, dict) or sus.get("kind") != "suspension":
        return _refuse("no_such_entry", "That rest isn't on the schedule anymore.")
    ended = PC.resume(store, now, suspension_id=suspension_id)
    if not ended:
        return _answer(True, "not_resting", "That rest had already ended.")
    return _answer(True, None, "The rest has ended, so the standing programming is back on.",
                   stored=True, resumed=ended)


def back_to_normal(store: PC.Store, *, now: datetime, caller_is_admin: bool,
                   caller_source: str) -> dict[str, Any]:
    """Every standing policy rests until tonight's end (a keep-out on every
    station stays: Owner 12-01). Scheduled songs and the listener's own mix
    are not touched here."""
    doc = store.read()
    try:
        sus = PC.back_to_normal(doc, now, now.tzinfo.key, caller_is_admin=caller_is_admin,
                                created_by=caller_source)
    except PC.PolicyInvalid as exc:
        return _refuse(str(exc.args[0]), "That rest can't be set, so nothing changed.")
    if sus is None:
        return _answer(True, "nothing_running", "No standing programming is running right now.")
    if all(PC.suspended_by(doc, e["id"], now) for e, _w in PC.active_policies(doc, now)
           if not (e.get("scope") == PC.ALL_STATIONS and e.get("mode") == "avoid")):
        return _answer(True, "already_resting", "The standing programming is already resting.")
    PC.commit_suspension(store, sus)
    note = PC.spared_note(doc, sus, now)
    return _answer(True, None, f"Standing programming is resting until {_until(sus, now)}. It "
                   "comes back by itself." + (f" {note}" if note else ""), stored=True,
                   resting_until=sus["end_utc"], suspension=sus["id"])


# --- the door ---------------------------------------------------------------------------

def act(entry_id: str, action: str, *, now: datetime | None, caller_is_admin: bool = False,
        caller_source: str = "panel", confirm: bool = False, calendar_store: PC.Store | None = None,
        mix_store: Any = None, withdraw_fn=None, text: str | None = None,
        calendar_written: bool = False) -> dict[str, Any]:
    """One action on one agenda entry. `calendar_store` and `mix_store` are
    the owners' stores (mix_api.calendar(), mix_api.store());
    `withdraw_fn(ledger_row)` is mix_api.calendar_withdraw. `text`: an
    edit's new words. `calendar_written`: the integration has made the
    calendar change this answered with, and this store is to follow."""
    try:
        if str(entry_id or "").startswith("announcements:"):
            return announcement(str(entry_id)[len("announcements:"):], str(action or ""),
                                now=now, caller_is_admin=bool(caller_is_admin), text=text,
                                confirm=bool(confirm), calendar_written=bool(calendar_written))
        return _act(str(entry_id or ""), str(action or ""), now, bool(caller_is_admin),
                    str(caller_source or "panel"), bool(confirm), calendar_store, mix_store,
                    withdraw_fn)
    except PC.StoreUnavailable:
        return _refuse("programming_store_unavailable",
                       "I can't read the station's schedule right now, so nothing changed.")
    except Exception:  # noqa: BLE001 -- a control never takes the station down
        logger.warning("programming action failed", exc_info=True)
        return _refuse("failed", "That didn't work, and nothing changed.")


def _act(entry_id, action, now, caller_is_admin, caller_source, confirm, cal, mix, withdraw_fn):
    if action not in ACTIONS or action == EDIT:
        return _refuse("unknown_action", "I don't know that control, so nothing changed.")
    if now is None or now.tzinfo is None or not getattr(now.tzinfo, "key", None):
        return _refuse("station_clock_unknown",
                       "I can't tell the station's time right now, so nothing changed.")
    source, _, native = entry_id.partition(":")
    if action == BACK_TO_NORMAL:
        if entry_id not in ("", EVERYTHING):
            return _refuse("not_offered", "Back to normal is for everything at once.")
        if not PC.enabled() or cal is None:
            return _refuse("programming_calendar_off", "The Programming Calendar is off on this "
                           "station, so there is no standing programming to rest.")
        return back_to_normal(cal, now=now, caller_is_admin=caller_is_admin,
                              caller_source=caller_source)
    if not native or source not in ("calendar", "mix", "announcements"):
        return _refuse("no_such_entry", "I can't tell which entry that is, so nothing changed.")
    if source == "mix":
        return _mix(native, action, mix)
    if not PC.enabled() or cal is None:
        return _refuse("programming_calendar_off",
                       "The Programming Calendar is off on this station, so nothing changed.")
    entry = cal.read()["entries"].get(native)
    kind = entry.get("kind") if isinstance(entry, dict) else None
    if kind == "one_shot" and action == CANCEL:
        import programming_intent
        got = programming_intent._cancel(cal, now, None, withdraw_fn, target_id=native)
        return _answer(bool(got.get("ok")), got.get("reason"), got.get("reply") or "",
                       stored=bool(got.get("ok")))
    if kind == "policy" and action == REST:
        return rest_policy(cal, native, now=now, caller_is_admin=caller_is_admin,
                           caller_source=caller_source, confirm=confirm)
    if kind == "policy" and action == RESUME:
        return resume_policy(cal, native, now=now)
    if kind == "policy" and action == CANCEL:
        if PC.authorize("policy_cancel", caller_is_admin=caller_is_admin):
            return _refuse("admin_required", "Cancelling standing programming for good takes a "
                           "Home Assistant administrator. Anyone can rest it for tonight. "
                           "Nothing changed.")
        import programming_admin
        got = programming_admin.cancel_policy(cal, native, now=now, caller_source=caller_source,
                                              confirm=confirm, attributed_admin=True)
        return _answer(bool(got.get("ok")), got.get("reason"),
                       got.get("read_back") or got.get("message") or "",
                       stored=bool(got.get("stored")), proposal=bool(got.get("proposal")))
    if kind == "suspension" and action in (RESUME, CANCEL):
        return end_rest(cal, native, now=now)
    if kind is None:
        return _refuse("no_such_entry", "That isn't on the schedule anymore.")
    return _refuse("not_offered", "That control isn't offered for this entry. Nothing changed.")


# --- announcements ----------------------------------------------------------------------

_WHY_NOT = {
    "no_such_announcement": "That announcement isn't scheduled anymore.",
    "on_its_way": "That announcement is already on its way to the speaker, so it can't be "
                  "changed now.",
    "already_over": "That announcement has already finished.",
    "unchanged": "That's what it already says.",
    "duplicate": "The same words are already waiting for that speaker.",
}
#: refusals of the words themselves (announce_now / announce_copy reasons)
_BAD_WORDS = "Those words can't be announced as they are: say them a little shorter and plainly."


def _quote(words: Any, n: int = 80) -> str:
    w = " ".join(str(words or "").split())
    if len(w) > n:
        w = w[:n - 1].rstrip() + "\u2026"
    return "\u201c" + w + "\u201d"


def announcement(oid: str, action: str, *, now: datetime | None, caller_is_admin: bool,
                 text: str | None = None, confirm: bool = False,
                 calendar_written: bool = False, scope: str | None = None,
                 new_start: str | None = None) -> dict[str, Any]:
    """Cancel, edit or move ONE announcement by its own id, in its own store.
    A Request Line one (waiting for the next song): anyone, as anyone may
    ask for one; it has no time to move. A calendar one: only on the
    designated announcements calendar (the integration's report, checked
    again by the integration at the write), by an administrator, after a
    confirmation; its answer carries the write for the integration to make.
    `scope` "series" changes a repeating one from this occurrence on;
    `new_start` (an ISO time with its offset) is where MOVE puts it."""
    import announcements as AN
    try:
        occ = AN.action_view(oid)
    except AN.StoreUnavailable:
        return _refuse("announcements_store_unavailable",
                       "I can't read the announcements right now, so nothing changed.")
    if action not in (CANCEL, EDIT, MOVE):
        return _refuse("not_offered", "An announcement can be changed or cancelled; nothing "
                       "changed.")
    if occ is None:
        return _refuse("no_such_entry", _WHY_NOT["no_such_announcement"])
    if occ["typed"] and occ.get("delivery") != AN.DELIVERY_NEXT:
        return _refuse("not_offered", "An Announce Now goes straight out; nothing changed.")
    if occ["typed"] and action == MOVE:
        return _refuse("not_offered", "That announcement waits for the next song, so it has no "
                       "time to move. Nothing changed.")
    why = AN.changeable(occ)
    if why:
        return _refuse(why, _WHY_NOT[why])
    words = None
    if action == EDIT:
        words, bad = AN.new_words(occ, text)
        if bad:
            return _refuse(bad, f"{_BAD_WORDS} Nothing changed.")
        if words == occ.get("payload") and occ["state"] == AN.SCHEDULED:
            return _refuse("unchanged", _WHY_NOT["unchanged"])
    if occ["typed"]:
        got = (AN.cancel_waiting(oid) if action == CANCEL
               else AN.edit_waiting(oid, words))
        return _store_answer(got, action, occ, words)
    # a calendar announcement
    writes = occ.get("calendar_write")
    if writes is None:
        return _refuse("calendar_read_only", "That announcement comes from one of your own "
                       "calendars, which ParlorWave only reads. Change it in that calendar; "
                       "nothing changed.")
    if not caller_is_admin:
        return _refuse("admin_required", "Changing the announcements calendar takes a Home "
                       "Assistant administrator. Nothing changed.")
    need = "delete" if action == CANCEL else "update"
    if not writes.get(need):
        return _refuse("calendar_not_writable", "The announcements calendar doesn't let "
                       f"ParlorWave {'remove' if action == CANCEL else 'change'} events, so "
                       "nothing changed. Change it in the calendar itself.")
    series = scope == "series" and occ.get("recurring") is True
    moved_to = None
    if action == MOVE:
        try:
            moved_to = datetime.fromisoformat(str(new_start))
        except (TypeError, ValueError):
            moved_to = None
        if moved_to is None or moved_to.tzinfo is None:
            return _refuse("not_offered", "I need the new time to move it to; nothing changed.")
        if now is not None and now.tzinfo is not None and moved_to <= now:
            return _refuse("time_passed", "That time has already passed, so nothing changed.")
        if _same_instant(occ.get("start"), moved_to):
            return _refuse("unchanged", "It's already at that time.")
    if calendar_written:
        got = (AN.cancel_waiting(oid) if action == CANCEL
               else AN.edit_waiting(oid, words))
        if got.get("reason") == "unchanged":
            got = {"ok": True, "payload": words, "was": occ.get("payload")}
        return _store_answer(got, action, occ, words, calendar=True)
    when = _clock(occ.get("start"))
    later = " and every one after it" if series else ""
    if action == CANCEL:
        said = (f"I'd remove the announcement {_quote(occ.get('payload'))}{when}{later} from "
                "the announcements calendar.")
    elif action == EDIT:
        said = (f"I'd change the announcement{when}{later} in the announcements calendar from "
                f"{_quote(occ.get('payload'))} to {_quote(words)}.")
    else:
        said = (f"I'd move the announcement {_quote(occ.get('payload'))}{when}{later} to "
                f"{_hm(moved_to)}{_day_note(occ.get('start'), moved_to)}.")
    if not confirm:
        return _answer(True, None, f"{said} Nothing changes until it is confirmed.",
                       proposal=True)
    write = {"op": {CANCEL: "delete", EDIT: "update", MOVE: "move"}[action],
             "entity_id": occ["source"], "start": occ.get("start"), "mode": occ.get("mode"),
             "payload": occ.get("payload"),
             "summary": AN.summary_for(occ.get("mode") or "", words) if words else None,
             "scope": "series" if series else "one", "action": action, "text": words}
    if action == MOVE or series:
        # the calendar is the record: the store follows at the sync the
        # integration runs right after the write
        write["new_start"] = moved_to.isoformat() if moved_to else None
        write["said"] = _done(action, occ, words, moved_to, series)
    else:
        write["entry_id"] = f"announcements:{oid}"
    return _refuse("calendar_write_unavailable",
                   "I couldn't change the announcements calendar from here, so nothing changed.",
                   calendar_write=write)


def _same_instant(start: Any, t: datetime) -> bool:
    try:
        return datetime.fromisoformat(str(start)) == t
    except (TypeError, ValueError):
        return False


def _day_note(start: Any, t: datetime) -> str:
    """" on Tuesday" when a move changes the day, else ""."""
    try:
        was = datetime.fromisoformat(str(start))
    except (TypeError, ValueError):
        return ""
    if was.astimezone(t.tzinfo).date() == t.date():
        return ""
    return " on " + t.strftime("%A")


def _done(action: str, occ: dict[str, Any], words: Any, moved_to: datetime | None,
          series: bool) -> str:
    what = _quote(occ.get("payload"))
    if action == CANCEL:
        return (f"Cancelled: {what} won't be announced{_clock(occ.get('start'))} any more."
                if series else f"Cancelled: {what} won't be announced.")
    if action == EDIT:
        return f"Changed. From now on it will say {_quote(words)}."
    later = ", and every one after it" if series else ""
    return (f"Moved: {what} now goes out at {_hm(moved_to)}"
            f"{_day_note(occ.get('start'), moved_to)}{later}.")


def _hm(t: datetime) -> str:
    return t.strftime("%I:%M %p").lstrip("0")


def _clock(start: Any) -> str:
    """" at 6:00 PM" from an announcement's start, or ""."""
    try:
        t = datetime.fromisoformat(str(start))
    except (TypeError, ValueError):
        return ""
    return " at " + t.strftime("%I:%M %p").lstrip("0")


def _store_answer(got: dict[str, Any], action: str, occ: dict[str, Any], words: Any,
                  calendar: bool = False) -> dict[str, Any]:
    if not got.get("ok"):
        why = str(got.get("reason") or "failed")
        return _refuse(why, _WHY_NOT.get(why) or f"{_BAD_WORDS} Nothing changed.")
    if action == CANCEL:
        gone = (" It is off the ParlorWave Announcements calendar too." if calendar else "")
        return _answer(True, None, f"Cancelled: {_quote(occ.get('payload'))} won't be "
                       f"announced.{gone}", stored=True)
    return _answer(True, None, f"Changed. It will say {_quote(got.get('payload') or words)}.",
                   stored=True)


def _mix(native: str, action: str, mix) -> dict[str, Any]:
    """The listener's own program on a queue: "<queue id>/<pref or request id>"."""
    import mix_program as MP
    queue_id, _, item = native.rpartition("/")
    if action != CANCEL:
        return _refuse("not_offered", "A temporary mix ends by itself or is cancelled; it has "
                       "no rest. Nothing changed.")
    if not queue_id or not item or mix is None:
        return _refuse("no_such_entry", "I can't tell which entry that is, so nothing changed.")
    out: list[tuple[str, str]] = []

    def _take(cur):
        if cur is None:
            return cur
        pref = cur.pref(item)
        if pref is not None:
            out.append(("pref", MP.describe(pref)))
            return cur.drop_pref(item)
        req = cur.request(item)
        if req is None:
            return cur
        if req.state != MP.WAITING:
            out.append(("queued", req.title or "that song"))
            return cur
        out.append(("request", req.title or "that song"))
        return cur.drop_request(item)
    mix.update(queue_id, _take)
    if not out:
        return _answer(True, "no_such_entry", "That one had already ended.")
    what, name = out[0]
    if what == "queued":
        return _refuse("already_queued", f"{name} is already lined up in the queue, so it will "
                       "still play. Nothing changed.")
    if what == "request":
        return _answer(True, None, f"Taken off the list: {name}.", stored=True)
    return _answer(True, None, f"Cancelled: {name}. The music goes back to normal for that.",
                   stored=True)
