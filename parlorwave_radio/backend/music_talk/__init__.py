"""music_talk: a talkative, source-grounded radio DJ with no language model.

Base-DJ component. Python >= 3.10,
stdlib only; no network, GPU or model at break time.

    cache = KnowledgeCache(path); cache.sync(items_from_ma_library(...))   # at catalog sync
    ledger = TalkLedger(path, rest_hours=4)
    result = talk_break(ctx, cache, ledger, TalkSettings(level="high"), now)
    if result.ok: air(result.brk.text)  ...  on READY: ledger.commit(result.brk, now)
    else: air the existing floor (result.reason says why)

Modules: text (helpers), grounding (screen/shape/verify), knowledge
(extraction + derived cache), host (frames, selection, composition,
check_break), pacing (ledger, shapes), speech (TTS text, lexicon, chunks)."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable

from . import grounding, host, knowledge, pacing, speech  # noqa: F401
from .host import PROFILES, Break, check_break, compose
from .knowledge import KnowledgeCache, SourceItem, items_from_ma_library  # noqa: F401
from .pacing import TalkLedger, choose_shape

__all__ = ["TalkSettings", "TalkResult", "talk_break", "KnowledgeCache", "TalkLedger", "SourceItem",
           "items_from_ma_library", "PROFILES", "Break", "check_break"]
__version__ = "0.2.0"

logger = logging.getLogger("musicbrain")


@dataclass
class TalkSettings:
    #: low | normal | high | extended (ParlorWave: quiet / normal / chatty,
    #: and chatty + break_length long = extended)
    level: str = "normal"
    rest_hours: float = pacing.REST_HOURS
    #: the station's word ceiling (dj_persona.word_budget max_words); the
    #: plan never exceeds it unless `allow_over_budget` (extended opt-in)
    max_words: int | None = None
    allow_over_budget: bool = False
    #: require_evidence (album facts only with evidence beyond the tag) |
    #: trust_tags (a clean, curated library)
    album_policy: str = "require_evidence"
    cache_max_age_days: float = 30.0
    forced_shape: str | None = None


@dataclass
class TalkResult:
    ok: bool
    reason: str
    brk: Break | None = None
    problems: list[str] = field(default_factory=list)
    shape_why: str = ""
    tts: dict[str, Any] | None = None
    decisions: dict[str, Any] = field(default_factory=dict)


def _side_args(track: dict[str, Any], settings: TalkSettings) -> dict[str, Any]:
    return {"artist_item": track.get("artist_item"), "album_item": track.get("album_item"),
            "track_item": track.get("track_item"), "pack_album": track.get("pack_album"),
            "provider_domain": track.get("provider_domain"), "album_type": track.get("album_type"),
            "policy": settings.album_policy}


def talk_break(ctx: dict[str, Any], cache: KnowledgeCache | None, ledger: TalkLedger | None,
               settings: TalkSettings, now: float, lexicon: dict[str, str] | None = None,
               fact_gate: Callable[[dict[str, Any]], str | None] | None = None) -> TalkResult:
    """Compose one break, or say why not. Never raises: any error is a
    refusal, and the caller airs the floor exactly as it would have.

    ctx = {break_id, ending: {artist, title, album?, album_type?, *_item?,
    pack_album?, provider_domain?}, next: {...}, clock?: {spoken},
    weather?: {temperature, condition} | {spoken}}. `fact_gate(fact) -> reason
    | None` is an extra screen a host station applies to every cached fact
    (ParlorWave: music_nugget.screen)."""
    try:
        if settings.level not in PROFILES:
            return TalkResult(False, "unknown_level")
        for side in ("ending", "next"):
            if not (ctx.get(side) or {}).get("artist") or not (ctx.get(side) or {}).get("title"):
                return TalkResult(False, f"{side}_identity_missing")
        if cache is None:
            return TalkResult(False, "no_cache")
        usable, why = cache.is_usable(now, settings.cache_max_age_days)
        if not usable:
            return TalkResult(False, f"cache_{why}")
        sides = {s: cache.side(ctx[s]["artist"], ctx[s]["title"], ctx[s].get("album"), **_side_args(ctx[s], settings))
                 for s in ("ending", "next")}
        gated: dict[str, int] = {}
        if fact_gate is not None:
            for s in sides.values():
                keep = []
                for f in s["facts"]:
                    why = fact_gate(f)
                    if why:
                        gated[why] = gated.get(why, 0) + 1
                    else:
                        keep.append(f)
                s["facts"] = keep
        if ledger is not None and abs(ledger.rest_hours - settings.rest_hours) > 1e-9:
            ledger.rest_hours = settings.rest_hours
        pools, _log = host.fresh_pool(ctx, sides, settings.level, ledger, now)
        available = len(pools["ending"]) + len(pools["next"])
        if settings.level == "normal" and not (pools["ending"] and pools["next"]):
            available = min(available, 1)        # normal gives one per side at most
        shape, shape_why = choose_shape(settings.level, str(ctx.get("break_id") or ""), available, ledger,
                                        settings.forced_shape)
        ceiling = None if settings.allow_over_budget else settings.max_words
        brk = compose(ctx, sides, settings.level, shape, ledger, now, settings.album_policy, ceiling)
        problems = check_break(brk, ctx, sides, settings.album_policy, ceiling)
        prepared = speech.tts_text(brk.text, lexicon)
        problems += speech.check_tts(brk.text, prepared, lexicon)
        decisions = {**brk.decisions, "shape_drawn": shape, "shape_why": shape_why, "available": available,
                     "gated": gated,
                     "sides": {s: {k: v for k, v in sides[s].items() if k != "facts"} for s in sides}}
        if problems:
            return TalkResult(False, "check_failed", brk, problems, shape_why, prepared, decisions)
        return TalkResult(True, "ok" if brk.facts else "ok_no_facts", brk, [], shape_why, prepared, decisions)
    except Exception as exc:  # noqa: BLE001 -- the floor airs instead
        logger.warning("music_talk: break refused (%s)", type(exc).__name__, exc_info=True)
        return TalkResult(False, f"error:{type(exc).__name__}")
