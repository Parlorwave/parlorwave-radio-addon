"""Knowledge extraction and cache: Music Assistant descriptions -> eligible
facts, once, at catalog sync.

MA stays authoritative. This cache is DERIVED and disposable: it holds
only the screened, shaped, verified sentences plus the identity and hash
of the text each came from. It never stores a full description, never
writes to MA, and can be deleted at any time (the next sync rebuilds it).

Identity. Every source is keyed by MA's library item id ("album:946");
names are kept only for lookup when the playing context carries no ids.
Every fact keeps: the item, the sentence index, the exact source sentence,
its sha256, the description's sha256, and the recorded shaping.

Invalidation. A source is re-extracted when its description hash changes,
when the extractor version changes, or when a dependency changed (an
album's subject attributes come from its artist's text). A description
that disappears takes its facts with it; on a full sync, an item MA no
longer lists is removed. A sync is one transaction: a failure leaves the
previous cache exactly as it was.

Cross-source checks run per artist after every sync that touched it:
claims two texts state differently ("formed in 1990" / "formed in 1991"),
or a release year MA's own album year disagrees with, are blocked."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any, Iterable

from . import grounding as G
from .text import fold, mentions, overlap, sentences, sha256, words

EXTRACTOR_VERSION = "music_talk.extract.v2"
SCHEMA_VERSION = 1

FACT_MIN_WORDS = 7
FACT_MAX_WORDS = 40
NEAR_DUPLICATE = 0.7

ALBUM_EVIDENCE_POLICIES = ("require_evidence", "trust_tags")

_VARIANT = re.compile(r"\b(demo|live|alternate|alt\.?|take|remix|rmx|interview|excerpt|vocal idea|instrumental|"
                      r"version|edit|bonus|acoustic|session|rehearsal|outtake|mono|stereo|remaster(ed)?|karaoke|"
                      r"commentary|radio mix|mix|reprise)\b", re.I)
_QUOTED = re.compile(r"[\"“]([^\"”]{2,80})[\"”]")


def strip_feat(t: str | None) -> str:
    return re.sub(r"\s*[\(\[](feat|ft|with)\.?[^\)\]]*[\)\]]", "", t or "", flags=re.I).strip()


def title_key(t: str | None) -> str:
    """A title as compared across sources: no featuring credit, no
    trailing parenthetical, folded."""
    t = strip_feat(t)
    t = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]\s*$", "", t)
    return fold(t)


# ---------------------------------------------------------------------------
# Source items (adapters from what MA actually returns)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SourceItem:
    kind: str                    # 'artist' | 'album' | 'track'
    item_id: str                 # MA library item id (stable across refreshes)
    name: str                    # artist name, album title or track title
    artist: str                  # the item's (first) artist; an artist's own name
    description: str | None
    album: str | None = None     # tracks: the album MA links the track to
    album_type: str | None = None
    year: int | None = None
    entity_type: str | None = None
    provider_domain: str | None = None

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.item_id}"

    @property
    def uri(self) -> str:
        return f"library://{self.kind}/{self.item_id}"


def _first_artist(obj: dict[str, Any]) -> str:
    arts = obj.get("artists") or []
    if arts and isinstance(arts[0], dict):
        return str(arts[0].get("name") or "")
    return str(obj.get("artist") or "")


def _year(v: Any) -> int | None:
    try:
        y = int(v)
    except (TypeError, ValueError):
        return None
    return y if 1900 <= y <= 2100 else None   # MA sometimes stores year 1


def items_from_ma_library(artists: Iterable[dict], albums: Iterable[dict],
                          tracks: Iterable[dict] = ()) -> list[SourceItem]:
    """From `music/{artists,albums,tracks}/library_items` with summary=false
    (the read with no refresh side effect; never `music/*/get`)."""
    out = []
    for a in artists:
        md = a.get("metadata") or {}
        out.append(SourceItem("artist", str(a.get("item_id")), str(a.get("name") or ""), str(a.get("name") or ""),
                              md.get("description"), entity_type=md.get("artist_entity_type")))
    for a in albums:
        md = a.get("metadata") or {}
        out.append(SourceItem("album", str(a.get("item_id")), str(a.get("name") or ""), _first_artist(a),
                              md.get("description"), album_type=a.get("album_type"), year=_year(a.get("year"))))
    for t in tracks:
        md = t.get("metadata") or {}
        alb = t.get("album") or {}
        pm = t.get("provider_mappings") or []
        dom = pm[0].get("provider_domain") if pm and isinstance(pm[0], dict) else None
        out.append(SourceItem("track", str(t.get("item_id")), str(t.get("name") or ""), _first_artist(t),
                              md.get("description"), album=alb.get("name") if isinstance(alb, dict) else None,
                              provider_domain=dom))
    return out


def items_from_sweep(artists_jsonl: str, albums_jsonl: str) -> list[SourceItem]:
    """From a read-only MA export, one JSON object per line (item_id,
    name, artist, year, album_type, description)."""
    out = []
    for line in open(artists_jsonl, encoding="utf-8"):
        a = json.loads(line)
        out.append(SourceItem("artist", str(a["item_id"]), a["name"], a["name"], a.get("description")))
    for line in open(albums_jsonl, encoding="utf-8"):
        a = json.loads(line)
        out.append(SourceItem("album", str(a["item_id"]), a["name"], a.get("artist") or "", a.get("description"),
                              album_type=a.get("album_type"), year=_year(a.get("year"))))
    return out


def items_from_ma_db(path: str) -> list[SourceItem]:
    """From a read-only copy of MA's library.db (development use only)."""
    d = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        out = []
        for iid, name, md in d.execute("select item_id, name, metadata from artists"):
            m = json.loads(md or "{}")
            out.append(SourceItem("artist", str(iid), name, name, m.get("description"),
                                  entity_type=m.get("artist_entity_type")))
        for iid, name, atype, year, md, artist in d.execute(
                "select al.item_id, al.name, al.album_type, al.year, al.metadata, "
                "(select ar.name from artists ar join album_artists aa on aa.artist_id = ar.item_id "
                " where aa.album_id = al.item_id limit 1) from albums al"):
            m = json.loads(md or "{}")
            out.append(SourceItem("album", str(iid), name, artist or "", m.get("description"),
                                  album_type=atype, year=_year(year)))
        for iid, name, md, artist, album, dom in d.execute(
                "select t.item_id, t.name, t.metadata, "
                "(select ar.name from artists ar join track_artists ta on ta.artist_id = ar.item_id "
                " where ta.track_id = t.item_id limit 1), "
                "(select al.name from albums al join album_tracks at on at.album_id = al.item_id "
                " where at.track_id = t.item_id limit 1), "
                "(select provider_domain from provider_mappings pm where pm.media_type = 'track' "
                " and pm.item_id = t.item_id limit 1) from tracks t"):
            m = json.loads(md or "{}")
            out.append(SourceItem("track", str(iid), name, artist or "", m.get("description"), album=album,
                                  provider_domain=dom))
        return out
    finally:
        d.close()


# ---------------------------------------------------------------------------
# Extraction (pure)
# ---------------------------------------------------------------------------

@dataclass
class Extracted:
    facts: list[dict[str, Any]]
    reasons: dict[str, int]
    problem: str | None
    n_sentences: int
    titles: list[str]
    claims: list[dict[str, Any]]


def extract(item: SourceItem, subject_attrs: tuple[bool, str | None] | None = None,
            ref_year: int | None = None) -> Extracted:
    """Every eligible fact in one description, with rejection counts.
    `subject_attrs` = (group, pronoun) from the artist's own text, for album
    and track descriptions."""
    text = item.description or ""
    dsha = sha256(text)
    reasons: dict[str, int] = {}
    problem = G.description_problem(item.kind, item.name, item.artist, text)
    sents = sentences(text)
    titles = sorted({title_key(q) for q in _QUOTED.findall(text) if title_key(q)})
    claims = []
    for i, s in enumerate(sents):
        for pred, year in G.year_claims(s):
            if G.claim_is_about_subject(s, pred, item.kind, item.name, item.artist):
                claims.append({"idx": i, "pred": pred, "year": year, "sentence": s})
    if problem:
        return Extracted([], {f"document:{problem}": 1}, problem, len(sents), titles, claims)
    if item.kind == "artist":
        subj = G.describe_subject("artist", item.name, item.name, text, item.entity_type)
    else:
        subj = G.Subject(item.kind, item.name, item.artist)
        if subject_attrs:
            subj.group, subj.pronoun = subject_attrs
    facts = []
    for idx, s in enumerate(sents):
        why = G.screen(s, sents[:idx], subj, ref_year)
        shaped = G.shape(s, subj, sents[:idx])
        n = len(words(shaped.text))
        if n < FACT_MIN_WORDS:
            why.append("too_short")
        if n > FACT_MAX_WORDS:
            why.append("too_long")
        cat, score = G.classify(shaped.text, item.name, item.artist)
        if idx > 0 and G.is_definition(shaped.text):
            why.append("identity_not_lead")
        if G.verify_shaped(shaped, s):
            why.append("shape_unverified")
        if why:
            for r in set(why):
                reasons[r] = reasons.get(r, 0) + 1
            continue
        flags = G.soft_flags(s)
        if G.narrative(s, item.name, item.artist):
            flags.append("narrative")
        mentioned = sorted({title_key(q) for q in _QUOTED.findall(s) if title_key(q)})
        ssha = sha256(s)
        facts.append({
            "fact_id": sha256(f"{item.key}|{ssha}|{shaped.text}")[:20],
            "fact_key": sha256(fold(shaped.text))[:16],
            "scope": item.kind, "subject": item.name, "artist": item.artist,
            "spoken": shaped.text, "n_words": n, "category": cat, "base_score": float(score),
            "sentence_index": idx, "source_sentence": s, "sentence_sha256": ssha, "description_sha256": dsha,
            "ops": shaped.ops, "removed": shaped.removed, "subs": [list(p) for p in shaped.subs],
            "flags": flags, "mentions": mentioned,
        })
    return Extracted(facts, reasons, None, len(sents), titles, claims)


# ---------------------------------------------------------------------------
# The cache
# ---------------------------------------------------------------------------

_DDL = """
create table if not exists meta (key text primary key, value text);
create table if not exists sources (
    item_key text primary key, kind text, item_id text, name text, artist text,
    name_norm text, artist_norm text, album_norm text, album_type text, year integer, entity_type text,
    provider_domain text, text_sha256 text, extractor text, subject_sig text, depends_sig text,
    needs_rebuild integer default 0, n_sentences integer, n_eligible integer, problem text, reasons text,
    titles text, claims text, synced_at real, sync_id text);
create table if not exists facts (
    fact_id text primary key, item_key text, scope text, artist_norm text, subject_norm text,
    subject text, artist text, sentence_index integer, spoken text, source_sentence text,
    sentence_sha256 text, description_sha256 text, ops text, removed text, subs text,
    category text, base_score real, n_words integer, fact_key text, rest_key text, flags text,
    mentions text, blocked text);
create index if not exists facts_item on facts(item_key);
create index if not exists facts_artist on facts(artist_norm, scope);
create index if not exists sources_artist on sources(artist_norm, kind);
"""


class KnowledgeCache:
    """Derived, rebuildable index of eligible MA facts (sqlite, stdlib)."""

    def __init__(self, path: str):
        self.path = path
        self.recovered: str | None = None
        self.db = self._open(path)

    def _open(self, path: str) -> sqlite3.Connection:
        try:
            db = sqlite3.connect(path)
            db.executescript(_DDL)
            ver = dict(db.execute("select key, value from meta").fetchall())
            if ver.get("schema") not in (None, str(SCHEMA_VERSION)):
                raise sqlite3.DatabaseError("schema mismatch")
            db.execute("insert or replace into meta values ('schema', ?)", (str(SCHEMA_VERSION),))
            db.commit()
            return db
        except sqlite3.DatabaseError:
            # a corrupt or foreign file: set it aside, start empty (the next
            # sync rebuilds everything; MA is the authority, not this file)
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass
            if path != ":memory:" and os.path.exists(path):
                aside = f"{path}.corrupt-{int(time.time())}"
                os.replace(path, aside)
                self.recovered = aside
            db = sqlite3.connect(path)
            db.executescript(_DDL)
            db.execute("insert or replace into meta values ('schema', ?)", (str(SCHEMA_VERSION),))
            db.commit()
            return db

    def close(self) -> None:
        self.db.close()

    # -- sync ---------------------------------------------------------------

    def sync(self, items: Iterable[SourceItem], *, full: bool = True, now: float | None = None,
             ref_year: int | None = None, sync_id: str | None = None) -> dict[str, Any]:
        """Bring the cache in line with MA. Returns a report of what changed.
        Atomic: on any exception nothing is written."""
        t0 = time.perf_counter()
        now = time.time() if now is None else now
        sync_id = sync_id or f"s{int(now)}"
        items = [i for i in items if i.item_id and i.kind in ("artist", "album", "track")]
        rep = {"sync_id": sync_id, "items": len(items), "added": 0, "changed": 0, "unchanged": 0,
               "rebuilt_dependency": 0, "emptied": 0, "removed": 0, "facts_added": 0, "facts_removed": 0}
        db = self.db
        touched_artists: set[str] = set()
        try:
            db.execute("begin")
            # artists first: albums and tracks take their subject attributes from them
            subj_attrs: dict[str, tuple[bool, str | None]] = {}
            for row in db.execute("select artist_norm, subject_sig from sources where kind = 'artist'"):
                if row[1]:
                    g, p = row[1].split("|")
                    subj_attrs[row[0]] = (g == "1", p or None)
            order = {"artist": 0, "album": 1, "track": 2}
            for item in sorted(items, key=lambda i: order[i.kind]):
                if item.kind == "artist":
                    s = G.describe_subject("artist", item.name, item.name, item.description, item.entity_type)
                    subj_attrs[fold(item.name)] = (s.group, s.pronoun)
            seen: set[str] = set()
            for item in sorted(items, key=lambda i: order[i.kind]):
                seen.add(item.key)
                tsha = sha256(item.description or "")
                attrs = subj_attrs.get(fold(item.artist)) if item.kind != "artist" else None
                sig = f"{int(attrs[0])}|{attrs[1] or ''}" if attrs else ""
                own_sig = ""
                if item.kind == "artist":
                    a = subj_attrs.get(fold(item.name))
                    own_sig = f"{int(a[0])}|{a[1] or ''}" if a else ""
                old = db.execute("select text_sha256, extractor, depends_sig, needs_rebuild, subject_sig "
                                 "from sources where item_key = ?", (item.key,)).fetchone()
                if old and old[0] == tsha and old[1] == EXTRACTOR_VERSION and (old[2] or "") == sig \
                        and not old[3]:
                    db.execute("update sources set synced_at = ?, sync_id = ?, name = ?, artist = ?, "
                               "album_norm = ?, year = ?, album_type = ?, provider_domain = ? where item_key = ?",
                               (now, sync_id, item.name, item.artist, fold(item.album or ""), item.year,
                                item.album_type, item.provider_domain, item.key))
                    rep["unchanged"] += 1
                    continue
                if old is None:
                    rep["added"] += 1
                elif old[0] != tsha or old[1] != EXTRACTOR_VERSION:
                    rep["changed"] += 1
                else:
                    rep["rebuilt_dependency"] += 1
                if item.kind == "artist" and old and (old[4] or "") != own_sig:
                    # the artist's group/pronoun changed: its albums' shaping may too
                    db.execute("update sources set needs_rebuild = 1 where artist_norm = ? and kind != 'artist'",
                               (fold(item.name),))
                ex = extract(item, attrs, ref_year)
                n_old = db.execute("select count(*) from facts where item_key = ?", (item.key,)).fetchone()[0]
                db.execute("delete from facts where item_key = ?", (item.key,))
                rep["facts_removed"] += n_old
                if not (item.description or "").strip() and old is not None and old[0] != sha256(""):
                    rep["emptied"] += 1
                db.execute("insert or replace into sources values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           (item.key, item.kind, item.item_id, item.name, item.artist, fold(item.name),
                            fold(item.artist), fold(item.album or ""), item.album_type, item.year,
                            item.entity_type, item.provider_domain, tsha, EXTRACTOR_VERSION, own_sig, sig, 0,
                            ex.n_sentences, len(ex.facts), ex.problem, json.dumps(ex.reasons, sort_keys=True),
                            json.dumps(ex.titles), json.dumps(ex.claims), now, sync_id))
                for f in ex.facts:
                    db.execute("insert or replace into facts values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               (f["fact_id"], item.key, f["scope"], fold(item.artist), fold(item.name),
                                item.name, item.artist, f["sentence_index"], f["spoken"], f["source_sentence"],
                                f["sentence_sha256"], f["description_sha256"], json.dumps(f["ops"]),
                                json.dumps(f["removed"]), json.dumps(f["subs"]), f["category"], f["base_score"],
                                f["n_words"], f["fact_key"], f["fact_key"], json.dumps(f["flags"]),
                                json.dumps(f["mentions"]), None))
                rep["facts_added"] += len(ex.facts)
                touched_artists.add(fold(item.artist))
            if full:
                gone = [k for (k,) in db.execute("select item_key from sources") if k not in seen]
                for k in gone:
                    a = db.execute("select artist_norm from sources where item_key = ?", (k,)).fetchone()
                    if a:
                        touched_artists.add(a[0])
                    rep["facts_removed"] += db.execute("select count(*) from facts where item_key = ?",
                                                       (k,)).fetchone()[0]
                    db.execute("delete from facts where item_key = ?", (k,))
                    db.execute("delete from sources where item_key = ?", (k,))
                rep["removed"] = len(gone)
            for a in sorted(touched_artists):
                self._consolidate(a)
            db.execute("insert or replace into meta values ('last_sync', ?)", (str(now),))
            db.execute("insert or replace into meta values ('extractor', ?)", (EXTRACTOR_VERSION,))
            db.commit()
        except BaseException:
            db.rollback()
            raise
        rep["artists_consolidated"] = len(touched_artists)
        rep["facts_total"] = db.execute("select count(*) from facts").fetchone()[0]
        rep["facts_blocked"] = db.execute("select count(*) from facts where blocked is not null").fetchone()[0]
        rep["elapsed_s"] = round(time.perf_counter() - t0, 3)
        return rep

    def remove(self, item_keys: Iterable[str]) -> int:
        """Incremental removal (MA reported the item deleted)."""
        n = 0
        with self.db:
            for k in item_keys:
                a = self.db.execute("select artist_norm from sources where item_key = ?", (k,)).fetchone()
                self.db.execute("delete from facts where item_key = ?", (k,))
                n += self.db.execute("delete from sources where item_key = ?", (k,)).rowcount
                if a:
                    self._consolidate(a[0])
        return n

    def _consolidate(self, artist_norm: str) -> None:
        """Per-artist cross-source pass: duplicates and conflicts."""
        db = self.db
        db.execute("update facts set blocked = null, rest_key = fact_key where artist_norm = ?", (artist_norm,))
        srcs = db.execute("select item_key, kind, name_norm, year, claims from sources where artist_norm = ?",
                          (artist_norm,)).fetchall()
        album_years: dict[str, set[int]] = {}
        for _k, kind, name, year, _c in srcs:
            if kind == "album":
                album_years.setdefault(name, set()).update([year] if year else [])
        formed: dict[int, list[tuple[str, int]]] = {}
        #: release claims per album ITEM (two MA items can share a title:
        #: an original and a later edition), then per title from the bio
        released: dict[str, dict[int, list[tuple[str, int]]]] = {}
        meta_year: dict[str, set[int]] = {}
        for key, kind, name, year, claims in srcs:
            for c in json.loads(claims or "[]"):
                ref = (key, c["idx"])
                if c["pred"] == "formed":
                    formed.setdefault(c["year"], []).append(ref)
                elif c["pred"] == "released" and kind == "album":
                    released.setdefault(key, {}).setdefault(c["year"], []).append(ref)
                    meta_year[key] = {year} if year else set()
                elif c["pred"] == "released" and kind == "artist":
                    # "<Album> ... released in YEAR" with the album named just
                    # before the verb, never a self-titled record
                    low = fold(c["sentence"])
                    named = [a for a in album_years if len(a) >= 4 and a != artist_norm and re.search(
                        rf"\b{re.escape(a)}\b(?: \w+){{0,3}} (released|issued|came out)\b", low)]
                    if len(named) == 1:
                        k2 = f"title:{named[0]}"
                        released.setdefault(k2, {}).setdefault(c["year"], []).append(ref)
                        meta_year[k2] = album_years.get(named[0], set())
        blocks: list[tuple[str, str, int]] = []
        if len(formed) > 1:
            blocks += [("source_conflict", k, i) for refs in formed.values() for k, i in refs]
        for subject, years in released.items():
            meta = meta_year.get(subject) or set()
            if len(years) > 1 or (meta and not (set(years) & meta)):
                blocks += [("chronology_conflict", k, i) for refs in years.values() for k, i in refs]
        for why, key, idx in blocks:
            db.execute("update facts set blocked = ? where item_key = ? and sentence_index = ?", (why, key, idx))
        # duplicates: an exact or near-identical fact in two of this artist's
        # descriptions rests as one (MA album texts often repeat the bio)
        rows = db.execute("select fact_id, fact_key, spoken, subject, artist from facts where artist_norm = ? "
                          "and blocked is null order by scope = 'artist', item_key, sentence_index",
                          (artist_norm,)).fetchall()
        kept: list[tuple[str, str, tuple[str, ...]]] = []
        for fid, fkey, spoken, subject, artist in rows:
            names = (subject, artist)
            dup = next((k for k, s, n in kept if k == fkey or overlap(spoken, s, names + n) >= NEAR_DUPLICATE),
                       None)
            if dup:
                db.execute("update facts set rest_key = ? where fact_id = ?", (dup, fid))
            else:
                kept.append((fkey, spoken, names))

    # -- reads --------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        meta = dict(self.db.execute("select key, value from meta").fetchall())
        return {"path": self.path, "schema": meta.get("schema"), "extractor": meta.get("extractor"),
                "last_sync": float(meta["last_sync"]) if meta.get("last_sync") else None,
                "sources": self.db.execute("select count(*) from sources").fetchone()[0],
                "facts": self.db.execute("select count(*) from facts where blocked is null").fetchone()[0],
                "recovered_from": self.recovered}

    def is_usable(self, now: float | None = None, max_age_days: float = 30.0) -> tuple[bool, str]:
        """Is this cache safe to talk from? Built by this extractor, synced
        at least once, and not older than `max_age_days` (descriptions
        change rarely; an old cache still only ever speaks MA's own
        sentences, but a very old one may carry withdrawn text)."""
        st = self.status()
        if st["extractor"] != EXTRACTOR_VERSION:
            return False, "extractor_version"
        if not st["last_sync"]:
            return False, "never_synced"
        now = time.time() if now is None else now
        if now - st["last_sync"] > max_age_days * 86400:
            return False, "stale"
        return True, "ok"

    def _source(self, kind: str, *, item_id: str | None = None, name: str | None = None,
                artist: str | None = None) -> sqlite3.Row | None:
        db = self.db
        cols = ("item_key, kind, item_id, name, artist, name_norm, artist_norm, album_type, year, titles, "
                "problem, n_eligible, provider_domain, album_norm")
        if item_id:
            r = db.execute(f"select {cols} from sources where item_key = ?", (f"{kind}:{item_id}",)).fetchone()
            if r:
                return r
        if name is None:
            return None
        if kind == "artist":
            rows = db.execute(f"select {cols} from sources where kind = 'artist' and name_norm = ?",
                              (fold(name),)).fetchall()
        elif kind == "album":
            rows = db.execute(f"select {cols} from sources where kind = 'album' and name_norm = ? "
                              "and artist_norm = ?", (fold(name), fold(artist))).fetchall()
        else:
            rows = db.execute(f"select {cols} from sources where kind = 'track' and artist_norm = ?",
                              (fold(artist),)).fetchall()
            rows = [r for r in rows if title_key(r[3]) == title_key(name)]
        return rows[0] if len(rows) == 1 else None    # two homonyms: identity unknown, use neither

    def facts_for(self, item_key: str) -> list[dict[str, Any]]:
        cols = ("fact_id, item_key, scope, subject, artist, sentence_index, spoken, source_sentence, "
                "sentence_sha256, description_sha256, ops, removed, subs, category, base_score, n_words, "
                "fact_key, rest_key, flags, mentions")
        out = []
        for r in self.db.execute(f"select {cols} from facts where item_key = ? and blocked is null "
                                 "order by sentence_index", (item_key,)):
            d = dict(zip([c.strip() for c in cols.split(",")], r))
            for k in ("ops", "removed", "subs", "flags", "mentions"):
                d[k] = json.loads(d[k] or "[]")
            out.append(d)
        return out

    def album_evidence(self, artist: str, title: str, album: str | None, *, album_item: str | None = None,
                       pack_album: str | None = None, provider_domain: str | None = None,
                       album_type: str | None = None) -> tuple[str, str]:
        """(tier, why): may album sentences air beside this track?

        'confirmed'   evidence beyond the tag: the Library Pack, the album's
                      own text naming the track, the artist text naming the
                      track with this album, or a streaming provider's album
                      link (not a user file tag);
        'contradicted' evidence the tag is wrong: the Pack places it
                      elsewhere, or another of the artist's album texts (or
                      the artist text) names the track with another record;
        'artist_only' a variant take or compilation: the record described
                      may not be the one this take is from;
        'tagged'      the library tag alone;
        'none'        no album, or no usable album text."""
        if not album:
            return "none", "no_album"
        src = self._source("album", item_id=album_item, name=album, artist=artist)
        if not src:
            return "none", "album_not_in_cache"
        if src[10]:
            return "none", f"album_text_{src[10]}"
        if _VARIANT.search(strip_feat(title)) or _VARIANT.search(album):
            return "artist_only", "variant_title"
        atype = (album_type or src[7] or "album").lower()
        if atype not in ("album", "ep", "unknown", ""):
            return "artist_only", f"album_type_{atype}"
        if pack_album:
            if fold(pack_album) != fold(album):
                return "contradicted", "pack_places_track_elsewhere"
            return "confirmed", "library_pack_match"
        tk = title_key(title)
        own_titles = set(json.loads(src[9] or "[]"))
        # the track's own MA description names this album
        tr = self._source("track", name=title, artist=artist)
        if tr and len(fold(album)) >= 3 and any(
                mentions(f["source_sentence"], album) for f in self.facts_for(tr[0])):
            return "confirmed", "track_text_names_album"
        if tk and tk not in (fold(album), fold(artist)):
            if tk in own_titles:
                return "confirmed", "album_text_names_track"
            # another of this artist's album texts quotes the title
            for (name, titles) in self.db.execute(
                    "select name_norm, titles from sources where kind = 'album' and artist_norm = ? "
                    "and item_key != ? and problem is null and coalesce(lower(album_type), 'album') "
                    "in ('album', 'ep', 'unknown', '')", (fold(artist), src[0])):
                if tk in set(json.loads(titles or "[]")) and name != fold(album):
                    return "contradicted", "other_album_names_track"
            # the artist text names the track beside an album
            art = self._source("artist", name=artist)
            if art:
                albums = [n for (n,) in self.db.execute(
                    "select name_norm from sources where kind = 'album' and artist_norm = ?", (fold(artist),))]
                for f in self.db.execute("select source_sentence from facts where item_key = ?", (art[0],)):
                    s = f" {fold(f[0])} "
                    if f" {tk} " in s and len(tk) >= 4:
                        named = [a for a in albums if len(a) >= 4 and f" {a} " in s and a != tk]
                        if fold(album) in named:
                            return "confirmed", "artist_text_names_track_with_album"
                        if named:
                            return "contradicted", "artist_text_names_track_with_other_album"
        if provider_domain and not provider_domain.startswith("filesystem"):
            return "confirmed", "provider_album_link"
        return "tagged", "library_tag_only"

    def side(self, artist: str, title: str, album: str | None, *, artist_item: str | None = None,
             album_item: str | None = None, track_item: str | None = None, pack_album: str | None = None,
             provider_domain: str | None = None, album_type: str | None = None,
             policy: str = "require_evidence") -> dict[str, Any]:
        """Everything the composer may say about one side of a break."""
        tier, why = self.album_evidence(artist, title, album, album_item=album_item, pack_album=pack_album,
                                        provider_domain=provider_domain, album_type=album_type)
        facts: list[dict[str, Any]] = []
        notes: dict[str, Any] = {"album_tier": tier, "album_why": why}
        tr = self._source("track", item_id=track_item, name=title, artist=artist)
        if tr:
            facts += self.facts_for(tr[0])
        album_ok = tier == "confirmed" or (tier == "tagged" and policy == "trust_tags")
        notes["album_facts_allowed"] = album_ok
        if album_ok:
            al = self._source("album", item_id=album_item, name=album, artist=artist)
            if al:
                facts += self.facts_for(al[0])
        ar = self._source("artist", item_id=artist_item, name=artist)
        notes["artist_known"] = bool(ar)
        if ar:
            facts += self.facts_for(ar[0])
        for f in facts:
            f["album_tier"] = tier if f["scope"] == "album" else None
            f["uri"] = f"library://{f['item_key'].replace(':', '/', 1)}"
        notes["n_facts"] = len(facts)
        return {"facts": facts, **notes}


def describe_rejections(cache: KnowledgeCache) -> dict[str, Any]:
    """Aggregate reason counts across the cache (counts only; no text)."""
    tot: dict[str, int] = {}
    problems: dict[str, int] = {}
    kinds: dict[str, dict[str, int]] = {}
    for kind, reasons, problem, n_s, n_e in cache.db.execute(
            "select kind, reasons, problem, n_sentences, n_eligible from sources"):
        k = kinds.setdefault(kind, {"items": 0, "described": 0, "sentences": 0, "eligible": 0, "with_1": 0,
                                    "with_3": 0})
        k["items"] += 1
        k["sentences"] += n_s or 0
        k["eligible"] += n_e or 0
        k["described"] += 1 if (n_s or 0) > 0 else 0
        k["with_1"] += 1 if (n_e or 0) >= 1 else 0
        k["with_3"] += 1 if (n_e or 0) >= 3 else 0
        if problem:
            problems[problem] = problems.get(problem, 0) + 1
        for r, n in json.loads(reasons or "{}").items():
            tot[r] = tot.get(r, 0) + n
    blocked = dict(cache.db.execute("select blocked, count(*) from facts where blocked is not null group by 1"))
    dups = cache.db.execute("select count(*) from facts where rest_key != fact_key").fetchone()[0]
    return {"by_kind": kinds, "document_problems": problems, "sentence_reasons": dict(sorted(tot.items())),
            "blocked": blocked, "near_duplicates": dups}
