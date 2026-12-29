"""When the clock, the weather and the light are DUE on air.

A real station reads the time constantly and the weather occasionally.
A single cooldown for all three service concepts -- one cadence-derived
window (15-45 min) keyed on a signature whose "material change" for the
clock is the daypart -- would withhold the clock for the whole window once
a time check aired, and then offer it only as optional background. Time
and weather do not share a cadence here:

  station time   due on every ordinary music break unless a truthful clock
                 ACTUALLY AIRED within the last 4:30 -- on any programme
                 element, a news intro's clock included; and the news
                 intro omits ITS clock under the same gap, so no two
                 clock announcements from any ParlorWave element land closer
                 than 4:30 apart
  weather        due 15 minutes after weather ACTUALLY AIRED, or at once on
                 a material change (the existing service signature:
                 temperature bucket, condition, high value/state, low
                 state); withheld in between, and OVERDUE at 30 minutes,
                 which is the ceiling the station may not quietly exceed
  daylight       optional seasoning: withheld while unchanged inside the
                 cadence window, flagged worth a mention when the phase
                 has changed since it was last mentioned, never required

The ledger is the existing dj_breaks telemetry -- `clock_aired` (the
supplied clock the final text stated) and `service_aired` (what the
listener heard, not what was offered) -- read newest-first. No new table, no
state file. Offering a fact never starts its interval; only airing it does,
and a failed or rejected break aired nothing.

Every gap is measured between AIRTIMES: from the air_start of the break
that spoke the fact to the instant THIS break's words will be heard. The
ledger stamps are air times, so the reference must be one too -- a break
renders up to RENDER_LEAD_S (~2.5 min) before it airs, and measuring to
the render instant understates every gap by that lead: a break that airs
4:45 after a clock is only about 2:15 past it when it renders, and would
be withheld for a gap it does not have.
The projected airtime is what the caller already computed to write the
clock itself; when there is no trustworthy projection the render instant
is the honest fallback (and the clock is usually absent anyway, since
service_facts omits it without an airtime).
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger("musicbrain")

# 4:30, not 5:00: ordinary breaks a song or so apart often fall at 4:30-4:59,
# and the product wants the clock on the
# vast majority of music breaks. A repeat inside 4:30 is still a repeat.
TIME_MIN_GAP_S = 4 * 60 + 30
# WEATHER IS PROGRAMMING, NOT COLOUR. The reading is not said again sooner
# than 30 minutes after the last one (Owner 11-28, R1: a floor, unless the
# reading changed materially or a significant forecast rides the break),
# and 45 is the station's own ceiling: past it the station has quietly
# stopped doing one of its jobs, so an overdue weather line is required
# REGARDLESS of the word budget (see `due`). Between 30 and 45 the budget
# gate below still applies -- a cramped break may reasonably wait for a
# roomier one. The ceiling is the product's, not a requirement: R1 sets no
# compulsory upper interval (the Lab reports the longest gap, report-only).
WEATHER_MIN_GAP_S = 30 * 60
WEATHER_MAX_GAP_S = 45 * 60
# Below this writer budget a due weather line stays optional: a coherent
# music handoff outranks utility material, and the clock (a few words) is
# the cheaper element to keep required. Overridden by `weather_overdue`.
SALIENT_MIN_WORDS = 45
_LEDGER_ROWS = 40
#: How far the (bucketed) temperature must move before weather is news again
#: inside WEATHER_MIN_GAP_S. The signature quantizes to 3 F buckets
#: (dj_context._TEMP_BUCKET), so ONE bucket is a reading that crossed a
#: bucket edge -- a one-degree change was enough. Two buckets is a real move.
WEATHER_MATERIAL_TEMP_STEP = 6


def material_weather_change(last_sig: str | None, sig: str | None) -> bool:
    """Has the weather changed enough to be worth saying again before the
    minimum gap is up?

    WEATHER CADENCE IS STABLE. Any difference in the signature
    used to re-open the topic and make it REQUIRED: a reading that crossed
    one bucket edge made the station say the weather twice in four minutes,
    again and again inside the 15-minute gap, and writer drafts that
    skipped the repeat were thrown away for it. Material now
    means the CONDITION changed (sunny -> rainy, which carries the
    precipitation state) or the temperature moved by
    WEATHER_MATERIAL_TEMP_STEP or more. A forecast high revision or the
    high/low narrative state advancing is not news; it waits for the gap.

    Signature: "temp|condition|high|high_state|low_state"
    (dj_context._service_signatures). An unreadable shape keeps the old
    rule (any difference), so nothing goes quiet on a format change."""
    if last_sig is None or sig is None or last_sig == sig:
        return False
    a, b = str(last_sig).split("|"), str(sig).split("|")
    if len(a) != 5 or len(b) != 5:
        return True
    if a[1] != b[1]:
        return True
    try:
        return abs(int(a[0]) - int(b[0])) >= WEATHER_MATERIAL_TEMP_STEP
    except ValueError:
        # a reading that came or went ('?') is not a change in the weather
        return False

# --- the forecast (Weather Intelligence V1) ----------------------------------
# The forecast is its own topic with its own memory: the current reading
# keeps its 15/30-minute cadence above, and a forecast opportunity rides a
# weather break only when it is worth saying AGAIN, judged against what the
# listener actually heard (service_aired["weather_forecast"], recorded from
# the final text):
#
#   FORECAST_MIN_GAP_S      no second forecast within 45 minutes of the last
#                           one -- a floor, not a repeat timer;
#   PRECIP_REPEAT_S         the SAME unchanged precipitation item (an onset,
#                           a change of kind, a clearing) again after 4 h
#                           (Owner 11-28, R2), but for one approach mention;
#   ACTIONABLE_REPEAT_S     the SAME other actionable item (a sharp drop, a
#                           notable tomorrow) again after 2 h;
#   ROUTINE_REPEAT_S        the same routine item (today's high, tonight's
#                           low, an ordinary tomorrow) again after 4 h, and a
#                           high or low never twice in one period of the day
#                           (R6, `editorial_period`);
#   FORECAST_CHANGE_MIN_GAP_S  a SIGNIFICANT change (a new, likely onset or a
#                           sharp drop within 6 h, a chance that became
#                           likely, an onset that moved earlier) is eligible
#                           at once and may make the weather due early --
#                           but never within 10 minutes of the last weather.
#
# Nothing here forces weather into a break: an opportunity only rides a
# break whose weather is due, except the significant change, which is the
# one thing worth an early reading. A full two-part outlook airs at most
# once a morning and once an evening, on a roomy break, and draws only on
# items that are eligible in their own right (R7): an outlook is never a
# way round an item's floor.
FORECAST_MIN_GAP_S = 45 * 60
FORECAST_CHANGE_MIN_GAP_S = 10 * 60
PRECIP_REPEAT_S = 4 * 3600
ACTIONABLE_REPEAT_S = 2 * 3600
ROUTINE_REPEAT_S = 4 * 3600
#: the precipitation items: their floor is PRECIP_REPEAT_S
PRECIP_KINDS = ("onset", "turn", "clearing")
#: the routine figures said at most once per period of the day (R6)
ONCE_PER_PERIOD_KINDS = ("high", "low")
FORECAST_LEDGER_ROWS = 300
FORECAST_LOOKBACK_S = 12 * 3600
# The repeat intervals above are eligibility FLOORS, never a schedule
# (WX-D2; Lab 11-28, reel R12: an unchanged "rain this evening" aired at 8,
# 10, 12, 14, 16 and 17). Once the SAME item has aired STALE_AFTER_AIRINGS
# times inside the lookback with nothing new, it rests STALE_REPEAT_S --
# unless its event is APPROACHING: inside APPROACH_WINDOW_S of the onset,
# turn or clearing, and not said since that window opened. That repeat has
# something new to tell ("soon"), and it still waits APPROACH_MIN_GAP_S
# after the item's last airing. Morning and evening outlooks keep their
# own once-a-day marker, and since 11-28 (R7) they are held by every one
# of these rules: an outlook is built only from items eligible on their own.
STALE_AFTER_AIRINGS = 2
STALE_REPEAT_S = 6 * 3600
APPROACH_WINDOW_S = 2 * 3600
APPROACH_MIN_GAP_S = 60 * 60
#: A routine figure must move this far (F; C scaled) to be news again.
ROUTINE_MATERIAL_DEG_F = 4.0
TOMORROW_MATERIAL_DEG_F = 5.0


def topic_of(sig: str) -> str:
    head = str(sig or "").split(":")
    if head and head[0] in ("onset", "turn", "clearing") and len(head) > 1:
        return f"{head[0]}:{head[1]}"
    return head[0] if head else ""


def _period_rank(label: str) -> tuple[str, int]:
    return (label[:10], "MAEN".find(label[10:11] or "?"))


#: The Owner's editorial periods of the day (11-28, W-1), station-local:
#: morning 05-12, afternoon 12-17, evening 17-22, overnight 22-05 (labelled
#: by the evening it began). Editorial periods, not announcement schedules:
#: nothing here obliges a break or a mention. R6 rests on them.
def editorial_period(local: datetime) -> str:
    h, day = local.hour, local.date()
    if h < 5:
        return f"{(day - timedelta(days=1)).isoformat()}:overnight"
    if h < 12:
        return f"{day.isoformat()}:morning"
    if h < 17:
        return f"{day.isoformat()}:afternoon"
    if h < 22:
        return f"{day.isoformat()}:evening"
    return f"{day.isoformat()}:overnight"


def _local(ts: datetime, tz: Any) -> datetime | None:
    """A ledger stamp or the service clock (naive UTC) in the station's
    zone, or None when the zone is unknown."""
    if tz is None:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(tz)


#: R18 thresholds for a drop (the Lab's proposal of 11-28, adopted): its fall
#: ending this much earlier, or its low this much colder, is a material change.
DROP_EARLIER_S = 90 * 60
DROP_COLDER_F = 5.0


def _event_hour(parts: list[str]) -> datetime | None:
    """The event hour a drop signature carries in its fourth field, or None."""
    try:
        return datetime.strptime(parts[3], "%Y-%m-%dT%H")
    except (IndexError, ValueError):
        return None


#: R18 threshold for the timing of precipitation (the Owner's decision of
#: 11-29, the Lab's proposal for WXA-EI7): an onset, turn or clearing that
#: moves this much EARLIER is a material change, measured on the event's own
#: time -- never on the part of the day it falls in.
PRECIP_EARLIER_S = 90 * 60


def _event_minute(parts: list[str]) -> datetime | None:
    """The event's instant an hourly precipitation signature carries in its
    last field (weather_outlook.event_time, UTC 'YYYY-MM-DDTHHMMZ'), aware,
    or None: an older signature, or a twice-daily period, which has no time
    of its own. UTC, so a move is measured in real minutes across a clock
    change."""
    last = parts[-1] if parts else ""
    if len(last) != 16 or not last.endswith("Z"):
        return None
    try:
        return datetime.strptime(last, "%Y-%m-%dT%H%MZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _num_field(parts: list[str], i: int) -> float | None:
    try:
        return float(parts[i])
    except (IndexError, ValueError):
        return None


def forecast_material(prev_sig: str, sig: str, unit: str | None = None
                      ) -> tuple[bool, bool]:
    """(material, significant-if-near) between the last AIRED signature of a
    topic and the current one. Material: a listener would hear something
    new. A revision that only moves a figure by a degree or two, an onset
    that slipped LATER or came less than 90 minutes earlier, or a likely
    that became a chance is not."""
    import weather_outlook
    if prev_sig == sig:
        return False, False
    a, b = str(prev_sig).split(":"), str(sig).split(":")
    kind = b[0] if b else ""
    if kind in ("onset", "turn", "clearing"):
        # W7 (Owner 11-30, B): an earlier END of the rain is news, but it is
        # OFFERED, never owed -- it rides with the next ordinary weather
        # mention and never brings the weather forward on its own. So a
        # clearing's revision is material at most, never significant. An
        # earlier START (onset, turn) stays owed.
        owed = kind != "clearing"
        if len(a) < 3 or len(b) < 3:
            return True, owed
        # The event's own time decides (Owner 11-29): PRECIP_EARLIER_S or more
        # earlier is material; a smaller move either way is not, whatever
        # part-of-day line it crosses (WXA-EI7: 17:00 -> 16:00 -> 17:00 is one
        # event). Later is not material: no obligation, and the superseded
        # timing is never said again. A signature without a time (older, or
        # twice-daily) keeps the part-of-day rule.
        ta, tb = _event_minute(a), _event_minute(b)
        if ta is not None and tb is not None:
            earlier = (ta - tb).total_seconds() >= PRECIP_EARLIER_S
        else:
            earlier = _period_rank(b[2]) < _period_rank(a[2])
        upgrade = (len(a) > 3 and len(b) > 3 and a[3] == "chance"
                   and b[3] == "likely")
        if a[1] != b[1] and not (kind == "clearing"
                                  and _wet_as(a[1]) & _wet_as(b[1])):
            return True, owed
        return (earlier or upgrade), (earlier or upgrade) and owed
    if kind == "drop":
        # ONE PHYSICAL EVENT, ONE OBLIGATION (Owner 11-28, R18). The
        # signature is where the sharp fall ends, its own figure and hour
        # (weather_outlook._drop_candidate: 'drop:<label>:<F>:<YYYY-MM-DDTHH>'),
        # so an unrevised drop keeps it as the hours pass and time advancing
        # never creates an obligation. A revision is material -- and
        # significant -- only when it is worse news: the fall ends
        # DROP_EARLIER_S or more earlier, or its low is DROP_COLDER_F (5 F /
        # 3 C) or more colder, measured on the event's own figures, never on a
        # rounded bucket. Warmer, later, or a smaller move is not: the item
        # says its current figure on its next ordinary airing.
        if len(a) < 3 or len(b) < 3:
            return True, True
        ta, tb = _event_hour(a), _event_hour(b)
        if ta is not None and tb is not None:
            earlier = (ta - tb).total_seconds() >= DROP_EARLIER_S
        elif a[1][:10] != b[1][:10]:
            return True, True                # an older signature: another day
        else:
            earlier = _period_rank(b[1]) < _period_rank(a[1])
        x, y = _num_field(a, 2), _num_field(b, 2)
        colder = (x is not None and y is not None
                  and (x - y) >= weather_outlook.scale(DROP_COLDER_F, unit))
        return earlier or colder, earlier or colder
    if kind in ("high", "low"):
        if a[1:2] != b[1:2]:
            return True, False               # another day / night
        x, y = _num_field(a, 2), _num_field(b, 2)
        if x is None or y is None:
            return True, False
        step = weather_outlook.scale(
            5.0 if kind == "drop" else ROUTINE_MATERIAL_DEG_F, unit)
        return abs(x - y) >= step, kind == "drop" and abs(x - y) >= step
    if kind == "tomorrow":
        if a[1:2] != b[1:2]:
            return True, False
        x, y = _num_field(a, 2), _num_field(b, 2)
        moved = (x is None or y is None or abs(x - y) >= weather_outlook.scale(
            TOMORROW_MATERIAL_DEG_F, unit))
        return (moved or a[3:] != b[3:]), False
    return True, False


def _forecast_memory(history: list[tuple[datetime, list[str]]]
                     ) -> tuple[dict[str, datetime], dict[str, tuple[datetime, str]],
                                set[str], dict[str, int], dict[str, int]]:
    """(last airing per signature, last airing per topic, full-outlook
    markers, airings per signature, airings per topic) inside the history
    given -- the caller bounds it to FORECAST_LOOKBACK_S."""
    aired_at: dict[str, datetime] = {}
    topics: dict[str, tuple[datetime, str]] = {}
    fulls: set[str] = set()
    sig_n: dict[str, int] = {}
    topic_n: dict[str, int] = {}
    for ts, sigs in history:                       # newest first
        for sg in sigs:
            if sg.startswith("full:"):
                fulls.add(sg)
                continue
            aired_at.setdefault(sg, ts)
            topics.setdefault(topic_of(sg), (ts, sg))
            sig_n[sg] = sig_n.get(sg, 0) + 1
            topic_n[topic_of(sg)] = topic_n.get(topic_of(sg), 0) + 1
    return aired_at, topics, fulls, sig_n, topic_n


def _utc(dt: datetime) -> datetime:
    """The service clock and the ledger are naive UTC; forecast rows carry
    their zone."""
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _wet_as(family: str | None) -> set[str]:
    """The families one precipitation family is the same weather as
    (weather_outlook.wet_as)."""
    import weather_outlook
    return weather_outlook.wet_as(family)


def _observations(readings: Any, wet: Any) -> list[tuple[datetime, str, bool]]:
    """Where precipitation was seen, newest first: (ts, family, a bare
    condition?). The model's record at every break (the ledger's `wet`:
    weather_outlook.wet_now, precipitation falling in the hour the forecast
    gave it, whether or not anything aired) -- and the aired readings whose condition was
    precipitation, which may be drizzle ahead of the forecast band. Dry
    thunder is not rain."""
    import weather_outlook
    out = []
    for ts, fam in wet or ():
        if ts is not None and fam:
            out.append((_utc(ts), str(fam), False))
    for ts, wsig in readings or ():
        parts = str(wsig or "").split("|")
        fam = weather_outlook.WET_CONDITIONS.get(parts[1] if len(parts) > 1 else "")
        if ts is not None and fam:
            out.append((_utc(ts), fam, True))
    out.sort(key=lambda x: x[0], reverse=True)
    return out


def _rain_came(observations: Any, family: str | None,
               rows: list[tuple[datetime, Any, str]]) -> datetime | None:
    """When the rain last CAME for an event of `family`: the newest
    observation of overlapping precipitation that is the model's record of
    it falling in the hour the forecast gave it -- or a bare rainy reading at or
    after the time named by the topic's last airing before it (`rows`:
    oldest first, (ts, named instant, signature)); a reading before that is
    drizzle ahead of the event (fourth review, E1). None when it has not
    come."""
    want = _wet_as(family)
    for ts, fam, bare in observations or ():
        if not (_wet_as(fam) & want):
            continue
        if not bare:
            return ts
        before = [r for r in rows if r[0] < ts]
        named = before[-1][1] if before else None
        if named is None or ts >= named:
            return ts
    return None


def _topic_rows(history: list[tuple[datetime, list[str]]], topic: Any
                ) -> list[tuple[datetime, Any, str]]:
    rows = []                                      # oldest first
    for ts, sigs in reversed(history):
        for sg in sigs:
            if ts is not None and topic_of(sg) == topic:
                rows.append((_utc(ts), _event_minute(str(sg).split(":")), str(sg)))
    return rows


def _approach_spent(history: list[tuple[datetime, list[str]]],
                    cand: dict[str, Any], observations: Any = (),
                    at: datetime | None = None) -> bool:
    """True when this rain event's ONE approach mention is already spent
    (Owner 11-30): the topic aired in this event since the candidate's own
    window opened, or an airing of this event WAS an approach mention --
    not news against the airing before it, and said inside the two hours
    before the time it named. News (a first airing, a move 90 minutes or
    more earlier, an upgrade) is not one, wherever it falls.

    The current event is the topic's airings since the rain last CAME
    (_rain_came, from `observations`: the model's record at every break and
    the aired readings). A forecast that only slips -- later, more than 2 h,
    again; or drops out and returns -- with no rain come stays one event
    with one approach (decision 3). Rain that came ends it, so a genuine
    second shower has its own approach (third review, D1).

    `history` is the whole ledger (newest first), so the oldest airing of
    the lookback is still judged against the one before it; with `at`, only
    airings of the FORECAST_LOOKBACK_S before it can have spent the
    approach. Never raises."""
    import weather_outlook
    try:
        when = weather_outlook._aware(cand.get("at"))
        if when is None:
            return False
        window = timedelta(seconds=APPROACH_WINDOW_S)
        rows = _topic_rows(history, cand.get("topic"))
        seen = _rain_came(observations, cand.get("family"), rows)
        if rows and rows[-1][0] >= when - window and (seen is None or rows[-1][0] > seen):
            return True                            # said in this event's window
        horizon = (_utc(at) - timedelta(seconds=FORECAST_LOOKBACK_S)
                   if at is not None else None)
        for i in range(1, len(rows)):
            ts, named_at, sg = rows[i]
            if seen is not None and ts <= seen:
                continue                           # an earlier event
            if horizon is not None and ts < horizon:
                continue                           # beyond the memory
            if (named_at is not None and ts >= named_at - window
                    and not forecast_material(rows[i - 1][2], sg)[0]):
                return True
        return False
    except Exception:  # noqa: BLE001 - a comparison problem is "spent"
        return True


def _earlier_event(history: list[tuple[datetime, list[str]]],
                   cand: dict[str, Any], observations: Any,
                   last: datetime | None) -> bool:
    """True when the topic's last airing (`last`) belongs to an EARLIER
    event: the rain came after it. Never raises."""
    try:
        seen = _rain_came(observations, cand.get("family"),
                          _topic_rows(history, cand.get("topic")))
        return seen is not None and last is not None and _utc(last) <= seen
    except Exception:  # noqa: BLE001
        return False


def _approaching(cand: dict[str, Any], at: datetime,
                 last: datetime | None, spent: bool = False,
                 earlier_event: bool = False) -> bool:
    """True when the candidate's event (an onset, turn or clearing with a
    known time) is inside APPROACH_WINDOW_S and the item has not aired
    since that window opened: the one repeat that tells the listener
    something new. The window is the candidate's own: two hours before the
    time the forecast now gives, never before an earlier time (Owner 11-30:
    no approach mention about four hours before the rain). `spent` is
    _approach_spent's answer for the event. The base's "not said since the
    window opened" holds here as on the base, lifted only when the last
    airing belongs to an earlier event -- the rain came after it
    (`earlier_event`; fourth review, E1). Never raises."""
    import weather_outlook
    try:
        # R5 (Owner 11-28): the exception is for APPROACHING precipitation
        # -- an onset, or a change of kind (WXA-U09) -- never for its end: a
        # clearing keeps its four-hour floor (day simulation S-H, 11-28).
        if cand.get("kind") not in ("onset", "turn") or last is None or spent:
            return False
        when = weather_outlook._aware(cand.get("at"))
        if when is None:
            return False
        opens = when - timedelta(seconds=APPROACH_WINDOW_S)
        return opens <= _utc(at) < when and (earlier_event or _utc(last) < opens)
    except Exception:  # noqa: BLE001 - a comparison problem is "not approaching"
        return False


def _repeat_rule(cand: dict[str, Any], at: datetime, last: datetime,
                 n_aired: int, floor_open: bool,
                 spent: bool = False,
                 earlier_event: bool = False) -> tuple[bool, bool, str]:
    """(eligible, eligible on the base interval alone, status) for an item
    that already aired (the same signature, or a revision too small to be
    news). The base interval is the FLOOR; an item said STALE_AFTER_AIRINGS
    times rests longer unless it is approaching."""
    if cand.get("kind") in PRECIP_KINDS:
        wait = PRECIP_REPEAT_S
    else:
        wait = ACTIONABLE_REPEAT_S if cand["actionable"] else ROUTINE_REPEAT_S
    since = _elapsed(at, last) or 0
    base_ok = floor_open and since >= wait
    if _approaching(cand, at, last, spent, earlier_event):
        ok = floor_open and since >= APPROACH_MIN_GAP_S
        return ok, base_ok, ("approaching" if ok else "rested")
    if n_aired >= STALE_AFTER_AIRINGS:
        ok = floor_open and since >= max(wait, STALE_REPEAT_S)
        return ok, base_ok, ("repeat_ok" if ok else "stale_rested")
    return base_ok, base_ok, ("repeat_ok" if base_ok else "rested")


def select_forecast(model: dict[str, Any] | None, state: dict[str, Any],
                    at: datetime, max_words: int | None = None
                    ) -> dict[str, Any] | None:
    """The forecast opportunity this break may carry, or None (the reason is
    in the returned dict's absence; see forecast_decision for diagnostics)."""
    return forecast_decision(model, state, at, max_words).get("pick")


def forecast_decision(model: dict[str, Any] | None, state: dict[str, Any],
                      at: datetime, max_words: int | None = None
                      ) -> dict[str, Any]:
    """{pick, reason, considered[]}: the editorial decision, explained.
    Pure apart from reading `state` (the ledger)."""
    import weather_outlook
    out: dict[str, Any] = {"pick": None, "reason": "no_forecast",
                           "considered": []}
    if not model or not model.get("candidates"):
        out["reason"] = (model or {}).get("reason") or "no_forecast"
        if out["reason"] == "ok":
            out["reason"] = "nothing_worth_saying"
        return out
    unit = model.get("unit") if model.get("unit_known") else None
    history = [(ts, sigs) for ts, sigs in (state.get("forecast") or [])
               if ts is not None and (_elapsed(at, ts) or 0) <= FORECAST_LOOKBACK_S]
    aired_at, topics, fulls, sig_n, topic_n = _forecast_memory(history)
    observations = _observations(
        [(ts, w) for ts, w in (state.get("readings") or [])
         if ts is not None and (_elapsed(at, ts) or 0) <= FORECAST_LOOKBACK_S],
        [(ts, f) for ts, f in (state.get("wet") or [])
         if ts is not None and (_elapsed(at, ts) or 0) <= FORECAST_LOOKBACK_S]
        + ([(at, model["wet_now"])] if model.get("wet_now") else []))
    ledger_all = [(ts, sigs) for ts, sigs in (state.get("forecast") or [])
                  if ts is not None and (_elapsed(at, ts) or 0) >= 0]
    since_any = _elapsed(at, history[0][0]) if history else None
    floor_open = since_any is None or since_any >= FORECAST_MIN_GAP_S
    local = weather_outlook._aware(model.get("local"))
    tz = local.tzinfo if local is not None else None
    at_local = _local(at, tz)
    eligible: list[dict[str, Any]] = []
    for c in model["candidates"]:
        rec = {"sig": c["sig"], "priority": c["priority"]}
        sig_t = aired_at.get(c["sig"])
        same = [c["topic"]]
        if c.get("kind") == "clearing":
            # D2 (third review): the end of the rain is one item whatever
            # the condition word says now -- a clearing is judged against
            # the last airing of ANY clearing whose families overlap
            # (rainy -> pouring is still rain), so W7 holds: it is never
            # new, significant and owed again because the word flipped.
            want = _wet_as(c.get("family"))
            same = [t for t in topics if t.startswith("clearing:")
                    and _wet_as(t.split(":", 1)[1]) & want] or same
        aired_same = [topics[t] for t in same if t in topics]
        prev = max(aired_same, key=lambda x: x[0]) if aired_same else None
        if c.get("kind") in PRECIP_KINDS and prev is not None:
            # ONE EVENT (Owner 11-29/11-30): an onset, turn or clearing is
            # its topic (kind and family), whatever part of the day, chance
            # or likely, or minute its signature carries. It is judged
            # against the topic's LAST airing -- what the listener last
            # heard -- and its floors and stale rest run from that airing,
            # never from an older airing of the same signature. Its one
            # approach mention: _approach_spent.
            sig_t = None
        significant = False
        prior = 0
        last_repeat = None             # the airing a repeat is measured from
        if sig_t is not None:
            prior = sig_n.get(c["sig"], 0)
            ok, _base, rec["status"] = _repeat_rule(c, at, sig_t, prior,
                                                    floor_open)
            last_repeat = sig_t
        elif prev is not None:
            material, sig_near = forecast_material(prev[1], c["sig"], unit)
            significant = bool(material and sig_near and c.get("near")
                               and c["actionable"])
            if material:
                ok = floor_open or significant
                rec["status"] = "changed" if ok else "changed_floor"
            else:
                prior = sum(topic_n.get(t, 0) for t in same)
                spent = (c.get("kind") in PRECIP_KINDS
                         and _approach_spent(ledger_all, c, observations, at))
                earlier = (c.get("kind") in PRECIP_KINDS
                           and _earlier_event(ledger_all, c, observations, prev[0]))
                ok, _base, status = _repeat_rule(c, at, prev[0], prior,
                                                 floor_open, spent, earlier)
                if prev[1] != c["sig"]:
                    status = {"repeat_ok": "revision_ok",
                              "rested": "revision_rested"}.get(status, status)
                rec["status"] = status
                last_repeat = prev[0]
        else:
            significant = bool(c.get("near") and c["actionable"]
                               and (c["kind"] != "onset"
                                    or c.get("certainty") == "likely"))
            ok = floor_open or significant
            rec["status"] = "new" if ok else "new_floor"
        # R6 (Owner 11-28): the same high or low -- unchanged, or revised too
        # little to be news -- is said at most once in a period of the day.
        # A material revision is news and is judged as such above.
        if (ok and last_repeat is not None and at_local is not None
                and c.get("kind") in ONCE_PER_PERIOD_KINDS):
            then = _local(last_repeat, tz)
            if then is not None and editorial_period(then) == editorial_period(at_local):
                ok = False
                rec["status"] = "period_rested"
        rec["significant"] = significant
        if prior:
            rec["aired_before"] = prior
        out["considered"].append(rec)
        if ok:
            eligible.append(dict(c, significant=significant, prior=prior))
    room = max_words is None or int(max_words) >= weather_outlook.FULL_MIN_WORDS
    if local is not None and room and floor_open:
        # R7 (Owner 11-28): an outlook draws only on items that are eligible
        # in their own right -- every floor, rest and period rule above --
        # never on the strength of one fresh item carrying a rested one.
        ok_sigs = {e["sig"] for e in eligible}
        full = weather_outlook.full_outlook(
            [c for c in model["candidates"] if c["sig"] in ok_sigs], local)
        if full is not None:
            kind, items = full
            marker = f"full:{kind.split('_', 1)[1]}:{local.date().isoformat()}"
            if marker not in fulls:
                sig_flags = {e["sig"]: e.get("significant") for e in eligible}
                out["pick"] = {
                    "kind": kind, "items": items, "full_sig": marker,
                    "say": weather_outlook.join_full(items[0], items[1]),
                    "tail": "", "variants": [],
                    "significant": any(sig_flags.get(i["sig"]) for i in items)}
                out["reason"] = kind
                return out
    if not eligible:
        out["reason"] = "rested"
        return out
    best = eligible[0]
    out["pick"] = {"kind": "concise", "items": [best], "full_sig": None,
                   "say": best["say"], "tail": best.get("tail") or "",
                   "variants": list(best.get("variants") or [best["say"]]),
                   "significant": bool(best.get("significant")),
                   "prior": int(best.get("prior") or 0)}
    out["reason"] = "concise"
    return out


#: R17 / E-2 (Owner 11-28): a callback to an earlier broadcast needs that
#: item aired in the CURRENT station session, and recently: within this window
#: (provisional; the topic is still fresh). Older airings still hold the
#: repeat floors, but no longer license "as we said earlier".
CALLBACK_FRESH_S = 6 * 3600

#: How each precipitation family may be referred to again: "rain and snow"
#: is both, heavy rain is rain (the guard's own families, smart_dj._FX_FAMILIES).
_REFER_AS = {"heavy_rain": ("rain",), "mix": ("mix", "rain", "snow")}


def _sig_families(sig: str) -> tuple[str, set[str]]:
    """(kind, the precipitation families it said) for one aired signature."""
    parts = str(sig or "").split(":")
    kind = parts[0] if parts else ""
    fams: set[str] = set()
    if kind in ("onset", "clearing") and len(parts) > 1:
        fams.add(parts[1])
    elif kind == "turn" and len(parts) > 1:
        fams.update(parts[1].split(">"))
    elif kind == "tomorrow" and len(parts) > 4 and parts[4] not in ("", "-"):
        fams.add(parts[3])
    out: set[str] = set()
    for f in fams:
        out.update(_REFER_AS.get(f, (f,)))
    return kind, out


def forecast_record(state: dict[str, Any], model: dict[str, Any] | None,
                    at: datetime) -> dict[str, Any]:
    """What this station's own record shows, for the weather guard only
    (R16, R17; smart_dj.weather_forecast_problem). Never model material: the
    packet carries it under a validator-only key.

      aired_kinds / aired_families  every forecast item that reached the air
          in THIS station session (the ledger's `session_id`), in a
          completed, uncut break, within CALLBACK_FRESH_S -- the ledger's
          own reading of dj_breaks (state = 'completed', no coverage
          verdict, service_aired.weather_forecast). A failed, cut or
          queued-but-unplayed break, another station's queue, an EARLIER
          session on the same speaker (Owner E-2, 11-28), an item older than
          the freshness window, an unknown session or an unreadable record
          shows nothing, so a reference to it is refused: it fails safe.
      forecast_families  the precipitation the CURRENT forecast still holds
          (every candidate, chosen or not) -- what a withdrawal must not
          contradict.
      clearing  the precipitation families the supplied rows show ending."""
    session = str(state.get("session_id") or "")
    history = [(ts, sigs) for ts, row_session, sigs in (state.get("forecast_sessions") or [])
               if session and row_session == session and ts is not None
               and 0 <= (_elapsed(at, ts) or 0) <= CALLBACK_FRESH_S]
    kinds: set[str] = set()
    fams: set[str] = set()
    for _ts, sigs in history:
        for sg in sigs:
            if str(sg).startswith("full:"):
                continue
            k, f = _sig_families(sg)
            if k:
                kinds.add(k)
                fams |= f
    now_fams: set[str] = set()
    clearing: set[str] = set()
    for c in (model or {}).get("candidates") or []:
        fam = c.get("family")
        if not fam:
            continue
        refer = set(_REFER_AS.get(fam, (fam,)))
        if c.get("kind") == "clearing":
            clearing |= refer
        else:
            now_fams |= refer
    return {"aired_kinds": sorted(kinds), "aired_families": sorted(fams),
            "forecast_families": sorted(now_fams), "clearing": sorted(clearing)}


def _offer_forecast(service: dict[str, Any], pick: dict[str, Any]) -> str:
    """Write the chosen opportunity into the service facts; return its
    signature for the ledger (narrowed later to what actually aired)."""
    import weather_outlook
    items = pick["items"]
    certainty = next((i.get("certainty") for i in items
                      if i.get("certainty")), "") or ""
    # A repeat is worded differently from the airing before it, and the
    # lifestyle remark rotates and then rests: the writers' own variety
    # memory is only the last few breaks, and a forecast repeats hours
    # apart (Lab R12: the same sentence and the same remark at 10 and 12).
    prior = int(pick.get("prior") or 0)
    say = pick["say"]
    variants = list(pick.get("variants") or [])
    if pick["kind"] == "concise" and prior and len(variants) > 1:
        k = prior % len(variants)
        variants = variants[k:] + variants[:k]
        say = variants[0]
    service["weather_outlook"] = say
    service["weather_outlook_kind"] = pick["kind"]
    if pick.get("tail") and not prior:
        service["weather_outlook_tail"] = pick["tail"]
    if variants:
        service["weather_outlook_variants"] = variants[:3]
    remark = ""
    if prior < STALE_AFTER_AIRINGS:
        for i in items:
            remark = weather_outlook.remark_for(i, prior)
            if remark:
                break
    if remark:
        service["weather_remark"] = remark
    service["weather_forecast"] = {
        "say": say, "kind": pick["kind"], "certainty": certainty,
        "full_sig": pick.get("full_sig"),
        "items": [{k: i.get(k) for k in ("kind", "sig", "family", "certainty",
                                         "window", "values", "say", "shift")}
                  for i in items]}
    sigs = [i["sig"] for i in items]
    if pick.get("full_sig"):
        sigs.insert(0, pick["full_sig"])
    return "+".join(sigs)


_CLOCK_RE = re.compile(r"\b\d{1,2}:\d{2}\s*[AP]M\b")
_NEWS_INTRO = "news_intro"


def _stamp(tel: dict[str, Any], updated: str | None) -> datetime | None:
    raw = tel.get("air_start") or updated
    try:
        ts = datetime.fromisoformat(raw) if raw else None
    except (TypeError, ValueError):
        return None
    if ts is not None and ts.tzinfo is not None:
        ts = ts.replace(tzinfo=None)
    return ts


#: How many seasonal airings the ledger reads back (newest first).
SEASONAL_LEDGER_ROWS = 200


def ledger(queue_id: str | None = None, db_path=None,
           session_id: str | None = None) -> dict[str, Any]:
    """Newest ACTUAL airing of each concept on this queue, from completed
    dj_breaks telemetry: {clock_at, weather_at, weather_sig, daylight_at,
    daylight_sig}. A break with a `coverage` verdict (cut short, or
    interrupted and not resumed where it was) is not evidence of anything. Any failure yields an empty ledger, which makes every
    concept due -- an extra time check is the safe direction.

    `forecast` is this QUEUE's forecast memory (the repeat floors: a listener
    on that speaker heard it, whatever the session). `forecast_sessions`
    holds the same airings with the station session each aired in, and
    `session_id` the session asking: references to an earlier broadcast are
    judged on the current session only (Owner E-2, 11-28;
    `forecast_record`). `readings` is this queue's aired weather readings,
    newest first, (ts, signature), and `wet` the model's record of
    precipitation falling at every break, aired or not, (ts, family):
    whether the rain CAME (_rain_came)."""
    out: dict[str, Any] = {"clock_at": None, "weather_at": None,
                           "weather_sig": None, "daylight_at": None,
                           "daylight_sig": None, "forecast": [], "seasonal": [],
                           "forecast_sessions": [], "readings": [], "wet": [],
                           "session_id": str(session_id or "")}
    try:
        import dj_engine
        c = dj_engine._connect(db_path)
        try:
            rows = c.execute(
                "SELECT telemetry, spoken_text, updated_at FROM dj_breaks "
                "WHERE state = 'completed'"
                + (" AND queue_id = ?" if queue_id else "")
                + " ORDER BY rowid DESC LIMIT ?",
                ((queue_id, _LEDGER_ROWS) if queue_id
                 else (_LEDGER_ROWS,))).fetchall()
            # The forecast's memory reaches further back than the 40 rows
            # above (a routine item rests for hours): only rows that
            # recorded one are read, newest first, bounded.
            fx_rows = c.execute(
                "SELECT telemetry, updated_at, session_id FROM dj_breaks "
                "WHERE state = 'completed' AND telemetry LIKE ?"
                + (" AND queue_id = ?" if queue_id else "")
                + " ORDER BY rowid DESC LIMIT ?",
                (('%"weather_forecast"%', queue_id, FORECAST_LEDGER_ROWS)
                 if queue_id else ('%"weather_forecast"%',
                                   FORECAST_LEDGER_ROWS))).fetchall()
            # Seasonal Awareness: every confirmed seasonal airing of the last
            # rows that recorded one (the floors reach back at most 18 h;
            # the caps count the same signature, which carries its date)
            sz_rows = c.execute(
                "SELECT telemetry, updated_at FROM dj_breaks "
                "WHERE state = 'completed' AND telemetry LIKE ?"
                + (" AND queue_id = ?" if queue_id else "")
                + " ORDER BY rowid DESC LIMIT ?",
                (('%"seasonal"%', queue_id, SEASONAL_LEDGER_ROWS)
                 if queue_id else ('%"seasonal"%', SEASONAL_LEDGER_ROWS))).fetchall()
            # The aired weather readings, as far back: whether the rain
            # CAME (_rain_came) -- a condition change airs a reading at once.
            wx_rows = c.execute(
                "SELECT telemetry, updated_at FROM dj_breaks "
                "WHERE state = 'completed' AND telemetry LIKE ?"
                + (" AND queue_id = ?" if queue_id else "")
                + " ORDER BY rowid DESC LIMIT ?",
                (('%"weather"%', queue_id, FORECAST_LEDGER_ROWS)
                 if queue_id else ('%"weather"%', FORECAST_LEDGER_ROWS))).fetchall()
            # The model's own record of precipitation falling, from EVERY
            # break that recorded one, aired or not (dj_engine notes it as
            # soon as the weather policy has run).
            wet_rows = c.execute(
                "SELECT telemetry, updated_at FROM dj_breaks "
                "WHERE telemetry LIKE ?"
                + (" AND queue_id = ?" if queue_id else "")
                + " ORDER BY rowid DESC LIMIT ?",
                (('%"wx_wet"%', queue_id, FORECAST_LEDGER_ROWS)
                 if queue_id else ('%"wx_wet"%', FORECAST_LEDGER_ROWS))).fetchall()
        finally:
            c.close()
        for tel_json, updated in sz_rows:
            try:
                tel = json.loads(tel_json or "{}")
            except Exception:  # noqa: BLE001
                continue
            if (tel.get("coverage") or {}).get("verdict"):
                continue
            sig = (tel.get("service_aired") or {}).get("seasonal")
            ts = _stamp(tel, updated)
            if sig and ts is not None:
                out["seasonal"].append((ts, str(sig)))
        for tel_json, updated in wet_rows:
            try:
                tel = json.loads(tel_json or "{}")
            except Exception:  # noqa: BLE001
                continue
            fam = tel.get("wx_wet")
            ts = _stamp(tel, updated)
            if fam and ts is not None:
                out["wet"].append((ts, str(fam)))
        for tel_json, updated in wx_rows:
            try:
                tel = json.loads(tel_json or "{}")
            except Exception:  # noqa: BLE001
                continue
            if (tel.get("coverage") or {}).get("verdict"):
                continue
            wsig = (tel.get("service_aired") or {}).get("weather")
            ts = _stamp(tel, updated)
            if wsig and ts is not None:
                out["readings"].append((ts, str(wsig)))
        for tel_json, updated, row_session in fx_rows:
            try:
                tel = json.loads(tel_json or "{}")
            except Exception:  # noqa: BLE001
                continue
            if (tel.get("coverage") or {}).get("verdict"):
                continue
            sig = (tel.get("service_aired") or {}).get("weather_forecast")
            ts = _stamp(tel, updated)
            if sig and ts is not None:
                sigs = [x for x in str(sig).split("+") if x]
                out["forecast"].append((ts, sigs))
                out["forecast_sessions"].append((ts, str(row_session or ""), sigs))
        for tel_json, spoken, updated in rows:
            try:
                tel = json.loads(tel_json or "{}")
            except Exception:  # noqa: BLE001
                continue
            ts = _stamp(tel, updated)
            if ts is None:
                continue
            if (tel.get("coverage") or {}).get("verdict"):
                # cut short or interrupted and resumed elsewhere: nothing
                # it said counts as heard (dj_engine._note_coverage)
                continue
            if out["clock_at"] is None and _clock_aired(tel, spoken):
                out["clock_at"] = ts
            aired = tel.get("service_aired") or {}
            if out["weather_at"] is None and aired.get("weather"):
                out["weather_at"], out["weather_sig"] = ts, aired["weather"]
            if out["daylight_at"] is None and aired.get("daylight"):
                out["daylight_at"] = ts
                out["daylight_sig"] = aired["daylight"]
    except Exception:  # noqa: BLE001
        logger.debug("service presence ledger unavailable", exc_info=True)
    return out


def _clock_aired(tel: dict[str, Any], spoken: str | None) -> bool:
    """A clock the listener really heard: the recorded supplied clock, or a
    news intro's template clock (deterministic text, aired verbatim)."""
    if tel.get("clock_aired"):
        return True
    return (tel.get("purpose") == _NEWS_INTRO
            and bool(_CLOCK_RE.search(spoken or "")))


def clock_suppressed(at: datetime, queue_id: str | None = None,
                     db_path=None) -> bool:
    """True when a truthful clock aired on this queue inside the gap -- the
    station-wide invariant for elements that carry their own clock (the
    news intro).

    `at` is the instant this element's words will be HEARD (the projected
    airtime), never the render instant: the ledger holds air times, so the
    gap is air-to-air. Never raises: an unreadable ledger suppresses
    nothing."""
    try:
        since = _elapsed(at, ledger(queue_id, db_path).get("clock_at"))
        return since is not None and since < TIME_MIN_GAP_S
    except Exception:  # noqa: BLE001
        return False


def _elapsed(now: datetime, then: datetime | None) -> float | None:
    if then is None:
        return None
    return (now - then).total_seconds()


def apply(service: dict[str, Any], state: dict[str, Any], at: datetime,
          daylight_window_s: int, max_words: int | None = None
          ) -> dict[str, str]:
    """Decide presence for this break. Mutates `service` in place: a concept
    that is not due is REMOVED (never offered, so it cannot air and cannot
    be recorded); a due concept stays and is flagged (station_time_due,
    weather_due, daylight_salient) for the prompt. Returns concept ->
    signature for what remains offered, for the caller to reconcile against
    what was actually spoken.

    `at` is the instant these words will be HEARD -- the projected airtime
    the caller already used to write the clock -- so every gap is measured
    air-to-air against the ledger's air_start stamps. Callers with no
    trustworthy projection pass their render instant, which only shortens
    the measured gap and therefore only withholds."""
    import dj_context
    sig = service.pop("service_sig", None) or {}
    model = service.pop(dj_context.OUTLOOK_MODEL_KEY, None)
    offered: dict[str, str] = {}
    keys = dj_context._SERVICE_CONCEPT_KEYS
    pick = None
    if model and "current_weather" in service:
        try:
            pick = select_forecast(model, state, at, max_words)
        except Exception:  # noqa: BLE001 - the reading still airs
            logger.warning("forecast selection failed (current weather only)",
                           exc_info=True)
            pick = None

    if "station_time" in service:
        since = _elapsed(at, state.get("clock_at"))
        if since is not None and since < TIME_MIN_GAP_S:
            for k in keys["station_time"]:
                service.pop(k, None)
        else:
            service["station_time_due"] = True
            offered["station_time"] = sig.get("station_time") or "clock"

    if "current_weather" in service:
        wsig = sig.get("weather") or "?"
        last_sig = state.get("weather_sig")
        changed = (last_sig is not None
                   and material_weather_change(last_sig, wsig))
        since = _elapsed(at, state.get("weather_at"))
        # A significant forecast change is the one forecast that may bring
        # the reading forward -- never inside the anti-chatter floor.
        forecast_due = bool(pick and pick.get("significant") and (
            since is None or since >= FORECAST_CHANGE_MIN_GAP_S))
        if since is None or changed or since >= WEATHER_MIN_GAP_S or forecast_due:
            service["weather_due"] = True
            if changed:
                service["weather_changed"] = True
            if since is not None and since >= WEATHER_MAX_GAP_S:
                # Past the ceiling: this one outranks the budget gate.
                service["weather_overdue"] = True
            offered["weather"] = wsig
            # The guard's own reading of what aired (R16, R17): never the
            # writer's -- it travels under a validator-only packet key.
            try:
                service["weather_forecast_record"] = forecast_record(
                    state, model, at)
            except Exception:  # noqa: BLE001 - no record: references refused
                logger.debug("forecast record unavailable", exc_info=True)
            if pick is not None:
                if pick.get("significant"):
                    service["forecast_changed"] = True
                    # WX-D4: a SIGNIFICANT development selected for this
                    # break is a hosting obligation, not optional colour --
                    # above all when it brought the weather forward. The
                    # station completes a draft that skipped it, from the
                    # supplied wording (required_hosting.FORECAST). Only an
                    # AIRED forecast enters the ledger, so a break that
                    # fails, or airs without it, leaves it owed.
                    service["forecast_owed"] = True
                    # ... and it outranks the word-budget gate exactly as an
                    # overdue reading does: below SALIENT_MIN_WORDS the
                    # reading was optional, and the built-in host says a
                    # forecast only with its reading, so a cramped break
                    # dropped both -- while a seasonal nod or a request line
                    # still fitted (Alpha 6 trial, 11-28). `due` is the only
                    # reader of this flag.
                    service["weather_overdue"] = True
                offered["weather_forecast"] = _offer_forecast(service, pick)
        else:
            for k in keys["weather"]:
                service.pop(k, None)

    if dj_context.SEASONAL_KEY in service:
        moment = service[dj_context.SEASONAL_KEY]
        if _seasonal_keeps(moment, state, at, max_words, offered, service):
            offered["seasonal"] = str(moment.get("sig"))
        else:
            service.pop(dj_context.SEASONAL_KEY, None)

    if "daylight_line" in service:
        dsig = sig.get("daylight") or "?"
        last_sig = state.get("daylight_sig")
        changed = last_sig is not None and dsig != last_sig
        since = _elapsed(at, state.get("daylight_at"))
        if changed:
            service["daylight_salient"] = True
            offered["daylight"] = dsig
        elif since is not None and since < daylight_window_s:
            for k in keys["daylight"]:
                service.pop(k, None)
        else:
            offered["daylight"] = dsig
    return offered


def _seasonal_keeps(moment: dict[str, Any], state: dict[str, Any], at: datetime,
                    max_words: int | None, offered: dict[str, str],
                    service: dict[str, Any]) -> bool:
    """Seasonal Awareness is optional colour, never an obligation: kept only
    when the break has room (seasonal_context.MIN_WORDS), no weather
    forecast already takes the extra clause, and seasonal_context.eligible
    says it has not aired too recently (confirmed airings only).

    The one exception is the clock-change reminder on its evening
    (seasonal_context.required_reminder; Owner 11-28, Lab T-1): it is
    offered in a Short break and beside a forecast as well, so neither can
    withhold it all evening. Its own eligibility (the floor, twice on its
    evening) still applies, and the built-in host fits it inside the budget
    or leaves it for the next break (deterministic_writer._with_seasonal)."""
    try:
        import seasonal_context
        if not seasonal_context.required_reminder(moment):
            if max_words is not None and max_words < seasonal_context.MIN_WORDS:
                return False
            if "weather_forecast" in offered or service.get("forecast_changed"):
                return False
        return seasonal_context.eligible(moment, state.get("seasonal") or [], at)
    except Exception:  # noqa: BLE001
        logger.warning("seasonal decision failed (nothing seasonal)", exc_info=True)
        return False


def due(context: dict[str, Any] | None, max_words: int | None = None
        ) -> list[str]:
    """The concepts this break is REQUIRED to state, after the word-budget
    policy: the clock whenever it is due; weather when the writer has room
    for it beside a coherent handoff, OR whenever weather is overdue past
    WEATHER_MAX_GAP_S, where room stops being the deciding question."""
    ctx = context or {}
    out: list[str] = []
    if ctx.get("station_time_due") and ctx.get("station_time"):
        out.append("station_time")
    if ctx.get("weather_due") and ctx.get("current_weather"):
        roomy = max_words is None or int(max_words) >= SALIENT_MIN_WORDS
        if roomy or ctx.get("weather_overdue") or ctx.get("required_hosting_only"):
            out.append("weather")
    return out


def omitted(text: str, context: dict[str, Any] | None,
            max_words: int | None = None) -> list[str]:
    """Which required concepts the text failed to state, judged by the same
    spoken-fact detectors the airing ledger uses -- a fabricated clock is
    an omission, not a time check."""
    import dj_context
    import required_hosting
    ctx = context or {}
    # the DJ's own words: a riding announcement read word for word states
    # neither the station's clock nor its weather
    text = required_hosting.dj_own_text(text, ctx)
    heard = dj_context.spoken_service_concepts(text, ctx)
    out = []
    for concept in due(ctx, max_words):
        if concept == "station_time":
            if not dj_context.spoken_clock(text, ctx):
                out.append(concept)
        elif concept not in heard:
            out.append(concept)
    return out


def repair_instruction(missing: list[str], context: dict[str, Any] | None
                       ) -> str:
    """One compact line appended to the SAME prompt for the single repair
    rerender. Adds no facts beyond the listed ones."""
    ctx = context or {}
    parts = []
    if "station_time" in missing:
        forms = ctx.get("station_time_forms") or []
        alt = (" (or " + " / ".join(f"'{f}'" for f in forms) + ")"
               if forms else "")
        parts.append(f"state the local time once, as listed: "
                     f"'{ctx.get('station_time')}'{alt}")
    if "weather" in missing:
        parts.append("give the listed current_weather once, briefly, with "
                     "its numbers and tense exactly as listed")
    if not parts:
        return ""
    return ("\n\nYour previous draft left out required station service. "
            "Keep the same handoff and, in the same short break, "
            + "; and ".join(parts) + ". Nothing else changes.")
