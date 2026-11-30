"""Repetition and pacing: a session-oriented ledger, not a content budget.

Owner defaults for this prototype (all configurable):
  * an exact fact rests REST_HOURS (4 h) after it airs, then may air again;
  * a fact said in other words (another description repeating it) rests
    with it;
  * different facts about the same act may air back to back;
  * no frame is reused within the last AVOID_FRAMES frames;
  * long and short breaks mix by profile weights, with two rhythm rules:
    no monologue after every song (a short or brief break at least every
    RHYTHM_WINDOW breaks at high/extended), and no feature straight after
    a feature at `high`.
Nothing is rationed across days or weeks.

The ledger is one small JSON file written atomically on `commit` (call it
when the break reaches READY, i.e. when a listener can hear it). Missing
or unreadable history means "nothing rests": the worst case is a fact
repeating inside four hours, never a lost break."""

from __future__ import annotations

import json
import os
import tempfile
import zlib
from typing import Any

from .host import PLANS, RECENT_HOURS, SHAPE_FACTS
from .text import overlap

LEDGER_FORMAT = "parlorwave.music_talk.ledger.v1"
REST_HOURS = 4.0
AVOID_FRAMES = 14
RHYTHM_WINDOW = 4
SIMILAR = 0.6
MAX_FACTS_KEPT = 4000
CLOCK_SKEW_S = 86400.0


class TalkLedger:
    def __init__(self, path: str | None = None, rest_hours: float = REST_HOURS):
        self.path = path
        self.rest_hours = float(rest_hours)
        self.data: dict[str, Any] = {"format": LEDGER_FORMAT, "facts": {}, "frames": [], "breaks": []}
        self.load_status = "memory"
        if path:
            self.load_status = self._load()

    def _load(self) -> str:
        try:
            with open(self.path, encoding="utf-8") as fh:
                d = json.load(fh)
            if not isinstance(d, dict) or d.get("format") != LEDGER_FORMAT:
                return "unrecognised"
            self.data = {"format": LEDGER_FORMAT,
                         "facts": {k: v for k, v in (d.get("facts") or {}).items() if isinstance(v, dict)},
                         "frames": [str(x) for x in d.get("frames") or []][-AVOID_FRAMES * 2:],
                         "breaks": [b for b in d.get("breaks") or [] if isinstance(b, dict)][-24:]}
            return "ok"
        except FileNotFoundError:
            return "missing"
        except Exception:  # noqa: BLE001 -- unreadable history rests nothing
            return "corrupt"

    def save(self) -> None:
        if not self.path:
            return
        d = os.path.dirname(os.path.abspath(self.path))
        fd, tmp = tempfile.mkstemp(prefix=".talk-ledger-", dir=d)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self.data, fh, ensure_ascii=False)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # -- queries ------------------------------------------------------------

    def _within(self, at: float, now: float) -> bool:
        """Inside the rest window. A stamp slightly AHEAD of now (a clock
        stepped back, or the station and container clocks disagreeing)
        still rests; one more than a day ahead is treated as garbage."""
        return -CLOCK_SKEW_S < now - at < self.rest_hours * 3600

    def resting(self, rest_key: str, now: float) -> bool:
        row = self.data["facts"].get(rest_key)
        return bool(row) and self._within(float(row.get("at", -1e18)), now)

    def similar_recent(self, text: str, now: float, names: tuple[str, ...] = ()) -> bool:
        """The same fact in other words aired inside the rest window."""
        for row in self.data["facts"].values():
            if self._within(float(row.get("at", -1e18)), now) and row.get("text") and \
                    overlap(text, row["text"], names) >= SIMILAR:
                return True
        return False

    def recent_frames(self) -> list[str]:
        return list(self.data["frames"][-AVOID_FRAMES:])

    def aired_at(self, rest_key: str) -> float | None:
        """When this fact last aired, if the ledger still holds it."""
        row = self.data["facts"].get(rest_key)
        return float(row["at"]) if row and row.get("at") is not None else None

    def airings(self, rest_key: str) -> list[float]:
        """Every airing of this fact the ledger still holds (RECENT_HOURS)."""
        row = self.data["facts"].get(rest_key)
        if not row:
            return []
        ats = row.get("ats")
        if not isinstance(ats, list):
            ats = [row.get("at")]
        return [float(a) for a in ats if isinstance(a, (int, float)) and not isinstance(a, bool)]

    def recent_categories(self, n: int) -> list[str]:
        """The kinds of the last `n` facts aired, oldest first."""
        rows = sorted((r for r in self.data["facts"].values() if r.get("category")),
                      key=lambda r: float(r.get("at", 0)))
        return [str(r["category"]) for r in rows[-n:]] if n > 0 else []

    def recent_act_kinds(self) -> list[tuple[str, str, float]]:
        """(act, kind, when) for every fact the ledger still holds."""
        return [(str(r.get("artist") or ""), str(r["category"]), float(r.get("at", 0)))
                for r in self.data["facts"].values() if r.get("category")]

    def recent_shapes(self, n: int = RHYTHM_WINDOW) -> list[str]:
        return [b.get("shape") for b in self.data["breaks"][-n:]]

    # -- writes -------------------------------------------------------------

    def commit(self, brk, now: float, save: bool = True) -> None:
        """Record a break that reached READY."""
        for f in brk.facts:
            ats = [a for a in self.airings(f.rest_key) if 0 <= now - a < RECENT_HOURS * 3600][-8:]
            self.data["facts"][f.rest_key] = {"at": now, "ats": ats + [now], "text": f.text[:300],
                                              "artist": f.source.get("artist"), "category": f.category}
        self.data["frames"] = (self.data["frames"] + brk.frames())[-AVOID_FRAMES * 2:]
        self.data["breaks"] = (self.data["breaks"] + [{
            "at": now, "shape": brk.shape, "facts": len(brk.facts), "words": brk.n_words,
            "opening": " ".join(brk.text.split()[:2])}])[-24:]
        self.prune(now)
        if save:
            self.save()

    def prune(self, now: float) -> None:
        # twice the rest, and at least the variety memory (host.RECENT_HOURS)
        keep = max(max(self.rest_hours, 1.0) * 2, RECENT_HOURS) * 3600
        facts = {k: v for k, v in self.data["facts"].items()
                 if -CLOCK_SKEW_S < now - float(v.get("at", 0)) < keep}
        if len(facts) > MAX_FACTS_KEPT:
            facts = dict(sorted(facts.items(), key=lambda kv: kv[1]["at"])[-MAX_FACTS_KEPT:])
        self.data["facts"] = facts


def choose_shape(profile: str, key: str, available: int, ledger: TalkLedger | None,
                 forced: str | None = None) -> tuple[str, str]:
    """(shape, why). A deterministic draw by the break key from the
    profile's mix, then the rhythm rules, then what the material allows."""
    plan = PLANS[profile]
    if forced:
        shape, why = forced, "forced"
    else:
        u = (zlib.crc32(f"{key}|shape".encode()) & 0xFFFFFFFF) / 2 ** 32
        acc, shape = 0.0, "short"
        for s, wgt in plan["shapes"].items():
            acc += wgt
            if u < acc:
                shape = s
                break
        why = "draw"
        recent = ledger.recent_shapes() if ledger is not None else []
        if profile == "high" and shape == "feature" and recent[-1:] == ["feature"]:
            shape, why = "standard", "no_feature_after_feature"
        if profile == "extended" and shape == "feature" and recent[-2:] == ["feature", "feature"]:
            shape, why = "standard", "no_third_feature"
        if profile in ("high", "extended") and len(recent) >= RHYTHM_WINDOW and \
                all(s in ("standard", "feature") for s in recent) and shape in ("standard", "feature"):
            shape, why = "brief", "rhythm_breather"
    while SHAPE_FACTS[shape] > available or (shape == "feature" and available < 3):
        shape = {"feature": "standard", "standard": "brief", "brief": "short"}[shape]
        why += "+material"
    return shape, why
