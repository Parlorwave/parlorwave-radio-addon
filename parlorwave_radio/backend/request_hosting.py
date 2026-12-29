"""Request-aware hosting (Alpha 6, V1): the DJ says a music programming
request was heard, once, when its music actually comes on.

    Listener:  "Play more Ada Venn."
    ...later, at the break before the first song the request put in:
    DJ:        "We got a request for more Ada Venn, so here's Quarry Light."

WHAT IS ACKNOWLEDGED. An ACCEPTED request on the mix program
(mix_program): a preference that adds music ("more X", "X every third
song", "all Christmas") or a one-shot request ("play a Christmas song
next", "play Slow Ferry by Wren Hollis next"). The conversation marks it due
when it accepts it (`ack_due`); an adjustment of a preference already
running ("make it every other song") is the same request and keeps its
state; a refused, ambiguous or cancelled request was never accepted, so it
has none. Avoids ("less country") add nothing and are never acknowledged.

WHEN. Only at a scheduled DJ break on the request's own queue whose
adjacent song is one the request itself put in -- the break that
introduces it (INTRO) or, for a preference, the one right after it
(BACK). Never on another speaker, never for a song that merely resembles
the request, never more than ACK_WINDOW after the request was made. News
and riding announcements keep their precedence: the caller does not offer
an acknowledgment on such a break, and it stays due.

ONCE, AND ONLY WHEN HEARD. Offering it costs nothing: the acknowledgment
is spent only when the break that carried it COMPLETES uncut (dj_engine's
break lifecycle), never when one is generated. A break revoked, failed,
missed or cut short leaves a PREFERENCE's acknowledgment due for the next
song it puts in. A ONE-SHOT request is acknowledged only by the break that
introduces its song: once the song plays, the mix program retires the
request (V1 limitation, recorded for the Owner).
"Back to normal", cancelling, expiry or the session ending remove the
request from the program and with it the acknowledgment; a prepared break
whose request has gone is not aired (dj_engine.pre_air_revalidate).

NOTHING INVENTED. The station says a request came in -- which is true --
and never who asked, how (a call, a text, a dedication), from where, or
how many. `invented` is the guard both writers are held to.

Pure: no I/O, no clock, no model. Never raises from the public functions.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable

ACK_DUE, ACK_AIRED = "due", "aired"
#: Past this an unspoken acknowledgment is stale ("a request from an hour
#: and a half ago") and is no longer offered.
ACK_WINDOW = timedelta(minutes=60)
INTRO, BACK = "intro", "back"
PREF, REQUEST = "pref", "request"


def ack_due() -> dict[str, Any]:
    return {"state": ACK_DUE}


def ack_state(ack: Any) -> str | None:
    return ack.get("state") if isinstance(ack, dict) and ack.get("state") in (
        ACK_DUE, ACK_AIRED) else None


def clean_ack(ack: Any) -> dict[str, Any] | None:
    """A stored acknowledgment record, or None when it is not one."""
    st = ack_state(ack)
    if st is None:
        return None
    out: dict[str, Any] = {"state": st}
    for k in ("token", "at"):
        if isinstance(ack.get(k), str) and ack[k]:
            out[k] = ack[k][:64]
    return out


# --- what the request was ------------------------------------------------------------

def _label(subject: dict[str, Any] | None) -> str:
    import mix_subjects as MS
    return MS.mass(subject or {}) if subject else ""


def what(item: Any) -> str:
    """The request in a few plain words: 'more Ada Venn', 'a little
    jazz', 'all Christmas music', 'a Christmas song', 'Slow Ferry by Wren Hollis'."""
    import mix_program as MP
    if isinstance(item, MP.Pref):
        name = _label(item.subject)
        if item.subject.get("kind") == "theme":
            name = f"{name} music"
        if item.only:
            return f"all {name}"
        if item.mode == MP.SHARE and item.level == MP.LIGHT:
            return f"a little {name}"
        if item.mode == MP.SHARE and item.level == MP.HEAVY:
            return f"lots more {name}"
        return f"more {name}"
    if isinstance(item, MP.Request):
        if item.kind == MP.REQ_SONG or not item.subject:
            return (f"{item.title} by {item.artist}" if item.artist else item.title) or "a song"
        name = _label(item.subject)
        if item.kind == MP.REQ_ARTIST:
            import mix_subjects as MS
            return f"something by {MS.label(item.subject or {})}"
        if (item.subject or {}).get("kind") == "theme":
            return f"a {name} song"
        return f"some {name}"
    return ""


def _words_of(item: Any) -> list[str]:
    """The words that make a sentence about THIS request: the subject's
    name, or the requested song's title."""
    import mix_program as MP
    if isinstance(item, MP.Request) and (item.kind == MP.REQ_SONG or not item.subject):
        return [w for w in (item.title, item.artist) if w]
    subj = getattr(item, "subject", None) or {}
    label = _label(subj)
    words = [label]
    if subj.get("kind") == "artist" and subj.get("artist"):
        words.append(str(subj["artist"]))
    return [w for w in words if w]


_LEADS = ("lots more ", "a little ", "something by ", "more ", "all ", "some ", "a ", "an ")


def words_from_what(what: str) -> list[str]:
    """The subject words of a request phrase, for a reader that has only the
    phrase: 'more Ada Venn' -> ['more Ada Venn', 'Ada Venn'];
    'all Christmas music' -> [..., 'Christmas music', 'Christmas']."""
    w = str(what or "").strip()
    out = [w] if w else []
    low = w.lower()
    for lead in _LEADS:
        if low.startswith(lead):
            w = w[len(lead):]
            out.append(w)
            break
    for tail in (" music", " song", " songs"):
        if w.lower().endswith(tail) and len(w) > len(tail) + 1:
            out.append(w[: -len(tail)])
    # "Slow Ferry by Wren Hollis" -> each half; "Wren Hollis from the 90s" -> the artist
    for sep in (" by ", " from the "):
        if sep in w:
            out += [p.strip() for p in w.split(sep) if p.strip()]
    return list(dict.fromkeys(x for x in out if x))


# --- is one due at this break? ---------------------------------------------------------

def _same(track: dict[str, Any] | None, qid: str | None, uri: str | None) -> bool:
    if not track:
        return False
    tq, tu = track.get("queue_item_id"), track.get("uri")
    if qid and tq:
        return str(tq) == str(qid)
    return bool(uri and tu and str(tu) == str(uri))


def _fresh(item: Any, now: datetime | None) -> bool:
    try:
        made = datetime.fromisoformat(str(item.created_at))
    except (TypeError, ValueError):
        return False
    return now is None or now - made <= ACK_WINDOW


def due(prog: Any, *, pre: dict[str, Any] | None, post: dict[str, Any] | None,
        now: datetime | None) -> dict[str, Any] | None:
    """The one acknowledgment this break may carry, or None.

    `pre` / `post`: the break's ending and next MUSIC ({queue_item_id,
    uri, title, artist}). A one-shot request first (it was asked for by
    name), then preferences, oldest first; the break that introduces the
    request's song before the one that follows it."""
    try:
        return _due(prog, pre=pre, post=post, now=now)
    except Exception:  # noqa: BLE001 - an acknowledgment never costs a break
        return None


def _due(prog, *, pre, post, now):
    import mix_program as MP
    if prog is None:
        return None
    found: list[tuple[tuple, dict[str, Any]]] = []
    for r in prog.requests:
        if ack_state(r.ack) != ACK_DUE or not _fresh(r, now):
            continue
        if getattr(r, "origin_kind", MP.LISTENER_REQUEST) == MP.DJ_EDITORIAL_SURPRISE:
            continue                      # the DJ's own pick: never "a request"
        if r.state == MP.INSERTED and _same(post, r.queue_item_id, r.uri):
            found.append(((0, 0, r.created_at, r.id), _record(r, REQUEST, INTRO, post)))
    for p in prog.adds:
        if ack_state(p.ack) != ACK_DUE or not _fresh(p, now):
            continue
        if post and MP._ours(p, post):
            found.append(((1, 0, p.created_at, p.id), _record(p, PREF, INTRO, post)))
        elif pre and MP._ours(p, pre):
            found.append(((1, 1, p.created_at, p.id), _record(p, PREF, BACK, pre)))
    if not found:
        return None
    found.sort(key=lambda x: x[0])
    return found[0][1]


def _record(item: Any, kind: str, form: str, song: dict[str, Any]) -> dict[str, Any]:
    subj = getattr(item, "subject", None) or {}
    return {"ref": item.id, "kind": kind, "created_at": item.created_at,
            "origin_kind": getattr(item, "origin_kind", "listener_request"),
            "what": what(item), "form": form, "words": _words_of(item),
            "subject_kind": subj.get("kind") or ("song" if kind == REQUEST else None),
            "subject_artist": subj.get("artist") if subj.get("kind") == "artist" else None,
            "song_title": str(song.get("title") or "")[:120],
            "song_artist": str(song.get("artist") or "")[:120],
            "song_queue_item_id": song.get("queue_item_id"),
            "song_uri": song.get("uri")}


def key(rec: dict[str, Any]) -> str:
    """The identity of one accepted request: its id AND when it was made
    (ids restart at p1/r1 when an emptied program is dropped)."""
    return f"{rec.get('kind')}:{rec.get('ref')}@{rec.get('created_at')}"


def find_item(prog: Any, rec: dict[str, Any]) -> Any:
    """The program's request or preference `rec` was offered for, if it is
    still there AND is still the same request (same creation time)."""
    if prog is None or not rec:
        return None
    item = (prog.request(rec.get("ref")) if rec.get("kind") == REQUEST
            else prog.pref(rec.get("ref")))
    if item is None or item.created_at != rec.get("created_at"):
        return None
    return item


def still_due(prog: Any, rec: dict[str, Any], now: datetime | None) -> bool:
    item = find_item(prog, rec)
    return item is not None and ack_state(item.ack) == ACK_DUE and _fresh(item, now)


def mark_aired(prog: Any, rec: dict[str, Any], *, token: str, at: str) -> Any:
    """The program with `rec`'s acknowledgment spent (unchanged when that
    request is gone or is no longer the same one)."""
    from dataclasses import replace
    item = find_item(prog, rec)
    if item is None or ack_state(item.ack) != ACK_DUE:
        return prog
    spent = replace(item, ack={"state": ACK_AIRED, "token": token[:64], "at": at[:64]})
    return prog.put_request(spent) if rec.get("kind") == REQUEST else prog.put_pref(spent)


# --- what was said ----------------------------------------------------------------------

_CUE = re.compile(r"\b(?:request(?:s|ed)?|asked\s+for|by\s+popular\s+demand)\b"
                  # F3 (Lab 11-28): the Smart DJ's most natural line, "Someone
                  # wanted more Ada Venn" -- ONE asker wanting something. Still
                  # paid only beside the request's own words (`spoken`), and
                  # with nothing due the same words are a claim (_CLAIM).
                  r"|\b(?:someone|somebody|a\s+listener|one\s+of\s+you|you)\s+"
                  r"(?:just\s+|really\s+)?(?:wanted|wants|was\s+after|were\s+after)\b", re.I)
#: A scheduled request is said as scheduled -- never as someone asking now.
_SCHEDULED_CUE = re.compile(r"\b(?:schedul(?:e|ed)|as\s+planned|lined\s+up\s+for)\b", re.I)
#: With NOTHING due, what counts as claiming a request: the station saying it
#: was asked -- not any use of the word. Read on text whose supplied names and
#: facts are masked first, so "Total Request Live" in a supplied fact, an
#: album called "By Request" or "what a rainy night asked for" is no claim.
_CLAIM = re.compile(
    r"(?i:\bby\s+(?:special\s+|popular\s+)?(?:request|demand)\b"
    r"|\b(?:got|have|had|received|take|took|taking|answer(?:ing|ed)?)\s+(?:a|another|one|your|the|this|"
    r"that|some)?\s*(?:listener\s+|special\s+)?requests?\b"
    r"|\brequests?\s+(?:came|comes|coming|from|by)\b|\brequested\s+by\b"
    r"|\b(?:for|to)\s+(?:the|our|a)\s+listener\s+who\s+asked\b|\byour\s+request\b)"
    # a person asking: the pronouns in any case, a name only capitalised
    r"|(?:\b(?i:someone|somebody|a\s+listener|listeners|one\s+of\s+you|you(?:\s+all)?|y'all)"
    r"|\b[A-Z][a-z]+)\s+(?i:(?:just\s+|specifically\s+)?(?:asked\s+(?:for|me\s+for|us\s+for)"
    r"|requested))\b"
    # what `_CUE` now accepts as an acknowledgment is, with nothing due, a
    # claim: "Someone wanted more Ada Venn" when nobody asked
    r"|\b(?i:someone|somebody|a\s+listener|one\s+of\s+you|you)\s+(?i:(?:just\s+|really\s+)?"
    r"(?:wanted|wants|was\s+after|were\s+after))\b")


#: A capitalised word before "asked for" that names nobody.
_NO_ASKER = {"nobody", "noone", "none", "never", "what", "which", "that", "this", "it",
             "everything", "nothing", "who", "whoever"}


def _masked(text: str, supplied: Iterable[str]) -> str:
    """`text` with every supplied string (song, artist, album, fact, station
    name) blanked, longest first, case-insensitively."""
    out = str(text or "")
    for s in sorted({str(x) for x in supplied if x and len(str(x).strip()) >= 2},
                    key=len, reverse=True):
        out = re.sub(re.escape(s), " ", out, flags=re.I)
    return out


def _norm(s: Any) -> str:
    return " " + re.sub(r"[^a-z0-9]+", " ", str(s or "").lower()).strip() + " "


def spoken(text: str, rec: dict[str, Any] | None) -> bool:
    """Does `text` acknowledge THIS request: a request cue and the request's
    own subject (or song) in the same words?"""
    try:
        cue = _SCHEDULED_CUE if (rec or {}).get("origin_kind") == "scheduled_request" else _CUE
        if not rec or not text or not cue.search(text):
            return False
        low = _norm(text)
        for w in rec.get("words") or ():
            n = _norm(w).strip()
            if n and f" {n} " in low:
                return True
        return False
    except Exception:  # noqa: BLE001
        return False


#: Claims about the requester the station never has: a person, a channel,
#: a dedication, a place, a crowd.
_CHANNEL = re.compile(
    r"\b(?:call(?:er|ers|ed\s+in|ing\s+in)|(?:a|the)\s+call\b|phon(?:e|ed)\s+in|phone\s+call|text(?:ed)?\s+(?:in|us|me)"
    r"|(?:wrote|writes|writing)\s+in|e-?mail(?:ed)?|messag(?:e|ed)\s+(?:us|me)|on\s+the\s+line"
    r"|request\s+line|dedicat\w*|shout-?\s?out|goes\s+out\s+to|going\s+out\s+to)\b", re.I)
_CROWD = re.compile(
    r"\b(?:popular\s+demand|(?:lots|plenty)\s+of\s+(?:you|requests)|(?:so\s+)?many\s+(?:of\s+you|requests)"
    r"|a\s+(?:bunch|ton|flood|pile)\s+of\s+requests|(?:everyone|everybody)(?:'s|\s+has|\s+have|\s+keeps)"
    r"\s+(?:been\s+)?ask\w*|requests\s+(?:are|have\s+been|keep)\s+(?:pouring|coming|rolling))\b", re.I)
#: "<Name> asked for", "a request from <Name>", "requested by <Name>",
#: "from <Place>"
_NAMED = re.compile(
    r"(?:\b(?:request(?:ed)?\s+(?:from|by)|asked\s+by|courtesy\s+of)\s+(?P<a>[A-Z][\w'’-]+))"
    r"|(?:\b(?P<b>[A-Z][a-z][\w'’-]*)\s+(?:asked\s+for|requested|wanted|wants|is\s+asking))"
    r"|(?:\brequest\w*\b[^.!?]{0,40}\bfrom\s+(?:over\s+in\s+|out\s+in\s+|down\s+in\s+|up\s+in\s+)?"
    r"(?P<c>[A-Z][\w'’-]+))")
_NOT_A_NAME = {"we", "you", "they", "someone", "somebody", "a", "an", "the", "this", "that",
               "here", "there", "it", "and", "so", "now", "next", "one", "she", "he", "i",
               "listener", "listeners", "everyone", "everybody", "anyone", "who",
               # F4 (Lab 11-28): generic collective words name nobody --
               # "Folks wanted more Ada Venn" is not a person called Folks
               "folks", "people", "y'all", "yall", "friends", "fans", "guys", "all",
               "many", "some", "others", "everyone's", "somebody's", "someone's"}


def invented(text: str, rec: dict[str, Any] | None,
             supplied: Iterable[str] = ()) -> str | None:
    """'<kind>:<words>' when `text` claims something about a request that
    the station does not know, else None.

    With no acknowledgment due (`rec` None) ANY request claim is invented:
    nobody asked for this song. With one due, the request may be named,
    but never its requester -- a name, a place, a channel (a call, a text,
    a dedication) or a crowd. `supplied`: names the break was given (the
    songs' artists and titles, the station), which are never a requester."""
    try:
        if not text:
            return None
        if rec is None:
            for claim in _CLAIM.finditer(_masked(text, supplied)):
                if claim.group(0).split()[0].lower() in _NO_ASKER:
                    continue                      # "Nobody asked for the cold"
                return f"unsupported_request:{claim.group(0).lower()}"
            return None
        text = _masked(text, [s for s in supplied
                              if _norm(s).strip() not in {_norm(w).strip()
                                                          for w in rec.get("words") or ()}])
        if rec.get("origin_kind") == "scheduled_request":
            m = _CUE.search(text)
            if m:
                # scheduled earlier, not asked for now
                return f"scheduled_as_request:{m.group(0).lower()}"
        m = _CHANNEL.search(text)
        if m:
            return f"request_channel:{m.group(0).lower()}"
        m = _CROWD.search(text)
        if m:
            return f"request_crowd:{m.group(0).lower()}"
        ok = {_norm(s).strip() for s in supplied if s} | {
            _norm(w).strip() for w in rec.get("words") or ()}
        ok_tokens = {t for s in ok for t in s.split()}
        for m in _NAMED.finditer(text):
            name = next(g for g in (m.group("a"), m.group("b"), m.group("c")) if g)
            n = _norm(name).strip()
            if n in _NOT_A_NAME or n in ok_tokens:
                continue
            return f"request_person:{name}"
        return None
    except Exception:  # noqa: BLE001
        return None


# --- the floor's words ---------------------------------------------------------------------

#: INTRO: the sentence that introduces the request's song. {what} is the
#: request; {song} is how the song is named -- its title when the request is
#: the song's own artist (never "more Ada Venn, so here's Ada Venn"),
#: otherwise "<title>" from "<artist>". No pronoun for an artist, ever.
INTRO_POOL: tuple[tuple[str, str], ...] = (
    ("rq.intro.got", "We got a request for {what}, so here's {song}."),
    ("rq.intro.came_in", "A request came in for {what}, and this is {song}."),
    ("rq.intro.for_it", "This one's for the request for {what}: {song}."),
    ("rq.intro.asked", "Somebody asked for {what}. Here's {song}."),
    ("rq.intro.by_request", "By request, {what}: here's {song}."),
)
#: BACK: the sentence after the request's song, naming the song that ended.
BACK_POOL: tuple[tuple[str, str], ...] = (
    ("rq.back.that_was", "That was {song}, for the request for {what}."),
    ("rq.back.came_in", "{song_cap} there, because a request came in for {what}."),
    ("rq.back.asked", "Somebody asked for {what}, and that was {song}."),
    ("rq.back.by_request", "That was {song}, by request: {what}."),
)
#: A Programming Calendar item: on schedule, not "someone just asked". It
#: names what was scheduled ({what}) as well as the song, because the
#: acknowledgment is paid by the request's own words beside a schedule word
#: (`spoken`) -- "Lined up for this time, here's <title>" said neither for
#: an artist or a genre (Lab 11-28, F2: 160 of 160 such breaks unpaid).
SCHEDULED_POOL: tuple[tuple[str, str], ...] = (
    ("rq.sched.1", "Right on schedule, {what}: here's {song}."),
    ("rq.sched.2", "As scheduled, it's time for {what}, and this is {song}."),
    ("rq.sched.3", "Lined up for this time, {what}: here's {song}."),
)
#: ... and after its song, naming the song that ENDED (F2b: the intro lines
#: said after the song introduced a song that had just played).
SCHEDULED_BACK_POOL: tuple[tuple[str, str], ...] = (
    ("rq.sched.back.1", "That was {song}, right on schedule for {what}."),
    ("rq.sched.back.2", "{song_cap} there, as scheduled: {what}."),
    ("rq.sched.back.3", "That was {song}, lined up for this time: {what}."),
)
#: A scheduled named song: {song} is the request's own words already.
SCHEDULED_SONG_POOL: tuple[tuple[str, str], ...] = (
    ("rq.sched.song.1", "Right on schedule, here's {song}."),
    ("rq.sched.song.2", "As scheduled, this is {song}."),
    ("rq.sched.song.3", "Lined up for this time, here's {song}."),
)
SCHEDULED_SONG_BACK_POOL: tuple[tuple[str, str], ...] = (
    ("rq.sched.song.back.1", "That was {song}, right on schedule."),
    ("rq.sched.song.back.2", "{song_cap} there, as scheduled."),
)
#: A one-shot request for a named song: {what} already names it.
SONG_INTRO_POOL: tuple[tuple[str, str], ...] = (
    ("rq.song.got", "We got a request for {what}, so here it is."),
    ("rq.song.came_in", "A request came in for {what}. Here it is."),
    ("rq.song.by_request", "This one's by request: {what}."),
)


#: ED-004 (Owner 2026-12-05): the acknowledgment ALONE, for a host's draft
#: that already names the request's song and only left out that it was asked
#: for. One sentence beside the host's own introduction, so the song is
#: never named twice. Each pays `spoken`: a request cue and the request's
#: own words ({what}).
ACK_INTRO_POOL: tuple[tuple[str, str], ...] = (
    ("rq.ack.asked", "Somebody asked for {what}."),
    ("rq.ack.came_in", "A request came in for {what}."),
    ("rq.ack.by_request", "This next one's by request: {what}."),
)
ACK_BACK_POOL: tuple[tuple[str, str], ...] = (
    ("rq.ack.back.by_request", "That one was by request: {what}."),
    ("rq.ack.back.asked", "Somebody asked for {what}, and that was it."),
)
ACK_SCHEDULED_POOL: tuple[tuple[str, str], ...] = (
    ("rq.ack.sched.1", "Right on schedule: {what}."),
    ("rq.ack.sched.2", "As scheduled, it's time for {what}."),
)
ACK_SCHEDULED_BACK_POOL: tuple[tuple[str, str], ...] = (
    ("rq.ack.sched.back.1", "That one was right on schedule: {what}."),
)


def cue_said(text: str, rec: dict[str, Any] | None,
             supplied: Iterable[str] = ()) -> bool:
    """Does `text` already talk about a request (or, for a scheduled one, a
    schedule) in its own words? Read with every supplied name masked, as
    `invented` reads it."""
    try:
        cue = _SCHEDULED_CUE if (rec or {}).get("origin_kind") == "scheduled_request" else _CUE
        return bool(cue.search(_masked(text, supplied)))
    except Exception:  # noqa: BLE001
        return True


def ack_clause(rec: dict[str, Any], *, avoid: Iterable[str] = ()
               ) -> tuple[str, str] | None:
    """(template_id, sentence): the acknowledgment alone, in the station's
    words, for the completion of a host's draft (required_hosting
    .complete_service). Variety as `clause`: entered at the request's own
    seed, stepping over the templates recent acknowledgments aired with."""
    try:
        if not rec or not str(rec.get("what") or "").strip():
            return None
        back = (rec.get("form") or INTRO) == BACK
        if rec.get("origin_kind") == "scheduled_request":
            pool = ACK_SCHEDULED_BACK_POOL if back else ACK_SCHEDULED_POOL
        else:
            pool = ACK_BACK_POOL if back else ACK_INTRO_POOL
        skip = set(avoid or ())
        start = seed_of(rec) % len(pool)
        order = [pool[(start + k) % len(pool)] for k in range(len(pool))]
        tid, tpl = next((t for t in order if t[0] not in skip), order[0])
        sentence = tpl.format(what=str(rec["what"]).strip())
        return (tid, sentence) if spoken(sentence, rec) else None
    except Exception:  # noqa: BLE001
        return None


def _song_words(rec: dict[str, Any], form: str) -> str:
    title, artist = rec.get("song_title") or "", rec.get("song_artist") or ""
    same_artist = bool(rec.get("subject_artist")) and _norm(rec["subject_artist"]) == _norm(artist)
    named_song = rec.get("subject_kind") == "song"
    if same_artist and not title:
        return ""                        # never "more Ada Venn, so here's Ada Venn"
    if not artist or same_artist or named_song:
        return title or artist
    if not title:
        return artist
    return f"{title} from {artist}" if form == BACK else f"{artist} with {title}"


def seed_of(rec: dict[str, Any]) -> int:
    import hashlib
    return int(hashlib.sha256(key(rec).encode()).hexdigest()[:8], 16)


def clause(rec: dict[str, Any], *, avoid: Iterable[str] = (),
           song_title: str | None = None, song_artist: str | None = None
           ) -> tuple[str, str] | None:
    """(template_id, sentence) for the floor, or None.

    VARIETY WITHOUT A NEW STORE: the pool is entered at a point drawn from
    the request's own identity (so two requests rarely sound alike), and
    any template in `avoid` -- the ones recent acknowledgments actually
    aired with, from break telemetry -- is stepped over while another is
    left. `song_title` / `song_artist`: the packet's own names for the
    song, when the writer has them."""
    try:
        if not rec or not rec.get("what"):
            return None
        form = rec.get("form") or INTRO
        rec = dict(rec, song_title=song_title if song_title is not None else rec.get("song_title"),
                   song_artist=song_artist if song_artist is not None else rec.get("song_artist"))
        song = _song_words(rec, form)
        if not song:
            return None
        # the request IS the song: its own lines say the title once
        named = rec.get("subject_kind") == "song"
        if rec.get("origin_kind") == "scheduled_request":
            pool = ((SCHEDULED_SONG_BACK_POOL if named else SCHEDULED_BACK_POOL)
                    if form == BACK else
                    (SCHEDULED_SONG_POOL if named else SCHEDULED_POOL))
        else:
            pool = (SONG_INTRO_POOL if named
                    else BACK_POOL if form == BACK else INTRO_POOL)
        skip = set(avoid or ())
        start = seed_of(rec) % len(pool)
        order = [pool[(start + k) % len(pool)] for k in range(len(pool))]
        tid, tpl = next((t for t in order if t[0] not in skip), order[0])
        return tid, tpl.format(what=rec["what"], song=song,
                               song_cap=song[:1].upper() + song[1:])
    except Exception:  # noqa: BLE001
        return None
