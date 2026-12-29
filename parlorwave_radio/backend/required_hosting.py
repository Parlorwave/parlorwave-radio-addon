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
#: WX-D4 (Weather Intelligence): a SIGNIFICANT forecast development selected
#: for this break (service_presence sets `forecast_owed`). Owed only with
#: the supplied wording in hand; paid only when the airing detector credits
#: it (dj_context.forecast_aired_sig), the same rule the ledger records by.
FORECAST = "weather_forecast"
CALENDAR = "calendar"
#: Calendar announcements: a plain ANNOUNCE riding this break. Owed
#: whenever the render context carries `announcement_required`; paid only
#: when announce_copy.delivery_problem finds the whole message in the words.
ANNOUNCEMENT = "announcement"
#: Request-aware hosting: an accepted request whose own song this break
#: introduces or follows (render context `request_ack`, request_hosting.due).
#: Paid only when request_hosting.spoken finds the request in the words.
REQUEST = "request_ack"
#: Seasonal alongside Smart DJ (Owner 12-01, the narrow hybrid): the
#: clock-change reminder on its evening, on a break whose Seasonal moment the
#: scheduler withheld from the writing model (render context
#: `seasonal_reminder`, dj_engine._withhold_seasonal). The model is never told
#: it is owed. Paid only by the station's own built-in sentence, verbatim: the
#: station completes it into an accepted draft (complete_service) or the
#: built-in host takes the break.
SEASONAL_REMINDER = "seasonal_reminder"
#: Station Sign-On: the welcome back that opens the first break after the
#: listener came back (render context `sign_on` with its `line`,
#: station_sign_on.bind) -- a greeting for the daypart, the station's name
#: and the day. Paid when the words greet the listener, name the station and
#: say the supplied weekday (`sign_on_spoken`); completed with the station's
#: own sentence as the opener, else the floor opens with it.
SIGN_ON = "sign_on"
#: Station Sign-On calendar coverage (Owner 12-04): the entries a
#: welcome-back break names AFTER its lead `calendar_event` (render context
#: `sign_on.calendar_more`, station_sign_on.calendar_choice). Paid when the
#: words say every one of their titles (smart_dj.calendar_spoken, the
#: CALENDAR test); not completable -- the floor names them.
SIGN_ON_CALENDAR = "sign_on_calendar"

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
    # a draft ending on an ellipsis, or one reusing a recent break's phrase
    # (smart_dj.FAIL_UNFINISHED, FAIL_REPEATED): the floor hosts the slot
    "unfinished_draft", "repeated_recent_phrasing",
    # every sentence in another language (smart_dj.FAIL_OFF_LANGUAGE)
    "off_language",
    # a countdown the packet did not time for that event, in every
    # sentence (smart_dj.FAIL_UNSUPPLIED_COUNTDOWN)
    "unsupplied_countdown",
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
    # Station Sign-On (smart_dj.FAIL_SIGN_ON_CALENDAR_PLACEMENT): a
    # welcome-back draft that said the calendar after the next song's
    # introduction. The floor hosts, the next song last.
    "sign_on_calendar_after_outro",
    # ... and the same for any break (Owner 12-05,
    # smart_dj.FAIL_CALENDAR_PLACEMENT): the calendar is said before the
    # next song's introduction, which is the last thing said.
    "calendar_after_outro",
    # Seasonal Awareness (smart_dj.FAIL_SEASONAL): a holiday claim the break
    # was not given, a wrong countdown or presumed plans. The floor hosts.
    "seasonal_claim_unsupported",
    # Request-aware hosting (smart_dj.FAIL_REQUEST*): the draft skipped the
    # due acknowledgment, or claimed a request -- or a requester -- the
    # station does not have. The floor says it in the station's own words.
    "request_not_acknowledged", "request_claim_invented",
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
    if forecast_owed(ctx):
        out.append(FORECAST)
    if isinstance(ctx.get("calendar_event"), dict) and (
            ctx["calendar_event"].get("title")):
        out.append(CALENDAR)
    if announcement_message(ctx):
        out.append(ANNOUNCEMENT)
    if isinstance(ctx.get("request_ack"), dict) and ctx["request_ack"].get("what"):
        out.append(REQUEST)
    if seasonal_reminder_line(ctx):
        out.append(SEASONAL_REMINDER)
    if sign_on_line(ctx):
        out.append(SIGN_ON)
    if sign_on_calendar(ctx):
        out.append(SIGN_ON_CALENDAR)
    return out


def sign_on_calendar(context: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The calendar entries a welcome-back break owes by name after its
    lead entry (station_sign_on.calendar_choice), or []. Only beside a
    lead: the extra entries never ride without it."""
    ctx = context or {}
    so = ctx.get("sign_on")
    if not isinstance(so, dict) or not (
            isinstance(ctx.get("calendar_event"), dict)
            and ctx["calendar_event"].get("title")):
        return []
    return [e for e in so.get("calendar_more") or ()
            if isinstance(e, dict) and str(e.get("title") or "").strip()]


# --- the DJ's own words -------------------------------------------------------
#
# A riding announcement is the operator's text, not the DJ's. Read word for
# word inside a break (the built-in host always reads it so; with Integrated
# Announcements an exact-words message is read so by every writer), it must
# neither pay nor break a hosting obligation: "Good morning, breakfast is
# ready" at 8 PM is not the DJ greeting for the wrong part of the day, and
# "welcome" inside a message is not the station's welcome back. The welcome
# and calendar checks below therefore judge the text with the message's own
# run of words blanked out. Nothing here edits what airs.

_OWN_TOKEN_RE = re.compile(r"[^\W_]+(?:['\u2019][^\W_]+)*")


def message_run(message: str | None, text: str | None) -> tuple[int, int] | None:
    """(start, end) offsets in `text` of the riding message read word for
    word, or None: Integrated Announcements' own rule
    (`announce_copy.verbatim_span`), one implementation."""
    if not (message or "").strip() or not text:
        return None
    import announce_copy
    return announce_copy.verbatim_span(message, text)


def own_words(text: str | None, message: str | None) -> str:
    """`text` with the riding message's word-for-word run blanked to
    spaces (same length, so offsets still line up); unchanged when there is
    no message or it is not there word for word."""
    text = text or ""
    span = message_run(message, text)
    if span is None:
        return text
    return text[:span[0]] + " " * (span[1] - span[0]) + text[span[1]:]


def dj_own_text(text: str | None, context: dict[str, Any] | None) -> str:
    """own_words for this break's riding announcement, if any."""
    return own_words(text, announcement_message(context))


def sign_on_calendar_unsaid(text: str, context: dict[str, Any] | None
                            ) -> list[str]:
    """The titles of the owed welcome-back entries the DJ's words did not
    say (the CALENDAR anchor test, entry by entry). A title inside a riding
    announcement's own words is not the DJ saying the entry."""
    import smart_dj
    text = dj_own_text(text, context)
    return [str(e["title"]) for e in sign_on_calendar(context)
            if not smart_dj.calendar_spoken(text, {"calendar": e})]


def sign_on_line(context: dict[str, Any] | None) -> str | None:
    """The station's welcome-back sentence this break owes, or None."""
    so = (context or {}).get("sign_on")
    line = str(so.get("line") or "").strip() if isinstance(so, dict) else ""
    return line or None


#: The greetings a welcome back may open with -- a family, not one phrase
#: (Owner 12-04): "good <part of the day>" or the part of the day alone at
#: the start of a sentence ("Morning!", "Evening, everyone") for the
#: break's own daypart, or a greeting that fits any hour. One for ANOTHER
#: part of the day ("good morning" in the evening, any "good ..." in the
#: overnight hours, 10 PM to 5 AM) is a wrong greeting, never a paid one.
_DAYPARTS = ("morning", "afternoon", "evening")
_DAYPART_GREETINGS = ("good morning", "good afternoon", "good evening",
                      "good night")
_ANY_GREETING = ("welcome", "hello", "hi there", "hey there", "greetings")


def _own_daypart(so: dict[str, Any]) -> str:
    """The welcome's own part of the day: the bound `daypart`, else read
    from its greeting ('Good evening' / 'Evening'); '' when neutral."""
    import smart_dj
    part = str(so.get("daypart") or "").strip().lower()
    if part:
        return part if part in _DAYPARTS else ""
    own = smart_dj._norm(str(so.get("greeting") or ""))
    own = own[5:] if own.startswith("good ") else own
    return own if own in _DAYPARTS else ""


def sign_on_spoken(text: str, context: dict[str, Any] | None) -> bool:
    """Did the words greet the listener, name the station and say the
    supplied weekday? Whole words, normalized; a greeting for another part
    of the day is not a greeting for this one. Judged on the text it is
    given: the DJ's own words."""
    import smart_dj
    so = (context or {}).get("sign_on")
    if not isinstance(so, dict):
        return False
    # a riding announcement's own words neither pay the welcome nor count
    # as a greeting for the wrong part of the day
    text = dj_own_text(text, context)
    low = f" {smart_dj._norm(text)} "

    def said(phrase: Any) -> bool:
        n = smart_dj._norm(str(phrase or ""))
        return bool(n) and f" {n} " in low

    if not said(so.get("station")):
        return False
    if so.get("weekday") and not said(so["weekday"]):
        return False
    part = _own_daypart(so)
    if any(said(g) for g in _DAYPART_GREETINGS if g != f"good {part}"):
        return False
    if part and (said(f"good {part}") or re.search(
            rf"(?:^|[.!?]\s+){part}\b", (text or "").strip(), re.I)):
        return True
    own = smart_dj._norm(str(so.get("greeting") or ""))
    return bool(own and own not in _DAYPARTS and said(own)) or any(
        said(g) for g in _ANY_GREETING)


def _greets(text: str, context: dict[str, Any]) -> bool:
    """Does the draft already greet, or name the station? Then the station's
    own welcome beside it would say it twice."""
    import smart_dj
    low = f" {smart_dj._norm(dj_own_text(text, context))} "
    so = context.get("sign_on") or {}
    for phrase in (*_DAYPART_GREETINGS, *_ANY_GREETING, so.get("station"),
                   context.get("station_name")):
        n = smart_dj._norm(str(phrase or ""))
        if n and f" {n} " in low:
            return True
    return False


#: Obligations the STATION owes and pays in its own words, which the writing
#: model is never told of: not counted as a writer's obligation, shortfall or
#: miss in records and diagnostics (hybrid review m4); recorded beside them
#: as `station_owned`.
STATION_OWNED = frozenset({SEASONAL_REMINDER})


def model_facing(names) -> list[str]:
    """`names` without the station-owned obligations."""
    return [n for n in (names or []) if n not in STATION_OWNED]


def station_owned(context: dict[str, Any] | None) -> dict[str, Any]:
    """{'station_owned': [...]} for a record when the break owes a
    station-owned item, else {} (records stay as they were)."""
    return ({"station_owned": [SEASONAL_REMINDER]}
            if seasonal_reminder_line(context) else {})


def seasonal_reminder_line(context: dict[str, Any] | None) -> str | None:
    """The station's own reminder sentence this break owes, or None."""
    r = (context or {}).get("seasonal_reminder")
    line = str(r.get("line") or "").strip() if isinstance(r, dict) else ""
    return line or None


def forecast_owed(context: dict[str, Any] | None) -> bool:
    """A significant forecast this break must carry (WX-D4): flagged by
    service_presence.apply, with the supplied wording and the offered
    items present. A forecast that is merely offered is never owed."""
    ctx = context or {}
    fx = ctx.get("weather_forecast")
    return bool(ctx.get("forecast_owed")
                and str(ctx.get("weather_outlook") or "").strip()
                and isinstance(fx, dict) and fx.get("items"))


def request_unpaid(text: str, context: dict[str, Any] | None) -> bool:
    import request_hosting
    # judged on the DJ's own words: "asked for" inside a riding announcement
    # read word for word is the operator's sentence, not the acknowledgment
    return not request_hosting.spoken(dj_own_text(text, context),
                                      (context or {}).get("request_ack"))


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
    if announcement_verbatim(context):
        return announce_copy.verbatim_problem(msg, text or "") is not None
    return announce_copy.delivery_problem(msg, text or "") is not None


def announcement_verbatim(context: dict[str, Any] | None) -> bool:
    """Is the riding message exact words, to be said word for word?"""
    req = (context or {}).get("announcement_required")
    return isinstance(req, dict) and bool(req.get("verbatim"))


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
        # the clock, the weather, the calendar and the request are the DJ's
        # to say: a riding announcement read word for word pays none of them
        own = dj_own_text(text, ctx)
        if ENDING in owed and not names_music(text, ctx.get("pre_name")):
            missing.append(ENDING)
        if NEXT in owed and not names_music(text, ctx.get("post_name")):
            missing.append(NEXT)
        if STATION_TIME in owed or WEATHER in owed:
            import service_presence
            for concept in service_presence.omitted(own, ctx, max_words):
                missing.append(STATION_TIME if concept == "station_time"
                               else WEATHER)
        if CALENDAR in owed:
            import smart_dj
            if not smart_dj.calendar_spoken(
                    own, {"calendar": ctx["calendar_event"]}):
                missing.append(CALENDAR)
        if ANNOUNCEMENT in owed and announcement_unpaid(text, ctx):
            missing.append(ANNOUNCEMENT)
        if FORECAST in owed and FORECAST not in spoken_service(own, ctx):
            missing.append(FORECAST)
        if REQUEST in owed and request_unpaid(text, ctx):
            missing.append(REQUEST)
        if SEASONAL_REMINDER in owed and seasonal_reminder_line(ctx) not in text:
            missing.append(SEASONAL_REMINDER)
        if SIGN_ON in owed and not sign_on_spoken(text, ctx):
            missing.append(SIGN_ON)
        if SIGN_ON_CALENDAR in owed and sign_on_calendar_unsaid(text, ctx):
            missing.append(SIGN_ON_CALENDAR)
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
        # the station's readings are the DJ's to say: a riding announcement
        # read word for word pays none of them (a clock inside it is not
        # the time check, its "asked for" is not the acknowledgment)
        own = dj_own_text(text, ctx)
        heard = spoken_service(own, ctx)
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
            if dj_context.spoken_clock(own, ctx) is None:
                out.append(STATION_TIME)
        if WEATHER in owed and "weather" not in heard:
            out.append(WEATHER)
        if FORECAST in owed and FORECAST not in heard:
            out.append(FORECAST)
        if CALENDAR in owed and CALENDAR not in heard:
            out.append(CALENDAR)
        # the operator's message is never optional: the whole of it, or the
        # floor delivers it verbatim
        if ANNOUNCEMENT in owed and announcement_unpaid(text, ctx):
            out.append(ANNOUNCEMENT)
        # an accepted request whose song this is: the station said it would
        # play it, and says so when it does
        if REQUEST in owed and request_unpaid(text, ctx):
            out.append(REQUEST)
        # the clock-change reminder the model was never given: only the
        # station's own sentence pays it
        if SEASONAL_REMINDER in owed and seasonal_reminder_line(ctx) not in text:
            out.append(SEASONAL_REMINDER)
        # the welcome back after the listener's time away
        if SIGN_ON in owed and not sign_on_spoken(text, ctx):
            out.append(SIGN_ON)
        # and every calendar entry it names after the lead
        if SIGN_ON_CALENDAR in owed and sign_on_calendar_unsaid(text, ctx):
            out.append(SIGN_ON_CALENDAR)
        if internal_meta(own):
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
#: Since the Seasonal-with-Smart-DJ hybrid (Owner 12-01) the clock-change
#: reminder the model was not given (SEASONAL_REMINDER) is completed too, in
#: the built-in host's own sentence (complete_service, _with_reminder).
#: Station Sign-On: the welcome back (SIGN_ON) is completed the same way, the
#: station's own sentence opening the break (_with_sign_on).
#: Since ED-004 (Owner 2026-12-05) a missing REQUEST acknowledgment is
#: completed too: the station knows the request and has the sentence, so a
#: good draft is not thrown away for want of it (_with_request_ack).
COMPLETABLE = frozenset({STATION_TIME, WEATHER, FORECAST, NO_MUSIC_ANCHOR,
                         NO_HOSTING_PAYLOAD, NEXT, SEASONAL_REMINDER, SIGN_ON,
                         REQUEST})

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
    outlook = _forecast_sentence(ctx) if FORECAST in missing else ""
    if FORECAST in missing and not outlook:
        return None
    service = None
    if need_clock and need_wx:
        service = f"It's {clock}, and it's {wx} outside."
    elif need_clock:
        service = f"The time is {clock}." if said_its else f"It's {clock}."
    elif need_wx:
        service = (f"Currently {wx}." if said_its else f"It's {wx} outside.")
    if outlook:
        # the forecast follows the reading it belongs with, as the floor
        # places it (deterministic_writer._attach_outlook)
        service = f"{service} {outlook}" if service else outlook
    if not (set(missing) & _HANDOFF_SHORTFALLS):
        return service
    handoff = _handoff_clause(
        ctx, next_only=bool(set(missing) & _NEXT_ONLY_SHORTFALLS), bare=bare)
    if not handoff:
        return None
    return f"{service} {handoff}" if service else handoff


def _forecast_sentence(ctx: dict[str, Any]) -> str:
    """The owed forecast in the floor's own shapes, from the supplied
    wording only: "Rain is on the way this evening." for a concise item,
    "Looking ahead, <both parts>." for a full outlook. '' when none."""
    import deterministic_writer
    say = str(ctx.get("weather_outlook") or "").strip().rstrip(".")
    if not say:
        return ""
    if str(ctx.get("weather_outlook_kind") or "").startswith("full"):
        return f"{deterministic_writer.OUTLOOK_FULL_LEAD}{say}."
    return f"{say[:1].upper()}{say[1:]}."


def _draft_forecasts(text: str) -> bool:
    """Does the draft already talk about later weather in its own words
    (a precipitation word in a sentence anchored to the weather or a time)?
    Then a second, station-worded forecast beside it could contradict or
    repeat it, and the floor takes the slot instead -- the same caution as
    a draft that states its own reading."""
    import smart_dj
    for sentence in smart_dj._SENTENCE_SPLIT_RE.split((text or "").strip()):
        s = smart_dj._fx_untitled(sentence)
        if smart_dj._FX_ENV_RE.search(s) and smart_dj._FX_PRECIP_RE.search(s):
            return True
    return False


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


_APPROX_LEAD_RE = re.compile(
    r"\b(?:close to|about|around|almost|nearly|roughly|approximately)\s+$", re.I)
_APPROX_TAIL_RE = re.compile(r"^(?:\s*-?\s*ish\b|\s+or so\b)", re.I)
_TIME_CHECK_LEAD_RE = re.compile(
    r"(?:^|[.!?]\s+|\bit[\u2019']?s\s+|\bit is\s+|\btime(?:[\u2019']s| is)\s+"
    r"|\bclock (?:says|reads)\s+)$", re.I)


def _approximated_station_clock(text: str, ctx: dict[str, Any]
                                ) -> tuple[int, int] | None:
    """The span -- approximation word included -- of the ONE place `text`
    states the station's exact clock behind an approximation ("about 2:43
    PM", "two forty-three PM or so"), else None (ED-004).

    It is the right minute, said as an estimate. The station's own clock
    replaces the whole span, as `_bare_station_clock` restates a clock said
    without its meridiem: the listener hears one clock, the supplied one.
    A different minute, or a preposition that makes it another instant
    ("before", "until", "by"), is never touched."""
    import dj_context
    clock = str(ctx.get("station_time") or "").strip()
    found = [f for f in dj_context.clock_realizations(
        text, {"station_time": clock}) if f["form"] == clock]
    if len(found) != 1 or not found[0]["hedged"]:
        return None
    start, end = found[0]["start"], found[0]["end"]
    lead = _APPROX_LEAD_RE.search(text[:start])
    tail = _APPROX_TAIL_RE.match(text[end:])
    if not lead and not tail:
        return None
    a = lead.start() if lead else start
    # only a TIME CHECK is restated ("It's almost 7 AM", "About 2:43 PM
    # now"): an approximate time that belongs to something else in the
    # sentence ("the low is due around 4 AM") is not the host telling the
    # time, and is left for the built-in host
    if not _TIME_CHECK_LEAD_RE.search(text[:a]):
        return None
    b = end + tail.end() if tail else end
    # the clock pattern takes a closing period with the meridiem ("a.m.");
    # the sentence keeps its own
    if not tail and text[b - 1:b] == "." and not clock.endswith("."):
        b -= 1
    return a, b


def _with_request_ack(text: str, missing: list[str], ctx: dict[str, Any],
                      max_words: int | None, scope: frozenset[str] | None
                      ) -> tuple[str | None, dict[str, Any]]:
    """complete_service for a draft that left out the REQUEST this break
    answers (ED-004, Owner 2026-12-05): the host's words are kept and the
    station says, in one sentence of its own, that the song was asked for.

    WHERE. Beside the song it is about, so the break still reads as one
    thought: immediately BEFORE the sentence that introduces the request's
    song ("...Somebody asked for more Ada Venn. Here's Quarry Light."), or,
    when the request's song is the one that just ended, right AFTER the
    sentence that names it (first when the host never named it). Every
    other completable shortfall is completed first, exactly as before.

    Refused (the built-in host takes the break, acknowledgment included)
    when:
      * the draft invents anything about the requester -- a name, a place,
        a call, a crowd (request_hosting.invented, the planner's own rule);
      * the draft already talks about a request in its own words: a second,
        station-worded one beside it would repeat or contradict it (the
        same caution as a draft that states its own reading);
      * the request's song is to be introduced and nothing in the finished
        text names it;
      * the whole would exceed the word budget, or anything is still short
        afterwards (draft_shortfall, the same test).
    The caller re-runs the authority guard on the whole text. Never raises."""
    info: dict[str, Any] = {"missing": list(missing or [])}
    try:
        import request_hosting
        import smart_dj
        rec = ctx.get("request_ack") if isinstance(ctx.get("request_ack"), dict) else None
        if not rec or not rec.get("what"):
            return None, {**info, "refused": "no_supplied_value"}
        supplied = [p.strip() for key in ("pre_name", "post_name")
                    for p in str(ctx.get(key) or "").partition(" - ")[::2]]
        supplied.append(str(ctx.get("station_name") or ""))
        supplied = [x for x in supplied if x]
        own = dj_own_text(text, ctx)       # the announcement is not the DJ's
        if request_hosting.invented(own, rec, supplied):
            return None, {**info, "refused": "draft_invents_a_requester"}
        if request_hosting.cue_said(own, rec, supplied):
            return None, {**info, "refused": "draft_states_a_request"}
        said = request_hosting.ack_clause(
            rec, avoid=list(rec.get("recent_templates") or []))
        if said is None:
            return None, {**info, "refused": "no_supplied_value"}
        tid, sentence = said
        rest = [m for m in missing if m != REQUEST]
        body, how = text, {}
        if rest:
            inner = {k: v for k, v in ctx.items() if k != "request_ack"}
            room = (int(max_words) - len(sentence.split())) if max_words else None
            if room is not None and room <= 0:
                return None, {**info, "refused": "over_budget"}
            body, how = complete_service(text, rest, inner, room, scope=scope)
            if not body:
                return None, {**info, **how, "missing": list(missing)}
        sentences = [x for x in smart_dj._SENTENCE_SPLIT_RE.split(
            (body or "").strip()) if x]
        if not sentences:
            return None, {**info, "refused": "no_supplied_value"}
        back = rec.get("form") == request_hosting.BACK
        if back:
            named = [i for i, x in enumerate(sentences)
                     if may_name(x, ctx.get("pre_name"))]
            at = (named[0] + 1) if named else 0
            position = "after_ending" if named else "opener"
        else:
            named = [i for i, x in enumerate(sentences)
                     if may_name(x, ctx.get("post_name"))]
            if not named:
                return None, {**info, "refused": "request_song_not_named"}
            at, position = named[-1], "before_handoff"
        if at > 0 and sentences[at - 1][-1] not in ".!?\u2026'\"\u2019\u201d":
            sentences[at - 1] += "."
        sentences.insert(at, sentence)
        out = " ".join(sentences)
        if max_words and len(out.split()) > int(max_words):
            return None, {**info, "refused": "over_budget"}
        still = draft_shortfall(out, ctx, max_words)
        if scope is not None:
            still = [x for x in still if x in scope]
        if still:
            return None, {**info, "refused": "still_short", "still": still}
        return out, {**info, "clause": how.get("clause"),
                     "position": how.get("position"),
                     **({"clock_restated": how["clock_restated"]}
                        if how.get("clock_restated") else {}),
                     "request_ack": {"template_id": tid, "sentence": sentence,
                                     "position": position}}
    except Exception:  # noqa: BLE001
        logger.warning("request completion failed (floor takes the slot)",
                       exc_info=True)
        return None, {**info, "refused": "error"}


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
    if SEASONAL_REMINDER in (missing or ()):
        return _with_reminder(text, list(missing), ctx, max_words, scope)
    if SIGN_ON in (missing or ()):
        return _with_sign_on(text, list(missing), ctx, max_words, scope)
    if REQUEST in (missing or ()):
        return _with_request_ack(text, list(missing), ctx, max_words, scope)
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
            # read on the DJ's own words (same offsets): a clock inside a
            # riding announcement read word for word is neither a rival
            # nor a place to restate the station's time -- the operator's
            # words are never edited
            dj_text = dj_own_text(text, ctx)
            rivals = [c for c in smart_dj.clock_tokens(dj_text) if c not in own]
            if rivals:
                clock = str(ctx.get("station_time") or "").strip()
                span = _bare_station_clock(dj_text, clock) if clock else None
                if span is None and clock and len(rivals) == 1:
                    # ED-004: the SAME time, only approximated ("about
                    # 2:43 PM", "2:43 PM or so"): the station's clock goes
                    # where the host said it, never a second one beside it
                    span = _approximated_station_clock(dj_text, ctx)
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
        if WEATHER in missing and smart_dj._RECENT_TEMP_RE.search(
                dj_own_text(text, ctx)):
            return None, {**info, "refused": "draft_states_a_reading"}
        if FORECAST in missing and _draft_forecasts(dj_own_text(text, ctx)):
            return None, {**info, "refused": "draft_states_a_forecast"}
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
            # before the closing handoff. When an owed FORECAST is completed
            # this also holds for a draft that is only the handoff, so the
            # development the break was brought forward for never trails the
            # song's introduction. Clock- and reading-only completions keep
            # Alpha 5's placement (pinned in test_required_clock); moving
            # those too is a separate editorial proposal (Lab 11-28: 45 of 87
            # completed drafts ended on the weather).
            if (sentences
                    and names_music(sentences[-1], ctx.get("post_name"))
                    and (len(sentences) > 1 or FORECAST in missing)):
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


def _with_sign_on(text: str, missing: list[str], ctx: dict[str, Any],
                  max_words: int | None, scope: frozenset[str] | None
                  ) -> tuple[str | None, dict[str, Any]]:
    """complete_service for a draft that skipped the welcome back (SIGN_ON):
    the station's own sentence OPENS the break, where the built-in host says
    it, and every other completable shortfall is completed as always inside
    the words it leaves.

    Refused (the built-in host takes the break, welcome included) when the
    draft already greets the listener or names the station in its own words
    -- a second welcome beside it would say it twice -- when the whole would
    exceed the word budget, or when anything is still short afterwards
    (draft_shortfall, the same test). Never raises."""
    info: dict[str, Any] = {"missing": list(missing)}
    try:
        line = sign_on_line(ctx)
        if not line:
            return None, {**info, "refused": "no_supplied_value"}
        if _greets(text, ctx):
            return None, {**info, "refused": "draft_states_a_greeting"}
        rest = [m for m in missing if m != SIGN_ON]
        body, how = text, {}
        if rest:
            inner = {k: v for k, v in ctx.items() if k != "sign_on"}
            room = (int(max_words) - len(line.split())) if max_words else None
            if room is not None and room <= 0:
                return None, {**info, "refused": "over_budget"}
            body, how = complete_service(text, rest, inner, room, scope=scope)
            if not body:
                return None, {**info, **how, "missing": list(missing)}
        out = f"{line} {(body or '').strip()}".strip()
        if max_words and len(out.split()) > int(max_words):
            return None, {**info, "refused": "over_budget"}
        still = draft_shortfall(out, ctx, max_words)
        if scope is not None:
            still = [s for s in still if s in scope]
        if still:
            return None, {**info, "refused": "still_short", "still": still}
        return out, {**info, "clause": how.get("clause"),
                     "position": how.get("position"),
                     "sign_on": {"position": "opener"}}
    except Exception:  # noqa: BLE001
        logger.warning("welcome-back completion failed (floor takes the slot)",
                       exc_info=True)
        return None, {**info, "refused": "error"}


def _with_reminder(text: str, missing: list[str], ctx: dict[str, Any],
                   max_words: int | None, scope: frozenset[str] | None
                   ) -> tuple[str | None, dict[str, Any]]:
    """complete_service for a draft that owes the clock-change reminder
    (SEASONAL_REMINDER): the station's own sentence, verbatim, OPENS the
    break -- where the built-in host says it (deterministic_writer
    ._with_seasonal) -- and every other completable shortfall is completed
    exactly as before, inside the words the sentence leaves.

    Refused (the built-in host takes the break, reminder included) when:
      * the draft speaks of the clock change itself (any of the moment's
        anchors, song names masked): the model was never given it, so its
        own version may be wrong or distorted, and a second, station-worded
        one beside it could contradict or repeat it -- the same caution as a
        draft that states its own reading or forecast;
      * the whole would exceed the word budget;
      * anything is still short afterwards (draft_shortfall, the same test).
    The caller re-runs the authority guard on the whole text. Never raises."""
    # the writer's shortfalls; the station's own item is recorded apart
    info: dict[str, Any] = {"missing": model_facing(missing),
                            "station_owned": [SEASONAL_REMINDER]}
    try:
        import seasonal_context
        line = seasonal_reminder_line(ctx)
        if not line:
            return None, {**info, "refused": "no_supplied_value"}
        import smart_dj
        rem = ctx.get("seasonal_reminder") or {}
        masks = list(rem.get("masks") or ())
        if not masks:
            masks = [p.strip() for key in ("pre_name", "post_name")
                     for p in str(ctx.get(key) or "").partition(" - ")[::2]]
            masks.append(str(ctx.get("station_name") or ""))
        if seasonal_context.spoken(text, {"anchors": rem.get("anchors") or []},
                                   [m for m in masks if m]) or \
                smart_dj.clock_change_said(text, [m for m in masks if m]):
            return None, {**info, "refused": "draft_states_a_clock_change"}
        rest = [m for m in missing if m != SEASONAL_REMINDER]
        body, how = text, {}
        if rest:
            # the other shortfalls, completed as they always are -- judged
            # without the reminder, inside the words it leaves
            inner = {k: v for k, v in ctx.items() if k != "seasonal_reminder"}
            room = (int(max_words) - len(line.split())) if max_words else None
            if room is not None and room <= 0:
                return None, {**info, "refused": "over_budget"}
            body, how = complete_service(text, rest, inner, room, scope=scope)
            if not body:
                return None, {**info, **how, "missing": model_facing(missing)}
        out = f"{line} {(body or '').strip()}".strip()
        if max_words and len(out.split()) > int(max_words):
            return None, {**info, "refused": "over_budget"}
        still = draft_shortfall(out, ctx, max_words)
        if scope is not None:
            still = [s for s in still if s in scope]
        if still:
            return None, {**info, "refused": "still_short", "still": still}
        return out, {**info, "clause": how.get("clause"),
                     "position": how.get("position"),
                     "seasonal_reminder": {"template_id": rem.get("template_id"),
                                           "position": "opener"}}
    except Exception:  # noqa: BLE001
        logger.warning("reminder completion failed (floor takes the slot)",
                       exc_info=True)
        return None, {**info, "refused": "error"}
