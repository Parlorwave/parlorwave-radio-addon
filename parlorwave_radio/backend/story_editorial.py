"""Editorial reading of prepared music stories: deterministic, no model.

Ported from the Lab's Music Story Editorial V1 rubric (parlorwave-lab
39c2657, `lab/story_editorial/rubric.py`, frozen sha256 7bf1652fd188a0e6),
which was tuned on half of a hand-labelled inventory of stories and
checked on the other half. This first part carries only what removes
false positives and generic framing:

  * `story_signal` -- the telling is an event with a turn, a creative
    decision, a name origin, a legal fight, how a band met, or a recording
    event. With a signal present, chart words, sales words and a name-dense
    sentence are incidental, not the payload ("The Harbor Lights refused
    to release singles", "Saltwater Hymns was named after a lighthouse
    keeper's logbook").
  * `sombre` -- the owner-approved sombre list (story_prep.SOMBRE), less its
    keyword false positives: a word inside a capitalised name or title
    (invented: "The Dead Sparrows", "Lantern Crashes", "Milo Crash"), "shot"
    meaning filmed, and "crashing a car" with no injury.
  * `framing_verdict` -- a prepared setup that is a stock opener ("Did you
    know...", "Let's talk about...") or that restates the telling, and a
    generic prepared reaction ("How cool is that?").

The editorial score that ranks and sizes the inventory is a later step.
Nothing here judges truth: the factual checks stay in story_prep.
"""

from __future__ import annotations

import re

# --- what makes a telling a story ------------------------------------------------
EVENT = re.compile(r"\b(left|quit|fired|walked out|sued|signed|recorded|re-record\w*|wrote|written|named|renamed|"
                   r"scrapped|leaked|refused|turned down|boycott\w*|disappeared|vanished|rejoined|replaced|met|hired|"
                   r"ghost ?wr\w*|taught|dropped out|donated|banned|cancel\w*|broke up|sampled|filmed|directed|"
                   r"hit by|stopped|gave away|went into hiding|joked|impressed|answered|placed an ad|saw an ad|"
                   r"got (?:their|the|its) name|let people|asked|decided|chose|moved|released|put (?:it|them) out|"
                   r"tried to stop|got a restraining order|claim\w*|tried out|didn'?t get through|brought (?:him|her|"
                   r"them) back|put (?:him|her|them) together|became big|took off|caught fire|spread|led to|found out|"
                   r"was once called|were once called|made a deal|stepped in)\b", re.I)
CREATIVE = re.compile(r"\b(decided|chose|instead|refused|turned down|scrapped|deliberate\w*|experiment\w*|"
                      r"set their own price|for free|free of charge|only (?:sell|release|available)|"
                      r"independent\w*|own (?:record )?label|own price|stopped touring|focused on recording|"
                      r"feedback|didn'?t like releasing|no (?:music )?videos|boycott\w*|deliberately|intentionally|"
                      r"tearing apart|destroy\w* their own)\b", re.I)
RECORDING = re.compile(r"\b(recorded|recording|re-record\w*|studio|demos?|eight-track|lyrics|wrote (?:the|a|their|"
                       r"his|her)|written|one (?:long )?take|feedback loops|sampled|concept album|space-opera|"
                       r"laptop|microphone|inspired (?:the|their) song|the song|songs? (?:about|from))\b", re.I)
NAME_ORIGIN = re.compile(r"\b(named after|got (?:their|the|its) name|name (?:came )?from|took (?:its|their) name|"
                         r"originally called|were (?:first )?called|(?:was|were) once called|called themselves|"
                         r"started out as|changed (?:it|the name|their name)|renamed|picked .{0,20}name)\b", re.I)
LEGAL = re.compile(r"\b(sued|lawsuit|restraining order|copyright|name rights|owned the name|settlement|"
                   r"tried to stop|censor\w*|banned)\b", re.I)
MEETING = re.compile(r"\b(met (?:because|at|through|in|while)|saw an ad|answered (?:an|a) (?:classified )?ad|"
                     r"placed (?:an|a) (?:classified )?ad|ad in the newspaper|lived next (?:door|to each other)|"
                     r"schoolmates|through a (?:mutual )?friend)\b", re.I)
TURN = re.compile(r"\b(it turns out|believe it or not|mysteriously|but|instead|despite|until|even though|although|"
                  r"turned out|accident\w*|by mistake|myth|never|without|almost|nearly|only to|unexpected\w*|"
                  r"surpris\w*|ironically|in the middle of|after (?:almost|most|the majority)|couldn'?t|didn'?t|"
                  r"wasn'?t|went into hiding|secretly)\b", re.I)


def story_signal(text: str) -> str | None:
    """The rule that makes this telling a story, or None."""
    t = re.sub(r"[*_]", "", str(text or "")).replace("’", "'")
    for name, rx in (("creative_decision", CREATIVE), ("name_origin", NAME_ORIGIN),
                     ("legal_or_rights", LEGAL), ("how_they_met", MEETING)):
        if rx.search(t):
            return name
    if EVENT.search(t):
        if TURN.search(t):
            return "event_with_turn"
        if RECORDING.search(t):
            return "recording_event"
    return None


# --- sombre material ---------------------------------------------------------------
_FILMED = re.compile(r"\s+(?:and edited|the video|a video|the film|on film)")
_A_CAR = re.compile(r"\s+a car\b")


def sombre(rx: re.Pattern[str], text: str) -> re.Match[str] | None:
    """The first match of `rx` (a sombre or sensitive word list) that is
    meant in its sombre sense, or None. A capitalised word inside a name or a
    title is a name ("The Dead Sparrows", "Lantern Crashes"), "shot the
    video" is filming, and "crashing a car" with no injury is a mishap."""
    text = str(text or "")
    for m in rx.finditer(text):
        w = m.group(0)
        before, after = text[:m.start()], text[m.end():]
        in_name = w[0].isupper() and (
            (m.start() > 0 and not re.search(r"[.!?]\s*$", before))
            or bool(re.match(r"\s+[A-Z]", after))
            or bool(re.search(r"[A-Z]\w+\s+$", before)))
        filmed = w.lower() == "shot" and _FILMED.match(after)
        car = w.lower().startswith("crash") and _A_CAR.match(after)
        if not (in_name or filmed or car):
            return m
    return None


# --- framing -------------------------------------------------------------------------
#: stock openers and reactions the preparation model reaches for (the Lab's
#: GENERIC_FRAMING: 64 of 93 prepared setups and 74 of 107 payoffs), plus
#: the vague teases and tag questions it missed
GENERIC_FRAMING = re.compile(
    r"\b(how (?:cool|random|sweet|cute|fun) is that|that'?s (?:a |quite |really |just )?(?:pretty|big|bold|unique|"
    r"really|quite|a big|a pretty|an? \w+ (?:move|change|shift|start|title|turnaround|gap|honou?r|tease|endorsement|"
    r"description|example|snapshot|way)|unexpected|clever|efficient|awkward|bonkers|cool)|sounds like|good to "
    r"(?:see|know)|what a|nice to know|interesting choice|pretty (?:impressive|intense|bold|clever|straightforward|"
    r"innovative)|good (?:for them|timing)|talk about|imagine|quite (?:the|a)|seriously|ouch|^oh\b|so much talent|"
    r"always interesting|let'?s (?:talk|hear|look|rewind|go back)|here'?s (?:a|how|some)|did you know|ever wonder|"
    r"want to know|things (?:got|weren|didn)|it wasn'?t all|the videos were|their (?:look|early sound)|"
    r"how did (?:they|this|he|she)|where did (?:they|the)|fun (?:fact|detail)|catchy|how sweet|a hard worker|"
    r"finally,|success can be|timing is everything|"
    r"interesting(?:ly)?|remarkable|lived a full life|of course|you know\?|"
    r"(?:didn|weren|wasn|isn)'?t (?:they|it|he|she)\?)", re.I)
#: a setup that names the kind of story coming is a natural tease and stays,
#: even in a stock shape ("Here's a weird legal quirk.")
NAMED_TEASE = re.compile(r"\b(?:legal|sibling|origin|name|naming|label|lawsuit|feud)\s+"
                         r"(?:quirk|drama|story|history|dispute|fight|twist)\b", re.I)

_STOP = set("a an the of in on at to for and or but with by from as is was were are be been has had have their "
            "his her its they he she it this that these those who which did you know own so".split())


def _content(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z']+", text.lower().replace("’", "'"))
            if w not in _STOP and len(w) > 2}


def framing_verdict(role: str, part: str, telling: str) -> str | None:
    """None when this prepared setup or payoff may air with its telling,
    else why not. A setup must not be a stock opener or restate the
    telling's first sentence; a payoff must not be a stock reaction."""
    t = str(part or "").replace("’", "'").strip()
    if not t:
        return None
    if role == "setup":
        cs = _content(t)
        first = re.split(r"(?<=[.!?])\s+", str(telling or "").strip())[0]
        if cs and len(cs & _content(first)) / len(cs) >= 0.6:
            return "repeats_telling"
        if NAMED_TEASE.search(t):
            return None
    m = GENERIC_FRAMING.search(t)
    return f"generic:{m.group(0).lower()}" if m else None
