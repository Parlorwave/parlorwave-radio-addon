"""What a writing model must never make the DJ voice say, repaired in code.

Two shapes reached the room on a real station (Lab DJ floor audit F8, and
a break the Owner reported):

  * a SCREENPLAY STAGE DIRECTION -- "(The host pauses while the Gullwing
    record fades.)", "*chuckles*", "[record scratch]", a "DJ:" speaker label.
    The spoken-text cleaner keeps parentheses and turns brackets and
    asterisks into spaces, so the voice READ the direction aloud. The P2
    planner refuses such a draft outright (smart_dj.p2_unsafe_markup); the
    production planner and the free-text writer had no such check.
  * a HALF HANDOFF -- "Northern Static are up next." for a next track the
    station resolved with its title.

Both are repaired deterministically, from the station's own names only:

  * a stage direction is REMOVED. Where it stood as a sentence of its own
    and the host never named the song that just ended, the station's
    BACK-ANNOUNCE takes its place ("That was Gullwing with Low Tide.")
    -- the stage direction was standing exactly where a host says it, and
    the commentary after it ("The tide is turning, then.") only makes sense
    once the title has been said;
  * a DELIBERATE closing handoff ("up next", "next", "coming up",
    "here's") that names the next ARTIST but not the title the station
    resolved gets the title too ("Northern Static are up next with
    Paper Lanterns.") -- the Owner's direction of 2026-11-08: a handoff names
    artist and song. In a break the station framed with its own
    back-announce, any close that ends on the next artist is completed. A
    sentence that merely ends on the act's name, and a break that makes no
    handoff, are left alone: no introduction is imposed.

The ending song counts as back-announced only when its TITLE was said: the
artist alone is often related-act commentary (Lab acceptance of fa7aad8,
R1). The back-announce never stands after the next act's introduction (R2).
A supplied name carrying an asterisk ("*NSYNC") is never read as an emote
(N4).

Nothing here invents a word: every added word is a supplied name. Text in
brackets that belongs to a supplied song or artist name ("(We Only) Drive
at Night") is never touched, and a parenthesis that reads as speech (no
stage vocabulary) is left exactly as before. Never raises: a repair failure
returns the text unchanged.
"""
from __future__ import annotations

import logging
import re
from typing import Any

logger = logging.getLogger("musicbrain")

#: The vocabulary of a direction, an emote or a sound cue. A parenthesis
#: carrying none of it is speech and stays.
_STAGE_WORDS = re.compile(
    r"\b(?:paus(?:e|es|ed|ing)|beat|beats|silence|silent|laugh(?:s|ed|ing)?|"
    r"chuckl\w*|sigh(?:s|ed|ing)?|giggl\w*|grin(?:s|ning)?|smil(?:e|es|ing)|"
    r"wink(?:s|ing)?|throat|cough\w*|whisper\w*|music|sound|sounds|"
    r"fade(?:s|d)?|fading|ends|ending|ended|scratch\w*|needle|vinyl|"
    r"applause|static|crackl\w*|dramatic\w*|sip(?:s|ping)?|lean(?:s|ing)?|"
    r"mic|sfx|cue|drum\s?roll|segue|outro|plays|playing|hums?|humming|"
    r"clap\w*|snap\w*|nod(?:s|ding)?|shrug\w*|gasp\w*|exhal\w*|inhal\w*|"
    r"tone|voice|softly|quietly|beat\s+drops)\b", re.IGNORECASE)
#: the longest asterisk span read as an emote (Lab 2026-11-08 fa7aad8 N4)
_EMOTE_MAX_WORDS = 4
_PAREN_RE = re.compile(r"\([^()]{1,160}\)|\[[^\[\]]{1,160}\]")
#: an emote sits TIGHT inside its asterisks ("*chuckles*"): a span whose
#: asterisk has a space on its inner side runs from a name's asterisk
#: ("*NSYNC playing live. *chuckles*") and is not one
_ASTERISK_RE = re.compile(r"\*[^\s*](?:[^*\n]{0,78}[^\s*])?\*")
_LABEL_RE = re.compile(r"(?m)^\s*(?:dj|host|announcer|narrator)\s*:\s*",
                       re.IGNORECASE)
#: before a sentence-level span: the start, or a sentence end
_SENTENCE_BEFORE = re.compile(r"(?:^|[.!?…][\"'”’]?)\s*$")
_SENTENCE_AFTER = re.compile(r"^\s*(?:$|[A-Z\"'“‘])")
#: a closing handoff that ends on the next artist ("..., Northern Static.",
#: "Northern Static are up next.", "Next up is Northern Static!")
#: a closing sentence that hands over to the next record on purpose
#: (Owner 2026-11-08: a deliberate handoff names artist AND song when both
#: are grounded; no handoff is imposed on a break that makes none)
_DELIBERATE_RE = re.compile(r"\b(?:next|coming\s+up|here(?:'|’)s|here\s+(?:is|are))\b",
                            re.IGNORECASE)
_NEXT_TAIL = (r"(?:\s+(?:is|are)\s+(?:up\s+)?next|\s+up\s+next|\s+next"
              r"|\s+(?:is|are)\s+coming\s+up(?:\s+next)?)?")


def _name_brackets(context: dict[str, Any]) -> set[str]:
    out: set[str] = set()
    for key in ("pre_name", "post_name", "station_name"):
        for m in _PAREN_RE.finditer(str(context.get(key) or "")):
            out.add(m.group(0).lower())
    return out


def _mask_star_names(text: str, context: dict[str, Any]) -> str:
    """`text` with every supplied name that carries an asterisk ("*NSYNC")
    blanked to the same length, so its asterisk never opens or closes an
    emote; spans keep their offsets."""
    import break_packet
    parts: set[str] = set()
    for key in ("pre_name", "post_name", "station_name"):
        name = str(context.get(key) or "").strip()
        if "*" not in name:
            continue
        parts.add(name)
        parts.update(p for p in break_packet.split_name(name) if p)
    out = text
    for part in sorted((p.strip() for p in parts if "*" in p), key=len,
                       reverse=True):
        out = re.sub(re.escape(part), lambda m: "x" * len(m.group(0)), out,
                     flags=re.IGNORECASE)
    return out


def stage_directions(text: str, context: dict[str, Any] | None
                     ) -> list[tuple[int, int]]:
    """The spans of `text` a voice must not read: a bracketed direction or
    sound cue, an asterisk emote and a speaker label. A square bracket is
    never speech (the cleaner already blanks it, reading its words); a
    parenthesis is a direction only with stage vocabulary in it."""
    raw = str(text or "")
    names = _name_brackets(context or {})
    spans: list[tuple[int, int]] = []
    for m in _PAREN_RE.finditer(raw):
        seg = m.group(0)
        if seg.lower() in names:
            continue
        if seg.startswith("[") or _STAGE_WORDS.search(seg):
            spans.append(m.span())
    for m in _ASTERISK_RE.finditer(_mask_star_names(raw, context or {})):
        # an emote is a few words ("*clears throat*"); a longer span runs
        # between two names that carry an asterisk ("*NSYNC ... *NSYNC")
        if len(m.group(0).split()) <= _EMOTE_MAX_WORDS and \
                _STAGE_WORDS.search(m.group(0)) and not any(
                a <= m.start() < b for a, b in spans):
            spans.append(m.span())
    for m in _LABEL_RE.finditer(raw):
        spans.append(m.span())
    return sorted(spans)


def back_announce(context: dict[str, Any] | None) -> str | None:
    """The station's back-announce of the song that just ended, from the
    supplied name only: "That was Gullwing with Low Tide."."""
    import break_packet
    import required_hosting
    name = str((context or {}).get("pre_name") or "").strip()
    if not name or not required_hosting.verifiable(name):
        return None
    artist, title = break_packet.split_name(name)
    if artist and title:
        return f"That was {artist} with {title}."
    if artist or title:
        return f"That was {artist or title}."
    return None


def _title_said(text: str, name: str | None) -> bool:
    """Has the host already back-announced the ending song? Its TITLE
    must be said: the artist alone is often the related-act commentary
    ("Ines Marlo sang on both Gullwing records.", Lab
    F8), after which "The tide is turning, then." needs "Low Tide"
    said (Lab 2026-11-08 fa7aad8 R1). A name without a title keeps
    may_name's reading."""
    import break_packet
    import required_hosting
    _artist, title = break_packet.split_name(str(name or ""))
    if title and required_hosting.verifiable(f" - {title}"):
        return required_hosting.names_music(text, f" - {title}")
    return required_hosting.may_name(text, name)


def repair(text: str, context: dict[str, Any] | None
           ) -> tuple[str, dict[str, Any]]:
    """(text without stage directions, record). The first direction that
    stood as a sentence of its own becomes the back-announce when the host
    never named the ending song; every other one is removed."""
    raw = str(text or "")
    try:
        spans = stage_directions(raw, context)
        if not spans:
            return raw, {}
        import required_hosting
        removed = [raw[a:b].strip()[:80] for a, b in spans]
        rest = raw
        for a, b in reversed(spans):
            rest = rest[:a] + " " + rest[b:]
        named = _title_said(rest, (context or {}).get("pre_name"))
        announce = None if named else back_announce(context)
        out, used = raw, None
        for i, (a, b) in reversed(list(enumerate(spans))):
            sentence = (_SENTENCE_BEFORE.search(out[:a]) is not None
                        and _SENTENCE_AFTER.match(out[b:]) is not None
                        # never after the next act's intro: "Northern Static
                        # are up next. That was Gullwing ..." (fa7aad8 R2)
                        and not required_hosting.may_name(
                            raw[:a], (context or {}).get("post_name")))
            fill = " "
            if announce and sentence and (used is None or i < used):
                used = i
            out = out[:a] + "\x00%d\x00" % i + out[b:]
        for i in range(len(spans)):
            out = out.replace("\x00%d\x00" % i,
                              (" " + announce + " ") if i == used else fill)
        out = re.sub(r"\s+([,.!?;:])", r"\1", re.sub(r"\s+", " ", out)).strip()
        out = re.sub(r"^[,.;:]\s*", "", out)
        return out, {"stage_directions": removed,
                     "back_announce": announce if used is not None else None}
    except Exception:  # noqa: BLE001 - a repair never costs a break
        logger.warning("stage-direction repair failed (text unchanged)",
                       exc_info=True)
        return raw, {}


def complete_next_title(text: str, context: dict[str, Any] | None,
                        max_words: int | None = None,
                        deliberate_only: bool = False
                        ) -> tuple[str, dict[str, Any]]:
    """(text, record): a closing handoff that names the next artist but not
    the title the station resolved, with the title added. `deliberate_only`:
    only when the closing sentence itself hands over ("up next", "here's"),
    never a sentence that merely ends on the act's name."""
    raw = str(text or "")
    try:
        import break_packet
        import required_hosting
        name = str((context or {}).get("post_name") or "").strip()
        artist, title = break_packet.split_name(name)
        # the closing sentence, with the artist masked so a name that
        # carries sentence punctuation ("Panic! at the Disco") is one word
        plain = raw.strip()
        if artist:
            plain = re.sub(re.escape(artist), lambda m: "x" * len(m.group(0)),
                           plain, flags=re.IGNORECASE)
        last = re.split(r"(?<=[.!?])\s+", plain)[-1] if plain else ""
        if deliberate_only and not _DELIBERATE_RE.search(last):
            return raw, {}
        if not (artist and title) or not required_hosting.verifiable(
                f" - {title}"):
            return raw, {}
        if required_hosting.names_music(raw, f" - {title}"):
            return raw, {}                 # the title is already said
        m = re.search(r"(" + re.escape(artist) + r")(" + _NEXT_TAIL + r")"
                      r"(\s*[.!])\s*$", raw, re.IGNORECASE)
        if not m:
            return raw, {}
        out = raw[:m.end(2)] + f" with {title}" + raw[m.end(2):]
        if max_words and len(out.split()) > int(max_words):
            return raw, {}
        return out, {"next_title_added": title}
    except Exception:  # noqa: BLE001
        logger.warning("next-title completion failed (text unchanged)",
                       exc_info=True)
        return raw, {}
