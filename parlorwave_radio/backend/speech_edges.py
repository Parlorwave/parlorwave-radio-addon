"""Predictable edges for a rendered speech clip: the engine's own leading
and trailing silence (which differs by engine and by take, by hundreds of
milliseconds) replaced by a fixed lead-in and tail, plus a short linear
fade on the outermost samples against edge clicks.

    lead-in  LEAD_S   0.15 s before the first sound
    tail     TAIL_S   0.25 s after the last sound
    fade-in  FADE_IN_S  15 ms, fade-out FADE_OUT_S 35 ms -- both lie INSIDE
             the lead-in / tail, i.e. on audio already below the speech
             threshold, so a fade can never touch a spoken syllable.

"First sound" is the first 10 ms frame whose RMS reaches the clip's own
speech level (95th-percentile RMS of the frames above ABS_FLOOR_DBFS)
minus REL_THRESHOLD_DB, never
below ABS_FLOOR_DBFS. 45 dB under the speech level is far below a soft
fricative onset ("s", "f", "h" sit 20-35 dB under the vowels), so the
detector fires early rather than late; and the lead-in then keeps the
original 150 ms BEFORE that frame, so a soft onset that starts under the
threshold is carried too. Samples from the lead-in onward are the engine's
own, bit for bit (tests/test_speech_edges.py).

Runs after TTS and before the MP3 encode, so a WAV engine (Chatterbox)
is still encoded once; levelling (program_loudness) and the deliberate
pads (dj_engine trailing_silence_s, the 5 s item floor) come after it,
unchanged. Decoding uses only `ffmpeg -f s16le`, which every ffmpeg the
add-on has shipped (5.1) supports; the analysis is pure Python (the image
has no numpy). Fails open: any error returns the input bytes untouched.
Off with DJ_SPEECH_EDGES=off.

The edge-ramp idea follows SUB/WAVE's controller/src/audio/wav-edges.ts
(revision e70e8a31, https://github.com/perminder-klair/subwave, MIT,
Copyright (c) 2026 Parminder Klair); the code here is ParlorWave's own.
"""

from __future__ import annotations

import io
import math
import operator
import os
import subprocess
import time
import wave
from array import array

SAMPLE_RATE = 24000                  # the break MP3 contract's rate (dj_engine.MP3_ARGS)
FRAME_S = 0.010
LEAD_S = 0.15
TAIL_S = 0.25
FADE_IN_S = 0.015
FADE_OUT_S = 0.035
REL_THRESHOLD_DB = 45.0
ABS_FLOOR_DBFS = -70.0
#: An edge is never trimmed by more than this, whatever the detector says.
MAX_HEAD_TRIM_S = 2.5
MAX_TAIL_TRIM_S = 4.0
#: Shorter than this is not a spoken clip worth shaping.
MIN_CLIP_S = 0.3

assert FADE_IN_S < LEAD_S and FADE_OUT_S < TAIL_S


def enabled() -> bool:
    return os.environ.get("DJ_SPEECH_EDGES", "on").strip().lower() not in (
        "0", "off", "false", "no")


def decode(audio: bytes, timeout: float = 60) -> array:
    """Any ffmpeg-readable audio -> mono s16 samples at SAMPLE_RATE."""
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
         "-f", "s16le", "-ac", "1", "-ar", str(SAMPLE_RATE), "pipe:1"],
        input=audio, capture_output=True, timeout=timeout)
    if proc.returncode != 0 or not proc.stdout:
        raise RuntimeError(f"ffmpeg decode failed: {proc.stderr[:200]!r}")
    samples = array("h")
    samples.frombytes(proc.stdout[:len(proc.stdout) // 2 * 2])
    if samples.itemsize != 2:     # pragma: no cover - CPython guarantees it
        raise RuntimeError("unexpected sample width")
    return samples


def to_wav(samples: array) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(samples.tobytes())
    return buf.getvalue()


def frame_db(samples: array, frame: int) -> list[float]:
    """RMS of each `frame`-sample block in dBFS (-120 for digital silence)."""
    out = []
    full = 32768.0 * 32768.0
    for i in range(0, len(samples) - frame + 1, frame):
        block = samples[i:i + frame]
        energy = sum(map(operator.mul, block, block)) / frame
        out.append(10 * math.log10(energy / full) if energy > 0 else -120.0)
    return out


def speech_bounds(samples: array) -> dict | None:
    """First and last frame of sound (sample indices), the speech level and
    the threshold used; None when the clip has no sound at all."""
    frame = int(SAMPLE_RATE * FRAME_S)
    levels = frame_db(samples, frame)
    if not levels:
        return None
    # the speech level: the 95th percentile of the frames that carry any
    # sound at all, so a short line inside long engine silence still has one
    ranked = sorted(db for db in levels if db >= ABS_FLOOR_DBFS)
    if not ranked:
        return None
    ref = ranked[min(len(ranked) - 1, int(0.95 * len(ranked)))]
    threshold = max(ref - REL_THRESHOLD_DB, ABS_FLOOR_DBFS)
    loud = [i for i, db in enumerate(levels) if db >= threshold]
    if not loud or ref <= ABS_FLOOR_DBFS:
        return None
    return {"onset": loud[0] * frame, "offset": (loud[-1] + 1) * frame,
            "speech_dbfs": round(ref, 1), "threshold_dbfs": round(threshold, 1)}


def _ramp(samples: array, n: int, rising: bool) -> None:
    total = len(samples)
    n = min(n, total // 2)
    for i in range(n):
        gain = i / n
        at = i if rising else total - 1 - i
        samples[at] = int(round(samples[at] * gain))


def shape_samples(samples: array) -> tuple[array, dict]:
    """The shaped samples and what was done. Raises nothing for a clip it
    should leave alone: it returns the input and a reason."""
    n = len(samples)
    if n < SAMPLE_RATE * MIN_CLIP_S:
        return samples, {"applied": False, "reason": "too_short"}
    bounds = speech_bounds(samples)
    if bounds is None:
        return samples, {"applied": False, "reason": "no_sound"}
    lead, tail = int(LEAD_S * SAMPLE_RATE), int(TAIL_S * SAMPLE_RATE)
    onset, offset = bounds["onset"], bounds["offset"]
    cut_head = min(max(0, onset - lead), int(MAX_HEAD_TRIM_S * SAMPLE_RATE))
    pad_head = max(0, lead - onset)
    keep_end = min(n, offset + tail)
    cut_tail = min(n - keep_end, int(MAX_TAIL_TRIM_S * SAMPLE_RATE))
    keep_end = n - cut_tail
    pad_tail = max(0, (offset + tail) - n)
    out = array("h", bytes(2 * pad_head))
    out.extend(samples[cut_head:keep_end])
    out.extend(array("h", bytes(2 * pad_tail)))
    _ramp(out, int(FADE_IN_S * SAMPLE_RATE), rising=True)
    _ramp(out, int(FADE_OUT_S * SAMPLE_RATE), rising=False)
    return out, {
        "applied": True,
        "engine_lead_s": round(onset / SAMPLE_RATE, 3),
        "engine_tail_s": round((n - offset) / SAMPLE_RATE, 3),
        "head_trim_s": round(cut_head / SAMPLE_RATE, 3),
        "head_pad_s": round(pad_head / SAMPLE_RATE, 3),
        "tail_trim_s": round(cut_tail / SAMPLE_RATE, 3),
        "tail_pad_s": round(pad_tail / SAMPLE_RATE, 3),
        "in_s": round(n / SAMPLE_RATE, 3),
        "out_s": round(len(out) / SAMPLE_RATE, 3),
        "speech_dbfs": bounds["speech_dbfs"],
        "threshold_dbfs": bounds["threshold_dbfs"],
    }


def shape(audio: bytes, decode_fn=None) -> tuple[bytes, dict]:
    """(WAV bytes with the fixed edges, stats) -- or (the input bytes,
    stats with applied False) when it is off, the clip has no sound, or
    anything at all goes wrong. The caller encodes the WAV once, through
    the contract it already uses (dj_engine._wav_to_mp3)."""
    if not enabled():
        return audio, {"applied": False, "reason": "disabled"}
    started = time.monotonic()
    try:
        samples = (decode_fn or decode)(audio)
        shaped, stats = shape_samples(samples)
        stats["ms"] = round((time.monotonic() - started) * 1000)
        if not stats.get("applied"):
            return audio, stats
        return to_wav(shaped), stats
    except Exception as exc:  # noqa: BLE001 - edge polish is never load-bearing
        return audio, {"applied": False, "reason": "error",
                       "error": str(exc)[:120],
                       "ms": round((time.monotonic() - started) * 1000)}
