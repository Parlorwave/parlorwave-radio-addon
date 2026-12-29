"""The deterministic DJ: typed structural frames for radio copy.

Reads ONLY a BreakPacket -- never settings, a database, the network or a
clock -- and composes a broadcast-quality transition from the facts in it.
Every sentence is drawn from a bank of typed structural frames governed
by slot contracts, daypart affinity, and syntactic repetition suppression.
When the packet holds no track facts it abstains (None).

WHY STRUCTURAL FRAMES.
The deterministic writer is a first-class host with an expanded template
bank and recent-id avoidance. Assembling its breaks through linear sentence
concatenation:
    [Transition Sentence]. [Clock Sentence]. [Weather Sentence].
produces robotic, disconnected data recitals.

So it uses a typed STRUCTURAL FRAME MODEL:
    LEAD + INTERLUDE + HANDOFF

1. COHESIVE SERVICE FRAMES: When both clock and weather are due, it uses a
   unified frame (e.g. `both.jp_ck_wx_nx`) that weaves the ending track,
   the airtime clock, the outdoor condition, and the next track into a
   natural broadcast thought, eliminating clunky period/semicolon glue
   while ensuring 100% of required obligations are voiced.

2. SYNTACTIC DIVERSITY: Frames are typed by `opening_family` (`that_was`,
   `artist_led`, `title_led`, `clock_led`, `station_led`, `weather_led`).
   Rotation actively suppresses reusing the same syntactic lead back-to-back,
   so the station avoids repeating "That was..." on every break.

3. DAYPART AFFINITY: Frames carry optional daypart affinity (`morning`,
   `afternoon`, `evening`, `night`). Morning hours favor crisper,
   clock-friendly openings; night hours favor shorter, unhurried handoffs.

4. SLOT INTEGRITY CONTRACTS: Frames declare station ID and track anchor
   content. A station ID is spoken at most once per break, and partial
   artist-only templates are strictly gated by ANCHOR_NAME_MIN (3 chars).
"""

from __future__ import annotations

import re
import zlib
from dataclasses import dataclass, replace
from typing import Any

from break_packet import BreakPacket, PURPOSE_STATION_REQUEST
import calendar_hosting
import dj_persona

#: The salt on every template seed. Seventeen is arbitrary; what actually
#: keeps the station from repeating itself is the recent-id memory below,
#: and the number only spreads the starting point.
SEED_SALT = 17

#: The shortest name the station's own anchor test can recognise
#: (smart_dj.ANCHOR_NAME_MIN; a test pins them equal). It matters here
#: because bank members may carry a side on its ARTIST alone: a template
#: that drops the title of a song whose artist is unmatchably short would
#: leave a REQUIRED obligation that no checker could ever see paid, which
#: is exactly the failure the floor exists to prevent.
ANCHOR_NAME_MIN = 3

#: How many recently aired template ids a new break steps around.
AVOID_RECENT = 3

#: One break in this many carries an optional (not due) clock, and one in
#: this many an optional station ID. Seeded, so the choice is stable and
#: testable; different salts, so the two do not move together.
CLOCK_EVERY = 3
STATION_ID_EVERY = 5

#: Internal planner vocabulary that must NEVER leak into listener-facing copy.
FORBIDDEN_LEAK_PHRASES: tuple[str, ...] = (
    "the time is due",
    "weather is due",
    "clock is due",
    "service is due",
    "required service",
    "required hosting",
    "hosting requirement",
    "calendar is due",
    "floor break",
    "deterministic fallback",
    "smart dj",
    "i'll hand it over now",
    "hand it over now",
    "smart planner",
    "planner declined",
    "break packet",
    "dj context",
    "hosting obligation",
)


def _check_no_leak(text: str) -> None:
    """Verify that listener-facing copy does not contain internal state phrases."""
    low = text.lower()
    for phrase in FORBIDDEN_LEAK_PHRASES:
        if phrase in low:
            raise ValueError(f"Internal state leak in deterministic copy: {phrase!r}")


def word_target(p: BreakPacket) -> tuple[int, int]:
    """(target_low, target_high) soft word budget for this break,
    consuming authoritative upstream policy via BreakPacket or dj_persona."""
    if p.target_words:
        return p.target_words
    if getattr(p, "purpose", "") == PURPOSE_STATION_REQUEST:
        return (6, 16)
    wb = dj_persona.word_budget(int(p.max_words or 60), getattr(p, "chattiness", None))
    return (wb["target_low"], wb["target_high"])


#: Backwards compatibility alias for callers/tests

soft_word_target = word_target


@dataclass(frozen=True)
class Frame:
    """A typed broadcast structural frame.

    id: Unique identifier, formatted with dotted namespace (e.g. both.jp_nx.wrapped).
    shape: Macro shape category (jp_nx, jp_ck_nx, jp_wx_nx, jp_ck_wx_nx, etc.).
    opening_family: Syntactic lead (that_was, artist_led, title_led, clock_led,
                    station_led, weather_led, you_heard).
    template: Complete sentence or compound sentence template string.
    contains_station: True if template uses {station}.
    contains_time: True if template uses {t}.
    contains_weather: True if template uses {w}.
    clock_sub_id: Clock identifier for composite tracking (e.g. clock.its).
    wx_sub_id: Weather identifier for composite tracking (e.g. wx.outside).
    partial_side: 'next' | 'ending' | None.
    daypart_affinity: Tuple of dayparts this frame naturally suits, or None for universal.
    """
    id: str
    shape: str
    opening_family: str
    template: str
    contains_station: bool = False
    contains_time: bool = False
    contains_weather: bool = False
    clock_sub_id: str | None = None
    wx_sub_id: str | None = None
    partial_side: str | None = None
    daypart_affinity: tuple[str, ...] | None = None


# ---------------------------------------------------------------------------
# Structural Frame Banks
# ---------------------------------------------------------------------------

#: Core Transition Frames (JP + NX) -- no service payload
JP_NX_FRAMES: tuple[Frame, ...] = (
    # First member is load-bearing: used for the album variant replacement
    Frame("both.that_was.up_next", "jp_nx", "that_was",
          "That was {ea} with {et}. Up next, {na} with {nt}."),
    # carries the NEXT side on its artist alone (F-03-02): a partial frame
    Frame("both.wrapped.keep_moving", "jp_nx", "artist_led",
          "{ea} just wrapped up {et}. We'll keep it moving with {na} next.",
          partial_side="next", daypart_affinity=("morning", "afternoon")),
    Frame("both.from.next_up", "jp_nx", "title_led",
          "That was {et} from {ea}. Next up, {nt} by {na}."),
    Frame("both.you_just_heard", "jp_nx", "you_heard",
          "You just heard {et} from {ea}. Coming up next, {na} with {nt}."),
    Frame("both.closing_out", "jp_nx", "artist_led",
          "{ea} closing things out with {et}. {na} is next, with {nt}."),
    Frame("both.and_here_is", "jp_nx", "that_was",
          "That was {ea} with {et}, and here's {na} with {nt}."),
    Frame("both.stay_right_here", "jp_nx", "artist_led",
          "{ea} there with {et}. We'll stay right here with {nt} from {na}."),
    Frame("both.handing_over", "jp_nx", "artist_led",
          "{ea} wrapping up {et}. Next up, here is {na} with {nt}."),
    # NO padding tier here, on purpose. This pool's frames carry no service
    # payload, so a "richer" member could only be richer in filler --
    # "we've got continuous music lined up", "settle in and keep the music
    # going" -- promises whose only job was reaching a word target. Such
    # tails reach the air, so the class was removed: the word
    # target is SOFT, and a shorter grounded break beats a longer padded
    # one. The one survivor was rewritten down to its grounded remainder.
    Frame("both.jp_nx.moving_forward", "jp_nx", "title_led",
          "{et} from {ea}, right there. Coming up next, {nt} from {na}."),
    Frame("both.ending_led", "jp_nx", "that_was",
          "That was {et}, from {ea}. {na} is up next.",
          partial_side="next"),
    Frame("both.next_led", "jp_nx", "that_was",
          "That was {ea}. Coming up, {na} with {nt}.",
          partial_side="ending"),
)

#: Transition + Clock Frames (JP + CK + NX)
JP_CK_NX_FRAMES: tuple[Frame, ...] = (
    Frame("both.jp_ck_nx.mid_clock", "jp_ck_nx", "that_was",
          "That was {ea} with {et}. It's {t}, and {na} is coming up next with {nt}.",
          contains_time=True, clock_sub_id="clock.its"),
    Frame("both.jp_ck_nx.time_is", "jp_ck_nx", "artist_led",
          "{ea} wrapping up {et}. It's {t}. Here's {na} with {nt}.",
          contains_time=True, clock_sub_id="clock.its"),
    Frame("both.jp_ck_nx.front_clock", "jp_ck_nx", "clock_led",
          "It's {t}. You just heard {et} from {ea}, and {na} is next with {nt}.",
          contains_time=True, clock_sub_id="clock.its",
          daypart_affinity=("morning", "afternoon")),
    Frame("both.jp_ck_nx.moving_at", "jp_ck_nx", "title_led",
          "{et} from {ea}. Moving along, it's {t}. Here is {na} with {nt}.",
          contains_time=True, clock_sub_id="clock.moving_at",
          daypart_affinity=("afternoon",)),
    Frame("both.jp_ck_nx.right_at", "jp_ck_nx", "title_led",
          "That was {et} by {ea}. Right now it's {t}, and here is {na} with {nt}.",
          contains_time=True, clock_sub_id="clock.right_at"),
    Frame("both.jp_ck_nx.here_on", "jp_ck_nx", "artist_led",
          "{ea} there with {et}. It's {t} here on {station}. Up next, {na} with {nt}.",
          contains_time=True, contains_station=True, clock_sub_id="clock.here_at"),
    Frame("both.jp_ck_nx.station_sweep", "jp_ck_nx", "clock_led",
          "It's {t} on {station}. That was {et} from {ea}, and {na} is next with {nt}.",
          contains_time=True, contains_station=True, clock_sub_id="clock.here_at",
          daypart_affinity=("morning",)),
    Frame("both.jp_ck_nx.night_roll", "jp_ck_nx", "artist_led",
          "{ea} with {et}. It's {t} on the clock as we roll into {na} with {nt}.",
          contains_time=True, clock_sub_id="clock.moving_at",
          daypart_affinity=("night", "evening")),
    # Richer frames for normal / chatty breaks. Rich means MORE GROUNDED
    # CONTENT (a fuller clock lead, both sides fully named), never a
    # padding clause: "settle in for more music" and "we have plenty more
    # lined up" were removed as filler whose only purpose was
    # length.
    Frame("both.jp_ck_nx.station_flow", "jp_ck_nx", "that_was",
          "That was {ea} with {et}. Checking the clock, it's {t}, as we roll right into {na} with {nt}.",
          contains_time=True, clock_sub_id="clock.moving_at"),
    Frame("both.jp_ck_nx.right_into", "jp_ck_nx", "artist_led",
          "{ea} wrapping up {et}. It's {t}, and we get right into {na} with {nt}.",
          contains_time=True, clock_sub_id="clock.its"),
    Frame("both.jp_ck_nx.time_and_next", "jp_ck_nx", "clock_led",
          "Right now it's {t}. You just heard {et} from {ea}, and up next is {nt} from {na}.",
          contains_time=True, clock_sub_id="clock.right_at"),
    # Compact degradation frames (survives max_words=15)
    Frame("both.jp_ck_nx.compact_next", "jp_ck_nx", "that_was",
          "That was {ea}. It's {t}. {na} is next.",
          contains_time=True, clock_sub_id="clock.its",
          partial_side="next"),
    Frame("both.jp_ck_nx.compact_clock_lead", "jp_ck_nx", "clock_led",
          "It's {t}. That was {ea}. Next up, {na} with {nt}.",
          contains_time=True, clock_sub_id="clock.its",
          partial_side="ending"),
)

#: Transition + Weather Frames (JP + WX + NX)
JP_WX_NX_FRAMES: tuple[Frame, ...] = (
    Frame("both.jp_wx_nx.outside", "jp_wx_nx", "that_was",
          "That was {ea} with {et}. Outside right now it's {w}. Up next, {na} with {nt}.",
          contains_weather=True, wx_sub_id="wx.outside"),
    Frame("both.jp_wx_nx.currently", "jp_wx_nx", "artist_led",
          "{ea} just finished {et}. Currently {w} out there. Here's {na} with {nt}.",
          contains_weather=True, wx_sub_id="wx.currently"),
    Frame("both.jp_wx_nx.sitting_at", "jp_wx_nx", "title_led",
          "{et} from {ea}. We're seeing {w} right now. Coming up, {na} with {nt}.",
          contains_weather=True, wx_sub_id="wx.right_now"),
    Frame("both.jp_wx_nx.weather_first", "jp_wx_nx", "weather_led",
          "Currently {w} outside. That was {ea} with {et}. {na} is next with {nt}.",
          contains_weather=True, wx_sub_id="wx.currently"),
    Frame("both.jp_wx_nx.quick_check", "jp_wx_nx", "artist_led",
          "{ea} with {et}. Quick check outside shows {w}. Next up, {na} with {nt}.",
          contains_weather=True, wx_sub_id="wx.outside",
          daypart_affinity=("morning", "afternoon")),
    Frame("both.jp_wx_nx.clean_handoff", "jp_wx_nx", "title_led",
          "That was {et} from {ea}. It's {w} outside. Coming up, {na} with {nt}.",
          contains_weather=True, wx_sub_id="wx.outside"),
    # Richer frames for normal / chatty breaks. The extra content is the
    # STATION ID -- a real service clause -- never a padding promise:
    # "keeping the tunes rolling", "thanks for spending your time" and
    # "stay right where you are" were removed as filler.
    Frame("both.jp_wx_nx.station_flow", "jp_wx_nx", "that_was",
          "That was {ea} with {et}. A quick look outside shows {w}. On {station}, {nt} from {na} is up next.",
          contains_weather=True, contains_station=True, wx_sub_id="wx.outside"),
    Frame("both.jp_wx_nx.conditions_more", "jp_wx_nx", "weather_led",
          "Currently {w} outside. That was {ea} with {et}. This is {station}, and here's {na} with {nt}.",
          contains_weather=True, contains_station=True, wx_sub_id="wx.currently"),
    Frame("both.jp_wx_nx.looking_out", "jp_wx_nx", "artist_led",
          "{ea} wrapping up {et}. Looking outside it's {w}. On {station}, {na} is up next with {nt}.",
          contains_weather=True, contains_station=True, wx_sub_id="wx.outside"),
    # Compact degradation frames (survives max_words=15)
    Frame("both.jp_wx_nx.compact_next", "jp_wx_nx", "that_was",
          "That was {ea}. Currently {w} outside. {na} is next.",
          contains_weather=True, wx_sub_id="wx.currently",
          partial_side="next"),
    Frame("both.jp_wx_nx.compact_wx_lead", "jp_wx_nx", "weather_led",
          "It's {w} outside. That was {ea}. Next up, {na}.",
          contains_weather=True, wx_sub_id="wx.outside",
          partial_side="next"),
)

#: Combined Cohesive Service Frames (JP + CK + WX + NX) -- both services due!
JP_CK_WX_NX_FRAMES: tuple[Frame, ...] = (
    Frame("both.jp_ck_wx_nx.mid_combo", "jp_ck_wx_nx", "that_was",
          "That was {ea} with {et}. It's {t}, and {w} outside. Coming up, {na} with {nt}.",
          contains_time=True, contains_weather=True,
          clock_sub_id="clock.its", wx_sub_id="wx.outside"),
    Frame("both.jp_ck_wx_nx.station_combo", "jp_ck_wx_nx", "artist_led",
          "{ea} just wrapped up {et}. {t} on {station}, and currently {w} outside. Here's {na} with {nt}.",
          contains_time=True, contains_weather=True, contains_station=True,
          clock_sub_id="clock.here_at", wx_sub_id="wx.outside",
          daypart_affinity=("morning", "afternoon")),
    Frame("both.jp_ck_wx_nx.clock_fronted", "jp_ck_wx_nx", "clock_led",
          "It's {t}, and {w} outside. You just heard {et} from {ea}. Coming up, {na} with {nt}.",
          contains_time=True, contains_weather=True,
          clock_sub_id="clock.its", wx_sub_id="wx.outside",
          daypart_affinity=("morning",)),
    # carries the NEXT side on its artist alone (F-03-02): a partial frame
    Frame("both.jp_ck_wx_nx.title_lead", "jp_ck_wx_nx", "title_led",
          "{et} from {ea}. It's {t}, and currently {w} outside. We'll keep it moving with {na} next.",
          contains_time=True, contains_weather=True,
          clock_sub_id="clock.right_at", wx_sub_id="wx.currently",
          partial_side="next"),
    Frame("both.jp_ck_wx_nx.artist_right_now", "jp_ck_wx_nx", "artist_led",
          "{ea} there with {et}. Right now it's {t}, and {w} out there. Up next, {na} with {nt}.",
          contains_time=True, contains_weather=True,
          clock_sub_id="clock.right_at", wx_sub_id="wx.outside"),
    Frame("both.jp_ck_wx_nx.station_sweep", "jp_ck_wx_nx", "station_led",
          "That was {ea} with {et}. {t} on {station}, where it's {w} outside. Here is {na} with {nt}.",
          contains_time=True, contains_weather=True, contains_station=True,
          clock_sub_id="clock.here_at", wx_sub_id="wx.outside",
          daypart_affinity=("afternoon", "evening")),
    # Richer frames for normal / chatty breaks. Every clause here is a
    # service or a track; the padding tails these frames used to carry
    # ("we've got continuous music lined up for you",
    # "settle in and keep it locked", "thanks for
    # listening") were removed as filler. The handoff itself stays.
    Frame("both.jp_ck_wx_nx.complete_break", "jp_ck_wx_nx", "that_was",
          "That was {ea} with {et}. It's {t} on {station}, and {w} outside. Starting right now, {nt} from {na}.",
          contains_time=True, contains_weather=True, contains_station=True,
          clock_sub_id="clock.here_at", wx_sub_id="wx.outside"),
    Frame("both.jp_ck_wx_nx.service_flow", "jp_ck_wx_nx", "clock_led",
          "It's {t} on {station}, where it's {w} out there. You just heard {et} from {ea}, and here is {na} with {nt}.",
          contains_time=True, contains_weather=True, contains_station=True,
          clock_sub_id="clock.here_at", wx_sub_id="wx.outside"),
    Frame("both.jp_ck_wx_nx.artist_and_service", "jp_ck_wx_nx", "artist_led",
          "{ea} just finished {et}. Checking conditions at {t}, it's {w} outside. Here on {station}, {na} is up next with {nt}.",
          contains_time=True, contains_weather=True, contains_station=True,
          clock_sub_id="clock.right_at", wx_sub_id="wx.outside"),
    # Compact degradation frames (survives max_words=15)
    Frame("both.jp_ck_wx_nx.compact", "jp_ck_wx_nx", "that_was",
          "That was {ea}. It's {t}, and {w} outside. {na} is next.",
          contains_time=True, contains_weather=True,
          clock_sub_id="clock.its", wx_sub_id="wx.outside",
          partial_side="next"),
    Frame("both.jp_ck_wx_nx.service_first_compact", "jp_ck_wx_nx", "clock_led",
          "It's {t}, and {w} outside. That was {ea}. Next up, {na}.",
          contains_time=True, contains_weather=True,
          clock_sub_id="clock.its", wx_sub_id="wx.outside",
          partial_side="next"),
)

#: Transition + Station ID Frames (JP + ID + NX) -- quiet break brand rotation
JP_ID_NX_FRAMES: tuple[Frame, ...] = (
    Frame("both.jp_id_nx.listening_to", "jp_id_nx", "artist_led",
          "{ea} there with {et}. You're listening to {station}. Here's {na} with {nt}.",
          contains_station=True),
    Frame("both.jp_id_nx.this_is", "jp_id_nx", "that_was",
          "That was {et} from {ea}. This is {station}, and {na} is up next with {nt}.",
          contains_station=True),
    Frame("both.jp_id_nx.more_music", "jp_id_nx", "station_led",
          "More music on {station}. That was {ea} with {et}. Coming up, {na} with {nt}.",
          contains_station=True, daypart_affinity=("afternoon", "morning")),
    Frame("both.jp_id_nx.keep_locked", "jp_id_nx", "artist_led",
          "{ea} wrapping up {et}. Keep it locked to {station} for {nt} from {na}.",
          contains_station=True),
)

#: Calendar Transition Frames (JP + CL + NX)
JP_CL_NX_TIMED_FRAMES: tuple[Frame, ...] = (
    Frame("both.jp_cl_nx.starts_at", "jp_cl_nx", "that_was",
          "That was {ea} with {et}. On your calendar, {title} starts at {start}. Here's {na} with {nt}."),
    Frame("both.jp_cl_nx.coming_up", "jp_cl_nx", "artist_led",
          "{ea} wrapping up {et}. Coming up today, {title} at {start}. Up next, {na} with {nt}."),
    Frame("both.jp_cl_nx.reminder", "jp_cl_nx", "calendar_led",
          "A quick reminder: {title} starts at {start}. That was {et} from {ea}. {na} is next with {nt}."),
    # Compact degradation frame
    Frame("both.jp_cl_nx.compact_timed", "jp_cl_nx", "calendar_led",
          "On your calendar, {title} at {start}. Here's {na}.",
          partial_side="next"),
)

JP_CL_NX_ALLDAY_FRAMES: tuple[Frame, ...] = (
    Frame("both.jp_cl_nx.allday_on", "jp_cl_nx", "that_was",
          "That was {ea} with {et}. {title} is on your calendar {lead}. Coming up next, {na} with {nt}."),
    Frame("both.jp_cl_nx.allday_have", "jp_cl_nx", "artist_led",
          "{ea} there with {et}. You've got {title} {lead}. Here's {na} with {nt}."),
    # Compact degradation frame
    Frame("both.jp_cl_nx.compact_allday", "jp_cl_nx", "calendar_led",
          "On your calendar, {title} {lead}. Next up, {na}.",
          partial_side="next"),
)


# ---------------------------------------------------------------------------
# Backwards-Compatible Constants & Pools
# ---------------------------------------------------------------------------

#: (template_id, text) for both-sides-known core transitions
BOTH = tuple((f.id, f.template) for f in JP_NX_FRAMES)

#: Bank members that name one side by artist only
PARTIAL = {f.id: f.partial_side for f in JP_NX_FRAMES if f.partial_side}

NEXT_ONLY = (
    ("next.coming_up_next", "Coming up next, {na} with {nt}."),
    ("next.up_next", "Up next, {na} with {nt}."),
    ("next.next_up_by", "Next up, {nt} by {na}."),
    ("next.here_is", "Here's {na} with {nt}."),
    ("next.keep_it_going", "We'll keep it going with {nt} from {na}."),
)

ENDING_ONLY = (
    ("ending.that_was", "That was {ea} with {et}."),
    ("ending.from", "That was {et} from {ea}."),
    ("ending.stay", "{ea} there with {et}. Stay with us."),
    ("ending.just_heard", "You just heard {et} from {ea}."),
    ("ending.wrapped", "{ea} just wrapped up {et}."),
)

#: sparse metadata: {e}/{n} are whatever single fact the track has
SPARSE_BOTH = (
    ("sparse.both.that_was", "That was {e}. Up next, {n}."),
    ("sparse.both.we_heard", "We just heard {e}. Coming up, {n}."),
    ("sparse.both.and_here", "That was {e}, and here's {n}."),
)
SPARSE_ENDING = (
    ("sparse.ending.that_was", "That was {e}."),
    ("sparse.ending.we_heard", "We just heard {e}."),
)
SPARSE_NEXT = (
    ("sparse.next.up_next", "Up next, {n}."),
    ("sparse.next.coming_up", "Coming up, {n}."),
    ("sparse.next.here_is", "Here's {n}."),
)

#: the Start Radio liner
ACK = (
    ("ack.you_got_it", "You got it. More like {artist}, coming right up."),
    ("ack.on_the_way", "More {artist} on the way."),
    ("ack.it_is", "{artist} it is. Keeping it going."),
)
ACK_NO_ARTIST = (("ack.plain", "You got it. Keeping it going."),)

GREETINGS = {
    "morning": "Good morning.",
    "afternoon": "Good afternoon.",
    "evening": "Good evening.",
}

#: Station Sign-On (welcome back): the opener of the first break after the
#: listener comes back -- a greeting for the daypart, the station and the
#: day. Worded per welcome session (Owner 12-04: not the identical phrase
#: every time), chosen by the usual seed from when the session opened, so
#: the same session always reads the same. The overnight hours (10 PM to
#: 5 AM) have no "good ..." greeting: only the neutral ones. The first of
#: each pool is the canonical wording (no session key).
SIGN_ON_GREETINGS = {
    "morning": ("Good morning", "Morning", "Hello"),
    "afternoon": ("Good afternoon", "Hello", "Hi there"),
    "evening": ("Good evening", "Evening", "Hello"),
}
SIGN_ON_GREETING_OVERNIGHT = "Hello"
SIGN_ON_GREETINGS_NEUTRAL = (SIGN_ON_GREETING_OVERNIGHT, "Hi there",
                             "Hey there")
#: Every wording greets, says "welcome back", names the station and -- when
#: the station clock is known -- the day.
SIGN_ON_LINES = (
    ("so.line.and_welcome",
     "{greeting}, and welcome back to {station} on this {weekday}."),
    ("so.line.happy_day",
     "{greeting}, and welcome back to {station}. Happy {weekday}."),
    ("so.line.listening",
     "{greeting}, and welcome back. You're listening to {station} on a {weekday}."),
)
SIGN_ON_LINES_NO_DAY = (
    ("so.line.and_welcome", "{greeting}, and welcome back to {station}."),
    ("so.line.glad", "{greeting}, and welcome back to {station}. Glad you're here."),
    ("so.line.listening",
     "{greeting}, and welcome back. You're listening to {station}."),
)
SIGN_ON = SIGN_ON_LINES[0][1]
SIGN_ON_NO_DAY = SIGN_ON_LINES_NO_DAY[0][1]


def _sign_on_seed(key: str | None) -> int | None:
    return _seed("sign_on", str(key)) if key else None


def sign_on_greeting(daypart: str | None, key: str | None = None) -> str:
    """The welcome's greeting for the daypart ('Good morning', 'Evening',
    'Hello', ...): the canonical one without a session `key`, else the
    session's own. Overnight (or an unknown daypart) only neutral ones."""
    pool = SIGN_ON_GREETINGS.get(str(daypart or ""), SIGN_ON_GREETINGS_NEUTRAL)
    seed = _sign_on_seed(key)
    return pool[0] if seed is None else pool[seed % len(pool)]


def sign_on_line(station: str, daypart: str | None = None,
                 weekday: str | None = None, key: str | None = None) -> str:
    """The station's own welcome-back sentence, from supplied values only:
    no weekday (an unknown station clock) leaves the day out. `key` (when
    the welcome session opened) picks the session's wording; without it,
    the canonical one."""
    greeting = sign_on_greeting(daypart, key)
    pool = SIGN_ON_LINES if weekday else SIGN_ON_LINES_NO_DAY
    seed = _sign_on_seed(key)
    tpl = pool[0][1] if seed is None else pool[(seed // 7) % len(pool)][1]
    return tpl.format(greeting=greeting, station=station,
                      weekday=weekday or "")

CLOCK = (
    ("clock.its", "It's {t}."),
    ("clock.the_time_is", "The time is {t}."),
    ("clock.here_at", "It's {t} here on {station}."),
)
CLOCK_WITH_ID = "clock.here_at"

STATION_ID = (
    ("id.youre_listening", "You're listening to {station}."),
    ("id.this_is", "This is {station}."),
)

WEATHER = (
    ("wx.right_now", "Right now it's {w}."),
    ("wx.outside", "It's {w} outside."),
    ("wx.currently", "Currently {w}."),
)

CAL_TIMED = (
    ("cal.starts_at", "{title} starts at {start}."),
    ("cal.on_calendar", "On your calendar, {title} at {start}."),
    ("cal.coming_up", "Coming up, {title} at {start}."),
)
CAL_ALLDAY = (
    ("cal.allday_on", "{title} is on your calendar {lead}."),
    ("cal.allday_have", "You've got {title} {lead}."),
)


# ---------------------------------------------------------------------------
# Helper Functions & Repetition Controls
# ---------------------------------------------------------------------------

def _station_named(p: BreakPacket) -> bool:
    """May this break say the station's own name?

    Only when a NEXT TRACK was supplied -- not for style, but because the
    floor never composes copy its own guard will refuse. The unknown-next backstop
    (writer_guard.UNKNOWN_NEXT_NAMED) fires only on a break with no next
    track, and there the station name is a capitalised name that appears
    in no listed fact, so the guard correctly reads it as an invented act.
    A welcome-back break has already named the station in its opener.
    """
    return bool(p.next_name) and not (
        p.sign_on and (p.sign_on.get("line") or p.sign_on.get("opened")))


def _clock_pool(p: BreakPacket) -> tuple[tuple[str, str], ...]:
    return CLOCK if _station_named(p) else tuple(
        m for m in CLOCK if m[0] != CLOCK_WITH_ID)


def _seed(*parts: str) -> int:
    """Stable across processes, well spread, and carrying SEED_SALT."""
    return zlib.crc32("|".join(parts).encode("utf-8")) + SEED_SALT


def _occasional(p: BreakPacket, salt: str, every: int) -> bool:
    """Is this the break that gets that optional element?"""
    if every <= 1:
        return True
    return _seed(p.ending_name, p.next_name, p.station_time, salt) % every == 0


def _opening(text: str, words: int = 3) -> str:
    return " ".join(text.lower().split()[:words])


def _opening_family(text: str) -> str:
    """Determine the syntactic lead family of a text to suppress repetitive leads."""
    low = (text or "").strip().lower()
    if low.startswith(("that was", "that is", "that's")):
        return "that_was"
    if low.startswith(("it's", "the time is", "the time", "checking the clock", "right at")):
        return "clock_led"
    if low.startswith(("you just heard", "we just heard", "you've heard", "we've heard")):
        return "you_heard"
    if low.startswith(("outside right now", "outside", "currently", "quick check outside", "sitting at")):
        return "weather_led"
    if low.startswith(("you're listening", "this is", "more music on", "keep it locked")):
        return "station_led"
    if low.startswith(("on your calendar", "coming up today", "a quick reminder")):
        return "calendar_led"
    if low.startswith(("coming up next", "up next", "next up", "here's", "we'll keep")):
        return "handoff_led"
    return "other"


def _repeats(tpl: str, rendered: str, recent: str) -> bool:
    """Would this member open the way the last aired break opened?"""
    lead = tpl.split("{", 1)[0].strip().lower()
    last = (recent or "").strip().lower()
    if lead:
        return last.startswith(lead)
    return _opening(rendered) == _opening(last)


def _base_id(template_id: Any) -> str:
    """A composite id ('both.jp_nx.wrapped+clock.its') names one transition
    shape plus its service clauses; rotation is about the SHAPE, so only
    the head is compared."""
    return str(template_id or "").split("+", 1)[0]


def _matchable(name: str) -> bool:
    """Is this name long enough for the station's anchor test to see it?"""
    return len("".join(c for c in (name or "").lower() if c.isalnum())) \
        >= ANCHOR_NAME_MIN


def _both_pool(ending_artist: str, next_artist: str) -> tuple[tuple[str, str], ...]:
    """The both-sides-known bank, minus any member that would carry a side
    on an artist name too short to be recognised."""
    pool = tuple(m for m in BOTH
                 if m[0] not in PARTIAL
                 or _matchable(next_artist if PARTIAL[m[0]] == "next"
                               else ending_artist))
    return pool or BOTH


def _label(artist: str, title: str) -> str:
    return artist or title


def _calendar_clause(event: dict[str, Any] | None, seed: int,
                     recent: tuple[str, ...],
                     recent_ids: tuple[str, ...] = (), *,
                     words_left: int | None = None,
                     chattiness: str | None = None) -> tuple[str, str] | None:
    """(template_id, sentence) for a DUE calendar event, or None.

    A shorthand title the glossary can read gets the guessing line
    (calendar_hosting.line: "You've got something at 3 PM labeled Doc
    appt. I'm assuming that's a doctor's appointment ..."), when it fits in
    `words_left`; every other title, or a guessing line that does not fit,
    gets the plain clause below. Both carry the title and the time, so the
    entry is never what the budget sheds."""
    ev = event or {}
    title = str(ev.get("title") or "").strip()
    if not title:
        return None
    recent_parts = tuple(part for i in list(recent_ids or ())[:AVOID_RECENT]
                         for part in str(i).split("+"))
    guessing = calendar_hosting.line(ev, seed=seed, chattiness=chattiness,
                                     words_left=words_left,
                                     avoid_ids=recent_parts)
    if guessing:
        return guessing
    if ev.get("all_day"):
        lead = str(ev.get("lead") or "").strip()
        if not lead:
            return None
        return _pick(CAL_ALLDAY, seed, recent, recent_ids,
                     title=title, lead=lead)
    start = str(ev.get("start_time") or "").strip()
    if not start:
        return None
    return _pick(CAL_TIMED, seed, recent, recent_ids,
                 title=title, start=start)


def _weather_clause(current_weather: str) -> str:
    """The first clause of the listed fact ('78 degrees and sunny')."""
    return (current_weather or "").split(";")[0].strip()


#: A full outlook's own sentence opener.
OUTLOOK_FULL_LEAD = "Looking ahead, "
#: Every this-many eligible breaks, a likely wet or cold outlook earns its
#: grounded lifestyle line (weather_outlook.remark_for), room permitting.
REMARK_EVERY = 3


def _cap(text: str) -> str:
    return text[:1].upper() + text[1:] if text else text


def _weather_sentence_end(text: str, wx: str) -> int | None:
    """Index of the full stop closing the sentence that carries `wx`."""
    at = text.find(wx)
    if at < 0:
        return None
    end = text.find(".", at + len(wx))
    while end >= 0 and end + 1 < len(text) and not text[end + 1].isspace():
        end = text.find(".", end + 1)      # a decimal or an initial, not an end
    return end if end >= 0 else None


def _attach_outlook(text: str, wx: str, p: BreakPacket, max_words: int,
                    seed: int, recent: tuple[str, ...]
                    ) -> tuple[str, str | None]:
    """The chosen forecast opportunity placed with the weather reading it
    belongs to: as a tail on the weather sentence ('..., but rain is on the
    way tonight.'), as its own short sentence ('Rain moves in this
    evening.'), or -- a full outlook -- as 'Looking ahead, ...'. Shed whole,
    never cut, when the budget has no room; returns (text, tag|None)."""
    outlook = (p.weather_outlook or "").strip()
    if not outlook or not wx:
        return text, None
    end = _weather_sentence_end(text, wx)
    if end is None:
        return text, None
    room = max_words - len(text.split())
    last = " ".join(recent[:3]).lower()
    options: list[tuple[str, str]] = []      # (tag, rendered text)
    if p.weather_outlook_kind.startswith("full"):
        sentence = f" {OUTLOOK_FULL_LEAD}{outlook}."
        options.append(("wxo.full", text[:end + 1] + sentence + text[end + 1:]))
    else:
        variants = list(p.weather_outlook_variants) or [outlook]
        start = seed % len(variants)
        order = [variants[(start + k) % len(variants)] for k in range(len(variants))]
        # a phrasing the last few breaks used goes to the back of the line
        order.sort(key=lambda v: v.lower() in last)
        for v in order:
            if p.weather_outlook_tail and v == outlook:
                options.append(("wxo.tail", text[:end] + ", "
                                + p.weather_outlook_tail + text[end:]))
            else:
                options.append(("wxo.sentence", text[:end + 1] + " "
                                + _cap(v) + "." + text[end + 1:]))
        if p.weather_outlook_tail and not any(t == "wxo.tail" for t, _ in options):
            options.append(("wxo.tail", text[:end] + ", "
                            + p.weather_outlook_tail + text[end:]))
    for tag, rendered in options:
        added = len(rendered.split()) - len(text.split())
        if added <= room:
            remark = (p.weather_remark or "").strip()
            if remark and _seed(p.ending_name, p.next_name, outlook, "remark") \
                    % REMARK_EVERY == 0 and remark.lower() not in last:
                r_end = _weather_sentence_end(rendered, wx)
                if tag == "wxo.sentence" or tag == "wxo.full":
                    r_end = rendered.find(".", r_end + 1) if r_end is not None else None
                if r_end is not None and r_end >= 0 and \
                        len(rendered.split()) + len(remark.split()) <= max_words:
                    rendered = rendered[:r_end + 1] + " " + remark + rendered[r_end + 1:]
                    tag += "+wxr"
            return rendered, tag
    return text, None


def _pick(pool: tuple[tuple[str, str], ...], seed: int,
          recent: tuple[str, ...], recent_ids: tuple[str, ...] = (),
          **values: str) -> tuple[str, str]:
    """Select from simple string-tuple pools."""
    n = len(pool)
    avoid = {_base_id(i) for i in list(recent_ids or ())[:AVOID_RECENT]}
    last = (recent or ("",))[0] if recent else ""
    start = seed % n
    best: tuple[int, str, str] | None = None
    for k in range(n):
        tid, tpl = pool[(start + k) % n]
        text = tpl.format(**values)
        penalty = (2 if tid in avoid else 0) + (
            1 if last and _repeats(tpl, text, last) else 0)
        if penalty == 0:
            return tid, text
        if best is None or penalty < best[0]:
            best = (penalty, tid, text)
    assert best is not None
    return best[1], best[2]


def _pick_frame(frames: tuple[Frame, ...] | list[Frame],
                seed: int,
                recent: tuple[str, ...],
                recent_ids: tuple[str, ...] = (),
                daypart: str = "",
                can_name_station: bool = True,
                ending_artist: str = "",
                next_artist: str = "",
                target_words: tuple[int, int] | None = None,
                max_words: int | None = None,
                **values: str) -> tuple[Frame, str]:
    """Select the best structural frame from a pool according to rotation,
    opening-family suppression, daypart affinity, budget fit, and safety constraints."""
    candidates = []
    for f in frames:
        if f.contains_station and not can_name_station:
            continue
        # A side the frame carries on its ARTIST ALONE -- tagged partial,
        # or simply a template without that side's title -- is offered
        # only when that artist is long enough for the anchor test to see
        # it (F-03-02). The compact frames omit BOTH titles, and a tag
        # names one side, so the template is read as well: "That was U2.
        # It's 3:15 PM. The Fair Weather Club is next." left the ending
        # unpaid.
        if ((f.partial_side == "next" or "{nt}" not in f.template)
                and not _matchable(next_artist)):
            continue
        if ((f.partial_side == "ending" or "{et}" not in f.template)
                and not _matchable(ending_artist)):
            continue
        candidates.append(f)
    if not candidates:
        candidates = list(frames)

    n = len(candidates)
    avoid = {_base_id(i) for i in list(recent_ids or ())[:AVOID_RECENT]}
    last_text = (recent or ("",))[0] if recent else ""
    last_family = _opening_family(last_text)
    start = seed % n
    best: tuple[int, Frame, str] | None = None

    for k in range(n):
        frame = candidates[(start + k) % n]
        text = frame.template.format(**values)
        penalty = 0
        if _base_id(frame.id) in avoid:
            penalty += 8
        if last_text and _repeats(frame.template, text, last_text):
            penalty += 4
        if last_family and frame.opening_family == last_family:
            penalty += 3
        if daypart and frame.daypart_affinity and daypart not in frame.daypart_affinity:
            penalty += 2

        # Word budget / length affinity
        words = len(text.split())
        if max_words is not None and words > max_words:
            # Over ceiling: penalize heavily, proportional to excess
            penalty += 20 + (words - max_words) * 3
        elif frame.partial_side is not None and (max_words is None or max_words > 18):
            # Compact degradation frames should only be selected under tight budget pressure
            penalty += 10

        # Word budget soft target affinity. Below-target is capped at a
        # NUDGE: an uncapped per-word penalty made the longest frame in a
        # pool beat seed rotation for every break the moment the padding
        # tier was removed -- which is the pressure that bred
        # the padding in the first place. The target is soft affinity; a
        # shorter grounded frame must stay reachable by rotation.
        if target_words is not None:
            t_low, t_high = target_words
            if words < t_low:
                penalty += min(t_low - words, 2)
            elif words > t_high:
                penalty += (words - t_high) * 2

        if penalty == 0:
            return frame, text
        if best is None or penalty < best[0]:
            best = (penalty, frame, text)

    assert best is not None
    return best[1], best[2]


# ---------------------------------------------------------------------------
# Request Liners
# ---------------------------------------------------------------------------

def _ack(p: BreakPacket) -> dict[str, Any]:
    artist = str(p.request.get("requested_artist") or "").strip()
    pool = ACK if artist else ACK_NO_ARTIST
    tid, text = _pick(pool, _seed(artist, str(p.request.get("current_song") or "")),
                      p.recent_break_texts, p.recent_template_ids,
                      artist=artist)
    _check_no_leak(text)
    return {"text": text, "template_id": tid,
            "facts_used": ["requested_artist"] if artist else []}


# ---------------------------------------------------------------------------
# Main Deterministic Entrypoint
# ---------------------------------------------------------------------------

def write(p: BreakPacket, station_name: str | None = None) -> dict[str, Any] | None:
    """{'text', 'template_id', 'facts_used'} from the packet alone, or
    None when the packet has nothing truthful to say about the music."""
    if p.purpose == PURPOSE_STATION_REQUEST:
        return _ack(p)
    if p.sign_on and p.sign_on.get("n"):
        return _with_sign_on(p, station_name)
    if p.seasonal_moment:
        # the opener wraps the whole break, a request acknowledgment included
        return _with_seasonal(p, write(replace(p, seasonal_moment=None), station_name),
                              station_name)
    if p.request_ack:
        out = _with_request(p, station_name)
        if out is not None:
            return out
        p = replace(p, request_ack=None)
    return _write(p, station_name)


#: Station Sign-On calendar: the entries named after the lead, and the
#: count of the rest (station_sign_on.calendar_choice).
SIGN_ON_CAL_MORE = (
    ("so.cal.later", "Later, {entries}."),
    ("so.cal.after_that", "After that, {entries}."),
    ("so.cal.also", "Also today, {entries}."),
)
SIGN_ON_CAL_ALLDAY = (
    ("so.cal.allday_also", "Also on your calendar today: {titles}."),
    ("so.cal.allday_and", "And all day today, {titles}."),
)
SIGN_ON_CAL_REST = (
    ("so.cal.plus", "Plus {n} more on your calendar today."),
    ("so.cal.and_more", "And {n} more on the calendar today."),
)
_COUNT_WORDS = ("zero", "one", "two", "three", "four", "five", "six",
                "seven", "eight", "nine", "ten")


def _and_list(items: list[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def _sign_on_calendar(p: BreakPacket, seed: int
                      ) -> tuple[list[str], list[str], list[str]]:
    """(sentences, template ids, facts used) for a welcome-back break's
    calendar: the lead entry in the ordinary calendar clause, the entries
    named after it grouped in one sentence (timed ones with their supplied
    start, all-day ones by title), and the count of the rest. Only
    supplied titles, times and leads; nothing about any entry is added."""
    so = p.sign_on or {}
    out: list[str] = []
    tids: list[str] = []
    used: list[str] = []
    recent, recent_ids = p.recent_break_texts, p.recent_template_ids
    lead = p.calendar_event if (p.calendar_event or {}).get("title") else None
    if lead is None:
        return out, tids, used
    clause = _calendar_clause(lead, seed, recent, recent_ids,
                              chattiness=p.chattiness)
    if clause is None:
        return out, tids, used
    tids.append(clause[0])
    out.append(clause[1])
    used.append("calendar_event")
    more = [e for e in so.get("calendar_more") or ()
            if isinstance(e, dict) and str(e.get("title") or "").strip()]
    timed = [f"{str(e['title']).strip()} at {str(e.get('start_time')).strip()}"
             for e in more if not e.get("all_day")
             and str(e.get("start_time") or "").strip()]
    allday = [str(e["title"]).strip() for e in more
              if e.get("all_day") or not str(e.get("start_time") or "").strip()]
    if timed:
        tid, text = _pick(SIGN_ON_CAL_MORE, seed, recent, recent_ids,
                          entries=_and_list(timed))
        tids.append(tid)
        out.append(text)
    if allday:
        tid, text = _pick(SIGN_ON_CAL_ALLDAY, seed, recent, recent_ids,
                          titles=_and_list(allday))
        tids.append(tid)
        out.append(text)
    if more:
        used.append("sign_on_calendar")
    rest = int(so.get("calendar_rest") or 0)
    if rest > 0:
        n = _COUNT_WORDS[rest] if rest < len(_COUNT_WORDS) else str(rest)
        tid, text = _pick(SIGN_ON_CAL_REST, seed, recent, recent_ids, n=n)
        tids.append(tid)
        out.append(text)
    return out, tids, used


#: Where one sentence ends and the next begins.
_SENTENCE_GAP = re.compile(r"[.!?](?=\s+|$)")


def _name_spans(text: str, names: tuple[str, ...]) -> list[int]:
    """Where each of `names` occurs in `text` as written, whole words only
    (an artist called "B" is not every letter b): the start offsets."""
    out: list[int] = []
    for name in names:
        name = (name or "").strip()
        if name:
            out += [m.start() for m in re.finditer(
                rf"(?<![\w]){re.escape(name)}(?![\w])", text)]
    return out


def _masked(text: str, p: BreakPacket) -> str:
    """`text` with the songs' own names blanked, so a title such as "Mr.
    Brightside" is not read as a sentence end."""
    for name in sorted({x for x in (p.ending_artist, p.ending_title,
                                    p.next_artist, p.next_title,
                                    p.ending_name, p.next_name) if x},
                       key=len, reverse=True):
        text = text.replace(name, "x" * len(name))
    return text


def _split_intro(text: str, p: BreakPacket) -> tuple[str, str]:
    """(before, intro): `text` cut at the start of the sentence that last
    names the NEXT song, with whatever followed that sentence moved in
    front of it -- so the introduction is the last thing said. ('', text)
    when the next song is named in the first sentence; (text, '') when it
    is not named at all."""
    masked = _masked(text, p)
    hits = _name_spans(text, (p.next_artist, p.next_title))
    if not hits:
        return text, ""
    at = max(hits)
    begin = 0
    for m in _SENTENCE_GAP.finditer(masked, 0, at):
        begin = m.end()
    m = _SENTENCE_GAP.search(masked, at)
    finish = m.end() if m else len(text)
    before = text[:begin].strip()
    intro = text[begin:finish].strip()
    after = text[finish:].strip()
    return " ".join(x for x in (before, after) if x), intro


def _back_announce_first(text: str, p: BreakPacket) -> tuple[str, str]:
    """(back-announcement, rest) when `text` opens with a sentence that
    names only the song that ended -- no next song, no clock, no weather --
    so the welcome can follow it; else ('', text)."""
    m = _SENTENCE_GAP.search(_masked(text, p))
    if m is None:
        return "", text
    first = text[:m.end()]
    if not _name_spans(first, (p.ending_artist, p.ending_title)):
        return "", text
    if _name_spans(first, (p.next_artist, p.next_title, p.station_time,
                           _weather_clause(p.current_weather))):
        return "", text
    return first.strip(), text[m.end():].strip()


def _intro_last(frame_text: str, extras: list[str | None],
                p: BreakPacket) -> str:
    """`frame_text` with `extras` (a calendar clause, a clock, a station
    ID, a weather reading) said BEFORE the sentence that introduces the
    next song, so that introduction is the last thing said (Owner 12-05:
    every break, not only a welcome back). With no next song in the frame
    the extras follow it, as they always did. The split is made on the
    frame's own words, before anything is added, so a calendar title can
    never be mistaken for the song."""
    rest, intro = _split_intro(frame_text, p)
    return " ".join(x for x in (rest, *extras, intro) if x)


def _with_sign_on(p: BreakPacket,
                  station_name: str | None = None) -> dict[str, Any] | None:
    """Station Sign-On: a welcome-back break in the order a host would say
    it (Owner 12-04) -- the song that ended, the welcome (greeting, station,
    day), the time, the weather and the forecast, the calendar, anything
    else, and the next song's introduction LAST.

    The ordinary break -- songs, clock, weather, forecast, in the ordinary
    frames -- is written without the calendar inside the words the welcome
    and the calendar leave. The welcome follows a sentence that only
    back-announces the song that ended, else it opens the break; the
    calendar (the lead entry, the ones named after it, the count of the
    rest) goes right before the next song's introduction, and anything the
    frame put after that introduction moves in front of it. The welcome
    names the station, so the break does not name it again. None when there
    is no break to open (no track facts)."""
    so = p.sign_on or {}
    line = str(so.get("line") or "").strip()
    seed = _seed(str(so.get("opened_at") or ""), p.ending_name, p.next_name,
                 "sign_on")
    cal, cal_tids, cal_used = _sign_on_calendar(p, seed)
    if not line and not cal:
        return write(replace(p, sign_on=None), station_name)
    cal_text = " ".join(cal)
    left = (int(p.max_words or 60) - len(line.split())
            - len(cal_text.split()))
    body = write(replace(p, sign_on={"opened": bool(line)},
                         calendar_event=None, max_words=max(1, left),
                         # the welcome is the greeting: no second one
                         daypart="" if line else p.daypart),
                 station_name)
    if not body:
        return body
    rest, intro = _split_intro(body["text"], p)
    head, rest = (_back_announce_first(rest, p) if line and rest
                  else ("", rest))
    text = " ".join(x for x in (head, line, rest, cal_text, intro) if x)
    _check_no_leak(text)
    tid = "+".join(x for x in [body.get("template_id") or ""] + cal_tids
                   + (["so.welcome"] if line else []) if x)
    return {"text": text, "template_id": tid,
            "facts_used": (["sign_on"] if line else [])
            + list(body.get("facts_used") or []) + cal_used}


def _with_seasonal(p: BreakPacket, out: dict[str, Any] | None,
                   station_name: str | None = None) -> dict[str, Any] | None:
    """Seasonal Awareness: the ordinary break, opened by one short line about
    the calendar moment -- only when the whole still fits `max_words` (the
    line is shed whole, never the break's obligations), and never the line
    recent breaks aired with. The clock-change reminder on its evening may
    first make room for itself (_reminder_room)."""
    if not out:
        return out
    import seasonal_context
    recent = [x for tid in p.recent_template_ids for x in str(tid).split("+")
              if x.startswith("sz.")]
    said = seasonal_context.floor_line(p.seasonal_moment, avoid=recent)
    if said is None:
        return out
    tid, line = said
    text = f"{line} {out['text']}"
    if len(text.split()) > int(p.max_words or 60):
        if not seasonal_context.required_reminder(p.seasonal_moment):
            return out
        roomier = _reminder_room(p, out, len(line.split()), station_name)
        if roomier is None:
            return out                    # no room: the plain break; it stays due
        out, text = roomier, f"{line} {roomier['text']}"
    _check_no_leak(text)
    return {"text": text, "template_id": f"{out.get('template_id') or ''}+{tid}",
            "facts_used": list(out.get("facts_used") or []) + ["seasonal"]}


def _reminder_room(p: BreakPacket, out: dict[str, Any], line_words: int,
                   station_name: str | None) -> dict[str, Any] | None:
    """The same break written again inside the words the clock-change
    reminder leaves (Lab T-1, Owner 12-01: the reminder outranks optional
    colour), or None.

    Only the ceiling changes; the word target stays the break's own, so the
    frame choice still prefers a frame that names both songs in full and
    reaches for the compact, artist-only frame only when nothing else fits.
    What may yield: the frame's richness (a title, the station name, an
    optional clock or album note) and a forecast that is merely OFFERED --
    shed whole, never recorded as aired, so it is offered again. What may
    not: the songs (by name), a due clock or weather reading, an OWED
    forecast (forecast_changed), a calendar entry, a request
    acknowledgment. If those leave no room, the plain break airs and the
    reminder waits for the next break; no break exceeds its budget."""
    left = int(p.max_words or 60) - line_words
    if left <= 0:
        return None
    alt = write(replace(p, seasonal_moment=None, max_words=left,
                        target_words=word_target(p)), station_name)
    if not alt or len(alt["text"].split()) > left:
        return None
    owed = {"ending", "next", "calendar_event", "request_ack"}
    if "station_time" in p.required_service:
        owed.add("station_time")
    if "weather" in p.required_service:
        owed.add("current_weather")
    if p.forecast_changed:
        owed.add("weather_outlook")
    kept = set(out.get("facts_used") or []) & owed
    if not kept <= set(alt.get("facts_used") or []):
        return None
    return alt


def _with_request(p: BreakPacket, station_name: str | None) -> dict[str, Any] | None:
    """A break that names an accepted request as such (request_hosting): the
    break written WITHOUT the request's song, plus the sentence that names
    that song as the request's -- last when it introduces it ("...We got a
    request for more Ada Venn, so here's Quarry Light."), first when the
    song just ended ("That was Quarry Light, for the request for more Ada
    Venn. ..."). Every service obligation is the ordinary writer's, in the
    ordinary order. None when the song is not known by name (the plain
    break is written instead, and the acknowledgment stays due)."""
    import request_hosting as RH
    rec = dict(p.request_ack or {})
    back = rec.get("form") == RH.BACK
    artist, title = ((p.ending_artist, p.ending_title) if back
                     else (p.next_artist, p.next_title))
    if not (artist or title):
        return None
    recent = [part for tid in p.recent_template_ids for part in str(tid).split("+")
              if part.startswith("rq.")]
    said = RH.clause(rec, avoid=list(rec.get("recent_templates") or []) + recent,
                     song_title=title, song_artist=artist)
    if said is None:
        return None
    tid, sentence = said
    if back:
        rest = replace(p, ending_artist="", ending_title="", ending_name="",
                       request_ack=None)
    else:
        rest = replace(p, next_artist="", next_title="", next_name="", request_ack=None)
    if not rest.has_track_facts:
        # nothing on the other side to write the ordinary break around: the
        # acknowledgment alone would drop an owed clock, weather or calendar
        # entry, so the plain break is written and the request stays due
        return None
    base = _write(rest, station_name)
    if base is None:
        return None
    text = f"{sentence} {base['text']}" if back else f"{base['text']} {sentence}"
    if len(text.split()) > int(p.max_words or 60):
        return None                       # over budget: the plain break; it stays due
    base_tid = base.get("template_id") or ""
    used = list(base.get("facts_used") or []) + ["ending" if back else "next",
                                                 "request_ack"]
    _check_no_leak(text)
    return {"text": text, "template_id": f"{base_tid}+{tid}" if base_tid else tid,
            "facts_used": used}


def _write(p: BreakPacket, station_name: str | None = None) -> dict[str, Any] | None:
    """The ordinary break (write, without the seasonal opener or a request
    acknowledgment)."""
    if station_name is None:
        try:
            import settings
            station_name = settings.resolved_station_name()
        except Exception:
            station_name = "ParlorWave Radio"

    ea, et, na, nt = p.ending_artist, p.ending_title, p.next_artist, p.next_title
    ending_full, next_full = bool(ea and et), bool(na and nt)
    ending_any, next_any = bool(ea or et), bool(na or nt)
    if not ending_any and not next_any:
        return None

    # Service obligations
    clock_due = "station_time" in p.required_service and bool(p.station_time)
    wx = _weather_clause(p.current_weather)
    weather_due = "weather" in p.required_service and bool(wx)
    cal_event = p.calendar_event
    cal_due = cal_event is not None and bool((cal_event or {}).get("title"))
    can_name_station = _station_named(p)
    seed = _seed(p.ending_name, p.next_name)
    service_seed = _seed(p.ending_name, p.next_name, p.station_time)
    recent_ids = p.recent_template_ids
    recent_texts = p.recent_break_texts

    # Authoritative upstream word budget & target
    max_words = int(p.max_words or 60)
    target = word_target(p)

    # -----------------------------------------------------------------------
    # Case A: Both tracks known (the primary radio transition)
    # -----------------------------------------------------------------------
    if ending_full and next_full:
        values = {"ea": ea, "et": et, "na": na, "nt": nt,
                  "t": p.station_time, "w": wx, "station": station_name}

        # Sub-case A1: BOTH Clock and Weather are Due (Cohesive Combined Frame)
        # REQUIRED services NEVER drop: compact frames gracefully absorb budget pressure
        if clock_due and weather_due:
            frame, text = _pick_frame(
                JP_CK_WX_NX_FRAMES, service_seed, recent_texts, recent_ids,
                daypart=p.daypart, can_name_station=can_name_station,
                ending_artist=ea, next_artist=na,
                target_words=target, max_words=max_words, **values)
            tid = f"{frame.id}+{frame.clock_sub_id}+{frame.wx_sub_id}"
            used = ["ending", "next", "station_time", "current_weather"]
            if frame.contains_station:
                used.append("station_id")
            if cal_due:
                c_clause = _calendar_clause(
                    p.calendar_event, service_seed, recent_texts, recent_ids,
                    words_left=max_words - len(text.split()),
                    chattiness=p.chattiness)
                if c_clause:
                    text = _intro_last(text, [c_clause[1]], p)
                    used.append("calendar_event")
                    tid = f"{tid}+{c_clause[0]}"
            text, wxo = _attach_outlook(text, wx, p, max_words, service_seed,
                                        recent_texts)
            if wxo:
                used.append("weather_outlook")
                tid = f"{tid}+{wxo}"
            _check_no_leak(text)
            return {"text": text, "template_id": tid, "facts_used": used}

        # Sub-case A2: Clock Due (Weather Not Due)
        # REQUIRED clock NEVER drops: compact frames degrade music detail under pressure
        if clock_due:
            frame, text = _pick_frame(
                JP_CK_NX_FRAMES, service_seed, recent_texts, recent_ids,
                daypart=p.daypart, can_name_station=can_name_station,
                ending_artist=ea, next_artist=na,
                target_words=target, max_words=max_words, **values)
            tid = f"{frame.id}+{frame.clock_sub_id}"
            used = ["ending", "next", "station_time"]
            if frame.contains_station:
                used.append("station_id")
            if cal_due:
                c_clause = _calendar_clause(
                    p.calendar_event, service_seed, recent_texts, recent_ids,
                    words_left=max_words - len(text.split()),
                    chattiness=p.chattiness)
                if c_clause:
                    text = _intro_last(text, [c_clause[1]], p)
                    used.append("calendar_event")
                    tid = f"{tid}+{c_clause[0]}"
            _check_no_leak(text)
            return {"text": text, "template_id": tid, "facts_used": used}

        # Sub-case A3: Weather Due (Clock Not Due)
        # REQUIRED weather NEVER drops: compact frames degrade music detail under pressure
        if weather_due:
            frame, text = _pick_frame(
                JP_WX_NX_FRAMES, service_seed, recent_texts, recent_ids,
                daypart=p.daypart, can_name_station=can_name_station,
                ending_artist=ea, next_artist=na,
                target_words=target, max_words=max_words, **values)
            tid = f"{frame.id}+{frame.wx_sub_id}"
            used = ["ending", "next", "current_weather"]
            if frame.contains_station:
                used.append("station_id")
            if cal_due:
                c_clause = _calendar_clause(
                    p.calendar_event, service_seed, recent_texts, recent_ids,
                    words_left=max_words - len(text.split()),
                    chattiness=p.chattiness)
                if c_clause:
                    text = _intro_last(text, [c_clause[1]], p)
                    used.append("calendar_event")
                    tid = f"{tid}+{c_clause[0]}"
            text, wxo = _attach_outlook(text, wx, p, max_words, service_seed,
                                        recent_texts)
            if wxo:
                used.append("weather_outlook")
                tid = f"{tid}+{wxo}"
            _check_no_leak(text)
            return {"text": text, "template_id": tid, "facts_used": used}

        # Sub-case A4: Calendar Due alone
        if cal_due and calendar_hosting.reading(
                str((cal_event or {}).get("title") or "")):
            # A title the glossary reads gets its guessing line after a
            # plain transition, when the two fit together; otherwise the
            # calendar frames below, exactly as before.
            frame, text = _pick_frame(
                JP_NX_FRAMES, seed, recent_texts, recent_ids,
                daypart=p.daypart, can_name_station=can_name_station,
                ending_artist=ea, next_artist=na,
                target_words=target, max_words=max_words, **values)
            recent_parts = tuple(
                part for i in list(recent_ids or ())[:AVOID_RECENT]
                for part in str(i).split("+"))
            guessing = calendar_hosting.line(
                cal_event, seed=seed, chattiness=p.chattiness,
                words_left=max_words - len(text.split()),
                avoid_ids=recent_parts)
            if guessing:
                text = _intro_last(text, [guessing[1]], p)
                used = ["ending", "next", "calendar_event"]
                if frame.contains_station:
                    used.append("station_id")
                _check_no_leak(text)
                return {"text": text, "template_id": f"{frame.id}+{guessing[0]}",
                        "facts_used": used}
        if cal_due:
            is_allday = bool((cal_event or {}).get("all_day"))
            pool = JP_CL_NX_ALLDAY_FRAMES if is_allday else JP_CL_NX_TIMED_FRAMES
            title = str((cal_event or {}).get("title") or "")
            start = str((cal_event or {}).get("start_time") or "")
            lead = str((cal_event or {}).get("lead") or "")
            c_values = {**values, "title": title, "start": start, "lead": lead}
            frame, text = _pick_frame(
                pool, seed, recent_texts, recent_ids,
                daypart=p.daypart, can_name_station=can_name_station,
                ending_artist=ea, next_artist=na,
                target_words=target, max_words=max_words, **c_values)
            cal_id = "cal.allday_on" if is_allday else "cal.starts_at"
            tid = f"{frame.id}+{cal_id}"
            used = ["ending", "next", "calendar_event"]
            _check_no_leak(text)
            return {"text": text, "template_id": tid, "facts_used": used}

        # Sub-case A5: Quiet Break (No required service payload)
        colour = None
        if p.chattiness == "high":
            if wx and not weather_due:
                colour = "weather"
            elif p.daypart in GREETINGS and not clock_due:
                colour = "greeting"
            elif p.ending_album and ea and et:
                colour = "album"

        if colour == "album":
            first_frame = JP_NX_FRAMES[0]
            tid = f"{first_frame.id}.album"
            text = first_frame.template.format(**values).replace(
                f"{ea} with {et}.", f"{ea} with {et}, from the album {p.ending_album}.", 1)
            used = ["ending", "next", "ending_album"]
            _check_no_leak(text)
            return {"text": text, "template_id": tid, "facts_used": used}

        if colour == "weather":
            frame, text = _pick_frame(
                JP_WX_NX_FRAMES, seed, recent_texts, recent_ids,
                daypart=p.daypart, can_name_station=can_name_station,
                ending_artist=ea, next_artist=na,
                target_words=target, max_words=max_words, **values)
            tid = f"{frame.id}+{frame.wx_sub_id}"
            used = ["ending", "next", "current_weather"]
            text, wxo = _attach_outlook(text, wx, p, max_words, seed,
                                        recent_texts)
            if wxo:
                used.append("weather_outlook")
                tid = f"{tid}+{wxo}"
            _check_no_leak(text)
            return {"text": text, "template_id": tid, "facts_used": used}

        # Discretionary quiet break with optional station voice & budget shedding
        talkative = p.chattiness != "low"
        opt_clock = talkative and bool(p.station_time) and _occasional(p, "clock", CLOCK_EVERY)
        opt_id = talkative and can_name_station and _occasional(p, "station_id", STATION_ID_EVERY)

        frame, text = _pick_frame(
            JP_NX_FRAMES, seed, recent_texts, recent_ids,
            daypart=p.daypart, can_name_station=can_name_station,
            ending_artist=ea, next_artist=na,
            target_words=target, max_words=max_words, **values)
        tid = frame.id
        parts: list[str | None] = [text]
        optional: list[tuple[int, int]] = []

        clock_id = None
        clock_idx = None
        if opt_clock:
            clock_pool = tuple(m for m in _clock_pool(p) if m[0] != CLOCK_WITH_ID) if frame.contains_station else _clock_pool(p)
            clock_id, c_clause = _pick(clock_pool, service_seed, recent_texts, recent_ids,
                                     t=p.station_time, station=station_name)
            parts.append(c_clause)
            clock_idx = len(parts) - 1
            optional.append((2, clock_idx))
            tid = f"{tid}+{clock_id}"

        id_idx = None
        if opt_id and clock_id != CLOCK_WITH_ID and not frame.contains_station:
            sid, s_clause = _pick(STATION_ID, service_seed, recent_texts, recent_ids,
                                station=station_name)
            parts.append(s_clause)
            id_idx = len(parts) - 1
            optional.append((1, id_idx))
            tid = f"{tid}+{sid}"

        greeting_idx = None
        if colour == "greeting":
            parts.insert(0, GREETINGS[p.daypart])
            greeting_idx = 0
            optional = [(prio, idx + 1) for prio, idx in optional]
            if clock_idx is not None:
                clock_idx += 1
            if id_idx is not None:
                id_idx += 1
            optional.append((0, 0))

        def _render_quiet() -> str:
            # the optional clock and station ID go before the next song's
            # introduction; a greeting still opens the break
            at = 1 if greeting_idx is not None else 0
            if parts[at] is None:
                return " ".join(x for x in parts if x)
            body = _intro_last(parts[at], parts[at + 1:], p)
            return " ".join(x for x in (*parts[:at], body) if x)

        text = _render_quiet()
        # Word budget priority shedding: optional colour (0), then ID (1), then clock (2)
        effective_budget = max_words
        for _prio, idx in sorted(optional):
            if len(text.split()) <= effective_budget:
                break
            parts[idx] = None
            text = _render_quiet()

        while len(text.split()) > effective_budget and len([x for x in parts if x]) > 1:
            for i in range(len(parts) - 1, -1, -1):
                if parts[i]:
                    parts[i] = None
                    break
            text = _render_quiet()

        final_used = ["ending", "next"]
        if clock_idx is not None and parts[clock_idx] is not None:
            final_used.append("station_time")
        if id_idx is not None and parts[id_idx] is not None:
            final_used.append("station_id")
        if greeting_idx is not None and parts[greeting_idx] is not None:
            final_used.append("daypart")
        if frame.contains_station and "station_id" not in final_used:
            final_used.append("station_id")

        _check_no_leak(text)
        return {"text": text, "template_id": tid, "facts_used": final_used}

    # -----------------------------------------------------------------------
    # Case B: Single-Sided or Sparse Metadata
    # -----------------------------------------------------------------------
    values = {"ea": ea, "et": et, "na": na, "nt": nt}
    if next_full and not ending_any:
        pool, used = NEXT_ONLY, ["next"]
    elif ending_full and not next_any:
        pool, used = ENDING_ONLY, ["ending"]
    else:
        # sparse: at least one track has only one of artist/title
        e, n = _label(ea, et), _label(na, nt)
        values = {"e": e, "n": n}
        if e and n:
            pool, used = SPARSE_BOTH, ["ending", "next"]
        elif e:
            pool, used = SPARSE_ENDING, ["ending"]
        elif n:
            pool, used = SPARSE_NEXT, ["next"]
        else:
            return None

    tid, sentence = _pick(pool, seed, recent_texts, recent_ids, **values)
    parts: list[str] = []

    if clock_due:
        clock_id, c_clause = _pick(_clock_pool(p), service_seed, recent_texts, recent_ids,
                                 t=p.station_time, station=station_name)
        parts.append(c_clause)
        used.append("station_time")
        tid = f"{tid}+{clock_id}"

    if weather_due:
        wtid, w_clause = _pick(WEATHER, service_seed, recent_texts, recent_ids, w=wx)
        parts.append(w_clause)
        used.append("current_weather")
        tid = f"{tid}+{wtid}"

    if cal_due:
        c_clause = _calendar_clause(
            p.calendar_event, service_seed, recent_texts, recent_ids,
            words_left=max_words - len(" ".join(
                x for x in (sentence, *parts) if x).split()),
            chattiness=p.chattiness)
        if c_clause:
            parts.append(c_clause[1])
            used.append("calendar_event")
            tid = f"{tid}+{c_clause[0]}"

    # the clock, the weather and the calendar before the next song's
    # introduction; with only the song that ended, after it as before
    text = _intro_last(sentence, parts, p)
    if weather_due:
        text, wxo = _attach_outlook(text, wx, p, max_words, service_seed,
                                    recent_texts)
        if wxo:
            used.append("weather_outlook")
            tid = f"{tid}+{wxo}"
    _check_no_leak(text)
    return {"text": text, "template_id": tid, "facts_used": used}
