"""Diagnostics Export V1: every retained DJ diagnostic record, as one portable ZIP.

Broadcast Diagnostics (broadcast_diagnostics) answers one opportunity at a time from the newest few megabytes.
This answers "give me the evidence": every opportunity in the chosen window, with the station's RAW forensic
records beside the same derived reading the card shows, for an owner, a support engineer or a language model
working WITHOUT the server.

SOURCES (the same two, and nothing else; READ ONLY; no new ledger):
  dj_forensics.jsonl and its rotated generations (oldest first, streamed forward, never loaded whole);
  the break's dj_breaks row, while the reaper still holds it (24 h completed, 6 h other terminal states).
Not exported: databases, system logs, audio, settings, credentials.

MODES.
  private  The owner's own full evidence: drafts, aired copy, calendar titles and announcement copy included.
           Removed: the break TOKEN (the audio route's credential) -- each record's break_id becomes the public
           opportunity_id, and every token anywhere (any case, inside a word, as a key, or a prefix of a known
           one) is replaced -- and credential shapes a service error might echo (URL user:password, Bearer,
           JWT, key=secret). Paths, host names and addresses in error text are kept: they are the owner's own
           troubleshooting evidence.
  masked   The same evidence with personal information masked (the panel's default): calendar titles,
           places, descriptions and people become consistent placeholders (`[event-1]`) wherever they are
           repeated -- drafts, aired copy, rows, CSV -- with their distinctive words as `****`; announcement text
           is withheld whole; emails, phone numbers, street and network addresses, URLs and personal entity ids
           are masked; malformed lines carry no raw text. Structure stays: ids, codes, flags, reasons, timestamps,
           counts, song names. Best effort, and the bundle says so: it is never called anonymous.
  support  NOT AVAILABLE in V1. A redacted bundle must not be called safe before its redaction is
           independently verified (docs/DIAGNOSTICS_EXPORT.md); requesting it raises SupportModeUnavailable.

HONESTY RULES (as broadcast_diagnostics): absent evidence is null, never a guess; `aired_to_room` comes only from
recorded delivery evidence, never from an insert; nothing is silently dropped -- every line read is either an
opportunity record, another station record, outside the window, or listed as malformed, and the manifest
counts each; a byte or size bound that is reached is an explicit error, not a shorter file.

RESOURCE USE. Forward streaming; memory holds only the breaks whose records are still arriving (an hour); the
ZIP is written to a file, never assembled in memory. app.py runs this as a separate, low-priority process,
one at a time, so the radio's own process never parses the history.
"""

from __future__ import annotations

import bisect
import contextlib
import csv
import hashlib
import io
import json
import os
import platform
import re
import sys
import zipfile
from datetime import datetime, timedelta
from typing import Any, Iterator

import broadcast_diagnostics as BD
import dj_engine
import dj_forensics
import service_clock

EXPORT_SCHEMA = "parlorwave.diagnostics_export.v1"
WINDOWS = {"24h": timedelta(hours=24), "7d": timedelta(days=7), "all": None}
MODES = ("private", "masked", "support")
#: Most forensic bytes one export reads. Retention is 3 x 16 MiB, so the default reads everything retained;
#: if a station ever holds more, the oldest sources are reported as omitted, never quietly skipped.
SOURCE_MAX_BYTES = int(os.environ.get("DJ_EXPORT_SOURCE_MAX_BYTES", 64 * 1024 * 1024))
#: Largest bundle written. Reaching it stops the export with an error: a shorter file would be a lie.
ZIP_MAX_BYTES = int(os.environ.get("DJ_EXPORT_ZIP_MAX_BYTES", 96 * 1024 * 1024))
#: A single line longer than this is malformed (dj_forensics clips drafts at 600 chars; a record is ~1-12 KB).
LINE_MAX_BYTES = 256 * 1024
#: Malformed lines carry this much of their raw text (private mode), token-scrubbed.
MALFORMED_SAMPLE = 2000

#: any run of 8+ hex digits, any case: a 32-digit run is a token; a longer run may embed a known one; a shorter
#: run may be a known token's prefix (scrubbed with the tokens this export saw, see _Scrubber)
_HEX_RUN = re.compile(r"[0-9a-fA-F]{8,}")
#: credential shapes a provider or library error can echo into a row's error, telemetry or a record's detail.
#: A secret-looking value needs a digit and 8+ characters, so ordinary words after "secret" or "token" stay.
_SECRET_RULES = [
    (re.compile(r"\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]*"), "[jwt]"),
    (re.compile(r"(?i)\b(bearer)\s+[\w.~+/=-]{16,}"), r"\1 [redacted]"),
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@'\"]+@"), r"\1[credentials]@"),
    (re.compile(r"(?<![\w/@.-])[^\s:/@'\"\[\]]+:[^\s/@'\"]+@(?=[A-Za-z0-9.\[-])"), "[credentials]@"),
    (re.compile(r"(?i)\b(x-api-key|api[-_]?key|apikey|access[-_]?token|auth[-_]?token|password|passwd|secret"
                r"|token)(\s*[:=]\s*|\s+)(?=[\w.~+/=-]*\d)[\w.~+/=-]{8,}"), r"\1\2[redacted]"),
    # Newsroom V1.1: a credential carried as an address's QUERY VALUE (a publisher feed's
    # ?api_key=..., &token=..., &sig=...), whatever its length or alphabet: it is an address part,
    # not prose, so the digit rule above does not apply
    (re.compile(r"(?i)([?&](?:api[_-]?key|apikey|x-api-key|key|token|access[_-]?token|auth|auth[_-]?token"
                r"|authorization|sig|signature|secret|client[_-]?secret|password|passwd|pwd|session|sessionid"
                r"|subscription[_-]?key)=)[^&#\s'\"<>;)]+"), r"\1[redacted]"),
    (re.compile(r"(unknown url type: )'?[^'\s>]+'?"), r"\1[redacted]"),
    (re.compile(r"(nonnumeric port: )'[^']*@[^']*'"), r"\1'[redacted]'"),
]
#: a string with none of these holds nothing either scrub removes, and is passed through untouched
_SCRUB_HINT = re.compile(r"[0-9a-fA-F]{8}|eyJ|@|(?i:bearer|key|token|passw|secret|url type|port: '|[?&](sig|auth|pwd|session))")
_CSV_FORMULA = ("=", "+", "-", "@", "\t", "\r")

CSV_COLUMNS = [
    "opportunity_id", "first_at", "last_at", "kind", "outcome", "writer_outcome", "writer_mode", "attempts",
    "aired_to_room", "delivery_state", "delivery_reason", "coverage", "validation_stage", "reason_code",
    "reason_source", "guard_category", "offending_span", "fallback_action", "template_id",
    "service_completion", "owed", "unmet_in_draft", "unmet_in_draft_basis", "kind_chosen",
    "music_anchor_required", "obligations_stated_to_writer", "renderer_shortfall", "completion_refused",
    "satisfied_in_aired", "confirmed_delivered",
    "station_time_due", "station_time_in_draft", "station_time_in_aired", "station_time_delivered",
    "weather_due", "weather_in_draft", "weather_in_aired", "weather_delivered",
    "calendar_due", "calendar_in_draft", "calendar_in_aired", "calendar_delivered",
    "ending_track", "next_track", "record_shape", "break_row", "records_planner_decision", "records_aired",
    "records_insert", "records_completed", "records_suppressed", "evidence_missing",
    "facts_cited", "facts_consumed_knowledge", "facts_consumed_talk", "facts_state", "draft", "final_text",
]


class SupportModeUnavailable(Exception):
    """The redacted support bundle is a separate, gated milestone."""


class ExportTooLarge(Exception):
    """The bundle would exceed ZIP_MAX_BYTES; nothing partial is offered."""


# --- small helpers ----------------------------------------------------------------------------------------------

class _Scrubber:
    """Break tokens and credential shapes out of every string, keys included.

    A token is any 32-hex run (any case, even joined to a word: `dj_<token>_x`); a longer hex run has each KNOWN
    token inside it replaced; a shorter one (8+) that is a prefix of a known token is replaced too. Known tokens
    are the ones this export saw (forensic records and held rows). Other hex -- opportunity ids, digests --
    stays."""

    def __init__(self, tokens=()):
        self.set = {t.lower() for t in tokens}
        self.sorted = sorted(self.set)
        self.seen: dict[str, str] = {}      # keys and codes repeat on every record: each is scrubbed once

    def _is_prefix(self, low: str) -> bool:
        i = bisect.bisect_left(self.sorted, low)
        return i < len(self.sorted) and self.sorted[i].startswith(low)

    def _hex(self, m: re.Match) -> str:
        run = m.group(0)
        low = run.lower()
        if len(low) == 32:
            return "[token]"
        if len(low) < 32:
            return "[token]" if self._is_prefix(low) else run
        out, i = [], 0
        while i < len(low):
            if low[i:i + 32] in self.set:
                out.append("[token]")
                i += 32
            else:
                out.append(run[i])
                i += 1
        return "".join(out)

    def text(self, s: str) -> str:
        if len(s) < 8:                       # too short for a token, a known prefix or a secret value
            return s
        done = self.seen.get(s)
        if done is not None:
            return done
        out = s
        if _SCRUB_HINT.search(s):
            out = _HEX_RUN.sub(self._hex, s)
            for rx, repl in _SECRET_RULES:
                out = rx.sub(repl, out)
        if len(s) <= 96 and len(self.seen) < 50_000:     # bounded: a few MB at most
            self.seen[s] = out
        return out

    def __call__(self, obj: Any) -> Any:
        if isinstance(obj, str):
            return self.text(obj)
        if isinstance(obj, dict):
            return {(self.text(k) if isinstance(k, str) else k): self(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self(v) for v in obj]
        return obj


#: the scrub the module's functions use; build() replaces it with one that knows this export's tokens
_scrub_tokens = _Scrubber()


# --- masked mode ------------------------------------------------------------------------------------------------

#: keys whose value is personal wherever it appears, with the placeholder family it takes
_PERSONAL_KEYS = {"calendar_event": "event", "upcoming_event": "event", "attendees": "person", "attendee": "person",
                  "organizer": "person", "organiser": "person", "email": "email", "phone": "phone",
                  "address": "place", "payload": "announcement", "event_id": "event-id"}
#: keys personal only inside a calendar or event object: a song's or a fact's "title" is not
_CALENDAR_KEYS = {"title": "event", "summary": "event", "location": "place", "description": "note",
                  "name": "person", "uid": "event-id"}
_CALENDAR_PARENTS = {"calendar_event", "calendar", "upcoming_event", "event", "calendar_events", "events"}
#: Home Assistant domains whose entity ids name people, places or their calendars
_PERSONAL_ENTITY = re.compile(r"(?<![\w.])(calendar|person|device_tracker|zone|notify|todo)\.([a-z0-9_]+)")
#: recognisable personal shapes in any text. Case-sensitive where a loose rule would eat ordinary copy ("a long
#: drive"); IPv6 needs four groups so a clock ("12:02:30") is never an address
_MASK_RULES = [
    (re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s'\"<>]+"), "[url]"),
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), "[email]"),
    (re.compile(r"(?<![\w.:])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])"), "[ip]"),
    (re.compile(r"(?i)(?<![\w:])(?:[0-9a-f]{1,4}:){3,7}[0-9a-f]{1,4}(?![\w:])"), "[ip]"),
    (re.compile(r"(?<![\w+])(?:\+\d{1,3}[\s.-]?)?(?:\(\d{3}\)\s?|\d{3}[\s.-])\d{3}[\s.-]\d{4}(?!\w)"), "[phone]"),
    (re.compile(r"(?<![\w+])\+\d[\d\s().-]{8,}\d(?!\w)"), "[phone]"),
    (re.compile(r"\b\d{1,6}\s+(?:[A-Z][\w'.-]*\s+){1,4}(?:Street|St|Avenue|Ave|Road|Rd|Lane|Ln|Drive|Dr|Boulevard"
                r"|Blvd|Court|Ct|Way|Place|Pl|Terrace|Circle|Highway|Hwy|Parkway|Pkwy)\b\.?"), "[address]"),
]
#: a value that is structure, not prose: codes, ids, ISO times. Never withheld, never word-masked
_STRUCTURAL = re.compile(r"[a-z0-9_.:+\-/\[\]]*|\d{4}-\d\d-\d\d[T ][\d:.+\-Z]*")
_CODE_WORD = re.compile(r"[a-z0-9_]+")
#: words of a personal value too common to mask on their own (the whole phrase is still masked)
_COMMON = {"with", "from", "that", "this", "your", "have", "about", "after", "before", "into", "over", "time",
           "will", "they", "their", "there", "then", "when", "what", "were", "been", "here", "just", "call"}
MASK_LIMITS = ("Masking is automatic and best effort, not anonymisation: it replaces what it can recognise -- the "
               "station's calendar and announcement fields and everything that repeats them, emails, phone numbers, "
               "street and network addresses, URLs and personal entity ids -- and cannot know every name a draft "
               "might contain. Read the bundle before sharing it.")


class _Masker:
    """Masked mode: personal values replaced by consistent placeholders, wherever they are repeated.

    `learn` (pass 1, every record and held row) collects each personal value and gives it a placeholder by
    first appearance; `__call__` (pass 2) replaces those values where they are fields, masks the same phrases
    and their distinctive words inside any other text, applies the shape rules, and withholds the free text of
    a carrier of announcement copy whole (the card's own rule). Keys and structure are never touched."""

    def __init__(self):
        self.ph: dict[tuple[str, str], str] = {}        # (family, normalised value) -> placeholder
        self.n: dict[str, int] = {}
        self.entities: dict[str, str] = {}
        self.phrase_rx = self.word_rx = None
        self.phrases: dict[str, str] = {}               # normalised phrase -> placeholder
        self.withheld = 0

    @staticmethod
    def _norm(s: str) -> str:
        return " ".join(s.split()).lower()

    def _place(self, family: str, value: str) -> str:
        key = (family, self._norm(value))
        if key not in self.ph:
            self.n[family] = self.n.get(family, 0) + 1
            self.ph[key] = f"[{family}-{self.n[family]}]"
        return self.ph[key]

    def _family(self, key: Any, parent: Any) -> str | None:
        if not isinstance(key, str):
            return None
        return _PERSONAL_KEYS.get(key) or (_CALENDAR_KEYS.get(key) if parent in _CALENDAR_PARENTS else None)

    def learn(self, obj: Any, family: str | None = None, parent: Any = None) -> None:
        if isinstance(obj, str):
            if family and obj.strip():
                self._place(family, obj)
        elif isinstance(obj, dict):
            for k, v in obj.items():
                self.learn(v, self._family(k, parent) or family, k)
        elif isinstance(obj, list):
            for v in obj:
                self.learn(v, family, parent)

    def seal(self) -> None:
        """After pass 1: one regex for every learned phrase (longest first, whitespace-tolerant, whole words)
        and one for their distinctive words."""
        words: set[str] = set()
        for (family, norm), place in self.ph.items():
            if len(norm) >= 3 and re.search(r"[^\W\d_]", norm):
                self.phrases.setdefault(norm, place)
            for w in re.findall(r"[^\W\d_]{4,}", norm):
                if w not in _COMMON:
                    words.add(w)
                    if len(w) >= 5 and w.endswith("s"):
                        words.add(w[:-1])    # "the Hendersons" -> "Henderson's"
        alts = [r"\s+".join(map(re.escape, p.split())) for p in sorted(self.phrases, key=len, reverse=True)]
        self.phrase_rx = re.compile(r"(?<!\w)(?:" + "|".join(alts) + r")(?!\w)", re.I) if alts else None
        self.word_rx = (re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, sorted(words, key=len, reverse=True)))
                                   + r")(?:'s)?(?!\w)", re.I) if words else None)

    def _entity(self, m: re.Match) -> str:
        full = m.group(0)
        if full not in self.entities:
            self.entities[full] = f"{m.group(1)}.[entity-{len(self.entities) + 1}]"
        return self.entities[full]

    def text(self, s: str, withhold: bool = False) -> str:
        structural = bool(_STRUCTURAL.fullmatch(s))
        if withhold and not structural:
            self.withheld += 1
            return BD.ANNOUNCEMENT_WITHHELD
        out = s
        # whole values first (their placeholder), then shapes (an address still has its "Street"), then words.
        # A bare code ("calendar", "station_time") is the station's vocabulary, never a repeated title
        if _CODE_WORD.fullmatch(s):
            if re.search(r"[\d_]", s) and s in self.phrases:      # a learned identifier, repeated bare
                return self.phrases[s]
        elif self.phrase_rx is not None:
            out = self.phrase_rx.sub(lambda m: self.phrases.get(self._norm(m.group(0)), "****"), out)
        for rx, repl in _MASK_RULES:
            out = rx.sub(repl, out)
        if self.word_rx is not None and not structural:
            out = self.word_rx.sub("****", out)
        return _PERSONAL_ENTITY.sub(self._entity, out)

    def __call__(self, obj: Any, withhold: bool = False, family: str | None = None, parent: Any = None) -> Any:
        if isinstance(obj, str):
            if family and obj.strip():
                return self._place(family, obj)
            return self.text(obj, withhold)
        if isinstance(obj, dict):
            return {k: self(v, withhold, self._family(k, parent) or family, k) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self(v, withhold, family, parent) for v in obj]
        return obj

    def report(self) -> dict[str, Any]:
        return {"applied": True, "placeholders": dict(sorted(self.n.items())),
                "personal_entity_ids": len(self.entities), "announcement_text_withheld": self.withheld,
                "malformed_raw_text": "omitted", "limits": MASK_LIMITS}


def _parse_at(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.astimezone()


def csv_cell(value: Any) -> str:
    """One CSV cell: lists joined, None empty, and a cell a spreadsheet would read as a formula made inert."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        value = "|".join(str(v) for v in value)
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    return "'" + text if text.startswith(_CSV_FORMULA) else text


def _sources() -> list[dict[str, Any]]:
    """The stream's files, OLDEST first (dj_forensics rotates live -> .1 -> .2)."""
    base = dj_forensics.path()
    out = []
    for p in [base.with_suffix(f".jsonl.{i}") for i in range(dj_forensics.KEEP, 0, -1)] + [base]:
        try:
            st = p.stat()
        except OSError:
            continue
        out.append({"name": p.name, "path": p, "bytes": st.st_size,
                    "modified_at": datetime.fromtimestamp(st.st_mtime).astimezone().isoformat(timespec="seconds")})
    return out


# --- reading ----------------------------------------------------------------------------------------------------

def _lines(sources: list[dict[str, Any]], stats: dict[str, Any]) -> Iterator[tuple[str, int, bytes]]:
    """(source, line number, raw line), oldest source first, within SOURCE_MAX_BYTES (the NEWEST bytes win: an
    over-budget station omits its oldest sources whole, and says so)."""
    budget, keep = SOURCE_MAX_BYTES, []
    for s in reversed(sources):
        if s["bytes"] <= budget:
            keep.append(s)
            budget -= s["bytes"]
        else:
            stats["omitted_sources"].append({"name": s["name"], "bytes": s["bytes"],
                                              "why": "beyond DJ_EXPORT_SOURCE_MAX_BYTES"})
    for s in reversed(keep):
        h = hashlib.sha256()
        fh = s.get("fh")
        if fh is not None:                   # opened once by build(): both passes read the same file, whatever
            fh.seek(0)                       # a rotation renames in between
        else:
            try:
                fh = open(s["path"], "rb")
            except OSError as exc:
                stats["errors"].append(f"{s['name']}: unreadable ({type(exc).__name__})")
                continue
        with (fh if s.get("fh") is None else contextlib.nullcontext(fh)):
            n, left = 0, s["bytes"]          # the size seen when the export began: both passes read the same
            if os.fstat(fh.fileno()).st_size < left:
                stats["errors"].append(f"{s['name']}: shrank during the export (the log rotated); export again")
            for raw in fh:
                if left <= 0:
                    break
                raw = raw[:left]
                left -= len(raw)
                n += 1
                h.update(raw)
                stats["bytes_read"] += len(raw)
                if raw.strip():
                    yield s["name"], n, raw
        stats["sources"].append({"name": s["name"], "bytes": s["bytes"], "lines": n,
                                 "modified_at": s["modified_at"], "sha256_at_read": h.hexdigest()})


def _classify(sources, stats, start: datetime | None) -> Iterator[tuple[str, Any]]:
    """("break", record) | ("other", record) | ("malformed", issue) for every non-blank line read; records
    before the window start are counted and dropped here."""
    for name, n, raw in _lines(sources, stats):
        stats["lines"] += 1
        issue = {"source": name, "line": n, "bytes": len(raw)}
        if len(raw) > LINE_MAX_BYTES:
            yield "malformed", {**issue, "error": "line_too_long"}
            continue
        try:
            rec = json.loads(raw)
        except UnicodeDecodeError as exc:   # a torn multibyte character (a power cut mid-write) or stray bytes
            yield "malformed", {**issue, "error": f"invalid_utf8: {exc.reason}", "raw": raw}
            continue
        except ValueError as exc:
            yield "malformed", {**issue, "error": f"invalid_json: {getattr(exc, 'msg', str(exc))}", "raw": raw}
            continue
        if not isinstance(rec, dict):
            yield "malformed", {**issue, "error": "not_an_object", "raw": raw}
            continue
        at = _parse_at(rec.get("at"))
        if at is None:
            yield "malformed", {**issue, "error": "missing_or_invalid_at", "raw": raw}
            continue
        if start is not None and at < start:
            stats["before_window"] += 1
            continue
        if BD._TOKEN.match(str(rec.get("break_id") or "")) and rec.get("event") in BD._EVENTS:
            yield "break", rec
        else:
            yield "other", rec


# --- one opportunity --------------------------------------------------------------------------------------------

def _row_out(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    keep = ("queue_id", "session_id", "state", "created_at", "updated_at", "duration_s", "error", "telemetry")
    return {k: row.get(k) for k in keep if k in row}


def _missing(ev: dict[str, Any], kind: str) -> list[str]:
    """Which links of the chain have NO record in what was read -- a gap, not a negative."""
    out = []
    if kind == "dj_break" and not ev["decisions"] and not ev["suppressed"]:
        out.append("planner_decision")
    if not ev["aired"] and not ev["suppressed"]:
        out.append("aired (render)")
    if ev["aired"] and not ev["inserts"]:
        out.append("insert")
    if ev["aired"] and not ev["completed"] and ev["delivery"]["aired_to_room"] is not False:
        out.append("completed (proof of air)")
    if ev["row"] is None:
        out.append("dj_breaks row (retired or never held)")
    return out


#: what a draft-side "unmet" list MEANS, read from the record that wrote it (dj_engine). The card turns any such
#: list into "not in the draft"; for a planner refusal that list is every owed obligation BY CONSTRUCTION
UNMET_BASIS = {
    "planner_refusal_all_owed": "The planner refused the draft ({reason}), so the station handed the slot to the "
                                "floor owing every obligation: required_hosting.unmet lists all of them by "
                                "construction. The refused draft's words were not measured; read "
                                "planner_decision.draft to see what it said.",
    "render_check_measured": "An accepted draft was checked at render time; required_hosting.unmet lists what that "
                             "check found missing from the draft's words.",
    "draft_unmet_measured": "aired.obligations.draft_unmet: what the draft's words were measured to miss (newer "
                            "record shape).",
    "planner_refusal_not_measured": "The planner refused the draft ({reason}); aired.obligations.draft_unmet is null "
                                    "because the refused draft's words were never measured. aired.obligations.unmet "
                                    "describes the words that aired. Read planner_decision.draft and "
                                    "planner_decision.shortfall to see what the draft said and what the hosting "
                                    "test found.",
}


def _safe_contract(recs: list[dict[str, Any]]) -> dict[str, Any] | None:
    try:
        return _scrub_tokens(writer_contract(recs))
    except Exception:  # noqa: BLE001 - an odd record degrades to null, never costs the bundle
        return {"error": "writer_contract_unreadable"}


def unmet_basis(recs: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Where the draft-side unmet list came from, so nobody reads an inherited list as a measurement."""
    aired = next((r for r in reversed(recs) if r.get("event") == "aired"), None)
    if not aired:
        return None
    obl = aired.get("obligations") if isinstance(aired.get("obligations"), dict) else {}
    h = aired.get("required_hosting") if isinstance(aired.get("required_hosting"), dict) else {}
    if "draft_unmet" in obl:
        if obl["draft_unmet"] is not None:
            return {"code": "draft_unmet_measured", "explanation": UNMET_BASIS["draft_unmet_measured"]}
        if h.get("planner_reason"):
            # the same code as the older shape: readers (CSV, tallies) treat both as "not evaluated"
            return {"code": "planner_refusal_all_owed",
                    "explanation": UNMET_BASIS["planner_refusal_not_measured"].format(reason=h["planner_reason"])}
        return None
    if not h:
        return None
    if h.get("draft_rejected"):
        return {"code": "render_check_measured", "explanation": UNMET_BASIS["render_check_measured"]}
    if h.get("planner_reason") and set(h.get("unmet") or []) == set(h.get("obligations") or []):
        return {"code": "planner_refusal_all_owed",
                "explanation": UNMET_BASIS["planner_refusal_all_owed"].format(reason=h["planner_reason"])}
    return None


#: How the writer/renderer contract works at this code version: stated ONCE (system_versions.json, README) as CODE
#: RULES, never as per-break records, so a reader can tell what each break recorded from what the code always does
CONTRACT_RULES = {
    "tracks_into_writer_packet": "smart_dj.build_packet puts the ending and next tracks into packet.music whenever "
                                 "the render context holds them (planner_decision.ending / .next record that context)",
    "obligations_stated_to_writer": "smart_dj.build_packet's packet.required lists what this break owes in the "
                                    "writer's hands -- 'announcement', 'weather' (when due), 'time' (when the clock "
                                    "is due), 'calendar', 'request' -- and render_prompt states each as REQUIRED. "
                                    "No track is listed there; the music duty is stated once in the delivery rules "
                                    "(next rule). planner_decision.writer_contract.required records the list",
    "writer_told_music_duty": "smart_dj._DELIVERY_RULES: 'Name at least ONE of the two songs in every break, by title "
                              "or artist. You do NOT have to mention both, or the weather -- except what a "
                              "REQUIRED line above says is owed'",
    "planner_anchor": "smart_dj.hosting_anchor: a music-derived kind (transition, quip, observation) needs a named "
                      "song; any other kind (weather, daylight, fact, calendar) is anchored by what it realizes",
    "renderer_music_anchor": "required_hosting.draft_shortfall: when the slot owes ending_track or next_track, an "
                             "accepted draft naming NEITHER is short of 'music_anchor', whatever its kind; the "
                             "station completes it with a handoff (next rule), it is not refused for that alone",
    "renderer_completion": "required_hosting.complete_service keeps the draft and adds, in the built-in host's words, "
                           "what is in COMPLETABLE: a due clock, due weather, an owed forecast, the music anchor / "
                           "hosting payload / next-track handoff, the clock-change reminder and a request "
                           "acknowledgment. Any other shortfall (calendar, announcement, internal_meta), a draft "
                           "that states its own rival reading, or a result over the word budget hands the whole "
                           "slot to the built-in host",
    "clock_wording": "dj_context.spoken_clock: a due clock is paid by the supplied time or a supplied form, once, "
                     "unhedged; the exact supplied hour and minute without AM/PM ('two forty-three') and 'just "
                     "after' on that exact minute count as the supplied clock. A different minute, an approximation "
                     "('about', 'almost') or a second time check does not",
    "decision_obligations": "dj_forensics.decision builds planner_decision.obligations from the context alone: "
                            "`owed` is real, `measured` is false and `satisfied` / `unmet` are empty -- it judges no "
                            "words. aired.obligations (`measured` true) judges the words that aired; "
                            "aired.obligations.draft_unmet is what the draft missed when that was measured, else null",
    "weather_history": "the writer packet carries the current reading, today's high/low and their tense "
                       "(moment.weather, high_state/high_note), daylight, weather_changed and optional atmosphere "
                       "colour; no earlier-day weather is supplied",
}


def writer_contract(recs: list[dict[str, Any]]) -> dict[str, Any] | None:
    """What this break RECORDED about the writer's input and the renderer's verdict, field by field with its
    source; what the station never records (the prompt, the packet) is said to be absent, not reconstructed."""
    decs = [r for r in recs if r.get("event") == "planner_decision"]
    aired = next((r for r in reversed(recs) if r.get("event") == "aired"), None)
    if not decs and not aired:
        return None
    dec = decs[-1] if decs else {}
    if aired:
        before = [d for d in decs if str(d.get("at")) <= str(aired.get("at"))]
        dec = before[-1] if before else dec
    planner = dec.get("planner") if isinstance(dec.get("planner"), dict) else {}
    gates = planner.get("policy_gates") if isinstance(planner.get("policy_gates"), dict) else {}
    obl = dec.get("obligations") if isinstance(dec.get("obligations"), dict) else {}
    h = (aired or {}).get("required_hosting") if isinstance((aired or {}).get("required_hosting"), dict) else {}
    writer = (aired or {}).get("writer") if isinstance((aired or {}).get("writer"), dict) else {}
    stated = None
    if obl:
        stated = ([k for k, f in (("weather", "weather_due"), ("time", "clock_due")) if obl.get(f)])
    recorded = dec.get("writer_contract") if isinstance(dec.get("writer_contract"), dict) else None
    if recorded and isinstance(recorded.get("required"), list):
        # the REQUIRED lines as the station recorded them for this break (announcement, request and
        # calendar included); the two flags above are the reading for records older than that field
        stated = list(recorded["required"])
    return {
        "kind_chosen": dec.get("action") if dec.get("action") != "say_nothing" else dec.get("attempted"),
        "kinds_offered": dec.get("candidates"),
        "tracks_in_context": {"ending": dec.get("ending"), "next": dec.get("next")} if dec else None,
        "music_anchor_required": gates.get("music_anchor_required"),
        "obligations_stated_to_writer": stated,
        "obligations_stated_source": (("planner_decision.writer_contract.required" if recorded and isinstance(
            recorded.get("required"), list) else "planner_decision.obligations.weather_due/clock_due + rule "
                                                 "obligations_stated_to_writer") if stated is not None else None),
        "owed_at_decision": obl.get("owed") if obl else None,
        # planner_decision.obligations.satisfied / .unmet are NOT a measurement: the decision record is built
        # with no spoken text, so `satisfied` is every owed obligation by default (rule decision_obligations)
        "draft_obligations_measured_at_decision": False if obl else None,
        "context_offered": dec.get("context_offered"),
        "weather_offered": dec.get("weather"),
        "accepted_draft": (dec.get("text") if dec.get("action") not in (None, "say_nothing") else None),
        "renderer_shortfall": (h.get("unmet") if h.get("draft_rejected") else None),
        "renderer_completion": h.get("completion"),
        "floor_reason": writer.get("fallback_reason"),
        "prompt_recorded": False, "packet_recorded": False,
        "packet_bytes": dec.get("packet_bytes"),
        # recorded since Story Host A: what the writer was given (dj_engine._writer_contract) and the renderer's
        # hosting test as the planner asked it; absent on older records
        "writer_input_recorded": dec.get("writer_contract") if isinstance(dec.get("writer_contract"), dict) else None,
        "planner_shortfall": dec.get("shortfall") if "shortfall" in dec else None,
        "rules": "system_versions.json writer_contract_rules (code rules at this version, not per-break records)",
    }


def opportunity(token: str, recs_oldest_first: list[dict[str, Any]], row: dict[str, Any] | None,
                mode: str = "private", masker: _Masker | None = None,
                talk_heard: list[str] | None = None) -> dict[str, Any]:
    """One opportunity: the derived reading (broadcast_diagnostics, exactly as the card shows it) and every raw
    record, with the token removed. Malformed or partial records degrade to nulls, never to an exception.
    With a masker (masked mode) personal values are masked everywhere; a carrier of announcement copy has the
    free text of its records, row and contract withheld whole -- the derived reading already does that itself."""
    ref = BD._ref(token)
    newest_first = list(reversed(recs_oldest_first))
    derived, error = None, None
    try:
        derived = _scrub_tokens(BD._scrub(BD._detail(token, newest_first, row, talk_heard)))
    except Exception as exc:  # noqa: BLE001 - one odd record never costs the bundle
        error = f"derive_failed: {type(exc).__name__}"
    ev = None
    try:
        ev = BD._evidence(newest_first, row)
        kind = BD._kind(ev["aired"], ev["tel"])
    except Exception:  # noqa: BLE001
        kind = None
    raw = []
    for r in recs_oldest_first:
        r = dict(r)
        if r.get("break_id") == token:
            r["break_id"] = ref
        raw.append(_scrub_tokens(r))
    ats = [r["at"] for r in recs_oldest_first if isinstance(r.get("at"), str)]
    contract, break_row, basis = _safe_contract(recs_oldest_first), _scrub_tokens(_row_out(row)), \
        unmet_basis(recs_oldest_first)
    if masker is not None:
        # an unreadable evidence read cannot prove there was no announcement: withhold
        announced = ev["announced"] if ev else True
        raw, contract, break_row = (masker(raw, announced), masker(contract, announced),
                                    masker(break_row, announced))
        derived, basis = masker(derived), masker(basis)
    return {
        "schema": EXPORT_SCHEMA + ".event", "mode": mode, "opportunity_id": ref, "kind": kind,
        "first_at": min(ats) if ats else (row or {}).get("created_at"), "last_at": max(ats) if ats else None,
        "derived": derived, "derive_error": error,
        "unmet_in_draft_basis": basis,
        "writer_contract": contract,
        "evidence_missing": _missing(ev, kind or "dj_break") if ev else None,
        "break_row": break_row,
        "break_row_status": "present" if row else "not_retained",
        "records": raw,
    }


def csv_row(event: dict[str, Any]) -> list[str]:
    d = event.get("derived") or {}
    rej, deliv = d.get("rejection") or {}, d.get("delivery") or {}
    obl = d.get("obligations") or {}
    items = {i.get("key"): i for i in obl.get("items") or [] if isinstance(i, dict)}
    smart, aired = d.get("smart_dj") or {}, d.get("aired_copy") or {}
    counts = (d.get("evidence") or {}).get("counts") or {}
    tracks = d.get("tracks") or {}
    facts = d.get("facts") or {}
    # a planner refusal's draft-side list is every owed obligation BY CONSTRUCTION: not evaluated, so its
    # draft-side cells are empty (unknown), never "false"; unmet_in_draft_basis says why
    refused = (event.get("unmet_in_draft_basis") or {}).get("code") == "planner_refusal_all_owed"
    v = {
        "opportunity_id": event.get("opportunity_id"), "first_at": event.get("first_at"),
        "last_at": event.get("last_at"), "kind": event.get("kind"), "outcome": d.get("outcome"),
        "writer_outcome": d.get("writer_outcome"), "writer_mode": aired.get("writer_mode"),
        "attempts": smart.get("attempts"), "aired_to_room": d.get("aired_to_room"),
        "delivery_state": deliv.get("state"), "delivery_reason": deliv.get("reason"),
        "coverage": deliv.get("coverage"), "validation_stage": rej.get("validation_stage"),
        "reason_code": rej.get("reason_code"), "reason_source": rej.get("reason_source"),
        "guard_category": rej.get("guard_category"), "offending_span": rej.get("offending_span"),
        "fallback_action": rej.get("fallback_action"), "template_id": aired.get("template_id"),
        "service_completion": aired.get("service_completion"), "owed": obl.get("owed"),
        "unmet_in_draft": None if refused else obl.get("unmet_in_draft"),
        "unmet_in_draft_basis": (event.get("unmet_in_draft_basis") or {}).get("code"),
        "kind_chosen": (event.get("writer_contract") or {}).get("kind_chosen"),
        "music_anchor_required": (event.get("writer_contract") or {}).get("music_anchor_required"),
        "obligations_stated_to_writer": (event.get("writer_contract") or {}).get("obligations_stated_to_writer"),
        "renderer_shortfall": (event.get("writer_contract") or {}).get("renderer_shortfall"),
        "completion_refused": ((event.get("writer_contract") or {}).get("renderer_completion") or {}).get("refused"),
        "satisfied_in_aired": obl.get("satisfied_in_aired"),
        "confirmed_delivered": obl.get("confirmed_delivered"),
        "ending_track": tracks.get("ending"), "next_track": tracks.get("next"),
        "record_shape": obl.get("record_shape"), "break_row": event.get("break_row_status"),
        "records_planner_decision": counts.get("planner_decision"), "records_aired": counts.get("aired"),
        "records_insert": counts.get("insert"), "records_completed": counts.get("completed"),
        "records_suppressed": counts.get("opportunity_suppressed"),
        "evidence_missing": event.get("evidence_missing"),
        "facts_cited": facts.get("cited"), "facts_consumed_knowledge": (facts.get("consumed") or {}).get("knowledge"),
        "facts_consumed_talk": (facts.get("consumed") or {}).get("talk"), "facts_state": facts.get("state"),
        "draft": smart.get("raw_draft"), "final_text": aired.get("final_text"),
    }
    for key in ("station_time", "weather", "calendar"):
        it = items.get(key) or {}
        v[f"{key}_due"], v[f"{key}_in_draft"] = it.get("due"), None if refused else it.get("in_draft")
        v[f"{key}_in_aired"], v[f"{key}_delivered"] = it.get("in_aired"), it.get("delivered")
    return [csv_cell(v.get(c)) for c in CSV_COLUMNS]


# --- the bundle -------------------------------------------------------------------------------------------------

def _versions(now: datetime) -> dict[str, Any]:
    return {
        "service_version": (os.environ.get("MUSICBRAIN_VERSION") or "").strip() or None,
        "export_schema": EXPORT_SCHEMA, "diagnostics_schema": BD.SCHEMA,
        "forensics_schema_written_now": dj_forensics.SCHEMA_VERSION,
        "python": platform.python_version(), "platform": platform.machine(),
        "generated_at": now.isoformat(timespec="seconds"),
        "timezone": now.strftime("%Z") or None, "utc_offset": now.strftime("%z") or None,
        "retention": {"forensics_max_bytes_per_file": dj_forensics.MAX_BYTES,
                      "forensics_rotated_generations_kept": dj_forensics.KEEP,
                      "break_row_retain_completed_h": dj_engine.RETAIN_COMPLETED_H,
                      "break_row_retain_other_terminal_h": dj_engine.RETAIN_TERMINAL_H},
        "writer_contract_rules": CONTRACT_RULES,
        "bounds": {"source_max_bytes": SOURCE_MAX_BYTES, "zip_max_bytes": ZIP_MAX_BYTES,
                   "line_max_bytes": LINE_MAX_BYTES},
    }


def _summary_md(manifest: dict[str, Any], tallies: dict[str, Any]) -> str:
    c = manifest["counts"]
    out = [f"# ParlorWave diagnostics summary", "",
           f"Window: **{manifest['window']}** ({manifest['window_start'] or 'all retained'} to "
           f"{manifest['generated_at']}). Mode: **{manifest['mode']}**.", "",
           f"- Opportunities: **{c['opportunities']}** (records: {c['opportunity_records']}; "
           f"break rows still held: {c['break_rows_present']})",
           f"- Other station records: {c['other_records']}; malformed lines: **{c['malformed_lines']}**; "
           f"lines before the window: {c['lines_before_window']}",
           f"- Oldest record read: {manifest['oldest_record_at'] or 'none'}; newest: "
           f"{manifest['newest_record_at'] or 'none'}",
           f"- Planner refusals (draft never measured): {c['planner_refusals']}; opportunities that began "
           f"before the window and are included whole: {c['opportunities_straddling_window']}", ""]
    if manifest["mode"] == "masked":
        out[1:1] = ["", "**MASKED.** Personal information is masked (best effort, not anonymisation): see README.md "
                        "\"Privacy\" and `manifest.json` -> `masking`.", ""]
    if not manifest["complete"]:
        out[1:1] = ["", "**INCOMPLETE.** Some retained evidence was not read or could not be read: see "
                        "\"Omissions and errors\" below and `manifest.json`.", ""]
    # FOUR MEASURES, NOT ONE "FLOOR %" (Lab 2026-11-08, F1): talk mode hosts with no writer asked, by design,
    # and is its own outcome; the floor counts only breaks a writer's words did not reach
    oc, wo = tallies["outcome"], tallies["writer_outcome"]
    hosted = wo["talk"] + wo["accepted"] + wo["floor"]
    asked = wo["accepted"] + wo["floor"] + wo["refused"] + wo["silent"]

    def _pct(n: int, of: int) -> str:
        return f"{round(100 * n / of)} %" if of else "n/a"
    out += ["## Measures", "",
            f"- Talk mode hosted (no writer asked): **{wo['talk']}** of {hosted} hosted ({_pct(wo['talk'], hosted)})",
            f"- Writer acceptance (every writer asked: Smart DJ, free text, story, built-in): **{wo['accepted']}** "
            f"of {asked} asked ({_pct(wo['accepted'], asked)})",
            f"- Station floor instead of a writer's words: **{wo['floor']}** of {hosted} hosted "
            f"({_pct(wo['floor'], hosted)})",
            f"- Not aired (suppressed or not delivered): **{oc['suppressed'] + oc['delivery_failure']}**", ""]
    fs = tallies.get("facts_state")
    if fs:
        # BOTH kinds of fact: the knowledge pack's AND Music Talk's. Counting the pack's alone reads most
        # breaks that consumed a Talk fact as consuming nothing.
        out += ["## Facts", "",
                f"- Breaks that cited or carried a fact: **{sum(fs.values())}**; consumed (said in the aired "
                f"copy and delivered whole): **{fs['consumed']}** -- knowledge pack in {c.get('facts_consumed_knowledge', 0)}, "
                f"Music Talk in {c.get('facts_consumed_talk', 0)}",
                f"- Cited but not said (the fact stays eligible): {fs['cited_not_said']}; said but not delivered "
                f"whole: {fs['said_not_delivered']}; Music Talk not recorded (records older than the field): "
                f"{fs['talk_not_recorded']}", ""]
    for title, key in (("Outcome", "outcome"), ("Writer", "writer_outcome"), ("Delivery", "delivery_state"),
                       ("Aired to the room", "aired_to_room"), ("Reason code (top 15)", "reason_code"),
                       ("Guard category", "guard_category"), ("Fallback template", "template_id"),
                       ("Obligation unmet in the draft (measured)", "unmet_in_draft"),
                       ("Obligation not evaluated in the draft (the planner refused the draft; its words were "
                        "never measured, so these are owed, not missing)", "not_evaluated_refused"),
                       ("Obligation unmet in the draft, basis not recorded", "unmet_basis_unknown"),
                       ("Obligation delivered (per owed obligation)", "delivered"),
                       ("Evidence missing", "evidence_missing")):
        rows = tallies[key].most_common(15 if key == "reason_code" else None)
        out += [f"## {title}", ""] + ([f"| value | count |", "|---|---|"] +
                                      [f"| {('`' + str(k) + '`') if k is not None else 'not recorded'} | {n} |"
                                       for k, n in rows] if rows else ["(none)"]) + [""]
    if manifest["omissions"] or manifest["errors"]:
        out += ["## Omissions and errors", ""] + [f"- {o}" for o in manifest["omissions"] + manifest["errors"]]
    return "\n".join(out) + "\n"


README = """# ParlorWave Radio diagnostics bundle

This bundle is the station's own retained evidence about its DJ opportunities: every chance the station had to
speak between two songs, what the writer drafted, what the station's checks decided, what was rendered, and
whether it reached the room. It is READ from two places on the station and nothing else: the forensic decision
log (`dj_forensics.jsonl` and its rotations) and each break's row in the station database while that row is
still held. Nothing in it was reconstructed from memory or guessed.

## Files

| File | What it is |
|---|---|
| `events.jsonl` | One JSON object per opportunity. `records` holds the station's RAW records for it, oldest first, unchanged except that the break's private token is replaced by its public `opportunity_id`. `derived` is the reading the Broadcast Diagnostics card shows, computed from the same records, with the source of each conclusion. |
| `events.csv` | One row per opportunity, flattened from `derived`, for filtering and trends. Text cells that a spreadsheet would treat as a formula start with `'`. |
| `other_records.jsonl` | Station records in the same log that belong to no opportunity (e.g. announcement voice or store notes). |
| `malformed.jsonl` | Every line that could not be read as a record: source file, line number, size, the error, and (private mode) the start of the raw line. Nothing unreadable is dropped silently. |
| `summary.md` | Counts: outcomes, writer results, delivery states, reasons, guard categories, fallback templates, obligations -- obligations MEASURED missing from a draft kept apart from those NOT EVALUATED because the planner refused the draft. It starts with **INCOMPLETE** when something was not read. |
| `system_versions.json` | Service and schema versions, timezone, retention and export bounds. |
| `manifest.json` | What was read (each source file, its size, line count and SHA-256 at read time), the window, counts per file, omissions and errors, and `complete` (`true` only when every retained line was read). |
| `SHA256SUMS` | SHA-256 of every other file in the bundle. |

## Reading an opportunity

The chain is: **planner_decision** (the writer's draft and the station's verdict on it; one per attempt) ->
**aired** (the copy RENDERED for air: Smart DJ copy, or the station's own floor line, `writer_mode`) ->
**insert** (placing the break into the Music Assistant queue; one per attempt) -> **completed** (the break
played through: the only proof it was heard) -- or **opportunity_suppressed** (the station chose not to speak).

Rules the station keeps, and that any reader should keep:

* **`null` means NOT RECORDED or UNKNOWN, never "no".** A break whose row has been retired is not a break that
  did not air.
* **Rendered is not aired, and inserted is not aired.** `aired` is written at render time. Only `completed`
  (or a held row in state `completed`) proves the room heard it. `derived.aired_to_room` is `true` only on that
  proof and `false` only on a recorded negative (suppression, a revoked / missed / failed row, a terminal insert
  failure).
* **An offending span is shown only where the refusing check recorded one** (`planner_decision.leak`, `.claim`,
  `.clock`); a guard rejection records a category (`guard_category`), not a span.
* **Obligations** (`derived.obligations.items`): for station_time, weather and calendar, whether each was `due`,
  present `in_draft`, present `in_aired`, and `delivered` (confirmed, not_delivered, cut, or null), each with a
  `note` naming the record it was read from. ending_track / next_track appear in `owed` and in the floor's
  `required_facts_used` (`records[].writer`).
* **Two record shapes.** `derived.obligations.record_shape` says which: in the older one `aired.obligations.unmet`
  describes the DRAFT side when a required-hosting note exists; in the newer one it describes the aired
  words, with `draft_unmet` beside it.
* **What "unmet in the draft" means: read `unmet_in_draft_basis` first.** When the PLANNER refused the draft (any
  `planner_decision.reason`, `guard_rejected` included), the station hands the slot to the floor owing every
  obligation, and `required_hosting.unmet` lists ALL of them by construction (`planner_refusal_all_owed`): the
  refused draft's words were never measured, and `derived.obligations.items[].in_draft: false` repeats that list,
  it does not mean the draft lacked the clock or the tracks. Read `planner_decision.draft` for what it said.
  Only `render_check_measured` and `draft_unmet_measured` are measurements of a draft's words. So that the
  flat files cannot repeat the misreading, a planner refusal's draft-side cells in `events.csv`
  (`unmet_in_draft`, `*_in_draft`) are EMPTY (not evaluated), and `summary.md` counts those obligations
  under "not evaluated", never under "unmet". `derived` keeps the card's own reading unchanged.
* **The window keeps a chain whole.** An opportunity with any record inside the window is exported with ALL its
  records, the earlier ones included, and carries `window_note` saying how many precede the window start.
* **Facts heard.** `derived.facts` reads which cited facts the listener heard, BOTH kinds: the knowledge pack's
  (`kb:`, `br:`; `aired.knowledge_aired`) and Music Talk's (`mt:`; `aired.talk_said`, older records the break
  row's `talk_aired_by_planner`). `consumed` = said in the aired copy AND delivered whole; `state` is
  `consumed`, `said_not_delivered`, `cited_not_said` (the copy did not carry what it cited; the fact stays
  eligible), `talk_not_recorded` (the record predates the Talk field) or `none`. `aired.knowledge_aired` alone
  never held a Talk fact.
* **Writer context.** A `planner_decision` record carries what the writer was offered: `knowledge_offered`
  (authorized facts with why each was allowed), `knowledge_suppressed`, `context_offered`, `weather`,
  `calendar`, `obligations`, the `ending` / `next` tracks, the `clock` it was given, every `attempts[]` entry
  and the `draft`.

## The writer / renderer contract (`writer_contract`)

Each opportunity carries what it RECORDED about the writer's input and the renderer's verdict: the kind chosen,
the kinds offered, the track identities in the context, `music_anchor_required`, the obligations the writer was
told were required (derived from the recorded due flags), the planner's own obligation check, the weather
evidence offered, the accepted draft, the renderer's `renderer_shortfall` (e.g. `music_anchor`) and any
`renderer_completion`. The prompt and the packet themselves are NOT recorded by the station
(`prompt_recorded: false`); how they are built at this version is stated once, as code rules, in
`system_versions.json` -> `writer_contract_rules`. Read those rules as "what the code does", not as evidence
about one break.

## Retention: what this bundle cannot contain

* The forensic log rotates at a fixed size and keeps a fixed number of generations (`system_versions.json`):
  older history is gone from the station, and `manifest.json` gives the oldest record read.
* A break's row (its revoke reason, coverage and air-start) is held for about a day after completion and a few
  hours after other endings. Past that, what only the row knew is `null` here, and `evidence_missing` lists it.
* Records written before a field existed do not have it: absent fields are absent, not false.

## Completeness

`manifest.json` -> `complete` is `true` only when every line of every retained source was read and accounted for.
Otherwise the bundle is still the evidence that WAS read, its `omissions` and `errors` say what was not, its
`summary.md` begins with **INCOMPLETE**, and the downloaded file's name ends in `-INCOMPLETE`.

## Privacy

A **private** bundle is the owner's complete evidence. It includes:

* refused drafts, aired copy, calendar event titles and announcement copy;
* queue, player and session identifiers, and the station's Home Assistant **entity ids** (its weather and
  calendar entities, e.g. in obligation notes and `source_calendar`);
* **voice ids** (which voice read an announcement, `announcement_voice`);
* **service error details** as the station recorded them (`break_row.error`, telemetry, `records[].detail`):
  these can name file paths, host names and network addresses on the station's own network.

Removed everywhere: break tokens (the audio route's credential), and credential shapes an error might echo --
a URL's user:password, Bearer values, JWTs and key=secret values become `[credentials]`, `[redacted]` or `[jwt]`.

It never leaves the station by itself: it is produced only when an administrator asks for it, and is never
uploaded anywhere. Share it only with someone you would show those things to. A masked bundle (personal
information masked) is the panel's default; a verified support bundle is not offered yet.
"""

#: the masked bundle's README: the same guide, a banner first, and its own privacy section
README_MASKED_BANNER = """
> **MASKED BUNDLE.** Personal information has been masked automatically (see "Privacy" at the end). Masking is
> best effort, not anonymisation: read the bundle before you share it.
"""

README_MASKED_PRIVACY = """## Privacy: a MASKED bundle

This bundle holds the same evidence as the owner's private bundle, with personal information masked. `records`
are the station's raw records with these changes, and every checksum in `SHA256SUMS` and `manifest.json` is of
the masked files.

* **Calendar fields** (titles, places, descriptions, people, event ids) are replaced by placeholders such as
  `[event-1]`, `[place-1]`, `[person-1]`. The same value gets the same placeholder everywhere in the bundle, so
  you can still follow it from break to break.
* **The same words repeated elsewhere** -- in refused drafts, aired copy, rows, notes and `events.csv` -- become
  that placeholder too. Their distinctive words on their own become `****`.
* **Announcement text** is withheld whole (`[announcement withheld]`) wherever a break carried an announcement,
  and announcement payloads are placeholders.
* **Recognisable shapes in any text** are masked:
  * emails become `[email]`;
  * phone numbers become `[phone]`;
  * street addresses become `[address]`;
  * IP addresses become `[ip]`;
  * URLs become `[url]`;
  * personal Home Assistant entity ids (calendar, person, device_tracker, zone, notify, todo) become
    `calendar.[entity-1]` and so on.
* **Malformed lines** carry no raw text.
* **Kept as they are:** opportunity ids, record types, reason and guard codes, obligation flags, fallback
  templates, timestamps, counts, the station clock and weather readings, and song and artist names. These are
  what a reviewer needs to judge the DJ.
* **Removed in every mode:** break tokens (the audio route's credential), and credential shapes (URL
  user:password, Bearer values, JWTs, key=secret values).

""" + MASK_LIMITS + """ `manifest.json` -> `masking` counts what was replaced.
"""


def readme(mode: str) -> str:
    if mode != "masked":
        return README
    head, _sep, _private = README.partition("## Privacy\n")
    title, _nl, rest = head.partition("\n")
    return title + "\n" + README_MASKED_BANNER + rest + README_MASKED_PRIVACY


def build(window: str, mode: str, out_path: str, now: datetime | None = None, db_path=None) -> dict[str, Any]:
    """Write the bundle to `out_path` and return its manifest. Raises ValueError for a bad window or mode,
    SupportModeUnavailable for mode "support", ExportTooLarge if the bundle would pass ZIP_MAX_BYTES."""
    if window not in WINDOWS:
        raise ValueError(f"window must be one of {tuple(WINDOWS)}")
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    if mode == "support":
        raise SupportModeUnavailable("the redacted support bundle is not available in this version")
    now = (now or service_clock.now()).astimezone()
    start = now - WINDOWS[window] if WINDOWS[window] else None
    masker = _Masker() if mode == "masked" else None
    from collections import Counter
    stats = {"sources": [], "omitted_sources": [], "errors": [], "bytes_read": 0, "lines": 0,
             "before_window": 0, "schema_versions": Counter()}
    tallies = {k: Counter() for k in ("outcome", "writer_outcome", "delivery_state", "aired_to_room",
                                      "reason_code", "guard_category", "template_id", "unmet_in_draft",
                                      "not_evaluated_refused", "unmet_basis_unknown", "delivered",
                                      "evidence_missing", "facts_state")}
    counts = Counter()
    times: list[str] = []
    rows = BD._Rows(db_path)
    tmp, work = out_path + ".part", out_path + ".d"
    files: dict[str, str] = {}
    streams = ("events.jsonl", "events.csv", "other_records.jsonl", "malformed.jsonl")
    global _scrub_tokens
    default_scrub = _scrub_tokens
    sources: list[dict[str, Any]] = []
    try:
        held = rows.tokens()
        heard = BD.talk_heard()          # one read of Talk's memory for the whole bundle
        os.makedirs(work, exist_ok=True)
        fhs = {n: open(os.path.join(work, n), "wb") for n in streams}
        hs = {n: hashlib.sha256() for n in streams}
        written = [0]
        ev_f, csv_f, oth_f, bad_f = (fhs[n] for n in streams)
        ev_h, csv_h, oth_h, bad_h = (hs[n] for n in streams)
        def put(fh, h, text):
            data = text.encode("utf-8")
            h.update(data)
            fh.write(data)
            written[0] += len(data)
            if written[0] > ZIP_MAX_BYTES * 8:      # uncompressed bound: text compresses well under 8x
                raise ExportTooLarge(f"bundle content passed {ZIP_MAX_BYTES * 8} bytes before compression")

        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(CSV_COLUMNS)
        put(csv_f, csv_h, buf.getvalue())

        emitted: set[str] = set()

        def emit(token, recs, row, before=0):
            e = opportunity(token, recs, row, mode, masker, heard.get(token))
            if before:                  # C2: its chain began before the window; kept whole, and said so
                e["window_note"] = (f"{before} of its {len(recs)} records precede the window start "
                                    f"({start.isoformat(timespec='seconds')}); they are included so the chain "
                                    "is whole")
                counts["opportunities_straddling_window"] += 1
            if token in emitted:        # records more than an hour apart: a later part, said so
                e["group_note"] = ("a later part of an opportunity already listed: its records arrived more "
                                   "than an hour apart; join on opportunity_id")
                counts["split_groups"] += 1
            emitted.add(token)
            put(ev_f, ev_h, json.dumps(e, ensure_ascii=False, sort_keys=True, default=str) + "\n")
            buf.seek(0), buf.truncate()
            writer.writerow(csv_row(e))
            put(csv_f, csv_h, buf.getvalue())
            counts["opportunities"] += 1
            counts["opportunity_records"] += len(recs)
            counts["break_rows_present"] += row is not None
            d = e.get("derived") or {}
            obl = d.get("obligations") or {}
            tallies["outcome"][d.get("outcome")] += 1
            tallies["writer_outcome"][d.get("writer_outcome")] += 1
            tallies["delivery_state"][(d.get("delivery") or {}).get("state")] += 1
            tallies["aired_to_room"][d.get("aired_to_room")] += 1
            rej = d.get("rejection") or {}
            if rej.get("reason_code"):
                tallies["reason_code"][rej["reason_code"]] += 1
            if rej.get("guard_category"):
                tallies["guard_category"][rej["guard_category"]] += 1
            tid = (d.get("aired_copy") or {}).get("template_id")
            if tid:
                tallies["template_id"][tid] += 1
            basis = (e.get("unmet_in_draft_basis") or {}).get("code")
            if basis == "planner_refusal_all_owed":
                counts["planner_refusals"] += 1
            which = {"planner_refusal_all_owed": "not_evaluated_refused", "render_check_measured": "unmet_in_draft",
                     "draft_unmet_measured": "unmet_in_draft"}.get(basis, "unmet_basis_unknown")
            for k in obl.get("unmet_in_draft") or []:
                tallies[which][k] += 1
            for it in obl.get("items") or []:
                if it.get("due"):
                    tallies["delivered"][f"{it.get('key')}: {it.get('delivered')}"] += 1
            for m in e.get("evidence_missing") or []:
                tallies["evidence_missing"][m] += 1
            fs = (d.get("facts") or {}).get("state")
            if fs and fs != "none":
                tallies["facts_state"][fs] += 1
                cons = (d.get("facts") or {}).get("consumed") or {}
                for kind in ("knowledge", "talk"):
                    if cons.get(kind):
                        counts[f"facts_consumed_{kind}"] += 1
            if e.get("derive_error"):
                counts["derive_errors"] += 1

        # pass 1: how many records each opportunity has, so pass 2 releases it on its LAST record and never
        # splits it, holding in memory only the opportunities still open (records are written in time order)
        sources = _sources()
        for s in sources:                    # opened ONCE: a rotation between the passes cannot change the bytes
            try:
                s["fh"] = open(s["path"], "rb")
            except OSError:
                pass                         # _lines reports it as unreadable
        total: Counter = Counter()
        in_window: set[str] = set()
        seen_tokens: set[str] = set(held)
        probe = {"sources": [], "omitted_sources": [], "errors": [], "bytes_read": 0, "lines": 0,
                 "before_window": 0, "schema_versions": Counter()}
        for what, item in _classify(sources, probe, None):
            if what == "break":
                tok = item["break_id"]
                total[tok] += 1
                seen_tokens.add(tok)
                if start is None or _parse_at(item["at"]) >= start:
                    in_window.add(tok)
            elif what == "other" and BD._TOKEN.match(str(item.get("break_id") or "")):
                seen_tokens.add(item["break_id"])
            if masker is not None and what != "malformed":
                masker.learn(item)           # every personal value, before a single line is written
        if masker is not None:
            for t in held:
                masker.learn(_row_out(rows.get(t)))
            masker.seal()
        _scrub_tokens = _Scrubber(seen_tokens)
        # C2: an opportunity with ANY record in the window is released whole, its earlier records included
        remaining: Counter = Counter({t: total[t] for t in in_window})
        before: Counter = Counter()
        open_: dict[str, list[dict[str, Any]]] = {}
        for what, item in _classify(sources, stats, None):
            if what == "malformed":
                raw = item.pop("raw", None)
                if raw is not None and mode == "private":
                    # scrubbed BEFORE the cut, so no token survives in part across it
                    item["raw_start"] = _scrub_tokens(raw.decode("utf-8", "replace"))[:MALFORMED_SAMPLE]
                if masker is not None:       # no raw text at all; the error and position stay
                    item = masker(item)
                put(bad_f, bad_h, json.dumps(item, ensure_ascii=False) + "\n")
                counts["malformed_lines"] += 1
                continue
            is_before = start is not None and _parse_at(item["at"]) < start
            tok = item.get("break_id") if what == "break" else None
            if is_before and tok not in remaining:
                stats["before_window"] += 1
                continue
            stats["schema_versions"][f"{item.get('event')}@{item.get('schema_version') or 'unversioned'}"] += 1
            times.append(item["at"]) if not times else None
            if what == "other":
                rec = dict(item)
                if BD._TOKEN.match(str(rec.get("break_id") or "")):
                    rec["break_id"] = BD._ref(rec["break_id"])     # C1: joins its opportunity, never the token
                rec = _scrub_tokens(rec)
                if masker is not None:       # an announcement's own records are its copy: their prose is withheld
                    rec = masker(rec, "announcement" in str(rec.get("event") or ""))
                put(oth_f, oth_h, json.dumps(rec, ensure_ascii=False, sort_keys=True, default=str) + "\n")
                counts["other_records"] += 1
                continue
            if is_before:
                before[tok] += 1
                counts["records_before_window_kept"] += 1
            open_.setdefault(tok, []).append(item)
            counts["newest_at"] = item["at"]
            remaining[tok] -= 1
            if remaining[tok] <= 0:          # its last record: complete
                emit(tok, open_.pop(tok), rows.get(tok) if tok in held else None, before.pop(tok, 0))
                held.pop(tok, None)
        for t in list(open_):
            emit(t, open_.pop(t), rows.get(t) if t in held else None, before.pop(t, 0))
            held.pop(t, None)
        # a row the stream never mentions (written before its first record, or the record was not read)
        for t, created in sorted(held.items(), key=lambda kv: kv[1] or ""):
            c_at = _parse_at(created)
            if start is None or (c_at is not None and c_at >= start):
                emit(t, [], rows.get(t))
                counts["rows_without_records"] += 1
        for fh in fhs.values():
            fh.close()
        files = {n: hs[n].hexdigest() for n in streams}
        versions = _versions(now)
        omissions = [f"source {o['name']} ({o['bytes']} bytes) not read: {o['why']}"
                     for o in stats["omitted_sources"]]
        if not stats["sources"]:
            omissions.append("no forensic log was found on this station")
        manifest = {
            "schema": EXPORT_SCHEMA, "mode": mode, "window": window,
            "window_start": start.isoformat(timespec="seconds") if start else None,
            "generated_at": versions["generated_at"],
            "oldest_record_at": times[0] if times else None,
            "newest_record_at": counts.pop("newest_at", None),
            "counts": {"opportunities": counts["opportunities"],
                       "opportunity_records": counts["opportunity_records"],
                       "break_rows_present": counts["break_rows_present"],
                       "rows_without_records": counts["rows_without_records"],
                       "other_records": counts["other_records"], "malformed_lines": counts["malformed_lines"],
                       "lines_read": stats["lines"], "lines_before_window": stats["before_window"],
                       "derive_errors": counts["derive_errors"], "split_groups": counts["split_groups"],
                       "planner_refusals": counts["planner_refusals"],
                       "opportunities_straddling_window": counts["opportunities_straddling_window"],
                       "records_before_window_kept": counts["records_before_window_kept"],
                       "facts_consumed_knowledge": counts["facts_consumed_knowledge"],
                       "facts_consumed_talk": counts["facts_consumed_talk"]},
            "lines_by_file": {"events.jsonl": counts["opportunities"],
                              "events.csv": counts["opportunities"] + 1,
                              "other_records.jsonl": counts["other_records"],
                              "malformed.jsonl": counts["malformed_lines"]},
            "record_schemas_seen": dict(sorted(stats["schema_versions"].items())),
            "sources_read": stats["sources"], "bytes_read": stats["bytes_read"],
            "omissions": omissions, "errors": stats["errors"],
            "redactions": ["break tokens (the audio route's credential) replaced by opportunity_id or [token], "
                           "in any case, inside words, in keys, and as a prefix of a token this export saw",
                           "credential shapes in error and record text: URL user:password, Bearer values, JWTs, "
                           "key=secret values -> [credentials] / [redacted] / [jwt]"]
                          + (["personal information masked (best effort, not anonymisation): calendar and "
                              "announcement fields -> consistent placeholders, and the same words wherever "
                              "repeated; announcement text withheld; emails, phone numbers, street and network "
                              "addresses, URLs and personal entity ids masked; no raw text of malformed lines"]
                             if masker is not None else []),
            "complete": not omissions and not stats["errors"],
            "completeness": ("every line of every retained source was read and accounted for"
                             if not omissions and not stats["errors"] else
                             "INCOMPLETE: see omissions and errors"),
        }
        if masker is not None:
            manifest["masking"] = masker.report()
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for n in streams:
                zf.write(os.path.join(work, n), n)
            for name, text in (("summary.md", _summary_md(manifest, tallies)), ("README.md", readme(mode)),
                               ("system_versions.json", json.dumps(versions, indent=1, sort_keys=True) + "\n")):
                data = text.encode("utf-8")
                files[name] = hashlib.sha256(data).hexdigest()
                zf.writestr(name, data)
            manifest["files"] = dict(sorted(files.items()))
            mdata = (json.dumps(manifest, indent=1, sort_keys=True, default=str) + "\n").encode("utf-8")
            zf.writestr("manifest.json", mdata)
            sums = dict(files, **{"manifest.json": hashlib.sha256(mdata).hexdigest()})
            zf.writestr("SHA256SUMS", "".join(f"{h}  {n}\n" for n, h in sorted(sums.items())))
        if os.path.getsize(tmp) > ZIP_MAX_BYTES:
            raise ExportTooLarge(f"bundle passed {ZIP_MAX_BYTES} bytes")
        os.replace(tmp, out_path)
        return manifest
    finally:
        _scrub_tokens = default_scrub
        rows.close()
        for fh in (locals().get("fhs") or {}).values():
            fh.close()
        for s in sources:
            if s.get("fh") is not None:
                s["fh"].close()
        if os.path.exists(tmp):
            os.unlink(tmp)
        if os.path.isdir(work):
            for n in os.listdir(work):
                os.unlink(os.path.join(work, n))
            os.rmdir(work)


def _die_with_parent() -> None:
    """The worker dies with the process that started it (Linux PR_SET_PDEATHSIG): a restarted service never
    leaves a worker writing private evidence into a work directory nobody will collect. Best effort."""
    try:
        import ctypes
        import signal
        ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGKILL)
    except Exception:  # noqa: BLE001 - not Linux, or no prctl: the startup sweep still collects the directory
        pass


def main(argv: list[str]) -> int:
    """`python3 diagnostics_export.py WINDOW MODE OUT`: the low-priority worker app.py runs. Exit 0 with the
    manifest's counts on stdout; 3 support mode; 4 too large; 2 bad arguments; 1 anything else."""
    if len(argv) != 3:
        print("usage: diagnostics_export.py WINDOW MODE OUT", file=sys.stderr)
        return 2
    try:
        os.nice(15)
    except OSError:
        pass
    _die_with_parent()
    try:
        m = build(argv[0], argv[1], argv[2])
    except SupportModeUnavailable as exc:
        print(str(exc), file=sys.stderr)
        return 3
    except ExportTooLarge as exc:
        print(str(exc), file=sys.stderr)
        return 4
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps({"counts": m["counts"], "complete": m["complete"], "completeness": m["completeness"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
