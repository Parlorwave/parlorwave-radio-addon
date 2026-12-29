"""Seasonal Awareness V1 (Alpha 6): where the household sits in the calendar,
as one optional, grounded nod -- "a week until December 25th", "Halloween
evening", "the day after Thanksgiving", "clocks go back an hour tonight".

Governed by artifacts/alpha6-architecture-challenge-20261127/
SEASONAL-AWARENESS-DESIGN.md as refined by PRODUCT-DECISION-CLOSEOUT-
ADDENDUM-20261127.md (OD-A6-04), which governs where they differ.

THREE CLASSES OF EVIDENCE (OD-A6-04). A timezone is never taken as proof of
nationality, culture or observance:
  1  objective, everywhere: New Year's Eve and Day, Feb 29, the zone's OWN
     clock changes (from its offsets: a zone without DST never has one), and
     the equinoxes and solstices -- season words ("the longest day") only
     when the measured day length says so, otherwise neutral ("the June
     solstice"); equinoxes are always neutral (day length cannot tell the
     hemisphere then);
  2  widely known dates, framed as calendar markers or conditional
     greetings, never as the household's plans: December 25, October 31,
     February 14;
  3  country-specific civic days (Thanksgiving, the July 4 national day, Memorial,
     Labor and MLK Day, Mother's and Father's Day): ONLY when Home Assistant's
     configured country is "US" (`clock.country`), or the listener's own
     calendar carries that holiday as an all-day entry on its date. Otherwise
     silent.

FIVE STAGES, one candidate at a time, by precedence: the holiday itself >
its eve > the days after > a seasonal marker's own day > the run-up > a
quiet "coming up" bridge. Dayparts: 05-11 morning, 12-16 afternoon, 17-23
evening, 00-04 overnight; nothing counts down overnight, and only New Year's
Day speaks in its first hours.

NOT REPETITIVE. `eligible` is measured against what actually AIRED (the
service_presence ledger, completed and uncut breaks only): a floor between
airings and a cap per signature, so the same countdown is never said twice
in a row and most breaks of any day say nothing seasonal at all.

NOTHING PRESUMED. No meals, family, travel, gifts, parties, shopping or
religious observance -- only the date, the daypart and the count.

Pure: stdlib only, no clock and no I/O; every instant is passed in.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Iterable

import calendar_dates as CD

MORNING, AFTERNOON, EVENING, OVERNIGHT = "morning", "afternoon", "evening", "overnight"
ITSELF, EVE, POST, APPROACHING, HORIZON = (
    "holiday_itself", "holiday_eve", "post_holiday", "approaching", "next_opportunity")
UNIVERSAL, INCLUSIVE, CIVIC_US = 1, 2, 3


@dataclass(frozen=True)
class Observance:
    key: str
    label: str              # how it is said
    cls: int                # UNIVERSAL / INCLUSIVE / CIVIC_US
    tier: str               # major / civic / cultural / seasonal
    approach: int = 0       # days of run-up
    eve: str = ""           # "" none, "evening" (17-23), "day" (06-23)
    post: int = 0           # days after
    anchors: tuple[str, ...] = ()   # words that mean it was SAID
    calendar_names: tuple[str, ...] = ()  # how a holiday calendar names it


#: What means a clock change was SAID (Lab S6, Owner 12-01): phrases, never
#: the bare word -- "Seven on the clock" and the built-in host's own time
#: frames ("It's {t} on the clock as we roll into ...", "Checking the clock,
#: it's {t}") are not a reminder, and counting them spent one of the
#: reminder's two airings. Every station line about a clock change carries
#: one of these (the tests hold each line in every direction and size).
_CLOCK_CHANGE_ANCHORS: tuple[str, ...] = (
    "clocks go", "clocks went", "clocks have gone", "clocks going", "clocks will go",
    "clocks change", "clocks changed", "clocks changing", "clock change",
    "daylight saving", "daylight savings",
    # review MINOR (12-01): natural model wordings
    "clocks back", "clocks forward", "clocks ahead", "your clocks")

OBSERVANCES: tuple[Observance, ...] = (
    Observance("new_years_day", "New Year's Day", UNIVERSAL, "major", 0, "", 2,
               ("new year",)),
    Observance("new_years_eve", "New Year's Eve", UNIVERSAL, "major", 2, "", 0,
               ("new year", "year's end", "end of the year", "last day of the year")),
    Observance("leap_day", "February 29th", UNIVERSAL, "seasonal", 0, "", 0,
               ("february 29", "leap day", "leap year")),
    Observance("dst_spring", "the clock change", UNIVERSAL, "seasonal", 0, "evening", 1,
               _CLOCK_CHANGE_ANCHORS + ("hour of sleep", "spring forward")),
    Observance("dst_fall", "the clock change", UNIVERSAL, "seasonal", 0, "evening", 1,
               _CLOCK_CHANGE_ANCHORS + ("extra hour", "fall back")),
    Observance("march_equinox", "the March equinox", UNIVERSAL, "seasonal", 2, "", 1,
               ("equinox",)),
    Observance("june_solstice", "the June solstice", UNIVERSAL, "seasonal", 2, "", 1,
               ("solstice", "longest day", "shortest day")),
    Observance("september_equinox", "the September equinox", UNIVERSAL, "seasonal", 2, "", 1,
               ("equinox",)),
    Observance("december_solstice", "the December solstice", UNIVERSAL, "seasonal", 1, "", 0,
               ("solstice", "longest day", "shortest day")),
    Observance("valentines_day", "Valentine's Day", INCLUSIVE, "cultural", 2, "", 0,
               ("valentine", "february 14")),
    Observance("halloween", "Halloween", INCLUSIVE, "major", 5, "", 1,
               ("halloween", "october 31")),
    Observance("christmas", "Christmas", INCLUSIVE, "major", 23, "day", 3,
               ("christmas", "december 25")),
    Observance("thanksgiving", "Thanksgiving", CIVIC_US, "major", 5, "evening", 2,
               ("thanksgiving",), ("thanksgiving",)),
    Observance("independence_day", "the Fourth of July", CIVIC_US, "major", 3, "evening", 1,
               ("fourth of july", "independence day", "july 4"),
               ("independence day", "fourth of july")),
    Observance("memorial_day", "Memorial Day", CIVIC_US, "civic", 2, "", 1,
               ("memorial day",), ("memorial day",)),
    Observance("labor_day", "Labor Day", CIVIC_US, "civic", 2, "", 1,
               ("labor day",), ("labor day",)),
    Observance("mlk_day", "Martin Luther King Jr. Day", CIVIC_US, "civic", 0, "", 0,
               ("martin luther king", "mlk"), ("martin luther king", "mlk")),
    Observance("mothers_day", "Mother's Day", CIVIC_US, "cultural", 1, "", 0,
               ("mother's day", "mothers day"), ("mother's day", "mothers day")),
    Observance("fathers_day", "Father's Day", CIVIC_US, "cultural", 1, "", 0,
               ("father's day", "fathers day"), ("father's day", "fathers day")),
)
BY_KEY = {o.key: o for o in OBSERVANCES}

#: Precedence of the stages (lower first); a seasonal marker's own day sits
#: below a major holiday's eve and after-days.
_RANK = {(ITSELF, False): 1, EVE: 2, POST: 3, (ITSELF, True): 4, APPROACHING: 5, HORIZON: 6}
#: The clock-change reminder is ACTIONABLE, so it outranks every optional
#: greeting (Owner, 2026-11-28, Lab S4 / R-S6): on 2026-10-31 in the US it lost
#: to Halloween and never aired. It is offered only inside a break that happens
#: anyway, within its budget, and creates none (R-S8).
DST_REMINDER_RANK = 0
DST_KEYS = ("dst_spring", "dst_fall")


def required_reminder(moment: dict[str, Any] | None) -> bool:
    """Is `moment` the clock-change reminder of its evening ("the clocks go
    back an hour tonight")? Unlike every other moment it is not optional
    colour (Owner 11-28; Lab T-1, Owner 12-01): a Short break or a forecast
    in the same break does not withhold it, and the built-in host makes room
    for it inside the budget. Its eligibility (the floor, twice on its
    evening) is unchanged, and every other clock-change stage stays optional."""
    return bool(isinstance(moment, dict) and moment.get("key") in DST_KEYS
                and moment.get("stage") == EVE)


#: Eligibility, between CONFIRMED airings (never offers): the floor since the
#: same occasion last aired at this stage, and how often one signature may.
FLOORS_H = {APPROACHING: 6, EVE: 4, ITSELF: 3, POST: 8, HORIZON: 18}
CAPS = {APPROACHING: 2, EVE: 2, ITSELF: 1, POST: 1, HORIZON: 1}
CHRISTMAS_EVE_CAP = 3
#: A cramped break protects the music, the clock and the weather.
MIN_WORDS = 48
#: Day lengths that let the solstice name its season.
LONG_DAY_H, SHORT_DAY_H = 13.0, 11.0


def daypart(hour: int) -> str:
    if 5 <= hour <= 11:
        return MORNING
    if 12 <= hour <= 16:
        return AFTERNOON
    if 17 <= hour <= 23:
        return EVENING
    return OVERNIGHT


def _clock_changes(o: Observance, year: int, tz) -> list[CD.Transition]:
    """The zone's own real changes of this direction in `year`, at their
    actual instants (S1, R-S1): no list of countries or zones."""
    want = "spring" if o.key == "dst_spring" else "fall"
    return [tr for tr in CD.zone_transitions(year, tz) if tr.direction == want]


def _clock_stage(o: Observance, tr: CD.Transition, local: datetime) -> str | None:
    """The stage of one clock change at `local`, read against its INSTANT.

    Before it: the reminder, on the one evening the Owner's rule names (the
    last local evening that begins before the change; R-S2, R-S9), and on no
    other. After it: past tense only (R-S3); on that same evening after a late
    change (Easter Island 22:00) without "overnight" (R-S7); from the next
    morning as before; nothing in the small hours; then the day after."""
    today = local.date()
    if local < tr.instant:
        if today == tr.reminder_evening and local.time() >= CD.EVENING_STARTS:
            return EVE
        # the quiet "coming up" bridge, 5-10 days ahead, exactly as before
        delta = (tr.change_day - today).days
        if 5 <= delta <= 10:
            return HORIZON if 6 <= local.hour <= 22 else None
        return None
    if today == tr.reminder_evening:
        return ITSELF
    delta = (tr.change_day - today).days
    if delta == 0:
        return ITSELF if daypart(local.hour) != OVERNIGHT else None
    if -o.post <= delta <= -1:
        return POST if 6 <= local.hour <= 23 else None
    return None


#: How the size of a change is said: as it is, or not at all (R-S5).
_AMOUNT = {60: "an hour", 30: "half an hour", 120: "two hours"}


def clock_amount(minutes: Any) -> str:
    try:
        return _AMOUNT.get(int(minutes), "")
    except (TypeError, ValueError):
        return ""


def _clock_note(o: Observance, stage: str, minutes: int, same_evening: bool) -> str:
    way = "forward" if o.key == "dst_spring" else "back"
    amount = clock_amount(minutes)
    sized = f" {amount}" if amount else ""
    if stage == EVE:
        return f"the clocks go {way}{sized} tonight"
    if stage == ITSELF:
        if same_evening:
            return f"the clocks went {way}{sized} earlier this evening"
        return f"the clocks went {way}{sized} overnight"
    return f"the first days since the clocks went {way}"


def _event_date(o: Observance, year: int, tz) -> date | None:
    if o.key in DST_KEYS:
        found = _clock_changes(o, year, tz)
        return found[0].change_day if found else None
    if o.key in CD._SEASONS:
        # the astronomical instant, on the STATION'S calendar: the December
        # solstice is Dec 22 in Sydney some years, the June one Jun 20 in
        # the Americas in others
        inst = CD.season_instant(o.key, year)
        return inst.astimezone(tz).date() if inst is not None and tz is not None else \
            (inst.date() if inst is not None else None)
    return CD.holiday_date(o.key, year)


def _norm(s: Any) -> str:
    """Canonical words for matching anchors against spoken text: lower case,
    possessives and apostrophes dropped ("new year's eve" -> "new year eve",
    "valentine's" -> "valentine"), ordinal suffixes dropped ("29th" -> "29",
    "december 25th" -> "december 25") and the ordinal word fourth read as 4,
    so "July 4th", "July fourth" and "the Fourth of July" all meet one anchor."""
    out = str(s or "").lower().replace("\u2019", "'")
    out = re.sub(r"'s\b", "", out).replace("'", "")
    out = re.sub(r"\b(\d+)(?:st|nd|rd|th)\b", r"\1", out)
    out = re.sub(r"\bfourth\b", "4", out)
    out = re.sub(r"[^a-z0-9]+", " ", out).strip()
    return " " + out + " "


def _calendar_says(o: Observance, on: date, events: Iterable[dict[str, Any]] | None) -> bool:
    """The listener's own calendar names this holiday as an ALL-DAY entry on
    its date (a holiday calendar shared into Home Assistant)."""
    for ev in events or ():
        if not isinstance(ev, dict):
            continue
        start = str(ev.get("start") or "")
        if len(start) != 10 or start != on.isoformat():        # all-day: a bare date
            continue
        name = _norm(ev.get("summary"))
        if any(_norm(n).strip() in name for n in o.calendar_names):
            return True
    return False


def _allowed(o: Observance, on: date, country: str | None,
             events: Iterable[dict[str, Any]] | None) -> bool:
    if o.cls != CIVIC_US:
        return True
    return (country or "").upper() == "US" or _calendar_says(o, on, events)


def _stage(o: Observance, delta: int, hour: int, local: datetime) -> str | None:
    part = daypart(hour)
    seasonal = o.tier == "seasonal"
    if delta == 0:
        if part == OVERNIGHT:
            # only the new year speaks in its first hours (to 02:30)
            if o.key == "new_years_day" and (hour < 2 or (hour == 2 and local.minute < 30)):
                return ITSELF
            return None
        return ITSELF
    if delta == 1 and o.eve:
        start = 6 if o.eve == "day" else 17
        return EVE if hour >= start else None
    if -o.post <= delta <= -1:
        return POST if 6 <= hour <= 23 else None
    first = 2 if o.eve else 1
    if first <= delta <= o.approach:
        return APPROACHING if part != OVERNIGHT else None
    if (o.tier in ("major",) or seasonal) and 5 <= delta <= 10 and delta > o.approach:
        return HORIZON if 6 <= hour <= 22 else None
    return None


def day_length_h(clock: dict[str, Any] | None) -> float | None:
    """Hours of daylight from the published sun times (next_rising /
    next_setting), or None. Before sunrise both are today's; after it the
    sunrise is tomorrow's, and the day is what the night is not."""
    try:
        rise = datetime.fromisoformat(str((clock or {}).get("next_rising")))
        sett = datetime.fromisoformat(str((clock or {}).get("next_setting")))
    except (TypeError, ValueError):
        return None
    gap = (sett - rise).total_seconds() / 3600
    day = gap if gap > 0 else 24 + gap
    return round(day, 2) if 0 < day < 24 else None


def _solstice_words(o: Observance, hours: float | None) -> tuple[str, str]:
    """(label, season) for a solstice: the season only when the day length
    says it; else the neutral name."""
    if hours is not None and hours >= LONG_DAY_H:
        return "the longest day of the year", "summer"
    if hours is not None and hours <= SHORT_DAY_H:
        return "the shortest day of the year", "winter"
    return o.label, ""


_SMALL = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
          "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen",
          "seventeen", "eighteen", "nineteen", "twenty", "twenty-one", "twenty-two",
          "twenty-three")


def count_words(n: int) -> str:
    if n == 1:
        return "one day"
    if n == 7:
        return "a week"
    if n == 14:
        return "two weeks"
    return f"{_SMALL[n] if n < len(_SMALL) else n} days"


def _note(o: Observance, stage: str, part: str, days: int, label: str) -> str:
    # (clock changes are worded by _clock_note, from their real instant and size)
    if stage == ITSELF:
        if o.key == "new_years_day" and part == OVERNIGHT:
            return "just past midnight, the first hours of the new year"
        return f"{label}, {part}"
    if stage == EVE:
        return f"the night before {label}" if o.eve == "evening" else f"{label} Eve, {part}"
    if stage == POST:
        if o.key == "new_years_day":
            return "the second day of the new year" if days == 1 else "the first days of the new year"
        return f"the day after {label}" if days == 1 else f"a few days after {label}"
    if stage == APPROACHING:
        return f"{label} is tomorrow" if days == 1 else f"{count_words(days)} until {label}"
    return f"{label} is about {count_words(days)} away"


def resolve(local: datetime | None, *, country: str | None = None,
            daylight_hours: float | None = None,
            calendar_events: Iterable[dict[str, Any]] | None = None
            ) -> dict[str, Any] | None:
    """The one seasonal candidate for `local` (the station clock at the
    projected AIRTIME, timezone-aware), or None. Never raises."""
    try:
        if local is None or local.tzinfo is None:
            return None
        return _resolve(local, country, daylight_hours, list(calendar_events or ()))
    except Exception:  # noqa: BLE001 - seasonal colour never costs a break
        return None


def _resolve(local, country, daylight_hours, events):
    today = local.date()
    found = []
    for o in OBSERVANCES:
        for year in (today.year - 1, today.year, today.year + 1):
            if o.key in DST_KEYS:
                # every real change of this direction, staged by its instant
                for tr in _clock_changes(o, year, local.tzinfo):
                    stage = _clock_stage(o, tr, local)
                    if stage is None:
                        continue
                    on = tr.change_day
                    rank = DST_REMINDER_RANK if stage == EVE else (
                        _RANK[(ITSELF, True)] if stage == ITSELF else _RANK[stage])
                    found.append((rank, abs((on - today).days), o.key, o, on, stage,
                                  (on - today).days, tr))
                continue
            on = _event_date(o, year, local.tzinfo)
            if on is None:
                continue
            delta = (on - today).days
            if delta < -o.post or delta > max(o.approach, 10):
                continue
            stage = _stage(o, delta, local.hour, local)
            if stage is None or not _allowed(o, on, country, events):
                continue
            rank = _RANK[(stage, o.tier == "seasonal")] if stage == ITSELF else _RANK[stage]
            found.append((rank, abs(delta), o.key, o, on, stage, delta, None))
    if not found:
        return None
    found.sort(key=lambda x: (x[0], x[1], x[2]))
    _r, _a, _k, o, on, stage, delta, tr = found[0]
    part = daypart(local.hour)
    label, season = o.label, ""
    if o.key in ("june_solstice", "december_solstice"):
        label, season = _solstice_words(o, daylight_hours)
    days_until = delta if delta >= 0 else None
    days_since = -delta if delta < 0 else None
    extra: dict[str, Any] = {}
    if tr is not None:
        same_evening = stage == ITSELF and today == tr.reminder_evening
        if stage in (ITSELF, POST):              # it has happened: nothing is "until"
            days_until, days_since = None, max(0, -delta)
        note = (_note(o, stage, part, days_until or 0, label) if stage == HORIZON
                else _clock_note(o, stage, tr.minutes, same_evening))
        extra["clock_change"] = {
            "at": tr.instant.isoformat(), "minutes": tr.minutes,
            "evening": tr.reminder_evening.isoformat(),
            # the change falls in the small hours (after local midnight on the
            # old clock), so "overnight" is accurate before it as well
            "overnight": tr.old_local.date() == tr.change_day,
            "same_evening": same_evening}
    else:
        note = _note(o, stage, part, days_until or days_since or 0, label)
    tail = {ITSELF: part, EVE: "eve", POST: f"+{days_since}",
            APPROACHING: f"-{days_until}", HORIZON: f"-{days_until}"}[stage]
    return {
        "key": o.key, "occasion": label, "date": on.isoformat(), "stage": stage,
        "days_until": days_until, "days_since": days_since, "daypart": part,
        "class": o.cls, "tier": o.tier, "conditional": o.cls == INCLUSIVE,
        "season": season, "note": note,
        "anchors": list(o.anchors),
        "sig": f"seasonal:{o.key}:{on.isoformat()}:{stage}:{tail}",
        **extra,
    }


# --- eligibility against what actually aired ----------------------------------------------

def eligible(candidate: dict[str, Any] | None, history: Iterable[tuple[datetime, str]],
             at: datetime) -> bool:
    """May this break offer `candidate`? `history` is the ledger's
    [(aired_at, sig)] of confirmed airings; `at` is this break's airtime, on
    the same clock as the ledger. A floor since the same occasion last aired
    at this stage, and a cap on the exact signature (one countdown phrase,
    one daypart of a holiday, one day after)."""
    if not candidate:
        return False
    stage, sig = candidate.get("stage"), str(candidate.get("sig") or "")
    if stage not in FLOORS_H or not sig:
        return False
    prefix = ":".join(sig.split(":")[:4]) + ":"
    same_sig = 0
    for aired_at, s in history or ():
        s = str(s or "")
        if s == sig:
            same_sig += 1
        if s.startswith(prefix) and aired_at is not None:
            try:
                if (at - aired_at).total_seconds() < FLOORS_H[stage] * 3600:
                    return False
            except TypeError:
                return False
    cap = CHRISTMAS_EVE_CAP if (candidate.get("key") == "christmas" and stage == EVE) \
        else CAPS[stage]
    return same_sig < cap


# --- was it said? -------------------------------------------------------------------------

def _masked(text: str, masks: Iterable[str]) -> str:
    out = " " + str(text or "") + " "
    for m in sorted({str(x) for x in masks if x and len(str(x).strip()) >= 2},
                    key=len, reverse=True):
        out = re.sub(r"(?i)(?<![\w'])" + re.escape(m) + r"(?![\w'])", " ", out)
    return out


def spoken(text: str, candidate: dict[str, Any] | None, masks: Iterable[str] = ()) -> bool:
    """Did `text` mention THIS occasion? Song titles, artists, albums and
    the station name are masked first, whole-word, so introducing a song
    called "Last Christmas" or "New Year's Day" is not a seasonal airing."""
    try:
        if not candidate or not text:
            return False
        low = _norm(_masked(text, masks))
        return any(_norm(a).strip() and f" {_norm(a).strip()} " in low
                   for a in candidate.get("anchors") or ())
    except Exception:  # noqa: BLE001
        return False


#: Holiday words SAID AS TODAY'S -- a greeting, "it's X", "X here/today/
#: tonight", a countdown, the clocks changing. With no moment supplied (or
#: about another occasion than the one supplied) such a claim cannot be
#: grounded. A holiday merely named in passing ("recorded on Christmas Eve
#: 1954") is not a claim and is never refused.
_TODAY = re.compile(
    r"(?i)\b(?:merry\s+christmas|happy\s+(?:holidays|new\s+year|thanksgiving|halloween|"
    r"valentine'?s(?:\s+day)?|easter|(?:fourth|4th)(?:\s+of\s+july)?|independence\s+day|"
    r"mother'?s\s+day|father'?s\s+day|labor\s+day|memorial\s+day|solstice)"
    r"|(?:it'?s|it\s+is|on\s+this|this)\s+(?:christmas|thanksgiving|halloween|new\s+year'?s|"
    r"valentine'?s|independence|the\s+(?:fourth|4th)|the\s+(?:longest|shortest)\s+day)"
    r"|(?:christmas|thanksgiving|halloween|new\s+year'?s)\s+(?:eve\s+|day\s+)?(?:morning|"
    r"afternoon|evening|night)?\s*(?:here|today|tonight)"
    r"|\b(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|a)\s+"
    r"(?:days?|weeks?)\s+(?:until|till|to|before)\s+(?:christmas|thanksgiving|halloween"
    r"|new\s+year|valentine)"
    r"|clocks?\s+(?:(?:have|had|will)\s+)?(?:just\s+)?(?:go|goes|went|gone|going|spring|fall)"
    r"\s+(?:forward|back))")
#: A household's plans: never supplied, never said.
_PLANS = re.compile(
    r"(?i)\b(?:your|the\s+family'?s?|the\s+kids'?)\s+(?:family\s+)?(?:holiday\s+)?(?:dinner|"
    r"feast|turkey|meal|party|parties|guests|gifts?|presents?|stockings?|travel|trip|flight|"
    r"shopping|celebration|gathering|costume|trick[\s-]or[\s-]treat\w*|church\s+service)\b"
    r"|\b(?:wrapping|opening)\s+(?:the\s+|your\s+)?(?:gifts?|presents?)\b"
    r"|\b(?:carving|cooking|roasting)\s+(?:the|your)\s+(?:turkey|ham|roast)\b")
_NUM_UNTIL = re.compile(
    r"(?i)\b(\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|"
    r"fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty(?:[-\s](?:one|two|three))?|a)\s+"
    r"(days?|weeks?)\s+(?:until|till|to|before|out\s+from)\s+(?P<what>[a-z' .]{3,40})")
_N = {w: i for i, w in enumerate(_SMALL)}
_N.update({"a": 1})


def anchors_of(moment: dict[str, Any] | None) -> list[str]:
    """The words that mean `moment`'s occasion: its own anchors, or -- for a
    packet that carries only the occasion's name -- the anchors of the
    observance so named, plus the name itself."""
    if not moment:
        return []
    if moment.get("anchors"):
        return list(moment["anchors"])
    name = str(moment.get("occasion") or "")
    out = [name] if name else []
    for o in OBSERVANCES:
        if o.label.lower() == name.lower() or name.lower() in (
                "the longest day of the year", "the shortest day of the year") and \
                o.key.endswith("solstice"):
            out += list(o.anchors)
    return out


def _count(n_raw: str) -> int | None:
    n_raw = n_raw.lower().replace(" ", "-")
    if n_raw.isdigit():
        return int(n_raw)
    return _N.get(n_raw)


def claim_problem(text: str, candidate: dict[str, Any] | None,
                  masks: Iterable[str] = ()) -> str | None:
    """'<kind>:<words>' when a writer's text makes a seasonal claim the
    station cannot ground, else None.

    A holiday said as TODAY's (a greeting, "it's ...", a countdown, the clocks
    changing) about any occasion OTHER than the supplied moment (or with no
    moment at all); a countdown to the supplied occasion that contradicts its
    day count; a household plan ("your family dinner", "wrapping the
    presents"). Supplied names are masked first."""
    try:
        if not text:
            return None
        t = _masked(text, masks)
        own = [_norm(a).strip() for a in anchors_of(candidate)]
        for m in _TODAY.finditer(t):
            # the claim and the rest of ITS sentence ("it's the Fourth" + "of July")
            said = _norm(m.group(0) + re.split(r"[.!?;]", t[m.end():m.end() + 30])[0])
            if own and any(a and f" {a} " in said for a in own):
                continue                       # about the supplied occasion
            if candidate and ("clock" in " ".join(own)) and "clock" in said:
                continue
            return f"ungrounded_seasonal:{m.group(0).lower().strip()}"
        if not candidate:
            return None
        m = _PLANS.search(t)
        if m:
            return f"presumed_plans:{m.group(0).lower()}"
        days = candidate.get("days_until")
        for m in _NUM_UNTIL.finditer(t):
            if not any(a and f" {a} " in _norm(m.group("what"))[:40] for a in own):
                continue                       # a countdown to something else
            n = _count(m.group(1))
            if n is None:
                continue
            unit = m.group(2).lower()
            said = n * (7 if unit.startswith("week") else 1)
            if days is None or abs(said - days) > (1 if unit.startswith("week") else 0):
                return f"wrong_countdown:{m.group(0).lower().strip()}"
        return None
    except Exception:  # noqa: BLE001
        return None

# --- the floor's words ----------------------------------------------------------------------
# One short opener, about the calendar moment only. Inclusive dates are
# greeted conditionally; nothing is assumed about the household.

def _cap(s: str) -> str:
    return s[:1].upper() + s[1:] if s else s


def _lines(m: dict[str, Any]) -> list[tuple[str, str]]:
    key, stage, part = m.get("key"), m.get("stage"), m.get("daypart")
    label, n_until, n_since = m.get("occasion") or "", m.get("days_until"), m.get("days_since")
    cond = bool(m.get("conditional"))
    if key in DST_KEYS:
        way = "forward" if key == "dst_spring" else "back"
        cc = m.get("clock_change") or {}
        amount = clock_amount(cc.get("minutes", 60))
        sized = f" {amount}" if amount else ""
        if stage == EVE:
            out = [("sz.dst.eve.1", f"A reminder: the clocks go {way}{sized} tonight.")]
            if cc.get("overnight", True):        # "overnight" only for a change in the small hours
                out.append(("sz.dst.eve.2", f"Clocks go {way}{sized} overnight, for what it's worth."))
            return out
        if stage == ITSELF and cc.get("same_evening"):
            # just after a late-evening change: accurate and natural, never "overnight" (R-S7)
            return [("sz.dst.just.1", f"The clocks went {way}{sized} earlier this evening."),
                    ("sz.dst.just.2", f"The clocks have gone {way}{sized} this evening.")]
        return {ITSELF: [("sz.dst.day.1", f"The clocks went {way}{sized} overnight."),
                         ("sz.dst.day.2", f"First {part} since the clocks went {way}.")],
                POST: [("sz.dst.post.1", f"Still settling in since the clocks went {way}.")]
                }.get(stage, [])
    if stage == APPROACHING:
        if n_until == 1:
            return [("sz.app.1d.1", f"{_cap(label)} is tomorrow."),
                    ("sz.app.1d.2", f"One more day until {label}.")]
        cw = count_words(int(n_until or 0))
        return [("sz.app.1", f"{_cap(cw)} until {label}."),
                ("sz.app.2", f"{_cap(label)} is {cw} away now."),
                ("sz.app.3", f"{_cap(cw)} out from {label}.")]
    if stage == HORIZON:
        return [("sz.hz.1", f"{_cap(label)} is about {count_words(int(n_until or 0))} away."),
                ("sz.hz.2", f"On the horizon: {label}, about {count_words(int(n_until or 0))} out.")]
    if stage == EVE:
        if key == "christmas":
            return [("sz.eve.xmas.1", f"Christmas Eve {part} here."),
                    ("sz.eve.xmas.2", "It's Christmas Eve.")]
        return [("sz.eve.1", f"The night before {label}."),
                ("sz.eve.2", f"{_cap(label)} is tomorrow; this is the night before.")]
    if stage == POST:
        if key == "new_years_day":
            return [("sz.post.ny.1", _cap(m.get("note") or "") + "."),
                    ("sz.post.ny.2", "A couple of days into the new year now.")]
        if n_since == 1:
            return [("sz.post.1", f"The day after {label}."),
                    ("sz.post.2", f"{_cap(label)} was yesterday.")]
        return [("sz.post.3", f"A few days on from {label}.")]
    if stage == ITSELF:
        if key == "new_years_day" and part == OVERNIGHT:
            return [("sz.ny.mid.1", "Just past midnight, and officially into the new year."),
                    ("sz.ny.mid.2", "A few minutes into the new year.")]
        if key == "new_years_day":
            return [("sz.ny.1", f"New Year's Day {part}."),
                    ("sz.ny.2", "Happy New Year.")]
        if key == "new_years_eve":
            return [("sz.nye.1", f"New Year's Eve {part}."),
                    ("sz.nye.2", "The last day of the year.")]
        if key in ("june_solstice", "december_solstice"):
            if m.get("season"):
                return [("sz.sol.1", f"{_cap(label)} today."),
                        ("sz.sol.2", f"Today is {label}.")]
            return [("sz.sol.n.1", f"{_cap(label)} today.")]
        if key in ("march_equinox", "september_equinox"):
            return [("sz.eq.1", f"{_cap(label)} today, day and night about even.")]
        if key == "leap_day":
            return [("sz.leap.1", "February 29th today, a date that only turns up every four years.")]
        if cond:
            greet = {"christmas": "Merry Christmas", "halloween": "Happy Halloween",
                     "valentines_day": "Happy Valentine's Day"}.get(key, f"Happy {label}")
            return [("sz.cond.1", f"{greet}, if you're celebrating."),
                    ("sz.cond.2", f"{_cap(label)} {part}, for those marking it.")]
        return [("sz.day.1", f"{_cap(label)} {part} here."),
                ("sz.day.2", f"It's {label}.")]
    return []


def floor_line(moment: dict[str, Any] | None, *, avoid: Iterable[str] = ()
               ) -> tuple[str, str] | None:
    """(template_id, sentence) for the deterministic host, or None. Entered
    at a point drawn from the moment's signature; templates in `avoid`
    (recently aired) are stepped over while another is left."""
    try:
        if not moment:
            return None
        pool = [x for x in _lines(moment) if x[1].strip(" .")]
        if not pool:
            return None
        import hashlib
        start = int(hashlib.sha256(str(moment.get("sig")).encode()).hexdigest()[:8], 16) % len(pool)
        order = pool[start:] + pool[:start]
        skip = set(avoid or ())
        return next((x for x in order if x[0] not in skip), order[0])
    except Exception:  # noqa: BLE001
        return None
