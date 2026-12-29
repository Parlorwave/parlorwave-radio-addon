"""The editor: what one generated bulletin says, from the reservoir.

RSS Newsroom V1, milestone M4. Deterministic, no model. Given the
reservoir's candidates at a moment, the station's text sources and a
length, it decides one of three things and composes the script:

  roundup   at least MIN_STORIES genuinely new stories or strict updates:
            the R2 Format C shape (code-owned frames, the feeds' own
            sentences verbatim), with an UPDATE segment for stories that
            aired before and gained a fact;
  feature   fewer than that, but one fresh story is deep enough (>= 150
            words of complete article paragraphs, >= 4 factual sentences,
            not cut off) AND its source's declared terms allow an adapted
            reading: a dedicated single-story bulletin read from its own
            paragraphs, author and licence credited;
  skip      otherwise, with a reason code. A lone thin story is HELD (it
            stays a candidate for the next slot), never padded out.

LENGTHS ARE CEILINGS, NEVER QUOTAS. Short, Medium and Long bound the
words; when material runs out the bulletin is shorter and
`plan["underfilled"]` says by how much. Nothing is invented to fill time.

NON-REPETITION. Candidates come from the reservoir (stories not yet
aired, or aired and holding a strict update, or -- with
bulletins.story_reuse_hours above 0 -- aired at least that long ago and
still fresh: a rerun, which ranks after every new story). A fresh story that is a
probable repeat of one aired in the last 24 h -- topic overlap AND a
shared DISTINCTIVE anchor (a name or number carried by at most two
current stories, so a town name every local story carries proves
nothing) -- is set aside with that evidence when it adds no fact. When it
does add one, the evidence is too weak to call it an update, so it airs
as an ordinary story and never under "An update on a story we reported
earlier". Only the reservoir's strict evidence frames an update.

VERBATIM. Every story sentence is a feed sentence (after `speak`, which
only drops quotes and dashes and closes the sentence); frames carry no
numbers. `plan["checks"]` lists any violation; the producer must not
render a plan whose checks are not empty.

Inputs: a `news_reservoir.Reservoir`, the sources as
`{source_id: {name, licence, site?, short?, tech?, credit?}}` (M2
entries; `site`/`short` default from `name`), an aware `now` in the
STATION's zone (greetings, the spoken clock and "today" are judged in
it), and a length name. Output: a plan dict the producer (M5) renders
and records with `reservoir.select(bid, slot, kind, plan["picks"], ...)`.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Any

import news_reservoir as R

DURATIONS = {"short": 150, "medium": 290, "long": 520}      # words; ~152 wpm
FEATURE_WORDS = {"short": 190, "medium": 300, "long": 450}
MIN_STORIES = 2
MAX_TITLE, MAX_SUMMARY = 200, 600
REPEAT_WINDOW_H = 24.0
COMMON_ANCHOR_STORIES = 3            # an anchor in this many stories proves nothing

LEAD_FRAMES = ["Our top story, from {name}.", "Also {when}, from {short}.",
               "And from {short} {when}."]
HEADLINE_FRAME = "In other news from {short}."
STORY_FRAME = "Elsewhere, from {short}."
TECH_FRAME = "Now, technology."
UPDATE_FRAME = "An update on a story we reported earlier, from {short}."
FEATURE_CREDIT = {
    "cc-by": ("This story is adapted from {name}{by}, published under a Creative "
              "Commons Attribution licence. The full report is on the {site} website."),
    "us-gov-public-domain": "That report is from {name}. The full release is on the {site} website.",
    "ogl-v3": ("Government items contain public sector information licensed under the "
               "Open Government Licence, version three."),
}
DEFAULT_CREDIT = {
    "ogl-v3": ("Government items contain public sector information licensed under the "
               "Open Government Licence, version three."),
}

# skip reason codes (M6 maps them into the schedule's SKIPPED record)
NOTHING_NEW = "nothing_new"
SINGLE_THIN_STORY_HELD = "single_thin_story_held"
NO_AIRABLE_COPY = "no_airable_copy"
ALL_FEEDS_FAILED = "all_feeds_failed"

QUESTION_OPENERS = ("who ", "why ", "what ", "how ", "was ", "would ", "is ", "are ",
                    "can ", "should ", "where ", "when ")
#: first person in any capitalisation, never the country: "US" / "U.S." are not "us"
FIRST_PERSON = re.compile(r"\b(?:[Ww]e|[Oo]ur|[Oo]urs|I|I'm|I've|[Mm]y|me)\b|\bus\b")
META = re.compile(
    r"\b(this (hubble |webb )?(image|photo|picture)|image features|apod|looks at|"
    r"explains|explainer|analysis:|watch:|listen:|in pictures|live updates|quiz|"
    r"podcast|newsletter|sign up|click|subscribe)\b", re.I)
RELDAY = re.compile(
    r"\b(today|tonight|yesterday|tomorrow|this (morning|afternoon|evening)|"
    r"last night|earlier today)\b", re.I)
ANAPHORA = re.compile(
    r"^(the (move|results?|decision|vote|announcement|deal|incident|attack|plan|"
    r"report|ruling|case)|it|this|that|they|he|she|these|those|the (man|woman|"
    r"group|company|firm))\b", re.I)
TECH = re.compile(
    r"\b(AI|tech|technology|data cent(re|er)s?|chips?|software|cyber\w*|apps?|"
    r"internet|online|crypto\w*|robot\w*|smartphones?|Musk|Tesla|Google|Apple|"
    r"Microsoft|OpenAI|Meta|Amazon|Nvidia|Nintendo)\b")
SIGNIFICANT = re.compile(
    r"\b(resign\w*|killed|dead|deaths?|election|elected|defeats?|wins?|president|"
    r"prime minister|war|ceasefire|truce|earthquake|flood\w*|storm|hurricane|"
    r"attack\w*|strikes?|protests?|threats?|court|ruling|commutes?|impeach\w*|"
    r"collapse)\b", re.I)
UNCERTAIN = ("possible", "possibly", "likely", "may", "might", "could", "expected",
             "alleged", "allegedly", "suspected", "reportedly", "unconfirmed",
             "appears", "believed")
ONES = ("zero one two three four five six seven eight nine ten eleven twelve "
        "thirteen fourteen fifteen sixteen seventeen eighteen nineteen").split()
TENS = "x x twenty thirty forty fifty sixty seventy eighty ninety".split()


# --- words for speech and time --------------------------------------------------

def speak(s: str) -> str:
    s = re.sub(r"\s+[-–—]\s+", ", ", (s or "").strip())
    s = s.replace('"', "").replace("“", "").replace("”", "")
    return s if s[-1:] in ".?!" else s + "."


def words(s: str) -> int:
    return len((s or "").split())


def join_names(xs: list[str]) -> str:
    xs = [x for x in xs if x]
    if not xs:
        return ""
    return xs[0] if len(xs) == 1 else ", ".join(xs[:-1]) + " and " + xs[-1]


def clock_words(t: datetime) -> str:
    """Spelled clock ("two twenty-nine"): speech engines misread digits."""
    h, m = t.hour % 12 or 12, t.minute
    if m == 0:
        return f"{ONES[h]} o'clock"
    mm = (f"oh {ONES[m]}" if m < 10 else ONES[m] if m < 20
          else TENS[m // 10] + ("-" + ONES[m % 10] if m % 10 else ""))
    return f"{ONES[h]} {mm}"


def daypart(t: datetime) -> str:
    return "morning" if t.hour < 12 else "afternoon" if t.hour < 17 else "evening"


def published_phrase(published_at: str, now: datetime) -> str:
    p = R._when(published_at)
    if p is None:
        return "earlier"
    p, n = p.astimezone(now.tzinfo), now
    if (now - p).total_seconds() < 3600:
        return "within the last hour"
    part = "this morning" if p.hour < 12 else "this afternoon" if p.hour < 17 else "this evening"
    if p.date() == n.date():
        return part
    if (n.date() - p.date()).days == 1:
        return part.replace("this ", "yesterday ")
    return p.strftime("on %A")


# --- items (reservoir rows -> the R2 item shape) ---------------------------------

def _source_view(sid: str, src: dict[str, Any] | None) -> dict[str, Any]:
    src = src or {}
    name = str(src.get("name") or sid)
    return {"key": sid, "name": name, "short": str(src.get("short") or name),
            "site": str(src.get("site") or name), "tech": bool(src.get("tech")),
            "licence": str(src.get("licence") or "unknown"),
            "credit": src.get("credit") or DEFAULT_CREDIT.get(str(src.get("licence") or ""))}


def _item(a: Any, now: datetime, story: str | None = None) -> dict[str, Any]:
    link = a["link"] or ""
    kind = "video" if "/videos/" in link else "sport" if "/sport/" in link else "article"
    pub = R._when(a["published_at"])
    age = round((now - pub).total_seconds() / 3600, 2) if pub else 1e9
    return {"id": a["aid"], "aid": a["aid"], "source": a["source_id"],
            "title": (a["title"] or "")[:MAX_TITLE], "summary": (a["summary"] or "")[:MAX_SUMMARY],
            "link": link, "kind": kind, "published_at": a["published_at"], "age_h": age,
            "flags": [], "story": story or a["story"], "author": a["author"],
            "body": json.loads(a["body"] or "[]"), "feature_ok": bool(a["feature_ok"]),
            "facts": a["facts"]}


# --- classification (pure) --------------------------------------------------------

def tokens(s: str) -> list[str]:
    s = re.sub(r"\bU\.S\.(?=\W|$)", "US", re.sub(r"\bU\.K\.(?=\W|$)", "UK", s or ""))
    return re.findall(r"[A-Za-zÀ-ſ]+(?:['’][a-z]+)?|\d[\d,]*", s)


def is_question(it: dict[str, Any]) -> bool:
    t = it["title"]
    return t.endswith("?") or t.lower().startswith(QUESTION_OPENERS) or " - is " in t.lower()


def standalone(summary: str) -> bool:
    return bool(summary) and not ANAPHORA.search(summary) and len(summary.split()) >= 8


def title_conflict(it: dict[str, Any]) -> bool:
    tc, sc = R.counts(it["title"]), R.counts(it["summary"])
    return bool(tc and sc and not (tc & sc))


def title_overstates(it: dict[str, Any]) -> list[str]:
    """The summary hedges a claim the title states flatly."""
    tw = {R.stem(w) for w in tokens(it["title"]) if w.lower() not in R.STOP and len(w) > 3}
    if not tw:
        return []
    out, tl = [], it["title"].lower()
    for clause in re.split(r"[,;:]|\s[-–—]\s|\b(?:while|but|whereas|although)\b",
                           it["summary"]):
        sw = tokens(clause)
        for k, w in enumerate(sw):
            if w.lower() in UNCERTAIN and not re.search(rf"\b{w.lower()}\b", tl):
                if any(R.stem(x) in tw for x in sw[k + 1:k + 7] if x.lower() not in R.STOP):
                    out.append(w.lower())
    return out


def classify(items: list[dict[str, Any]], now: datetime) -> None:
    """Sets it['use'] in {full, summary_only, headline_only, excluded} and
    it['why']. Relative day words are the publisher's, relative to
    publication: an item from another local day than the bulletin airs
    on would now be wrong, so that text is not aired."""
    seen_links: dict[str, str] = {}
    seen_titles: dict[str, str] = {}
    for it in items:
        pub = R._when(it.get("published_at"))
        if pub is not None:
            other_day = pub.astimezone(now.tzinfo).date() != now.date()
            if other_day and RELDAY.search(it["title"]):
                it["flags"].append("relative_day_in_title")
            elif other_day and RELDAY.search(it["summary"]):
                it["summary"] = ""
                it["flags"].append("relative_day_in_summary_dropped")
        if "relative_day_in_title" in it["flags"]:
            it["use"], it["why"] = "excluded", "relative_day_in_title"
            continue
        key_t = re.sub(r"\W+", " ", it["title"].lower()).strip()
        dup = seen_links.get(it["link"]) if it["link"] else None
        dup = dup or seen_titles.get(key_t)
        if dup:
            it["use"], it["why"] = "excluded", f"duplicate of {dup}"
            continue
        if it["link"]:
            seen_links[it["link"]] = it["id"]
        seen_titles[key_t] = it["id"]
        if title_conflict(it):
            it["use"], it["why"] = "excluded", "title and summary disagree on a number"
        elif (FIRST_PERSON.search(it["title"] + " " + it["summary"])
              or META.search(it["summary"]) or META.search(it["title"])):
            it["use"], it["why"] = "excluded", "first-person, feature or meta copy"
        elif it["kind"] == "sport" and not it["summary"]:
            it["use"], it["why"] = "excluded", "sport without summary"
        elif not it["summary"]:
            it["use"], it["why"] = (("excluded", "question headline without summary")
                                    if is_question(it) else ("headline_only", "no summary"))
        elif is_question(it) or it["kind"] != "article" or title_overstates(it):
            ok = standalone(it["summary"]) or is_question(it) or it["kind"] != "article"
            it["use"] = "summary_only" if ok else "excluded"
            it["why"] = ("question headline" if is_question(it)
                         else f"{it['kind']} item" if it["kind"] != "article"
                         else f"title drops {title_overstates(it)}")
            if it["use"] == "excluded":
                it["why"] += "; summary does not stand alone"
        else:
            it["use"], it["why"] = "full", "ok"


# --- clustering and rundown ------------------------------------------------------

def topic_words(it: dict[str, Any]) -> set[str]:
    return {R.stem(w) for w in re.findall(r"[a-z]+", (it["title"] + " " + it["summary"]).lower())
            if w not in R.STOP and len(w) > 3}


def same_story(a: dict[str, Any], b: dict[str, Any], source_words: dict[str, set[str]]) -> bool:
    common = source_words.get(a["source"], set()) | source_words.get(b["source"], set())
    wa, wb = topic_words(a) - common, topic_words(b) - common
    return len(wa & wb) / max(1, min(len(wa), len(wb))) >= 0.25


def clusters(items: list[dict[str, Any]], source_words) -> list[list[dict[str, Any]]]:
    pool = sorted([i for i in items if i["use"] != "excluded"], key=lambda x: x["age_h"])
    parent = list(range(len(pool)))

    def find(k):
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k
    for a in range(len(pool)):
        for b in range(a + 1, len(pool)):
            if pool[a]["source"] == pool[b]["source"] and same_story(pool[a], pool[b], source_words):
                parent[find(b)] = find(a)
    groups: dict[int, list[dict[str, Any]]] = {}
    for k, it in enumerate(pool):
        groups.setdefault(find(k), []).append(it)
    return sorted(groups.values(), key=lambda c: c[0]["age_h"])


#: A cluster made only of reruns (stories aired before, bulletins.story_
#: reuse_hours) ranks below every new story: new news leads.
RERUN_PENALTY = 100.0


def score(c: list[dict[str, Any]]) -> float:
    text = " ".join(i["title"] + " " + i["summary"] for i in c)
    newest = min(i["age_h"] for i in c)
    base = 2 * (len(c) - 1) + min(2, len(SIGNIFICANT.findall(text))) + (1 if newest < 3 else 0) - newest / 24
    return base - (RERUN_PENALTY if all(i.get("rerun") for i in c) else 0.0)


def rundown(items: list[dict[str, Any]], sources: dict[str, dict[str, Any]],
            target_words: int, max_leads: int = 2) -> dict[str, Any]:
    source_words = {k: {R.stem(w) for w in re.findall(r"[a-z]+", (s["name"] + " " + k).lower())}
                    | {R.stem("agency"), R.stem("government")} for k, s in sources.items()}
    kept: list[list[dict[str, Any]]] = []
    for c in sorted(clusters(items, source_words), key=lambda c: (-len(c), min(i["age_h"] for i in c))):
        if any(o[0]["source"] != c[0]["source"] and any(same_story(a, b, source_words) for a in c for b in o)
               for o in kept):
            for i in c:
                i["use"], i["why"] = "excluded", "same story as another source (cross-source dedupe)"
            continue
        kept.append(c)
    tech = [c for c in kept if sources[c[0]["source"]]["tech"] or TECH.search(c[0]["title"])]
    general = sorted([c for c in kept if c not in tech], key=score, reverse=True)
    lead_ok = [c for c in general if any(i["use"] in ("full", "summary_only") for i in c)]
    leads = lead_ok[:max_leads]
    rest = [c for c in general if c not in leads]
    tech = sorted(tech, key=lambda c: (all(i.get("rerun") for i in c),
                                       min(i["age_h"] for i in c)))[:3]
    return {"leads": leads, "headlines": rest, "tech": tech, "target_words": target_words}


# --- copy --------------------------------------------------------------------------

def sent_overlap(a: str, b: str) -> float:
    wa, wb = ({R.stem(w) for w in re.findall(r"[a-z]+", x.lower()) if w not in R.STOP} for x in (a, b))
    return len(wa & wb) / max(1, min(len(wa), len(wb)))


def det_copy(c: list[dict[str, Any]], role: str) -> tuple[str, list[str]]:
    """Verbatim copy for a slot: headline = one title; lead = title + each
    distinct summary."""
    full = [i for i in c if i["use"] == "full"]
    if role == "headline":
        if full:
            return speak(full[0]["title"]), [full[0]["id"]]
        so = [i for i in c if i["use"] == "summary_only"]
        if so and standalone(so[0]["summary"]) and len(so[0]["summary"].split()) <= 30:
            return speak(so[0]["summary"]), [so[0]["id"]]
        ho = [i for i in c if i["use"] == "headline_only"]
        return (speak(ho[0]["title"]), [ho[0]["id"]]) if ho else ("", [])
    parts, ids = [], []
    head = full[0] if full else None
    c = sorted(c, key=lambda i: (i["use"] != "full", i["kind"] != "article", is_question(i), i["age_h"]))
    if head:
        parts.append(speak(head["title"]))
        ids.append(head["id"])
    for i in ([head] if head else []) + [x for x in c if x is not head and x["use"] in ("full", "summary_only")]:
        s = speak(i["summary"])
        own = i is head
        if (i["summary"] and (own or all(sent_overlap(s, p) < 0.35 for p in parts))
                and (head or standalone(i["summary"]) or parts)):
            parts.append(s)
            if i["id"] not in ids:
                ids.append(i["id"])
    return " ".join(parts), ids


def _open(now: datetime, names: list[str], station: str, one: bool = False) -> str:
    greet = {"morning": "Good morning", "afternoon": "Good afternoon",
             "evening": "Good evening"}[daypart(now)]
    what = "with one story from" if one else "with stories from"
    return (f"{greet}. It's {clock_words(now)}, and this is {station}, {what} "
            f"{join_names(names) or 'our news sources'}.")


def _close(now: datetime, sites: list[str], station: str) -> str:
    if not sites:
        return f"That's {station} for this {daypart(now)}."
    return (f"That's {station} for this {daypart(now)}. Full reports are on the "
            f"{join_names(sites)} website{'s' if len(sites) > 1 else ''}.")


def compose(rd: dict[str, Any], sources: dict[str, dict[str, Any]], now: datetime,
            station: str, detail: bool = False) -> dict[str, Any] | None:
    """The R2 Format C script, deterministic. None when nothing airs."""
    if not (rd["leads"] or rd["headlines"] or rd["tech"]):
        return None
    paras: list[dict[str, Any]] = []
    by_id = {i["id"]: i["source"] for grp in ("leads", "headlines", "tech") for c in rd[grp] for i in c}
    names = sorted({c[0]["source"] for grp in ("leads", "headlines", "tech") for c in rd[grp]})
    paras.append({"role": "open", "text": _open(now, [sources[k]["name"] for k in names], station),
                  "sources": []})
    budget = rd["target_words"]
    used = words(paras[0]["text"]) + 22
    for k, c in enumerate(rd["leads"]):
        text, ids = det_copy(c, "lead")
        if not text:
            continue
        src = sources[c[0]["source"]]
        when = "tonight" if daypart(now) == "evening" else f"this {daypart(now)}"
        frame = LEAD_FRAMES[min(k, 2)].format(name=src["name"], short=src["short"], when=when)
        paras.append({"role": "lead_frame", "text": frame, "sources": ids, "frame": True})
        paras.append({"role": "lead", "text": text, "sources": ids, "mode": "det"})
        used += words(frame) + words(text)
    tech_paras: list[dict[str, Any]] = []
    for c in rd["tech"]:
        src = sources[c[0]["source"]]
        text, ids = det_copy(c, "tech")
        if not text:
            continue
        newest = min(c, key=lambda i: i["age_h"])
        when = published_phrase(newest["published_at"], now)
        cap = src["short"][0].upper() + src["short"][1:]
        again = bool(tech_paras) and tech_paras[-1]["source_key"] == src["key"]
        lead_in = ((f"Also from {src['short']}, published {when}:" if again
                    else f"{cap}, in a report published {when}:")
                   if newest["age_h"] >= 12 else
                   (f"Also from {src['short']}:" if again else f"From {src['short']}:"))
        tech_paras.append({"role": "tech", "text": f"{lead_in} {text}", "sources": ids, "mode": "det",
                           "lead_in": lead_in, "source_key": src["key"]})
    tech_words = sum(words(p["text"]) for p in tech_paras) + (3 if tech_paras else 0)
    heads: list[dict[str, Any]] = []
    hrole = "story" if detail else "headline"
    for c in rd["headlines"]:
        text, ids = det_copy(c, hrole)
        if not text:
            continue
        if used + tech_words + sum(words(h["text"]) for h in heads) + words(text) + 5 > budget:
            continue
        heads.append({"role": "headline", "text": text, "sources": ids, "mode": "det", "slot": hrole})
    if heads:
        hs = sorted({by_id[h["sources"][0]] for h in heads})
        frame = (STORY_FRAME if detail else HEADLINE_FRAME).format(
            short=join_names([sources[k]["short"] for k in hs]))
        paras.append({"role": "headlines_frame", "text": frame, "sources": [], "frame": True})
        paras += heads
    if tech_paras:
        paras.append({"role": "tech_frame", "text": TECH_FRAME, "sources": [], "frame": True})
        paras += tech_paras
    aired = sorted({by_id[i] for p in paras for i in p.get("sources", []) if i in by_id})
    paras[0]["text"] = _open(now, [sources[k]["name"] for k in aired], station)
    paras.append({"role": "close", "sources": [],
                  "text": _close(now, [sources[k]["site"] for k in aired], station)})
    return {"paras": paras, "air_time": now.isoformat(timespec="seconds"),
            "valid_until": (now + timedelta(hours=1)).isoformat(timespec="seconds")}


# --- checks (no model) --------------------------------------------------------------

def verbatim_checks(paras: list[dict[str, Any]], items: dict[str, dict[str, Any]]) -> list[str]:
    """Every sentence of every story paragraph must be the feed's own
    sentence (after speak); frames carry no numbers. Empty = pass."""
    issues: list[str] = []
    for p in paras:
        if p.get("mode") == "det":
            src = " ".join(speak(s) for i in p["sources"] if i in items
                           for s in R.split_sentences(items[i]["title"]) + R.split_sentences(items[i]["summary"]))
            body = p["text"].split(":", 1)[1].strip() if p["role"] == "tech" and ":" in p["text"] else p["text"]
            for s in R.split_sentences(body):
                if speak(s).rstrip(".") not in src:
                    issues.append(f"{p['role']}: not verbatim: {s[:70]}")
        elif p.get("frame") and re.search(r"\d", p["text"]):
            issues.append(f"{p['role']}: frame contains a number")
    return issues


def to_text(script: dict[str, Any]) -> str:
    return "\n".join(p["text"] for p in script["paras"]) + "\n"


# --- non-repetition beyond strict evidence ------------------------------------------

def common_anchors(res: R.Reservoir, now: datetime) -> set[str]:
    """Anchors carried by COMMON_ANCHOR_STORIES or more stories seen in
    the last 48 h: place names and the like, which prove nothing."""
    df: dict[str, set[str]] = {}
    for a in res.db.execute("SELECT story, title, summary FROM articles WHERE first_seen>=?",
                            (R.iso(now - timedelta(hours=48)),)):
        for x in R.anchors((a["title"] or "") + ". " + (a["summary"] or "")):
            df.setdefault(x, set()).add(a["story"])
    return {x for x, s in df.items() if len(s) >= COMMON_ANCHOR_STORIES}


def probable_repeat(res: R.Reservoir, a: Any, now: datetime, common: set[str],
                    source_words: dict[str, set[str]]) -> tuple[Any, str] | None:
    """(aired story row, evidence) for the aired story this unlinked
    report probably repeats, or None."""
    since = R.iso(now - timedelta(hours=REPEAT_WINDOW_H))
    for b in res.db.execute(
            "SELECT a.* FROM articles a JOIN stories s ON s.story=a.story WHERE s.state=? "
            "AND s.aired_at>=? AND a.aid IN (SELECT value FROM json_each(s.aired_aids))",
            (R.AIRED, since)):
        x = {"source": a["source_id"], "title": a["title"] or "", "summary": a["summary"] or ""}
        y = {"source": b["source_id"], "title": b["title"] or "", "summary": b["summary"] or ""}
        shared = (R.anchors(x["title"] + ". " + x["summary"])
                  & R.anchors(y["title"] + ". " + y["summary"])) - common
        if same_story(x, y, source_words) and shared:
            st = res.db.execute("SELECT * FROM stories WHERE story=?", (b["story"],)).fetchone()
            return st, f"topic overlap with aired {b['source_id']} report + shared {sorted(shared)[:3]}"
    return None


# --- the plan ---------------------------------------------------------------------------

def plan(res: R.Reservoir, sources: dict[str, dict[str, Any]], now: datetime,
         duration: str = "medium", station: str = "ParlorWave News",
         reuse_after_h: float = 0.0) -> dict[str, Any]:
    """What this slot airs. `now` must be an aware datetime in the
    station's zone. Never raises for an empty reservoir; the plan's
    `kind` is roundup, feature or skip, and `reason_code` says why.

    STORY REUSE (bulletins.story_reuse_hours, `reuse_after_h`): a story
    that last aired at least that long ago, and that its feed still
    carries fresh, may join a ROUNDUP again, after every new story. It is
    never a feature and never makes a lone thin story into a bulletin;
    0 keeps the old rule (an aired story returns only as an update)."""
    if duration not in DURATIONS:
        raise ValueError(f"duration must be one of {', '.join(DURATIONS)}")
    if now.tzinfo is None:
        raise ValueError("now must be an aware datetime in the station's zone")
    views = {sid: _source_view(sid, s) for sid, s in sources.items()}
    source_words = {k: {R.stem(w) for w in re.findall(r"[a-z]+", (s["name"] + " " + k).lower())}
                    | {R.stem("agency"), R.stem("government")} for k, s in views.items()}
    cand = res.candidates(now, reuse_after_h=reuse_after_h)
    common = common_anchors(res, now)
    fresh, set_aside = [], []
    loose_aired: set[str] = set()
    for st, arts in cand["fresh"]:
        a = arts[0]
        if a["source_id"] not in views:
            continue                       # a source the station no longer carries
        rep = probable_repeat(res, a, now, common, source_words)
        if rep:
            aired, evidence = rep
            why = R.significant_change(json.loads(aired["aired_facts"] or "{}"),
                                       json.loads(a["facts"]), title_only_events=True)
            if not why:
                set_aside.append({"story": st["story"], "aired_story": aired["story"],
                                  "evidence": evidence,
                                  "result": "probable repeat, adds nothing: set aside"})
                with res._tx():
                    res._log(now, "repeat_set_aside", story=st["story"], aired=aired["story"],
                             evidence=evidence)
                continue
            with res._tx():
                res._log(now, "loose_match_airs_as_new", story=st["story"], aired=aired["story"],
                         evidence=evidence, adds=why)
            loose_aired.add(aired["story"])
        fresh.append((st, a))
    updates = [(st, a) for st, a in cand["updates"] if a["source_id"] in views]
    # a rerun whose newer report airs as new this time stays down
    reruns = [(st, arts[0]) for st, arts in cand.get("reruns", [])
              if arts[0]["source_id"] in views and st["story"] not in loose_aired]
    supply = res.supply(now)
    feeds = supply["sources"]
    base = {"at": R.iso(now), "duration": duration, "target_words": DURATIONS[duration],
            "station": station, "set_aside": set_aside, "feeds": feeds,
            "candidates": {"fresh": len(fresh), "updates": len(updates),
                           "reruns": len(reruns)},
            "reuse_after_h": float(reuse_after_h or 0)}
    roundup_pool = [(st, a) for st, a in fresh if a["eligible"]]
    rerun_pool = [(st, a) for st, a in reruns if a["eligible"]]
    if len(roundup_pool) + len(updates) + len(rerun_pool) >= MIN_STORIES:
        return {**base, **_roundup(roundup_pool, updates, views, now, duration, station,
                                   reruns=rerun_pool)}
    feat = [(st, a) for st, a in fresh
            if a["feature_ok"] and views[a["source_id"]]["licence"] in FEATURE_CREDIT]
    if feat:
        st, a = sorted(feat, key=lambda x: x[1]["published_at"] or "", reverse=True)[0]
        return {**base, **_feature(st, a, views, now, duration, station)}
    if len(roundup_pool) + len(updates) == 1:
        # "Held for the next slot" is a promise the story can keep only if
        # it has copy that may be read at all. One the classifier excludes
        # (first person, meta copy, a relative day from another day, a
        # title and summary that disagree) would be excluded again at every
        # later slot: say what it is, as a roundup of such stories does.
        if roundup_pool:
            st, a = roundup_pool[0]
            it = _item(a, now, st["story"])
            classify([it], now)
            if it["use"] == "excluded":
                return {**base, "kind": "skip", "reason_code": NO_AIRABLE_COPY,
                        "reason": f"the only new story has no copy that can be read on air "
                                  f"({it['why']})", "picks": [], "checks": []}
        return {**base, "kind": "skip", "reason_code": SINGLE_THIN_STORY_HELD,
                "reason": "only one new story and it is not deep enough for a feature; "
                          "held for the next slot", "picks": [], "checks": []}
    if feeds and all(v["last_state"] in ("failed", "blocked") for v in feeds.values()):
        return {**base, "kind": "skip", "reason_code": ALL_FEEDS_FAILED,
                "reason": "every feed failed and nothing fresh is held", "picks": [], "checks": []}
    return {**base, "kind": "skip", "reason_code": NOTHING_NEW,
            "reason": "nothing genuinely new since the last bulletin", "picks": [], "checks": []}


def _roundup(pool, updates, sources, now, duration, station, reruns=()) -> dict[str, Any]:
    target = DURATIONS[duration]
    items = [_item(a, now, st["story"]) for st, a in pool]
    for st, a in reruns:
        it = _item(a, now, st["story"])
        it["rerun"] = True
        items.append(it)
    classify(items, now)
    upd_paras, upd_words = [], 0
    upd_items = {}
    for st, a in updates:
        it = _item(a, now, st["story"])
        upd_items[it["id"]] = it
        src = sources[a["source_id"]]
        text = speak(it["title"]) + (" " + speak(it["summary"]) if it["summary"] else "")
        upd_paras.append({"role": "update_frame", "text": UPDATE_FRAME.format(short=src["short"]),
                          "sources": [it["id"]], "frame": True})
        upd_paras.append({"role": "update", "text": text, "sources": [it["id"]], "mode": "det",
                          "story": st["story"]})
        upd_words += words(text) + 9
    detail = target >= 380
    rd = rundown(items, sources, max(60, target - upd_words),
                 max_leads=3 if detail else (1 if duration == "short" else 2))
    have_fresh = bool(rd["leads"] or rd["headlines"] or rd["tech"])
    if not have_fresh and not upd_paras:
        return {"kind": "skip", "reason_code": NO_AIRABLE_COPY,
                "reason": "no airable copy after classification", "picks": [], "checks": []}
    if have_fresh:
        sc = compose(rd, sources, now, station, detail=detail)
    else:
        names = [sources[a["source_id"]]["name"] for _, a in updates]
        sites = sorted({sources[a["source_id"]]["site"] for _, a in updates})
        sc = {"paras": [{"role": "open", "text": _open(now, names, station), "sources": []},
                        {"role": "close", "text": _close(now, sites, station), "sources": []}],
              "air_time": now.isoformat(timespec="seconds"),
              "valid_until": (now + timedelta(hours=1)).isoformat(timespec="seconds")}
    paras = sc["paras"]
    by_src = {i["id"]: i["source"] for i in items} | {i["id"]: i["source"] for i in upd_items.values()}
    if upd_paras:
        k = max([i for i, p in enumerate(paras) if p["role"] in ("lead", "open")] or [0]) + 1
        paras[k:k] = upd_paras
        used_keys = sorted({by_src[i] for p in paras for i in p.get("sources", []) if i in by_src})
        paras[0]["text"] = _open(now, [sources[s]["name"] for s in used_keys], station)
        paras[-1]["text"] = _close(now, sorted({sources[s]["site"] for s in used_keys}), station)
    cited = {i for p in paras for i in p.get("sources", [])}
    cited_sources = {by_src[i] for i in cited if i in by_src}
    credits = [sources[s]["credit"] for s in sorted(cited_sources) if sources[s].get("credit")]
    if credits:
        paras.insert(len(paras) - 1, {"role": "credit", "text": " ".join(dict.fromkeys(credits)),
                                      "sources": []})
    by_aid = ({a["aid"]: (st["story"], a) for st, a in pool}
              | {a["aid"]: (st["story"], a) for st, a in reruns}
              | {a["aid"]: (st["story"], a) for st, a in updates})
    cluster_of = {i["id"]: c for grp in ("leads", "headlines", "tech") for c in rd[grp] for i in c}
    picks, seen = [], set()
    for p in paras:
        if p.get("frame"):
            continue                      # the story's own paragraph names its role
        for aid in p.get("sources", []):
            role = "update" if p["role"] == "update" else p["role"]
            for member in cluster_of.get(aid, [{"id": aid}]):
                mid = member["id"]
                if mid in by_aid and by_aid[mid][0] not in seen:
                    seen.add(by_aid[mid][0])
                    picks.append((by_aid[mid][0], mid, role if mid == aid else "covered"))
    total = sum(words(p["text"]) for p in paras)
    return {"kind": "roundup", "reason_code": "roundup",
            "reason": f"{len(pool)} new stories, {len(updates)} updates"
                      + (f", {len(reruns)} aired before" if reruns else ""),
            "script": {"paras": paras, "air_time": sc["air_time"], "valid_until": sc["valid_until"]},
            "words": total, "underfilled": max(0, target - total) if total < 0.85 * target else 0,
            "picks": picks,
            "checks": verbatim_checks(paras, {**{i["id"]: i for i in items}, **upd_items})}


def _feature(st, a, sources, now, duration, station) -> dict[str, Any]:
    src = sources[a["source_id"]]
    budget = FEATURE_WORDS[duration]
    body = [p for p in json.loads(a["body"] or "[]") if not FIRST_PERSON.search(p)]
    paras_txt, used = [], 0
    for p in body:
        if used + words(p) > budget and paras_txt:
            break
        paras_txt.append(speak(p))
        used += words(p)
    it = _item(a, now, st["story"])
    by = f", by {a['author']}" if a["author"] else ""
    paras = [{"role": "open", "text": _open(now, [src["name"]], station, one=True), "sources": []},
             {"role": "lead_frame", "sources": [it["id"]], "frame": True,
              "text": f"From {src['name']}, published {published_phrase(a['published_at'], now)}."},
             {"role": "lead", "text": speak(it["title"]), "sources": [it["id"]], "mode": "det"}]
    paras += [{"role": "feature", "text": t, "sources": [it["id"]], "mode": "det"} for t in paras_txt]
    paras.append({"role": "credit", "sources": [],
                  "text": FEATURE_CREDIT[src["licence"]].format(name=src["name"], by=by, site=src["site"])})
    paras.append({"role": "close", "text": f"That's {station} for this {daypart(now)}.", "sources": []})
    total = sum(words(p["text"]) for p in paras)
    check_item = dict(it)
    check_item["summary"] = " ".join(json.loads(a["body"] or "[]"))
    return {"kind": "feature", "reason_code": "feature",
            "reason": f"one deep story with permitting terms ({src['licence']})",
            "script": {"paras": paras, "air_time": now.isoformat(timespec="seconds"),
                       "valid_until": (now + timedelta(hours=1)).isoformat(timespec="seconds")},
            "words": total, "underfilled": 0, "picks": [(st["story"], a["aid"], "feature")],
            "checks": verbatim_checks(paras, {it["id"]: check_item})}
