"""Speech-only text normalization: the last thing that touches DJ copy
before it reaches a TTS provider.

The transcript and the utterance are different artifacts. What Music Brain
stores, shows in /dj/status and hands to the dashboard is the writer's
text, unchanged; what a synthesizer needs is sometimes spelled
differently. Chatterbox reads "8:37 PM" as the cardinal number eight
thousand thirty-seven (observed repeatedly), so the TTS-bound COPY
says "eight thirty-seven PM" while the stored line keeps its colon.

Deliberately tiny and provider-independent: normalization is an editorial
property of the speech, not of any one synthesizer, so it lives above the
provider seam and applies to every writer/provider combination. Two rules
today: clocks, and the STATION'S OWN FREQUENCY. Chatterbox has no number
handling at all (its punc_norm only tidies punctuation), so a station name
like "101.5 QPRW" reaches the model as digits and can come back garbled --
even when every station mention in the written copy is exactly
right. The frequency is spelled the way radio says it,
but ONLY inside the configured station name (or as that same frequency
standing alone); no other number in a line is touched. The music-metadata pronunciation work (Live -> /laiv/,
context-sensitive read/lead/bass, learned user overrides) will add rules
here rather than replace this module -- but none of that machinery is built
yet, and this file must not grow a framework in anticipation of it. Common
abbreviations ("40 oz.", "Pt. 1", "Mr.", "St.") are said as words where
their context leaves one reading (normalize_abbreviations): a flat list of
rules, not a lexicon.
"""

import re

# 12-hour clock in ordinary prose: 1-12, :00-:59, and an explicit AM/PM
# (with or without periods, either case, spaced or not). The meridiem is
# REQUIRED -- "version 8:37", "8:37 remaining" and every other
# colon-separated pair stay untouched -- and the leading word boundary
# keeps a 24-hour "18:37" from matching its own tail.
_CLOCK_RE = re.compile(
    r"\b(1[0-2]|0?[1-9]):([0-5][0-9])(\s*)([AaPp]\.?[Mm]\.?)(?![A-Za-z])")
# An hour with its meridiem and no minutes: "7 PM", "12 AM", "9 p.m.". Not
# after a digit, a point, a colon, a currency sign or a dash, so "88.5 PM",
# "$5 PM", the minutes of "8:37 PM" and the end of a range ("5-7 PM", left
# whole as before) can never be read as an hour.
_HOUR_CLOCK_RE = re.compile(
    r"(?<![\d.:,$\-\u2013])\b(1[0-2]|0?[1-9])(\s*)([AaPp]\.?[Mm]\.?)(?![A-Za-z])")

_ONES = ("zero", "one", "two", "three", "four", "five", "six", "seven",
         "eight", "nine", "ten", "eleven", "twelve", "thirteen", "fourteen",
         "fifteen", "sixteen", "seventeen", "eighteen", "nineteen")
_TENS = {2: "twenty", 3: "thirty", 4: "forty", 5: "fifty", 6: "sixty",
         7: "seventy", 8: "eighty", 9: "ninety"}


def _number_words(n: int) -> str:
    """Integers 0-99 in words (clock minutes, FM frequencies). A local
    three-liner rather than a spelling dependency."""
    if n < 20:
        return _ONES[n]
    tens, ones = divmod(n, 10)
    word = _TENS[tens]
    return f"{word}-{_ONES[ones]}" if ones else word


def _noon_or_midnight(hour: int, minute: int, meridiem: str) -> str | None:
    """12:00 PM is noon and 12:00 AM midnight: "twelve PM" is the one clock
    a listener has to stop and decode, and radio never says it."""
    if hour == 12 and minute == 0:
        return "noon" if meridiem[:1].lower() == "p" else "midnight"
    return None


def _keep_full_stop(match: re.Match, spoken: str) -> str:
    """A dotted "p.m." that ended its sentence took the full stop with it:
    when the meridiem is dropped (noon, midnight), the stop must stay."""
    meridiem = match.group(match.lastindex)
    rest = match.string[match.end():match.end() + 2]
    if meridiem.endswith(".") and (not rest or re.match(r"\s+[A-Z\"']|\s*$", rest)):
        return spoken + "."
    return spoken


def _speak_clock(match: re.Match) -> str:
    hour, minute, gap, meridiem = (int(match.group(1)), int(match.group(2)),
                                   match.group(3), match.group(4))
    named = _noon_or_midnight(hour, minute, meridiem)
    if named:
        return _keep_full_stop(match, named)
    spoken_hour = _number_words(hour)
    if minute == 0:
        # "eight zero zero AM" is not how anyone says it.
        return f"{spoken_hour}{gap or ' '}{meridiem}"
    if minute < 10:
        spoken_minute = f"oh {_number_words(minute)}"
    else:
        spoken_minute = _number_words(minute)
    return f"{spoken_hour} {spoken_minute}{gap or ' '}{meridiem}"


def _speak_hour_clock(match: re.Match) -> str:
    hour, gap, meridiem = int(match.group(1)), match.group(2), match.group(3)
    named = _noon_or_midnight(hour, 0, meridiem)
    if named:
        return _keep_full_stop(match, named)
    return f"{_number_words(hour)}{gap or ' '}{meridiem}"


def normalize_clock_expressions(text: str) -> str:
    """12-hour clock times as words: 8:37 PM -> eight thirty-seven PM,
    7:05 AM -> seven oh five AM, 8:00 AM -> eight AM, 7 PM -> seven PM,
    12:00 PM -> noon, 12 AM -> midnight, 05:38 PM -> five thirty-eight PM.
    The surrounding prose, including every other number, is returned
    verbatim."""
    said = _CLOCK_RE.sub(_speak_clock, text or "")
    return _HOUR_CLOCK_RE.sub(_speak_hour_clock, said)


# A BARE clock -- "It's 5:38." with no AM/PM. Chatterbox reads it as "five
# thousand thirty-eight" most of the time (the spelled form reliably
# right). Spelled only where it is unmistakably the time: after
# "it's", "at", "by" and their kin, right after the station's own name
# ("... FM, 5:38"), before "on <station>", or opening a sentence and ending
# its clause ("5:38. ...", "5:38, ...") -- so "version 8:37", "8:37
# AMPLIFIER" and every other colon pair stay exactly as written.
_BARE_CLOCK_RE = re.compile(
    r"(?<![\d:.])\b(1[0-2]|[1-9]):([0-5][0-9])\b(?!:\d)(?!\s*[AaPp]\.?[Mm]\.?(?![A-Za-z]))")
_CLOCK_LEAD_RE = re.compile(
    r"(?:\b(?:it'?s|it\s+is|at|by|until|till|after|before|around|about|nearly|"
    r"almost|just\s+after|coming\s+up\s+on)\s+|\b(?:FM|AM|Radio)\W{0,2}\s*)$",
    re.I)
_SENTENCE_START_RE = re.compile(r"(?:^|[.!?][\"\u201d\u2019']?\s+)$")


def _speak_bare_clock(match: re.Match) -> str:
    hour, minute = int(match.group(1)), int(match.group(2))
    if minute == 0:
        return f"{_number_words(hour)} o'clock"
    spoken = (f"oh {_number_words(minute)}" if minute < 10
              else _number_words(minute))
    return f"{_number_words(hour)} {spoken}"


#: How far a bare clock may be from the station's own time and still be
#: given that time's AM/PM: "coming up on 7:15" at 7:12 AM, "just after
#: 8:40" at 8:43 PM. Beyond it the meridiem is unknown and none is said.
BARE_CLOCK_WINDOW_MIN = 60
_STATION_CLOCK_RE = re.compile(
    r"^\s*(1[0-2]|0?[1-9])(?::([0-5][0-9]))?\s*([AaPp])\.?\s*[Mm]\.?\s*$")


def station_minute(station_clock: str | None) -> int | None:
    """The station's own time ("5:38 PM", "7 PM": dj_context._fmt_clock) as a
    minute of the day, or None when it does not parse."""
    m = _STATION_CLOCK_RE.match(str(station_clock or ""))
    if not m:
        return None
    hour, minute = int(m.group(1)) % 12, int(m.group(2) or 0)
    return hour * 60 + minute + (720 if m.group(3).lower() == "p" else 0)


def _meridiem_near(hour: int, minute: int, station: int) -> str | None:
    """'AM' or 'PM' for the reading of hour:minute within the window of the
    station's time, or None when neither reading is that close."""
    for candidate in ((hour % 12) * 60 + minute, (hour % 12) * 60 + minute + 720):
        gap = abs(candidate - station)
        if min(gap, 1440 - gap) <= BARE_CLOCK_WINDOW_MIN:
            return "AM" if candidate < 720 else "PM"
    return None


def normalize_bare_clocks(text: str, station_clock: str | None = None) -> str:
    """Bare 12-hour clocks in clock position, as words (see above). With the
    station's own time (`station_clock`, authoritative), a bare clock that
    is that time -- within BARE_CLOCK_WINDOW_MIN -- is said with its
    meridiem ("It's 5:38." at 5:38 PM -> "It's five thirty-eight PM."), and
    noon and midnight by name. Nothing is guessed: without the station time,
    or for any other bare clock, no meridiem is added."""
    text = text or ""
    station = station_minute(station_clock)

    def _one(m: re.Match) -> str:
        lead = text[max(0, m.start() - 40):m.start()]
        tail = text[m.end():m.end() + 6]
        if _CLOCK_LEAD_RE.search(lead) or re.match(r"\s+on\b", tail) or (
                _SENTENCE_START_RE.search(lead)
                and re.match(r"\s*(?:[,.;!?]|$)", tail)):
            hour, minute = int(m.group(1)), int(m.group(2))
            meridiem = _meridiem_near(hour, minute, station) if station is not None else None
            if meridiem:
                named = _noon_or_midnight(hour, minute, meridiem)
                if named:
                    return named
                if minute == 0:
                    return f"{_number_words(hour)} {meridiem}"
                return f"{_speak_bare_clock(m)} {meridiem}"
            return _speak_bare_clock(m)
        return m.group(0)
    return _BARE_CLOCK_RE.sub(_one, text)


# Title glyphs said as words (Chatterbox reads the "+" in "Quarry Light +
# Slow Ferry" as a garbled word). Only a glyph standing alone between
# spaces: "AC/DC" and "R&B" are left as written. The stored text keeps the
# glyph; only the speech copy changes.
_GLYPHS = ((re.compile(r"\s\+\s"), " and "), (re.compile(r"\s&\s"), " and "),
           (re.compile(r"\s/\s"), ", "))


def normalize_glyphs(text: str) -> str:
    for rx, said in _GLYPHS:
        text = rx.sub(said, text or "")
    return text


_NUMBER_WORD = "|".join(sorted({*_ONES, *_TENS.values(), "one hundred",
                                 "noon", "midnight"},
                               key=len, reverse=True))
_LOWER_SENTENCE_NUMBER = re.compile(
    r"([.!?][\"\u201d\u2019']?\s+)(" + _NUMBER_WORD + r")\b")


def capitalize_spelled_starts(text: str) -> str:
    """A sentence that now OPENS with a number spelled out after another one
    (". one oh one point five QPRW, ...") gets its capital back.
    Lowercase there makes Kokoro run the station ID into the story with no
    sentence pause (less than half the pause it gets capitalised). The
    very start of a line has nothing to run into and is left as it was."""
    return _LOWER_SENTENCE_NUMBER.sub(
        lambda m: m.group(1) + m.group(2)[0].upper() + m.group(2)[1:], text or "")


# An FM frequency as a station name writes it: "88.5", "101.5", "88,5", the
# point written as a space ("88 5"), or a bare "97" / "106". Two or three
# digits standing alone -- never the tail of "1999", never glued to letters
# ("Z100") -- and only accepted when the value is on the FM dial (below).
_FREQ_RE = re.compile(
    r"(?<![\w.,])(?P<int>\d{2,3})(?:(?P<sep>[.,]|[ \t]+)(?P<dec>\d{1,2}))?"
    r"(?!\w|[.,]\d)")
# After a bare frequency, these say it is a measurement, not the station.
_MEASURE_RE = re.compile(r"\s*(?:%|percent\b|per\s+cent\b|degrees?\b|°)", re.I)
_FM_LOW, _FM_HIGH = 87, 108


def _spoken_fm(whole: str, sep: str | None, dec: str | None) -> str | None:
    """An FM frequency the way radio says it, or None when the digits are
    not one: 88.5 -> eighty-eight point five, 101.5 -> one oh one point five,
    100.3 -> one hundred point three, a bare 106 -> one oh six. A point
    written as a space is said as a short pause: 88 5 -> eighty-eight, five."""
    n = int(whole)
    if not _FM_LOW <= n <= _FM_HIGH:
        return None
    if dec is not None and not 87.5 <= n + int(dec) / 10 ** len(dec) <= 108.0:
        return None
    if n < 100:
        words = _number_words(n)
    elif n == 100:
        words = "one hundred"
    else:
        words = f"one oh {_ONES[n - 100]}"
    if dec is None:
        return words
    digits = " ".join(_ONES[int(d)] for d in dec)
    return f"{words}, {digits}" if sep.strip() == "" else f"{words} point {digits}"


def _fm_matches(name: str) -> list[re.Match]:
    return [m for m in _FREQ_RE.finditer(name)
            if _spoken_fm(m.group("int"), m.group("sep"), m.group("dec"))]


def spoken_station_name(name: str) -> str:
    """The configured station name as it should be SAID: its FM frequency in
    words, every other character exactly as configured. A name with no
    frequency comes back unchanged."""
    return _FREQ_RE.sub(
        lambda m: _spoken_fm(m.group("int"), m.group("sep"), m.group("dec"))
        or m.group(0), name or "")


def normalize_station_name(text: str, station_name: str | None) -> str:
    """The station's own name, and its frequency standing alone, as words.

    The name is matched however a writer spelled its frequency ("88.5",
    "88,5", "88 5") and in any letter case, but only WHOLE -- the frequency
    next to the rest of the configured name -- and is always said the way
    the configured name says it. A bare frequency is rewritten only in its
    configured decimal form ("88.5", never a bare "97") and never before %,
    percent or degrees. Every other number in the line stays as written."""
    name = (station_name or "").strip()
    found = _fm_matches(name)
    if not text or not found:
        return text
    parts, pos = [], 0
    for m in found:
        parts.append(_literal_pattern(name[pos:m.start()]))
        sep = r"(?:\s*[.,]\s*|\s+)" if m.group("dec") is not None else ""
        parts.append(re.escape(m.group("int")) + sep + re.escape(m.group("dec") or ""))
        pos = m.end()
    parts.append(_literal_pattern(name[pos:]))
    whole = re.compile(r"(?<![\w.,])" + "".join(parts) + r"(?!\w)", re.I)
    said = spoken_station_name(name)
    text = whole.sub(lambda _m: said, text)
    for m in found:
        if m.group("dec") is None or m.group("sep").strip() == "":
            continue
        freq = re.compile(r"(?<![\w.,])" + re.escape(m.group("int")) + r"[.,]"
                          + re.escape(m.group("dec")) + r"(?!\w|[.,]\d)")
        words = _spoken_fm(m.group("int"), ".", m.group("dec"))
        text = freq.sub(lambda f: f.group(0) if _MEASURE_RE.match(f.string, f.end())
                        else words, text)
    return text


def _literal_pattern(literal: str) -> str:
    """A run of the configured name, matched with any whitespace between
    its words."""
    words = literal.split()
    if not words:
        return r"\s*" if literal else ""
    lead = r"\s+" if literal[:1].isspace() else ""
    tail = r"\s+" if literal[-1:].isspace() else ""
    return lead + r"\s+".join(re.escape(w) for w in words) + tail


def normalize_calendar_title(text: str, title: str | None,
                             protected: tuple[str, ...] = ()) -> str:
    """The listener's calendar title, wherever this line says it, voiced
    the way it is meant (calendar_hosting.spoken_title: "Dr visit" ->
    "Doctor visit", "Team mtg" -> "Team meeting", "1830-2000" -> "eighteen
    thirty to twenty hundred"). Only the title's own span is touched --
    "Dr." in a song or band name elsewhere in the line is not -- and never
    a span inside a `protected` string (an operator's announcement riding
    the same break is carried as written). Whitespace inside the title is
    matched loosely: the cleaner has already collapsed it in the line."""
    if not title or not str(title).strip():
        return text
    import calendar_hosting
    words = str(title).split()
    pattern = re.compile(r"(?<![\w])" + r"\s+".join(re.escape(w) for w in words)
                         + r"(?![\w])", re.IGNORECASE)
    guarded: list[tuple[int, int]] = []
    for literal in protected or ():
        if literal and str(literal).strip():
            guarded += [(m.start(), m.end()) for m in re.finditer(
                _literal_pattern(str(literal)), text)]

    def say(m: re.Match) -> str:
        if any(a <= m.start() < b for a, b in guarded):
            return m.group(0)
        return calendar_hosting.spoken_title(m.group(0))
    return pattern.sub(say, text)


# --- abbreviations ------------------------------------------------------------
# A5-04: an album title like "12 oz. to Midnight" was
# heard as "twelve Oz [full stop] to Midnight", and a suite's "Side 1, Pt. 1" stopped
# dead at its period. Every engine (Chatterbox, Kokoro, Piper) takes ". " for
# the end of a sentence -- Chatterbox even cuts a long break into chunks
# there -- and reads the letters as it likes. So the speech copy says the
# WORD, and loses the abbreviation's period with it, but only where the
# context leaves one reading: a unit after a number, a part or volume before
# one, a courtesy title before a name, "St." told Saint from Street by its
# neighbours. Anything that can be a name or a plain word ("Oz", "Hope No
# More", "J. Pell", "A.B.C.", "Widget Inc.", "no small feat.") is left
# exactly as written, a period that also ended the sentence stays, and the
# stored line is never touched.

_ROMAN = {"I": "1", "II": "2", "III": "3", "IV": "4", "V": "5",
          "VI": "6", "VII": "7", "VIII": "8", "IX": "9", "X": "10"}
_ROMAN_RE = r"(?:I{1,3}|IV|VI{0,3}|IX|X)\b"
_NUMBER_WORD_RE = (r"(?i:one|two|three|four|five|six|seven|eight|nine|ten|"
                   r"eleven|twelve)\b")
_NUM_RANGE = r"\d+[ \t]*[-\u2013\u2014][ \t]*\d+"
_RANGE_RE = re.compile(r"^(\d+)[ \t]*[-\u2013\u2014][ \t]*(\d+)$")

#: Words that open a sentence of DJ copy: "Dr." right before one is a
#: street or the end of a sentence, never a name ("Harbor Dr. Next up").
_SENTENCE_OPENERS = {
    "The", "A", "An", "It", "It's", "Its", "This", "That", "That's",
    "Here", "Here's", "Next", "Up", "Coming", "On", "In", "At", "And",
    "But", "So", "Then", "Now", "Right", "Outside", "Currently", "From",
    "With", "Meanwhile", "Also", "Earlier", "You're", "You've",
}
#: The openers that cannot also go on with a title ("12 oz. To Midnight",
#: "Robots vs. The Night Shift"): after one of these, the period of a
#: unit or a "Vs." was the sentence's own full stop.
_NEW_SENTENCE = _SENTENCE_OPENERS - {"The", "A", "An", "On", "In", "At",
                                     "From", "With"}

# A number with its unit: "12 oz. to Midnight", "12oz.", "12 oz", "1 oz.",
# "12-oz.", "16 fl. oz.". No number, no unit: "Oz", "The Road to Oz",
# "Ozzie Harbor", "Ozone Days" never match.
_OZ_RE = re.compile(
    r"(?<![A-Za-z\d.])(?P<num>\d+(?:\.\d+)?|one\b)(?P<sep>[ \t]*|-)"
    r"(?:(?P<fl>fl\.?)[ \t]+)?(?P<unit>oz)(?P<dot>\.)?(?!\w)", re.IGNORECASE)
# Other units, only dotted and only after a number: "10 lbs.", "6 ft.",
# "24 hrs.", "3 mins.", "30 secs."
_UNIT_RE = re.compile(
    r"(?<![A-Za-z\d.])(?P<num>\d+(?:\.\d+)?)(?P<sep>[ \t]+|-)"
    r"(?P<unit>lbs?|ft|hrs?|mins?|secs?)\.(?!\w)", re.IGNORECASE)
_UNIT_WORDS = {
    "oz": ("ounce", "ounces"),
    "lb": ("pound", "pounds"), "lbs": ("pound", "pounds"),
    "ft": ("foot", "feet"),
    "hr": ("hour", "hours"), "hrs": ("hour", "hours"),
    "min": ("minute", "minutes"), "mins": ("minute", "minutes"),
    "sec": ("second", "seconds"), "secs": ("second", "seconds"),
}
# Part(s) and volume(s) before a number, a range, a Roman numeral or a
# number word: "Pt. 1", "Pt 2", "Pts. 1-5", "Pt. II", "Vol. 4", "Vols. 1-3".
# Title case with or without the period, any other case only dotted: "30
# pts 2 nights ago" and a calendar's "PT 2 PM" are left alone.
_PART_RE = re.compile(
    r"\b(?P<head>Pts?|Vols?|(?:pts?|vols?|PTS?|VOLS?)(?=\.))(?P<dot>\.?)"
    r"(?P<gap>[ \t]+)(?P<val>" + _NUM_RANGE + r"|\d+|" + _ROMAN_RE + r"|"
    + _NUMBER_WORD_RE + r")")
# Number(s): the period is required, and so is a digit after it -- "Hope
# No More", "No Answer" and "No. That was..." never match.
_NO_RE = re.compile(
    r"\b(?P<head>Nos?)\.(?P<gap>[ \t]+)(?P<val>" + _NUM_RANGE + r"|\d+)\b",
    re.IGNORECASE)
_HASH_RE = re.compile(r"(?<![\w#])#(?P<val>\d+)\b")
# Featuring: in brackets ("(feat. X)", "[ft. Y]", "(feat X)"), a dotted
# "feat." before a name, and a lowercase dotted "ft." that is not a measure.
_FEAT_PAREN_RE = re.compile(
    r"(?P<open>[(\[][ \t]*)(?P<head>(?i:feat|ft)\.|feat|ft)"
    r"(?=[ \t]+[A-Za-z0-9\"\u201c\u2018'*])")
_FEAT_RE = re.compile(
    r"\b(?P<head>feat|Feat|FEAT)\.(?=[ \t]+(?P<next>[A-Za-z0-9\"\u201c\u2018'*]"
    r"[\w'\u2019]*))")
_FT_RE = re.compile(r"\b(?P<head>ft)\.(?=[ \t]+[A-Z0-9\"\u201c\u2018'*])")
#: Before a sentence-final "feat." stands the English noun's determiner or
#: adjective: "no small feat.", "quite a feat.", "an impressive feat."
_FEAT_NOUN_LEADS = {"a", "an", "the", "no", "small", "mean", "quite", "real",
                    "rare", "great", "big", "huge", "some", "such", "that",
                    "this", "what", "impressive", "remarkable", "incredible",
                    "amazing"}
_FT_MEASURE_LEADS = {"in", "at", "to", "from", "near"}
_VS_RE = re.compile(
    r"\b(?P<head>[Vv][Ss])\.(?=[ \t]|$|[)\],;:])"
    r"|\b(?P<head2>[Vv]s)\b(?=[ \t]+[A-Za-z0-9\"\u201c\u2018'])")
# Courtesy titles before a name: "Mr. Lantern", "Morning Mr Heron",
# "Mrs. Field's Waltz", "Ms. Harbor". Case-sensitive: "MS walk" stays.
_HONORIFIC_RE = re.compile(
    r"\b(?P<head>Mr|Mrs|Ms)\.?(?=[ \t]+[A-Z0-9\"\u201c\u2018'])"
    r"|\b(?P<lower>mr|mrs|ms)\.(?=[ \t]+[A-Z0-9\"\u201c\u2018'])")
_HONORIFIC_WORDS = {"mr": "Mister", "mrs": "Missus", "ms": "Miz"}
_PREFIX_RE = re.compile(r"\b(?P<head>Sgt|Mt|Ft)\.(?=[ \t]+[A-Z])")
_PREFIX_WORDS = {"Sgt": "Sergeant", "Mt": "Mount", "Ft": "Fort"}
# Doctor before a name: "Dr. Pell", "Dr. Pell, PhD", "Dr Pell". Never before
# a lowercase word ("Dr visit" is the calendar pass's, inside its title only)
# and never before a sentence opener.
_DR_RE = re.compile(
    r"\b(?P<head>Dr|dr(?=\.))\.?(?=[ \t]+(?P<next>[A-Z][A-Za-z0-9'\u2019\-]*))")
# Saint or Street: "St. Corvin", "St. Fernwood" -> Saint; "East 9th St.",
# "Main St." and a clause-final "St." after a name -> Street.
_ST_RE = re.compile(r"\bSt\.(?=[ \t]|$|[/,);:\]\"\u201d\u2019'])")
_STREET_HEADS = {
    "main", "wall", "easy", "elm", "oak", "pine", "maple", "market", "broad",
    "high", "state", "church", "canal", "bourbon", "beale", "baker", "downing",
    "fleet", "abbey", "shakedown", "fascination", "sesame", "front", "water",
    "center", "centre", "spring", "union", "lake", "beech", "chestnut",
    "walnut", "cedar", "park", "fourth", "fifth", "sixth", "seventh", "eighth",
    "ninth", "tenth",
}
_ORDINAL_RE = re.compile(
    r"^(?:\d+(?:st|nd|rd|th)|first|second|third|fourth|fifth|sixth|seventh|"
    r"eighth|ninth|tenth|eleventh|twelfth)$", re.IGNORECASE)
# After a name: "Harbor Jr.", "Sam Field Sr.", "Lantern and the Ave.",
# "Field Bros."; and an alternate take: "(alt. lyrics)".
_POST_RE = re.compile(r"\b(?P<head>Jr|Sr|Ave|Bros)\.(?!\w)")
_POST_WORDS = {"Jr": "Junior", "Sr": "Senior", "Ave": "Avenue",
               "Bros": "Brothers"}
_CORP_TAILS = {"Records", "Pictures", "Studios", "Music", "Entertainment",
               "Publishing", "Label", "Band", "Orchestra"}
_ALT_RE = re.compile(
    r"\b(?P<head>alt)\.(?=[ \t]+(?:lyrics|version|mix|take|cut|edit|ending|"
    r"recording)\b)", re.IGNORECASE)

_CLOSERS = "\"\u201d\u2019')\\]"
_ONLY_CLOSERS_RE = re.compile(r"[" + _CLOSERS + r"]*\s*$")
_CLOSERS_THEN_STOP_RE = re.compile(r"[" + _CLOSERS + r"]*[.!?]")
_NEXT_WORD_RE = re.compile(r"[" + _CLOSERS + r"]*[ \t]+([A-Z][A-Za-z'\u2019]*)")
_PREV_WORD_RE = re.compile(r"([A-Za-z0-9'\u2019]+)[ \t]+$")


def _match_case(template: str, word: str) -> str:
    return word[:1].upper() + word[1:] if template[:1].isupper() else word


def _prev_word(text: str, pos: int) -> str:
    """The word right before `pos`, across spaces only: "" after any
    punctuation (a full stop, a comma, a bracket)."""
    m = _PREV_WORD_RE.search(text[:pos])
    return m.group(1) if m else ""


def _next_word(text: str, pos: int) -> str:
    """The capitalised word after `pos` (past closing quotes), or ""."""
    m = _NEXT_WORD_RE.match(text, pos)
    return m.group(1).replace("\u2019", "'") if m else ""


def _unit_stop(text: str, end: int) -> str:
    """'.' when the period of a unit or a "Vs." ending at `end` was also
    the sentence's full stop: nothing but closing quotes follows, or the
    next sentence opens ("He poured 40 oz. Next up ..."). Before the rest of
    a title ("12 oz. To Midnight") there is none to keep."""
    if _ONLY_CLOSERS_RE.match(text, end) or _next_word(text, end) in _NEW_SENTENCE:
        return "."
    return ""


def _post_stop(text: str, end: int, head: str) -> str:
    """'.' when the period after a name (Jr., Sr., Ave., Bros., a Street
    St.) closed the sentence: at the end, or before a capitalised word
    ("That was Harbor Jr. Field Day is next."), but not inside a name
    ("Field Bros. Records") or before punctuation of its own."""
    if _ONLY_CLOSERS_RE.match(text, end):
        return "."
    if _CLOSERS_THEN_STOP_RE.match(text, end):
        return ""
    nxt = _next_word(text, end)
    if not nxt or (head == "Bros" and nxt in _CORP_TAILS) or (
            head == "Ave" and len(nxt) == 1):
        return ""
    return "."


def _num_val(val: str) -> str:
    m = _RANGE_RE.match(val)
    if m:
        return f"{m.group(1)} to {m.group(2)}"
    return _ROMAN.get(val, val)


def _say_oz(m: re.Match) -> str:
    num, sep, fl, unit, dot = (m.group("num"), m.group("sep"), m.group("fl"),
                               m.group("unit"), m.group("dot"))
    if not dot and not fl and (num.lower() == "one"
                               or (unit == "Oz" and sep and not sep.strip())):
        return m.group(0)            # "one Oz", "back in 1939 Oz": the name
    one = num.lower() in ("1", "one") or sep == "-"
    said = (f"{num}{'-' if sep == '-' else ' '}{'fluid ' if fl else ''}"
            f"{_UNIT_WORDS['oz'][0 if one else 1]}")
    return said + (_unit_stop(m.string, m.end()) if dot else "")


def _say_unit(m: re.Match) -> str:
    num, sep = m.group("num"), m.group("sep")
    one = num == "1" or sep == "-"
    word = _UNIT_WORDS[m.group("unit").lower()][0 if one else 1]
    return f"{num}{'-' if sep == '-' else ' '}{word}" + _unit_stop(m.string, m.end())


def _say_part(m: re.Match) -> str:
    head, dot, gap, val = (m.group("head"), m.group("dot"), m.group("gap"),
                           m.group("val"))
    if not dot and val == "I":
        return m.group(0)            # "Pt I" can be the pronoun
    low = head.lower()
    word = ("part" if low.startswith("pt") else "volume") + (
        "s" if low.endswith("s") else "")
    return f"{_match_case(head, word)}{gap}{_num_val(val)}"


def _say_no(m: re.Match) -> str:
    head = m.group("head")
    word = "numbers" if head.lower().endswith("s") else "number"
    return f"{_match_case(head, word)}{m.group('gap')}{_num_val(m.group('val'))}"


def _say_hash(m: re.Match) -> str:
    lead = m.string[:m.start()]
    cap = not lead.strip() or re.search(r"[.!?(\[\"\u201c][ \t]*$", lead)
    return f"{'Number' if cap else 'number'} {m.group('val')}"


def _say_feat(m: re.Match) -> str:
    prev = _prev_word(m.string, m.start())
    if prev[:1].islower() and (prev in _FEAT_NOUN_LEADS
                               or m.group("next") in _SENTENCE_OPENERS):
        return m.group(0)            # "no small feat. Next up": the noun
    return _match_case(m.group("head"), "featuring")


def _say_ft(m: re.Match) -> str:
    prev = _prev_word(m.string, m.start())
    if prev.lower() in _FT_MEASURE_LEADS or prev.isdigit():
        return m.group(0)
    return "featuring"


def _say_vs(m: re.Match) -> str:
    said = _match_case(m.group("head") or m.group("head2"), "versus")
    return said + (_unit_stop(m.string, m.end()) if m.group("head") else "")


def _say_honorific(m: re.Match) -> str:
    return _HONORIFIC_WORDS[(m.group("head") or m.group("lower")).lower()]


def _say_prefix(m: re.Match) -> str:
    head = m.group("head")
    if head == "Ft" and _prev_word(m.string, m.start())[:1].isupper():
        return m.group(0)            # "Harbor Lights Ft. Mo": a fort or a credit
    return _PREFIX_WORDS[head]


def _say_dr(m: re.Match) -> str:
    if m.group("next") in _SENTENCE_OPENERS:
        return m.group(0)            # "Harbor Dr. Next up": a street
    return _match_case(m.group("head"), "doctor")


def _say_st(m: re.Match) -> str:
    prev = _prev_word(m.string, m.start())
    nxt_m = re.match(r"[ \t]+([A-Za-z0-9'\u2019]+)", m.string[m.end():])
    nxt = nxt_m.group(1).replace("\u2019", "'") if nxt_m else ""
    if prev and (_ORDINAL_RE.match(prev) or prev.lower() in _STREET_HEADS):
        return "Street" + _post_stop(m.string, m.end(), "St")
    if prev[:1].isupper() and (not nxt or not nxt[:1].isupper()
                               or nxt in _SENTENCE_OPENERS):
        return "Street" + _post_stop(m.string, m.end(), "St")
    if nxt[:1].isupper():
        return "Saint"
    return m.group(0)


def _say_post(m: re.Match) -> str:
    head = m.group("head")
    prev = _prev_word(m.string, m.start())
    if not prev:
        return m.group(0)
    if head in ("Jr", "Sr", "Bros") and not prev[:1].isupper():
        return m.group(0)
    if head == "Ave" and not (prev[:1].isupper() or _ORDINAL_RE.match(prev)
                              or prev.lower() == "the"):
        return m.group(0)
    return _POST_WORDS[head] + _post_stop(m.string, m.end(), head)


#: In this order: units before "ft." (a measure, not a credit), brackets
#: before "Ft." (a credit, not a fort), and "St." and the post-nominals,
#: which read the words around them, last.
_ABBREVIATIONS = (
    (_OZ_RE, _say_oz),
    (_UNIT_RE, _say_unit),
    (_PART_RE, _say_part),
    (_NO_RE, _say_no),
    (_HASH_RE, _say_hash),
    (_FEAT_PAREN_RE,
     lambda m: m.group("open") + _match_case(m.group("head"), "featuring")),
    (_FEAT_RE, _say_feat),
    (_FT_RE, _say_ft),
    (_VS_RE, _say_vs),
    (_HONORIFIC_RE, _say_honorific),
    (_PREFIX_RE, _say_prefix),
    (_DR_RE, _say_dr),
    (_ST_RE, _say_st),
    (_POST_RE, _say_post),
    (_ALT_RE, lambda m: _match_case(m.group("head"), "alternate")),
)


def normalize_abbreviations(text: str, protected: tuple[str, ...] = ()) -> str:
    """Common English and music-title abbreviations said as words, in
    context, in the speech copy only (the rules above). Never inside a
    `protected` string: an operator's announcement riding the same break
    is carried as written."""
    if not text:
        return text
    said = text
    for rx, say in _ABBREVIATIONS:
        guarded = [(g.start(), g.end()) for literal in protected or ()
                   if literal and str(literal).strip()
                   for g in re.finditer(_literal_pattern(str(literal)), said)]

        def one(m: re.Match, say=say, guarded=guarded) -> str:
            if any(m.start() < b and a < m.end() for a, b in guarded):
                return m.group(0)
            return say(m)
        said = rx.sub(one, said)
    return said


def normalize_for_tts(text: str, station_name: str | None = None,
                      station_clock: str | None = None,
                      calendar_title: str | None = None,
                      protected: tuple[str, ...] = (),
                      literal: bool = False) -> str:
    """The speech copy of a finished line. Pure, total, and never a reason
    a break fails: an unexpected error returns the original text, so the
    worst case is the pronunciation we already ship today. `station_name`
    is the configured on-air name (settings.resolved_station_name); without
    it no frequency is spelled out. `station_clock` is the station's own
    time as the context supplied it ("5:38 PM"): a bare clock that is that
    time is said with its AM/PM (normalize_bare_clocks). `calendar_title`
    is the title of the calendar entry this break carries, voiced as meant
    (normalize_calendar_title) outside any `protected` text. Without one
    -- every announcement render, every News line -- nothing about it
    changes. Abbreviations are said as words (normalize_abbreviations)
    everywhere but inside `protected` text and inside the configured
    station name, which is said exactly as before so its frequency still
    finds it. Lexicon names (normalize_names) and years, decades, money,
    temperatures and percentages (normalize_numbers) are pronunciation-only
    token rewrites and never touch the operator's own words: not inside
    `protected` text (an announcement riding a DJ break), and not at all
    when `literal` is set (ANNOUNCE EXACT / NOW renders, Announce Now).
    The clock, glyph and abbreviation passes treat operator copy exactly
    as they did before V1."""
    try:
        said = normalize_calendar_title(text, calendar_title, protected)
        if not literal:
            said = _outside_protected(said, protected, normalize_names)
        said = normalize_abbreviations(said, tuple(protected or ()) + (
            (station_name,) if station_name else ()))
        said = normalize_glyphs(said)
        said = normalize_clock_expressions(normalize_station_name(said, station_name))
        said = normalize_bare_clocks(said, station_clock)
        if not literal:
            said = _outside_protected(said, protected, normalize_numbers)
        return capitalize_spelled_starts(said)
    except Exception:      # noqa: BLE001 - speech polish is never load-bearing
        return text


# --- Speech Preparation V1 (Lab, 2026-12-05) -----------------------------------
# Two passes around the existing ones, both pronunciation-only and both off
# with DJ_SPEECH_PREP=off (the copy is then exactly what it was before):
#   * names FIRST (speech_lexicon): the artist lexicon that already existed
#     but never reached audio, plus the owner-corrections data file, before
#     the abbreviation pass so a correction can pre-empt any later rule;
#   * numbers LAST (speech_numbers): years, decades, year ranges, money,
#     temperatures, percentages and speeds, after the clocks and the
#     station frequency have taken their digits, so neither can change.
# Each pass fails open to its own input: a defect costs that one polish,
# never the clock/abbreviation copy that ships today.

def normalize_names(text: str) -> str:
    try:
        import speech_lexicon
        if not speech_lexicon.enabled():
            return text
        return speech_lexicon.apply(text)
    except Exception:      # noqa: BLE001
        return text


def normalize_numbers(text: str) -> str:
    try:
        import speech_lexicon
        import speech_numbers
        if not speech_lexicon.enabled():
            return text
        return speech_numbers.normalize_numbers(text)
    except Exception:      # noqa: BLE001
        return text


def _outside_protected(text: str, protected: tuple[str, ...] | None, fn) -> str:
    """`fn` applied to the text between the `protected` strings only, the
    protected spans carried as they are. Operator copy is literal for the
    V1 passes (Owner D3, 2026-12-06). If a protected string is no longer
    found in the line (an earlier pass, e.g. the clocks, already reshaped
    it), the whole line is left to the pre-V1 copy: the V1 polish is lost
    for that one line, never applied to the operator's words."""
    literals = [str(x) for x in protected or () if x and str(x).strip()]
    if not literals:
        return fn(text)
    spans: list[tuple[int, int]] = []
    for literal in literals:
        found = [(m.start(), m.end()) for m in re.finditer(_literal_pattern(literal), text)]
        if not found:
            return text
        spans += found
    out, pos = [], 0
    for a, b in sorted(spans):
        if b <= pos:
            continue
        a = max(a, pos)
        out.append(fn(text[pos:a]) if a > pos else "")
        out.append(text[a:b])
        pos = b
    out.append(fn(text[pos:]) if pos < len(text) else "")
    return "".join(out)
