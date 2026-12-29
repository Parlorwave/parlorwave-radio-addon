"""Weather Intelligence V1: what the weather is GOING to do, and which part
of it is worth a listener's ear at this break.

weather_context decides what is true NOW (the reading, the high's tense,
the actual overnight minimum, the light). This module decides what is
COMING, from the same Home Assistant snapshot, and turns it into a short
list of grounded editorial OPPORTUNITIES -- "rain is on the way tonight",
"down to around 33 overnight", "cooler tomorrow, with a high around 42".
Which opportunity (if any) airs is decided by service_presence against
what actually aired (the dj_breaks ledger); nothing here has memory.

Everything is PURE (aware datetimes and plain dicts in, plain dicts out)
and silence beats invention at every step:

  * a forecast is used only when its own timestamps prove it is current
    (an hourly head more than HOURLY_STALE_HEAD_H behind, a daily list
    with no row for today or tomorrow, a retrieval older than
    FORECAST_RETRIEVAL_MAX_AGE_MIN: discarded) -- forecast HORIZON (how
    far ahead the rows reach) and FRESHNESS (how old they are) are judged
    separately;
  * multi-hour claims require contiguous coverage (no gap over
    MAX_ROW_GAP_MIN), so a provider that returns twelve rows, or rows
    with holes, can never produce a truncation artifact;
  * a daily bucket low is never "tonight" -- tonight's low comes from the
    hourly overnight span (weather_context.resolve_low) or a twice-daily
    NIGHT period, never from daily templow;
  * precipitation needs the provider's condition AND, where the provider
    reports one, a probability that supports it (Correction 5 of the
    research package): under 40 % nothing is said, 40-69 % is only ever a
    "chance", 70 % and up (or a precipitation condition with no
    probability at all) is "on the way";
  * between local midnight and sunrise nothing is called "tomorrow" (the
    coming daylight is TODAY to a listener up at 1 AM);
  * thresholds are unit-aware: a temperature_unit of "C" scales every
    degree threshold by 5/9; an unknown unit is treated as Fahrenheit,
    which only ever makes the Celsius thresholds harder to meet.

Missing forecast data never touches the current reading: analyze() fails
toward an empty opportunity list, and current conditions are formatted by
weather_context exactly as before.
"""

from __future__ import annotations

import logging
import zlib
from datetime import date, datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger("musicbrain")

# --- named thresholds (Fahrenheit; Celsius scaled by 5/9) -----------------------

SHARP_DROP_F = 15.0          # a fall this large within DROP_WINDOW_H is news
DROP_WINDOW_H = 6.0
DROP_EVENT_H = 12.0          # how far ahead the end of a sharp fall is looked for (R18)
DROP_RATE_F_PER_H = 2.0      # a fall this fast an hour is still the sharp part (R18)
DROP_MIN_COVERAGE_H = 4.0    # hourly must reach this far ahead to judge a drop
TOMORROW_SHIFT_F = 10.0      # tomorrow's high this far from today's: "cooler"/"warmer"
COLD_REMARK_AT_F = 45.0      # a low/target at or under this licenses "jacket"
FREEZING_F, FREEZING_C = 32.0, 0.0

PROB_SUPPRESS_BELOW = 40     # never announce precipitation under this
PROB_LIKELY_AT = 70          # at or over: "on the way"; 40-69: "a chance"
PROB_DRY_CONDITION_AT = 70   # a dry icon this probable for 2 rows: a chance
CLEAR_PROB_BELOW = 30        # clearing needs the following rows under this

PRECIP_LOOKAHEAD_H = 12.0
NEAR_TERM_H = 6.0            # actionable-and-soon: may make weather due early
SOON_MIN = 75.0              # "soon" when the onset is this close
MAX_ROW_GAP_MIN = 180.0
HOURLY_STALE_HEAD_H = 6.0
HOURLY_MIN_FUTURE_ROWS = 3   # within the next 6 h, or hourly is too thin
FORECAST_RETRIEVAL_MAX_AGE_MIN = 180.0
TOMORROW_HOURLY = ((8, 0), (18, 0))   # the daytime an hourly-only tomorrow needs
TOMORROW_HOURLY_MIN_ROWS = 6
TOMORROW_HOURLY_START_BY = 10         # first row by 10:00 local ...
TOMORROW_HOURLY_REACH = 16            # ... and reaching 16:00 local
NIGHT_PERIOD_MIN_OVERLAP_H = 4.0

# Full (two-part) outlooks: at most once a day in each window, on a roomy break.
FULL_MORNING = ((5, 0), (10, 30))
FULL_EVENING = ((17, 0), (21, 30))
FULL_MIN_WORDS = 50

# Candidate priorities: higher wins. Actionable kinds may re-air sooner and a
# NEAR actionable one may make weather due early (service_presence).
PRIORITY = {
    "onset_likely_near": 100, "turn": 95, "drop": 90, "onset_likely": 85,
    "clearing": 75, "onset_chance_near": 70, "onset_chance": 60,
    "tomorrow_notable": 55, "high": 40, "low": 40, "tomorrow": 30,
}

PRECIP_FAMILY = {
    "rainy": "rain", "pouring": "heavy_rain", "lightning-rainy": "storm",
    "lightning": "storm", "hail": "hail", "snowy": "snow",
    "snowy-rainy": "mix",
}
PRECIP_WORDS = {"rain": "rain", "heavy_rain": "heavy rain",
                "storm": "thunderstorms", "hail": "hail", "snow": "snow",
                "mix": "rain and snow"}
#: What counts, in final aired text, as having said a family (whole words).
PRECIP_EVIDENCE = {
    "rain": ("rain", "rainy", "raining", "showers", "shower", "drizzle",
             "wet"),
    "heavy_rain": ("rain", "rainy", "raining", "downpour", "downpours",
                   "pouring", "showers"),
    "storm": ("storm", "storms", "stormy", "thunderstorm", "thunderstorms",
              "thunder", "lightning"),
    "hail": ("hail",),
    "snow": ("snow", "snowy", "snowing", "flurries", "snowfall"),
    "mix": ("rain", "snow", "sleet", "wintry", "mix"),
}
#: Dry condition tokens and how a FORECAST says them ("tomorrow looks ...").
DRY_SPOKEN = {"sunny": "sunny", "clear-night": "clear",
              "partlycloudy": "partly cloudy", "cloudy": "cloudy",
              "fog": "foggy", "windy": "windy", "windy-variant": "windy"}
_SEVERITY = ("rain", "heavy_rain", "snow", "mix", "hail", "storm")


# --- small helpers --------------------------------------------------------------

def _aware(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else None
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _prob(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    v = float(value)
    return int(round(v)) if 0.0 <= v <= 100.0 else None


def unit_of(weather: dict[str, Any] | None) -> str | None:
    raw = str((weather or {}).get("temperature_unit") or "").strip().upper()
    raw = raw.replace("°", "")
    return raw if raw in ("F", "C") else None


def scale(deg_f: float, unit: str | None) -> float:
    """A Fahrenheit-sized threshold in the snapshot's own unit."""
    return deg_f * 5.0 / 9.0 if unit == "C" else deg_f


def _hours(delta: timedelta) -> float:
    return delta.total_seconds() / 3600.0


def _minutes(delta: timedelta) -> float:
    return delta.total_seconds() / 60.0


def _civil(dt: datetime, ref: datetime) -> datetime:
    return dt.astimezone(ref.tzinfo)


def seed(*parts: Any) -> int:
    return zlib.crc32("|".join(str(p) for p in parts).encode("utf-8"))


# --- period labels: ABSOLUTE (signatures) and RELATIVE (spoken) -----------------

def period_label(t: datetime) -> str:
    """Where an instant falls, independently of when it is said: the
    signature half of an event's identity. 'YYYY-MM-DD' + M (05-12),
    A (12-17), E (17-21) or N (21-05, labelled by the evening it began)."""
    h = t.hour
    day = t.date()
    if h < 5:
        return f"{(day - timedelta(days=1)).isoformat()}N"
    if h < 12:
        return f"{day.isoformat()}M"
    if h < 17:
        return f"{day.isoformat()}A"
    if h < 21:
        return f"{day.isoformat()}E"
    return f"{day.isoformat()}N"


def event_time(t: datetime) -> str:
    """The event's own instant in UTC, to the minute ('YYYY-MM-DDTHHMMZ'):
    the last field of an HOURLY precipitation signature (onset, turn,
    clearing), beside its period label. UTC, not the station's wall clock, so
    a move is measured in real minutes across a clock change and the two
    1 AMs of a fall-back night are two times; no offset sign either, as
    '+' joins the signatures of one airing. `t` is an hourly row's aware
    time. What counts as a material move is
    service_presence.forecast_material's (Owner 11-29: 90 minutes earlier).
    A twice-daily period has no time of its own and keeps the label alone."""
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H%MZ")


def night_label(now: datetime, inside: bool) -> str:
    """The NIGHT a listener at `now` means by 'tonight' / 'overnight': the
    current one while it is dark (or at dusk), else the coming one."""
    day = now.date()
    if inside and now.hour < 12:
        day = day - timedelta(days=1)
    return f"{day.isoformat()}N"


def window_words(t: datetime, now: datetime) -> str:
    """How a listener at `now` is told WHEN: 'soon', 'later this
    afternoon', 'this evening', 'tonight', 'overnight', 'tomorrow
    morning'... '' beyond tomorrow (never said)."""
    t = _civil(t, now)
    if _minutes(t - now) <= SOON_MIN:
        return "soon"
    d = (t.date() - now.date()).days
    h, nh = t.hour, now.hour
    if d == 0:
        if h < 5:
            return "overnight"
        if h < 12:
            return "later this morning" if nh >= 5 else "this morning"
        if h < 17:
            return "later this afternoon" if nh >= 12 else "this afternoon"
        if h < 21:
            return "later this evening" if nh >= 17 else "this evening"
        return "later tonight" if nh >= 21 else "tonight"
    if d == 1:
        if h < 5:
            return "overnight"
        if h < 12:
            return "tomorrow morning"
        if h < 17:
            return "tomorrow afternoon"
        return "tomorrow evening"
    return ""


def _after_midnight_before_sunrise(clock: dict[str, Any], now: datetime) -> bool:
    """00:00 .. sunrise: the coming daylight is TODAY, never 'tomorrow'."""
    rising = _aware((clock or {}).get("next_rising"))
    if rising is not None:
        r = _civil(rising, now)
        return r.date() == now.date() and now < r
    return now.hour < 6


# --- source parsing and freshness -----------------------------------------------

def _hourly_rows(weather: dict[str, Any], now: datetime) -> list[dict[str, Any]]:
    rows = []
    for row in weather.get("hourly") or ():
        if not isinstance(row, dict):
            continue
        t = _aware(row.get("time"))
        if t is None:
            continue
        rows.append({"t": _civil(t, now), "temp": _num(row.get("temperature")),
                     "cond": str(row.get("condition") or "").strip().lower(),
                     "prob": _prob(row.get("precipitation_probability"))})
    rows.sort(key=lambda r: r["t"])
    return rows


def _hourly_status(rows: list[dict[str, Any]], now: datetime) -> tuple[str, list]:
    """('ok', future rows) or (reason, [])."""
    if not rows:
        return "absent", []
    if rows[0]["t"] < now - timedelta(hours=HOURLY_STALE_HEAD_H):
        return "stale_provider", []          # the provider stopped rolling forward
    future = [r for r in rows if r["t"] >= now - timedelta(minutes=30)]
    soon = [r for r in future if r["t"] <= now + timedelta(hours=6)]
    if len(soon) < HOURLY_MIN_FUTURE_ROWS:
        return "short_horizon", []
    return "ok", future


def _contiguous(rows: list[dict[str, Any]], now: datetime,
                limit_h: float) -> list[dict[str, Any]]:
    """The future rows up to `limit_h` ahead, stopping at the first gap over
    MAX_ROW_GAP_MIN; empty unless the first lands within 90 min of now."""
    out: list[dict[str, Any]] = []
    end = now + timedelta(hours=limit_h)
    for r in rows:
        if r["t"] <= now - timedelta(minutes=30) or r["t"] > end:
            continue
        if not out:
            if r["t"] > now + timedelta(minutes=90):
                return []
        elif _minutes(r["t"] - out[-1]["t"]) > MAX_ROW_GAP_MIN:
            break
        out.append(r)
    return out


def _period_date(raw: Any, all_utc_midnight: bool, now: datetime) -> date | None:
    if isinstance(raw, str) and len(raw) == 10:
        try:
            return date.fromisoformat(raw)
        except ValueError:
            return None
    t = _aware(raw)
    if t is None:
        return None
    if all_utc_midnight:
        return t.astimezone(timezone.utc).date()
    return _civil(t, now).date()


def _utc_midnight(raw: Any) -> bool:
    t = _aware(raw)
    if t is None:
        return isinstance(raw, str) and len(raw) == 10
    u = t.astimezone(timezone.utc)
    return u.hour == 0 and u.minute == 0


def _daily_rows(weather: dict[str, Any], now: datetime) -> tuple[str, dict[date, dict]]:
    raw = [r for r in (weather.get("daily") or ()) if isinstance(r, dict)]
    if not raw:
        return "absent", {}
    utc_mid = all(_utc_midnight(r.get("time")) for r in raw)
    by_date: dict[date, dict] = {}
    for r in raw:
        d = _period_date(r.get("time"), utc_mid, now)
        if d is None or d in by_date:
            continue
        by_date[d] = {"high": _num(r.get("temperature")),
                      "low": _num(r.get("templow")),
                      "cond": str(r.get("condition") or "").strip().lower(),
                      "prob": _prob(r.get("precipitation_probability"))}
    today = now.date()
    if not by_date or min(by_date) < today - timedelta(days=1) or not (
            today in by_date or today + timedelta(days=1) in by_date):
        return "stale_provider", {}
    return "ok", by_date


def _twice_rows(weather: dict[str, Any], now: datetime) -> tuple[str, list[dict]]:
    out = []
    for r in weather.get("twice_daily") or ():
        if not isinstance(r, dict) or not isinstance(r.get("is_daytime"), bool):
            continue
        t = _aware(r.get("time"))
        if t is None:
            continue
        start = _civil(t, now)
        end = _civil(t.astimezone(timezone.utc) + timedelta(hours=12), now)
        if end <= now:
            continue                         # already over
        temp = _num(r.get("templow")) if not r["is_daytime"] else None
        if temp is None:
            temp = _num(r.get("temperature"))
        out.append({"start": start, "end": end, "day": r["is_daytime"],
                    "temp": temp,
                    "cond": str(r.get("condition") or "").strip().lower(),
                    "prob": _prob(r.get("precipitation_probability"))})
    if not (weather.get("twice_daily") or ()):
        return "absent", []
    if not out:
        return "stale_provider", []
    out.sort(key=lambda p: p["start"])
    return "ok", out


# --- precipitation classification (Correction 5) --------------------------------

def classify(cond: str, prob: int | None, temp: float | None,
             unit: str | None, *, dry_rows_ok: bool = False
             ) -> tuple[str, str] | None:
    """(family, 'likely'|'chance') or None for one row or period.
    `dry_rows_ok` lets a dry icon with a high probability count (the caller
    has already seen two such rows in a row, or it is a whole period)."""
    fam = PRECIP_FAMILY.get(cond)
    if fam is not None:
        if prob is None:
            return fam, "likely"
        if prob < PROB_SUPPRESS_BELOW:
            return None
        return fam, ("chance" if prob < PROB_LIKELY_AT else "likely")
    if dry_rows_ok and prob is not None and prob >= PROB_DRY_CONDITION_AT \
            and unit is not None and temp is not None:
        freezing = FREEZING_C if unit == "C" else FREEZING_F
        return ("snow" if temp <= freezing else "rain"), "chance"
    return None


def _row_precip(rows: list[dict[str, Any]], i: int, unit: str | None):
    r = rows[i]
    two = any(0 <= j < len(rows) and rows[j]["prob"] is not None
              and rows[j]["prob"] >= PROB_DRY_CONDITION_AT
              and PRECIP_FAMILY.get(rows[j]["cond"]) is None
              for j in (i - 1, i + 1))
    return classify(r["cond"], r["prob"], r["temp"], unit, dry_rows_ok=two)


def _worst(families: list[str]) -> str:
    return max(families, key=_SEVERITY.index)


# --- the forecast model ---------------------------------------------------------

def analyze(weather: dict[str, Any] | None, clock: dict[str, Any] | None,
            now: datetime | None, *, resolved: dict[str, Any] | None = None,
            retrieval_age_min: float | None = None) -> dict[str, Any]:
    """The forecast model at the SPOKEN instant `now` (station-local, aware):

        {unit, unit_known, sources{hourly,daily,twice_daily}, forecast_ok,
         reason, horizon_hours, candidates[...]}

    `resolved` is weather_context.resolve() for the same instant (its high
    state and actual overnight low are reused, never re-derived).
    `retrieval_age_min` is how old forecast_fetched_at is by the service
    clock (dj_context computes it). Never raises."""
    out: dict[str, Any] = {"unit": "F", "unit_known": False, "sources": {},
                           "forecast_ok": False, "reason": "no_forecast",
                           "horizon_hours": 0.0, "candidates": []}
    try:
        weather = weather or {}
        if now is None or now.tzinfo is None:
            out["reason"] = "no_station_clock"
            return out
        unit = unit_of(weather)
        out["unit"], out["unit_known"] = unit or "F", unit is not None
        if retrieval_age_min is not None and (
                retrieval_age_min < -5 or retrieval_age_min > FORECAST_RETRIEVAL_MAX_AGE_MIN):
            out["sources"] = {"hourly": "stale_retrieval", "daily": "stale_retrieval",
                              "twice_daily": "stale_retrieval"}
            out["reason"] = "stale_retrieval"
            return out
        h_status, hourly = _hourly_status(_hourly_rows(weather, now), now)
        d_status, daily = _daily_rows(weather, now)
        t_status, twice = _twice_rows(weather, now)
        out["sources"] = {"hourly": h_status, "daily": d_status,
                          "twice_daily": t_status}
        usable = [s for s in (h_status, d_status, t_status) if s == "ok"]
        if not usable:
            stale = any(s == "stale_provider" for s in out["sources"].values())
            out["reason"] = "stale_provider" if stale else (
                "short_horizon" if h_status == "short_horizon" else "no_forecast")
            # the daily high (weather_context) may still stand; without a
            # current forecast list nothing about LATER is said
            return out
        out["forecast_ok"], out["reason"] = True, "ok"
        out["local"] = now.isoformat()
        span = _contiguous(hourly, now, 48.0) if hourly else []
        if span:
            out["horizon_hours"] = round(max(0.0, _hours(span[-1]["t"] - now)), 1)
        ctx = {"now": now, "clock": clock or {}, "unit": unit,
               "weather": weather, "resolved": resolved or {},
               "hourly": hourly, "daily": daily, "twice": twice}
        try:
            wet = wet_now(weather, hourly, now, unit)
        except Exception:  # noqa: BLE001 - no reading of it, nothing recorded
            wet = None
        if wet:
            out["wet_now"] = wet
        cands: list[dict[str, Any]] = []
        for build in (_precip_candidates, _drop_candidate, _high_candidate,
                      _low_candidate, _tomorrow_candidate):
            try:
                got = build(ctx)
            except Exception:  # noqa: BLE001 - one bad rule, not the rest
                logger.warning("weather outlook rule %s failed (skipped)",
                               build.__name__, exc_info=True)
                continue
            if isinstance(got, dict):
                cands.append(got)
            elif got:
                cands.extend(got)
        cands = [c for c in cands if c.get("say")]
        cands.sort(key=lambda c: -int(c["priority"]))
        out["candidates"] = cands
    except Exception:  # noqa: BLE001 - context must never break a break
        logger.warning("weather outlook analysis failed (current weather only)",
                       exc_info=True)
        out["candidates"] = []
    return out


def _cand(kind: str, topic: str, sig: str, priority: int, *, actionable: bool,
          near: bool = False, **extra: Any) -> dict[str, Any]:
    c = {"kind": kind, "topic": topic, "sig": sig, "priority": priority,
         "actionable": actionable, "near": near}
    c.update(extra)
    c["full"] = _full_phrase(c)
    return c


def _full_phrase(c: dict[str, Any]) -> str:
    """The item as one half of a full outlook ('a high around 61 today',
    'rain on the way tonight', 'down to around 33 overnight')."""
    kind, when = c["kind"], c.get("window") or ""
    v = c.get("values") or {}
    fam = c.get("family")
    if kind == "high":
        return f"a high around {v.get('high')} today"
    if kind == "low":
        return f"down to around {v.get('low')} {when}"
    if kind == "drop":
        return f"temperatures dropping to around {v.get('target')} {when}"
    if kind == "onset" and fam:
        word = PRECIP_WORDS[fam]
        return (f"a chance of {word} {when}" if c.get("certainty") == "chance"
                else f"{word} on the way {when}")
    if kind == "turn" and fam:
        return f"turning to {PRECIP_WORDS[fam]} {when}"
    if kind == "clearing" and fam:
        return f"the {PRECIP_WORDS[fam]} moving out {when}"
    return str(c.get("say") or "")


#: Conditions that say precipitation is FALLING (dry thunder does not).
WET_CONDITIONS = {k: v for k, v in PRECIP_FAMILY.items() if k != "lightning"}
#: Precipitation families that are one weather for an event (third review,
#: D1 and D2): heavy rain, a storm and hail are rain; a mix is rain and snow.
#: The guard's _REFER_AS, plus a storm's and hail's rain.
SAME_WET = {"heavy_rain": ("heavy_rain", "rain"), "storm": ("storm", "rain"),
            "hail": ("hail", "rain"), "mix": ("mix", "rain", "snow")}


def wet_as(family: str | None) -> set[str]:
    f = str(family or "")
    return set(SAME_WET.get(f, (f,)))


def wet_now(weather: dict[str, Any], hourly: list[dict[str, Any]] | None,
            now: datetime, unit: str | None) -> str | None:
    """The family of the rain that has COME, or None: precipitation is
    falling now (the current condition) AND the forecast gave it for this
    hour (the hourly row covering this instant, likely or a chance), in an
    overlapping family.
    What service_presence records at every break so that the rain having
    come does not depend on a reading airing (fourth review, D1). A wet
    condition under a dry row -- drizzle ahead of the forecast band -- is
    not it (fourth review, E1); nor is a wet row under a dry sky -- a
    forecast that busts, lags or hovers (fifth review, F1); nor is dry
    thunder."""
    fam_now = WET_CONDITIONS.get(str((weather or {}).get("condition") or "").strip().lower())
    if fam_now is None:
        return None                          # not falling: nothing came
    rows = hourly or []
    for i, r in enumerate(rows):
        if r["t"] <= now < r["t"] + timedelta(hours=1):
            if r.get("cond") == "lightning":
                return None                  # dry thunder
            pc = _row_precip(rows, i, unit)
            if pc is None or not (wet_as(pc[0]) & wet_as(fam_now)):
                return None
            return pc[0]
    return None


def _precip_candidates(ctx: dict[str, Any]) -> list[dict[str, Any]]:
    now, unit = ctx["now"], ctx["unit"]
    weather = ctx["weather"]
    now_cond = str(weather.get("condition") or "").strip().lower()
    fam_now = PRECIP_FAMILY.get(now_cond)
    rows = _contiguous(ctx["hourly"], now, PRECIP_LOOKAHEAD_H) if ctx["hourly"] else []
    future = [r for r in rows if r["t"] > now]
    out: list[dict[str, Any]] = []
    if not future:
        # no hourly: a twice-daily NIGHT period may still carry tonight's
        # precipitation (an NWS-style provider), judged as a whole period
        return _period_precip(ctx, fam_now)
    idx = [i for i, r in enumerate(rows) if r["t"] > now]
    marks = [(_row_precip(rows, i, unit), rows[i]) for i in idx]
    if fam_now is None:
        for k, (pc, r) in enumerate(marks):
            if pc is None:
                continue
            run = [pc]
            for pc2, _ in marks[k + 1:]:
                if pc2 is None:
                    break
                run.append(pc2)
            fam = pc[0]
            fams = [p[0] for p in run]
            if "storm" in fams:
                fam = "storm"
            cert = "likely" if any(p[1] == "likely" for p in run) else "chance"
            near = _hours(r["t"] - now) <= NEAR_TERM_H
            when = window_words(r["t"], now)
            if not when:
                break
            key = ("onset_likely" if cert == "likely" else "onset_chance") + (
                "_near" if near else "")
            out.append(_cand(
                "onset", f"onset:{fam}",
                f"onset:{fam}:{period_label(r['t'])}:{cert}:{event_time(r['t'])}",
                PRIORITY[key], actionable=True, near=near, family=fam,
                certainty=cert, window=when, at=r["t"].isoformat(),
                values={}, say=_say_onset(fam, cert, when, 0),
                variants=[_say_onset(fam, cert, when, v) for v in range(3)],
                tail=_tail_onset(fam, cert, when)))
            break
        return out
    # It is precipitating now: a change of kind, or the end of it.
    for k, (pc, r) in enumerate(marks):
        if pc is not None and pc[0] != fam_now and pc[0] in (
                "snow", "mix", "rain") and fam_now in ("rain", "snow", "mix", "heavy_rain"):
            when = window_words(r["t"], now)
            if not when:
                break
            near = _hours(r["t"] - now) <= NEAR_TERM_H
            out.append(_cand(
                "turn", f"turn:{fam_now}>{pc[0]}",
                f"turn:{fam_now}>{pc[0]}:{period_label(r['t'])}:{pc[1]}:{event_time(r['t'])}",
                PRIORITY["turn"], actionable=True, near=near, family=pc[0],
                from_family=fam_now, certainty=pc[1], window=when,
                at=r["t"].isoformat(), values={},
                say=_say_turn(pc[0], pc[1], when, 0),
                variants=[_say_turn(pc[0], pc[1], when, v) for v in range(2)],
                tail=f"{'possibly ' if pc[1] == 'chance' else ''}turning to "
                     f"{PRECIP_WORDS[pc[0]]} {when}"))
            return out
    within6 = [(pc, r) for pc, r in marks if _hours(r["t"] - now) <= NEAR_TERM_H]
    for k in range(len(within6) - 1):
        (p1, r1), (p2, r2) = within6[k], within6[k + 1]
        if p1 is None and p2 is None and all(
                r["prob"] is None or r["prob"] < CLEAR_PROB_BELOW for r in (r1, r2)):
            when = window_words(r1["t"], now)
            if not when:
                break
            out.append(_cand(
                "clearing", f"clearing:{fam_now}",
                f"clearing:{fam_now}:{period_label(r1['t'])}:{event_time(r1['t'])}",
                PRIORITY["clearing"], actionable=True, near=True,
                family=fam_now, certainty="likely", window=when,
                at=r1["t"].isoformat(), values={},
                say=_say_clearing(fam_now, when, 0),
                variants=[_say_clearing(fam_now, when, v) for v in range(2)],
                tail=f"but the {PRECIP_WORDS[fam_now]} moves out {when}"))
            break
    return out


def _period_precip(ctx: dict[str, Any], fam_now: str | None) -> list[dict[str, Any]]:
    """Tonight's (or the rest of today's) precipitation from a twice-daily
    PERIOD, for providers without usable hourly rows. A period is judged as
    a whole, so a dry icon with a high probability counts as a chance."""
    if fam_now is not None:
        return []
    import weather_context
    now, unit = ctx["now"], ctx["unit"]
    _s, _e, inside = weather_context._overnight_window(ctx["clock"], now)
    for p in ctx["twice"]:
        if p["start"] > now + timedelta(hours=PRECIP_LOOKAHEAD_H):
            break
        pc = classify(p["cond"], p["prob"], p["temp"], unit, dry_rows_ok=True)
        if pc is None:
            continue
        if not p["day"]:
            when = ("overnight" if p["start"] <= now and (now.hour >= 21 or now.hour < 5)
                    else "tonight")
            label = night_label(now, inside or p["start"] <= now)
        elif p["start"] <= now:
            when, label = "later today", period_label(now)
        else:
            when, label = window_words(p["start"], now), period_label(p["start"])
            if not when or when == "soon":
                continue
        fam, cert = pc
        key = "onset_likely" if cert == "likely" else "onset_chance"
        return [_cand("onset", f"onset:{fam}", f"onset:{fam}:{label}:{cert}",
                      PRIORITY[key], actionable=True, near=False, family=fam,
                      certainty=cert, window=when, at=max(p["start"], now).isoformat(),
                      values={}, source="twice_daily",
                      say=_say_onset(fam, cert, when, 0),
                      variants=[_say_onset(fam, cert, when, v) for v in range(3)],
                      tail=_tail_onset(fam, cert, when))]
    return []


def _drop_candidate(ctx: dict[str, Any]) -> dict[str, Any] | None:
    now, unit = ctx["now"], ctx["unit"]
    temp = _num(ctx["weather"].get("temperature"))
    if temp is None or not ctx["hourly"]:
        return None
    rows = [r for r in _contiguous(ctx["hourly"], now, DROP_WINDOW_H)
            if r["temp"] is not None and r["t"] > now]
    if not rows or _hours(rows[-1]["t"] - now) < DROP_MIN_COVERAGE_H:
        return None
    low = min(rows, key=lambda r: (r["temp"], r["t"]))
    if temp - low["temp"] < scale(SHARP_DROP_F, unit):
        return None
    # ONE PHYSICAL EVENT (Owner 11-28, R8 -> R18): the drop is NAMED by where
    # its sharp fall ends, not by the coldest row inside a window that slides
    # with the hour. On an unrevised forecast that row moved every hour
    # (WXA-P06: 'drop:...E:50' at 12:00, ':45' at 13:00, ':40' at 14:00), and
    # following the slow overnight slide after a sharp fall moved it too
    # (WXA-EI1). The six-hour window still decides WHETHER there is a drop.
    low = _fall_end(ctx["hourly"], now, unit) or low
    when = window_words(low["t"], now)
    if not when or when == "soon":
        return None
    target = int(round(low["temp"]))
    # The signature carries the event's own figure and hour, unrounded: a
    # bucket edge made 42 and 43 five degrees apart (WXA-EI4). What counts
    # as a material change is service_presence.forecast_material's.
    return _cand("drop", "drop",
                 f"drop:{period_label(low['t'])}:{target}:{low['t'].strftime('%Y-%m-%dT%H')}",
                 PRIORITY["drop"], actionable=True, near=True, window=when,
                 at=low["t"].isoformat(), values={"target": target},
                 cold=_cold(target, unit),
                 say=_say_drop(target, when, 0),
                 variants=[_say_drop(target, when, v) for v in range(3)],
                 tail=f"with temperatures dropping to around {target} {when}")


def _fall_end(hourly: list[dict[str, Any]], now: datetime,
              unit: str | None) -> dict[str, Any] | None:
    """Where the sharp fall ends (R18): over contiguous future rows up to
    DROP_EVENT_H ahead, the runs of hours in which the temperature falls at
    least DROP_RATE_F_PER_H an hour (one held hour inside a run is allowed);
    the last row of the run with the largest fall, the earliest on a tie.
    It depends only on the forecast rows, never on the hour it is asked at,
    once the rows reach past the fall. None when no hour falls that fast."""
    rows = [r for r in _contiguous(hourly, now, DROP_EVENT_H)
            if r["temp"] is not None and r["t"] > now]
    rate = scale(DROP_RATE_F_PER_H, unit)
    steps = [(a["temp"] - b["temp"]) / max(_hours(b["t"] - a["t"]), 1e-9)
             for a, b in zip(rows, rows[1:])]
    runs: list[tuple[float, int, int]] = []
    k = 0
    while k < len(steps):
        if steps[k] < rate:
            k += 1
            continue
        start = end = k
        m = k + 1
        while m < len(steps):
            if steps[m] >= rate:
                end, m = m, m + 1
            elif steps[m] >= 0 and m + 1 < len(steps) and steps[m + 1] >= rate:
                m += 1                    # one held hour inside the fall
            else:
                break
        runs.append((rows[start]["temp"] - rows[end + 1]["temp"], -start, end + 1))
        k = end + 1
    if not runs:
        return None
    return rows[max(runs)[2]]


def _cold(value: float, unit: str | None) -> bool:
    return value <= (7.0 if unit == "C" else COLD_REMARK_AT_F)


def _high_candidate(ctx: dict[str, Any]) -> dict[str, Any] | None:
    now, res = ctx["now"], ctx["resolved"]
    if res.get("high_state") != "upcoming" or res.get("forecast_high") is None:
        return None
    if now.hour >= 15:
        return None
    high = int(res["forecast_high"])
    return _cand("high", "high", f"high:{now.date().isoformat()}:{2 * round(high / 2)}",
                 PRIORITY["high"], actionable=False, values={"high": high},
                 window="today", say=_say_high(high, 0),
                 variants=[_say_high(high, v) for v in range(3)],
                 tail=f"headed for a high around {high}")


def _night_period(ctx: dict[str, Any]) -> dict[str, Any] | None:
    import weather_context
    now = ctx["now"]
    start, end, _inside = weather_context._overnight_window(ctx["clock"], now)
    for p in ctx["twice"]:
        if p["day"]:
            continue
        overlap = _hours(min(p["end"], end) - max(p["start"], start))
        if overlap >= NIGHT_PERIOD_MIN_OVERLAP_H and p["end"] > now:
            return p
    return None


def _low_candidate(ctx: dict[str, Any]) -> dict[str, Any] | None:
    import weather_context
    now, res = ctx["now"], ctx["resolved"]
    _s, _e, inside = weather_context._overnight_window(ctx["clock"], now)
    if not inside and now.hour < 15:
        return None
    low, source = None, None
    if res.get("overnight_low") is not None and res.get(
            "overnight_low_state") == "upcoming" and ctx["hourly"]:
        low, source = int(res["overnight_low"]), "hourly"
    else:
        p = _night_period(ctx)
        # a night period already under way still has its low ahead (it
        # comes near dawn) -- until its last 90 minutes
        if p is not None and p["temp"] is not None and \
                _minutes(p["end"] - now) > 90:
            low, source = int(round(p["temp"])), "twice_daily"
    if low is None:
        return None
    when = "overnight" if inside and (now.hour >= 21 or now.hour < 12) else "tonight"
    night = night_label(now, inside)
    unit = ctx["unit"]
    return _cand("low", "low", f"low:{night}:{2 * round(low / 2)}",
                 PRIORITY["low"], actionable=False, values={"low": low},
                 window=when, source=source,
                 cold=_cold(low, unit),
                 say=_say_low(low, when, 0),
                 variants=[_say_low(low, when, v) for v in range(3)],
                 tail=f"and down to around {low} {when}")


def _tomorrow_facts(ctx: dict[str, Any]) -> dict[str, Any] | None:
    now, unit = ctx["now"], ctx["unit"]
    tomorrow = now.date() + timedelta(days=1)
    row = ctx["daily"].get(tomorrow)
    if row and row.get("high") is not None:
        return {"date": tomorrow, "high": row["high"], "cond": row["cond"],
                "prob": row["prob"], "source": "daily"}
    for p in ctx["twice"]:
        if p["day"] and p["start"].date() == tomorrow and p["temp"] is not None:
            return {"date": tomorrow, "high": p["temp"], "cond": p["cond"],
                    "prob": p["prob"], "source": "twice_daily"}
    rows = [r for r in ctx["hourly"] if r["t"].date() == tomorrow
            and TOMORROW_HOURLY[0][0] <= r["t"].hour <= TOMORROW_HOURLY[1][0]
            and r["temp"] is not None]
    if len(rows) < TOMORROW_HOURLY_MIN_ROWS or rows[0]["t"].hour > TOMORROW_HOURLY_START_BY \
            or rows[-1]["t"].hour < TOMORROW_HOURLY_REACH:
        return None
    if any(_minutes(b["t"] - a["t"]) > MAX_ROW_GAP_MIN for a, b in zip(rows, rows[1:])):
        return None
    high = max(r["temp"] for r in rows)
    wet = [classify(r["cond"], r["prob"], r["temp"], unit) for r in rows]
    wet = [w for w in wet if w]
    if wet:
        cond = next(c for c, w in PRECIP_FAMILY.items() if w == _worst([w[0] for w in wet]))
        prob = None if any(w[1] == "likely" for w in wet) else 50
    else:
        conds = [r["cond"] for r in rows if r["cond"]]
        cond = max(set(conds), key=conds.count) if conds else ""
        prob = None
    return {"date": tomorrow, "high": high, "cond": cond, "prob": prob, "source": "hourly"}


def _today_high(ctx: dict[str, Any]) -> float | None:
    row = ctx["daily"].get(ctx["now"].date())
    if row and row.get("high") is not None:
        return row["high"]
    return _num(ctx["weather"].get("forecast_high"))


def _tomorrow_candidate(ctx: dict[str, Any]) -> dict[str, Any] | None:
    now, unit = ctx["now"], ctx["unit"]
    if _after_midnight_before_sunrise(ctx["clock"], now):
        return None
    facts = _tomorrow_facts(ctx)
    if facts is None:
        return None
    high = int(round(facts["high"]))
    pc = classify(facts["cond"], facts["prob"], facts["high"], unit)
    today_high = _today_high(ctx)
    shift = ""
    if today_high is not None:
        delta = facts["high"] - today_high
        if abs(delta) >= scale(TOMORROW_SHIFT_F, unit):
            shift = "cooler" if delta < 0 else "warmer"
    dry = DRY_SPOKEN.get(facts["cond"], "") if pc is None and PRECIP_FAMILY.get(
        facts["cond"]) is None else ""
    notable = bool(pc or shift)
    if not notable and now.hour < 17:
        return None                      # a routine tomorrow is an evening topic
    priority = PRIORITY["tomorrow_notable"] if notable else PRIORITY["tomorrow"]
    if notable and now.hour < 12:
        priority -= 20
    fam, cert = pc if pc else ("", "")
    sig = (f"tomorrow:{facts['date'].isoformat()}:{3 * round(high / 3)}:"
           f"{fam or facts['cond'] or '-'}:{cert or '-'}:{shift or '-'}")
    return _cand("tomorrow", "tomorrow", sig, priority, actionable=notable,
                 values={"high": high}, family=fam or None, certainty=cert or None,
                 shift=shift or None, dry=dry or None, window="tomorrow",
                 source=facts["source"],
                 say=_say_tomorrow(high, fam, cert, shift, dry, 0),
                 variants=[_say_tomorrow(high, fam, cert, shift, dry, v) for v in range(3)],
                 tail="")


# --- phrasing -------------------------------------------------------------------
# Plain radio English, one short clause each, grounded in the candidate alone.
# Variant 0 is the canonical phrasing (the Smart DJ is handed it and phrases
# freely); the built-in writer rotates through the variants.

def _say_onset(fam: str, cert: str, when: str, v: int) -> str:
    word = PRECIP_WORDS[fam]
    plural = fam in ("storm", "mix")
    if cert == "chance":
        return (f"a chance of {word} {when}", f"{word} possible {when}",
                f"maybe some {word} {when}")[v % 3]
    if fam == "snow":
        return (f"snow is on the way {when}", f"snow moves in {when}",
                f"look for snow {when}")[v % 3]
    be = "are" if plural else "is"
    move = "move" if plural else "moves"
    return (f"{word} {be} on the way {when}", f"{word} {move} in {when}",
            f"look for {word} {when}")[v % 3]


def _tail_onset(fam: str, cert: str, when: str) -> str:
    word = PRECIP_WORDS[fam]
    if cert == "chance":
        return f"with a chance of {word} {when}"
    be = "are" if fam in ("storm", "mix") else "is"
    return f"but {word} {be} on the way {when}"


def _say_turn(fam: str, cert: str, when: str, v: int) -> str:
    word = PRECIP_WORDS[fam]
    if cert == "chance":
        return (f"it could turn to {word} {when}", f"possibly turning to {word} {when}")[v % 2]
    return (f"turning to {word} {when}", f"that changes over to {word} {when}")[v % 2]


def _say_clearing(fam: str, when: str, v: int) -> str:
    word = PRECIP_WORDS[fam]
    return (f"the {word} moves out {when}", f"the {word} should wrap up {when}")[v % 2]


def _say_drop(target: int, when: str, v: int) -> str:
    return (f"temperatures dropping to around {target} {when}",
            f"falling to around {target} {when}",
            f"cooling off to around {target} {when}")[v % 3]


def _say_high(high: int, v: int) -> str:
    return (f"headed for a high around {high} today",
            f"a high around {high} later today",
            f"on the way up to around {high} today")[v % 3]


def _say_low(low: int, when: str, v: int) -> str:
    return (f"down to around {low} {when}", f"a low around {low} {when}",
            f"dipping to around {low} {when}")[v % 3]


def _say_tomorrow(high: int, fam: str, cert: str, shift: str, dry: str, v: int) -> str:
    if fam:
        word = PRECIP_WORDS[fam]
        if cert == "chance":
            return (f"a chance of {word} tomorrow, with a high around {high}",
                    f"tomorrow, maybe some {word} and a high near {high}",
                    f"{word} possible tomorrow, high around {high}")[v % 3]
        if shift:
            return (f"{shift} tomorrow with {word} likely and a high around {high}",
                    f"tomorrow turns {shift}, with {word} likely and a high near {high}",
                    f"{shift} with {word} tomorrow, high around {high}")[v % 3]
        return (f"{word} likely tomorrow, with a high around {high}",
                f"tomorrow brings {word} and a high near {high}",
                f"{word} tomorrow, with a high around {high}")[v % 3]
    if shift:
        sky = f"{dry} and " if dry else ""
        return (f"{sky}{shift} tomorrow, with a high around {high}",
                f"{shift} tomorrow, topping out around {high}",
                f"tomorrow turns {shift}, with a high near {high}")[v % 3]
    if dry:
        return (f"{dry} tomorrow with a high around {high}",
                f"tomorrow looks {dry}, high near {high}",
                f"{dry} tomorrow, topping out around {high}")[v % 3]
    return (f"a high around {high} tomorrow", f"tomorrow tops out around {high}",
            f"a high near {high} tomorrow")[v % 3]


def join_full(first: dict[str, Any], second: dict[str, Any]) -> str:
    """Two opportunities as ONE clause: 'a high around 61 today and rain on
    the way tonight'; 'down to around 33 overnight, then cooler tomorrow,
    with a high around 42'."""
    a = first.get("full") or first["say"]
    b = second["say"] if second["kind"] == "tomorrow" else (
        second.get("full") or second["say"])
    if second["kind"] == "tomorrow":
        return f"{a}, then {b}"
    return f"{a} and {b}"


#: Grounded, generic lifestyle remarks: they assert nothing a listener could
#: check that the opportunity did not already state. Keyed by what licenses them.
#: Two per pool: an item's first airing gets v=0, its repeat v=1, and a third
#: airing none (service_presence._offer_forecast), so one forecast never
#: brings the same lifestyle line twice.
REMARKS = {
    "wet_night": ("Might be a good night to stay in with some records.",
                  "A good night to stay in and keep the music on."),
    "wet_day": ("Might want an umbrella if you're heading out.",
                "Worth keeping a rain jacket handy if you're out and about."),
    "snow_night": ("A good night to stay in and keep the music going.",
                   "A good night for something warm to drink and the radio on."),
    "cold": ("Grab a jacket if you're heading out.",
             "Worth an extra layer if you're out later."),
}


def remark_for(cand: dict[str, Any], v: int = 0) -> str:
    """An optional lifestyle line for a LIKELY wet or cold opportunity; ''
    otherwise. Never for a chance (no certainty to react to)."""
    kind = cand.get("kind")
    if kind in ("onset", "turn") and cand.get("certainty") == "likely":
        when = str(cand.get("window") or "")
        night = when in ("tonight", "later tonight", "this evening",
                         "later this evening", "overnight")
        fam = cand.get("family")
        if fam == "snow" and night:
            pool = REMARKS["snow_night"]
        elif night:
            pool = REMARKS["wet_night"]
        elif fam in ("rain", "heavy_rain", "storm") and when in (
                "soon", "later this morning", "this afternoon",
                "later this afternoon", "this morning"):
            pool = REMARKS["wet_day"]
        else:
            return ""
        return pool[v % len(pool)]
    if kind in ("drop", "low") and cand.get("cold"):
        return REMARKS["cold"][v % len(REMARKS["cold"])]
    return ""


# --- the editorial choice (memory is the caller's) ------------------------------

def in_window(local: datetime, window: tuple[tuple[int, int], tuple[int, int]]) -> bool:
    lo, hi = window
    m = local.hour * 60 + local.minute
    return lo[0] * 60 + lo[1] <= m < hi[0] * 60 + hi[1]


def full_outlook(cands: list[dict[str, Any]], local: datetime
                 ) -> tuple[str, list[dict[str, Any]]] | None:
    """('full_morning'|'full_evening', [first, second]) when the moment and
    the opportunities support a complete two-part outlook, else None."""
    by_kind: dict[str, dict[str, Any]] = {}
    for c in cands:
        by_kind.setdefault(c["kind"], c)
    if in_window(local, FULL_MORNING) and "high" in by_kind:
        rest = [c for c in cands if c["kind"] in ("onset", "turn", "clearing", "drop")]
        if rest:
            return "full_morning", [by_kind["high"], rest[0]]
    if in_window(local, FULL_EVENING) and "tomorrow" in by_kind:
        first = next((c for c in cands if c["kind"] in ("onset", "turn", "drop")
                      and c.get("window") in ("soon", "this evening", "later this evening",
                                              "tonight", "later tonight", "overnight")),
                     by_kind.get("low"))
        if first is not None:
            return "full_evening", [first, by_kind["tomorrow"]]
    return None


def words(text: str) -> int:
    return len((text or "").split())
