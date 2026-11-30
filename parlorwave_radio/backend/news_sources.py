"""Bulletin SOURCES: the Newsroom's multi-source model.

One station may carry more than one newsroom -- a common shape is
a bulletin at the top of the hour from one publisher and another at
half past from a second. This module owns everything about that list and
nothing about airing it:

  * the stored shape of a source, and its validation
  * migration from the single-feed document that came before
  * which source (if any) is the one this moment is working toward
  * the per-source view the existing fetch path already knows how to read

WHAT THIS MODULE DELIBERATELY DOES NOT DO. It does not schedule, render,
queue or air anything. news_schedule still owns the one event lifecycle,
because only one bulletin can be on air at a time however many sources are
configured -- audio is serial, and a second scheduler would be a second
set of race conditions against the same queue. This module answers "whose
turn is it", and the proven machine below it does the rest unchanged.

FACTORY STATE IS BLANK, and stays blank. No publisher is shipped
preconfigured, here or anywhere else: an empty source list is the normal
state of a fresh installation, and the Newsroom says so.

IDENTITY IS THE FEED URL, not a position in a list. A source's id is
derived from its canonicalised feed URL by the same function the single
feed always used (news_bulletins.custom_source_id), which is why the
migration below can carry the old last-aired bookkeeping across without
translating anything: the id it lands on is the id that bookkeeping was
already filed under.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta
from typing import Any

import news_bulletins

#: A source's schedule is a minute of every hour. Any minute is accepted --
#: the air window's arithmetic does not care which -- but there is
#: deliberately no cron syntax, no "every N minutes" and no per-day rules:
#: an hourly bulletin at a stated minute is the whole model.
MIN_MINUTE, MAX_MINUTE = 0, 59
DEFAULT_TARGET_MINUTE = 30

MAX_SOURCES = 12         # bounded; a station is not a feed reader
MAX_NAME = 60
MAX_URL = 500

# --- kinds (RSS Newsroom V1, M2) ----------------------------------------------
#
# A source is one of three KINDS. The kind says what the address IS and what
# the station may do with it; it is additive, defaults to the only kind that
# existed before, and nothing that airs reads any other kind yet:
#
#   publisher_audio    a podcast / audio-news feed; the publisher's own MP3
#                      bulletin is fetched and aired (the proven path);
#   text_feed          an RSS or Atom feed of STORIES (text); profiled by
#                      news_text_feeds, read by a generated briefing;
#   generated_briefing a bulletin COMPOSED from up to five text_feed sources
#                      and spoken by the station. It has no address of its
#                      own; `feeds` names its sources by id.
#
# LEGACY BEHAVIOUR IS PRESERVED: a publisher_audio source is scheduled,
# fetched and aired exactly as before, and its fetch view (as_feed_config)
# is byte-identical. A text feed is never scheduled. A generated briefing
# takes a turn since its producer exists (RSS Newsroom M6), through the
# same planner, dispatched on its kind; nothing on an installation without
# a briefing entry changes. The four `bulletins.mode` gates stay as they
# are; the kind lives beside them, not instead of them.
KIND_PUBLISHER = news_bulletins.ORIGIN_PUBLISHER
KIND_TEXT = "text_feed"
KIND_GENERATED = news_bulletins.ORIGIN_GENERATED
KINDS = (KIND_PUBLISHER, KIND_TEXT, KIND_GENERATED)
#: The kinds that take a turn on air. A generated briefing joined the list
#: with its producer (RSS Newsroom M6): it is scheduled exactly like a
#: publisher source -- its own minute, the once-per-hour key, the same
#: window -- and additionally only in the dayparts it names. A text feed
#: is never scheduled: it is read BY a briefing. The four `bulletins.mode`
#: gates are untouched; the kind on the source entry is what dispatches.
SCHEDULED_KINDS = (KIND_PUBLISHER, KIND_GENERATED)
MAX_FEEDS_PER_BRIEFING = 5
#: A briefing's length is a CEILING on words (news_editor.DURATIONS),
#: never a target to fill: a thin hour airs short or holds.
LENGTHS = ("short", "medium", "long")
DEFAULT_LENGTH = "medium"
#: When a briefing takes its turn, by station-local hour. `hourly` is
#: every hour of the day; the three dayparts are the Lab's waking-hours
#: blocks. A slot outside the briefing's dayparts is not its turn, so the
#: next target rolls forward to the first hour it does name.
DAYPARTS: dict[str, range] = {"hourly": range(0, 24), "morning": range(6, 12),
                              "afternoon": range(12, 17), "evening": range(17, 22)}
DEFAULT_DAYPARTS = ["morning", "afternoon", "evening"]
#: The terms a station may declare for a source (news_text_feeds.LICENCES
#: holds the plain-language notes). INFORMATIVE AND EXPLICIT: a valid public
#: feed is never automatically cleared for commercial spoken reuse; the
#: default is "unknown", and the station owner changes it on purpose.
LICENCE_KEYS = ("unknown", "personal-only", "cc-by", "cc-by-nd", "ogl-v3",
                "us-gov-public-domain")
DEFAULT_LICENCE = "unknown"

#: The keys a stored source document may carry. Closed on purpose: a typo
#: is a refusal while the person is still looking at the box, rather than
#: an inert value that sits in the settings document looking like it works.
#: The first five are the legacy shape every panel Save still sends; the
#: EXTENDED keys were added by M2 and are carried across a Save that omits
#: them (carry_extended), so an older panel cannot erase them.
LEGACY_KEYS = ("id", "name", "feed_url", "enabled", "target_minute")
EXTENDED_KEYS = ("kind", "licence", "feeds", "profile", "last_validation",
                 "length", "dayparts", "skip_notices")
SOURCE_KEYS = LEGACY_KEYS + EXTENDED_KEYS
#: A bounded summary of the last Test (news_text_feeds.profile for a text
#: feed; news_bulletins.test_feed for a publisher). Facts only, no sample
#: stories, no raw feed: the settings document is not a cache.
PROFILE_KEYS = ("checked_at", "ok", "format", "depth", "per_day", "confidence",
                "newest_age_h", "item_count", "roundup", "feature",
                "feature_use", "warnings", "feed_title")
#: The outcome of the last validation of this source, whatever ran it.
VALIDATION_KEYS = ("at", "ok", "reason", "message")
MAX_PROFILE_TEXT = 200


class SourceError(ValueError):
    """An invalid source document. The message is safe to show a caller."""


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(text or "").strip().lower()).strip("-")


def source_id_for(feed_url: str, name: str = "",
                  kind: str = KIND_PUBLISHER) -> str:
    """A source's stable id.

    From the canonicalised feed URL wherever there is one, via the same
    function the single-feed document used -- so a migrated source keeps
    the id its own aired-bulletin history is already filed under, and a
    migration that runs twice lands on the same id both times. A text feed
    takes the same URL-derived id: the address is the identity whatever
    the station does with it, and two sources may not share one address.

    A generated briefing has no address, so its id lives in the namespace
    news_bulletins reserved for it (`briefing:`), from its name, and
    finally from a digest -- never from a list index.

    A source with no URL yet (a half-finished row) still needs to be
    addressable, so it falls back to its name, and finally to a digest of
    nothing in particular -- never to a list index, which changes when a
    row above it is removed.
    """
    url = (feed_url or "").strip()
    if kind == KIND_GENERATED:
        slug = _slug(name)
        if slug:
            return f"briefing:{slug[:40]}"
        return "briefing:" + hashlib.sha256(
            f"{name}".encode("utf-8")).hexdigest()[:12]
    if url:
        try:
            return news_bulletins.custom_source_id(url)
        except Exception:  # noqa: BLE001 - an unusable URL is still addressable
            pass
    slug = _slug(name)
    if slug:
        return f"src-{slug[:40]}"
    return "src-" + hashlib.sha256(
        f"{url}|{name}".encode("utf-8")).hexdigest()[:12]


def _text(value: Any, cap: int) -> str:
    return value.strip()[:cap] if isinstance(value, str) else ""


def _coerce_minute(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return DEFAULT_TARGET_MINUTE
    return value if MIN_MINUTE <= value <= MAX_MINUTE else DEFAULT_TARGET_MINUTE


def normalize_source(raw: Any, *, index: int = 0) -> dict[str, Any]:
    """One stored source document, read tolerantly.

    Reading is forgiving and WRITING is strict (validate_sources): a
    settings document that somehow holds a bad value must still produce a
    station that plays music, so a malformed field degrades to its default
    here rather than taking the Newsroom down.
    """
    raw = raw if isinstance(raw, dict) else {}
    # A non-string is DROPPED, never stringified: str(5) is "5", which is a
    # feed address that looks configured, fails every fetch, and reads on
    # screen as a typo the owner did not make.
    url = _text(raw.get("feed_url"), MAX_URL)
    name = _text(raw.get("name"), MAX_NAME)
    kind = raw.get("kind") if raw.get("kind") in KINDS else KIND_PUBLISHER
    sid = _text(raw.get("id"), 200) or source_id_for(url, name, kind)
    licence = (raw.get("licence") if raw.get("licence") in LICENCE_KEYS
               else DEFAULT_LICENCE)
    feeds = raw.get("feeds")
    feeds = ([_text(f, 200) for f in feeds if _text(f, 200)]
             [:MAX_FEEDS_PER_BRIEFING]
             if kind == KIND_GENERATED and isinstance(feeds, list) else [])
    length = raw.get("length") if raw.get("length") in LENGTHS else DEFAULT_LENGTH
    parts = raw.get("dayparts")
    parts = ([p for p in dict.fromkeys(parts) if p in DAYPARTS]
             if isinstance(parts, list) else [])
    return {
        "id": sid,
        "name": name,
        "feed_url": url if kind != KIND_GENERATED else "",
        "enabled": bool(raw.get("enabled", True)),
        "target_minute": _coerce_minute(raw.get("target_minute")),
        "kind": kind,
        "licence": licence,
        "feeds": feeds,
        "profile": _bounded(raw.get("profile"), PROFILE_KEYS),
        "last_validation": _bounded(raw.get("last_validation"), VALIDATION_KEYS),
        # Only a briefing has a length and dayparts; a publisher source
        # airs the episode it is given, every hour it is due.
        "length": length if kind == KIND_GENERATED else DEFAULT_LENGTH,
        "dayparts": ((parts or list(DEFAULT_DAYPARTS))
                     if kind == KIND_GENERATED else ["hourly"]),
        # Newsroom V1.1: a TEXT feed may also skip routine administrative
        # notices (news_editorial). Off unless the owner turns it on; the
        # default exclusions (deals, guides, reviews, promotional lists)
        # apply to every text feed and need no setting.
        "skip_notices": (raw.get("skip_notices") is True) if kind == KIND_TEXT else False,
    }


def _bounded(value: Any, keys: tuple[str, ...]) -> dict[str, Any] | None:
    """A stored summary read tolerantly: known keys only, scalars only,
    text capped. Anything else reads as "no summary", never as an error."""
    if not isinstance(value, dict):
        return None
    out: dict[str, Any] = {}
    for k in keys:
        if k not in value:
            continue
        v = value[k]
        if isinstance(v, str):
            out[k] = v[:MAX_PROFILE_TEXT]
        elif v is None or isinstance(v, (bool, int, float)):
            out[k] = v
    return out or None


def migrate(bulletins: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The source list for a stored bulletins document, migrating the
    single-feed shape when that is what is there.

    Deterministic, idempotent and non-destructive:

      * a document that already carries `sources` is read as-is and the
        legacy keys beside it are ignored, so running this again changes
        nothing;
      * a document with no `sources` produces ONE source from the old
        `source_name` / `publisher.custom_feed_url` / `schedule.
        target_minute` / `enabled` fields, under the id that document's
        aired-bulletin history is already filed under;
      * a document with neither produces the empty list, which is the
        factory state and not an error.

    Nothing is deleted here: this returns a list, and the caller decides
    what to store. The legacy keys are left in the document on purpose --
    a rollback to the previous build must still find its feed.
    """
    b = bulletins if isinstance(bulletins, dict) else {}
    existing = b.get("sources")
    if isinstance(existing, list) and existing:
        return [normalize_source(s, index=i) for i, s in enumerate(existing)]

    # resolve_publisher_source is the seam that already understood BOTH
    # legacy shapes -- a typed custom URL and a built-in registry id -- and
    # it returns the very id the cached bulletins and the aired-token ring
    # are already filed under. Migrating through it is what makes the old
    # last-aired state carry across with nothing translated.
    try:
        sid, url, label = news_bulletins.resolve_publisher_source(b)
    except Exception:                  # noqa: BLE001 - unusable / unconfigured
        return []                      # never configured: the factory state
    if not url:
        return []
    name = str(b.get("source_name") or "").strip() or str(label or "").strip()
    minute = ((b.get("schedule") or {}).get("target_minute"))
    return [normalize_source({
        "id": sid,
        "name": name,
        "feed_url": url,
        # The legacy document's single `enabled` was the whole Newsroom's
        # gate and remains so; the migrated source is enabled in its own
        # right, or an owner who turns the Newsroom back on would find its
        # only source switched off for no reason they ever chose.
        "enabled": True,
        "target_minute": minute,
    })]


def sources_of(bulletins: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Every configured source, migrating on read. The one accessor: no
    caller reads `bulletins["sources"]` directly, so the legacy shape is
    understood everywhere or nowhere."""
    return migrate(bulletins)


def enabled_sources(bulletins: dict[str, Any] | None,
                    kinds: tuple[str, ...] = SCHEDULED_KINDS
                    ) -> list[dict[str, Any]]:
    """Sources that may actually air: switched on, with something to read,
    and of a kind the station knows how to air. A publisher source needs
    its feed address; a generated briefing needs at least one ENABLED text
    feed to read (readable_feeds) -- its "address" is its feed list. A source with neither is a
    half-finished row, not a fault; a text feed is inert here on purpose,
    whatever its `enabled` says -- it is read by a briefing, never aired
    by itself."""
    every = sources_of(bulletins)
    return [s for s in every
            if s["enabled"] and s["kind"] in kinds
            and (readable_feeds(s, every) if s["kind"] == KIND_GENERATED else s["feed_url"])]


def readable_feeds(briefing: dict[str, Any] | None,
                   every: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The text feeds a generated briefing can actually read: named in its
    list, still configured, of the text kind, switched on and with an
    address. ONE rule for both questions -- what the producer is handed
    (as_feed_config) and whether the briefing takes a turn at all
    (enabled_sources). A briefing whose every feed is disabled or gone
    has nothing to read, so it reserves no boundary: a publisher sharing
    its minute airs (Lab A2, 2026-11-07: an empty briefing took 06-11
    from the publisher on its minute). This is configuration, not health
    -- a feed that is enabled but failing a fetch still counts, and its
    hour is decided at air time by the producer exactly as before."""
    by = {s["id"]: s for s in every}
    out = []
    for fid in (briefing or {}).get("feeds") or []:
        feed = by.get(fid)
        if feed and feed["kind"] == KIND_TEXT and feed["feed_url"] and feed["enabled"]:
            out.append(feed)
    return out


def hours_of(source: dict[str, Any] | None) -> frozenset[int]:
    """The station-local hours this source may take a turn in. Every
    hour for a publisher source and for a briefing on `hourly`; the union
    of its dayparts otherwise."""
    parts = (source or {}).get("dayparts") or []
    if (source or {}).get("kind") != KIND_GENERATED or "hourly" in parts:
        return frozenset(range(24))
    hours: set[int] = set()
    for p in parts:
        hours.update(DAYPARTS.get(p, range(0)))
    return frozenset(hours or range(24))


def source_target(source: dict[str, Any], local_now: datetime,
                  active_target_fn) -> datetime:
    """This source's NEXT target: its own minute of the hour, rolled
    forward to the first hour its dayparts name. A publisher source rolls
    nowhere (every hour is its hour), so this is exactly
    active_target_fn(local_now, minute) for it, as before. Bounded: a
    day's worth of hours, after which the target is returned as is."""
    target = active_target_fn(local_now, source["target_minute"])
    hours = hours_of(source)
    for _ in range(25):
        if target.hour in hours:
            break
        target = target + timedelta(hours=1)
    return target


def sources_of_kind(bulletins: dict[str, Any] | None,
                    kind: str) -> list[dict[str, Any]]:
    """Every configured source of one kind, enabled or not."""
    return [s for s in sources_of(bulletins) if s["kind"] == kind]


def by_id(bulletins: dict[str, Any] | None, source_id: str | None
          ) -> dict[str, Any] | None:
    for s in sources_of(bulletins):
        if s["id"] == str(source_id or ""):
            return s
    return None


def validate_sources(raw: Any) -> None:
    """Strict validation for a WRITE. Raises SourceError with a message a
    person can act on."""
    if not isinstance(raw, list):
        raise SourceError("bulletins.sources must be a list")
    if len(raw) > MAX_SOURCES:
        raise SourceError(f"at most {MAX_SOURCES} bulletin sources")
    seen_ids: set[str] = set()
    seen_urls: set[str] = set()
    ids_by_kind: dict[str, str] = {}
    briefings: list[tuple[str, list[str]]] = []
    for i, item in enumerate(raw):
        where = f"bulletins.sources[{i}]"
        if not isinstance(item, dict):
            raise SourceError(f"{where} must be an object")
        extra = set(item) - set(SOURCE_KEYS)
        if extra:
            raise SourceError(
                f"unknown {where} fields: {', '.join(sorted(extra))}")
        name = item.get("name", "")
        if not isinstance(name, str) or len(name) > MAX_NAME:
            raise SourceError(
                f"{where}.name must be a string of at most {MAX_NAME} characters")
        if "\n" in name or "\r" in name:
            raise SourceError(f"{where}.name must be a single line")
        if not isinstance(item.get("enabled", True), bool):
            raise SourceError(f"{where}.enabled must be a boolean")
        minute = item.get("target_minute", DEFAULT_TARGET_MINUTE)
        if (isinstance(minute, bool) or not isinstance(minute, int)
                or not (MIN_MINUTE <= minute <= MAX_MINUTE)):
            raise SourceError(
                f"{where}.target_minute must be a whole number of minutes "
                f"from {MIN_MINUTE} to {MAX_MINUTE}")
        kind = item.get("kind", KIND_PUBLISHER)
        if kind not in KINDS:
            raise SourceError(f"{where}.kind must be one of {', '.join(KINDS)}")
        licence = item.get("licence", DEFAULT_LICENCE)
        if licence not in LICENCE_KEYS:
            raise SourceError(
                f"{where}.licence must be one of {', '.join(LICENCE_KEYS)}")
        url = item.get("feed_url", "")
        if not isinstance(url, str) or len(url) > MAX_URL:
            raise SourceError(
                f"{where}.feed_url must be a string of at most {MAX_URL} characters")
        if kind == KIND_GENERATED and url.strip():
            raise SourceError(
                f"{where}.feed_url must be empty for a generated briefing; "
                "its text feeds are named in `feeds`")
        if url.strip():
            _validate_url(url.strip(), where)
            canon = news_bulletins.canonicalize_feed_url(url.strip())
            if canon in seen_urls:
                raise SourceError(
                    "two bulletin sources cannot share one feed address")
            seen_urls.add(canon)
        feeds = item.get("feeds", [])
        if not isinstance(feeds, list) or any(
                not isinstance(f, str) or not f.strip() for f in feeds):
            raise SourceError(f"{where}.feeds must be a list of source ids")
        if feeds and kind != KIND_GENERATED:
            raise SourceError(
                f"{where}.feeds applies only to a generated briefing")
        if len(feeds) > MAX_FEEDS_PER_BRIEFING:
            raise SourceError(
                f"{where}.feeds: a briefing reads at most "
                f"{MAX_FEEDS_PER_BRIEFING} text feeds")
        if len(set(feeds)) != len(feeds):
            raise SourceError(f"{where}.feeds names one feed twice")
        # A length or dayparts on a source that is not a briefing is
        # refused -- except the normalised defaults (every hour, the
        # default length), which is what a stored publisher source reads
        # back as and what a Save carries across (carry_extended).
        length = item.get("length", DEFAULT_LENGTH)
        if length not in LENGTHS:
            raise SourceError(f"{where}.length must be one of {', '.join(LENGTHS)}")
        if kind != KIND_GENERATED and length != DEFAULT_LENGTH:
            raise SourceError(f"{where}.length applies only to a generated briefing")
        parts = item.get("dayparts", None)
        if parts is not None:
            if (not isinstance(parts, list) or not parts
                    or any(p not in DAYPARTS for p in parts)):
                raise SourceError(
                    f"{where}.dayparts must be a non-empty list from "
                    f"{', '.join(DAYPARTS)}")
            if len(set(parts)) != len(parts):
                raise SourceError(f"{where}.dayparts names one daypart twice")
            if kind != KIND_GENERATED and parts != ["hourly"]:
                raise SourceError(f"{where}.dayparts applies only to a generated briefing")
        skip = item.get("skip_notices", False)
        if not isinstance(skip, bool):
            raise SourceError(f"{where}.skip_notices must be a boolean")
        if skip and kind != KIND_TEXT:
            raise SourceError(f"{where}.skip_notices applies only to a text feed")
        for key, keys in (("profile", PROFILE_KEYS),
                          ("last_validation", VALIDATION_KEYS)):
            _validate_summary(item.get(key), keys, f"{where}.{key}")
        sid = item.get("id")
        if sid is not None:
            if not isinstance(sid, str) or not sid.strip():
                raise SourceError(f"{where}.id must be a non-empty string")
            if sid in seen_ids:
                raise SourceError("two bulletin sources cannot share one id")
            seen_ids.add(sid)
        effective_id = sid if isinstance(sid, str) and sid.strip() else (
            source_id_for(url if isinstance(url, str) else "", name, kind))
        ids_by_kind[effective_id] = kind
        if kind == KIND_GENERATED:
            briefings.append((where, list(feeds)))
    # A briefing's feeds must be text feeds in THIS list: a dangling id
    # would be a briefing that quietly reads nothing.
    for where, feeds in briefings:
        for fid in feeds:
            if ids_by_kind.get(fid) != KIND_TEXT:
                raise SourceError(
                    f"{where}.feeds names '{fid}', which is not a text feed "
                    "in this list")


def _validate_summary(value: Any, keys: tuple[str, ...], where: str) -> None:
    """A stored summary on a WRITE: an object (or null) of known keys with
    scalar values and bounded text."""
    if value is None:
        return
    if not isinstance(value, dict):
        raise SourceError(f"{where} must be an object or null")
    extra = set(value) - set(keys)
    if extra:
        raise SourceError(f"unknown {where} fields: {', '.join(sorted(extra))}")
    for k, v in value.items():
        if isinstance(v, str):
            if len(v) > MAX_PROFILE_TEXT:
                raise SourceError(
                    f"{where}.{k} must be at most {MAX_PROFILE_TEXT} characters")
        elif v is not None and not isinstance(v, (bool, int, float)):
            raise SourceError(f"{where}.{k} must be text, a number, a boolean or null")


def carry_extended(stored: dict[str, Any] | None,
                   patched: Any, keep_unshown: bool = True) -> Any:
    """A Save that omits a source's EXTENDED keys keeps the stored ones.

    The panel's Save sends every source as the five legacy keys and no
    id (it rebuilds the list from its form), and it drops rows with no
    address. Without this, every Save from a panel that predates M2 would
    erase a source's kind, licence, profile and validation record, and
    would delete every generated briefing (no address, so no row).

    The rule: a patched source is matched to a stored one by id, or by the
    id its address and name derive; each extended key the patch does not
    mention is copied from the match. Stored sources of a kind the panel
    cannot show (anything but publisher audio) that the patch does not
    mention at all are kept as they are. A patch that names an extended
    key -- even as null -- sets it. Returns the list to validate and store;
    a non-list patch is returned unchanged for validation to refuse.

    `keep_unshown=False` is for a Save from a screen that shows EVERY kind
    (the M7 Newsroom says so with `sources_complete`): its list is the whole
    list, so a text feed or briefing it leaves out was removed on purpose.
    """
    if not isinstance(patched, list):
        return patched
    stored_sources = sources_of(stored)
    by_id = {s["id"]: s for s in stored_sources}
    out: list[Any] = []
    mentioned: set[str] = set()
    for item in patched:
        if not isinstance(item, dict):
            out.append(item)
            continue
        sid = item.get("id")
        if not (isinstance(sid, str) and sid.strip()):
            url = item.get("feed_url") if isinstance(item.get("feed_url"), str) else ""
            name = item.get("name") if isinstance(item.get("name"), str) else ""
            kind = item.get("kind") if item.get("kind") in KINDS else None
            candidates = ([source_id_for(url, name, kind)] if kind else
                          [source_id_for(url, name, k) for k in KINDS])
            sid = next((c for c in candidates if c in by_id), candidates[0])
        match = by_id.get(sid)
        merged = dict(item)
        if match is not None:
            for key in EXTENDED_KEYS:
                if key not in merged:
                    merged[key] = match[key]
            if "id" not in merged:
                merged["id"] = match["id"]
            mentioned.add(match["id"])
        out.append(merged)
    if keep_unshown:
        for s in stored_sources:
            if s["id"] not in mentioned and s["kind"] != KIND_PUBLISHER:
                out.append(dict(s))
    return [_compact(item) for item in out]


#: Keys that are STORED ONLY WHEN THEY SAY SOMETHING. Newsroom V1.1 added
#: `skip_notices`; the settings writer validates the whole document on
#: every save, and a backend from before V1.1 refuses a source key it does
#: not know -- so a row carrying `skip_notices: false` would, after a code
#: rollback, block every settings save on the station, News or not. Off is
#: the default and is never written: a Save that leaves the setting off
#: stores exactly the rows an older backend accepts, and only a feed the
#: owner switched on carries the key (a rollback strips it; see the kit).
SPARSE_KEYS = {"skip_notices": False}


def _compact(item: Any) -> Any:
    if not isinstance(item, dict):
        return item
    return {k: v for k, v in item.items()
            if not (k in SPARSE_KEYS and v is SPARSE_KEYS[k])}


def _validate_url(url: str, where: str) -> None:
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise SourceError(f"{where}.feed_url must be an http(s) URL")
    if not parts.hostname:
        raise SourceError(f"{where}.feed_url must name a host")
    if "@" in parts.netloc:
        raise SourceError(
            f"{where}.feed_url must not carry credentials in the URL")


# --- whose turn is it ---------------------------------------------------

def due_source(bulletins: dict[str, Any] | None, local_now: datetime,
               active_target_fn) -> tuple[dict[str, Any] | None, datetime | None]:
    """The source this moment is working toward, and its target time.

    Every enabled source has its own minute of the hour, so each has its
    own next target; the soonest one is the one being worked toward. Ties
    are broken by the order the sources are configured in -- a stable,
    visible rule rather than a dictionary's iteration order -- so two
    sources that come due for the SAME boundary always resolve the same
    way, and the loser is skipped for that hour rather than racing.

    `active_target_fn(local_now, minute)` is news_schedule's own function,
    passed in rather than imported: this module must not depend on the
    scheduler it is consulted by.

    (None, None) when nothing is configured, which is the factory state.
    """
    best: tuple[datetime, int, dict[str, Any]] | None = None
    for order, src in enumerate(enabled_sources(bulletins)):
        target = source_target(src, local_now, active_target_fn)
        key = (target, order)
        if best is None or key < (best[0], best[1]):
            best = (target, order, src)
    if best is None:
        return None, None
    return best[2], best[0]


def contenders_for(bulletins: dict[str, Any] | None, target_at: datetime,
                   active_target_fn) -> list[dict[str, Any]]:
    """Every enabled source whose own target is this exact moment.

    Normally one. More than one means two newsrooms were scheduled for the
    same minute; they are returned in configured order, which is the order
    due_source resolves them in, so a caller can say plainly which one took
    the boundary and which one is waiting for the next hour.
    """
    out = []
    for src in enabled_sources(bulletins):
        if source_target(src, target_at, active_target_fn) == target_at:
            out.append(src)
    return out


# --- the view the existing fetch path already understands ---------------

def as_feed_config(source: dict[str, Any] | None,
                   bulletins: dict[str, Any] | None = None) -> dict[str, Any]:
    """ONE source, shaped like the single-feed document that came before.

    news_bulletins.resolve_publisher_source and fetch_latest_bulletin read
    `source_name` and `publisher.custom_feed_url`, and have been fetching,
    validating and storing bulletins correctly for a long time. Rather than
    teach them about a list -- and re-earn that confidence -- each source is
    handed to them in the shape they already know. The multi-source model
    therefore adds no new download, parse, duration or storage path.
    """
    src = source or {}
    mode = ((bulletins or {}).get("mode")
            or news_bulletins.ORIGIN_PUBLISHER)
    sid = str(src.get("id") or "")
    # A source migrated from a built-in registry entry keeps that entry's
    # id, and resolve_publisher_source must land on the SAME id it always
    # did -- the cached bulletin rows and the aired-token ring are filed
    # under it. Re-describing it as a custom URL would silently change its
    # identity and make every cached bulletin look like another source's.
    if sid and sid in getattr(news_bulletins, "BUILTIN_SOURCES", {}):
        publisher = {"source": sid, "custom_feed_url": ""}
    else:
        publisher = {"source": "custom",
                     "custom_feed_url": src.get("feed_url") or ""}
    out = {
        "enabled": bool(src.get("enabled", True)),
        "mode": mode,
        "source_name": src.get("name") or "",
        "schedule": {"target_minute": _coerce_minute(src.get("target_minute"))},
        "publisher": publisher,
    }
    if src.get("kind") == KIND_GENERATED:
        # A briefing's view carries what its producer needs and the
        # publisher path never reads: the kind (what the planner
        # dispatches on), its own id, the text feeds it reads -- resolved
        # here from the same document, so the producer never opens
        # settings -- its length and its dayparts. A publisher source's
        # view is byte-identical to what it always was.
        # a DISABLED text feed is not read: the owner switched it off
        feeds = [{"id": feed["id"], "name": display_name(feed),
                  "feed_url": feed["feed_url"],
                  "licence": feed["licence"],
                  "enabled": feed["enabled"],
                  "skip_notices": feed["skip_notices"]}
                 for feed in readable_feeds(src, sources_of(bulletins))]
        out.update({"kind": KIND_GENERATED, "source_id": sid,
                    "feeds": feeds, "length": src.get("length") or DEFAULT_LENGTH,
                    "dayparts": list(src.get("dayparts") or DEFAULT_DAYPARTS),
                    "licence": src.get("licence") or DEFAULT_LICENCE})
    return out


def display_name(source: dict[str, Any] | None) -> str:
    """What the station calls this source on air and on screen."""
    src = source or {}
    return news_bulletins.configured_source_name(
        {"source_name": src.get("name") or ""}, src.get("feed_url") or "")
