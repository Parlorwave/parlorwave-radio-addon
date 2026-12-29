"""Speech-only readings of years, decades, year ranges, money, temperatures,
percentages and speeds: the numbers a DJ line says that a speech engine
reads inconsistently ("1967" as "one thousand nine hundred sixty-seven",
"the '80s" as "the apostrophe eighty s", "$1.2M" as "dollar one point two
m").

Portions adapted from SUB/WAVE (https://github.com/perminder-klair/subwave),
file controller/src/audio/speech-text.ts at revision 6bd74445, and its tests
controller/scripts/speech-years.test.ts and speech-text.test.ts: the year,
decade and year-range readings, the numeric-context, identifier-prefix and
quantity guards, and the currency/unit shapes. Ported to Python and changed
for ParlorWave (numbers inside a handled token are spelled out in words;
"oh five" is written without a hyphen to match speech.py's clocks; extra
guards for street addresses, 24-hour times, phone fragments and band names;
SUB/WAVE's clock rule and its blanket "&" rule are deliberately NOT ported).

    Copyright (c) 2026 Parminder Klair

    Permission is hereby granted, free of charge, to any person obtaining a
    copy of this software and associated documentation files (the
    "Software"), to deal in the Software without restriction, including
    without limitation the rights to use, copy, modify, merge, publish,
    distribute, sublicense, and/or sell copies of the Software, and to
    permit persons to whom the Software is furnished to do so, subject to
    the following conditions:

    The above copyright notice and this permission notice shall be included
    in all copies or substantial portions of the Software.

    THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS
    OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF
    MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT.
    IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY
    CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT,
    TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE
    SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.

The contract (pinned by tests/test_speech_numbers.py):
  * pure text -> text, applied only to the TTS copy (speech.normalize_for_tts);
    the stored, displayed and logged line never changes;
  * a rewrite replaces ONE token ("1967", "the '80s" keeps its "the",
    "$1.2M", "-3°C", "45%") with the spoken words for exactly that token:
    nothing is reordered across tokens, no word is added that the token
    does not say, and every number said decodes back to the token's value;
  * anything ambiguous (identifiers, catalogue and track numbers, house
    numbers, phone fragments, quantities, 24-hour time ranges, band names)
    is left exactly as written -- a mispronunciation is better than a
    changed meaning.
"""

from __future__ import annotations

import re

# --- number words ----------------------------------------------------------

ONES = ("zero", "one", "two", "three", "four", "five", "six", "seven",
        "eight", "nine", "ten", "eleven", "twelve", "thirteen", "fourteen",
        "fifteen", "sixteen", "seventeen", "eighteen", "nineteen")
TENS = ("", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy",
        "eighty", "ninety")
DECADES = ("", "tens", "twenties", "thirties", "forties", "fifties",
           "sixties", "seventies", "eighties", "nineties")
_SCALES = ((10 ** 9, "billion"), (10 ** 6, "million"), (1000, "thousand"))

#: Every word this module can say, for the tests' vocabulary check.
VOCABULARY = frozenset(
    {*ONES, *TENS[2:], *DECADES[1:], "hundred", "hundreds", "thousand",
     "thousands", "million", "billion", "trillion", "oh", "point", "to",
     "and", "minus", "plus", "dollar", "dollars", "cent", "cents", "pound", "pounds",
     "pence", "penny", "euro", "euros", "degree", "degrees", "fahrenheit",
     "celsius", "percent", "miles", "per", "hour", "kilometers", "s"})


def two_digit_words(n: int) -> str:
    if n < 20:
        return ONES[n]
    tens, ones = divmod(n, 10)
    return f"{TENS[tens]}-{ONES[ones]}" if ones else TENS[tens]


def cardinal(n: int) -> str:
    """0 <= n < 10**12 in words: 1250 -> "one thousand two hundred fifty"."""
    if n < 0 or n >= 10 ** 12:
        raise ValueError(n)
    if n < 100:
        return two_digit_words(n)
    if n < 1000:
        hundreds, rest = divmod(n, 100)
        head = f"{ONES[hundreds]} hundred"
        return f"{head} {two_digit_words(rest)}" if rest else head
    for value, name in _SCALES:
        if n >= value:
            high, rest = divmod(n, value)
            head = f"{cardinal(high)} {name}"
            return f"{head} {cardinal(rest)}" if rest else head
    raise AssertionError(n)  # pragma: no cover


def decimal_words(int_part: str, frac: str | None) -> str:
    """"4", "5" -> "four point five"; "1", "25" -> "one point two five"."""
    said = cardinal(int(int_part.replace(",", "")))
    if frac:
        said += " point " + " ".join(ONES[int(d)] for d in frac)
    return said


def year_words(year: int) -> str:
    """1967 nineteen sixty-seven, 1905 nineteen oh five, 1900 nineteen
    hundred, 2000 two thousand, 2007 two thousand seven, 2010 twenty ten."""
    last = year % 100
    if 2000 <= year < 2010:
        return f"two thousand {ONES[last]}" if last else "two thousand"
    century = two_digit_words(year // 100)
    if not last:
        return f"{century} hundred"
    return f"{century} {'oh ' + ONES[last] if last < 10 else two_digit_words(last)}"


def decade_words(year: int) -> str:
    """1960 nineteen sixties, 1900 nineteen hundreds, 2000 two thousands,
    2010 twenty tens."""
    if year == 2000:
        return "two thousands"
    century = two_digit_words(year // 100)
    return f"{century} {DECADES[(year % 100) // 10] if year % 100 else 'hundreds'}"


# --- guards ------------------------------------------------------------------

_APOS = "'’"
#: Before a token: an identifier, catalogue, track or address prefix.
_IDENTIFIER_PREFIX_RE = re.compile(
    r"(?:\b(?:catalogue|catalog|cat\.|no\.|nos\.|number|numbers|serial|model|"
    r"room|flight|route|track|tracks|disc|disk|side|volume|volumes|vol\.|"
    r"part|parts|pt\.|chapter|episode|opus|op\.|apartment|apt\.?|unit|gate|"
    r"platform|channel|code|zip|pin|extension|ext\.?|highway|interstate|"
    r"exit|bus|train|reference|ref\.?|order|ticket|seat|row|page|p\.|pp\.|"
    r"suite|box|lot|item|id|version|v\.|level|mark|mk\.?|type)|#)\s*$",
    re.IGNORECASE)
_PLURAL_COUNT_NOUNS = (
    "people|copies|records|tracks|songs|albums|singles|items|units|dollars|"
    "cents|euros|pounds|seconds|minutes|hours|hrs|days|weeks|months|years|"
    "meters|metres|kilometers|kilometres|miles|feet|watts|fans|listeners|"
    "streams|plays|sales|votes|points|times|calories|steps|words|pages|"
    "tickets|seats|members|students|cars|homes|houses|residents|customers")
_MEASUREMENT_UNITS = (
    "milliseconds?|microseconds?|nanoseconds?|grams?|milligrams?|kilograms?|"
    "litres?|liters?|ns|us|µs|μs|ms|s|mg|g|kg|mm|cm|m|km|ml|l|mph|"
    "hz|khz|mhz|ghz|w|kw|mw|bpm|rpm|db|lbs?|oz|ounces?|pounds?|ft|feet|"
    "inches|yards?|acres?|gallons?|hrs?")
_QUANTITY_SUFFIX_RE = re.compile(
    r"^(?:\s*[%\u00b0\u2030$\u00a3\u20ac\u00a5]"
    r"|\s+(?:" + _PLURAL_COUNT_NOUNS + r"|dollar|cent|euro|pound|yen|"
    r"thousand|million|billion|trillion|second|minute|hour|day|year|meter|"
    r"metre|kilometer|kilometre|mile|watt|percent|per\s+cent|degrees?|"
    + _MEASUREMENT_UNITS + r")\b)", re.IGNORECASE)
#: "1984 vinyl records" is a count; "the 1972 studio album" is a date.
_PLURAL_QUANTITY_SUFFIX_RE = re.compile(
    r"^\s+(?:[^\W\d_]+\s+)?(?:" + _PLURAL_COUNT_NOUNS + r")\b", re.IGNORECASE)
#: A house number: "1985 Harbor Street", "2010 N. Elm Ave".
_STREET_SUFFIX_RE = re.compile(
    r"^\s+(?:[NSEW]\.?\s+)?(?:[A-Z0-9][\w'’.-]*\s+){1,3}"
    r"(?:Street|St\.?|Avenue|Ave\.?|Road|Rd\.?|Drive|Dr\.?|Lane|Ln\.?|"
    r"Boulevard|Blvd\.?|Way|Court|Ct\.?|Place|Pl\.?|Highway|Hwy\.?|"
    r"Parkway|Pkwy\.?|Terrace|Circle|Trail|Square|Sq\.?)(?!\w)")
#: "mid-1960s", "pre-'80s": a hyphen that is a word prefix, not a range.
_WORD_PREFIX_HYPHEN_RE = re.compile(
    r"\b(?:mid|early|late|pre|post|non|anti)-$", re.IGNORECASE)
_DECADE_CONTEXT_RE = re.compile(
    r"\b(?:the|early|mid|late|during|mid-|early-|late-|pre-|post-)\s*$",
    re.IGNORECASE)
_SHORT_DURATION_RE = re.compile(
    r"^\s+(?:timeout|timer|delay|wait|interval|duration|countdown|limit)\b",
    re.IGNORECASE)
_DECADE_MUSIC_RE = re.compile(
    r"^(?:\s+(?:music|groove|grooves|sound|sounds|era|style|classics|hits|"
    r"rock|pop|soul|jazz|funk|disco|punk|metal|country|r&b|hip-hop|songs?|"
    r"bands?|radio|vibe|vibes|kids?|nostalgia)\b|-(?:inspired|style|era)\b)",
    re.IGNORECASE)

#: Names written with numbers that must be said as written (no rule here
#: changes any of them except "The 1975"; the rest are pinned by the tests
#: so a future rule cannot start rewriting them).
PROTECTED_NAMES = ("The 1975", "1910 Fruitgum Company", "Blink-182",
                   "Sum 41", "Maroon 5", "U2", "UB40", "3 Doors Down",
                   "Matchbox Twenty", "Front 242", "Level 42", "East 17",
                   "10,000 Maniacs", "S Club 7", "5 Seconds of Summer",
                   "Eve 6", "Haircut 100", "808 State", "Galaxie 500",
                   "Matchbox 20", "Ke$ha")


def _numeric_context(before: str, after: str) -> bool:
    """The token is part of a longer number, a date, a clock, a phone
    number, a range this module does not read, or an identifier."""
    if re.search(r"(?:[$£€¥]\s*|[\d.,:/–—-])$", before):
        if not _WORD_PREFIX_HYPHEN_RE.search(before):
            return True
    return bool(
        re.search(r"\d{2,}\s+$", before)
        or re.match(r"^\s+\d", after)
        or _IDENTIFIER_PREFIX_RE.search(before)
        or re.search(r"\d\s+to\s*$", before, re.IGNORECASE)
        or re.match(r"^[.,:]\d", after)
        or re.match(r"^\s*(?:[-/–—]|to\b)\s*\d", after, re.IGNORECASE))


def _hhmm(n: int) -> bool:
    return n // 100 <= 23 and n % 100 <= 59


# --- the passes ----------------------------------------------------------------

_YEAR_RE = re.compile(
    r"(?<!\w)((?:18|19|20)\d{2})(?:([" + _APOS + r"]?s)|"
    r"\s*(?:[-–—]|to)\s*(\d{4}|\d{2}))?(?!\w)")
_SHORT_DECADE_RE = re.compile(
    r"(?<!\w)([" + _APOS + r"]?)([1-9]0)[" + _APOS + r"]?s(?!\w)")


def _say_year_token(m: re.Match) -> str | None:
    text = m.string
    before, after = text[:m.start()], text[m.end():]
    first, suffix, end = m.group(1), m.group(2), m.group(3)
    if _numeric_context(before, after):
        return None
    if not suffix and (_QUANTITY_SUFFIX_RE.match(after)
                       or _PLURAL_QUANTITY_SUFFIX_RE.match(after)
                       or _STREET_SUFFIX_RE.match(after)):
        return None
    year = int(first)
    if suffix:
        if suffix[0] in _APOS:
            # "the 1960's" is the decade; "1960's best-selling single" the
            # year's possessive (the apostrophe kept as written).
            if year % 10 == 0 and _DECADE_CONTEXT_RE.search(before):
                return decade_words(year)
            return f"{year_words(year)}{suffix[0]}s"
        return decade_words(year) if year % 10 == 0 else None
    if end:
        century = year // 100 * 100
        short = int(end)
        resolved = (century + short + (100 if short < year % 100 else 0)
                    if len(end) == 2 else short)
        if resolved <= year or not 1800 <= resolved <= 2099:
            return None
        if len(end) == 4 and _hhmm(year) and _hhmm(resolved) and (
                2000 <= year <= 2009 or 2000 <= resolved <= 2009):
            # "1830-2000" is a 24-hour time range as often as years
            return None
        if len(end) == 2 and resolved < century + 100 and short >= 10:
            end_words = two_digit_words(short)
        else:
            end_words = year_words(resolved)
        return f"{year_words(year)} to {end_words}"
    return year_words(year)


def _say_short_decade(m: re.Match) -> str | None:
    text = m.string
    before, after = text[:m.start()], text[m.end():]
    quote, digits = m.group(1), m.group(2)
    if _numeric_context(before, after):
        return None
    if not quote:
        # a bare "60s" can be sixty seconds: a date phrase or music context
        if _SHORT_DURATION_RE.match(after):
            return None
        if not (_DECADE_CONTEXT_RE.search(before) or _DECADE_MUSIC_RE.match(after)):
            return None
    return DECADES[int(digits) // 10]


_AMOUNT = r"(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?"
_CURRENCY_RE = re.compile(
    r"(?<![\w$£€])([$£€])" + _AMOUNT
    + r"(?:(k|K|m|M|bn|BN|b|B)\b|\s+(thousand|million|billion|trillion)\b)?"
    + r"(?:\s+(dollars?|bucks|pounds?|euros?)\b)?")
#: Nouns a bare price is said in front of as an adjective ("$5 tickets").
_PRICE_NOUN_RE = re.compile(
    r"^\s+(?:tickets?|seats?|bills?|notes?|drinks?|beers?|admission|entry|"
    r"cover|charge|fee|fees|donation|gift\s+cards?|vouchers?|coupons?|"
    r"t-shirts?|shirts?|records?|albums?|singles?|copies|tracks?)\b",
    re.IGNORECASE)
_CURRENCY_UNITS = {"$": ("dollar", "dollars", "cent", "cents"),
                   "£": ("pound", "pounds", "penny", "pence"),
                   "€": ("euro", "euros", "cent", "cents")}
_MAGNITUDE = {"k": "thousand", "m": "million", "b": "billion", "bn": "billion"}


def _say_currency(m: re.Match) -> str | None:
    text = m.string
    after = text[m.end():]
    symbol, whole, frac, compact, magnitude, unit_word = m.groups()
    # "$5-10", "$5/month", "$1,2": a range or a shape this does not read
    if re.match(r"^(?:\s*[-–—/]\s*\d|[.,]\d|\w)", after):
        return None
    if unit_word and not unit_word.lower().startswith(
            {"$": "dollar", "£": "pound", "€": "euro"}[symbol]) \
            and unit_word.lower() != "bucks":
        return None                       # "$5 euros": contradictory, leave it
    one, many, sub_one, sub_many = _CURRENCY_UNITS[symbol]
    scale = _MAGNITUDE.get((compact or "").lower()) or magnitude
    if scale:
        said = f"{decimal_words(whole, frac)} {scale}"
        return f"{said} {unit_word or many}"
    if unit_word:
        if frac:
            return None
        return f"{cardinal(int(whole.replace(',', '')))} {unit_word}"
    major = int(whole.replace(",", ""))
    if frac is None:
        if _PRICE_NOUN_RE.match(after):
            # "$5 tickets" is said "five-dollar tickets", never "five
            # dollars tickets"; only before these listed nouns
            return f"{cardinal(major)}-{one}"
        return f"{cardinal(major)} {one if major == 1 else many}"
    if len(frac) != 2:
        return None                       # "$5.5", "$1.999": ambiguous
    minor = int(frac)
    if major == 0:
        return f"{cardinal(minor)} {sub_one if minor == 1 else sub_many}" if minor else None
    said = f"{cardinal(major)} {one if major == 1 else many}"
    if minor:
        said += f" and {cardinal(minor)} {sub_one if minor == 1 else sub_many}"
    return said


_MINUS = r"(?:(?<![\w.,\d])([-−+]))?"
_TEMP_RANGE_RE = re.compile(
    r"(?<![\w.,\d-])(\d{1,3})\s*[-–]\s*(\d{1,3})\s*(?:°\s*([FC])|([℉℃]))(?![A-Za-z])")
_TEMP_RE = re.compile(
    _MINUS + r"(?<![\w.,])(\d{1,3})(?:\.(\d))?\s*(?:°\s*([FCfc])?|([℉℃]))(?![A-Za-z])")
_PERCENT_RE = re.compile(
    _MINUS + r"(?<![\w.,])(\d{1,3}(?:,\d{3})*|\d+)(?:\.(\d+))?\s*%")
_SPEED_RE = re.compile(
    r"(?<![\w.,])(\d{1,3})\s*(mph|km/h|kph)\b", re.IGNORECASE)
_SCALE_NAME = {"F": "Fahrenheit", "C": "Celsius", "℉": "Fahrenheit",
               "℃": "Celsius"}


def _say_temp_range(m: re.Match) -> str | None:
    lo, hi = int(m.group(1)), int(m.group(2))
    if hi <= lo:
        return None
    scale = _SCALE_NAME[m.group(3) or m.group(4)]
    return f"{cardinal(lo)} to {cardinal(hi)} degrees {scale}"


def _say_temp(m: re.Match) -> str | None:
    sign, whole, frac, letter, glyph = m.groups()
    before = m.string[:m.start()]
    if not sign and re.search(r"\d\s*[-–]\s*$", before):
        return None
    value = decimal_words(whole, frac)
    if sign:
        value = ("plus " if sign == "+" else "minus ") + value
    unit = "degree" if whole == "1" and not frac and not sign else "degrees"
    if glyph:
        return f"{value} {unit} {_SCALE_NAME[glyph]}"
    if letter:
        return f"{value} {unit} {_SCALE_NAME[letter.upper()]}"
    return f"{value} {unit}"


def _say_percent(m: re.Match) -> str | None:
    sign, whole, frac = m.groups()
    before = m.string[:m.start()]
    if not sign and re.search(r"\d\s*[-–]\s*$", before):
        return None                       # "5-10%": leave the range as written
    value = decimal_words(whole, frac)
    lead = {"+": "plus ", "-": "minus ", "−": "minus "}.get(sign or "", "")
    return f"{lead}{value} percent"


def _say_speed(m: re.Match) -> str | None:
    unit = m.group(2).lower()
    said = "miles per hour" if unit == "mph" else "kilometers per hour"
    return f"{cardinal(int(m.group(1)))} {said}"


#: (pattern, speaker) in order. Money, temperature, percent and speed come
#: first: their symbols mark a quantity, so the year pass never sees "$1967".
_PASSES = (
    ("money", _CURRENCY_RE, _say_currency),
    ("temperature_range", _TEMP_RANGE_RE, _say_temp_range),
    ("temperature", _TEMP_RE, _say_temp),
    ("percent", _PERCENT_RE, _say_percent),
    ("speed", _SPEED_RE, _say_speed),
    ("year", _YEAR_RE, _say_year_token),
    ("decade", _SHORT_DECADE_RE, _say_short_decade),
)


def _protected_spans(text: str, protected: tuple[str, ...]) -> list[tuple[int, int]]:
    spans = []
    for name in (*PROTECTED_NAMES, *protected):
        if not name:
            continue
        pat = r"(?<!\w)" + re.escape(name) + r"(?!\w)"
        spans += [(g.start(), g.end()) for g in re.finditer(pat, text)]
    return spans


def normalize_with_record(text: str, protected: tuple[str, ...] = ()
                          ) -> tuple[str, list[tuple[str, str, str]]]:
    """The speech copy and the (written token, spoken words, kind) list, in
    pass order. A token inside a protected name is never touched."""
    if not text:
        return text, []
    record: list[tuple[str, str, str]] = []
    said = text
    for kind, rx, speak in _PASSES:
        spans = _protected_spans(said, protected)
        out, pos = [], 0
        for m in rx.finditer(said):
            if any(m.start() < b and a < m.end() for a, b in spans):
                continue
            spoken = speak(m)
            if spoken is None:
                continue
            out.append(said[pos:m.start()])
            out.append(spoken)
            record.append((m.group(0), spoken, kind))
            pos = m.end()
        out.append(said[pos:])
        said = "".join(out)
    return said, record


def normalize_numbers(text: str, protected: tuple[str, ...] = ()) -> str:
    return normalize_with_record(text, protected)[0]
