"""ParlorWave's durable DJ memory: what the station knows, has prepared,
has chosen, and has ACTUALLY put on the air. One small local SQLite file per
installation; nothing here calls a model or Music Assistant.

Five things are kept apart, because each answers a different question:

    sources    the biography passage a story was retold from (provider,
               field, reference, passage hash) -- "where did this come from?"
    stories    a prepared spoken story or short fact, checked before air
               -- "what could the DJ say?"
    selections a story CHOSEN for a break, with that break's token and its
               fate: selected -> aired | released -- "what was queued?"
    airings    AUTHORITATIVE confirmed broadcasts only: written when the
               break row itself reaches `completed` (dj_engine._transition,
               airing -> completed at the next real music track), never on
               generation, selection or queueing -- "what was heard?"
    feedback   the owner's vetoes and likes -- "may it air again?"

SELECTION (opportunity-driven, not clock-driven). At a break the memory
offers the best eligible material about the act that just played, the act
coming up, or an act from the last hour, under these rules:

  * one REST PER ACT across stories AND short facts (ACT_REST_MINUTES), and
    never the same act in consecutive breaks -- otherwise one act (say,
    Cold Orchard) can come up three times in half an hour when only stories rest;
  * a story is reusable STORY_REST_DAYS after it last aired (a short fact
    NUGGET_REST_DAYS): intentional reuse, not a one-shot list;
  * no two full stories in consecutive breaks;
  * sombre material (deaths, illness, violence) never enters everyday rotation,
    and neither does a list-shaped telling (a roll call of names: hard to
    follow by ear and where the Lab's speech recognition missed most);
  * vetoed stories never air; a pending selection reserves its story;
  * a story the broadcast guard REFUSED is quarantined, not just released
    (2026-10-24 canary: one story was chosen and refused
    three times in 25 minutes, each time costing a break its story). A guard
    refusal is about authority in THAT break's context -- the guard never
    judges truth -- so it backs off (QUARANTINE_BACKOFF_S), and a story
    refused QUARANTINE_LONG_AFTER times rests QUARANTINE_LONG_DAYS. A story
    whose own facts no longer check out is quarantined as INVALID, with no
    end. Neither is an airing, and nothing is deleted.

THE CANARY ALLOWLIST (Story Host A canary, 2026-11-03). Default-deny: a story
airs only when an `approvals` row says `air` for EXACTLY its current telling
(the row carries the telling's sha256; a re-prepared or edited telling loses
its approval). No approvals -> no story, the existing path hosts every break.
Approvals come from a verified editorial ledger (record_approval); nothing
here invents one. A `veto` in the ledger also sets the story's status, so it
stays out even if the allowlist is later lifted. The allowlist never
overrides anything else: a quarantined, resting or sombre story stays out.

WHAT AN APPROVAL MAY OVERRIDE (featured stories, 2026-11-04). An `air`
approval is a reviewer's judgement that THIS telling is worth hearing, so
it lifts the two subjective holds that only guess at that judgement --
`list_shaped` and the MIN_QUALITY rank (APPROVAL_LIFTS). It lifts nothing
about truth or safety: sombre, vetoed, retired, quarantined (the guard's
refusals and INVALID), resting, reserved, the act rest and the daily limit
all still apply, and the broadcast guard and the integrity check against
the cited passage still run on every assembled break.

A CORRECTION (correct_telling) replaces one stored telling with a reviewed
text and keeps the old one in `corrections`; it is how a ledger fixes a
telling that overstates its source. The approval then binds to the
corrected text's hash, and the corpus fingerprint moves with it.

IMPORTED STORIES (2026-11-15). Preparation retells artist biographies with
the writer model. A story a reviewer curated from Music Assistant -- an
ALBUM's own description, or an ARTIST's -- enters through a reviewed ledger
alone (insert_reviewed_story, from story_ledger's `insert` rows), never
through preparation, and differs in four ways:

  * its source row says so: `source_kind` 'album' (with the album's title,
    and MusicBrainz id when known) or 'artist', the MA ref, the exact cited
    passage and support sentences, and `document_sha256` -- the fingerprint
    of the whole description the passage was cut from. Source rows are
    never edited;
  * its id is a prefix by source kind (IMPORTED_STORY_PREFIX: `sa:` album,
    `sr:` artist) + a hash of act, (album,) and telling (imported_story_id):
    stable, and never equal to a prepared `st:` id. A track description is
    the next kind: a prefix and a field, nothing else;
  * it is `origin` 'imported' and airs only under an `air` approval, even
    if ALLOWLIST_REQUIRED is ever lifted for prepared stories;
  * its approval binds the exact SOURCE as well as the exact telling
    (approvals.source_sha256 = source_sha256 of the stored source;
    binds_source): a changed passage, support, album or ref drops the
    approval, silently carrying nothing. The corpus fingerprint carries the
    source hash too.

Every column this added (_ADDED_COLUMNS) defaults to what an older row
already is -- an artist biography, prepared here, no source binding -- so
an existing store's approvals, selection and fingerprint are unchanged.

WHY A STORY WAS NOT OFFERED. candidates(explain=[...]) appends one reason
code per rejected act or story (REASONS), so a break with no story can say
whether there was nothing to say or a rule said no.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Iterable

STORY_REST_DAYS = 30
NUGGET_REST_DAYS = 10
ACT_REST_MINUTES = 90
RECENT_MINUTES = 60
STORY_MIN_GAP_BREAKS = 1
#: The kinds the station AIRS from this memory (Story Host A, 2026-11-03):
#: prepared STORIES only. NUGGETs (short facts) stay in the memory --
#: prepared, counted, selectable again by widening this -- but a break with
#: no story is an ordinary break, never a fact read aloud: the owner's goal
#: is one grounded story every few songs, not metadata at every boundary
#: (Editorial V2's a363c12 drew the same line). Not a setting: the rollout
#: gate (dj.stories_rollout) is the one switch, and it covers this.
ON_AIR_KINDS: tuple[str, ...] = ("story",)
#: below this the existing path hosts instead: a dull or list-shaped item
#: (story_prep.record's quality) is worse radio than no story at all
MIN_QUALITY = 0.4
#: a selection with no outcome after this long is treated as released
SELECTION_TTL_S = 3 * 3600
#: a CONTEXT refusal (the broadcast guard, for this break): 6 h, then 24 h
QUARANTINE_BACKOFF_S = (6 * 3600, 24 * 3600)
#: refused this often within QUARANTINE_LONG_DAYS: rests that long (it is
#: probably never allowed on this station as told; re-preparing re-tells it)
QUARANTINE_LONG_AFTER = 3
QUARANTINE_LONG_DAYS = 30
SCOPE_CONTEXT, SCOPE_INVALID = "context", "invalid"
#: Default-deny for the first canary: only an approved telling airs.
#: Not a setting, like ON_AIR_KINDS: lifting it is a code change, reviewed.
ALLOWLIST_REQUIRED = True
#: editorial ledger verdicts; only `air` makes a story eligible
VERDICTS = ("air", "revise", "withhold", "veto")
#: the holds an `air` approval of the exact telling lifts: subjective guesses
#: at whether a story is worth hearing. Never sombre (or anything else).
APPROVAL_LIFTS = ("editorial_list_shaped", "editorial_quality")
#: the reason codes candidates(explain=...) reports
REASONS = (
    "no_story_for_act",      # the act has no stored item at all
    "act_rested",            # the act aired or was chosen within ACT_REST_MINUTES
    "act_last_break",        # the act the previous break talked about
    "story_gap",             # a story may not follow a story (STORY_MIN_GAP_BREAKS)
    "daily_limit",           # the day's story limit is reached
    "kind_not_on_air",       # a NUGGET (ON_AIR_KINDS is stories only)
    "nugget_earlier",        # a bare fact about an act from earlier
    "vetoed", "retired",     # the owner's (or the ledger's) feedback
    "editorial_sombre", "editorial_list_shaped", "editorial_quality",
    "not_approved",          # no `air` approval for this exact telling
    "quarantined",           # refused by the guard or invalid
    "reserved",              # chosen for another pending break
    "story_rest",            # aired within STORY_REST_DAYS (already used)
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    source_id     INTEGER PRIMARY KEY,
    artist        TEXT NOT NULL, artist_norm TEXT NOT NULL, artist_mbid TEXT,
    provider      TEXT NOT NULL, field TEXT, ref TEXT,
    passage       TEXT NOT NULL, passage_hash TEXT NOT NULL UNIQUE,
    support       TEXT,                          -- bio sentences behind a fuller name
    fetched_at    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS stories (
    story_id      TEXT PRIMARY KEY,
    source_id     INTEGER REFERENCES sources(source_id),
    artist        TEXT NOT NULL, artist_norm TEXT NOT NULL,
    kind          TEXT NOT NULL,                 -- story | nugget
    setup TEXT, telling TEXT NOT NULL, payoff TEXT,
    proposed_setup TEXT, proposed_payoff TEXT,   -- the model's framing, as proposed
    sentences     TEXT, hook TEXT, surprise INTEGER, quality REAL,
    sombre        INTEGER NOT NULL DEFAULT 0, list_shaped INTEGER NOT NULL DEFAULT 0,
    checks        TEXT, model TEXT,
    status        TEXT NOT NULL DEFAULT 'ready', -- ready | vetoed | retired
    created_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS stories_artist ON stories(artist_norm, status);
CREATE TABLE IF NOT EXISTS selections (
    selection_id  INTEGER PRIMARY KEY,
    story_id      TEXT NOT NULL, break_token TEXT NOT NULL UNIQUE,
    artist_norm   TEXT NOT NULL, kind TEXT NOT NULL, about TEXT,
    selected_at   REAL NOT NULL,
    state         TEXT NOT NULL DEFAULT 'selected', -- selected | aired | released
    resolved_at   REAL, outcome TEXT
);
CREATE INDEX IF NOT EXISTS selections_at ON selections(selected_at);
CREATE TABLE IF NOT EXISTS airings (
    story_id      TEXT NOT NULL, break_token TEXT NOT NULL UNIQUE,
    artist_norm   TEXT NOT NULL, kind TEXT NOT NULL,
    aired_at      REAL NOT NULL, evidence TEXT
);
CREATE INDEX IF NOT EXISTS airings_at ON airings(aired_at);
CREATE TABLE IF NOT EXISTS quarantine (
    story_id    TEXT PRIMARY KEY,
    scope       TEXT NOT NULL,                 -- context | invalid
    category    TEXT NOT NULL,                 -- the guard's (or the check's) own code
    rejections  INTEGER NOT NULL DEFAULT 0,
    first_at    REAL NOT NULL, last_at REAL NOT NULL,
    until       REAL,                          -- NULL: no end (invalid)
    last_token  TEXT
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
-- a stored story's selection flags as they were before a re-derivation
CREATE TABLE IF NOT EXISTS flag_changes (
    story_id TEXT NOT NULL, rev TEXT NOT NULL,
    sombre_was INTEGER, list_shaped_was INTEGER, quality_was REAL,
    sombre INTEGER, list_shaped INTEGER, quality REAL, at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS feedback (
    story_id TEXT NOT NULL, verdict TEXT NOT NULL, note TEXT, at REAL NOT NULL
);
-- the editorial ledger's verdict on ONE exact telling (record_approval)
CREATE TABLE IF NOT EXISTS approvals (
    story_id TEXT PRIMARY KEY, verdict TEXT NOT NULL,
    telling_sha256 TEXT NOT NULL, ledger TEXT NOT NULL, note TEXT,
    at REAL NOT NULL
);
-- a stored telling replaced by a ledger's reviewed text (correct_telling);
-- the old text is kept, nothing is deleted
CREATE TABLE IF NOT EXISTS corrections (
    story_id TEXT NOT NULL, ledger TEXT NOT NULL,
    telling_was TEXT NOT NULL, telling_was_sha256 TEXT NOT NULL,
    telling_sha256 TEXT NOT NULL, note TEXT, at REAL NOT NULL
);
-- every ledger applied (story_ledger.apply): its document hash, the corpus
-- before and after, and who authorised it, as the ledger states it
CREATE TABLE IF NOT EXISTS ledger_imports (
    ledger TEXT NOT NULL, document_sha256 TEXT NOT NULL,
    corpus_before TEXT NOT NULL, corpus_after TEXT NOT NULL,
    authorization TEXT, applied INTEGER NOT NULL, corrected INTEGER NOT NULL,
    at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS prep_log (
    artist_norm TEXT PRIMARY KEY, artist TEXT, bio_hash TEXT,
    prepared_at REAL, proposed INTEGER, kept INTEGER, outcome TEXT,
    next_chunk INTEGER NOT NULL DEFAULT 0,     -- where a partial pass resumes
    failures INTEGER NOT NULL DEFAULT 0        -- failed calls on that window
);
"""
#: Columns added to a table after it first shipped. An older file gains them
#: on open, and so does a new one: SCHEMA above stays the original DDL, so
#: every file -- new or migrated -- has the same layout by one path. Each
#: default describes an existing row exactly.
_ADDED_COLUMNS = (
    ("prep_log", "next_chunk", "INTEGER NOT NULL DEFAULT 0"),  # where a partial
    ("prep_log", "failures", "INTEGER NOT NULL DEFAULT 0"),    # pass resumes
    # album-source stories (2026-11-15): where a source passage came from
    ("sources", "source_kind", "TEXT NOT NULL DEFAULT 'artist'"),  # artist | album
    ("sources", "album", "TEXT NOT NULL DEFAULT ''"),          # the album's title
    ("sources", "album_mbid", "TEXT NOT NULL DEFAULT ''"),     # MusicBrainz id, if known
    ("sources", "document_sha256", "TEXT NOT NULL DEFAULT ''"),  # the whole field cut from
    ("stories", "origin", "TEXT NOT NULL DEFAULT 'prepared'"),  # prepared | imported
    ("approvals", "source_sha256", "TEXT"),                    # NULL: telling-bound only
    ("ledger_imports", "inserted", "INTEGER NOT NULL DEFAULT 0"),
)
#: prep_log outcomes after which an artist's biography counts as prepared
COMPLETE_OUTCOMES = ("prepared", "unchanged", "seeded", "no_biography")
#: sources.source_kind: an act's biography (preparation, or a reviewed
#: ledger insert) or one album's own description (a reviewed insert only)
SOURCE_ARTIST, SOURCE_ALBUM = "artist", "album"
#: stories.origin
ORIGIN_PREPARED, ORIGIN_IMPORTED = "prepared", "imported"
#: the id prefix of a story a reviewed ledger inserts, by source kind (a
#: prepared story's is "st:")
IMPORTED_STORY_PREFIX = {SOURCE_ARTIST: "sr:", SOURCE_ALBUM: "sa:"}
ALBUM_STORY_PREFIX = IMPORTED_STORY_PREFIX[SOURCE_ALBUM]
#: what source_sha256 covers: every field of a source's provenance and text
SOURCE_HASH_FIELDS = ("kind", "provider", "field", "ref", "artist", "artist_mbid",
                      "album", "album_mbid", "document_sha256", "passage", "support")


def norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()
                  .replace("’", "'")).strip()


def telling_sha256(telling: str) -> str:
    """The identity an approval binds to: the exact stored telling, UTF-8."""
    return hashlib.sha256(str(telling or "").encode("utf-8")).hexdigest()


def source_sha256(source: dict[str, Any]) -> str:
    """The identity an album-source approval also binds to: sha256 of the
    canonical JSON of the source's SOURCE_HASH_FIELDS, exactly as stored."""
    doc = {k: str(source.get(k) or "") for k in SOURCE_HASH_FIELDS}
    return hashlib.sha256(json.dumps(doc, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def stored_source_sha256(row: Any) -> str:
    """source_sha256 of a `sources` row (or a joined row carrying its columns)."""
    return source_sha256({"kind": row["source_kind"], "provider": row["provider"],
                          "field": row["field"], "ref": row["ref"],
                          "artist": row["artist"], "artist_mbid": row["artist_mbid"],
                          "album": row["album"], "album_mbid": row["album_mbid"],
                          "document_sha256": row["document_sha256"],
                          "passage": row["passage"], "support": row["support"]})


def imported_story_id(kind: str, artist: str, album: str, telling: str) -> str:
    """The stable id of an imported story: its source kind, act, album (an
    album source) and telling, case and punctuation aside. Never equal to a
    prepared story's `st:` id, nor to another kind's."""
    key = (f"album|{norm(artist)}|{norm(album)}|{norm(telling)}" if kind == SOURCE_ALBUM
           else f"{kind}|{norm(artist)}|{norm(telling)}")
    return IMPORTED_STORY_PREFIX[kind] + hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


def album_story_id(artist: str, album: str, telling: str) -> str:
    return imported_story_id(SOURCE_ALBUM, artist, album, telling)


def binds_source(row: Any) -> bool:
    """Do this story's approvals bind its source as well as its telling? An
    imported story's do (any source kind). `row`: a stories row joined to
    its source, carrying `origin` and `source_kind`; empty means no source."""
    if not row:
        return False
    return row["origin"] == ORIGIN_IMPORTED or row["source_kind"] == SOURCE_ALBUM


def corpus_line(story_id: str, telling: str, source_hash: str | None = None) -> str:
    """One story's line in the corpus fingerprint: its id and telling hash,
    plus its source hash for an album-source story (a prepared story's line
    is what it always was)."""
    tail = f"\t{source_hash}" if source_hash else ""
    return f"{story_id}\t{telling_sha256(telling)}{tail}\n"


def fingerprint_of(lines: dict[str, str], kinds: Iterable[str]) -> dict[str, Any]:
    """The corpus fingerprint of {story_id: corpus_line}: sha256 over the
    lines in story_id order, with the count."""
    body = "".join(lines[k] for k in sorted(lines))
    return {"count": len(lines), "kinds": list(kinds),
            "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest()}


class DJMemory:
    def __init__(self, path: str | Path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._c = sqlite3.connect(self.path, timeout=10)
        self._c.row_factory = sqlite3.Row
        self._c.executescript(SCHEMA)
        for table, col, ddl in _ADDED_COLUMNS:
            cols = {r[1] for r in self._c.execute(f"PRAGMA table_info({table})")}
            if col in cols:
                continue
            try:
                self._c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
            except sqlite3.OperationalError as exc:
                # another process opening the same file added it first
                if "duplicate column" not in str(exc).lower():
                    raise
        self._c.commit()

    def close(self) -> None:
        self._c.close()

    # --- preparation ---------------------------------------------------------
    def add_story(self, record: dict[str, Any], *, model: str = "",
                  now: float | None = None) -> bool:
        """Store one ACCEPTED story_prep record with its source passage.
        False when the same telling for the same act is already here."""
        if not record.get("ok"):
            return False
        now = float(now if now is not None else time.time())
        src = record.get("source_text") or ""
        ph = record.get("passage_hash") or ""
        self._c.execute(
            "INSERT OR IGNORE INTO sources (artist, artist_norm, artist_mbid, "
            "provider, field, ref, passage, passage_hash, support, fetched_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (record["artist"], norm(record["artist"]),
             record.get("artist_mbid") or "", record.get("source_provider") or
             "music_assistant", record.get("source_field") or "",
             record.get("source_ref") or "", src, ph,
             record.get("support_text") or "", now))
        sid = self._c.execute("SELECT source_id FROM sources WHERE "
                              "passage_hash=?", (ph,)).fetchone()[0]
        if record.get("support_text"):
            # one passage, several tellings: keep every sentence any of them
            # needed for a fuller name
            row = self._c.execute("SELECT support FROM sources WHERE "
                                  "source_id=?", (sid,)).fetchone()
            have = row[0] or ""
            extra = [x for x in [record["support_text"]] if x not in have]
            if extra:
                self._c.execute("UPDATE sources SET support=? WHERE "
                                "source_id=?", (" ".join([have] + extra)
                                                .strip(), sid))
        cur = self._c.execute(
            "INSERT OR IGNORE INTO stories (story_id, source_id, artist, "
            "artist_norm, kind, setup, telling, payoff, proposed_setup, "
            "proposed_payoff, sentences, hook, surprise, quality, sombre, "
            "list_shaped, checks, model, created_at) VALUES "
            "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (record["story_id"], sid, record["artist"], norm(record["artist"]),
             record["kind"], record.get("setup") or "", record["telling"],
             record.get("payoff") or "", record.get("proposed_setup") or "",
             record.get("proposed_payoff") or "",
             json.dumps(record.get("sentences") or []), record.get("hook") or "",
             int(record.get("surprise") or 3),
             float(record.get("quality", 0.5)), int(bool(record.get("sombre"))),
             int(bool(record.get("list_shaped"))),
             json.dumps({"framing_dropped": record.get("framing_dropped") or [],
                         "notes": record.get("notes") or []}), model, now))
        self._c.commit()
        return cur.rowcount == 1

    def insert_reviewed_story(self, story: dict[str, Any], source: dict[str, Any], *,
                              ledger: str, now: float | None = None,
                              commit: bool = True) -> str | None:
        """Store ONE story a reviewed ledger inserts, with its exact source.
        None when stored; otherwise why not, and nothing changes: 'no_ledger',
        'unsupported_source_kind' (album or artist only), 'bad_source' (an
        album source without its album, an artist source with one),
        'bad_story_id' (not imported_story_id of its kind, act, album and
        telling), 'story_exists', 'source_conflict' (a stored source with
        this key and other content).

        `story`: story_id, artist, kind, telling, sentences, hook, surprise,
        sombre, list_shaped, quality. `source`: the SOURCE_HASH_FIELDS (`kind`
        'album' or 'artist'). Whether the telling is TRUE to its source is the caller's
        check (story_ledger runs the station's own); this only makes the
        insert exact and traceable. It never makes a story airable: that
        takes an `air` approval bound to this telling and this source."""
        if not str(ledger or "").strip():
            return "no_ledger"
        kind = source.get("kind")
        if kind not in IMPORTED_STORY_PREFIX:
            return "unsupported_source_kind"
        if bool(str(source.get("album") or "").strip()) != (kind == SOURCE_ALBUM):
            return "bad_source"
        sid, artist, telling = story["story_id"], story["artist"], story["telling"]
        if sid != imported_story_id(kind, artist, source.get("album") or "", telling):
            return "bad_story_id"
        if self._c.execute("SELECT 1 FROM stories WHERE story_id=?", (sid,)).fetchone():
            return "story_exists"
        now = float(now if now is not None else time.time())
        sh = source_sha256(source)
        key = sh[:16]                   # its own key space: never a passage's hash
        row = self._c.execute("SELECT * FROM sources WHERE passage_hash=?", (key,)).fetchone()
        if row is not None:
            if stored_source_sha256(row) != sh:
                return "source_conflict"
            src_id = row["source_id"]
        else:
            src_id = self._c.execute(
                "INSERT INTO sources (artist, artist_norm, artist_mbid, provider, field, "
                "ref, passage, passage_hash, support, fetched_at, source_kind, album, "
                "album_mbid, document_sha256) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (artist, norm(artist), source.get("artist_mbid") or "",
                 source.get("provider") or "", source.get("field") or "",
                 source.get("ref") or "", source.get("passage") or "", key,
                 source.get("support") or "", now, kind,
                 source.get("album") or "", source.get("album_mbid") or "",
                 source.get("document_sha256") or "")).lastrowid
        self._c.execute(
            "INSERT INTO stories (story_id, source_id, artist, artist_norm, kind, setup, "
            "telling, payoff, proposed_setup, proposed_payoff, sentences, hook, surprise, "
            "quality, sombre, list_shaped, checks, model, created_at, origin) VALUES "
            "(?,?,?,?,?,'',?,'','','',?,?,?,?,?,?,?,'',?,?)",
            (sid, src_id, artist, norm(artist), story["kind"], telling,
             json.dumps(list(story.get("sentences") or [])), str(story.get("hook") or ""),
             int(story.get("surprise") or 3), float(story["quality"]),
             int(bool(story["sombre"])), int(bool(story["list_shaped"])),
             json.dumps({"imported": str(ledger)[:120], "source_sha256": sh}),
             now, ORIGIN_IMPORTED))
        if commit:
            self._c.commit()
        return None

    def refresh_flags(self, rev: str,
                      derive: Callable[[dict[str, Any]], dict[str, Any]],
                      now: float | None = None) -> int:
        """Re-derive every stored story's selection flags (sombre,
        list_shaped, quality) with `derive` once per rules revision `rev`;
        the number changed. Each change keeps its previous values in
        `flag_changes`. Stories, sources, selections and airings are
        untouched."""
        row = self._c.execute("SELECT value FROM meta WHERE key='flags_rev'"
                              ).fetchone()
        if row and row[0] == rev:
            return 0
        now = float(now if now is not None else time.time())
        changed = 0
        try:
            for r in self._c.execute("SELECT story_id, kind, setup, telling, payoff, "
                                     "surprise, sombre, list_shaped, quality FROM "
                                     "stories").fetchall():
                new = derive(dict(r))
                vals = (int(bool(new["sombre"])), int(bool(new["list_shaped"])),
                        float(new["quality"]))
                if vals == (r["sombre"], r["list_shaped"], r["quality"]):
                    continue
                self._c.execute("INSERT INTO flag_changes VALUES (?,?,?,?,?,?,?,?,?)",
                                (r["story_id"], rev, r["sombre"], r["list_shaped"],
                                 r["quality"], *vals, now))
                self._c.execute("UPDATE stories SET sombre=?, list_shaped=?, quality=? "
                                "WHERE story_id=?", (*vals, r["story_id"]))
                changed += 1
            self._c.execute("INSERT OR REPLACE INTO meta (key, value) VALUES "
                            "('flags_rev', ?)", (rev,))
        except Exception:
            self._c.rollback()                 # all or nothing
            raise
        self._c.commit()
        return changed

    def note_prepared(self, artist: str, bio_hash: str, proposed: int,
                      kept: int, outcome: str, now: float | None = None,
                      next_chunk: int = 0, failures: int = 0) -> None:
        self._c.execute(
            "INSERT OR REPLACE INTO prep_log (artist_norm, artist, bio_hash, "
            "prepared_at, proposed, kept, outcome, next_chunk, failures) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (norm(artist), artist, bio_hash, float(now or time.time()),
             proposed, kept, outcome, int(next_chunk), int(failures)))
        self._c.commit()

    def prep_state(self, artist: str) -> dict[str, Any] | None:
        row = self._c.execute("SELECT * FROM prep_log WHERE artist_norm=?",
                              (norm(artist),)).fetchone()
        return dict(row) if row else None

    def prepared_hash(self, artist: str) -> str | None:
        """The biography hash of the last COMPLETE preparation (a partial
        pass does not count)."""
        st = self.prep_state(artist)
        return st["bio_hash"] if st and st["outcome"] in COMPLETE_OUTCOMES \
            else None

    def last_prep_at(self) -> float:
        row = self._c.execute("SELECT MAX(prepared_at) FROM prep_log").fetchone()
        return float(row[0] or 0.0)

    # --- owner feedback --------------------------------------------------------
    def feedback(self, story_id: str, verdict: str, note: str = "",
                 now: float | None = None, commit: bool = True) -> bool:
        """'veto' (never again), 'retire' (done with it), 'like' (keep)."""
        if verdict not in ("veto", "retire", "like"):
            raise ValueError(verdict)
        hit = self._c.execute("SELECT 1 FROM stories WHERE story_id=?",
                              (story_id,)).fetchone()
        if not hit:
            return False
        self._c.execute("INSERT INTO feedback (story_id, verdict, note, at) "
                        "VALUES (?,?,?,?)",
                        (story_id, verdict, note[:200], float(now or time.time())))
        if verdict in ("veto", "retire"):
            status = "vetoed" if verdict == "veto" else "retired"
            self._c.execute("UPDATE stories SET status=? WHERE story_id=?",
                            (status, story_id))
        if commit:
            self._c.commit()
        return True

    # --- the editorial ledger (canary allowlist) -------------------------------
    def corpus_lines(self, kinds: Iterable[str] = ("story",)) -> dict[str, str]:
        """{story_id: corpus_line} for every story of `kinds` (any status)."""
        ks = tuple(kinds)
        rows = self._c.execute(
            f"SELECT st.story_id AS story_id, st.telling AS telling, st.origin AS origin, "
            f"so.* FROM stories st LEFT JOIN sources so ON so.source_id = st.source_id "
            f"WHERE st.kind IN ({','.join('?' * len(ks))})", ks).fetchall()
        return {r["story_id"]: corpus_line(
            r["story_id"], r["telling"],
            stored_source_sha256(r) if binds_source(r) else None)
            for r in rows}

    def corpus_fingerprint(self, kinds: Iterable[str] = ("story",)) -> dict[str, Any]:
        """The identity of the stored corpus a ledger was reviewed against:
        sha256 over the sorted `story_id<TAB>telling_sha256` lines of every
        story of `kinds` (any status), with the count. An imported story's
        line also carries its source hash (corpus_line)."""
        return fingerprint_of(self.corpus_lines(kinds), kinds)

    def _story_source(self, story_id: str) -> sqlite3.Row | None:
        return self._c.execute(
            "SELECT st.telling AS telling, st.origin AS origin, so.* FROM stories st "
            "LEFT JOIN sources so ON so.source_id = st.source_id WHERE st.story_id=?",
            (story_id,)).fetchone()

    def record_approval(self, story_id: str, verdict: str, telling_hash: str,
                        ledger: str, note: str = "",
                        now: float | None = None,
                        commit: bool = True,
                        source_hash: str | None = None) -> str | None:
        """Record the ledger's verdict on one story. None when recorded;
        otherwise why not ('unknown_story', 'telling_changed',
        'bad_verdict', 'no_ledger', and for an imported story
        'source_hash_required' / 'source_changed') -- a mismatch records
        NOTHING, so an approval can never attach to a telling nobody
        reviewed. An imported story's approval also binds its exact source
        (`source_hash`, which must be the stored source's source_sha256). A
        `veto` also vetoes the story itself (feedback)."""
        if verdict not in VERDICTS:
            return "bad_verdict"
        if not str(ledger or "").strip():
            return "no_ledger"
        row = self._story_source(story_id)
        if row is None:
            return "unknown_story"
        if telling_sha256(row["telling"]) != str(telling_hash or "").lower():
            return "telling_changed"
        bound = None
        if binds_source(row):
            if not source_hash:
                return "source_hash_required"
            bound = stored_source_sha256(row)
            if bound != str(source_hash).lower():
                return "source_changed"
        now = float(now if now is not None else time.time())
        self._c.execute("INSERT OR REPLACE INTO approvals (story_id, verdict, "
                        "telling_sha256, ledger, note, at, source_sha256) VALUES "
                        "(?,?,?,?,?,?,?)",
                        (story_id, verdict, telling_sha256(row["telling"]),
                         str(ledger)[:120], str(note or "")[:200], now, bound))
        if verdict == "veto":
            self.feedback(story_id, "veto", f"ledger {ledger}", now=now,
                          commit=False)
        if commit:
            self._c.commit()
        return None

    def approved_ids(self) -> set[str]:
        """Stories approved to air AS THEY ARE STORED NOW: an `air` verdict
        whose hash still matches the telling -- and, for an imported story
        (or any approval that bound a source), whose source hash still
        matches the stored source."""
        out: set[str] = set()
        for r in self._c.execute(
                "SELECT a.story_id AS story_id, a.telling_sha256 AS approved_telling, "
                "a.source_sha256 AS approved_source, s.telling AS telling, "
                "s.origin AS origin, so.* "
                "FROM approvals a JOIN stories s USING (story_id) LEFT JOIN sources so "
                "ON so.source_id = s.source_id WHERE a.verdict='air'"):
            if telling_sha256(r["telling"]) != r["approved_telling"]:
                continue
            if r["approved_source"] is not None or binds_source(r):
                if r["source_id"] is None or not r["approved_source"] or \
                        stored_source_sha256(r) != r["approved_source"]:
                    continue
            out.add(r["story_id"])
        return out

    def correct_telling(self, story_id: str, from_sha256: str, telling: str,
                        ledger: str, note: str = "", now: float | None = None,
                        commit: bool = True) -> str | None:
        """Replace ONE stored telling with a reviewed text. None when done;
        otherwise why not ('unknown_story', 'telling_changed' -- the stored
        telling is not the one reviewed --, 'empty', 'unchanged',
        'no_ledger'), and nothing changes. The old text is kept in
        `corrections`. Whether the new text is TRUE to its source is the
        caller's check (story_ledger runs story_prep's); this only makes the
        replacement exact and traceable."""
        if not str(ledger or "").strip():
            return "no_ledger"
        new = str(telling or "").strip()
        if not new:
            return "empty"
        row = self._c.execute("SELECT telling FROM stories WHERE story_id=?",
                              (story_id,)).fetchone()
        if row is None:
            return "unknown_story"
        was = row[0]
        if telling_sha256(was) != str(from_sha256 or "").lower():
            return "telling_changed"
        if new == was:
            return "unchanged"
        now = float(now if now is not None else time.time())
        self._c.execute("INSERT INTO corrections (story_id, ledger, telling_was, "
                        "telling_was_sha256, telling_sha256, note, at) VALUES "
                        "(?,?,?,?,?,?,?)",
                        (story_id, str(ledger)[:120], was, telling_sha256(was),
                         telling_sha256(new), str(note or "")[:300], now))
        self._c.execute("UPDATE stories SET telling=? WHERE story_id=?",
                        (new, story_id))
        if commit:
            self._c.commit()
        return None

    def corrected_from(self, story_id: str) -> str | None:
        """The sha256 of the telling a correction replaced to give the
        CURRENT stored telling, or None when the current text is not a
        correction."""
        row = self._c.execute("SELECT telling FROM stories WHERE story_id=?",
                              (story_id,)).fetchone()
        if row is None:
            return None
        hit = self._c.execute(
            "SELECT telling_was_sha256 FROM corrections WHERE story_id=? AND "
            "telling_sha256=? ORDER BY at DESC LIMIT 1",
            (story_id, telling_sha256(row[0]))).fetchone()
        return hit[0] if hit else None

    def note_ledger(self, ledger: str, document_sha256: str,
                    corpus_before: str, corpus_after: str,
                    authorization: Any, applied: int, corrected: int,
                    now: float | None = None, inserted: int = 0) -> None:
        self._c.execute(
            "INSERT INTO ledger_imports (ledger, document_sha256, corpus_before, "
            "corpus_after, authorization, applied, corrected, at, inserted) VALUES "
            "(?,?,?,?,?,?,?,?,?)",
            (str(ledger)[:120], document_sha256, corpus_before, corpus_after,
             json.dumps(authorization, sort_keys=True)[:4000]
             if authorization is not None else None, int(applied),
             int(corrected), float(now if now is not None else time.time()),
             int(inserted)))
        self._c.commit()

    def ledger_imports(self, limit: int = 10) -> list[dict[str, Any]]:
        return [dict(r) for r in self._c.execute(
            "SELECT * FROM ledger_imports ORDER BY at DESC LIMIT ?", (limit,))]

    def stories_since(self, since: float) -> int:
        """Full stories aired or chosen (pending) since `since`: what the
        daily limit counts. A released selection does not count."""
        aired = self._c.execute("SELECT COUNT(*) FROM airings WHERE kind='story' "
                                "AND aired_at >= ?", (since,)).fetchone()[0]
        pending = self._c.execute("SELECT COUNT(*) FROM selections WHERE "
                                  "kind='story' AND state='selected' AND "
                                  "selected_at >= ?", (since,)).fetchone()[0]
        return int(aired) + int(pending)

    # --- the broadcast lifecycle -----------------------------------------------
    def reserve(self, story: dict[str, Any], break_token: str,
                now: float | None = None) -> bool:
        """The story was CHOSEN for this break. Not an airing."""
        cur = self._c.execute(
            "INSERT OR IGNORE INTO selections (story_id, break_token, "
            "artist_norm, kind, about, selected_at) VALUES (?,?,?,?,?,?)",
            (story["story_id"], break_token, norm(story["artist"]),
             story["kind"], story.get("about"), float(now or time.time())))
        self._c.commit()
        return cur.rowcount == 1

    def confirm_aired(self, break_token: str, now: float | None = None,
                      evidence: str = "completed") -> bool:
        """The break row reached `completed` (airing -> completed at the next
        real music track): the only authoritative 'it was heard'."""
        row = self._c.execute("SELECT * FROM selections WHERE break_token=?",
                              (break_token,)).fetchone()
        if row is None or row["state"] != "selected":
            return False              # unknown, already aired, or released
        now = float(now or time.time())
        self._c.execute("INSERT OR IGNORE INTO airings (story_id, break_token, "
                        "artist_norm, kind, aired_at, evidence) VALUES "
                        "(?,?,?,?,?,?)", (row["story_id"], break_token,
                                          row["artist_norm"], row["kind"], now,
                                          evidence))
        self._c.execute("UPDATE selections SET state='aired', resolved_at=?, "
                        "outcome=? WHERE break_token=?",
                        (now, evidence, break_token))
        self._c.commit()
        return True

    def release(self, break_token: str, outcome: str,
                now: float | None = None) -> bool:
        """The break never aired (revoked, failed, missed): the story is
        free again, and nothing counts as heard."""
        cur = self._c.execute(
            "UPDATE selections SET state='released', resolved_at=?, outcome=? "
            "WHERE break_token=? AND state='selected'",
            (float(now or time.time()), outcome, break_token))
        self._c.commit()
        return cur.rowcount == 1

    def quarantine(self, story_id: str, category: str, *, scope: str = SCOPE_CONTEXT,
                   break_token: str = "", now: float | None = None) -> dict[str, Any]:
        """Hold a refused story out of selection. Context refusals back off
        and escalate; an invalid story stays out until a person (or a fresh
        preparation) says otherwise. Returns the quarantine row."""
        now = float(now if now is not None else time.time())
        row = self._c.execute("SELECT * FROM quarantine WHERE story_id=?",
                              (story_id,)).fetchone()
        n = 1
        if row is not None and now - float(row["first_at"]) <= QUARANTINE_LONG_DAYS * 86400:
            n = int(row["rejections"]) + 1
        first = float(row["first_at"]) if row is not None and n > 1 else now
        if scope == SCOPE_INVALID or (row is not None and row["scope"] == SCOPE_INVALID):
            scope, until = SCOPE_INVALID, None
        elif n >= QUARANTINE_LONG_AFTER:
            until = now + QUARANTINE_LONG_DAYS * 86400
        else:
            until = now + QUARANTINE_BACKOFF_S[min(n, len(QUARANTINE_BACKOFF_S)) - 1]
        self._c.execute(
            "INSERT OR REPLACE INTO quarantine (story_id, scope, category, rejections, "
            "first_at, last_at, until, last_token) VALUES (?,?,?,?,?,?,?,?)",
            (story_id, scope, str(category or "rejected")[:80], n, first, now, until,
             break_token))
        self._c.commit()
        return dict(self._c.execute("SELECT * FROM quarantine WHERE story_id=?",
                                    (story_id,)).fetchone())

    def quarantined_ids(self, now: float | None = None) -> set[str]:
        now = float(now if now is not None else time.time())
        return {r[0] for r in self._c.execute(
            "SELECT story_id FROM quarantine WHERE until IS NULL OR until > ?", (now,))}

    def quarantine_rows(self, limit: int = 20) -> list[dict[str, Any]]:
        return [dict(r) for r in self._c.execute(
            "SELECT q.*, s.artist, s.kind FROM quarantine q LEFT JOIN stories s "
            "USING (story_id) ORDER BY last_at DESC LIMIT ?", (limit,))]

    def eligible_count(self, now: float | None = None) -> int:
        """Airable items not resting from an airing and not quarantined:
        what selection could still offer (any act, any break)."""
        now = float(now if now is not None else time.time())
        held = self.quarantined_ids(now)
        last_aired = {r[0]: r[1] for r in self._c.execute(
            "SELECT story_id, MAX(aired_at) FROM airings GROUP BY story_id")}
        n = 0
        for sid, kind in self._c.execute(
                "SELECT story_id, kind FROM stories WHERE status='ready' AND sombre=0 "
                "AND list_shaped=0 AND quality >= ?", (MIN_QUALITY,)):
            if sid in held:
                continue
            at = last_aired.get(sid)
            rest = STORY_REST_DAYS if kind == "story" else NUGGET_REST_DAYS
            if at is None or now - at >= rest * 86400:
                n += 1
        return n

    def pending_tokens(self) -> list[str]:
        """Break tokens whose story is chosen but not yet resolved."""
        return [r[0] for r in self._c.execute(
            "SELECT break_token FROM selections WHERE state='selected'")]

    # --- reading -----------------------------------------------------------------
    def counts(self) -> dict[str, Any]:
        out = {r["kind"]: r["n"] for r in self._c.execute(
            "SELECT kind, COUNT(*) n FROM stories WHERE status='ready' AND "
            "sombre=0 AND list_shaped=0 AND quality >= ? GROUP BY kind",
            (MIN_QUALITY,))}
        out["below_quality_floor"] = self._c.execute(
            "SELECT COUNT(*) FROM stories WHERE status='ready' AND sombre=0 "
            "AND list_shaped=0 AND quality < ?", (MIN_QUALITY,)).fetchone()[0]
        out["on_air_kinds"] = list(ON_AIR_KINDS)
        out["allowlist_required"] = ALLOWLIST_REQUIRED
        out["approved"] = len(self.approved_ids())
        out["corrected"] = self._c.execute(
            "SELECT COUNT(DISTINCT story_id) FROM corrections").fetchone()[0]
        out["airable"] = self.airable_count()
        out["ledger_verdicts"] = {r[0]: r[1] for r in self._c.execute(
            "SELECT verdict, COUNT(*) FROM approvals GROUP BY verdict")}
        out["sombre_held_back"] = self._c.execute(
            "SELECT COUNT(*) FROM stories WHERE status='ready' AND sombre=1"
        ).fetchone()[0]
        out["list_shaped_held_back"] = self._c.execute(
            "SELECT COUNT(*) FROM stories WHERE status='ready' AND sombre=0 "
            "AND list_shaped=1").fetchone()[0]
        out["artists"] = self._c.execute(
            "SELECT COUNT(DISTINCT artist_norm) FROM stories WHERE "
            "status='ready'").fetchone()[0]
        out["vetoed"] = self._c.execute(
            "SELECT COUNT(*) FROM stories WHERE status='vetoed'").fetchone()[0]
        out["imported"] = self._c.execute(
            "SELECT COUNT(*) FROM stories WHERE origin=?", (ORIGIN_IMPORTED,)).fetchone()[0]
        out["album_source"] = self._c.execute(
            "SELECT COUNT(*) FROM stories st JOIN sources so USING (source_id) WHERE "
            "so.source_kind=?", (SOURCE_ALBUM,)).fetchone()[0]
        out["aired"] = self._c.execute("SELECT COUNT(*) FROM airings"
                                       ).fetchone()[0]
        out["pending_selections"] = self._c.execute(
            "SELECT COUNT(*) FROM selections WHERE state='selected'"
        ).fetchone()[0]
        now = time.time()
        out["quarantined"] = self._c.execute(
            "SELECT COUNT(*) FROM quarantine WHERE scope=? AND until > ?",
            (SCOPE_CONTEXT, now)).fetchone()[0]
        out["invalid"] = self._c.execute(
            "SELECT COUNT(*) FROM quarantine WHERE scope=?", (SCOPE_INVALID,)).fetchone()[0]
        return out

    def recent_airings(self, limit: int = 20) -> list[dict[str, Any]]:
        return [dict(r) for r in self._c.execute(
            "SELECT a.*, s.artist, s.telling FROM airings a JOIN stories s "
            "USING (story_id) ORDER BY aired_at DESC LIMIT ?", (limit,))]

    def _recent_selections(self, now: float, minutes: float
                           ) -> list[sqlite3.Row]:
        return self._c.execute(
            "SELECT * FROM selections WHERE selected_at >= ? AND state != "
            "'released' ORDER BY selected_at DESC",
            (now - minutes * 60,)).fetchall()

    @staticmethod
    def _editorial_hold(list_shaped: Any, quality: Any, approved: bool) -> str | None:
        """The subjective hold on one story, or None: list-shaped, or ranked
        below MIN_QUALITY -- each lifted by an `air` approval of its exact
        telling (APPROVAL_LIFTS). Sombre is not here: nothing lifts it."""
        if list_shaped and not (approved and "editorial_list_shaped" in APPROVAL_LIFTS):
            return "editorial_list_shaped"
        if (quality is None or float(quality) < MIN_QUALITY) and not (
                approved and "editorial_quality" in APPROVAL_LIFTS):
            return "editorial_quality"
        return None

    def airable_count(self, now: float | None = None) -> int:
        """eligible_count narrowed to what may actually be heard: on-air kinds
        and, under the canary allowlist, approved tellings only. (eligible_count
        stays the SUPPLY measure the preparation job's low-inventory rule reads.)"""
        now = float(now if now is not None else time.time())
        approved_air = self.approved_ids()
        approved = approved_air if ALLOWLIST_REQUIRED else None
        held = self.quarantined_ids(now)
        last_aired = {r[0]: r[1] for r in self._c.execute(
            "SELECT story_id, MAX(aired_at) FROM airings GROUP BY story_id")}
        n = 0
        for sid, kind, shaped, quality, origin in self._c.execute(
                "SELECT story_id, kind, list_shaped, quality, origin FROM stories WHERE "
                "status='ready' AND sombre=0"):
            if self._editorial_hold(shaped, quality, sid in approved_air):
                continue
            if kind not in ON_AIR_KINDS or sid in held or (
                    approved is not None and sid not in approved) or (
                    origin != ORIGIN_PREPARED and sid not in approved_air):
                continue
            at = last_aired.get(sid)
            rest = STORY_REST_DAYS if kind == "story" else NUGGET_REST_DAYS
            if at is None or now - at >= rest * 86400:
                n += 1
        return n

    def candidates(self, *, ending_artist: str = "", next_artist: str = "",
                   recent_artists: Iterable[tuple[str, float]] = (),
                   breaks_since_story: int = 99, last_break_act: str = "",
                   now: float | None = None,
                   daily_limit: int | None = None, day_start: float | None = None,
                   explain: list[dict[str, Any]] | None = None
                   ) -> list[dict[str, Any]]:
        """Every eligible item for THIS break, best first (the caller takes
        the first that fits its spoken-time budget).

        `daily_limit` / `day_start`: no full story once `daily_limit` stories
        were aired or chosen since `day_start` (the station's local midnight).
        `explain`: a list to append one {reason, artist, about[, story_id]}
        per rejected act or item (REASONS); the result is unchanged by it."""
        now = float(now if now is not None else time.time())

        def why(reason: str, artist: str = "", about: str = "",
                story_id: str | None = None) -> None:
            if explain is not None:
                row = {"reason": reason, "artist": artist, "about": about}
                if story_id:
                    row["story_id"] = story_id
                explain.append(row)

        # stale pending selections no longer reserve anything
        self._c.execute("UPDATE selections SET state='released', "
                        "outcome='expired', resolved_at=? WHERE state='selected'"
                        " AND selected_at < ?", (now, now - SELECTION_TTL_S))
        self._c.commit()
        last_aired = {r[0]: r[1] for r in self._c.execute(
            "SELECT story_id, MAX(aired_at) FROM airings GROUP BY story_id")}
        pending = {r[0] for r in self._c.execute(
            "SELECT story_id FROM selections WHERE state='selected'")}
        held = self.quarantined_ids(now)        # refused: not offered again yet
        approved_air = self.approved_ids()      # lifts the subjective holds only
        approved = approved_air if ALLOWLIST_REQUIRED else None
        # ONE rest per act, across stories AND short facts, counting both
        # confirmed airings and pending selections
        rested = {r[0] for r in self._c.execute(
            "SELECT artist_norm FROM airings WHERE aired_at >= ?",
            (now - ACT_REST_MINUTES * 60,))}
        rested |= {r["artist_norm"] for r in self._recent_selections(
            now, ACT_REST_MINUTES)}
        last_act = norm(last_break_act)
        sides: list[tuple[str, str]] = []
        for artist, about in ((ending_artist, "ending"), (next_artist, "next")):
            if artist and norm(artist) not in {norm(a) for a, _ in sides}:
                sides.append((artist, about))
        for artist, at in recent_artists:
            if (now - float(at) <= RECENT_MINUTES * 60
                    and norm(artist) not in {norm(a) for a, _ in sides}):
                sides.append((artist, "earlier"))
        story_ok = breaks_since_story >= STORY_MIN_GAP_BREAKS
        if story_ok and daily_limit is not None and day_start is not None and \
                self.stories_since(day_start) >= int(daily_limit):
            story_ok = False
            why("daily_limit")
        elif not story_ok:
            why("story_gap")
        kinds = [k for k in (["story", "nugget"] if story_ok else ["nugget"])
                 if k in ON_AIR_KINDS]
        out: list[tuple[float, dict[str, Any]]] = []
        if not kinds:
            return []                 # no story may follow a story: music
        for rank, (artist, about) in enumerate(sides):
            a = norm(artist)
            rows = self._c.execute(
                "SELECT st.*, so.provider AS source_provider, so.field AS "
                "source_field, so.ref AS source_ref, so.passage AS "
                "source_text, so.support AS source_support, so.source_kind AS "
                "source_kind, so.album AS source_album FROM stories st "
                "LEFT JOIN sources so USING (source_id) WHERE "
                "st.artist_norm=?", (a,)).fetchall()
            if not rows:
                why("no_story_for_act", artist, about)
                continue
            if a in rested:
                why("act_rested", artist, about)
                continue
            if last_act and a == last_act:
                why("act_last_break", artist, about)
                continue
            for row in rows:
                kind, sid = row["kind"], row["story_id"]
                if kind not in kinds:
                    why("kind_not_on_air", artist, about, sid)
                    continue
                if kind == "nugget" and about == "earlier":
                    why("nugget_earlier", artist, about, sid)
                    continue          # a bare fact about an old song is a non sequitur
                if row["status"] != "ready":
                    why(row["status"] if row["status"] in ("vetoed", "retired")
                        else "vetoed", artist, about, sid)
                    continue
                if row["sombre"]:
                    why("editorial_sombre", artist, about, sid)
                    continue
                hold = self._editorial_hold(row["list_shaped"], row["quality"],
                                            sid in approved_air)
                if hold:
                    why(hold, artist, about, sid)
                    continue
                if (approved is not None and sid not in approved) or (
                        row["origin"] != ORIGIN_PREPARED and sid not in approved_air):
                    # an imported story airs only as reviewed, allowlist or not
                    why("not_approved", artist, about, sid)
                    continue
                if sid in held:
                    why("quarantined", artist, about, sid)
                    continue
                if sid in pending:
                    why("reserved", artist, about, sid)
                    continue
                at = last_aired.get(sid)
                rest = STORY_REST_DAYS if kind == "story" else NUGGET_REST_DAYS
                if at is not None and now - at < rest * 86400:
                    why("story_rest", artist, about, sid)
                    continue
                d = dict(row)
                d["about"], d["why"] = about, f"{kind}:{about}"
                d["sentences"] = json.loads(d.get("sentences") or "[]")
                score = (float(d.get("quality") or 0.5) - 0.05 * rank
                         + (0.05 if kind == "story" else 0.0)
                         - (0.1 if at is not None else 0.0))   # fresh first
                out.append((score, d))
        out.sort(key=lambda x: (-x[0], x[1]["story_id"]))
        return [d for _, d in out]

    def source_of(self, story_id: str) -> dict[str, Any] | None:
        row = self._c.execute(
            "SELECT so.*, st.origin AS origin FROM stories st JOIN sources so "
            "USING (source_id) WHERE st.story_id=?", (story_id,)).fetchone()
        return dict(row) if row else None
