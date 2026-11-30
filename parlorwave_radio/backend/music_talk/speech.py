"""Speech preparation: display copy -> what a CPU speech engine is given.

Everything here changes HOW words are voiced, never WHICH words are said:
  * spelling normalisation Piper needs ("#1", "U.S.", smart quotes, "/");
  * a pronunciation lexicon of respellings for names (applied only to the
    TTS text, never to the display copy, the fact store or the checks),
    whose every entry must be a whole-word replacement of a name;
  * chunking at sentence boundaries for engines with a per-call limit
    (Chatterbox's 40 s cap; a Pi-class Piper under HA's 45 s timeout).
`check_tts` proves the TTS text is the display text plus recorded
respellings and normalisations only."""

from __future__ import annotations

import json
import re
from typing import Any

#: name -> respelling, applied to the TTS text only. Kept: the entries the
#: 2026-11-04 whisper check (tools/tts_pronounce*.py, Piper lessac-medium)
#: showed helping; eight phonetic respellings that were the same or worse
#: were dropped. A respelling is per-engine: validate it by ear on the
#: engine it ships for.
DEFAULT_LEXICON: dict[str, str] = {
    "Ænima": "Ah-nima",
    "Beyoncé": "Bee-yon-say",
    "Mötley Crüe": "Motley Crew",
    "Motörhead": "Motorhead",
    "Blue Öyster Cult": "Blue Oyster Cult",
}

WORDS_PER_SECOND = 2.6          # conservative; Piper lessac medium measures 2.8-2.9
CHUNK_MAX_CHARS = 280           # a common TTS server chunk size; fine for Piper


def load_lexicon(path: str | None) -> dict[str, str]:
    lex = dict(DEFAULT_LEXICON)
    if path:
        with open(path, encoding="utf-8") as fh:
            extra = json.load(fh)
        for k, v in (extra.get("entries") or {}).items():
            if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip():
                lex[k] = v
    return lex


def normalise(text: str) -> tuple[str, list[tuple[str, str]]]:
    """Spelling only; returns the text and the (from, to) list applied."""
    ops: list[tuple[str, str]] = []

    def sub(pat: str, rep, s: str) -> str:
        def f(m: re.Match) -> str:
            new = rep(m) if callable(rep) else m.expand(rep)
            if new != m.group(0):
                ops.append((m.group(0), new))
            return new
        return re.sub(pat, f, s)

    s = text.replace("’", "'").replace("“", '"').replace("”", '"').replace("‘", "'")
    s = sub(r"\s/\s", ", ", s)
    s = sub(r"#(\d+)", r"number \1", s)
    s = sub(r"\bU\.S\.(?=\s+[a-z0-9A-Z])", "US", s)
    s = sub(r"\bU\.K\.(?=\s)", "UK", s)
    s = sub(r"(^|[.!?:]\s+)([a-z])", lambda m: m.group(1) + m.group(2).upper(), s)
    return s, ops


def respell(text: str, lexicon: dict[str, str]) -> tuple[str, list[tuple[str, str]]]:
    applied: list[tuple[str, str]] = []
    for name in sorted(lexicon, key=len, reverse=True):
        pat = rf"(?<![\w-]){re.escape(name)}(?![\w-])"
        if re.search(pat, text):
            text = re.sub(pat, lexicon[name], text)
            applied.append((name, lexicon[name]))
    return text, applied


def tts_text(display: str, lexicon: dict[str, str] | None = None) -> dict[str, Any]:
    lex = DEFAULT_LEXICON if lexicon is None else lexicon
    s, norm = normalise(display)
    s, resp = respell(s, lex)
    return {"text": s, "normalised": norm, "respelled": resp}


def check_tts(display: str, prepared: dict[str, Any], lexicon: dict[str, str] | None = None) -> list[str]:
    """Undo the recorded respellings: what remains must be the normalised
    display text exactly."""
    lex = DEFAULT_LEXICON if lexicon is None else lexicon
    problems = []
    back = prepared["text"]
    for name, spoken in prepared["respelled"]:
        if lex.get(name) != spoken:
            problems.append(f"respelling_not_in_lexicon:{name}")
        back = back.replace(spoken, name)
    if back != normalise(display)[0]:
        problems.append("tts_text_differs_from_display")
    return problems


def chunks(text: str, max_chars: int = CHUNK_MAX_CHARS) -> list[str]:
    """Sentence-boundary chunks <= max_chars; a sentence longer than that
    splits at its last comma/semicolon before the limit (never mid-word)."""
    sents = [s for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s]
    out: list[str] = []
    cur = ""
    for s in sents:
        while len(s) > max_chars:
            cut = max(s.rfind(", ", 0, max_chars), s.rfind("; ", 0, max_chars))
            if cut <= 0:
                cut = s.rfind(" ", 0, max_chars)
            head, s = s[:cut + 1].strip(), s[cut + 1:].strip()
            if cur:
                out.append(cur)
                cur = ""
            out.append(head)
        if cur and len(cur) + 1 + len(s) > max_chars:
            out.append(cur)
            cur = s
        else:
            cur = f"{cur} {s}".strip()
    if cur:
        out.append(cur)
    return out


def estimate_seconds(text: str, wps: float = WORDS_PER_SECOND) -> float:
    return round(len(text.split()) / wps, 1)


def render_plan(text: str, *, rtf: float, timeout_s: float = 45.0, max_chunk_s: float | None = None,
                wps: float = WORDS_PER_SECOND) -> dict[str, Any]:
    """Whether a render fits an engine's per-call timeout at a measured
    real-time factor, and the chunking that makes it fit. `rtf` = synthesis
    seconds per audio second on the target device (measure it there)."""
    audio = estimate_seconds(text, wps)
    whole = audio * rtf
    plan: dict[str, Any] = {"audio_s": audio, "rtf": rtf, "whole_render_s": round(whole, 1),
                            "fits_whole": whole <= timeout_s * 0.8}
    if plan["fits_whole"] and not max_chunk_s:
        plan["chunks"] = 1
        return plan
    cmax = CHUNK_MAX_CHARS
    pieces = chunks(text, cmax)
    worst = max(estimate_seconds(p, wps) for p in pieces) if pieces else 0
    plan.update({"chunks": len(pieces), "worst_chunk_audio_s": worst,
                 "worst_chunk_render_s": round(worst * rtf, 1),
                 "fits_chunked": worst * rtf <= timeout_s * 0.8 and (not max_chunk_s or worst <= max_chunk_s)})
    return plan
