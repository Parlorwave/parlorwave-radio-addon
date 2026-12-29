"""The DJ's side of the conversation about the music: each Ask the reader
found, applied to the queue's program, with the answer the listener hears.

Conversational Music Programming V2. Deterministic: given the program, the
library and the station clock, the same words always do the same thing.
Nothing here writes Music Assistant; a one-shot request is only CREATED
here (state waiting), and mix_api attempts it through the executor and
then says what really happened (`say_request`).

THE RULES THE LISTENER CAN RELY ON
  * Words naming other music never change a preference they did not name
    (Lab F2): "no more Pearl Jam" leaves the Christmas mix exactly as it was.
  * A follow-up with no subject ("make it every third song", "less of
    that") is about the conversation's focus -- the last thing asked for,
    for FOCUS_TTL -- or the only preference running. With several and no
    focus the DJ asks which; it never guesses.
  * "Back to normal" / "forget those changes" ends every preference and
    every keep-out; requests the listener made by name stay lined up (and
    the DJ says so); "cancel everything" drops those too.
  * SPECIFIC BEATS GENERAL, out loud: an artist the listener asked for by
    name is played even when a genre they asked for less of covers it, and
    the DJ says so when either is set; a keep-out of an ARTIST is applied to
    every genre, era or theme the station adds.
  * "Only X" is never promised as exclusive: the listener's own songs stay
    in the queue. Either the DJ describes the most it can safely do (every
    open slot, with the reason some of the listener's songs will still
    play), or it offers every other song and points at a station.
  * Nothing is said to have happened unless it did: a preference is a
    promise about the coming songs; a request is "up next" only when Music
    Assistant shows it there, otherwise it is "lined up" with the reason.
  * ORDINARY PLAYBACK IS THE PANEL'S (Owner, 11-18): a bare "Play Even
    Flow" or "Play the Beatles" is handed back unanswered (`handled`
    False), so the panel's own song and station flow plays it as before
    V2. Only a category ("play 90s rock") gets the DJ's question.
  * "All Christmas music" is Christmas in every eligible slot, without a
    question, and the DJ says plainly when the library is too small to
    keep it up (Owner, 11-18).
  * A name the library does not know is never guessed: a near spelling is
    ASKED about ("Did you mean the Beatles?"), and only the same letters
    spaced differently ("pearljam", "REM") count as the name.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import mix_directive as MD
import mix_program as MP
import mix_reader as R
import mix_subjects as MS
import request_hosting
import station_resolver as SR

import logging
logger = logging.getLogger("musicbrain")


@dataclass
class Ctx:
    prog: MP.Program
    now: datetime
    queue: dict[str, Any]
    session_id: str | None
    catalog: Callable[[], MS.Catalog]
    history: Callable[[], list[dict[str, Any]]]
    text: str = ""
    #: the household's actual plays, {uri: when it last started}
    #: (mix_api._heard): a one-shot pick prefers the least recently heard
    heard: Callable[[], dict[str, str]] = lambda: {}
    #: the station's named zone (dj_context.station_zone), when known: "the
    #: rest of the day" ends at its midnight even on a daylight-saving night
    zone: Any = None
    #: a voice is asking (Assist): its questions are short, as they are heard
    voice: bool = False
    #: the queue items after the one playing, in order (mix_api reads a few,
    #: once, only when asked): "already coming up"
    upcoming: Callable[[], list[dict[str, Any]]] = lambda: []


@dataclass
class Said:
    reply: str
    ok: bool
    reason: str | None = None
    attempt: str | None = None          # a request id mix_api tries right away
    handled: bool = True
    #: a request id whose song is in the queue: mix_api takes it back out
    #: when Music Assistant still can, and says which
    remove: str | None = None


class _NoLibrary(Exception):
    pass


def _v(key: str, *options: str) -> str:
    """One of several ways to say the same thing, chosen by the words (so a
    sentence always gets the same answer, and different sentences vary)."""
    h = int(hashlib.sha256(key.encode()).hexdigest()[:6], 16)
    return options[h % len(options)]


def _q(title: str) -> str:
    return f"“{title}”"


def _song(t: dict[str, Any] | MP.Request) -> str:
    title = t.title if isinstance(t, MP.Request) else t.get("title")
    artist = t.artist if isinstance(t, MP.Request) else t.get("artist")
    return f"{_q(title)} by {artist}" if artist else _q(title)


def _ttl(ask: R.Ask, ctx: Ctx) -> timedelta:
    """How long the asked change lasts: until the clock time "for the rest
    of the day" names (the next local midnight, Owner 12-07), else the hours
    asked (at most MAX_TTL), else DEFAULT_TTL."""
    rest = MD.rest_of(ask.text)
    if rest:
        end = MP.rest_of_end(rest, ctx.now, ctx.zone)
        left = end.astimezone(timezone.utc) - ctx.now.astimezone(timezone.utc)   # instants
        if left > timedelta(0):
            return left
    return min(MP.MAX_TTL, ask.ttl or MP.DEFAULT_TTL)


# --- the entry point ------------------------------------------------------------------

def converse(asks: list[R.Ask], ctx: Ctx) -> tuple[MP.Program, list[Said]]:
    """Apply every ask in order to ctx.prog. Returns the program after them
    and what the DJ says to each. Never raises (a library that cannot be
    read is an honest answer, and nothing changes)."""
    out: list[Said] = []
    cat_cache: list[MS.Catalog] = []
    load = ctx.catalog

    def catalog() -> MS.Catalog:
        if not cat_cache:
            try:
                cat_cache.append(load())
            except Exception as exc:  # noqa: BLE001 - ma_catalog.CatalogError
                raise _NoLibrary() from exc
        return cat_cache[0]
    ctx = replace(ctx, catalog=catalog)

    answered = _answer(asks, ctx)
    if answered is not None:
        return answered
    asked = None                   # the question a clause of THIS turn asked
    for ask in _expand_all(asks, ctx):
        before = ctx.prog
        try:
            prog, said = _one(ask, ctx)
        except _NoLibrary:
            if _bare(ask):                 # ordinary playback: still the panel's
                prog, said = before, Said("", False, "not_a_mix_request", handled=False)
            else:
                prog, said = before, Said("I can't read your music library right now, so "
                                          "nothing changed. Try again in a moment.", False,
                                          "library_unavailable")
        if said.reason and said.ok is False and prog is not before and prog.clarify is None:
            prog = before                      # a refusal changes nothing
        # ONE TURN KEEPS THE QUESTION IT ASKED (F-03-04). Adding, removing
        # or requesting music clears a pending question because a NEW
        # instruction supersedes an OLD one -- not one asked a clause ago
        # in the same breath: "more Johnny and more Pearl Jam" said "Do you
        # mean Johnny Cash or Johnny Marr?" and then saved no question, so
        # the answer went nowhere. Only those ops give it back; a cancel, a
        # status, an adjustment or a question of its own decides as before,
        # and a question from an earlier TURN is still superseded.
        if prog.clarify is not None and prog.clarify is not before.clarify:
            asked = prog.clarify
        elif (asked is not None and prog.clarify is None and said.ok
              and ask.op in _KEEPS_THE_TURNS_QUESTION):
            prog = prog.with_clarify(asked)
        ctx = replace(ctx, prog=prog)
        out.append(said)
    return ctx.prog, out


#: The ops whose write clears a pending question only incidentally
#: (_put_add, the avoid and the request writers): within one turn they give
#: back the question an earlier clause of that turn asked (F-03-04).
_KEEPS_THE_TURNS_QUESTION = frozenset({R.SET, R.MORE, R.LESS, R.REMOVE, R.ONE_SHOT})


#: "never mind" and the few words that mean the same (Owner, 11-18 final,
#: decision 3): handled HERE, never handed back (the panel once offered a
#: "never mind" station). The eligible pending ask -- what was asked in the
#: last 30 minutes (the focus) -- is cancelled; a pending question was already
#: answered "no" (_answer); otherwise the DJ says there is nothing to cancel
#: and nothing is written.
_NEVER_MIND = re.compile(r"^(?:never ?mind|nevermind|forget it|forget that|forget about it)$")
#: "no thanks" (Owner, 11-18 delta2 review, correction 2) declines the
#: CURRENTLY ACTIVE pending question or offer only -- answered "no" by
#: _answer before it ever gets here. It never reaches back into the focus:
#: a preference or a request asked for minutes ago is not undone by it.
#: With nothing pending it is still answered here (never a station), and
#: nothing is written.
_NO_THANKS = re.compile(r"^(?:no thanks|no thank you)$")
NOTHING_TO_CANCEL = "Okay, nothing to cancel."


def _bare(ask: R.Ask) -> bool:
    """A bare "play X": ordinary playback unless X is a category. A bare
    "play something" is handed back too when the library cannot say whether
    a song is called that (the panel asks "Which song?")."""
    if ask.op == R.ONE_SHOT and ask.kind == R.TITLE_OR_ANY and not ask.resolved:
        return True
    return ask.op == R.ONE_SHOT and ask.kind == R.EITHER and not ask.explicit_next \
        and not ask.resolved


def _expand_all(asks: list[R.Ask], ctx: Ctx) -> list[R.Ask]:
    out: list[R.Ask] = []
    for a in asks:
        try:
            out.extend(_expand(a, ctx))
        except _NoLibrary:
            out.append(a)
    return out


_LIST_SPLIT = re.compile(r"\s*,\s*(?:and\s+|&\s+)?|\s+and\s+|\s*&\s*")


def _expand(ask: R.Ask, ctx: Ctx) -> list[R.Ask]:
    """"more Pearl Jam and Queen" is two asks -- unless the whole is one
    name the library knows ("Simon and Garfunkel")."""
    if ask.op not in (R.SET, R.MORE, R.LESS, R.REMOVE) or ask.resolved or not ask.subject:
        return [ask]
    parts = [x for x in _LIST_SPLIT.split(ask.subject) if x and x.strip()]
    if len(parts) < 2 or len(parts) > MP.MAX_ADDS:
        return [ask]
    cat = ctx.catalog()
    if MS.resolve(ask.subject, cat).status != MS.UNKNOWN:
        return [ask]
    words = [R._subject_words(x) for x in parts]
    if not all(w and MS.resolve(w, cat).status == MS.OK for w in words):
        return [ask]
    return [replace(ask, subject=w) for w in words]


def _one(ask: R.Ask, ctx: Ctx) -> tuple[MP.Program, Said]:
    p = ctx.prog
    if ask.op == R.NOT_MINE:
        return p, Said("", False, "not_a_mix_request", handled=False)
    if ask.op == R.NO and _NO_THANKS.match(ask.text or ""):
        # no question or offer is pending (_answer would have taken it):
        # nothing to decline, and the focus is not this phrase's to undo
        return p, Said(NOTHING_TO_CANCEL, True, "nothing_to_cancel")
    if ask.op == R.NO and _NEVER_MIND.match(ask.text or ""):
        # "never mind" right after asking for something: drop that (the
        # conversation's focus); with nothing to cancel, say so -- still ours
        ref = (p.focus or {}).get("ref")
        if p.pref(ref) is not None or p.request(ref) is not None:
            return _adjust(R.Ask(R.ADJUST, remove=True, text=ask.text), ctx)
        return p, Said(NOTHING_TO_CANCEL, True, "nothing_to_cancel")
    if ask.op in (R.YES, R.NO):
        return p, Said("", False, "not_a_mix_request", handled=False)
    if ask.op == R.SWAP:
        return _swap(ask, ctx)
    if ask.op == R.UNREADABLE:
        return p, Said(_REFUSALS.get(ask.problem or "", "I couldn't set that up; nothing changed."),
                       False, ask.problem)
    if ask.op == R.STATUS:
        return p, Said(status_line(p, ctx.now), True)
    if ask.op == R.CANCEL_ALL:
        return _cancel_all(ask, ctx)
    if ask.op == R.CANCEL_REQUEST:
        return _cancel_request(ask.subject, ctx)
    if ask.op == R.EXTEND:
        return _extend(ask, ctx)
    if ask.op == R.ADJUST:
        return _adjust(ask, ctx)
    if ask.op == R.REMOVE:
        return _remove(ask, ctx)
    if ask.op == R.LESS:
        return _less(ask, ctx)
    if ask.op == R.MORE:
        return _more(ask, ctx)
    if ask.op == R.SET:
        return _set(ask, ctx)
    if ask.op == R.ONE_SHOT:
        return _one_shot(ask, ctx)
    return p, Said("", False, "not_a_mix_request", handled=False)


# --- answering the DJ's own question ---------------------------------------------------------

_ORDINAL = {"first": 0, "1st": 0, "one": 0, "second": 1, "2nd": 1, "two": 1, "other": 1,
            "third": 2, "3rd": 2, "three": 2, "last": -1}


def _answer(asks: list[R.Ask], ctx: Ctx) -> tuple[MP.Program, list[Said]] | None:
    """When the DJ asked something and these words answer it, the answer."""
    c = ctx.prog.clarify
    if not c:
        return None
    first = asks[0] if asks else R.Ask(R.NOT_MINE)
    cleared = ctx.prog.with_clarify(None)
    if first.op == R.NO:
        return cleared, [Said(_v(ctx.text, "No problem, nothing changed.",
                                 "Okay, leaving it as it is. Nothing changed."), True)]
    chosen: dict[str, Any] | None = None
    if c.get("kind") == "yes_no":
        if first.op == R.YES:
            chosen = c.get("yes")
    elif c.get("kind") == "options":
        opts = c.get("options") or []
        t = SR.norm(ctx.text)
        m = re.search(r"\b(first|1st|second|2nd|third|3rd|last|other)\b", t)
        if m and len(asks) == 1 and asks[0].op in (R.NOT_MINE, R.YES) and (
                m.group(1) != "other" or len(opts) == 2):
            i = _ORDINAL[m.group(1)]
            if -len(opts) <= i < len(opts):
                chosen = opts[i].get("ask")
        if chosen is None:
            hits = [o for o in opts if _names_option(t, o)]
            if len(hits) == 1:
                chosen = hits[0].get("ask")
        song = c.get("song") or {}
        if chosen is None and song.get("title") and first.op == R.NOT_MINE:
            # "Harbor Lights" to "Night Drive by Lumen Row or by Pine Harbor?": that
            # song, by the artist named, looked for afresh
            who = _ANSWER_ARTIST_LEAD.sub("", t).strip()
            if who and len(who.split()) <= 5:
                chosen = R.Ask(R.ONE_SHOT, kind=R.SONG, title=song["title"], artist=who,
                               provider=song.get("provider"), version=song.get("version"),
                               explicit_next=True, text=ctx.text).to_dict()
    if chosen is None:
        if first.op == R.YES:
            return ctx.prog, [Said(c.get("question") or "Sorry, which one?", True)]
        return None                     # not an answer: read the words afresh
    try:
        prog, said = _one(R.Ask.from_dict(chosen), replace(ctx, prog=cleared))
    except _NoLibrary:
        return ctx.prog, [Said("I can't read your music library right now, so nothing "
                               "changed.", False, "library_unavailable")]
    return prog, [said]


def answers_clarify(prog: MP.Program | None, text: str) -> bool:
    """Do these words pick one of the options the DJ just offered? (Then
    "next", as in "a Pearl Jam song next", is an answer, not playback.)"""
    c = (prog.clarify if prog else None) or {}
    if c.get("kind") != "options":
        return False
    t = SR.norm(text)
    return sum(1 for o in c.get("options") or [] if _names_option(t, o)) == 1


#: What may come before an artist named in answer to "who sings the one you
#: want?" ("the one by Harbor Lights", "it's Harbor Lights", "I mean Harbor Lights").
_ANSWER_ARTIST_LEAD = re.compile(
    r"^(?:(?:no|nope|i mean|i meant|it s|its|it is|the one|one|the|a|version|"
    r"original|sung|by|from|please|i want|i d like|the version)\b\s*)+")

#: Words an answer may carry besides the option itself ("the Beatles,
#: please", "I mean Johnny Marr", "just one song").
_ANSWER_FILLER = frozenset("""
    the a an please yes yeah yep ok okay um uh oh i mean meant think go with
    that this one ones song songs for me just sure lets let's do it them
""".split())


def _names_option(t: str, opt: dict[str, Any]) -> bool:
    """Are these words AN ANSWER naming this option -- the option and
    nothing but filler? A sentence that names an option inside an
    instruction of its own ("play Jeremy by Pearl Jam next" while the DJ
    asked "a Pearl Jam song next, or more in the rotation?") is not an
    answer, and is read afresh (review finding, 11-17)."""
    names = sorted({SR.norm(w) for w in [opt.get("label", "")] + list(opt.get("aliases") or [])
                    if SR.norm(w)}, key=len, reverse=True)
    for w in names:
        if re.search(rf"\b{re.escape(w)}\b", t):
            rest = re.sub(rf"\b{re.escape(w)}\b", " ", t).split()
            if all(x in _ANSWER_FILLER for x in rest):
                return True
        elif len(t) >= 3 and t in w:           # part of the name ("Marr")
            return True
    return False


def _clarify_options(ctx: Ctx, question: str, options: list[dict[str, Any]], *,
                     song: dict[str, Any] | None = None) -> tuple[MP.Program, Said]:
    c = {"kind": "options", "question": question, "options": options,
         "at": MP._iso(ctx.now)}
    if song:
        # "which artist's?": an answer naming another artist is that song by them
        c["song"] = {k: v for k, v in song.items() if v}
    return ctx.prog.with_clarify(c), Said(question, True, "clarify")


def _clarify_yes(ctx: Ctx, question: str, yes: R.Ask) -> tuple[MP.Program, Said]:
    c = {"kind": "yes_no", "question": question, "yes": yes.to_dict(),
         "at": MP._iso(ctx.now)}
    return ctx.prog.with_clarify(c), Said(question, True, "clarify")


# --- resolving what music the words name --------------------------------------------------------

def _resolve(ask: R.Ask, ctx: Ctx) -> tuple[dict[str, Any] | None, Said | None,
                                            MP.Program | None]:
    """(subject, None, None) or (None, the DJ's answer, program to keep)."""
    if ask.resolved:
        return ask.resolved, None, None
    words = ask.subject or ""
    res = MS.resolve(words, ctx.catalog())
    if res.status == MS.OK:
        return res.subject, None, None
    asked = res.asked or words
    if res.status == MS.AMBIGUOUS:
        cat = ctx.catalog()
        opts = []
        for name in res.candidates[:3]:
            subj = _candidate(name, words, cat)
            if subj:
                opts.append({"label": subj["label"], "ask": replace(ask, resolved=subj).to_dict()})
        if len(opts) >= 2:
            names = " or ".join(o["label"] for o in opts)
            prog, said = _clarify_options(ctx, f"Do you mean {names}?", opts)
            return None, said, prog
    if res.status == MS.FOLDED and res.subject:
        parent = MS.label(res.subject)
        q = (f"Your library doesn't keep {asked} separate; it's all filed under "
             f"{res.note}. Want me to go with {parent} instead?")
        prog, said = _clarify_yes(ctx, q, replace(ask, resolved=res.subject))
        return None, said, prog
    if res.status == MS.UNKNOWN:
        near = MS.suggest(words, ctx.catalog())
        if near is not None:
            q = f"I don't see any {asked} in your library. Did you mean {near['label']}?"
            prog, said = _clarify_yes(ctx, q, replace(ask, resolved=near))
            return None, said, prog
    return None, Said(f"I don't see any {asked} in your library, so nothing changed.", False,
                      "not_in_library"), None


def _candidate(name: str, words: str, cat: MS.Catalog) -> dict[str, Any] | None:
    era, _rest = SR.parse_era(words)
    if name in cat.artists():
        return MS._artist(name, era)
    g = next((g for g in cat.snap.genres if g["name"] == name), None)
    return MS._genre(g, era, "exact", SR.norm(words)) if g else None


def _active_match(words: str | None, prog: MP.Program) -> MP.Pref | None:
    """A running preference the words name, without reading the library
    ("cancel the Beatles part" when the Beatles are being mixed in)."""
    w = MS.clean_phrase(words or "")
    if not w:
        return None
    for p in prog.prefs:
        s = p.subject
        names = {SR.norm(s.get("label")), SR.norm(s.get("artist")), SR.norm(s.get("genre")),
                 SR.norm(s.get("asked")), SR.norm(MS.short(s))}
        if s.get("kind") == MS.THEME and MD._theme_named(words or ""):
            names.add(w)
        if w in {n for n in names if n}:
            return p
    return None


def _pool(subject: dict[str, Any], ctx: Ctx, prog: MP.Program | None = None
          ) -> list[dict[str, Any]]:
    import mix_executor as MX
    return MX._avoid_filter(prog or ctx.prog, subject, ctx.catalog(),
                            MS.pool(subject, ctx.catalog()))


def _dynamic(ctx: Ctx) -> bool:
    """A dynamic queue (a Pandora station, an Endless Mix) that would rebuild
    itself around a song sent next: MA before 2.11. From 2.11.0rc3 MA keeps
    every finite item sent next (the V1 rule, Lab 12-06), so nothing is
    refused for it."""
    if ctx.queue.get("is_dynamic") is not True:
        return False
    try:
        import provider_music as PM
        return not PM.finite_next_kept_on_dynamic()
    except Exception:  # noqa: BLE001
        return True


def _dynamic_name(item: Any) -> str:
    """What the listener is on: "a Pandora station", or "an Endless Mix"
    (P1: a Pandora station is not an Endless Mix)."""
    try:
        import provider_music as PM
        dom = PM.domain_of(item) if item else None
        if dom:
            return f"a {PM.display(dom)} station"
    except Exception:  # noqa: BLE001
        pass
    return "an Endless Mix"


def _dynamic_line(item: Any, what: str) -> str:
    return (f"You're on {_dynamic_name(item)}, which rebuilds itself around anything I "
            f"add on this Music Assistant version, so I can't {what} there.")


# --- preferences ----------------------------------------------------------------------------

def _set(ask: R.Ask, ctx: Ctx) -> tuple[MP.Program, Said]:
    subj, said, kept = _resolve(ask, ctx)
    if subj is None:
        return kept or ctx.prog, said
    name = subj["label"]
    if _dynamic(ctx):
        return ctx.prog, Said(_dynamic_line(ctx.queue.get("current_item"), f"mix {name} in"),
                              False, "dynamic_queue")
    entries = _pool(subj, ctx)
    theme = subj.get("kind") == MS.THEME
    n = len(entries)
    if ask.every == 1:
        artists = {str(e.get("artist") or "").lower() for e in entries}
        if n < MD.POOL_MIN_ONLY or len(artists) < MD.POOL_MIN_ONLY_ARTISTS:
            if n < (MD.POOL_MIN_CADENCE if theme else MP.MIN_POOL):
                return ctx.prog, _small(subj, n, every=2)
            if theme:
                # Owner, 11-18: "all Christmas music" is Christmas in every
                # eligible slot, no question; the limit said plainly
                prog, said = _put_add(ctx, subj, mode=MP.EVERY, every=1, level=None,
                                      ttl=_ttl(ask, ctx), text=ask.text, pool_n=n)
                if said.ok:
                    said = replace(said, reply=said.reply + (
                        f" I've only got {n} {MS.mass(subj)} song{'s' if n != 1 else ''}, so once "
                        f"they've all played, your own music fills in until they can come round "
                        f"again."))
                return prog, said
            q = (f"I can't make it all {name} without clearing out your queue, and I don't do "
                 f"that. The most I can do is {name} every other song. Want that? For nothing "
                 f"but {name}, start a {MS.mass(subj)} station instead.")
            return _clarify_yes(ctx, q, replace(ask, every=2, resolved=subj))
    elif ask.every:
        floor = MD.POOL_MIN_CADENCE if theme else MP.MIN_POOL
        if n < floor:
            return ctx.prog, _small(subj, n, every=ask.every)
    else:
        floor = MD.POOL_MIN_CADENCE if theme else MP.MIN_POOL
        if n < floor:
            return ctx.prog, _small(subj, n, every=None)
    mode = MP.EVERY if ask.every else MP.SHARE
    return _put_add(ctx, subj, mode=mode, every=ask.every, level=None if ask.every
                    else (ask.level or MP.NORMAL), ttl=_ttl(ask, ctx), text=ask.text, pool_n=n)


def _put_add(ctx: Ctx, subj: dict[str, Any], *, mode: str, every: int | None,
             level: str | None, ttl: timedelta, text: str, pool_n: int | None,
             say: str | None = None) -> tuple[MP.Program, Said]:
    prog = ctx.prog
    old = prog.by_key(subj["key"], adds=True)
    avoided = prog.by_key(subj["key"], adds=False)
    if old is None:
        prog, pid = prog.next_id("p")
        created = MP._iso(ctx.now)
        inserted: tuple = ()
        count = 0
        # a NEW request: the DJ may say so when its first song comes on
        ack = request_hosting.ack_due()
    else:
        # the same request, adjusted: its acknowledgment is unchanged
        pid, created, inserted, count = old.id, old.created_at, old.inserted, old.count
        ack = old.ack
    new = MP.Pref(id=pid, subject=subj, mode=mode, every=every, level=level,
                  created_at=created, expires_at=MP._iso(ctx.now + ttl),
                  origin_text=text[:200], inserted=inserted, count=count, ack=ack)
    others = [p for p in prog.adds if p.key != new.key]
    set_aside: list[MP.Pref] = []
    if new.only:
        set_aside, others = others, []
    else:
        only = next((p for p in others if p.only), None)
        if only is not None:
            oname = only.subject["label"]
            return ctx.prog, Said(f"Right now it's {oname} in every open slot, so there's no "
                                  f"room for {subj['label']}. Say “{oname} every other "
                                  f"song” first and I'll fit {subj['label']} in.",
                                  False, "only_is_exclusive")
    problem = MP.capacity_problem(others + [new])
    if problem == "too_many":
        first = others[0].subject["label"]
        return ctx.prog, Said(f"I'm already working three things in. Drop one first, like "
                              f"“cancel the {first} part”, and I'll fit "
                              f"{subj['label']} in.", False, "too_many")
    if problem == "too_much":
        return ctx.prog, Said("That would leave almost none of your own music. "
                              + _lighter(subj, others), False, "too_much")
    for p in set_aside:
        prog = prog.drop_pref(p.id)
    if avoided is not None:
        prog = prog.drop_pref(avoided.id)
    if prog.session_id is None:
        prog = replace(prog, session_id=ctx.session_id)
    prog = prog.put_pref(new).with_focus(new.id, ctx.now).with_clarify(None)
    reply = say or _say_add(new, old, ctx, pool_n)
    if set_aside:
        reply += f" I've set {MP._join([p.subject['label'] for p in set_aside])} aside."
    if avoided is not None:
        reply += f" (I'd been keeping {subj['label']} out; not any more.)"
    reply += _overlap_note_for_add(new, prog, ctx)
    return prog, Said(reply, True)


def _lighter(subj: dict[str, Any], others: list[MP.Pref]) -> str:
    """A combination that does fit, or which one to drop."""
    room = MP.MAX_SHARE - sum(MP.share_of(p) for p in others)
    name = subj["label"]
    for n in range(2, MD.EVERY_MAX + 1):
        if 1.0 / n <= room + 1e-9:
            light = MP.SHARES[MP.LIGHT] <= room + 1e-9
            return (f"I can fit {name} every {MP.nth(n)[6:]}" +
                    (f", or just a little {MS.mass(subj)} now and then." if light else "."))
    biggest = max(others, key=MP.share_of)
    return (f"Ease off {MS.mass(biggest.subject)} first, and I'll fit {name} in.")


def _say_add(new: MP.Pref, old: MP.Pref | None, ctx: Ctx, pool_n: int | None) -> str:
    name = new.subject["label"]
    until = MP.clock(new.expires_at)
    theme = new.subject.get("kind") == MS.THEME
    key = f"{ctx.text}|{new.key}"
    if new.only:
        # Owner, 11-18 final, decision 4: about two sentences -- every
        # eligible slot and the stop time, the queue kept; the small-pool
        # sentence (_set) only when the pool is small
        return (f"{MS.cap(name)} in every slot I can safely use until {until}, and your own "
                f"songs stay in the queue, so one may still slip in around the news or a DJ "
                f"break.")
    if new.mode == MP.EVERY:
        if old is not None:
            return f"Okay, {MP.describe(new)} from here on, until {until}."
        if theme:
            base = f"You got it: {MP.describe(new)}, mixed into what's playing, until {until}."
            return base + (f" I found {pool_n} to choose from." if pool_n else "")
        every = MP.nth(new.every)
        return _v(key, f"Got it. {every.capitalize()} will be {name} until {until}.",
                  f"You got it: {name} {every}, until {until}.",
                  f"Done. {MS.cap(name)} {every}, until {until}.") + _small_note(new, pool_n)
    if old is not None and old.mode == MP.SHARE:
        up = MP.LEVELS.index(new.level) > MP.LEVELS.index(old.level)
        if new.level == old.level:
            return f"I'm already working {name} in. I'll keep it going until {until}."
        amount = MS.mass(new.subject)
        return (_v(key, f"Turning up the {amount}.", f"More {amount} it is.") if up else
                _v(key, f"Easing off the {amount} a little.", f"Okay, a bit less {amount}."))
    if old is not None:
        return f"Okay, back to just working {name} in now and then, not on a set count."
    amount = MS.mass(new.subject)
    if new.level == MP.LIGHT:
        line = _v(key, f"Sure, I'll sprinkle a little {amount} in.",
                  f"Nice. I'll mix some {amount} in now and then.",
                  f"You got it, a little {amount} here and there.")
    elif new.level == MP.HEAVY:
        line = _v(key, f"Going big on {amount}. I'll work plenty of it in.",
                  f"You got it. Lots more {amount} for a while.")
    else:
        line = _v(key, f"Sure, I'll work more {amount} into the rotation.",
                  f"Can do. More {amount} on the way.",
                  f"You got it. I'll lean on {name} a bit more for a while.")
    return line + _small_note(new, pool_n)


def _small_note(p: MP.Pref, n: int | None) -> str:
    if not n or n >= MP.SMALL_POOL or p.subject.get("kind") == MS.THEME:
        return ""
    if p.subject.get("kind") == MS.ARTIST:
        return f" I've only got {n} of their songs, so it'll ease off once I've played them."
    return f" There are only {n} in your library, so they'll run out after a while."


def _small(subj: dict[str, Any], n: int, *, every: int | None) -> Said:
    name = subj["label"]
    if subj.get("kind") == MS.THEME:
        code = "pool_too_small_for_only" if every == 1 else "pool_too_small"
        return Said(_refusal(code, n), False, code)
    if n == 0:
        return Said(f"I don't have any {MS.mass(subj)} I can play right now, so nothing "
                    f"changed.", False, "pool_empty")
    amount = MS.mass(subj)
    return Said(f"I've only got {n} {amount} song{'s' if n != 1 else ''} I can play, not enough "
                f"to keep that going. Ask for one next instead, like “play a {amount} song "
                f"next”.", False, "pool_too_small")


def _overlap_note_for_add(new: MP.Pref, prog: MP.Program, ctx: Ctx) -> str:
    """Say it when a keep-out and this preference touch."""
    notes = []
    cat = ctx.catalog()
    for a in prog.avoids:
        if new.subject.get("kind") == MS.ARTIST:
            if MS.overlaps(a.subject, new.subject, cat) >= 0.5:
                notes.append(f" {MS.cap(new.subject['label'])} is mostly filed under "
                             f"{a.subject['label']}, which you asked me to keep out. Since you "
                             f"asked for {new.subject['label']} by name, I'll still play them.")
        elif a.subject.get("kind") == MS.ARTIST and MS.overlaps(new.subject, a.subject, cat) > 0:
            notes.append(f" I'll leave {a.subject['label']} out of it, like you asked.")
    return "".join(notes)


def _more(ask: R.Ask, ctx: Ctx) -> tuple[MP.Program, Said]:
    hit = _active_match(ask.subject, ctx.prog)
    if hit is None and not ask.resolved:
        subj, said, kept = _resolve(ask, ctx)
        if subj is None:
            return kept or ctx.prog, said
        hit = ctx.prog.by_key(subj["key"])
        ask = replace(ask, resolved=subj)
    if hit is None or not hit.adds:
        return _set(replace(ask, op=R.SET, level=ask.level or MP.NORMAL,
                            resolved=ask.resolved or (hit.subject if hit else None)), ctx)
    return _step(hit, +1, ask, ctx)


def _step(p: MP.Pref, direction: int, ask: R.Ask, ctx: Ctx) -> tuple[MP.Program, Said]:
    """One preference a step more (+1) or less (-1). A lot less is two."""
    name = p.subject["label"]
    steps = 2 if (direction < 0 and ask.level == MP.HEAVY) else 1
    if p.mode == MP.SHARE:
        i = MP.LEVELS.index(p.level) + direction * steps
        if i >= len(MP.LEVELS):
            return ctx.prog, Said(f"That's already about as much {MS.mass(p.subject)} as I work in. Say "
                                  f"“{name} every other song” if you want it nailed "
                                  f"down.", False, "at_most")
        if i < 0:
            return _drop(p, ctx, _v(ctx.text, f"Okay, I'll stop working {name} in.",
                                    f"Got it, I'll leave {name} alone from here."))
        return _put_add(ctx, p.subject, mode=MP.SHARE, every=None, level=MP.LEVELS[i],
                        ttl=_ttl(ask, ctx), text=ask.text, pool_n=None)
    every = p.every - direction * steps
    if p.only and direction < 0:
        every = 2
    if every < 2:
        if p.only:
            return ctx.prog, Said(f"It's already {name} in every open slot.", False, "at_most")
        return ctx.prog, Said(f"Every other song is as often as I go for {name} alongside your "
                              f"music. Say “only {name}” for every slot I can.",
                              False, "at_most")
    if every > MD.EVERY_MAX:
        return _drop(p, ctx, f"Okay, no more {MS.mass(p.subject)} from me.")
    return _put_add(ctx, p.subject, mode=MP.EVERY, every=every, level=None, ttl=_ttl(ask, ctx),
                    text=ask.text, pool_n=None)


def _drop(p: MP.Pref, ctx: Ctx, line: str) -> tuple[MP.Program, Said]:
    prog = ctx.prog.drop_pref(p.id).with_focus(None, ctx.now)
    tail = " One already lined up may still play." if p.adds and p.inserted else ""
    return prog, Said(line + tail, True)


def _less(ask: R.Ask, ctx: Ctx) -> tuple[MP.Program, Said]:
    hit = _active_match(ask.subject, ctx.prog)
    if hit is None:
        subj, said, kept = _resolve(ask, ctx)
        if subj is None:
            return kept or ctx.prog, said
        hit = ctx.prog.by_key(subj["key"])
        ask = replace(ask, resolved=subj)
    if hit is not None and hit.adds:
        return _step(hit, -1, ask, ctx)
    if hit is not None:
        return ctx.prog, Said(f"I'm already keeping {hit.subject['label']} out of what I add.",
                              True)
    return _avoid(ask.resolved, ask, ctx, less=True)


def _remove(ask: R.Ask, ctx: Ctx) -> tuple[MP.Program, Said]:
    # A running preference the words name comes first: "no more Christmas"
    # ends the Christmas mix, never a lined-up song with Christmas in its
    # title, such as an invented "Christmas on Lantern Hill" (review, 11-17).
    hit = _active_match(ask.subject, ctx.prog)
    if hit is None:
        req = _request_named(ask.subject, ctx.prog, strict=True) or (
            None if MD._theme_named(ask.subject or "") else
            _request_named(ask.subject, ctx.prog))
        if req is not None:
            return _cancel_request(None, ctx, target=req)
    if hit is None:
        try:
            subj, said, kept = _resolve(ask, ctx)
        except _NoLibrary:
            raise
        if subj is None:
            if said and said.reason == "not_in_library":
                return ctx.prog, Said(f"I'm not adding any {MS.clean_phrase(ask.subject or '')} "
                                      f"right now.", False, "not_active")
            return kept or ctx.prog, said
        hit = ctx.prog.by_key(subj["key"])
        ask = replace(ask, resolved=subj)
    if hit is not None and hit.adds:
        name = hit.subject["label"]
        return _drop(hit, ctx, _v(ctx.text, f"Okay, no more {MS.mass(hit.subject)} from me. Your music carries "
                                  f"on as it was.", f"Done. No more {MS.mass(hit.subject)} from me; your music carries on "
                                  f"as it was."))
    if hit is not None:
        return ctx.prog, Said(f"I'm already keeping {hit.subject['label']} out of what I add.",
                              True)
    if not ask.avoid:
        return ctx.prog, Said(f"I'm not mixing in any {MS.mass(ask.resolved)} right now.",
                              False, "not_active")
    return _avoid(ask.resolved, ask, ctx, less=False)


def _avoid(subj: dict[str, Any], ask: R.Ask, ctx: Ctx, *, less: bool
           ) -> tuple[MP.Program, Said]:
    name = subj["label"]
    amount = MS.mass(subj)
    prog = ctx.prog
    if len(prog.avoids) >= MP.MAX_AVOIDS:
        return prog, Said(f"I'm already keeping {MP.MAX_AVOIDS} things out. Say “back to "
                          f"normal” to start fresh.", False, "too_many_avoids")
    prog, pid = prog.next_id("p")
    a = MP.Pref(id=pid, subject=subj, mode=MP.AVOID, created_at=MP._iso(ctx.now),
                expires_at=MP._iso(ctx.now + _ttl(ask, ctx)), origin_text=ask.text[:200])
    if prog.session_id is None:
        prog = replace(prog, session_id=ctx.session_id)
    prog = prog.put_pref(a).with_focus(pid, ctx.now).with_clarify(None)
    dropped, queued = [], []
    if subj.get("kind") == MS.ARTIST:
        # an explicit "no more Pearl Jam" covers the Pearl Jam songs the
        # listener asked for that are not in the queue yet
        is_member = MS.member_fn(subj, ctx.catalog())
        for r in _theirs(prog):
            if is_member({"uri": r.uri, "artist": r.artist}):
                if r.state == MP.WAITING:
                    prog = prog.drop_request(r.id)
                    dropped.append(r)
                else:
                    queued.append(r)
    if less:
        line = (f"Any {amount} you're hearing is coming from your own music, not from me. I "
                f"can't take songs out of your queue, but I'll keep {name} out of anything I add.")
    else:
        line = (f"I'm not adding any {amount} myself, and I'll keep it out of anything I do add. "
                f"I can't take songs out of your queue, though, so one of yours may still come "
                f"up.")
    if dropped:
        line += f" I've also dropped {MP._join([_q(r.title) for r in dropped])}."
    if queued:
        line += (f" {MP._join([_q(r.title) for r in queued])} is already in the queue, so it'll "
                 f"still play.")
    if subj.get("kind") == MS.ARTIST:
        # the calendar's one-shot by this artist is not the keep-out's to drop
        member = MS.member_fn(subj, ctx.catalog())
        sched = [r for r in _scheduled(prog) if member({"uri": r.uri, "artist": r.artist})]
        if sched:
            line += " " + _scheduled_note(sched)
    cat = ctx.catalog()
    for p in prog.adds:
        if p.subject.get("kind") == MS.ARTIST:
            if MS.overlaps(subj, p.subject, cat) >= 0.5:
                line += (f" {MS.cap(p.subject['label'])} is mostly {name} too, but since you asked for "
                         f"{p.subject['label']} by name, I'll keep playing them.")
        elif subj.get("kind") == MS.ARTIST and MS.overlaps(p.subject, subj, cat) > 0:
            line += f" That goes for the {p.subject['label']} I'm working in, too."
        else:
            left = MS.pool(p.subject, cat)
            kept = [e for e in left if not MS.member_fn(subj, cat)(e)]
            if left and len(kept) < MP.MIN_POOL <= len(left):
                line += (f" That leaves me hardly any {p.subject['label']} to work in, so "
                         f"you'll hear less of that too.")
    return prog, Said(line, True)


def _adjust(ask: R.Ask, ctx: Ctx) -> tuple[MP.Program, Said]:
    prog = ctx.prog
    focus = (prog.focus or {}).get("ref")
    if ask.remove:
        req = prog.request(focus)
        if req is not None:
            return _cancel_request(None, ctx, target=req)
        target = prog.pref(focus)
        if target is None:
            cands = list(prog.prefs)
            if not cands and len(_theirs(prog)) == 1:
                return _cancel_request(None, ctx, target=_theirs(prog)[0])
            target = cands[0] if len(cands) == 1 else None
            if not cands:
                return prog, Said(_REFUSALS["nothing_to_cancel"], False, "nothing_to_cancel")
            if target is None:
                return _which(ctx, R.Ask(R.REMOVE, text=ask.text), cands)
        if target.adds:
            name = target.subject["label"]
            return _drop(target, ctx, f"Okay, no more {MS.mass(target.subject)} from me. Your music carries on as "
                                      f"it was.")
        return _drop(target, ctx, f"Okay, I'll stop keeping {target.subject['label']} out.")
    target = prog.pref(focus)
    if target is None or not target.adds:
        adds = prog.adds
        if not adds:
            return prog, Said(_REFUSALS["nothing_to_change"], False, "nothing_to_change")
        if len(adds) > 1:
            if ask.every:
                op = R.Ask(R.SET, every=ask.every, ttl_s=ask.ttl_s, text=ask.text)
            elif ask.direction > 0:
                op = R.Ask(R.MORE, level=ask.level, text=ask.text)
            else:
                op = R.Ask(R.LESS, level=ask.level, text=ask.text)
            return _which(ctx, op, adds)
        target = adds[0]
    if ask.every:
        return _set(R.Ask(R.SET, every=ask.every, ttl_s=ask.ttl_s, text=ask.text,
                          resolved=target.subject), ctx)
    return _step(target, +1 if ask.direction > 0 else -1, ask, ctx)


def _which(ctx: Ctx, op: R.Ask, prefs: list[MP.Pref]) -> tuple[MP.Program, Said]:
    opts = [{"label": p.subject["label"],
             "aliases": [str(p.subject.get("artist") or ""), MS.short(p.subject)],
             "ask": replace(op, resolved=p.subject).to_dict()} for p in prefs]
    names = MP._join([o["label"] for o in opts]).replace(" and ", " or ")
    return _clarify_options(ctx, f"Which one: {names}?", opts)


def _extend(ask: R.Ask, ctx: Ctx) -> tuple[MP.Program, Said]:
    prog = ctx.prog
    targets = [prog.pref((prog.focus or {}).get("ref"))]
    if targets[0] is None:
        targets = list(prog.prefs)
    if not targets:
        return prog, Said(_REFUSALS["nothing_to_change"], False, "nothing_to_change")
    until = MP._iso(ctx.now + _ttl(ask, ctx))
    for p in targets:
        prog = prog.put_pref(replace(p, expires_at=until))
    names = MP._join([MP.describe(p) for p in targets])
    return prog, Said(f"Okay, I'll keep {names} going until {MP.clock(until)}.", True)


def _cancel_all(ask: R.Ask, ctx: Ctx) -> tuple[MP.Program, Said]:
    prog = ctx.prog
    reqs = _theirs(prog)
    if not prog.prefs and not (ask.everything and reqs):
        if reqs:
            return prog, Said("There's no mix running. " + _requests_note(reqs), True)
        return prog, Said(_REFUSALS["nothing_to_cancel"], False, "nothing_to_cancel")
    lined = any(p.inserted for p in prog.adds)
    prog = replace(prog, prefs=(), focus=None, clarify=None)
    line = _v(ctx.text, "Back to your regular music.", "Okay, back to normal.",
              "You got it, back to your own music.")
    if lined:
        line += " One song I already lined up may still play."
    if ask.everything:
        still = [r for r in reqs if r.state != MP.WAITING]
        # a scheduled one-shot is the Programming Calendar's, not the
        # listener's: it stays exactly as it is (PC-ACC-59, N6 section 2)
        prog = replace(prog, requests=tuple(r for r in prog.requests
                                            if r in still or r not in reqs))
        dropped = [r for r in reqs if r.state == MP.WAITING]
        if dropped:
            line += f" I've dropped {MP._join([_q(r.title) for r in dropped])} too."
        if still:
            line += (f" {MP._join([_q(r.title) for r in still])} is already in the queue, so "
                     f"it'll still play.")
    elif reqs:
        line += " " + _requests_note(reqs)
    return prog, Said(line, True)


def _theirs(prog: MP.Program) -> list[MP.Request]:
    """The listener's OWN requests. A Programming Calendar one-shot projected
    for its window (origin_kind scheduled_request) is the calendar's: the
    conversation never cancels, counts or offers it back as "your request"
    (N6 section 2, PC-ACC-62) -- it is cancelled through the calendar's own
    intent ("cancel the scheduled song", "cancel the 3 o'clock song"), so the
    calendar's ledger and the program always agree."""
    return [r for r in prog.requests
            if getattr(r, "origin_kind", MP.LISTENER_REQUEST) == MP.LISTENER_REQUEST]


def _scheduled(prog: MP.Program) -> list[MP.Request]:
    return [r for r in prog.requests
            if getattr(r, "origin_kind", None) == MP.SCHEDULED_REQUEST]


def _scheduled_note(reqs: list[MP.Request]) -> str:
    names = MP._join([_q(r.title) for r in reqs])
    one = len(reqs) == 1
    return (f"{names} {'is' if one else 'are'} on the schedule, so {'it' if one else 'they'}'ll "
            f"still play; say “cancel the scheduled song” if you don't want "
            f"{'it' if one else 'them'}.")


def _requests_note(reqs: list[MP.Request]) -> str:
    names = MP._join([_q(r.title) for r in reqs])
    verb = "are" if len(reqs) > 1 else "is"
    return (f"{names} {verb} still lined up; say “cancel my request” if you don't "
            f"want {'them' if len(reqs) > 1 else 'it'}.")


def _an(word: str) -> str:
    """'a' or 'an' before a word as it is said ('an 80s song', 'a jazz song')."""
    w = str(word or "").lower()
    return "an" if re.match(r"[aeio]|u(?!ni|se|su)|8|1[18](?!\d\d)", w) else "a"


def _category(words: str, cat: MS.Catalog) -> bool:
    """Do these words name a CATEGORY (a genre, an era, a theme) rather
    than an artist or nothing the library knows?"""
    res = MS.resolve(words, cat)
    if res.status == MS.OK:
        return res.subject.get("kind") in (MS.GENRE, MS.ERA, MS.THEME)
    if res.status == MS.FOLDED:
        return True
    if res.status == MS.AMBIGUOUS:
        artists = set(cat.artists())
        return bool(res.candidates) and not any(c in artists for c in res.candidates)
    return False


def _swap(ask: R.Ask, ctx: Ctx) -> tuple[MP.Program, Said]:
    """"Actually, make that Queen": the preference just asked for (or the
    only one running), about other music, at the same amount."""
    prog = ctx.prog
    focus = prog.pref((prog.focus or {}).get("ref"))
    target = focus if focus is not None and focus.adds else None
    if target is None:
        adds = prog.adds
        if not adds:
            return prog, Said("", False, "not_a_mix_request", handled=False)
        if len(adds) > 1:
            names = MP._join([p.subject["label"] for p in adds]).replace(" and ", " or ")
            return prog, Said(f"I'm not sure which to swap out: {names}. Say “cancel the "
                              f"{adds[0].subject['label']} part” first, then ask again. Nothing "
                              f"changed.", False, "swap_which")
        target = adds[0]
    subj, said, kept = _resolve(ask, ctx)
    if subj is None:
        return kept or prog, said
    old = target.subject["label"]
    if subj["key"] == target.key:
        return prog, Said(f"It's already {old}.", True)
    base = replace(ctx, prog=prog.drop_pref(target.id))
    new_prog, said = _set(R.Ask(R.SET, every=target.every, level=target.level,
                                ttl_s=ask.ttl_s, text=ask.text, resolved=subj), base)
    if not said.ok or said.reason:
        if said.reason == "clarify":
            said = Said(f"I'd need to ask about {subj['label']} first, so {old} carries on as it "
                        f"was. Ask for {subj['label']} on its own.", False, "swap_needs_question")
        return prog, said
    return new_prog, replace(said, reply=f"Okay, {subj['label']} instead of {old}. " + said.reply)


# --- requests -------------------------------------------------------------------------------

def _request_named(words: str | None, prog: MP.Program, *, strict: bool = False
                   ) -> MP.Request | None:
    """The one request these words name: its title, or "title by artist";
    unless `strict`, also a title the words are part of ("never mind the
    Jeremy one")."""
    w = SR.norm(words or "")
    if not w or not _theirs(prog):
        return None
    hits = [r for r in _theirs(prog)
            if w == SR.norm(r.title) or w == SR.norm(f"{r.title} by {r.artist}")
            or (not strict and len(w) >= 4 and re.search(rf"\b{re.escape(w)}\b",
                                                        SR.norm(r.title)))]
    return hits[0] if len(hits) == 1 else None


def _cancel_request(words: str | None, ctx: Ctx, target: MP.Request | None = None
                    ) -> tuple[MP.Program, Said]:
    prog = ctx.prog
    mine = _theirs(prog)
    r = target or _request_named(words, prog)
    if r is None and not words:
        focus = prog.request((prog.focus or {}).get("ref"))
        if focus is not None and focus not in mine:
            focus = None
        r = focus or (mine[0] if len(mine) == 1 else None)
        if r is None and len(mine) > 1:
            opts = [{"label": x.title, "aliases": [x.artist],
                     "ask": R.Ask(R.CANCEL_REQUEST, subject=x.title).to_dict()}
                    for x in mine]
            return _clarify_options(ctx, "Which one: " + " or ".join(_q(x.title) for x in
                                                                     mine) + "?", opts)
    if r is None:
        sched = _scheduled(prog)
        if not mine:
            line = "You don't have any requests lined up."
            if sched:
                line += " " + _scheduled_note(sched)
            return prog, Said(line, False, "no_request")
        return prog, Said("I don't have that one lined up.", False, "no_request")
    if r.state != MP.WAITING:
        if r.queue_item_id:
            return prog, Said("", True, "remove", remove=r.id)
        return prog, Said(f"{_q(r.title)} is already in the queue, so it'll still play.",
                          False, "already_queued")
    prog = prog.drop_request(r.id).with_focus(None, ctx.now)
    return prog, Said(_v(ctx.text, f"Okay, I've dropped {_q(r.title)}.",
                         f"No problem, {_q(r.title)} is off the list."), True)


def _one_shot(ask: R.Ask, ctx: Ctx) -> tuple[MP.Program, Said]:
    import request_resolver as RR
    cat = ctx.catalog()
    track: dict[str, Any] | None = None
    subj: dict[str, Any] | None = None
    kind = MP.REQ_SONG
    if ask.resolved and ask.resolved.get("uri"):
        track = ask.resolved
    elif ask.kind == R.TITLE_OR_ANY:
        return _title_or_any(ask, ctx)
    elif ask.kind == R.SONG and ask.provider:
        # "Play Night Drive on Pandora": that service's catalogue only
        found = _on_demand(ask, ctx, ask.title or "")
        if found is None:
            return ctx.prog, Said(_not_connected(ask.provider), False, "service_not_connected")
        track, said, kept = found
        if track is None:
            return kept or ctx.prog, said
    elif ask.kind == R.SONG:
        res = None
        if ask.version:
            # "Zombie (Live)" in the library: the recording asked for, by
            # its own title or version (Lab 12-07 D2b)
            res = RR.resolve_local(ask.artist, f"{ask.title} {ask.version}", tracks=cat.tracks)
            if res["status"] not in (RR.LOCAL_HIT, RR.AMBIGUOUS):
                res = None
        if res is None:
            res = RR.resolve_local(ask.artist, ask.title, tracks=cat.tracks)
        track, said, kept = _song_choice(res, ask, ctx)
        if track is None:
            return kept or ctx.prog, said
    elif ask.kind == R.EITHER and not ask.resolved:
        res = RR.resolve_local(None, ask.subject, tracks=cat.tracks)
        if res["status"] in (RR.LOCAL_HIT, RR.AMBIGUOUS):
            if not ask.explicit_next and RR.named_artist(ask.subject, cat.tracks):
                # a band with a song of its own name ("Play Salt Road", by Salt Road):
                # the artist, the panel's own station flow
                return ctx.prog, Said("", False, "not_a_mix_request", handled=False)
            # "Play Paper Moons": one song next, through this door, so a break
            # or the news never turns it away
            track, said, kept = _song_choice(res, ask, ctx)
            if track is None:
                return kept or ctx.prog, said
        elif _unknown_here(ask.subject or "", cat):
            # "Play Night Drive": nothing in the library is called that -- no
            # song, artist, genre or era -- so the music services are asked
            # for the song before the words are handed back
            found = _on_demand(replace(ask, kind=R.SONG, title=ask.subject), ctx,
                               ask.subject or "", quiet_none=not ask.explicit_next)
            if found is not None:
                track, said, kept = found
                if track is None:
                    return kept or ctx.prog, said
    if track is None:
        if _bare(ask) and not _category(ask.subject or "", cat):
            # "Play the Beatles", or a name the library does not know: the
            # panel's own song and station flow, as before V2 (Owner, 11-18)
            return ctx.prog, Said("", False, "not_a_mix_request", handled=False)
        subj, said, kept = _resolve(ask, ctx)
        if subj is None:
            return kept or ctx.prog, said
        if ask.kind == R.EITHER and not ask.explicit_next:
            name = MS.mass(subj)
            one = MS.short(subj) if subj.get("kind") == MS.ERA else name
            opts = [{"label": "one song next", "aliases": ["next", "one", "a song", "song",
                                                           "one song", "just one"],
                     "ask": R.Ask(R.ONE_SHOT, kind=R.SUBJECT, explicit_next=True,
                                  resolved=subj, text=ask.text).to_dict()},
                    {"label": "more in the rotation", "aliases": ["more", "rotation", "mix",
                                                                  "mix it in", "both"],
                     "ask": R.Ask(R.SET, level=MP.NORMAL, resolved=subj,
                                  text=ask.text).to_dict()}]
            return _clarify_options(ctx, f"Want {_an(one)} {one} song next, or should I work "
                                         f"more {name} into the rotation?", opts)
        kind = MP.REQ_ARTIST if subj.get("kind") == MS.ARTIST else MP.REQ_CATEGORY
        entries = MS.pool(subj, cat)
        if kind == MP.REQ_CATEGORY:
            entries = _pool(subj, ctx)
        recent = [t.get("uri") for t in ctx.history()[-60:]] + [
            r.uri for r in ctx.prog.requests]
        import mix_executor as MX
        track = MP.pick_any(entries, recent_uris=recent, salt=f"{ctx.text}|{ctx.now}",
                            last_heard=ctx.heard(), exclude=MX._disliked(entries))
        if track is None:
            name = MS.mass(subj)
            return ctx.prog, Said((f"I've played all the {name} I have lately, so I'll give it "
                                   f"a rest." if entries else
                                   f"I don't have any {name} I can play right now."),
                                  False, "pool_exhausted" if entries else "pool_empty")
    return _new_request(ctx, track, kind=kind, subject=subj, text=ask.text)


def _title_or_any(ask: R.Ask, ctx: Ctx) -> tuple[MP.Program, Said]:
    """A bare "play something" (Owner, 11-18 final, decision 2): capitals
    prove nothing, so the library decides. One artist has a song called
    that: ask whether that song is meant (yes lines it up next). Several:
    ask which. None: not this door's -- the panel's own "Which song?"."""
    import request_resolver as RR
    cat = ctx.catalog()
    word = ask.title or ask.subject or ""
    res = RR.resolve_local(None, word, tracks=cat.tracks)
    if res["status"] == RR.AMBIGUOUS and res.get("ambiguity") == "artist":
        track, said, kept = _song_choice(res, replace(ask, kind=R.SONG, title=word), ctx)
        if track is None and said is not None:
            return kept or ctx.prog, said
    track = None
    if res["status"] in (RR.LOCAL_HIT, RR.AMBIGUOUS):
        track, _said, _kept = _song_choice(res, replace(ask, kind=R.SONG, title=word), ctx)
    if not track:
        return ctx.prog, Said("", False, "not_a_mix_request", handled=False)
    by = f" by {track['artist']}" if track.get("artist") else ""
    q = (f"Do you mean the song {_q(track.get('title') or word)}{by}? Say yes for that song "
         f"next, or tell me the song you want.")
    return _clarify_yes(ctx, q, R.Ask(R.ONE_SHOT, kind=R.SONG, resolved=track,
                                      explicit_next=True, text=ask.text))


def _song_choice(res: dict[str, Any], ask: R.Ask, ctx: Ctx):
    """(track, None, None) or (None, the DJ's answer, program to keep)."""
    import request_resolver as RR
    import mix_subjects as _MS
    if res["status"] == RR.LOCAL_HIT and res.get("track", {}).get("uri"):
        return res["track"], None, None
    if res["status"] == RR.AMBIGUOUS:
        cands = [c for c in res.get("candidates") or [] if c.get("uri")]
        if res.get("ambiguity") == "artist" and len(cands) >= 2:
            opts = [{"label": c["artist"], "aliases": [c.get("album") or ""],
                     "ask": R.Ask(R.ONE_SHOT, kind=R.SONG, resolved=c,
                                  text=ask.text).to_dict()} for c in cands[:3]]
            names = " or ".join(f"by {c['artist']}" for c in cands[:3])
            prog, said = _clarify_options(ctx, f"I've got {_q(cands[0]['title'])} {names}. "
                                               f"Which one?", opts)
            return None, said, prog
        if cands:
            # the same song on two albums, or a live and a studio take: the
            # ordinary recording, as a station would pick it
            # -- unless the listener asked for a version by name
            want = (ask.version or "").lower()

            def _is_wanted(c: dict[str, Any]) -> bool:
                return bool(want) and want in " ".join(
                    str(c.get(k) or "") for k in ("title", "version", "album")).lower()
            cands.sort(key=lambda c: (not _is_wanted(c),
                                      SR.is_alternate_version(c.get("version")),
                                      str(c.get("uri"))))
            return cands[0], None, None
    title = ask.title or ask.subject or "that"
    if ask.title:
        found = _on_demand(ask, ctx, ask.title)
        if found is not None:
            return found
    if ask.artist:
        res2 = _MS.resolve(ask.artist, ctx.catalog())
        if res2.status == _MS.OK and res2.subject.get("kind") == _MS.ARTIST:
            name = res2.subject["label"]
            q = (f"I don't see {_q(title)} by {name} in your library. Want a different "
                 f"{MS.mass(res2.subject)} song next?")
            prog, said = _clarify_yes(ctx, q, R.Ask(R.ONE_SHOT, kind=R.SUBJECT,
                                                    explicit_next=True,
                                                    resolved=res2.subject, text=ask.text))
            return None, said, prog
        return None, Said(f"I don't see {_q(title)} by {ask.artist} in your library.", False,
                          "song_not_found"), None
    return None, Said(f"I don't see {_q(title)} in your library.", False, "song_not_found"), None


def _new_request(ctx: Ctx, track: dict[str, Any], *, kind: str,
                 subject: dict[str, Any] | None, text: str) -> tuple[MP.Program, Said]:
    prog = ctx.prog
    t = {"title": track.get("title") or "that song", "artist": track.get("artist") or ""}
    if _dynamic(ctx):
        return prog, Said(_dynamic_line(ctx.queue.get("current_item"), "line a song up"),
                          False, "dynamic_queue")
    if any(r.uri == track["uri"] for r in prog.requests):
        return prog, Said(f"{_q(t['title'])} is already lined up.", True, "duplicate")
    if kind == MP.REQ_SONG:
        cur = (ctx.queue.get("current_item") or {}) if isinstance(ctx.queue, dict) else {}
        if same_song(cur, track):
            return prog, Said(f"{_q(t['title'])} is playing right now.", True, "playing_now")
        try:
            # the very next song is the executor's own case (request_already_next:
            # the request is bound to it and the DJ still says it was asked for)
            ahead = next((n for n, i in enumerate(ctx.upcoming() or [], start=1)
                          if n > 1 and same_song(i, track)), None)
        except Exception:  # noqa: BLE001 - unread: the request goes ahead
            ahead = None
        if ahead:
            return prog, Said(f"{_q(t['title'])} is already coming up, {ahead} songs from "
                              f"now.", True, "coming_up")
    if len(_theirs(prog)) >= MP.MAX_REQUESTS:
        return prog, Said(f"I've already got {MP.MAX_REQUESTS} requests lined up. Let those "
                          f"play first.", False, "too_many_requests")
    prior = tuple(str(h.get("queue_item_id")) for h in ctx.history()
                  if h.get("uri") == track["uri"] and h.get("queue_item_id"))
    cur = (ctx.queue.get("current_item") or {}) if isinstance(ctx.queue, dict) else {}
    if (cur.get("media_item") or {}).get("uri") == track["uri"] and cur.get("queue_item_id"):
        prior += (str(cur["queue_item_id"]),)
    prog, rid = prog.next_id("r")
    r = MP.Request(id=rid, kind=kind, uri=track["uri"], title=t["title"], artist=t["artist"],
                   created_at=MP._iso(ctx.now),
                   expires_at=MP._iso(ctx.now + MP.REQUEST_TTL),
                   session_id=ctx.session_id, subject=subject, prior_qids=prior,
                   origin_text=text[:200], ack=request_hosting.ack_due())
    if prog.session_id is None:
        prog = replace(prog, session_id=ctx.session_id)
    prog = prog.put_request(r).with_focus(rid, ctx.now).with_clarify(None)
    return prog, Said("", True, None, attempt=rid)


def same_song(item: Any, track: dict[str, Any]) -> bool:
    """Is this queue item (MA's, or ma_queue's brief of one) the requested
    recording? The same uri, or the same title by the same artist (the
    library's copy and a service's are one song to a listener). A brief
    names it "Artist - Title" only."""
    if not isinstance(item, dict) or not track:
        return False
    import mix_executor as MX
    import provider_music as PM
    t = MX.as_track(item) or {}
    if t.get("uri") and t["uri"] == track.get("uri"):
        return True
    want_t, want_a = PM._norm(track.get("title")), PM._norm(track.get("artist"))
    if not (want_t and want_a):
        return False
    if t.get("artist") and t.get("title") and t["title"] != item.get("name"):
        return PM._norm(t["title"]) == want_t and PM._norm(t["artist"]) == want_a
    name = str(item.get("name") or t.get("title") or "")
    if " - " not in name:
        return False
    a, _sep, title = name.partition(" - ")
    return PM._norm(title) == want_t and PM._norm(a) == want_a


def _evidence(ctx: Ctx) -> Callable[[dict[str, Any]], int]:
    """The household's own word on a service recording, for ordering "which
    one?" (provider_music._by_artist): played here before (+2), rated up
    (+2), rated down (-3). Read once, lazily; unreadable is no evidence."""
    cache: list[tuple[dict[str, str], set[tuple[str, str]], dict[str, dict[str, int]]]] = []

    def load():
        if not cache:
            import provider_music as PM
            try:
                heard = ctx.heard() or {}
            except Exception:  # noqa: BLE001
                heard = {}
            played: set[tuple[str, str]] = set()
            try:
                for h in ctx.history() or []:
                    if isinstance(h, dict):
                        played.add((PM._norm(h.get("artist")), PM._norm(h.get("title"))))
            except Exception:  # noqa: BLE001
                pass
            try:
                import track_ratings
                idx = track_ratings.index()
            except Exception:  # noqa: BLE001
                idx = {"by_uri": {}, "by_key": {}}
            cache.append((heard, played, idx))
        return cache[0]

    def favor(t: dict[str, Any]) -> int:
        import provider_music as PM
        heard, played, idx = load()
        arts = [a.get("name") for a in t.get("artists") or [] if isinstance(a, dict)]
        artist, title = (arts[0] if arts else ""), t.get("name")
        score = 2 if (t.get("uri") in heard or (PM._norm(artist), PM._norm(title)) in played) else 0
        try:
            import track_ratings
            r = track_ratings.rating_for({"uri": t.get("uri"), "artist": artist, "title": title},
                                         idx)
        except Exception:  # noqa: BLE001
            r = 0
        return score + (2 if r > 0 else -3 if r < 0 else 0)
    return favor


def _service_of(uri: str) -> str | None:
    """"Pandora" for a song a connected service plays on demand, else None."""
    try:
        import provider_music as PM
        dom = PM.domain_of(uri)
        return PM.display(dom) if dom else None
    except Exception:  # noqa: BLE001
        return None


def _not_connected(domain: str) -> str:
    try:
        import provider_music as PM
        name = PM.display(domain)
    except Exception:  # noqa: BLE001
        name = str(domain or "That service").title()
    return f"{name} isn't connected in Music Assistant, so I can't play from it."


def _unknown_here(words: str, cat: MS.Catalog) -> bool:
    """Do these words name nothing in the library -- no artist (exact, by
    its letters, or part of one name), no genre, era or theme, nothing it
    would ask about? Only then is a music service asked for a song by that
    name: "Play the Beatles" stays the artist, "play 90s rock" the category."""
    if not words.strip():
        return False
    try:
        return MS.resolve(words, cat).status == MS.UNKNOWN
    except Exception:  # noqa: BLE001 - unreadable: today's answer stands
        return False


def _known_artists(ctx: Ctx) -> frozenset[str]:
    try:
        return frozenset(ctx.catalog().artists())
    except Exception:  # noqa: BLE001
        return frozenset()


def _on_demand(ask: R.Ask, ctx: Ctx, title: str, *, quiet_none: bool = False):
    """A song the library lacks, from a connected service whose plan allows
    on-demand play (PR1/PR2, MA 2.11 or later). (track, None, None) |
    (None, Said, program) | None when no service is connected (today's
    answer stands), or -- with `quiet_none` -- when the service has no such
    song either (the words are handed back). `ask.provider`: only that
    service, and the answers name no library."""
    try:
        import provider_music as PM
        if not [i for i in PM.instances() if not ask.provider or i["domain"] == ask.provider]:
            return None
        said_text = (ask.text or "").lower()
        prefer = ask.version or next((w for w in PM.ASKABLE
                                      if re.search(rf"\b{re.escape(w)}\b", said_text)
                                      and not re.search(rf"\b{re.escape(w)}\b", title.lower())),
                                     None)
        r = PM.find_track(ask.artist, title, prefer=prefer, domain=ask.provider,
                          known=_known_artists(ctx) if not ask.artist else frozenset(),
                          favor=_evidence(ctx) if not ask.artist else None)
    except Exception:  # noqa: BLE001 - a service problem never breaks a request
        logger.warning("on-demand lookup failed", exc_info=True)
        return None
    st = r.get("status")
    by = f" by {ask.artist}" if ask.artist else ""
    bare_title = title
    if ask.version:
        title = f"the {ask.version} version of {_q(title)}"
    else:
        title = _q(title)
    if st == "found":
        return r["track"], None, None
    if st == "choose" and r.get("by") == "artist":
        # "Night Drive": Marlow Bay's or Copper Tide's? Each option is that
        # artist's recording; any other artist named in the answer is
        # looked for afresh (_answer: "song" below)
        opts = [{"label": t.get("artist") or t["title"],
                 "aliases": [t.get("album") or ""],
                 "ask": R.Ask(R.ONE_SHOT, kind=R.SONG, resolved=t,
                              explicit_next=True, text=ask.text).to_dict()}
                for t in r["options"][:2]]
        names = [o["label"] for o in opts]
        song = _q(re.sub(r"\s*[\(\[].*?[\)\]]", "", r["options"][0]["title"]).strip()
                  or bare_title)
        # a voice hears a short question, answered by just the name (the
        # integration listens for these options on that conversation);
        # it ends on "?", which keeps that answer window open
        q = (f"{song} by {names[0]}, or by {names[1]}?" if ctx.voice else
             f"{r.get('service')} has {song} by {names[0]} and by {names[1]}. "
             f"Which one, or who sings the one you want?")
        prog, said = _clarify_options(
            ctx, q, opts,
            song={"title": bare_title, "provider": ask.provider, "version": ask.version})
        return None, said, prog
    if st == "choose":
        a, b = r["options"][:2]

        def _alt(t: dict[str, Any]) -> bool:
            return bool(SR.is_alternate_version(t.get("version"))
                        or "live" in (t.get("album") or "").lower())
        opts = []
        for t in (a, b):
            aliases = [t.get("album") or "", "live" if _alt(t) else "studio"] + \
                ([t["label"]] if t.get("label") else [])
            opts.append({"label": t.get("album") or t["title"], "aliases": aliases,
                         "ask": R.Ask(R.ONE_SHOT, kind=R.SONG, resolved=t,
                                      explicit_next=True, text=ask.text).to_dict()})
        def _where(t: dict[str, Any]) -> str:
            lab = t.get("label") or ""
            return f"“{t.get('album')}”" + (f" ({lab})" if lab else "")
        song = _q(re.sub(r"\s*[\(\[].*?[\)\]]", "", a["title"]).strip() or a["title"])
        prog, said = _clarify_options(
            ctx, f"{r.get('service')} has {song}{by} on {_where(a)} "
                 f"and on {_where(b)}. Which one?", opts)
        return None, said, prog
    if st == "unavailable":
        why = ("this Music Assistant version can't line it up"
               if r.get("why") == "ma_version" else
               f"your {r.get('service')} account doesn't let me play songs on request")
        if ask.provider:
            return None, Said(f"I can't line up {title}{by}: {why}.", False,
                              "exact_provider_play_unavailable"), None
        return None, Said(f"I don't see {title}{by} in your library, and {why}.", False,
                          "exact_provider_play_unavailable"), None
    if st == "none":
        if ask.provider:
            return None, Said(f"I don't see {title}{by} on {r.get('service')}.", False,
                              "song_not_found"), None
        if quiet_none:
            return None
        return None, Said(f"I don't see {title}{by} in your library or on "
                          f"{r.get('service')}.", False, "song_not_found"), None
    return None


def say_request(r: MP.Request, outcome: dict[str, Any], prog: MP.Program, text: str = ""
                ) -> Said:
    """What the DJ says after the immediate attempt at a new request."""
    song = _song(r)
    picked = r.kind != MP.REQ_SONG
    action, reason = outcome.get("action"), outcome.get("reason")
    svc = _service_of(r.uri)
    if action == "inserted" and svc and not picked:
        return Said(f"Up next from {svc}: {song}.", True)
    if reason == "insert_failed" and svc:
        try:
            import provider_music as PM
            PM.refused_on_demand(r.uri)       # PR6: ask the account again next time
        except Exception:  # noqa: BLE001
            pass
        return Said(f"{svc} didn't play {song} for me; it may not be available on this "
                    f"account right now.", False, "provider_refused")
    if action == "inserted":
        if picked:
            return Said(_v(text, f"How about {song}? It's up next.",
                           f"I picked {song}. It's up next."), True)
        return Said(_v(text, f"{song} is up next.",
                       f"Coming right up: {song}, right after this one."), True)
    if reason == "insert_unconfirmed":
        return Said(f"I've added {song}, but Music Assistant may play another song first.", True,
                    "insert_unconfirmed")
    if reason in ("player_paused", "nothing_playing", "dynamic_queue"):
        return Said({"player_paused": "You're paused right now. Press play and ask me again.",
                     "nothing_playing": "Nothing is playing for me to line that up on right now.",
                     "dynamic_queue": _dynamic_line(
                         {"uri": "pandora://"} if outcome.get("detail") == "pandora" else None,
                         "line a song up")}[reason],
                    False, reason)
    if reason == "request_already_next":
        return Said(f"{song} is already up next.", True, reason)
    if reason == "request_unavailable":
        return Said("I've played everything I have of that lately, so I'll leave it for now.",
                    False, reason)
    if reason == "request_gone":
        return Said(f"{song} is off the list.", True, reason)
    detail = outcome.get("detail") or ""
    if detail == "news":
        line = f"The news has the next spot, so {song} is lined up for shortly after that."
    elif detail == "break":
        line = f"I've got a break coming up first, so {song} goes in shortly after."
    elif detail == "buffer":
        line = (f"The next song's already loaded, so {song} goes in right after that one.")
    elif detail == "request":
        ahead = [x for x in prog.requests if x.id != r.id and (
            x.state != MP.WAITING or (x.created_at, x.id) < (r.created_at, r.id))]
        ahead.sort(key=lambda x: (x.state == MP.WAITING, x.created_at, x.id))
        if len(ahead) == 1:
            line = f"{_q(ahead[0].title)} is up next, so {song} goes in right after."
        elif ahead:
            line = (f"{MP._join([_q(x.title) for x in ahead])} are ahead of it, so {song} "
                    f"comes right after those.")
        else:
            line = f"Another request is up next, so {song} goes in right after."
    elif reason == "insert_failed":
        line = f"I couldn't get {song} in just now; I'll try again at the next song change."
    else:
        line = f"I've got {song} lined up for the next song change."
    if picked:
        line = f"I picked {song}. " + line.replace(f"so {song} ", "so it ").replace(
            f"get {song} in", "get it in").replace(f"got {song} lined", "got it lined")
    return Said(line, True, "pending")


# --- status -----------------------------------------------------------------------------------

def status_line(prog: MP.Program, now: datetime) -> str:
    adds, avoids, reqs = prog.adds, prog.avoids, list(prog.requests)
    if not adds and not avoids and not reqs:
        return ("Nothing extra right now, just your music. Try “play more Pearl Jam” "
                "or “a Christmas song every third song”.")
    parts = []
    if adds:
        until = min((p.expires_at for p in adds), key=datetime.fromisoformat)
        parts.append(f"Right now I'm working in {MP._join([MP.describe(p) for p in adds])}, "
                     f"until {MP.clock(until)}.")
    if avoids:
        parts.append(f"I'm keeping {MP._join([p.subject['label'] for p in avoids])} out of "
                     f"what I add.")
    for r in reqs:
        where = ("in the queue" if r.state != MP.WAITING else
                 {"news": "lined up for after the news", "break": "lined up for after the break",
                  }.get(r.why_waiting or "", "lined up for the next song change"))
        if getattr(r, "origin_kind", None) == MP.SCHEDULED_REQUEST:
            where = "on the schedule, " + where
        parts.append(f"{_song(r)} is {where}.")
    return " ".join(parts)


# --- MXR's refusals, kept word for word where they still apply -------------------------------------

_REFUSALS = {
    "cadence_out_of_range": "I can do anything from every other song to every tenth.",
    "nothing_to_cancel": "There's no mix running to stop.",
    "nothing_to_change": "There's no mix running to change.",
    "duration_out_of_range": "I can keep a mix going for up to twelve hours.",
    "transport_not_supported": "I can't control playback from here, so nothing changed.",
}


def _refusal(code: str, pool: int | None = None) -> str:
    if code == "pool_too_small":
        return (f"I only found {pool or 0} Christmas song{'' if pool == 1 else 's'} in your "
                f"library -- not enough to keep that up without repeats.")
    if code == "pool_too_small_for_only":
        return (f"I found {pool or 0} Christmas song{'' if pool == 1 else 's'} -- not enough "
                f"for an all-Christmas mix. Try every other song instead.")
    return _REFUSALS.get(code, "I couldn't set that up; nothing changed.")
