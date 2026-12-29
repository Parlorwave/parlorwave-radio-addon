"""The story reservoir: a durable inventory of the stories the text feeds
have carried, what each one said, which were aired, and what may air.

RSS Newsroom V1, milestone M3. The reservoir sits between the text-feed
profile (M1: `news_text_feeds.analyse_item` items) and the editor that
composes a generated bulletin (M4). Its own SQLite file, `news_reservoir.db`,
beside `sessions.db`; it never touches the existing News tables, the
on-air state file or the history ring. Nothing creates the file until a
producer ingests into it, so an installation without generated
briefings has no reservoir at all.

IDENTITY. An article is one feed item: its GUID, else its canonical link
(tracking parameters, scheme, www and trailing slash ignored), else its
normalised title plus publication date, scoped to its source. A re-fetch
of the same item is "seen", never "new". A story is one or more
articles about one event, across feeds; two articles join one story only
on RECORDED evidence: the same canonical link, the same normalised
title, or a content-word overlap of at least OVERLAP_MIN with at least
two shared anchors (mid-sentence capitalised names or numbers) within
LINK_WINDOW_H. Every link stores its evidence. No model is asked.

THE CONSUMPTION RULE. Selecting, preparing or queueing a bulletin
consumes nothing. Only `confirm_aired(bulletin)` marks its stories
aired, with the fact signature that aired; it is called from the ONE
authoritative point the scheduler already has, `news_schedule.
on_music_track_start` (a real music track started after the bulletin).
A bulletin that fails, is released, is revoked or never airs leaves
every story exactly as it was: eligible.

AN UPDATE IS A NEW FACT, NOT NEW WORDS. An aired story may air again
only as an update, and only when a later version carries a fact the
aired one did not: a changed count, a new event word, a new number in
the headline. A reworded headline is recorded as `reworded` and never
airs. The update window closes UPDATE_WINDOW_H after airing.

UNTRUSTED. Everything here is data from a feed. Text is capped, stored
as text, never interpreted; an item flagged as instructions to software
is kept for the record and is never eligible. Nothing in this module
follows a link, calls a model or runs anything a feed said.

BOUNDED AND CRASH-SAFE. Every public operation is one transaction on a
WAL-mode connection with a busy timeout, so a crash leaves the previous
committed state; `retention(now)` deletes stories and articles
RETENTION_DAYS after they expired or aired, closed bulletins after
BULLETIN_RETENTION_DAYS, and keeps the event and feed-run logs to a
fixed number of rows.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

logger = logging.getLogger("musicbrain")

SCHEMA_VERSION = 1
DB_NAME = "news_reservoir.db"
BUSY_TIMEOUT_MS = int(os.environ.get("MUSICBRAIN_SQLITE_BUSY_TIMEOUT_MS", "5000"))

OVERLAP_MIN = 0.5
LINK_WINDOW_H = 36.0
UPDATE_WINDOW_H = 48.0
DEFAULT_MAX_AGE_H = 24.0
RETENTION_DAYS = 7
BULLETIN_RETENTION_DAYS = 30
EVENT_ROWS = 2000
FEED_RUN_ROWS = 500
MAX_ARTICLES_PER_SOURCE = 400       # a feed's back catalogue is not news
MAX_TEXT = 1200                     # summary / title storage cap
MAX_BODY_PARAS = 12
MAX_PARA = 1500
FEATURE_MIN_WORDS, FEATURE_MIN_FACTS = 150, 4
FEATURE_LICENCES = ("cc-by", "ogl-v3", "us-gov-public-domain")

# story states
CANDIDATE, AIRED, EXPIRED = "candidate", "aired", "expired"
# bulletin states
SELECTED, PREPARED, QUEUED = "selected", "prepared", "queued"
B_AIRED, FAILED, RELEASED = "aired", "failed", "released"
OPEN_STATES = (SELECTED, PREPARED, QUEUED)
# derived story status labels (status())
DISCOVERED = "discovered"

TRACKING = re.compile(
    r"^(utm_\w+|at_\w+|ocid|cmpid|fbclid|gclid|ns_\w+|xtor|mc_\w+|ref|source|"
    r"s_cid|CMP)$", re.I)
EVENT = re.compile(
    r"\b(killed|kills|dead|dies|died|death toll|injured|wounded|arrested|charged|"
    r"convicted|sentenced|acquitted|guilty|resigns?|resigned|sacked|fired|elected|"
    r"wins?|won|defeated|concedes?|ceasefire|truce|agreed|approved|rejected|vetoed|"
    r"signed|passed|blocked|suspended|cancelled|confirmed|rescued|found|missing|"
    r"evacuated|declared|launched|landed|collapsed|banned|recalled|released|freed|"
    r"overturned|upheld|struck|hit|erupted)\b", re.I)
NUM = re.compile(r"\b\d[\d,.]*\b")
ONES = ("zero one two three four five six seven eight nine ten eleven twelve "
        "thirteen fourteen fifteen sixteen seventeen eighteen nineteen").split()
NUMWORDS = {w: str(i) for i, w in enumerate(ONES) if i > 1}
NUMWORDS.update({"twenty": "20", "twenty-one": "21", "hundred": "100",
                 "thousand": "1000"})
COUNT = re.compile(
    r"\b(\d[\d,]*|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"twenty)\s+(?:\w+\s+){0,2}?(?:people|persons|killed|dead|died|injured|hurt|"
    r"wounded|missing|victims|civilians|soldiers)\b", re.I)
STOP = set("the a an of to in on for and or as at by with from is are be will "
           "has have after over its their his her this that it new says said who "
           "what why how into than more could would".split())
IRREG = {"began": "begin", "begun": "begin", "begins": "begin", "led": "lead",
         "won": "win", "held": "hold", "said": "say", "says": "say", "gave": "give",
         "given": "give", "rose": "rise", "fell": "fall", "fled": "flee",
         "found": "find", "met": "meet", "made": "make", "went": "go", "saw": "see",
         "came": "come", "ran": "run", "became": "become", "fought": "fight",
         "bought": "buy", "sold": "sell", "left": "leave", "kept": "keep",
         "took": "take", "taken": "take", "struck": "strike", "shot": "shoot",
         "told": "tell", "thought": "think", "brought": "bring", "sent": "send",
         "stood": "stand", "wrote": "write", "paid": "pay", "lost": "lose",
         "built": "build", "killed": "kill", "dies": "die", "died": "die",
         "people": "people", "men": "man", "women": "woman", "children": "child",
         "lives": "life", "cities": "city", "countries": "country"}
ABBR = re.compile(
    r"(?:\b(?:Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept?|Oct|Nov|Dec|Mr|Mrs|Ms|Dr|St|Sen|"
    r"Rep|Gov|Gen|Col|Lt|Sgt|No|vs|etc|Inc|Ltd|Co|Corp|Jr|Sr)|\b[A-Z]|\b[ap]\.m|"
    r"\bU\.S|\bU\.K)\.$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS articles(
  aid TEXT PRIMARY KEY, source_id TEXT NOT NULL, identity TEXT NOT NULL,
  identity_kind TEXT NOT NULL, link TEXT, canon_link TEXT, title TEXT, summary TEXT,
  body TEXT, author TEXT, published_at TEXT, first_seen TEXT NOT NULL,
  last_seen TEXT NOT NULL, version INTEGER NOT NULL, facts TEXT NOT NULL,
  story TEXT, eligible INTEGER NOT NULL, why TEXT, licence TEXT, feature_ok INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS articles_story ON articles(story);
CREATE INDEX IF NOT EXISTS articles_source ON articles(source_id, first_seen);
CREATE TABLE IF NOT EXISTS versions(
  aid TEXT NOT NULL, version INTEGER NOT NULL, seen TEXT NOT NULL, title TEXT,
  summary TEXT, facts TEXT NOT NULL, change TEXT NOT NULL, PRIMARY KEY(aid, version));
CREATE TABLE IF NOT EXISTS stories(
  story TEXT PRIMARY KEY, created TEXT NOT NULL, state TEXT NOT NULL,
  newest_published TEXT, max_age_h REAL NOT NULL, aired_at TEXT, aired_bulletin TEXT,
  aired_facts TEXT, aired_aids TEXT, update_aid TEXT, update_facts TEXT,
  update_why TEXT, expired_at TEXT);
CREATE INDEX IF NOT EXISTS stories_state ON stories(state);
CREATE TABLE IF NOT EXISTS links(
  story TEXT NOT NULL, aid TEXT NOT NULL, evidence TEXT NOT NULL, at TEXT NOT NULL,
  PRIMARY KEY(story, aid));
CREATE TABLE IF NOT EXISTS bulletins(
  bid TEXT PRIMARY KEY, slot TEXT, kind TEXT, state TEXT NOT NULL, created TEXT NOT NULL,
  prepared TEXT, queued TEXT, aired TEXT, closed TEXT, reason TEXT, words INTEGER, script TEXT);
CREATE TABLE IF NOT EXISTS bulletin_items(
  bid TEXT NOT NULL, story TEXT NOT NULL, aid TEXT NOT NULL, role TEXT NOT NULL,
  facts TEXT NOT NULL, PRIMARY KEY(bid, story));
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, t TEXT NOT NULL, bid TEXT, story TEXT,
  event TEXT NOT NULL, detail TEXT);
CREATE TABLE IF NOT EXISTS feed_runs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, t TEXT NOT NULL, source_id TEXT NOT NULL,
  state TEXT NOT NULL, detail TEXT);
"""


class ReservoirError(ValueError):
    """A transition the lifecycle does not allow. Message is for a log."""


# --- paths ---------------------------------------------------------------------

def default_path() -> Path:
    import paths
    return paths.BASE_DIR / DB_NAME


def exists(path: Path | None = None) -> bool:
    """Whether a reservoir has ever been created. The scheduler's hooks
    ask this first, so an installation without generated briefings never
    gets a reservoir file by accident."""
    try:
        return (Path(path) if path is not None else default_path()).exists()
    except Exception:  # noqa: BLE001 - paths unavailable: no reservoir
        return False


# --- text helpers (pure) ----------------------------------------------------------

def iso(t: datetime) -> str:
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.astimezone(timezone.utc).isoformat(timespec="seconds")


def _when(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        d = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def canon_link(link: str | None) -> str:
    if not link:
        return ""
    p = urlsplit(link.strip()[:500])
    try:
        q = urlencode([(k, v) for k, v in parse_qsl(p.query) if not TRACKING.match(k)])
    except ValueError:
        q = ""
    host = (p.hostname or "").lower()
    for prefix in ("www.", "amp."):
        if host.startswith(prefix):
            host = host[len(prefix):]
    path = re.sub(r"/(amp|index\.html?)$", "", p.path.rstrip("/")).rstrip("/")
    return urlunsplit(("", host, path, q, ""))


def norm_title(t: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()


def split_sentences(s: str) -> list[str]:
    out: list[str] = []
    for part in re.split(r"(?<=[.!?])\s+", (s or "").strip()):
        # ABBR is anchored at the end, so only the tail can match; searching
        # the whole growing sentence made a run of initials quadratic
        if out and ABBR.search(out[-1], max(0, len(out[-1]) - 40)):
            out[-1] += " " + part
        elif part:
            out.append(part)
    return out


def stem(w: str) -> str:
    w = w.lower().replace("’", "'")
    w = re.sub(r"'s$|'$", "", w)
    if w in IRREG:
        return IRREG[w]
    for suf in ("ations", "ation", "ings", "ing", "edly", "ed", "ies", "es", "s", "ly"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            return w[:-len(suf)] + ("y" if suf == "ies" else "")
    return w


def numbers(s: str) -> set[str]:
    out = {n.replace(",", "").rstrip(".") for n in NUM.findall(s or "")}
    low = (s or "").lower()
    out |= {v for k, v in NUMWORDS.items() if re.search(rf"\b{k}\b", low)}
    return out


def counts(s: str) -> set[str]:
    out = set()
    for m in COUNT.finditer(s or ""):
        n = m.group(1).lower().replace(",", "")
        out.add(NUMWORDS.get(n, n))
    return out


def anchors(text: str) -> set[str]:
    """Names capitalised mid-sentence and numbers: what two reports of one
    event share, and what two different events do not."""
    out = set(numbers(text))
    for sent in split_sentences(text):
        toks = re.findall(r"[A-Za-z][A-Za-z'’-]+", sent)
        for w in toks[1:]:
            if w[0].isupper() and len(w) >= 4 and w.lower() not in STOP:
                out.add(w.lower().strip("'’"))
    return out


def topic_words(title: str, summary: str) -> set[str]:
    return {stem(w) for w in re.findall(r"[a-z]+", f"{title} {summary}".lower())
            if w not in STOP and len(w) > 3}


def facts_of(title: str, text: str) -> dict[str, list[str]]:
    blob = f"{title}. {text}"
    return {"counts": sorted(counts(blob)), "numbers": sorted(numbers(blob)),
            "events": sorted({m.group(0).lower() for m in EVENT.finditer(blob)}),
            "title_events": sorted({m.group(0).lower() for m in EVENT.finditer(title)}),
            "title_numbers": sorted(numbers(title)),
            "title_names": sorted(anchors(title + " x")
                                  | {w.lower() for w in re.findall(r"\b[A-Z][a-z]{3,}\b", title)[1:]})}


def significant_change(old: dict[str, Any], new: dict[str, Any],
                       title_only_events: bool = False) -> list[str]:
    """What the new version ADDS that the old did not. Empty for a
    rewording. `title_only_events`: for another outlet's report only its
    headline's events count, since outlets word one event differently."""
    def s(d, k):
        return set(d.get(k) or [])
    why: list[str] = []
    if s(new, "counts") - s(old, "counts"):
        why.append("new count " + ", ".join(sorted(s(new, "counts") - s(old, "counts"))))
    elif s(new, "numbers") - s(old, "numbers") and s(old, "numbers") - s(new, "numbers"):
        why.append("changed number " + ", ".join(sorted(s(new, "numbers") - s(old, "numbers"))))
    elif s(new, "title_numbers") - s(old, "title_numbers"):
        why.append("new number in the headline "
                   + ", ".join(sorted(s(new, "title_numbers") - s(old, "title_numbers"))))
    ev = s(new, "title_events" if title_only_events else "events") - s(old, "events")
    if ev:
        why.append("new event " + ", ".join(sorted(ev)))
    nm = s(new, "title_names") - s(old, "title_names")
    if nm and (s(new, "counts") != s(old, "counts") or ev):
        why.append("new name " + ", ".join(sorted(nm)))
    return why


def _linkable(why: str | None) -> bool:
    return why in (None, "stale", "no time")


def evidence_for(a: dict[str, Any], b: dict[str, Any]) -> str | None:
    """Recorded evidence that two article rows report one story, or None."""
    if a["canon_link"] and a["canon_link"] == b["canon_link"]:
        return "same_link"
    if norm_title(a["title"]) and norm_title(a["title"]) == norm_title(b["title"]):
        return f"same_title ({b['source_id']})"
    pa, pb = _when(a["published_at"]), _when(b["published_at"])
    if not (pa and pb):
        return None
    dt = abs((pa - pb).total_seconds()) / 3600
    if dt > LINK_WINDOW_H:
        return None
    ta, tb = topic_words(a["title"], a["summary"]), topic_words(b["title"], b["summary"])
    ov = len(ta & tb) / max(1, min(len(ta), len(tb)))
    shared = (anchors(a["title"] + ". " + a["summary"])
              & anchors(b["title"] + ". " + b["summary"]))
    if ov >= OVERLAP_MIN and len(shared) >= 2:
        return f"overlap {ov:.2f} + shared {sorted(shared)[:4]} ({b['source_id']}, {dt:.0f} h apart)"
    return None


# --- eligibility (pure) -------------------------------------------------------

def eligibility(item: dict[str, Any], source: dict[str, Any] | None,
                now: datetime) -> tuple[bool, str | None, bool]:
    """(eligible for a roundup, why not, feature-capable) for one
    analysed item under its source's declared terms. The same rules as
    news_text_feeds.profile, so the Test and the reservoir agree."""
    source = source or {}
    try:
        max_age = float(source.get("max_age_h") or DEFAULT_MAX_AGE_H)
    except (TypeError, ValueError):
        max_age = DEFAULT_MAX_AGE_H
    age = item.get("age_h")
    if age is None:
        pub = _when(item.get("published_at"))
        age = (now - pub).total_seconds() / 3600 if pub else None
    fresh = age is not None and -0.25 <= age <= max_age
    why = ("no time" if age is None else "stale" if not fresh
           else "instructions in text" if item.get("injection")
           else item.get("editorial") if item.get("editorial")
           else item.get("rule") if item.get("rule")
           else None if item.get("title") else "no title")
    ok = why is None and (int(item.get("words_summary") or 0) >= 8
                          or int(item.get("words_title") or 0) >= 5)
    deep = (why is None and int(item.get("words_content") or 0) >= FEATURE_MIN_WORDS
            and not item.get("content_truncated")
            and int(item.get("factual_sentences") or 0) >= FEATURE_MIN_FACTS)
    licence = str(source.get("licence") or "unknown")
    feature = bool(deep and licence in FEATURE_LICENCES and not item.get("republished_from"))
    return ok, why, feature


# --- the reservoir ---------------------------------------------------------------

class Reservoir:
    """One connection, one file. Open it, use it, close it (or use it as
    a context manager). Every public method is one transaction."""

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path is not None else default_path()
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path), isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        if str(self.path) != ":memory:":
            try:
                self.db.execute("PRAGMA journal_mode=WAL")
            except sqlite3.DatabaseError:
                pass
        self.db.execute("PRAGMA foreign_keys=ON")
        # DDL in autocommit (executescript commits on its own); the
        # version stamp in a transaction like every other write.
        self.db.executescript(SCHEMA)
        with self._tx():
            self.db.execute("INSERT OR IGNORE INTO meta VALUES ('schema_version', ?)",
                            (str(SCHEMA_VERSION),))

    @classmethod
    def read_only(cls, path: str | Path | None = None) -> "Reservoir":
        """A reader that can never write: no schema DDL, no version stamp,
        no transaction, and SQLite itself refuses every write
        ("attempt to write a readonly database"). For the status read
        paths (`/news/status` asks where each briefing stands on every
        poll): opening the ordinary way ran the schema script and a write
        transaction, which is I/O the question does not need and, under a
        producer's write, a wait of up to the busy timeout. A WAL reader
        sees the last committed state without waiting for a writer. The
        file must exist (see `exists`); it is never created here."""
        self = cls.__new__(cls)
        self.path = Path(path) if path is not None else default_path()
        self.db = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True,
                                  isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        return self

    def close(self) -> None:
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    @contextmanager
    def _tx(self):
        """BEGIN IMMEDIATE ... COMMIT, or ROLLBACK on any exception: a
        crash or an error in the middle leaves the previous state."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        else:
            self.db.execute("COMMIT")

    # --- recording ------------------------------------------------------------

    def _log(self, t: datetime, event: str, bid: str | None = None,
             story: str | None = None, **detail: Any) -> None:
        self.db.execute("INSERT INTO events(t, bid, story, event, detail) VALUES (?,?,?,?,?)",
                        (iso(t), bid, story, event, json.dumps(detail, default=str)[:2000]))

    def feed_run(self, source_id: str, state: str, now: datetime, **detail: Any) -> None:
        """What happened the last time a source was read: `ok` with
        counts, `empty`, `failed` with the coded reason, `blocked`. The
        supply report reads these, so a sparse or silent source is a
        fact, not an absence."""
        with self._tx():
            self.db.execute("INSERT INTO feed_runs(t, source_id, state, detail) VALUES (?,?,?,?)",
                            (iso(now), str(source_id)[:200], str(state)[:40],
                             json.dumps(detail, default=str)[:2000]))

    def ingest(self, source: dict[str, Any], items: list[dict[str, Any]],
               now: datetime) -> dict[str, int]:
        """Analysed items (news_text_feeds.analyse_item) from one source
        -> articles, versions, stories and links. Returns what changed:
        new, seen, reworded, significant, linked, ineligible."""
        sid = str(source.get("id") or source.get("key") or "")[:200]
        if not sid:
            raise ReservoirError("a source needs an id")
        stats = {"new": 0, "seen": 0, "reworded": 0, "significant": 0,
                 "linked": 0, "ineligible": 0}
        with self._tx():
            for it in items[:MAX_ARTICLES_PER_SOURCE]:
                stats_delta = self._ingest_one(sid, source, it, now)
                for k, v in stats_delta.items():
                    stats[k] += v
            self._log(now, "ingest", story=None, source_id=sid, **stats)
        return stats

    def _ingest_one(self, sid: str, source: dict[str, Any], it: dict[str, Any],
                    now: datetime) -> dict[str, int]:
        title = str(it.get("title") or "")[:MAX_TEXT]
        summary = str(it.get("summary") or "")[:MAX_TEXT]
        link = str(it.get("link") or "")[:500]
        guid = str(it.get("guid") or "")[:500]
        pub = it.get("published_at")
        pub = pub if isinstance(pub, str) and _when(pub) else None
        if guid:
            ident, kind = guid, "guid"
        elif canon_link(link):
            ident, kind = canon_link(link), "link"
        else:
            ident, kind = norm_title(title) + "|" + (pub or "")[:10], "title+date"
        if not ident.strip("|"):
            return {"ineligible": 1}
        aid = hashlib.sha256(f"{sid}|{kind}|{ident}".encode("utf-8")).hexdigest()[:16]
        body = [str(p)[:MAX_PARA] for p in (it.get("body") or [])[:MAX_BODY_PARAS]]
        ok, why, feature = eligibility(it, source, now)
        facts = facts_of(title, summary + " " + " ".join(body))
        facts_j = json.dumps(facts)
        row = self.db.execute("SELECT * FROM articles WHERE aid=?", (aid,)).fetchone()
        delta = {"ineligible": 0 if ok else 1}
        if row is None:
            self.db.execute(
                "INSERT INTO articles VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (aid, sid, ident, kind, link, canon_link(link), title, summary,
                 json.dumps(body), (str(it.get("author") or "")[:80] or None), pub,
                 iso(now), iso(now), 1, facts_j, None, int(ok), why,
                 str(source.get("licence") or "unknown"), int(feature)))
            self.db.execute("INSERT INTO versions VALUES (?,?,?,?,?,?,?)",
                            (aid, 1, iso(now), title, summary, facts_j, "first"))
            linked = self._assign(aid, source, now)
            delta["new"] = 1
            delta["linked"] = int(linked)
            return delta
        changed = (row["title"], row["summary"]) != (title, summary)
        self.db.execute("UPDATE articles SET last_seen=?, eligible=?, why=?, feature_ok=? WHERE aid=?",
                        (iso(now), int(ok), why, int(feature), aid))
        if not changed:
            delta["seen"] = 1
            return delta
        why_sig = significant_change(json.loads(row["facts"]), facts)
        change = ("significant: " + "; ".join(why_sig)) if why_sig else "reworded"
        ver = row["version"] + 1
        self.db.execute("INSERT INTO versions VALUES (?,?,?,?,?,?,?)",
                        (aid, ver, iso(now), title, summary, facts_j, change))
        self.db.execute(
            "UPDATE articles SET title=?, summary=?, body=?, published_at=COALESCE(?, published_at), "
            "facts=?, version=? WHERE aid=?",
            (title, summary, json.dumps(body), pub, facts_j, ver, aid))
        delta["significant" if why_sig else "reworded"] = 1
        self._consider_update(row["story"], aid, now, why_sig)
        return delta

    def _assign(self, aid: str, source: dict[str, Any], now: datetime) -> bool:
        """Join an article to the story it reports, on evidence, or open a
        new one. Returns True when it joined an existing story."""
        a = self.db.execute("SELECT * FROM articles WHERE aid=?", (aid,)).fetchone()
        best = evidence = None
        # A thin, stale or undated report of an event is still a report of
        # it and joins its story (so the same event is never two stories);
        # only content that may not air at all -- instructions, a source
        # rule, no title -- stays out of the evidence pool.
        if _linkable(a["why"]):
            for o in self.db.execute(
                    "SELECT * FROM articles WHERE aid<>? AND story IS NOT NULL "
                    "AND (why IS NULL OR why IN ('stale', 'no time')) "
                    "ORDER BY first_seen DESC LIMIT 500", (aid,)):
                ev = evidence_for(a, o)
                if ev:
                    best, evidence = o["story"], ev
                    break
        if best is None:
            best = "s-" + aid
            try:
                max_age = float((source or {}).get("max_age_h") or DEFAULT_MAX_AGE_H)
            except (TypeError, ValueError):
                max_age = DEFAULT_MAX_AGE_H
            self.db.execute(
                "INSERT INTO stories(story, created, state, newest_published, max_age_h) VALUES (?,?,?,?,?)",
                (best, iso(now), CANDIDATE, a["published_at"], max_age))
            evidence = "first report"
            self.db.execute("UPDATE articles SET story=? WHERE aid=?", (best, aid))
            self.db.execute("INSERT OR IGNORE INTO links VALUES (?,?,?,?)", (best, aid, evidence, iso(now)))
            self._log(now, "new_story", story=best, aid=aid)
            return False
        st = self.db.execute("SELECT * FROM stories WHERE story=?", (best,)).fetchone()
        self.db.execute(
            "UPDATE stories SET newest_published=MAX(COALESCE(newest_published,''), COALESCE(?,'')) WHERE story=?",
            (a["published_at"], best))
        self.db.execute("UPDATE articles SET story=? WHERE aid=?", (best, aid))
        self.db.execute("INSERT OR IGNORE INTO links VALUES (?,?,?,?)", (best, aid, evidence, iso(now)))
        self._log(now, "linked", story=best, aid=aid, evidence=evidence)
        if st["state"] == AIRED:
            why = significant_change(json.loads(st["aired_facts"] or "{}"),
                                     json.loads(a["facts"]), title_only_events=True)
            self._consider_update(best, aid, now, why, linked=True)
        return True

    def _consider_update(self, story: str | None, aid: str, now: datetime,
                         why: list[str], linked: bool = False) -> None:
        if not story:
            return
        st = self.db.execute("SELECT * FROM stories WHERE story=?", (story,)).fetchone()
        if not st or st["state"] != AIRED:
            return                       # not aired: the newer wording simply replaces it
        if not why:
            self._log(now, "repeat_ignored", story=story, aid=aid, linked=linked)
            return
        aired_at = _when(st["aired_at"])
        if aired_at and aired_at < now - timedelta(hours=UPDATE_WINDOW_H):
            self._log(now, "update_too_late", story=story, aid=aid, why=why)
            return
        a = self.db.execute("SELECT facts FROM articles WHERE aid=?", (aid,)).fetchone()
        self.db.execute("UPDATE stories SET update_aid=?, update_facts=?, update_why=? WHERE story=?",
                        (aid, a["facts"], "; ".join(why)[:500], story))
        self._log(now, "update_pending", story=story, aid=aid, why=why)

    # --- expiry and retention ---------------------------------------------------

    def expire(self, now: datetime) -> int:
        """Candidate stories past their source's freshness limit expire
        unreported; pending updates past the update window are dropped."""
        n = 0
        with self._tx():
            for st in self.db.execute("SELECT * FROM stories WHERE state=?", (CANDIDATE,)).fetchall():
                newest = _when(st["newest_published"])
                if newest and newest < now - timedelta(hours=st["max_age_h"]):
                    self.db.execute("UPDATE stories SET state=?, expired_at=? WHERE story=?",
                                    (EXPIRED, iso(now), st["story"]))
                    self._log(now, "expired_unreported", story=st["story"])
                    n += 1
            for st in self.db.execute("SELECT * FROM stories WHERE update_aid IS NOT NULL").fetchall():
                aired_at = _when(st["aired_at"])
                if aired_at and aired_at < now - timedelta(hours=UPDATE_WINDOW_H):
                    self.db.execute("UPDATE stories SET update_aid=NULL, update_facts=NULL, update_why=NULL "
                                    "WHERE story=?", (st["story"],))
                    self._log(now, "update_expired", story=st["story"])
        return n

    def retention(self, now: datetime) -> dict[str, int]:
        """Bounded storage: stories (with their articles, versions and
        links) RETENTION_DAYS after they expired or aired, closed
        bulletins after BULLETIN_RETENTION_DAYS, logs to fixed sizes."""
        cutoff = iso(now - timedelta(days=RETENTION_DAYS))
        bcut = iso(now - timedelta(days=BULLETIN_RETENTION_DAYS))
        out = {"stories": 0, "articles": 0, "bulletins": 0, "events": 0, "feed_runs": 0}
        with self._tx():
            gone = [r["story"] for r in self.db.execute(
                "SELECT story FROM stories WHERE (state=? AND expired_at<?) OR (state=? AND aired_at<?)",
                (EXPIRED, cutoff, AIRED, cutoff))]
            for story in gone:
                aids = [r["aid"] for r in self.db.execute("SELECT aid FROM articles WHERE story=?", (story,))]
                for aid in aids:
                    self.db.execute("DELETE FROM versions WHERE aid=?", (aid,))
                self.db.execute("DELETE FROM articles WHERE story=?", (story,))
                self.db.execute("DELETE FROM links WHERE story=?", (story,))
                self.db.execute("DELETE FROM stories WHERE story=?", (story,))
                out["articles"] += len(aids)
            out["stories"] = len(gone)
            # orphaned articles (never assigned, or whose story is gone)
            cur = self.db.execute(
                "DELETE FROM articles WHERE story IS NULL AND first_seen<? "
                "OR story NOT IN (SELECT story FROM stories)", (cutoff,))
            out["articles"] += cur.rowcount if cur.rowcount > 0 else 0
            self.db.execute("DELETE FROM versions WHERE aid NOT IN (SELECT aid FROM articles)")
            bids = [r["bid"] for r in self.db.execute(
                "SELECT bid FROM bulletins WHERE state NOT IN (?,?,?) AND COALESCE(closed, created)<?",
                (*OPEN_STATES, bcut))]
            for bid in bids:
                self.db.execute("DELETE FROM bulletin_items WHERE bid=?", (bid,))
                self.db.execute("DELETE FROM bulletins WHERE bid=?", (bid,))
            out["bulletins"] = len(bids)
            for table, keep in (("events", EVENT_ROWS), ("feed_runs", FEED_RUN_ROWS)):
                cur = self.db.execute(
                    f"DELETE FROM {table} WHERE id NOT IN (SELECT id FROM {table} ORDER BY id DESC LIMIT ?)",
                    (keep,))
                out[table] = cur.rowcount if cur.rowcount > 0 else 0
        return out

    # --- what may air -------------------------------------------------------------

    def candidates(self, now: datetime, reuse_after_h: float = 0.0) -> dict[str, list]:
        """{'fresh': [(story row, [article rows newest first])],
        'updates': [(story row, article row)], 'reruns': [same shape as
        fresh]}. A candidate story offers its eligible, fresh articles; an
        aired story offers a pending significant update, or -- with
        `reuse_after_h` > 0 and no update pending -- itself again once it
        last aired at least that long ago and its articles are still
        fresh (bulletins.story_reuse_hours). Being selected, prepared or
        queued by an OPEN bulletin changes nothing here: eligibility is
        lost only at confirmation, which also restarts the reuse clock."""
        self.expire(now)
        fresh, updates, reruns = [], [], []
        for st in self.db.execute("SELECT * FROM stories WHERE state=? ORDER BY created", (CANDIDATE,)).fetchall():
            arts = self.db.execute(
                "SELECT * FROM articles WHERE story=? AND eligible=1 ORDER BY published_at DESC",
                (st["story"],)).fetchall()
            limit = now - timedelta(hours=st["max_age_h"])
            arts = [a for a in arts if _when(a["published_at"]) and _when(a["published_at"]) >= limit]
            if arts:
                fresh.append((st, arts))
        for st in self.db.execute("SELECT * FROM stories WHERE state=? AND update_aid IS NOT NULL",
                                  (AIRED,)).fetchall():
            a = self.db.execute("SELECT * FROM articles WHERE aid=?", (st["update_aid"],)).fetchone()
            if a and a["eligible"]:
                updates.append((st, a))
        if reuse_after_h and reuse_after_h > 0:
            cutoff = iso(now - timedelta(hours=float(reuse_after_h)))
            for st in self.db.execute(
                    "SELECT * FROM stories WHERE state=? AND update_aid IS NULL "
                    "AND aired_at IS NOT NULL AND aired_at<=? ORDER BY aired_at",
                    (AIRED, cutoff)).fetchall():
                arts = self.db.execute(
                    "SELECT * FROM articles WHERE story=? AND eligible=1 ORDER BY published_at DESC",
                    (st["story"],)).fetchall()
                limit = now - timedelta(hours=st["max_age_h"])
                arts = [a for a in arts if _when(a["published_at"]) and _when(a["published_at"]) >= limit]
                if arts:
                    reruns.append((st, arts))
        return {"fresh": fresh, "updates": updates, "reruns": reruns}

    # --- bulletin lifecycle --------------------------------------------------------

    def select(self, bid: str, slot: str, kind: str,
               picks: list[tuple[str, str, str]], now: datetime,
               words: int = 0, script: Any = None) -> None:
        """Record a bulletin's picks [(story, aid, role)] with the facts
        each pick carries. Changes NO story. `bid` is the news bulletin
        token the scheduler will complete."""
        with self._tx():
            if self.db.execute("SELECT 1 FROM bulletins WHERE bid=?", (bid,)).fetchone():
                raise ReservoirError(f"bulletin {bid[:8]} already recorded")
            self.db.execute(
                "INSERT INTO bulletins(bid, slot, kind, state, created, words, script) VALUES (?,?,?,?,?,?,?)",
                (bid, slot, kind, SELECTED, iso(now), int(words),
                 json.dumps(script, default=str)[:20000] if script is not None else None))
            for story, aid, role in picks:
                f = self.db.execute("SELECT facts FROM articles WHERE aid=? AND story=?", (aid, story)).fetchone()
                if f is None:
                    raise ReservoirError(f"pick {aid} is not an article of {story}")
                self.db.execute("INSERT INTO bulletin_items VALUES (?,?,?,?,?)",
                                (bid, story, aid, str(role)[:40], f["facts"]))
            self._log(now, SELECTED, bid=bid, n=len(picks), kind=kind)

    def _state(self, bid: str, state: str, now: datetime, col: str | None = None,
               reason: str | None = None, allowed: tuple[str, ...] = ()) -> None:
        cur = self.db.execute("SELECT state FROM bulletins WHERE bid=?", (bid,)).fetchone()
        if cur is None:
            raise ReservoirError(f"bulletin {bid[:8]} is not recorded")
        if cur["state"] not in allowed:
            raise ReservoirError(f"bulletin {bid[:8]}: {cur['state']} -> {state} is not allowed")
        self.db.execute(
            f"UPDATE bulletins SET state=?, {col or 'closed'}=?, reason=COALESCE(?, reason) WHERE bid=?",
            (state, iso(now), reason, bid))
        self._log(now, state, bid=bid, reason=reason)

    def prepared(self, bid: str, now: datetime) -> None:
        with self._tx():
            self._state(bid, PREPARED, now, "prepared", allowed=(SELECTED,))

    def queued(self, bid: str, now: datetime) -> None:
        with self._tx():
            self._state(bid, QUEUED, now, "queued", allowed=(PREPARED, SELECTED))

    def failed(self, bid: str, now: datetime, reason: str) -> None:
        """Render or insertion failed before airing. Consumes nothing."""
        with self._tx():
            self._state(bid, FAILED, now, reason=reason[:200], allowed=OPEN_STATES)

    def release(self, bid: str, now: datetime, reason: str) -> bool:
        """The bulletin will not air as planned (revoked, interrupted,
        never aired, discarded). Consumes nothing; every story stays
        eligible. False, and nothing changed, for an unknown or already
        closed bulletin, so the scheduler's hook can call it blindly."""
        with self._tx():
            cur = self.db.execute("SELECT state FROM bulletins WHERE bid=?", (bid,)).fetchone()
            if cur is None or cur["state"] not in OPEN_STATES:
                return False
            self._state(bid, RELEASED, now, reason=reason[:200], allowed=OPEN_STATES)
        return True

    def confirm_aired(self, bid: str, now: datetime) -> bool:
        """BROADCAST COMPLETION: the only transition that consumes
        stories. Called from news_schedule.on_music_track_start, the one
        point where the bulletin has provably left the air. A bulletin
        this reservoir never recorded (a publisher bulletin, or one from
        before the reservoir existed) returns False and changes nothing."""
        with self._tx():
            cur = self.db.execute("SELECT state FROM bulletins WHERE bid=?", (bid,)).fetchone()
            if cur is None:
                return False
            if cur["state"] == B_AIRED:
                return True
            if cur["state"] in (FAILED, RELEASED):
                # Closed before it aired; a completion report for it is a
                # stale one and consumes nothing.
                self._log(now, "confirm_ignored", bid=bid, state=cur["state"])
                return False
            self._state(bid, B_AIRED, now, "aired", allowed=(QUEUED, PREPARED))
            for it in self.db.execute("SELECT * FROM bulletin_items WHERE bid=?", (bid,)).fetchall():
                st = self.db.execute("SELECT * FROM stories WHERE story=?", (it["story"],)).fetchone()
                if st is None:
                    continue
                aids = json.loads(st["aired_aids"] or "[]") + [it["aid"]]
                merged = it["facts"]
                if st["aired_facts"]:
                    old, new = json.loads(st["aired_facts"]), json.loads(it["facts"])
                    merged = json.dumps({k: sorted(set(old.get(k, [])) | set(new.get(k, [])))
                                         for k in new})
                self.db.execute(
                    "UPDATE stories SET state=?, aired_at=?, aired_bulletin=?, aired_facts=?, aired_aids=?, "
                    "update_aid=NULL, update_facts=NULL, update_why=NULL WHERE story=?",
                    (AIRED, iso(now), bid, merged, json.dumps(aids), it["story"]))
                self._log(now, "aired", bid=bid, story=it["story"], role=it["role"])
        return True

    # --- reporting ----------------------------------------------------------------

    def bulletin(self, bid: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM bulletins WHERE bid=?", (bid,)).fetchone()
        if row is None:
            return None
        items = [dict(r) for r in self.db.execute(
            "SELECT story, aid, role FROM bulletin_items WHERE bid=?", (bid,))]
        return {**dict(row), "items": items}

    def story_status(self, story: str) -> str | None:
        """discovered | prepared | queued | aired | released | expired:
        the story's own state, refined by the newest bulletin that
        holds it. A story in an open bulletin reads as prepared/queued
        (still eligible); one whose last bulletin failed or was released
        reads as released (eligible); only confirmation makes it aired."""
        st = self.db.execute("SELECT state FROM stories WHERE story=?", (story,)).fetchone()
        if st is None:
            return None
        if st["state"] in (AIRED, EXPIRED):
            return st["state"]
        b = self.db.execute(
            "SELECT b.state FROM bulletin_items i JOIN bulletins b ON b.bid=i.bid "
            "WHERE i.story=? ORDER BY b.created DESC, b.rowid DESC LIMIT 1", (story,)).fetchone()
        if b is None:
            return DISCOVERED
        if b["state"] in (SELECTED, PREPARED):
            return PREPARED
        if b["state"] == QUEUED:
            return QUEUED
        return RELEASED

    def supply(self, now: datetime) -> dict[str, Any]:
        """Per source: the last run and its outcome, hours since the last
        successful read, articles held, eligible and fresh counts. The
        editor's basis for 'nothing new', 'all feeds failed' and 'sparse'."""
        out: dict[str, Any] = {"sources": {}, "candidates": 0, "updates": 0}
        for r in self.db.execute(
                "SELECT source_id, MAX(t) AS t, state, detail FROM feed_runs GROUP BY source_id"):
            last_ok = self.db.execute(
                "SELECT MAX(t) AS t FROM feed_runs WHERE source_id=? AND state='ok'", (r["source_id"],)).fetchone()
            ok_at = _when(last_ok["t"]) if last_ok and last_ok["t"] else None
            held = self.db.execute("SELECT COUNT(*) AS n, SUM(eligible) AS e FROM articles WHERE source_id=?",
                                   (r["source_id"],)).fetchone()
            out["sources"][r["source_id"]] = {
                "last_run_at": r["t"], "last_state": r["state"],
                "hours_since_ok": (round((now - ok_at).total_seconds() / 3600, 1) if ok_at else None),
                "articles": held["n"] or 0, "eligible": held["e"] or 0}
        c = self.candidates(now)
        out["candidates"], out["updates"] = len(c["fresh"]), len(c["updates"])
        return out

    def counts(self) -> dict[str, int]:
        out = {}
        for table in ("articles", "versions", "stories", "links", "bulletins",
                      "bulletin_items", "events", "feed_runs"):
            out[table] = self.db.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
        return out


# --- the scheduler's hooks (no-ops without a reservoir file) ------------------------
#
# The scheduler speaks the LEGACY time encoding (service_clock.legacy_now:
# naive, in the process's own zone), while everything inside the reservoir
# is an aware UTC instant and `iso` reads a naive value as UTC. Read at
# face value, a 20:03 completion in a zone five hours behind UTC was stored
# as 20:03 UTC -- five hours early -- which shortened the editor's 24 h
# probable-repeat window and the
# 48 h update window by the station's UTC offset. The hooks resolve a
# naive value in the process zone first (fold honoured, as
# service_clock.from_legacy does); an aware value is unchanged.

def _scheduler_instant(now: datetime) -> datetime:
    return now.astimezone(timezone.utc)


def hook_aired(bulletin_token: str | None, now: datetime, path: Path | None = None) -> bool:
    """news_schedule.on_music_track_start -> confirm_aired. Never raises,
    never creates the file. `now` may be naive (legacy, process zone)."""
    if not bulletin_token or not exists(path):
        return False
    try:
        with Reservoir(path) as r:
            return r.confirm_aired(bulletin_token, _scheduler_instant(now))
    except Exception:  # noqa: BLE001 - the broadcast is complete whatever happens here
        logger.warning("news reservoir: could not confirm bulletin %s aired",
                       str(bulletin_token)[:8], exc_info=True)
        return False


def hook_released(bulletin_token: str | None, now: datetime, reason: str,
                  path: Path | None = None) -> bool:
    """news_schedule._retire_unaired_bulletin -> release. Never raises,
    never creates the file. `now` may be naive (legacy, process zone)."""
    if not bulletin_token or not exists(path):
        return False
    try:
        with Reservoir(path) as r:
            return r.release(bulletin_token, _scheduler_instant(now), reason)
    except Exception:  # noqa: BLE001
        logger.warning("news reservoir: could not release bulletin %s",
                       str(bulletin_token)[:8], exc_info=True)
        return False
