"""Shared calendar primitives for Alpha 6 (Phase 1 of the accepted sequencing:
artifacts/alpha6-architecture-challenge-20261127/IMPLEMENTATION-SEQUENCING.md).

Seasonal Awareness uses them now; Programming Calendar and Holiday Surprises
are to reuse them rather than grow their own. Pure: stdlib only, no clock,
no I/O, never a year table -- every date is computed for the year asked.

    nth_weekday(year, month, weekday, n)   the 4th Thursday, the last Monday
    easter_date(year)                       Gregorian computus
    holiday_date(key, year)                 the canonical date of a known key
    zone_transitions(year, tz)              the zone's REAL offset changes in a
                                            year, each at its exact instant
    zone_transition(day, tz)                the change whose "first day after"
                                            is `day` (instant, size, evening)
    zone_dst_transition(day, tz)            "spring" / "fall" / None for that
                                            same day (a non-DST zone never has
                                            one)
    resolve_local(day, hhmm, tz)            a local wall time as an aware
                                            instant: a nonexistent one clamped
                                            to the transition, an ambiguous
                                            one its first occurrence
    add_calendar_months(start, months)      month arithmetic that never
                                            invents Feb 30
"""

from __future__ import annotations

import calendar
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from functools import lru_cache
from typing import NamedTuple

MON, TUE, WED, THU, FRI, SAT, SUN = range(7)

#: When a local evening begins (seasonal_context's 17-23 "evening" daypart).
EVENING_STARTS = time(17, 0)


def nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """The n-th `weekday` (0 = Monday) of the month; n = -1 is the last."""
    if n == -1:
        last = date(year, month, calendar.monthrange(year, month)[1])
        return last - timedelta(days=(last.weekday() - weekday) % 7)
    if not 1 <= n <= 5:
        raise ValueError("n must be 1..5 or -1")
    first = date(year, month, 1)
    out = first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))
    if out.month != month:
        raise ValueError("no such weekday in that month")
    return out


def easter_date(year: int) -> date:
    """Western (Gregorian) Easter Sunday: the anonymous Gregorian algorithm
    (Meeus/Jones/Butcher), exact for every Gregorian year."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l_ = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_) // 451
    month, day = divmod(h + l_ - 7 * m + 114, 31)
    return date(year, month, day + 1)


#: The canonical date of every key the Alpha 6 features share. Astronomical
#: markers use their usual civil dates (the exact instant varies by a day
#: with the year and the zone; nothing here claims the minute).
_FIXED = {
    "new_years_day": (1, 1), "valentines_day": (2, 14), "st_patricks_day": (3, 17),
    "march_equinox": (3, 20), "june_solstice": (6, 21), "independence_day": (7, 4),
    "september_equinox": (9, 22), "halloween": (10, 31), "december_solstice": (12, 21),
    "christmas_eve": (12, 24), "christmas": (12, 25), "new_years_eve": (12, 31),
}
_NTH = {
    "mlk_day": (1, MON, 3), "mothers_day": (5, SUN, 2), "memorial_day": (5, MON, -1),
    "fathers_day": (6, SUN, 3), "labor_day": (9, MON, 1), "thanksgiving": (11, THU, 4),
}


def holiday_date(key: str, year: int) -> date | None:
    """The date of `key` in `year`, or None (an unknown key, or Feb 29 in a
    common year)."""
    if key in _FIXED:
        return date(year, *_FIXED[key])
    if key in _NTH:
        month, wd, n = _NTH[key]
        return nth_weekday(year, month, wd, n)
    if key == "easter":
        return easter_date(year)
    if key == "leap_day":
        return date(year, 2, 29) if calendar.isleap(year) else None
    return None


class Transition(NamedTuple):
    """One real change of a zone's UTC offset (S1, Owner 2026-11-28: placed by
    its actual instant, never by comparing two midnights, and never by a list
    of countries or zones)."""
    instant: datetime       # aware, UTC: the first moment of the new offset
    before: timedelta       # the offset in force until then
    after: timedelta        # the offset from then on

    @property
    def direction(self) -> str:
        return "spring" if self.after > self.before else "fall"

    @property
    def minutes(self) -> int:
        """The size of the change, as it is: 60 almost everywhere, 30 on Lord
        Howe Island."""
        return int(abs((self.after - self.before).total_seconds()) // 60)

    @property
    def old_local(self) -> datetime:
        """The instant on the clock that was in force before it."""
        return self.instant.astimezone(timezone(self.before))

    @property
    def reminder_evening(self) -> date:
        """The LAST local evening that begins before the change (the Owner's
        rule, 2026-11-28): a change in the small hours is announced the
        evening before; one late in the evening (Easter Island 22:00,
        Greenland 23:00, Santiago, Cairo and Beirut at 24:00) on that same
        evening, never the one before."""
        old = self.old_local
        return old.date() if old.time() > EVENING_STARTS else old.date() - timedelta(days=1)

    @property
    def change_day(self) -> date:
        """The first local day after the reminder evening: the morning that
        dawns on the new time, when "overnight" is natural."""
        return self.reminder_evening + timedelta(days=1)


def _utc_offset(at: datetime, tz: tzinfo) -> timedelta | None:
    return at.astimezone(tz).utcoffset()


def zone_transitions(year: int, tz: tzinfo | None) -> tuple[Transition, ...]:
    """Every change of `tz`'s offset with its instant in `year` (UTC), found
    by stepping the year in hours and narrowing each change to the second.
    A zone without DST, a fixed offset or UTC has none. Cached per (year,
    zone); a tzinfo that cannot be hashed is simply not cached."""
    if tz is None:
        return ()
    try:
        return _cached_transitions(year, tz)
    except TypeError:
        return _find_transitions(year, tz)


@lru_cache(maxsize=512)
def _cached_transitions(year: int, tz: tzinfo) -> tuple[Transition, ...]:
    return _find_transitions(year, tz)


def _find_transitions(year: int, tz: tzinfo) -> tuple[Transition, ...]:
    out: list[Transition] = []
    try:
        t = datetime(year, 1, 1, tzinfo=timezone.utc)
        end = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
        prev = _utc_offset(t, tz)
        while t < end:
            nxt = t + timedelta(hours=1)
            now = _utc_offset(nxt, tz)
            if now != prev and prev is not None and now is not None:
                lo, hi = 0, 3600                    # the change lies in (t, t + 1 h]
                while hi - lo > 1:
                    mid = (lo + hi) // 2
                    if _utc_offset(t + timedelta(seconds=mid), tz) == prev:
                        lo = mid
                    else:
                        hi = mid
                out.append(Transition(t + timedelta(seconds=hi), prev, now))
            prev, t = now, nxt
    except (OverflowError, ValueError):
        return ()
    return tuple(out)


def zone_transition(day: date, tz: tzinfo | None) -> Transition | None:
    """The zone's change whose change_day is `day`, or None."""
    if tz is None:
        return None
    for year in (day.year - 1, day.year, day.year + 1):
        for tr in zone_transitions(year, tz):
            if tr.change_day == day:
                return tr
    return None


def zone_dst_transition(day: date, tz: tzinfo | None) -> str | None:
    """'spring' when the zone's clocks go forward on the night that ends on
    `day` (its change_day), 'fall' when they go back, else None.

    The change is read from the zone's real transition instant. Until
    2026-11-28 this compared the offsets of two midnights, which named the
    day a change ENDS when it fell late in the evening (Santiago, Easter
    Island, Nuuk, Cairo, Beirut): the reminder aired 24 hours early and
    "went back overnight" before the clocks had moved (Lab S1)."""
    tr = zone_transition(day, tz)
    return tr.direction if tr is not None else None


def resolve_local(day: date, hhmm: str, tz: tzinfo) -> datetime:
    """The aware instant for wall time `hhmm` ("HH:MM") on `day` in `tz`.

    Spring forward: a wall time that does not exist (02:30 on the US change
    day) is CLAMPED to the exact transition instant (03:00 CDT = 08:00 UTC),
    so a window's start never lands after its end (PC-ISS-06). Fall back: an
    ambiguous wall time resolves to its FIRST occurrence (fold=0)."""
    h, m = (int(x) for x in hhmm.split(":"))
    naive = datetime.combine(day, time(h, m))
    first = naive.replace(tzinfo=tz, fold=0)
    # round-trip through UTC: a non-existent wall time does not survive it
    # (astimezone into the SAME tzinfo is a no-op, so go by way of UTC)
    back = first.astimezone(timezone.utc).astimezone(tz)
    if back.replace(tzinfo=None) == naive:
        return first
    # inside the gap: the UTC instant where the zone's offset changes lies
    # between the two readings of this wall time; find it to the minute
    lo = naive.replace(tzinfo=tz, fold=1).astimezone(timezone.utc)
    hi = first.astimezone(timezone.utc)
    lo, hi = min(lo, hi), max(lo, hi)
    after = hi.astimezone(tz).utcoffset()
    t = lo
    while t < hi and t.astimezone(tz).utcoffset() != after:
        t += timedelta(minutes=1)
    return t.astimezone(tz)


def add_calendar_months(start: date, months: int) -> date:
    """`start` moved by whole calendar months, clamped to the target month's
    last day (Jan 31 + 1 month = Feb 28/29, never Mar 2/3)."""
    total = start.year * 12 + (start.month - 1) + months
    year, month = divmod(total, 12)
    month += 1
    return date(year, month, min(start.day, calendar.monthrange(year, month)[1]))


#: Meeus, Astronomical Algorithms, ch. 27, table 27.C (years 2000-3000):
#: the mean instant (JDE) of each equinox and solstice, Y = (year-2000)/1000.
_SEASONS = {
    "march_equinox": (2451623.80984, 365242.37404, 0.05169, -0.00411, -0.00057),
    "june_solstice": (2451716.56767, 365241.62603, 0.00325, 0.00888, -0.00030),
    "september_equinox": (2451810.21715, 365242.01767, -0.11575, 0.00337, 0.00078),
    "december_solstice": (2451900.05952, 365242.74049, -0.06223, -0.00823, 0.00032),
}


def season_instant(key: str, year: int) -> datetime | None:
    """The UTC instant of an equinox or solstice: Meeus's mean instant plus
    his 24 periodic terms -- within a couple of minutes of the published
    instants (checked for 2026), so the LOCAL date is right except within
    those minutes of midnight. None for another key."""
    import math
    c = _SEASONS.get(key)
    if c is None:
        return None
    y = (year - 2000) / 1000
    jde0 = c[0] + c[1] * y + c[2] * y ** 2 + c[3] * y ** 3 + c[4] * y ** 4
    t = (jde0 - 2451545.0) / 36525
    w = math.radians(35999.373 * t - 2.47)
    dl = 1 + 0.0334 * math.cos(w) + 0.0007 * math.cos(2 * w)
    jde = jde0 + 0.00001 * _periodic(t) / dl
    # JD 2440587.5 = 1970-01-01T00:00 UTC (TT - UTC, about 69 s, ignored)
    return datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(days=jde - 2440587.5)


#: Meeus table 27.B: the 24 periodic terms (A, B, C) of S = sum A cos(B + C T).
_PERIODIC = (
    (485, 324.96, 1934.136), (203, 337.23, 32964.467), (199, 342.08, 20.186),
    (182, 27.85, 445267.112), (156, 73.14, 45036.886), (136, 171.52, 22518.443),
    (77, 222.54, 65928.934), (74, 296.72, 3034.906), (70, 243.58, 9037.513),
    (58, 119.81, 33718.147), (52, 297.17, 150.678), (50, 21.02, 2281.226),
    (45, 247.54, 29929.562), (44, 325.15, 31555.956), (29, 60.93, 4443.417),
    (18, 155.12, 67555.328), (17, 288.79, 4562.452), (16, 198.04, 62894.029),
    (14, 199.76, 31436.921), (12, 95.39, 14577.848), (12, 287.11, 31931.756),
    (12, 320.81, 34777.259), (9, 227.73, 1222.114), (8, 15.45, 16859.074),
)


def _periodic(t: float) -> float:
    import math
    return sum(a * math.cos(math.radians(b + c * t)) for a, b, c in _PERIODIC)
