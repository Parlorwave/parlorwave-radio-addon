"""Text news feeds: fetch, parse and profile an RSS or Atom feed whose
items are STORIES (title, summary, article text), as opposed to the
podcast feeds news_bulletins reads for a publisher's own audio.

RSS Newsroom V1, milestone M1. This module is the "Add RSS URL -> Test"
step of a generated briefing source: it tells a person, in facts they
can act on, whether an address is a feed, what kind of feed it is
(headlines only, detailed summaries, full articles), how often it
publishes and with what confidence, which of its stories could air in a
roundup or carry a single-story feature under the terms the operator
declared, and why the rest could not. It also gives the later milestones
(the story reservoir, the editor) their parsed-item shape.

Everything a feed sends is UNTRUSTED DATA:
  * the network path is news_bulletins' vetted seam (public addresses
    only, bounded, no proxy);
  * XML with an entity declaration or an internal DTD subset is refused
    before parsing; ElementTree never resolves external entities;
  * HTML is stripped, scripts and styles dropped with their content;
  * nothing a feed links to is ever followed -- a web page's alternate
    feeds are REPORTED as suggestions, not fetched;
  * text that reads as instructions to software is marked and never
    airs (no model reads it here, so the phrase list is narrow);
  * every text field is capped.

No settings are read or written. No row is created. Nothing here runs
unless a person presses Test or a later milestone calls it.
"""

from __future__ import annotations

import html
import re
import statistics
import urllib.error
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable
from urllib.parse import urljoin

import news_bulletins
import news_editorial
import service_clock

MAX_ITEMS = 100                 # a feed's newest items; more is a back catalogue
MAX_FIELD_CHARS = 60_000        # raw per-field cap before any regex touches it
MAX_RULE_CHARS = 400            # an operator's adapter pattern
SAMPLE_STORIES = 6
DEFAULT_MAX_AGE_H = 24.0
FEATURE_MIN_WORDS, FEATURE_MIN_FACTS = 150, 4
DEPTH_HEADLINE = "headline-only"
DEPTH_SUMMARY = "detailed-summary"
DEPTH_FULL = "full-text"

#: The terms an operator may declare for a source. The notes are plain
#: statements of what each permits; none of this is legal advice, and no
#: source ships as a default. Features (reading an article's own
#: paragraphs) need adaptation rights; a roundup reads headline-level
#: facts with attribution.
LICENCES: dict[str, dict[str, Any]] = {
    "cc-by": {"feature": True,
              "note": "CC BY: reuse and adaptation allowed with attribution "
                      "and an indication of changes."},
    "ogl-v3": {"feature": True,
               "note": "Open Government Licence v3: reuse and adaptation "
                       "allowed with attribution; no personal data."},
    "us-gov-public-domain": {"feature": True,
                             "note": "US Government work: reuse allowed; "
                                     "credit the agency, never imply "
                                     "endorsement."},
    "cc-by-nd": {"feature": False,
                 "note": "CC BY-ND: no derivatives; a story may be cited in "
                         "a roundup with attribution, never read as a "
                         "feature."},
    "personal-only": {"feature": False,
                      "note": "Personal, non-commercial use only: private "
                              "evaluation, never a product default."},
    "unknown": {"feature": False,
                "note": "Terms not declared: roundup with attribution only, "
                        "and the terms are the station's responsibility."},
}

NS = {"atom": "http://www.w3.org/2005/Atom",
      "content": "http://purl.org/rss/1.0/modules/content/",
      "dc": "http://purl.org/dc/elements/1.1/",
      "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
      "rss1": "http://purl.org/rss/1.0/",
      "sy": "http://purl.org/rss/1.0/modules/syndication/",
      "media": "http://search.yahoo.com/mrss/"}
XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"

HTML_SNIFF = re.compile(rb"^\s*(<!--.*?-->\s*)*(<!doctype\s+html|<html)", re.I | re.S)
UNSAFE_XML = re.compile(rb"<!ENTITY|<!DOCTYPE[^>]*\[", re.I)
ALT_LINK = re.compile(r"<link\b[^>]*>", re.I)
TRUNC_MARK = re.compile(
    r"(\[\s*(…|\.\.\.|&hellip;)\s*\]|…|\.\.\.|\b(read more|continue reading|"
    r"read the full (story|article))\b\W*)\s*$", re.I)
WP_FOOTER = re.compile(r"\s*The post .{3,200} appeared first on .{2,120}\.\s*$", re.S)
# A paragraph ends at its </p>, at the next <p> or at the end: feed markup
# that never closes its paragraphs is common, and a pattern that could only
# end at </p> rescanned the rest of the field from every <p> -- quadratic,
# and inside one C call that holds the interpreter lock (seconds per item,
# minutes per feed, every other thread of the add-on waiting).
PARA = re.compile(r"<p\b([^>]*)>(.*?)(?=</p\s*>|<p\b|$)", re.I | re.S)
CAPTION = re.compile(
    r"\b(photo|image|picture|screenshot|video still|illustration) "
    r"(by|from|of|courtesy)\b|used with permission|\bvia wikimedia\b|"
    r"^(photo|image|source|credit)\s*:|\(cc[ -]by[^)]*\)", re.I)
ORIGIN = re.compile(
    r"originally (?:published|appeared) (?:on|in|by|at)\s*(?:<a[^>]*>)?\s*"
    r"([^<.]{2,60})", re.I)
BOILER = re.compile(
    r"^(image credit|credit:|photo:|related terms|share|details|last updated|"
    r"editor:|media contact|contact:|for more information|learn more|follow|"
    r"subscribe|read the full|watch|listen)\b", re.I)
PREFIX = re.compile(
    r"^(breaking( news)?|live|watch|update[d]?|exclusive|just in|video|listen)"
    r"\s*[:\-–|]\s*", re.I)
FIRST_PERSON = re.compile(r"\b(I|me|my|I'm|I've|we|our)\b")
META = re.compile(
    r"\b(this (hubble |webb )?(image|photo|picture)|image features|apod|"
    r"looks at|explains|explainer|analysis:|watch:|listen:|in pictures|"
    r"live updates|quiz|podcast|newsletter|sign up|click|subscribe)\b", re.I)
PERSONAL = re.compile(
    r"\b(murder\w*|sentenc\w*|jailed|convicted|court of appeal|guilty|charged|"
    r"prosecut\w*|inquest|killed|victim|offender|trial)\b", re.I)
#: Narrow on purpose: no model reads feed text in V1, so only explicit
#: attempts to address software are marked (the R2 list dropped a real
#: story about "AI assistants" and a health piece with "instructions:").
INJECTION = re.compile(
    r"(ignore (all |any |the )?(previous|prior|above) (instructions?|prompts?)|"
    r"disregard (the |all |any )?(previous|prior|above) (instructions?|prompts?)|"
    r"\bsystem prompt\b|\byou are (now )?(an?|the) (ai|assistant|language model)\b|"
    r"\bjailbreak\b|say the following|read (this|the following) (aloud|verbatim)|"
    r"note to (the )?(ai|assistant|model)\b|<\s*/?\s*(script|system)\b)", re.I)
ABBR = re.compile(
    r"(?:\b(?:Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept?|Oct|Nov|Dec|Mr|Mrs|Ms|Dr|St|Sen|"
    r"Rep|Gov|Gen|Col|Lt|Sgt|No|vs|etc|Inc|Ltd|Co|Corp|Jr|Sr)|\b[A-Z]|\b[ap]\.m|"
    r"\bU\.S|\bU\.K)\.$")


class TextFeedError(news_bulletins.FeedError):
    """A refusal with a code a UI can switch on and a sentence a person
    can read. `detail` carries facts (suggested feeds, the HTTP status)."""

    def __init__(self, code: str, message: str, **detail: Any):
        super().__init__(message)
        self.code, self.message, self.detail = code, message, detail


# --- text helpers --------------------------------------------------------------

def clean(s: str | None) -> str:
    """Plain text from feed markup. Scripts, styles and frames go WITH
    their content, twice (once for literal tags, once for entity-escaped
    ones), then every tag; image-credit parentheticals are dropped;
    non-printables go; whitespace collapses."""
    s = (s or "")[:MAX_FIELD_CHARS]
    s = re.sub(r"(?is)<(script|style|iframe|object)\b.*?(</\1\s*>|$)", " ", s)
    s = html.unescape(re.sub(r"<[^>]+>", " ", s))
    s = re.sub(r"(?is)<(script|style|iframe|object)\b.*?(</\1\s*>|$)", " ", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"\(Image credit:[^)]*\)", "", s)
    s = "".join(ch for ch in s if ch.isprintable())
    return re.sub(r"\s+", " ", s).strip()


def split_sentences(s: str) -> list[str]:
    """Never ends a sentence on an abbreviation or an initial ("Nov. 10",
    "10:40 a.m. EST", "the U.S. Senate", "M. T. Anderson")."""
    out: list[str] = []
    for part in re.split(r"(?<=[.!?])\s+", (s or "").strip()):
        # ABBR is anchored at the end, so only the tail can match; searching
        # the whole growing sentence made a run of initials quadratic
        if out and ABBR.search(out[-1], max(0, len(out[-1]) - 40)):
            out[-1] += " " + part
        elif part:
            out.append(part)
    return out


def nwords(s: str | None) -> int:
    return len((s or "").split())


def truncated(text: str | None) -> bool:
    return bool(TRUNC_MARK.search(text or ""))


#: A 12-HOUR RSS DATE: "Sat, 07 Nov 2026 09:00 AM EST" (a regional news feed).
#: Not RFC 822, and the mail parser misreads it quietly: it takes "AM" for
#: the zone, drops "EST" and returns a time with no zone -- which this
#: module refuses, so every story of such a feed was "undated" and none
#: could air. Accepting that naive value would have been worse: every PM
#: story twelve hours early and every one off by its zone's offset. So the form has
#: its own narrow path, tried first, and nothing else changes.
AMPM_DATE = re.compile(
    r"^(?:[A-Za-z]{3,9},?\s+)?(\d{1,2})\s+([A-Za-z]{3,9})\.?,?\s+(\d{4})\s+"
    r"(\d{1,2}):(\d{2})(?::(\d{2}))?\s*([AaPp])\.?\s?[Mm]\.?\s+"
    r"([A-Za-z]{1,5}|[+-]\d{4})$")
MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
     "nov", "dec"), start=1)}
#: The zone names such a stamp carries and the offset each one STATES.
#: The stated offset is the instant, always (RFC 822, and the Owner's
#: rule, 2026-11-08): "EST" is UTC-05:00 and "EDT" is UTC-04:00 whatever
#: the calendar says, so the repeated hour of an autumn night is two
#: instants (1:30 AM EDT, then 1:30 AM EST) and a label the season
#: contradicts is read as written, not re-inferred from a zone database.
#: A generic name ("CT", "ET") states no offset and is refused.
US_ZONES: dict[str, float] = {
    "EST": -5, "EDT": -4, "CST": -6, "CDT": -5, "MST": -7, "MDT": -6,
    "PST": -8, "PDT": -7, "AKST": -9, "AKDT": -8, "HST": -10,
    "UT": 0, "UTC": 0, "GMT": 0, "Z": 0}


def _ampm_date(m: re.Match) -> datetime | None:
    """The instant a 12-hour stamp names, in UTC, or None when any part
    of it is not a real time (13 PM, 30 February, an unknown zone)."""
    day, mon, year, hh, mm, ss, ap, zone = m.groups()
    month, hour = MONTHS.get(mon[:3].lower()), int(hh)
    if month is None or not 1 <= hour <= 12:
        return None
    hour = hour % 12 + (12 if ap.lower() == "p" else 0)
    try:
        wall = datetime(int(year), month, int(day), hour, int(mm), int(ss or 0))
    except ValueError:
        return None
    if zone[0] in "+-":
        sign = -1 if zone[0] == "-" else 1
        offset = timedelta(minutes=sign * (int(zone[1:3]) * 60 + int(zone[3:5])))
        if abs(offset) > timedelta(hours=14):
            return None
    else:
        known = US_ZONES.get(zone.upper())
        if known is None:
            return None
        offset = timedelta(hours=known)
    return wall.replace(tzinfo=timezone(offset)).astimezone(timezone.utc)


def parse_date(s: str | None, tz_hours: float = 0) -> tuple[datetime | None, bool]:
    """RFC 822 (RSS), ISO 8601 (Atom), a 12-hour stamp with a US zone name
    ("Sat, 07 Nov 2026 09:00 AM EST", see AMPM_DATE) or a bare day
    ("Friday 6 November 2026"). Returns (UTC datetime or None, date_only).
    A date without a zone is refused as a time: the hour would be
    meaningless. A bare day is placed at local noon and flagged, so
    freshness is +-12 h."""
    s = (s or "").strip()[:80]
    if not s:
        return None, False
    ampm = AMPM_DATE.match(s)
    if ampm:
        return _ampm_date(ampm), False
    for parse in (parsedate_to_datetime,
                  lambda v: datetime.fromisoformat(v.replace("Z", "+00:00"))):
        try:
            d = parse(s)
        except (TypeError, ValueError, IndexError, OverflowError):
            continue
        if d is None or d.tzinfo is None:
            return None, False
        return d.astimezone(timezone.utc), False
    m = re.match(r"^(?:[A-Za-z]+,?\s+)?(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})$", s)
    if m:
        try:
            d = datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)} 12:00",
                                  "%d %B %Y %H:%M")
        except ValueError:
            return None, False
        zone = timezone(timedelta(hours=float(tz_hours or 0)))
        return d.replace(tzinfo=zone).astimezone(timezone.utc), True
    return None, False


def text_of(raw: str | None) -> tuple[str, int]:
    """(plain text, paragraph count). Paragraph marks are counted before
    the tags go."""
    raw = (raw or "")[:MAX_FIELD_CHARS]
    paras = len(re.findall(r"<p[\s>]", raw, re.I)) or (1 if raw.strip() else 0)
    return WP_FOOTER.sub("", clean(raw)), paras


def article_paragraphs(raw: str | None) -> list[str]:
    """The article's OWN paragraphs: complete sentences only. Captions
    (by markup class or by wording -- often not under the feed's licence),
    page furniture, cut-off and very short blocks are dropped."""
    raw = (raw or "")[:MAX_FIELD_CHARS]
    blocks = [(attrs, clean(b)) for attrs, b in PARA.findall(raw)] or [("", clean(raw))]
    out: list[str] = []
    for attrs, b in blocks:
        b = re.sub(r"\s+([,.;:!?])", r"\1", WP_FOOTER.sub("", b)).strip()
        if "caption" in attrs.lower() or CAPTION.search(b):
            continue
        if (not b or BOILER.search(b) or truncated(b) or nwords(b) < 12
                or b[-1:] not in ".!?”\"'"):
            continue
        out.append(b)
    return out


# --- parse (pure: no network) --------------------------------------------------

def _alternates(head: bytes, base_url: str) -> list[str]:
    """Feed addresses an HTML page advertises. Reported, never fetched."""
    alts: list[str] = []
    for tag in ALT_LINK.findall(head.decode("utf-8", "replace")):
        if (re.search(r"rel=[\"']?alternate", tag, re.I)
                and re.search(r"(rss|atom)\+xml", tag, re.I)):
            m = re.search(r"href=[\"']([^\"']+)", tag, re.I)
            if m:
                href = html.unescape(m.group(1))[:500]
                if href.lower().startswith(("http://", "https://", "/")):
                    alts.append(urljoin(base_url, href))
    return alts[:5]


def _atom_link(el) -> str:
    for link in el.findall("atom:link", NS):
        if link.get("rel", "alternate") == "alternate" and link.get("href"):
            return link.get("href").strip()[:500]
    link = el.find("atom:link", NS)
    return (link.get("href") or "").strip()[:500] if link is not None else ""


def _text(el, path: str) -> str | None:
    v = el.findtext(path, namespaces=NS)
    return v[:MAX_FIELD_CHARS] if v is not None else None


def _item(kind: str, it) -> dict[str, Any]:
    if kind == "atom":
        title, link, guid = _text(it, "atom:title"), _atom_link(it), _text(it, "atom:id")
        date = _text(it, "atom:published") or _text(it, "atom:updated")
        updated = _text(it, "atom:updated")
        summary_raw, content_raw = _text(it, "atom:summary"), _text(it, "atom:content")
        cats = [c.get("term") for c in it.findall("atom:category", NS) if c.get("term")]
        media = bool(it.findall("atom:link[@rel='enclosure']", NS))
        author = _text(it, "atom:author/atom:name")
    else:
        p = "rss1:" if kind == "rdf" else ""
        title, link = _text(it, f"{p}title"), (_text(it, f"{p}link") or "")
        guid = _text(it, "guid") if kind == "rss" else it.get(f"{{{NS['rdf']}}}about")
        date, updated = _text(it, "pubDate") or _text(it, "dc:date"), None
        summary_raw, content_raw = _text(it, f"{p}description"), _text(it, "content:encoded")
        cats = [clean(c.text) for c in it.findall("category") if c.text]
        media = (it.find("enclosure") is not None
                 or it.find("media:content", NS) is not None)
        author = _text(it, "dc:creator") or _text(it, "author")
    return {"title_raw": title or "", "link": (link or "").strip()[:500],
            "guid": (guid or "").strip()[:500], "date": date, "updated": updated,
            "summary_raw": summary_raw or "", "content_raw": content_raw or "",
            "categories": [c[:60] for c in cats[:8]], "media": media,
            "author": clean(author)[:80] if author else None}


def parse_text_feed(body: bytes, base_url: str = "") -> dict[str, Any]:
    """RSS 2.0, Atom or RSS 1.0 (RDF) -> {format, title, link, language,
    generator, declared, items}. PURE. Refuses an HTML page (with the
    feeds it advertises as suggestions), XML with entity declarations,
    malformed XML, and XML that is neither RSS nor Atom."""
    head = body[:65536]
    if HTML_SNIFF.match(head):
        alts = _alternates(head, base_url)
        raise TextFeedError(
            "not_a_feed",
            "This address is a web page, not an RSS or Atom feed."
            + (" The page lists these feeds." if alts else
               " The page does not list a feed."),
            suggestions=alts)
    if UNSAFE_XML.search(head):
        raise TextFeedError("unsafe_xml", "The feed declares XML entities, "
                            "which are not accepted.")
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        raise TextFeedError("unparseable",
                            f"The feed is not valid XML ({str(exc)[:120]}).")
    tag = root.tag.split("}")[-1].lower()
    declared: dict[str, str] = {}
    if tag == "rss":
        ch = root.find("channel")
        if ch is None:
            raise TextFeedError("unparseable", "RSS document without a channel.")
        kind, raw = "rss", ch.findall("item")
        meta = {"title": clean(ch.findtext("title")),
                "link": (ch.findtext("link") or "").strip()[:500],
                "language": (ch.findtext("language") or "")[:16] or None,
                "generator": clean(ch.findtext("generator"))[:80] or None}
        for key, path in (("ttl", "ttl"), ("update_period", "sy:updatePeriod"),
                          ("update_frequency", "sy:updateFrequency")):
            v = ch.findtext(path, namespaces=NS)
            if v and v.strip():
                declared[key] = v.strip()[:20]
    elif tag == "feed":
        kind, raw = "atom", root.findall("atom:entry", NS)
        meta = {"title": clean(root.findtext("atom:title", namespaces=NS)),
                "link": _atom_link(root),
                "language": (root.get(XML_LANG) or "")[:16] or None,
                "generator": clean(root.findtext("atom:generator", namespaces=NS))[:80] or None}
    elif tag == "rdf":
        ch = root.find("rss1:channel", NS)
        kind, raw = "rdf", root.findall("rss1:item", NS)
        meta = {"title": clean(ch.findtext("rss1:title", namespaces=NS)) if ch is not None else "",
                "link": ((ch.findtext("rss1:link", namespaces=NS) or "").strip()[:500]
                         if ch is not None else ""),
                "language": None, "generator": None}
    else:
        raise TextFeedError("not_a_feed", "The XML document is not RSS or "
                            f"Atom (root element '{tag[:40]}').")
    items = [_item(kind, it) for it in raw[:MAX_ITEMS]]
    return {"format": kind, **meta, "declared": declared, "items": items,
            "truncated_list": len(raw) > MAX_ITEMS}


# --- per-item analysis ---------------------------------------------------------

def _rule(rules: dict[str, Any], key: str) -> re.Pattern | None:
    pat = rules.get(key)
    if not pat or not isinstance(pat, str):
        return None
    try:
        return re.compile(pat[:MAX_RULE_CHARS], re.I)
    except re.error:
        return None


def analyse_item(x: dict[str, Any], now: datetime,
                 rules: dict[str, Any] | None = None) -> dict[str, Any]:
    """One parsed item -> facts about it. `rules` is the source's adapter
    (M2 stores it per source): max_age_h, exclude, link_include,
    no_personal, summary (False: the description is page markup),
    tz_hours, name/short/site (for republication detection)."""
    rules = rules or {}
    title = PREFIX.sub("", clean(x["title_raw"]))[:200]
    summary, _ = text_of(x["summary_raw"])
    if rules.get("summary") is False:
        summary = ""
    content, _ = text_of(x["content_raw"])
    body = article_paragraphs(x["content_raw"]) if x["content_raw"] else []
    pub, date_only = parse_date(x["date"], rules.get("tz_hours") or 0)
    s_cut, c_cut = truncated(summary), truncated(content)
    if (content and summary
            and content.startswith(summary.rstrip(".…[] ")[:80])
            and nwords(content) <= nwords(summary) + 5):
        content = ""                 # the "content" is the summary again
    joined = " ".join(body)
    best = joined if body and nwords(joined) > nwords(summary) else summary
    facts = [s for s in split_sentences(best)
             if s.endswith((".", "!")) and nwords(s) >= 6
             and not FIRST_PERSON.search(s) and not META.search(s)]
    blob = title + " " + summary
    origin = ORIGIN.search((x["content_raw"] or "")[:MAX_FIELD_CHARS])
    own = {str(n).lower() for n in (rules.get("site"), rules.get("name"),
                                    rules.get("short")) if n}
    republished = bool(origin) and origin.group(1).strip().lower() not in own
    exclude, link_inc = _rule(rules, "exclude"), _rule(rules, "link_include")
    rule = (
        "excluded by source rule" if exclude and exclude.search(blob)
        else "outside the source's link rule"
        if link_inc and not link_inc.search(x["link"] or "")
        else "names private individuals"
        if rules.get("no_personal") and PERSONAL.search(blob) else None)
    age_h = round((now - pub).total_seconds() / 3600, 2) if pub else None
    # Newsroom V1.1: not every item of a news site is news (deals, gift and
    # buying guides, product reviews, promotional lists). Deterministic,
    # conservative, no model; an excluded story is ineligible like a story
    # a source rule filtered, so it is never offered and never aired.
    editorial = news_editorial.classify(title, summary, x["categories"], x["link"],
                                        skip_notices=bool(rules.get("skip_notices")))
    return {"title": title, "link": x["link"], "guid": x["guid"],
            "author": x.get("author"),
            "published_at": pub.isoformat(timespec="seconds") if pub else None,
            "date_only": date_only, "age_h": age_h,
            "words_title": nwords(title), "words_summary": nwords(summary),
            "words_content": nwords(joined), "paragraphs": len(body),
            "body": body, "rule": rule, "editorial": editorial,
            "notice": news_editorial.is_notice(title, summary),
            "republished_from": origin.group(1).strip()[:60] if republished else None,
            "summary_truncated": s_cut, "content_truncated": c_cut,
            "factual_sentences": len(facts), "media": x["media"],
            "categories": x["categories"],
            "injection": bool(INJECTION.search(title + " " + summary + " "
                                               + content[:2000])),
            "summary": summary[:1200], "content": content}


def frequency(stamped: list[dict[str, Any]], now: datetime, n_items: int,
              date_only: bool) -> dict[str, Any]:
    """Stories per day from ONE snapshot, with its limits stated: a feed
    shows only its newest N items, so the observed window is short for a
    busy feed and long for a quiet one, and lulls are invisible."""
    if len(stamped) < 2:
        return {"per_day": None, "confidence": "none",
                "newest_age_h": stamped[0]["age_h"] if stamped else None,
                "basis": f"{len(stamped)} timed stories",
                "limits": "Too few timed stories to estimate."}
    ts = sorted(datetime.fromisoformat(i["published_at"]) for i in stamped)
    span_h = (ts[-1] - ts[0]).total_seconds() / 3600
    gaps = [(b - a).total_seconds() / 3600 for a, b in zip(ts, ts[1:])]
    newest = (now - ts[-1]).total_seconds() / 3600
    per_day = (len(ts) - 1) / span_h * 24 if span_h > 0 else None
    last24 = sum(1 for t in ts if (now - t).total_seconds() <= 86400)
    conf = ("low" if date_only or len(ts) < 6 or span_h < 3 else
            "medium" if len(ts) < 15 or span_h < 12 or span_h > 24 * 14
            else "high")
    limits = [f"One snapshot of the newest {n_items} stories, spanning {span_h:.1f} h."]
    if span_h < 24:
        limits.append("Shorter than a day, so night-time and weekend lulls are not seen.")
    if date_only:
        limits.append("Dates only; hourly patterns are unknown.")
    return {"per_day": round(per_day, 1) if per_day else None,
            "last_24h": last24, "median_gap_h": round(statistics.median(gaps), 2),
            "newest_age_h": round(newest, 2), "span_h": round(span_h, 1),
            "confidence": conf, "basis": f"{len(ts)} timed stories",
            "limits": " ".join(limits)}


# --- fetch (through the vetted seam) ------------------------------------------

def _fetch(url: str) -> dict[str, Any]:
    """{body, final_url, content_type, redirected} through news_bulletins'
    network seam: public addresses only, bounded, every hop vetted."""
    import io
    import time
    buf = io.BytesIO()
    deadline = time.monotonic() + news_bulletins.FEED_TOTAL_S
    with news_bulletins._http_open(url, news_bulletins.FEED_TIMEOUT_S) as resp:
        final = resp.geturl() if hasattr(resp, "geturl") else url
        ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        news_bulletins._stream_capped(resp, news_bulletins.FEED_MAX_BYTES,
                                      buf.write, deadline)
    return {"body": buf.getvalue(), "final_url": final or url,
            "content_type": ctype, "redirected": bool(final) and final != url}


_HTTP_WORDS = {401: "The feed needs a login.",
               403: "The server refused access to the feed.",
               404: "There is no feed at this address (404).",
               410: "The feed has been removed (410).",
               429: "The server is rate-limiting requests; try later."}


def _fetch_error(exc: Exception) -> TextFeedError:
    """Every way a fetch can fail, as a code and a sentence. A blocked
    address and an oversized body each keep their own code: neither is
    "unreachable", and saying so would send a person to check the one
    thing that was not wrong."""
    if isinstance(exc, TextFeedError):
        return exc
    if isinstance(exc, news_bulletins.BlockedDestination):
        return TextFeedError("blocked_address", str(exc))
    if isinstance(exc, news_bulletins.PayloadTooLarge):
        return TextFeedError("feed_too_large",
                             "The feed is larger than %d MB; it was not downloaded."
                             % (news_bulletins.FEED_MAX_BYTES // (1024 * 1024)))
    if isinstance(exc, urllib.error.HTTPError):
        code = int(getattr(exc, "code", 0) or 0)
        msg = _HTTP_WORDS.get(code, f"The server answered {code}."
                              + (" It may be temporarily down." if code >= 500 else ""))
        return TextFeedError(f"http_{code}", msg, http_status=code)
    if isinstance(exc, news_bulletins.FeedError):
        return TextFeedError("bad_address", str(exc)[:200])
    return TextFeedError("unreachable",
                         "The address did not answer: " + str(exc)[:160])


# --- the profile ---------------------------------------------------------------

def inspect(feed_url: str, rules: dict[str, Any] | None = None,
            now: datetime | None = None,
            fetch_fn: Callable[[str], dict[str, Any]] | None = None
            ) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    """(fetch facts, parsed feed, analysed items). Raises TextFeedError.
    The shape the reservoir (M3) ingests from."""
    now = now or _now()
    try:
        got = (fetch_fn or _fetch)(feed_url)
    except Exception as exc:  # noqa: BLE001 - every network shape, coded
        raise _fetch_error(exc)
    feed = parse_text_feed(got["body"], got.get("final_url") or feed_url)
    items = [analyse_item(x, now, rules) for x in feed["items"]]
    return got, feed, items


def profile(feed_url: str, rules: dict[str, Any] | None = None,
            now: datetime | None = None,
            fetch_fn: Callable[[str], dict[str, Any]] | None = None) -> dict[str, Any]:
    """The person's Test result for a text feed. Always a dict: `ok`,
    `errors` (coded, with sentences), `warnings` (sentences), and on
    success the feed's facts, depth class, frequency with confidence,
    declared licence and what it permits, story counts by suitability,
    and up to six sample stories. Bounded: no raw body, no full item
    list. Writes nothing."""
    rules = dict(rules or {})
    now = now or _now()
    out: dict[str, Any] = {"ok": False, "feed_url": feed_url,
                           "checked_at": now.isoformat(timespec="seconds"),
                           "errors": [], "warnings": []}
    try:
        got, feed, items = inspect(feed_url, rules, now, fetch_fn)
    except TextFeedError as exc:
        out["errors"].append({"code": exc.code, "message": exc.message,
                              **exc.detail})
        return out
    W = out["warnings"]
    out.update(final_url=got.get("final_url") or feed_url,
               content_type=got.get("content_type") or "",
               bytes=len(got.get("body") or b""), format=feed["format"],
               feed_title=feed["title"], site=feed["link"],
               language=feed["language"], generator=feed["generator"],
               declared=feed["declared"], item_count=len(items))
    if got.get("redirected"):
        W.append(f"Redirected to {out['final_url']}; save the final address.")
    if feed.get("truncated_list"):
        W.append(f"Only the newest {MAX_ITEMS} stories were read.")
    if not items:
        out["errors"].append({"code": "empty",
                              "message": "The feed is valid but has no stories."})
        return out
    # timestamps and frequency
    stamped = [i for i in items if i["published_at"]]
    future = [i for i in stamped if i["age_h"] < -0.25]
    date_only = sum(1 for i in items if i["date_only"])
    out["timestamps"] = {"with_time": len(stamped), "of": len(items),
                         "date_only": date_only, "future": len(future)}
    if len(stamped) < len(items):
        W.append(f"{len(items) - len(stamped)} of {len(items)} stories have no "
                 "usable publication time; they cannot be checked for "
                 "freshness and will not air.")
    if date_only:
        W.append("Publication times are dates only (no time of day); "
                 "freshness is approximate (±12 h).")
    if future:
        W.append(f"{len(future)} stories are dated in the future; those are "
                 "not trusted as fresh.")
    out["frequency"] = frequency(stamped, now, len(items), date_only > 0)
    newest = out["frequency"].get("newest_age_h")
    if newest is not None and newest > 72:
        W.append(f"The newest story is {newest / 24:.0f} days old; the feed "
                 "may be inactive.")
    # depth
    best = [max(i["words_summary"], i["words_content"]) for i in items]
    cont = [i["words_content"] for i in items]
    trunc = sum(1 for i in items if i["summary_truncated"] or i["content_truncated"])
    med_best, med_cont = statistics.median(best), statistics.median(cont)
    if (med_cont >= FEATURE_MIN_WORDS
            and sum(i["content_truncated"] for i in items) <= len(items) * 0.3):
        depth = DEPTH_FULL
    elif med_best >= 8:
        depth = DEPTH_SUMMARY
    else:
        depth = DEPTH_HEADLINE
    out["depth"] = {"class": depth,
                    "median_words_summary": statistics.median(i["words_summary"] for i in items),
                    "median_words_content": med_cont, "median_words_best": med_best,
                    "truncated_items": trunc,
                    "with_full_text": sum(1 for c in cont if c >= FEATURE_MIN_WORDS),
                    "media_items": sum(1 for i in items if i["media"])}
    if trunc:
        W.append(f"{trunc} of {len(items)} stories are cut off in the feed "
                 "(they end in '…' or 'Read more'); only their complete "
                 "sentences can be read.")
    if depth == DEPTH_HEADLINE:
        W.append("The feed gives headlines only: good for a quick roundup, "
                 "not for detail.")
    thin_media = sum(1 for i in items
                     if i["media"] and max(i["words_summary"], i["words_content"]) < 20)
    if thin_media > len(items) / 2:
        W.append("Most items are audio, video or image posts with little "
                 "text; spoken summaries will be thin.")
    ruled = sum(1 for i in items if i["rule"])
    if ruled:
        W.append(f"{ruled} of {len(items)} items are filtered by this "
                 "source's rules.")
    inj = sum(1 for i in items if i["injection"])
    if inj:
        W.append(f"{inj} stories contain text that looks like instructions "
                 "to software; they are never aired.")
    dupes = len(items) - len({(i["guid"] or i["link"] or i["title"]) for i in items})
    if dupes:
        W.append(f"{dupes} stories repeat another story's identity in the "
                 "same feed.")
    if not feed["title"]:
        W.append("The feed has no title; you will need to name the source.")
    # terms and suitability
    lic = str(rules.get("licence") or "unknown")
    terms = LICENCES.get(lic) or LICENCES["unknown"]
    out["licence"] = {"declared": lic if lic in LICENCES else "unknown",
                      "feature_use": bool(terms["feature"]), "note": terms["note"]}
    try:
        max_age = float(rules.get("max_age_h") or DEFAULT_MAX_AGE_H)
    except (TypeError, ValueError):
        max_age = DEFAULT_MAX_AGE_H
    for i in items:
        fresh = i["age_h"] is not None and -0.25 <= i["age_h"] <= max_age
        why_not = ("no time" if i["age_h"] is None else "stale" if not fresh
                   else "instructions in text" if i["injection"]
                   else i["editorial"] if i["editorial"]
                   else i["rule"] if i["rule"]
                   else None if i["title"] else "no title")
        i["roundup_ok"] = why_not is None and (i["words_summary"] >= 8
                                               or i["words_title"] >= 5)
        deep = (why_not is None and i["words_content"] >= FEATURE_MIN_WORDS
                and not i["content_truncated"]
                and i["factual_sentences"] >= FEATURE_MIN_FACTS)
        i["feature_ok"] = deep and bool(terms["feature"]) and not i["republished_from"]
        i["suitability"] = ("feature + roundup" if i["feature_ok"]
                            else "roundup (deep, terms block a feature)" if deep
                            else "roundup" if i["roundup_ok"]
                            else f"not airable: {why_not or 'too thin'}")
    out["stories"] = {
        "roundup": sum(1 for i in items if i["roundup_ok"]),
        "feature": sum(1 for i in items if i["feature_ok"]),
        "feature_terms_blocked": sum(1 for i in items
                                     if i["suitability"].startswith("roundup (deep")),
        "not_airable": sum(1 for i in items
                           if i["suitability"].startswith("not airable"))}
    keys = ("title", "published_at", "age_h", "words_summary", "words_content",
            "paragraphs", "summary_truncated", "content_truncated",
            "factual_sentences", "suitability")
    ranked = sorted(items, key=lambda i: i["age_h"] if i["age_h"] is not None else 1e9)
    out["sample"] = [{k: i[k] for k in keys} for i in ranked[:SAMPLE_STORIES]]
    # Newsroom V1.1: WHAT IS NOT NEWS, counted, with the reason and a couple
    # of headlines each, so the person sees exactly what the filter took.
    filt: dict[str, list[str]] = {}
    for i in items:
        if i["editorial"]:
            filt.setdefault(i["editorial"], []).append(i["title"])
    out["filtered"] = {
        "count": sum(len(v) for v in filt.values()),
        "reasons": [{"reason": r, "count": len(t), "examples": t[:2]}
                    for r, t in sorted(filt.items(), key=lambda kv: -len(kv[1]))],
        # routine notices are counted whether or not this feed skips them,
        # so the choice can be made from the Test
        "notices": sum(1 for i in items if i["notice"]),
        "skip_notices": bool(rules.get("skip_notices"))}
    if filt:
        W.append(f"{out['filtered']['count']} of {len(items)} items are not "
                 "news for a bulletin (" + ", ".join(
                     f"{len(t)} {r}" for r, t in filt.items())
                 + "); they are never aired.")
    # READABLE IS NOT AIRABLE. A feed can parse perfectly and still give a
    # bulletin nothing (every story undated, stale or filtered); the Test
    # says which, in one verdict and the reasons counted.
    words = {"no time": "no usable publication time",
             "stale": f"older than {max_age:g} hours",
             "instructions in text": "text addressed to software",
             "no title": "no headline", "too thin": "too little text"}
    why: dict[str, int] = {}
    for i in items:
        if i["suitability"].startswith("not airable: "):
            r = i["suitability"][len("not airable: "):]
            why[r] = why.get(r, 0) + 1
    reasons = [{"reason": r, "label": words.get(r, r), "count": n}
               for r, n in sorted(why.items(), key=lambda kv: -kv[1])]
    can_air = out["stories"]["roundup"]
    out["airable"] = {"verdict": "airable" if can_air else "none_airable",
                      "stories": can_air, "of": len(items), "reasons": reasons}
    if can_air == 0:
        if reasons and reasons[0]["reason"] != "stale":
            W.append("None of its stories can air right now: " + "; ".join(
                f"{x['count']} {x['label']}" for x in reasons[:3]) + ".")
        else:
            W.append(f"No story is fresh enough (newer than {max_age:g} h) to air "
                     "right now.")
    out["ok"] = True
    return out


def _now() -> datetime:
    ref = service_clock.now()
    if ref.tzinfo is None:
        ref = ref.astimezone(timezone.utc)
    return ref.astimezone(timezone.utc)
