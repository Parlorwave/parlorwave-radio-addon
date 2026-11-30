"""What the station OWES this break, and whether a draft paid it.

Parlorwave has two layers, and only one of them is the model's:

    REQUIRED PROGRAMMING   the previous track, the clock, the next track,
                           weather when weather is due, a calendar event
                           when one is due
    OPTIONAL ENRICHMENT    grounded music knowledge, personality, colour

The writer is responsible for the second. It was never meant to be
authoritative over the first, and without this ledger it quietly was: a
model that answered SAY_NOTHING, or whose draft failed a grounding guard,
took the whole break down with it -- including a weather reading that was
due and a calendar event the listener had asked to be reminded of. A
listener heard silence and had no way to know the station had decided to
speak.

This module is the ledger that separates the two. It states the
obligations for one slot and judges a finished text against them; it
decides nothing about transport, renders nothing, and calls no model.
Every judgement is delegated to the checker that already owns it:

    station_time / weather   service_presence.omitted (the same detectors
                             the airing ledger uses, so a FABRICATED clock
                             is an omission and not a time check)
    calendar                 smart_dj.calendar_spoken (the same anchor test
                             the calendar mark commit uses)
    track anchors            smart_dj._names_in, via `names_music`

Nothing here widens any authority: an obligation exists only when the
value behind it was already resolved and offered by the machinery that
owns it.

THE ASYMMETRY THAT MATTERS. An unmet obligation never relaxes a guard and
never earns a second model call. It only decides WHO hosts this break --
the model's richer draft, or the deterministic floor that is guaranteed to
pay every obligation it can. A rich draft that pays its obligations still
wins; a rich draft that does not loses to a competent host.
"""

from __future__ import annotations

import logging
import re
from typing import Any

logger = logging.getLogger("musicbrain")

#: Obligation names. Kept as plain strings because they travel into
#: telemetry and forensics, where a reader needs them to mean something.
ENDING = "ending_track"
NEXT = "next_track"
STATION_TIME = "station_time"
WEATHER = "weather"
CALENDAR = "calendar"
#: Calendar announcements: a plain ANNOUNCE riding this break. Owed
#: whenever the render context carries `announcement_required`; paid only
#: when announce_copy.delivery_problem finds the whole message in the words.
ANNOUNCEMENT = "announcement"

#: Planner SAY_NOTHING reasons that are ENRICHMENT-level: the model had
#: nothing worth adding, or what it added was not true. Neither is a
#: reason for the STATION to stop hosting, so these fall through to the
#: required-hosting floor instead of cancelling the break.
#:
#: Listed exhaustively on purpose. A reason code added later is NOT
#: enrichment-level by default: it keeps the old conservative behaviour
#: (a clean decline) until someone classifies it here deliberately. For a
#: live station that is the safe direction to fail in.
ENRICHMENT_DECLINES = frozenset({
    # the model's own choice, and the guards' verdicts on its draft
    "model_said_nothing",
    "thin_fact_payload", "no_hosting_payload", "no_hosting_anchor",
    "dangling_forward_reference",
    # the renderer's own hosting test, now asked at the PLANNER
    # (smart_dj.FAIL_HOSTING_SHORTFALL): true copy that does not host the
    # slot and cannot be completed; the floor hosts it, as it always did
    "hosting_shortfall",
    # a trend or comparison about the weather the packet never supplied
    # (smart_dj.FAIL_WEATHER_TREND): the floor states the reading instead
    "weather_trend_claim",
    "ungrounded_claim", "ungrounded_text", "guard_rejected",
    "fact_reference_mismatch", "fact_subject_not_said",
    "fact_value_not_said", "fact_relationship_drift",
    # a clock the station did not supply (smart_dj.FAIL_UNSUPPLIED_CLOCK):
    # the floor states the time only when it is owed, and then exactly
    "unsupplied_clock",
    "self_reference", "empty_text", "invalid_result",
    "unknown_kind", "kind_not_eligible",
    # the provider failed to answer at all. The station still owes the
    # slot, and the floor costs no model call, so silence would be a
    # self-inflicted outage rather than editorial restraint.
    "timeout", "provider_error",
    # no song facts reached the packet: listed so the intent is explicit,
    # though `obligations` will find nothing to host and the floor
    # abstains on its own.
    "no_material",
    # the opt-in P2 writer's own refusals (smart_dj.FAIL_TRUNCATED,
    # FAIL_STAGE): a reply cut off at the token cap, or one carrying a
    # spoken stage direction / emote / markdown structure. The copy is
    # refused, never patched, and the floor takes the slot.
    "truncated_generation", "spoken_stage_direction",
    # its content screen (smart_dj.FAIL_CALENDAR, FAIL_MUSIC_CLAIM): the
    # listener's calendar framed as anyone else's, or an unsupported music
    # claim. The floor carries the owed calendar item itself.
    "calendar_misattribution", "unsupported_music_claim",
    # P2 never writes a break that owes the listener's calendar entry
    # (smart_dj.FAIL_P2_CALENDAR): the floor hosts it, in the listener's
    # framing, with every other owed item.
    "p2_calendar_deterministic",
    # the P2 specifics lock (smart_dj.FAIL_SPECIFICS): a name, title, place,
    # year or quantity the break was never given.
    "unsupplied_specifics",
    # Calendar announcements (smart_dj.FAIL_ANNOUNCEMENT*): the draft did
    # not carry the riding message whole, or tagged it on after the next
    # song. The floor reads it verbatim instead.
    "announcement_not_delivered", "announcement_after_outro",
})


def verifiable(name: str | None) -> bool:
    """Can we actually TELL whether a text named this track?

    The identity matcher skips names shorter than
    `smart_dj.ANCHOR_NAME_MIN`, because a two-character title cannot be
    told apart from ordinary words. A name that is entirely unmatchable
    can never be proved spoken, so demanding it would fail every draft
    forever and hand every slot to the floor for a reason no listener
    could hear. Same rule as everywhere else here: what cannot be
    grounded is not asserted.
    """
    import smart_dj
    if not name:
        return False
    import break_packet
    artist, _, title = str(name).partition(" - ")
    return any(len(smart_dj._norm(part)) >= smart_dj.ANCHOR_NAME_MIN
               for part in (artist, break_packet.spoken_title(title)) if part)


def obligations(context: dict[str, Any] | None,
                max_words: int | None = None) -> list[str]:
    """What THIS slot owes the listener, from the render context alone.

    An obligation appears only when the value behind it is already
    resolved and offered: the ending/next names the scheduler captured
    from live queue state, the clock and weather that service_presence
    ruled due for this break, and the one calendar event dj_context found
    inside an unused band. Nothing is inferred here -- if the scheduler
    could not resolve a next track, the station does not owe one.
    """
    import service_presence
    ctx = context or {}
    out: list[str] = []
    if ctx.get("pre_name") and verifiable(ctx.get("pre_name")):
        out.append(ENDING)
    if ctx.get("post_name") and verifiable(ctx.get("post_name")):
        out.append(NEXT)
    try:
        for concept in service_presence.due(ctx, max_words):
            out.append(STATION_TIME if concept == "station_time" else WEATHER)
    except Exception:  # noqa: BLE001 - an obligation ledger never raises
        logger.debug("service presence due() unavailable", exc_info=True)
    if isinstance(ctx.get("calendar_event"), dict) and (
            ctx["calendar_event"].get("title")):
        out.append(CALENDAR)
    if announcement_message(ctx):
        out.append(ANNOUNCEMENT)
    return out


def announcement_message(context: dict[str, Any] | None) -> str | None:
    """The message a riding announcement requires, or None."""
    req = (context or {}).get("announcement_required")
    msg = req.get("message") if isinstance(req, dict) else None
    return str(msg) if isinstance(msg, str) and msg.strip() else None


def announcement_unpaid(text: str, context: dict[str, Any] | None) -> bool:
    msg = announcement_message(context)
    if not msg:
        return False
    import announce_copy
    return announce_copy.delivery_problem(msg, text or "") is not None


def names_music(text: str, name: str | None) -> bool:
    """Did `text` name this track -- by artist or by title? Delegates to
    the planner's own identity matcher so the hosting floor and the
    planner's anchor rule can never disagree about what 'named' means."""
    import break_packet
    import smart_dj
    if not text or not name:
        return False
    artist, _, title = str(name).partition(" - ")
    # The SPOKEN title, for the same reason the writers get it: a host who
    # says "Slow Ferry" has named the track, and holding them to
    # "Slow Ferry (live at the Cinder Rooms, Port Avel - spring
    # 2011)" would mark a correct handoff unpaid.
    packet = {"music": [{"role": "ending", "artist": artist.strip(),
                         "title": break_packet.spoken_title(title)}]}
    return smart_dj._names_in(smart_dj._norm(text), packet)


def may_name(text: str, name: str | None) -> bool:
    """MIGHT `text` already name this track, in a form `names_music` cannot
    prove? The lenient twin, asked only before the STATION adds a handoff.

    `names_music` errs toward "not named" (a name shorter than
    smart_dj.ANCHOR_NAME_MIN is never matched, and the full name must
    appear), which is the safe direction for REFUSING a draft. For ADDING
    an introduction it is the unsafe one: "...and here's Qi." or "Cold
    Orchard now." for The Cold Orchard would be followed by a second
    "Up next, ..." for the same song. So a name the host may have said --
    the whole name without a leading "The", or a short name as a whole
    word in its own capitalization -- counts as named, so the station does
    not introduce it again. Erring here leaves the draft as it aired before
    the owed-next rule, never a duplicate. The floor's full ledger
    (`unmet`) and the planner's own anchor rule keep the strict matcher."""
    import break_packet
    import smart_dj
    if names_music(text, name):
        return True
    if not text or not name:
        return False
    low = smart_dj._norm(text)
    artist, _, title = str(name).partition(" - ")
    for part in (artist.strip(), break_packet.spoken_title(title.strip())):
        norm = smart_dj._norm(part)
        if not norm:
            continue
        bare = re.sub(r"^the ", "", norm)
        if (bare != norm and len(bare) >= smart_dj.ANCHOR_NAME_MIN
                and re.search(rf"(?<![a-z0-9]){re.escape(bare)}(?![a-z0-9])",
                              low)):
            return True
        if len(norm) < smart_dj.ANCHOR_NAME_MIN and re.search(
                rf"(?<![A-Za-z0-9]){re.escape(part)}(?![A-Za-z0-9])", text):
            return True
    return False


def unmet(text: str, context: dict[str, Any] | None,
          max_words: int | None = None) -> list[str]:
    """Which of this slot's obligations the finished text did NOT pay.

    THE FULL LEDGER, which is what the deterministic FLOOR is measured
    against -- it pays everything the station resolved. An accepted model
    draft is held to the much looser `draft_shortfall` instead: good
    radio copy is not a checklist.

    Judged against the words the listener will hear, exactly like the
    airing ledger: a break that cites a fact id it never said, or names
    no music at all, has paid nothing. Never raises -- a ledger failure
    must not cost a break, so it reports 'nothing unmet' and lets the
    draft stand.
    """
    owed = obligations(context, max_words)
    if not owed or not (text or "").strip():
        return list(owed)
    ctx = context or {}
    missing: list[str] = []
    try:
        if ENDING in owed and not names_music(text, ctx.get("pre_name")):
            missing.append(ENDING)
        if NEXT in owed and not names_music(text, ctx.get("post_name")):
            missing.append(NEXT)
        if STATION_TIME in owed or WEATHER in owed:
            import service_presence
            for concept in service_presence.omitted(text, ctx, max_words):
                missing.append(STATION_TIME if concept == "station_time"
                               else WEATHER)
        if CALENDAR in owed:
            import smart_dj
            if not smart_dj.calendar_spoken(
                    text, {"calendar": ctx["calendar_event"]}):
                missing.append(CALENDAR)
        if ANNOUNCEMENT in owed and announcement_unpaid(text, ctx):
            missing.append(ANNOUNCEMENT)
    except Exception:  # noqa: BLE001
        logger.warning("required-hosting ledger failed (draft stands)",
                       exc_info=True)
        return []
    return missing


#: Why an ACCEPTED draft did not satisfy the hosted slot.
NO_MUSIC_ANCHOR = "music_anchor"
NO_HOSTING_PAYLOAD = "hosting_payload"
INTERNAL_META = "internal_meta"

#: The station's own bookkeeping, said out loud: a draft such as
#: "Quarter past seven, and the time is due" -- which is the prompt's heading
#: echoed back to the listener. Nothing a host says on air describes a
#: requirement, a schedule of duties or the act of handing over.
_META_RE = re.compile(
    r"\b(?:time|clock|time check|weather|forecast|calendar)\s+"
    r"(?:is|was|'s|are)\s+(?:now\s+)?(?:due|owed|required)\b"
    r"|\brequired\s+(?:service|hosting|programming|reading)\b"
    r"|\bstation\s+service\b"
    r"|\bhand(?:ing)?\s+it\s+(?:back\s+)?over\b")


def internal_meta(text: str) -> bool:
    """Does the copy talk about the station's obligations instead of
    meeting them?"""
    return bool(_META_RE.search((text or "").lower()))


def spoken_service(text: str, context: dict[str, Any] | None) -> set[str]:
    """Which live service readings the text genuinely put on air -- the
    same detectors the airing ledger uses, never a string search."""
    try:
        import dj_context
        heard = set(dj_context.spoken_service_concepts(text, context or {}))
    except Exception:  # noqa: BLE001
        return set()
    ctx = context or {}
    try:
        import smart_dj
        if isinstance(ctx.get("calendar_event"), dict) and \
                smart_dj.calendar_spoken(text, {"calendar": ctx["calendar_event"]}):
            heard.add(CALENDAR)
    except Exception:  # noqa: BLE001
        pass
    return heard


def calendar_time_said(text: str, context: dict[str, Any] | None) -> bool:
    """Did the copy say WHEN the timed entry is -- its start (any clock
    reading of the same hour and minute) or its lead ("about 2 hours from
    now")? An all-day entry, or a record with neither, owes only its title.
    Asked only of copy the length backstop cut (calendar_cut): natural
    copy the writer chose ("one more, then the airport run") is not held
    to a clock reading."""
    cal = (context or {}).get("calendar_event")
    if not isinstance(cal, dict) or cal.get("all_day"):
        return True
    start = str(cal.get("start_time") or "").strip()
    lead = str(cal.get("lead") or "").strip()
    if not start and not lead:
        return True
    try:
        import smart_dj
        if lead and smart_dj._norm(lead) and \
                smart_dj._norm(lead) in smart_dj._norm(text or ""):
            return True
        if start:
            said = smart_dj.clock_tokens(text or "")
            for hour, minute, mer in smart_dj.clock_tokens(start):
                for h2, m2, mer2 in said:
                    if hour == h2 and minute == m2 and \
                            (mer is None or mer2 is None or mer == mer2):
                        return True
    except Exception:  # noqa: BLE001 - unjudgeable: the floor is safe
        logger.warning("calendar time check failed (floor hosts)",
                       exc_info=True)
    return False


def calendar_cut(raw: str | None, spoken: str | None, max_words: int | None,
                 context: dict[str, Any] | None) -> bool:
    """Did the 2xN length backstop (dj_engine._clean_spoken) cut MODEL copy
    that owes a timed calendar entry, and take the entry's time with it?

    11-17 word-limit audit, paths B and B': the cut could keep the title
    and drop the time, the title-only anchor test then passed the copy, and
    the band was spent on a reminder with no time -- silently. True means
    the copy is short of the calendar and the deterministic floor hosts
    (it says the title and the time). Copy the backstop never cut is not
    judged here at all. Never raises (False)."""
    try:
        cal = (context or {}).get("calendar_event")
        if not isinstance(cal, dict) or not max_words:
            return False
        words = re.sub(r"[\*_#`>\[\]]", " ", raw or "").split()
        if len(words) <= 2 * int(max_words):
            return False                       # the backstop did not cut
        return not calendar_time_said(spoken or "", context)
    except Exception:  # noqa: BLE001
        logger.warning("calendar cut check failed (draft stands)",
                       exc_info=True)
        return False


def draft_shortfall(text: str, context: dict[str, Any] | None,
                    max_words: int | None = None) -> list[str]:
    """Why this ACCEPTED draft does not get to satisfy the hosted slot.

    A DIFFERENT and much looser question than `unmet`. `unmet` asks what
    the floor should pay; this asks only whether the model's own copy is
    real radio. Smart DJ is allowed to be naturally good without
    following a script, so:

      * the OUTGOING track is NOT required. "It has cooled off a
        little, 60 degrees now, so here is a change of scene, from
        Wren Hollis" is valid hosting: grounded, forward,
        and it never names the song that just ended.
      * ONE music anchor keeps the draft -- previous OR next. A draft
        anchored only on the song that ENDED is still the host's, but
        the slot owes the listener the NEXT track the scheduler resolved
        (an observed break recalled an earlier artist, read the clock
        and the weather, and handed over to nothing). That is reported
        as `NEXT`, a COMPLETABLE shortfall:
        the station appends its own handoff and the host's words air.
        A next track the station never resolved is never owed, so
        nothing is invented.

    (The CLOCK used to be optional here too. That let Smart breaks air
    in slots that owed the time -- with no time at all, with only "this
    morning", or with an approximation. A due
    clock is a station duty like weather, so it is now judged below.)

    What still fails, because it is not hosting:
      * no music anchor at all ("It's mild and cloudy.")
      * a trivia fragment with no hosting payload: it names the outgoing
        artist but points nowhere and carries no live reading ("Ada
        Venn played in The Lantern Quarter."). A break that names what
        is NEXT, or carries a weather/clock/calendar reading, is
        oriented in the moment; one that does neither is a fact read
        aloud over a transition it never mentions.
      * a DUE service obligation the copy skipped -- the clock, weather
        or a calendar event. Those are the station's duties, not the
        model's taste. A due clock is paid only by the supplied time said
        exactly once and unhedged (`dj_context.spoken_clock`, the same
        rule the ledger records `clock_aired` by): "this morning", "close
        to 7:15 AM" or a second time check is not a time check.
      * copy that narrates the station's bookkeeping ("the time is due",
        "required service", "I'll hand it over") instead of hosting.

    Never raises: a ledger failure lets the draft stand.
    """
    ctx = context or {}
    if not (text or "").strip():
        return [NO_MUSIC_ANCHOR]
    try:
        owed = obligations(ctx, max_words)
        out: list[str] = []
        # `may_name`, not `names_music`: a draft whose host may already have
        # said the name (a short name, or one without its leading "The")
        # is anchored -- the station must not introduce that song again
        has_ending = ENDING in owed and may_name(text, ctx.get("pre_name"))
        has_next = NEXT in owed and may_name(text, ctx.get("post_name"))
        track_context = ENDING in owed or NEXT in owed
        if track_context and not (has_ending or has_next):
            out.append(NO_MUSIC_ANCHOR)
        heard = spoken_service(text, ctx)
        situational = bool(heard) or has_next
        if track_context and (has_ending or has_next) and not situational:
            # named the outgoing song and nothing else: a fact fragment
            out.append(NO_HOSTING_PAYLOAD)
        if NEXT in owed and not has_next and not out:
            # anchored on the ending only: the handoff the slot owes.
            # (An anchor or payload shortfall above already means the
            # same handoff, so it is not listed twice.)
            out.append(NEXT)
        # the station's own duties, which the model does not get to skip
        if STATION_TIME in owed:
            import dj_context
            if dj_context.spoken_clock(text, ctx) is None:
                out.append(STATION_TIME)
        if WEATHER in owed and "weather" not in heard:
            out.append(WEATHER)
        if CALENDAR in owed and CALENDAR not in heard:
            out.append(CALENDAR)
        # the operator's message is never optional: the whole of it, or the
        # floor delivers it verbatim
        if ANNOUNCEMENT in owed and announcement_unpaid(text, ctx):
            out.append(ANNOUNCEMENT)
        if internal_meta(text):
            out.append(INTERNAL_META)
        return out
    except Exception:  # noqa: BLE001
        logger.warning("required-hosting draft check failed (draft stands)",
                       exc_info=True)
        return []


def hostable(context: dict[str, Any] | None) -> bool:
    """Is there authoritative material for a truthful minimum host?

    One track identity is the floor: the deterministic writer can say
    'That was X' or 'Up next, Y', and either is legitimate radio. With
    neither there is nothing truthful to say and the station stays quiet
    -- which is the ONE silence this design preserves on the
    enrichment-decline path.
    """
    ctx = context or {}
    return bool(ctx.get("pre_name") or ctx.get("post_name")
                or announcement_message(ctx))


# --- complete, don't replace -------------------------------------------------
#: The shortfalls a Smart draft may be COMPLETED for. All three are station
#: duties the deterministic floor would state in fixed words from the same
#: supplied values: the clock, the weather reading, and -- since the
#: writer/renderer contract review of 2026-10-29 -- the MUSIC ANCHOR, a
#: handoff to the next track (or the one that ended) from the authoritative
#: names, for a draft that hosted its reading and named no song, or (the
#: HOSTING PAYLOAD) a grounded fact line that named the outgoing song and
#: pointed nowhere: the same handoff, to the NEXT track, makes it hosting.
#: Since the 2026-11-06 fix for a break that handed over to nothing, the owed
#: NEXT track itself (a draft anchored on the ending only) is completed the
#: same way.
#: Everything else (a skipped calendar event, bookkeeping) still hands the
#: slot to the floor.
COMPLETABLE = frozenset({STATION_TIME, WEATHER, NO_MUSIC_ANCHOR,
                         NO_HOSTING_PAYLOAD, NEXT})

#: The shortfalls a handoff pays -- the MUSIC-ANCHOR class. The free-text
#: writer path is held to this class only (dj_engine._llm_copy): its clock
#: and weather keep their own repair-rerender contract. NO_HOSTING_PAYLOAD
#: and NEXT already have the outgoing song in the draft, so only the NEXT
#: track can complete them without saying that song twice.
HANDOFF_SHORTFALLS = frozenset({NO_MUSIC_ANCHOR, NO_HOSTING_PAYLOAD, NEXT})
_HANDOFF_SHORTFALLS = HANDOFF_SHORTFALLS
_NEXT_ONLY_SHORTFALLS = frozenset({NO_HOSTING_PAYLOAD, NEXT})


def _handoff_clause(ctx: dict[str, Any], next_only: bool = False,
                    bare: bool = False) -> str | None:
    """The floor's handoff from the authoritative names only: the next
    track when the context holds one ("Up next, Wren Hollis with Quarry
    Light."), else -- unless `next_only` -- the track that ended ("That was
    ..."). `bare` names the artist alone ("Up next, Wren Hollis."), the
    shorter shape for a draft that has spent nearly its whole budget. None
    when no usable name is verifiable -- then nothing can anchor the
    draft."""
    import break_packet
    shapes = [("post_name", "Up next, {a} with {t}.", "Up next, {a}.")]
    if not next_only:
        shapes.append(("pre_name", "That was {a} with {t}.", "That was {a}."))
    for key, shape, short in shapes:
        name = str(ctx.get(key) or "").strip()
        if not name or not verifiable(name):
            continue
        artist, _, title = name.partition(" - ")
        artist, title = artist.strip(), break_packet.spoken_title(title.strip())
        if artist and title and not bare:
            return shape.format(a=artist, t=title)
        if artist:
            return short.format(a=artist)
    return None


def _completion_clause(missing: list[str], ctx: dict[str, Any],
                       draft: str = "", bare: bool = False) -> str | None:
    """The floor's own wording for what is missing, from supplied values
    only: deterministic_writer's CLOCK ('clock.its' / 'clock.the_time_is')
    and WEATHER ('wx.outside' / 'wx.currently') shapes, joined as the
    floor's combined templates join them, and the HANDOFF (_handoff_clause)
    last, as the floor ends a break. When the draft already says "it's",
    the alternate shapes keep two sentences from opening alike."""
    import deterministic_writer
    said_its = bool(re.search(r"\bit[\u2019']s\b", draft or "", re.I))
    clock = str(ctx.get("station_time") or "").strip()
    wx = deterministic_writer._weather_clause(
        str(ctx.get("current_weather") or ""))
    need_clock, need_wx = STATION_TIME in missing, WEATHER in missing
    if (need_clock and not clock) or (need_wx and not wx):
        return None
    service = None
    if need_clock and need_wx:
        service = f"It's {clock}, and it's {wx} outside."
    elif need_clock:
        service = f"The time is {clock}." if said_its else f"It's {clock}."
    elif need_wx:
        service = (f"Currently {wx}." if said_its else f"It's {wx} outside.")
    if not (set(missing) & _HANDOFF_SHORTFALLS):
        return service
    handoff = _handoff_clause(
        ctx, next_only=bool(set(missing) & _NEXT_ONLY_SHORTFALLS), bare=bare)
    if not handoff:
        return None
    return f"{service} {handoff}" if service else handoff


def _supplied_clock_texts(ctx: dict[str, Any]) -> list[str]:
    """The lines the STATION supplied that may carry a clock of their own:
    the riding announcement, the forecast (an overnight low "around 8 PM"),
    the daylight line and the calendar entry's start. A clock from one of
    them is the station's reading, not a rival time check (Lab 10-30 C5)."""
    cal = ctx.get("calendar_event") if isinstance(
        ctx.get("calendar_event"), dict) else {}
    return [str(t) for t in (announcement_message(ctx),
                             ctx.get("current_weather"),
                             ctx.get("daylight_line"),
                             cal.get("start_time"), cal.get("lead"))
            if t]


def _bare_station_clock(text: str, clock: str) -> tuple[int, int] | None:
    """The span of the ONE clock in `text` that states the station's hour
    and minute without a meridiem ("One forty on the station clock", "two
    oh eight"), else None.

    The planner accepts such a clock as the supplied one; the renderer does
    not count it paid (a meridiem-less clock is no verified delivery), and
    the completion then refused to add the time beside it. Three detectors,
    three verdicts on one draft (Lab 2026-11-08, F4: two observed breaks
    floored). It is the right minute, so the station restates it in
    its own form in place -- the listener hears one clock, the supplied
    one. Whether a bare clock alone pays the time stays the Owner's (O3):
    this changes what airs only by adding the meridiem."""
    import smart_dj
    station = smart_dj.clock_tokens(clock)
    if len(station) != 1:
        return None
    hour, minute, _ = station[0]
    spans: list[tuple[int, int]] = []
    for rx in (smart_dj._CLOCK_TOKEN_RE, smart_dj._SPELLED_CLOCK_RE):
        for m in rx.finditer(text or ""):
            if m.end() <= m.start():
                continue
            seen = smart_dj.clock_tokens(m.group(0))
            # the spelled pattern runs on over the space before a meridiem
            end = m.start() + len(m.group(0).rstrip())
            if seen == [(hour, minute, None)] and not any(
                    a < end and m.start() < b for a, b in spans):
                spans.append((m.start(), end))
    return spans[0] if len(spans) == 1 else None


def complete_service(text: str, missing: list[str],
                     context: dict[str, Any] | None,
                     max_words: int | None = None,
                     scope: frozenset[str] | None = None
                     ) -> tuple[str | None, dict[str, Any]]:
    """An otherwise valid Smart draft that skipped ONLY a due clock, due
    weather and/or the music anchor (a handoff), completed with the floor's
    authoritative wording -- or (None, why) when it cannot be done safely.

    WHY. A shortfall used to hand the whole slot to the floor, and that
    threw away good drafts (a career-span line such as "Cold Orchard
    formed in '86, and Gullwing arrived nineteen years on"; a
    shared release year; a producer credit) to air a
    template that dropped their facts. The obligation is the station's, so
    the station can pay it in its own words without discarding the host's.

    Safety, in order:
      * only COMPLETABLE shortfalls, and only from supplied values;
      * the draft must state NO clock (when the clock is missing) and NO
        temperature reading (when the weather is): a second, different
        reading beside the authoritative one is a contradiction, so that
        draft still goes to the floor;
      * ORDER: the clause goes before the closing handoff when the last
        sentence names the next track ("...It's 8:40 PM. Here's Cold
        Orchard."), otherwise at the end;
      * the whole stays inside the word budget;
      * and the completed text must have NO shortfall at all, judged by the
        same `draft_shortfall` that refused the draft -- within `scope`
        when the caller judges only one class of shortfall (the free-text
        path and HANDOFF_SHORTFALLS). The caller re-runs the authority
        guard on it as well.
    Never raises."""
    ctx = context or {}
    info: dict[str, Any] = {"missing": list(missing or [])}
    try:
        import smart_dj
        if not missing or not set(missing) <= COMPLETABLE:
            return None, {**info, "refused": "not_completable"}
        clause = _completion_clause(list(missing), ctx, text)
        if not clause:
            return None, {**info, "refused": "no_supplied_value"}
        if STATION_TIME in missing:
            # a clock in the draft might be a wrong time check; the times the
            # station itself supplied -- the riding announcement's, the
            # forecast's, the calendar entry's -- are not (C5)
            own: set = set()
            for line in _supplied_clock_texts(ctx):
                own.update(smart_dj.clock_tokens(line))
            rivals = [c for c in smart_dj.clock_tokens(text) if c not in own]
            if rivals:
                clock = str(ctx.get("station_time") or "").strip()
                span = _bare_station_clock(text, clock) if clock else None
                if span is None or len(rivals) != 1:
                    return None, {**info, "refused": "draft_states_a_clock"}
                # the right minute said without a meridiem (F4): restated
                # in the station's form, where the host said it
                text = text[:span[0]] + clock + text[span[1]:]
                info["clock_restated"] = clock
                missing = [m for m in missing if m != STATION_TIME]
                if not missing:
                    still = draft_shortfall(text, ctx, max_words)
                    if scope is not None:
                        still = [s for s in still if s in scope]
                    if still:
                        return None, {**info, "refused": "still_short",
                                      "still": still}
                    return text, {**info, "clause": None,
                                  "position": "in_place"}
                clause = _completion_clause(list(missing), ctx, text)
                if not clause:
                    return None, {**info, "refused": "no_supplied_value"}
        if WEATHER in missing and smart_dj._RECENT_TEMP_RE.search(text):
            return None, {**info, "refused": "draft_states_a_reading"}
        if NO_MUSIC_ANCHOR in missing and (
                names_music(text, ctx.get("pre_name"))
                or may_name(text, ctx.get("post_name"))):
            # a draft that names a track has an anchor; "missing" was wrong
            # (and one that may already name the next track must not have
            # it introduced a second time)
            return None, {**info, "refused": "draft_names_a_track"}
        if (set(missing) & _NEXT_ONLY_SHORTFALLS) and \
                may_name(text, ctx.get("post_name")):
            # it already points at the next track; "missing" was wrong
            return None, {**info, "refused": "draft_names_a_track"}

        def _join(clause: str) -> tuple[str, str]:
            sentences = [s for s in smart_dj._SENTENCE_SPLIT_RE.split(
                (text or "").strip()) if s]
            if (len(sentences) > 1
                    and names_music(sentences[-1], ctx.get("post_name"))):
                sentences.insert(len(sentences) - 1, clause)
                return " ".join(sentences), "before_handoff"
            last = sentences[-1] if sentences else ""
            if last and last[-1] not in ".!?…'\"’”":
                sentences[-1] = last + "."
            sentences.append(clause)
            return " ".join(sentences), "end"

        out, position = _join(clause)
        if max_words and len(out.split()) > int(max_words):
            # a draft that spent nearly its whole budget still gets the
            # handoff, in the artist-only shape, before the floor takes it
            shorter = (_completion_clause(list(missing), ctx, text, bare=True)
                       if set(missing) & _HANDOFF_SHORTFALLS else None)
            if shorter and shorter != clause:
                clause = shorter
                out, position = _join(clause)
            if len(out.split()) > int(max_words):
                return None, {**info, "refused": "over_budget"}
        still = draft_shortfall(out, ctx, max_words)
        if scope is not None:
            still = [s for s in still if s in scope]
        if still:
            return None, {**info, "refused": "still_short", "still": still}
        return out, {**info, "clause": clause, "position": position}
    except Exception:  # noqa: BLE001
        logger.warning("service completion failed (floor takes the slot)",
                       exc_info=True)
        return None, {**info, "refused": "error"}
