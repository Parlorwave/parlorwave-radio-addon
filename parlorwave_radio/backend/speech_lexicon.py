"""Name pronunciations for the TTS copy: the artist lexicon that already
existed (music_talk.speech.DEFAULT_LEXICON -- written and Whisper-checked in
November, but never imported by a production path, so it never reached
audio) plus a small owner-corrections data file.

How a name is said, never which name: every entry replaces a WHOLE word or
phrase ("Mötley Crüe" -> "Motley Crew"), case-sensitively (an entry for the
band "Live" can never touch the word "live"), never inside another word
("Beyoncé's" yes, "XBeyoncé" no), and only in the speech copy -- the stored,
displayed and logged line keeps the name as written. An entry also matches
its ALL-CAPS form ("MÖTLEY CRÜE").

Owner corrections ("How to say...") are a data file, not a setting, read in
this order with later entries winning:
  1. music_talk.speech.DEFAULT_LEXICON with the station voice's changes
     (STATION_DROP / STATION_ADD, code);
  2. assets/speech_corrections.json, shipped with the add-on (empty today);
  3. <base_dir>/speech_corrections.json, an optional file on the station's
     own data volume, so a household fix needs no release.
File format (the one music_talk.speech.load_lexicon already reads):
    {"entries": {"Sade": "Shar-day"}}
A file that is missing, unreadable or malformed is ignored (logged once);
pronunciation polish is never a reason a break fails.
"""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path

logger = logging.getLogger("musicbrain")

CORRECTIONS_FILE = "speech_corrections.json"
ASSET_CORRECTIONS = Path(__file__).resolve().parent / "assets" / CORRECTIONS_FILE
#: A respelling is a few words; a runaway file must not become a script.
MAX_ENTRIES = 500
MAX_CHARS = 80

#: The station voice's changes to the Piper-tuned music_talk lexicon (Lab,
#: 2026-12-06, a Chatterbox voice configuration, whisper.cpp base.en;
#: audio-experience-v1/20261206T0105-cbcap §4, Owner D3):
#:   * "Beyoncé" is dropped: Chatterbox and the HA voices say the written
#:     name right, and "Bee-yon-say" made Chatterbox pause at the hyphen.
#:     music_talk keeps its entry for its own Piper-tuned tools.
#:   * "Barenaked Ladies" -> "Bare Naked Ladies": heard right 1 of 50 as
#:     written, 10 of 10 respelled (no hyphen, so no pause).
STATION_DROP: frozenset[str] = frozenset({"Beyoncé"})
STATION_ADD: dict[str, str] = {"Barenaked Ladies": "Bare Naked Ladies"}

_cache: dict[str, object] = {"key": None, "lexicon": {}, "patterns": (None, {})}
_warned: set[str] = set()


def _base_corrections() -> Path | None:
    try:
        import paths
        return Path(paths.BASE_DIR) / CORRECTIONS_FILE
    except Exception:  # noqa: BLE001 - no base dir, no household file
        return None


def _read_entries(path: Path | None) -> dict[str, str]:
    if path is None:
        return {}
    try:
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        raw = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(raw, dict):
            raise ValueError("no 'entries' object")
    except Exception as exc:  # noqa: BLE001
        if str(path) not in _warned:
            _warned.add(str(path))
            logger.warning("speech corrections %s ignored: %s", path.name, exc)
        return {}
    out: dict[str, str] = {}
    for k, v in list(raw.items())[:MAX_ENTRIES]:
        if (isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()
                and len(k) <= MAX_CHARS and len(v) <= MAX_CHARS):
            out[k.strip()] = v.strip()
    return out


def _mtime(path: Path | None) -> float | None:
    try:
        return path.stat().st_mtime if path is not None and path.is_file() else None
    except OSError:
        return None


def lexicon() -> dict[str, str]:
    """name -> respelling, the code lexicon overlaid by the two files."""
    base = _base_corrections()
    key = (str(base), _mtime(base), _mtime(ASSET_CORRECTIONS))
    if _cache["key"] != key:
        from music_talk.speech import DEFAULT_LEXICON
        lex = {k: v for k, v in DEFAULT_LEXICON.items() if k not in STATION_DROP}
        lex.update(STATION_ADD)
        lex.update(_read_entries(ASSET_CORRECTIONS))
        lex.update(_read_entries(base))
        _cache.update(key=key, lexicon=lex, patterns=_patterns(lex))
    return dict(_cache["lexicon"])  # type: ignore[arg-type]


def _patterns(lex: dict[str, str]) -> tuple[re.Pattern | None, dict[str, str]]:
    """ONE alternation, longest name first, so "Blue Öyster Cult" wins over
    a shorter entry inside it and no respelling is ever respelled again.
    The boundary is the one music_talk.speech.respell uses: no word
    character or hyphen on either side."""
    said: dict[str, str] = {}
    for name in sorted(lex, key=len, reverse=True):
        said.setdefault(name, lex[name])
        said.setdefault(name.upper(), lex[name])
    if not said:
        return None, said
    forms = sorted(said, key=len, reverse=True)
    pat = re.compile(r"(?<![\w-])(?:" + "|".join(re.escape(f) for f in forms)
                     + r")(?![\w-])")
    return pat, said


def apply_with_record(text: str) -> tuple[str, list[tuple[str, str]]]:
    """The text with every lexicon name respelled, and the (name as
    written, respelling) list in order."""
    if not text:
        return text, []
    lexicon()
    pat, said = _cache["patterns"]  # type: ignore[misc]
    if pat is None:
        return text, []
    applied: list[tuple[str, str]] = []

    def one(m: re.Match) -> str:
        applied.append((m.group(0), said[m.group(0)]))
        return said[m.group(0)]
    return pat.sub(one, text), applied


def apply(text: str) -> str:
    return apply_with_record(text)[0]


def enabled() -> bool:
    return os.environ.get("DJ_SPEECH_PREP", "on").strip().lower() not in (
        "0", "off", "false", "no")
