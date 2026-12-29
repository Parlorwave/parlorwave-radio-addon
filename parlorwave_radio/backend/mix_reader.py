"""The listener's sentence, read as what it ASKS of the music programming.

Conversational Music Programming V2. One deterministic reader for every
surface (the panel's Request Line, the `parlorwave_radio.mix` service, and
Assist through it). It returns structured `Ask`s and nothing else: the
words that name music are kept as words (`subject`), and only
mix_subjects decides what they are in this library. Nothing here reads
Music Assistant, the clock or the store.

What it understands (each is one Ask):

    every N        "play Pearl Jam every other song", "a Christmas song
                   every third song", "make it every fourth song" (no
                   subject: a follow-up), "only Christmas music" (N = 1)
    share          qualitative: "play more Pearl Jam" (normal), "mix in
                   some Beatles" (light), "lots more 80s" (heavy)
    less           "a little less Pearl Jam", "less country", "less often"
    remove         "stop playing Pearl Jam", "no more country" (and keep it
                   out of what I add); "cancel the Beatles part", "drop the
                   jazz" (only what I add)
    one-shot       "play Jeremy by Pearl Jam next" (a song), "play a Pearl
                   Jam song next" (any song by an artist), "pick a Christmas
                   song for me", "play any 90s alternative song next" (any
                   song of a category), "play 90s rock" (a bare category:
                   the DJ asks); a bare "play Jeremy" is ordinary playback
                   (below)
    cancel all     "back to normal", "forget those changes", "stop mixing"
    requests       "cancel my request", "never mind Jeremy"
    status         "what are you mixing in right now?", "what's lined up?"
    extend         "keep it going for the rest of the day"
    yes / no       answers to the DJ's own question
    swap           "actually make that Queen": the preference just set, about
                   other music (same amount)

ORDINARY PLAYBACK IS NOT PROGRAMMING EITHER (Owner, 11-18): "Play the
Beatles" is the panel's own station flow, exactly as before V2. A bare
"play X" is read as ONE_SHOT/EITHER with explicit_next False, and the
library decides (mix_conversation): an artist is handed back, a category
(a genre, an era, Christmas) gets the DJ's question. A SONG -- "Play Even
Flow", "put on Jeremy by Pearl Jam" (ONE_SHOT/SONG, explicit_next False),
or a title only a connected music service has -- is one song next through
this door, so it is kept through a break or the news;
"<song> on <service>" (SERVICES) carries `provider`, the one service
searched.

"SOMETHING" AND "ANYTHING" (Owner, 11-18 final, decision 2; corrected on
the 11-18 delta2 review): capital letters prove nothing. Only EXPLICIT title
intent -- "the song ...", or the word in quotes -- makes them a title.
"play something by the Beatles" (any case, with or without "next") is ANY
Beatles song (ONE_SHOT/SUBJECT, no title); "play the song Something by the
Beatles" and "play 'Something' by the Beatles" are that song. A bare "play something"
(any case, with or without "next") is ONE_SHOT/TITLE_OR_ANY: the library
decides (mix_conversation) -- one artist has a song called that, the DJ asks
whether that song is meant; several, the DJ asks which; none, the words are
handed back and the panel asks "Which song?".

PLAYBACK IS NOT PROGRAMMING (Owner, 11-17; the MXR rule, kept exactly):
"stop the music", "pause", "turn it off", "skip this song", "volume" are
TRANSPORT and change nothing. Only words naming music or the mix itself
end programming ("stop the Christmas music", "stop mixing", "stop playing
Pearl Jam"). "Pause" and the other pure playback verbs are transport even
next to a subject ("pause the Christmas music" never cancels a mix).

Sentences combining two instructions ("more Pearl Jam, but less country",
"keep Christmas every third song, but mix in more Beatles") are split into
clauses, each read on its own. An artist with "and" in its name ("Simon and
Garfunkel") is never split: a clause split needs an instruction word on
both sides.

Station words ("start a 90s rock station") are never read here: stations
are the panel's own question, and `not_mine` hands them back.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field, replace
from datetime import timedelta
from typing import Any

import mix_directive as MD

# --- ops -------------------------------------------------------------------------

TRANSPORT = "transport"
STATUS = "status"
CANCEL_ALL = "cancel_all"
CANCEL_REQUEST = "cancel_request"
SET = "set"            # every N / only (every 1) / share at a level, with a subject
MORE = "more"          # with a subject: more of it (step up, or a new share)
LESS = "less"          # with a subject: less of it (step down, or keep it out)
REMOVE = "remove"      # with a subject: none of it
ADJUST = "adjust"      # no subject: a follow-up about the focused preference
ONE_SHOT = "one_shot"
EXTEND = "extend"
SWAP = "swap"          # with a subject: the focused preference, about other music
YES, NO = "yes", "no"
NOT_MINE = "not_mine"
UNREADABLE = "unreadable"

#: share levels: light ("mix in some"), normal ("more"), heavy ("lots more")
LIGHT, NORMAL, HEAVY = "light", "normal", "heavy"
#: one-shot kinds
SONG, SUBJECT, EITHER = "song", "subject", "either"
#: "play something": a common word that may be a song title, or may mean any
#: song. Only the library can tell (mix_conversation._title_or_any).
TITLE_OR_ANY = "title_or_any"


@dataclass(frozen=True)
class Ask:
    op: str
    subject: str | None = None      # the listener's words naming music
    every: int | None = None        # SET/ADJUST: every N (1 = only)
    level: str | None = None        # SET share level; MORE/LESS/ADJUST degree
    direction: int = 0              # ADJUST: +1 more, -1 less, 0 every/remove
    title: str | None = None        # ONE_SHOT song
    artist: str | None = None       # ONE_SHOT song
    kind: str | None = None         # ONE_SHOT: SONG | SUBJECT | EITHER
    explicit_next: bool = False     # ONE_SHOT: the listener said "next"
    ttl_s: int | None = None
    avoid: bool = False             # REMOVE: also keep it out when not mine
    everything: bool = False        # CANCEL_ALL: requests too
    remove: bool = False            # ADJUST: "cancel that"
    problem: str | None = None      # UNREADABLE
    #: ONE_SHOT song: the recording asked for ("the live version of X",
    #: "X by Y acoustic"), taken OUT of title and artist (Lab 12-07 D2b)
    version: str | None = None
    #: ONE_SHOT song: the music service the listener named ("Night Drive on
    #: Pandora"): only that service is searched
    provider: str | None = None
    text: str = ""
    #: filled in by the caller when a question is answered: the subject (or
    #: song) already resolved, so the answer is never re-read
    resolved: dict[str, Any] | None = field(default=None, compare=False)

    @property
    def ttl(self) -> timedelta | None:
        return timedelta(seconds=self.ttl_s) if self.ttl_s else None

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v not in (None, False, 0, "")}

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "Ask":
        known = set(Ask.__dataclass_fields__)
        return Ask(**{k: v for k, v in (d or {}).items() if k in known})


#: The recordings a listener can ask for by name (provider_music.ASKABLE).
VERSIONS = ("live", "acoustic", "unplugged", "demo", "remix", "instrumental", "radio edit")
_V = "|".join(re.escape(v) for v in VERSIONS)
_VERSION_OF = re.compile(
    rf"^(?:the|a|an)\s+(?P<v>{_V})\s+(?:version|recording|take|cut|edit|mix)\s+of\s+(?P<rest>.+)$")
_VERSION_TAIL = re.compile(
    rf"^(?P<rest>.+?)[\s,]+\(?(?:the\s+|an?\s+)?(?P<v>{_V})(?:\s+(?:version|recording|take))?\)?$")


def version_wish(title: str | None, artist: str | None
                 ) -> tuple[str | None, str | None, str | None]:
    """(title, artist, version): the asked-for recording taken out of the
    words that name the song (Lab 12-07 D2b). "the live version of Zombie",
    "Zombie live", and a trailing "live" on the artist ("by The Cranberries
    live") each left the word in the search, which then found nothing. Only
    one version is taken, and never the whole of a title or artist (a band
    called Live, a song called "Acoustic")."""
    version = None
    if title:
        m = _VERSION_OF.match(title) or _VERSION_TAIL.match(title)
        if m and m.group("rest").strip():
            title, version = m.group("rest").strip(), m.group("v")
    if artist and not version:
        m = _VERSION_TAIL.match(artist)
        if m and m.group("rest").strip():
            artist, version = m.group("rest").strip(), m.group("v")
            # "by The Lantern Keepers next, the live version": the "next" went
            # with the version phrase, not into the name
            artist = re.sub(r"\s+(?:up next|next|right after this(?: one| song)?|"
                            r"after this(?: one| song)?)$", "", artist) or artist
    return title, artist, version


# --- vocabulary ---------------------------------------------------------------------

_POINTERS = {"it", "that", "this", "them", "those", "these", "one", "ones"}

#: Pure playback verbs: transport whatever follows them.
_HARD_TRANSPORT = re.compile(
    r"\b(?:pause|unpause|resume|skip|mute|unmute|louder|quieter|softer|volume)\b"
    r"|\b(?:next|previous|last) (?:song|track)\b|\bgo back a (?:song|track)\b"
    r"|^(?:play )?(?:the )?next one$"
    r"|^(?:stop|play|next|back)$")

_STATION = re.compile(r"\b(?:stations?|radio)\b")      # "<artist> radio" too (review)

_STATUS = re.compile(
    r"^(?:what|what's|whats|which|is|are|anything|any|tell me|so)\b.*"
    r"\b(?:mix|mixing|mixed in|lined up|line up|coming up|queued|pending|requests?|"
    r"working in|adding|programming|asked for|on the list|changes)\b"
    r"|^(?:status|what's the plan|what is the plan)$")

_CANCEL_ALL = re.compile(
    r"\b(?:(?:go |get |come )?back to normal|return to normal|normal music|regular music|"
    r"just (?:my|the) (?:regular |normal )?music|"
    r"forget (?:all )?(?:those|these|the|my|all|all the|all my|all of my|all of those) "
    r"(?:changes|requests|settings|preferences)|forget (?:all of )?(?:that|everything)|forget it all|"
    r"undo (?:all )?(?:that|those changes|everything|the changes|all of it)|"
    r"reset (?:the |my )?(?:mix|music|everything|programming)|"
    r"stop (?:the )?mix(?:ing)?(?: everything| it all)?|end the mix|clear (?:the |my )?mix|"
    r"cancel (?:the |my )?(?:mix|everything|all of it|it all|all of that|all that)|"
    r"stop all (?:of )?(?:that|this|the changes)|scrap (?:all )?(?:that|the changes)|"
    r"no more mixing|stop changing (?:the|my) music|"
    r"(?:go |get |put it |put things |set it )?back (?:to )?(?:how|the way|what) "
    r"(?:it|things|everything) (?:was|were|used to be)(?: before)?|"
    r"(?:like|how) it was before|the way it was before|undo (?:all )?(?:of )?(?:that|those))\b")

_CANCEL_REQUEST = re.compile(
    r"^(?:cancel|forget|drop|scratch|nix|never ?mind|nevermind|forget about|"
    r"don't play|do not play|i don't want|skip)\s+(?:my |the |that |those |all (?:my |the )?)?"
    r"(?:(?P<what>.+?)\s+)?requests?$")

_YES = re.compile(r"^(?:yes|yeah|yep|yup|sure|please|do it|go ahead|ok|okay|sounds good|"
                  r"why not|yes please|sure thing|definitely|absolutely|that one|go for it)$")
_NO = re.compile(r"^(?:no|nope|nah|no thanks|no thank you|not now|neither|don't|"
                 r"never ?mind|forget it|forget about it|leave it)$")

_EXTEND = re.compile(
    r"^(?:keep (?:it|that|this|them|the mix) (?:going|up|on)|keep going|longer|"
    r"(?:a |for a )?(?:couple|few) more hours|for (?:the rest of the (?:day|afternoon|evening|night)|"
    r"(?:another|\d+|an?|one|two|three|four|five|six) (?:more )?hours?))")

# Follow-ups with no subject.
_UP_ALONE = re.compile(
    r"^(?:more often|more|a (?:little|bit|touch) more|a little more often|even more|"
    r"more of (?:that|it|them|those)|a (?:little|bit) more of (?:that|it|them|those)|"
    r"lots more of (?:that|it|them)|more frequently|bump it up|up it)$")
_DOWN_ALONE = re.compile(
    r"^(?:less often|less|fewer|a (?:little|bit|touch) less|a little less often|"
    r"less of (?:that|it|them|those)|a (?:little|bit) less of (?:that|it|them|those)|"
    r"not so often|not as often|not so much|tone it down|ease off|ease up|back off|"
    r"cut it back|less frequently|dial it back)$")
_REMOVE_ALONE = re.compile(
    r"^(?:cancel (?:that|it)|drop (?:that|it)|scratch that|undo that|lose that|"
    r"forget (?:that|it)|never ?mind(?: that)?|that's enough(?: of (?:that|it|them))?|"
    r"enough of (?:that|it|them)|enough|get rid of (?:that|it)|take (?:that|it) out)$")

# Degrees.
_LITTLE = re.compile(r"\b(?:a (?:little|bit|touch|tad)|slightly|a little bit)\b")
_LOT = re.compile(r"\b(?:a lot|lots|much|way|plenty|tons|loads|heaps|a ton)\b")

# Instructions with a subject.
#: The polite ways in: "could we get", "I'd like to hear", "let's hear".
_ASKING = (r"(?:(?:can you |could you |would you |will you |please |let's |let's have |let's get |"
           r"i want |i'd like |i would like |i'd love |give me |give us |play |play us |play me |"
           r"we need |i need |we could use |i could use |"
           r"(?:can|could|may) (?:we|i) (?:get|have|hear) |(?:i|we) (?:want|would like) to hear |"
           r"(?:i|we)'d like to hear |i'd love to hear |let's hear |let me hear |let us hear |"
           r"how about |what about |maybe |go ahead and )*)")
_MORE_RE = re.compile(
    r"^" + _ASKING +
    r"(?:(?:a (?:little|bit|touch|tad)|slightly|a lot|lots|much|way|plenty|tons|loads|"
    r"a ton|a whole lot|a bunch|a good bit|a few|a couple|even|some)\s+)?more\s+(?:of\s+)?(?P<s>.+)$")
_LESS_RE = re.compile(
    r"^(?:(?:can you |could you |please |let's |play |i want |i'd like )*)"
    r"(?:(?:a (?:little|bit|touch|tad)|slightly|a lot|lots|much|way)\s+)?"
    r"(?:less|fewer|not so much|not as much|not so many)\s+(?:of\s+)?(?P<s>.+)$"
    r"|^(?:tone down|ease off(?: on)?|ease up on|cut back on|back off(?: on)?|dial back(?: on)?|"
    r"go easy on|go easier on|lay off)\s+(?P<s2>.+)$"
    r"|^(?:that's |that is |it's |it is |there's |there is |this is )?(?:a (?:bit|little) |way |far |"
    r"just )?too (?:much|many)\s+(?:of\s+)?(?P<s3>.+)$")
_REMOVE_RE = re.compile(
    r"^(?:(?:please |can you |could you )*)"
    r"(?P<verb>stop playing|stop|no more|enough(?: with| of)?|that's enough(?: of)?|"
    r"i'm (?:so )?(?:sick|tired) of|i am (?:so )?(?:sick|tired) of|(?:so )?(?:sick|tired) of|"
    r"i've had enough(?: of)?|i have had enough(?: of)?|i'm done with|i'm over|"
    r"don't play|do not play|never play|i don't want(?: to hear)?(?: any)?|"
    r"i do not want(?: any)?|no|turn off|kill|never ?mind|nevermind|"
    r"cancel|drop|remove|lose|ditch|scrap|forget(?: about)?|take out|cut|get rid of)"
    r"\s+(?P<s>.+?)(?:\s+off)?$")
_AVOID_VERBS = ("stop playing", "stop", "no more", "enough", "enough with", "enough of",
                "that's enough", "that's enough of", "don't play", "do not play",
                "never play", "i don't want", "i don't want to hear",
                "i don't want any", "i don't want to hear any", "i do not want",
                "i do not want any", "no", "turn off", "kill", "cut",
                "i'm sick of", "i'm so sick of", "i'm tired of", "i'm so tired of",
                "i am sick of", "i am so sick of", "i am tired of", "i am so tired of",
                "sick of", "so sick of", "tired of", "so tired of", "i've had enough",
                "i've had enough of", "i have had enough", "i have had enough of",
                "i'm done with", "i'm over")

_MIX_IN_RE = re.compile(
    r"^(?:(?:can you |could you |please |let's |go ahead and |why don't you |maybe )*)"
    r"(?:(?P<v1>mix|throw|work|sprinkle|slip|toss|blend|weave|fold|put)\s+(?:in\s+)?"
    r"(?P<s1>.+?)(?:\s+in(?:to\s+.+)?|\s+into\s+.+)?"
    r"|(?P<v2>add|sprinkle in|throw in|slip in|toss in|work in|blend in|mix in)\s+(?P<s2>.+?)"
    r"(?:\s+in(?:to\s+.+)?)?)$")
_SOME_RE = re.compile(
    r"^(?:(?:can you |could you |please |let's |can we |could we |i'd love |how about |what about |"
    r"maybe |go ahead and )*)"
    r"(?:give me|give us|let's have|let's get|get me|get us|i want|i'd like|we want|we need|i need|"
    r"we could use|i could use|play|put on|have|get|"
    r"bring in|bring on|start playing|keep playing)?\s*"
    r"(?:some|a few|a little|a bit of|a couple of|lots of|plenty of|a lot of|loads of)\s+(?P<s>.+)$")

# One-shots.
_ASK_VERBS = (r"(?:(?:can you |could you |would you |will you |please |hey |go ahead and |"
              r"i want you to |now )*)"
              r"(?:play|queue(?: up)?|put on|throw on|spin|pick|choose|find|give me|"
              r"get me|line up|cue up|i want to hear|i'd like to hear|i wanna hear|"
              r"let's hear|let me hear|can i hear|could i hear|how about|i'd love|"
              r"surprise (?:me|us) with)")
_NEXT_TAIL = r"(?:\s+(?:next|now|for me|after this(?: one| song)?|please|right after this|"\
             r"up next|next up|then))*"
_ONE_SONG_RE = re.compile(
    rf"^{_ASK_VERBS}\s+(?:me\s+|us\s+)?(?:a|an|one|any|another|some other|one more)\s+"
    rf"(?P<s>.+?)\s+(?:song|track|tune|number|one|record|carol)\b{_NEXT_TAIL}$")
_SOMETHING_BY_RE = re.compile(
    rf"^{_ASK_VERBS}\s+(?:me\s+)?(?:something|anything|a song|a track|one|another one|another song)"
    rf"\s+(?:by|from)\s+(?P<s>.+?){_NEXT_TAIL}$")
_SONG_BY_RE = re.compile(rf"^{_ASK_VERBS}\s+(?P<t>.+?)\s+by\s+(?P<a>.+?){_NEXT_TAIL}$")
_NEXT_RE = re.compile(rf"^{_ASK_VERBS}\s+(?P<s>.+?)\s+(?:next|up next|right after this(?: one| song)?|"
                      rf"after this(?: one| song)?){_NEXT_TAIL}$")
_PLAY_RE = re.compile(rf"^{_ASK_VERBS}\s+(?P<s>.+?)(?:\s+(?:please|now|for me))*$")
#: what follows "some" when it ends in a "next" ("some Alice in Chains next")
_SOME_NEXT_RE = re.compile(r"^(?P<s>.+?)\s+(?:next|up next|next up|right after this(?: one| song)?|"
                           rf"after this(?: one| song)?){_NEXT_TAIL}$")
#: "play something", "play something next", "pick something for me": a bare
#: common word that may be a song title (TITLE_OR_ANY).
_BARE_TITLE_OR_ANY = re.compile(
    rf"^{_ASK_VERBS}\s+(?:me\s+|us\s+)?(?P<w>something|anything){_NEXT_TAIL}$")

_EVERY_STRIP = re.compile(
    r"\b(?:can you|could you|please|let's|let's have|i want|i'd like|go ahead and|"
    r"make it|make that|make them|make those|make|keep it at|keep it|keep|set it to|set|"
    r"change it to|change that to|switch it to|switch to|change to|have|put on|play|add|throw in|"
    r"mix in|slip in|give me|put|instead|from now on|from here on|for now|then|"
    r"should be|to be|will be|be|should|it's|its|actually|now|okay|so|"
    r"songs? by|music by|stuff by|tracks? by)\b")

_SPLIT = re.compile(r"\s*(?:,\s*)?\b(?:but|and also|plus also|plus|and then|also)\b\s*|\s*;\s*"
                    r"|\s*,\s*(?:and\s+)?")
_OP_START = re.compile(
    r"^(?:more|less|fewer|a little|a bit|a lot|lots|some|no more|stop|keep|make|mix|throw|"
    r"add|play|cancel|drop|every|only|just|give|put|not so|ease|tone|pick|queue|"
    r"sprinkle|work|toss|slip|forget|remove|lose|take|turn|don't|never)\b")


# --- helpers ----------------------------------------------------------------------------

#: Texting shorthand, read as the words it stands for (whole words only).
_SHORTHAND = {"u": "you", "ur": "your", "pls": "please", "plz": "please", "pleez": "please",
              "thx": "thanks", "wanna": "want to", "gimme": "give me", "lemme": "let me",
              "nvm": "never mind"}
_SHORTHAND_RE = re.compile(r"(?<![\w'])(?:" + "|".join(
    re.escape(k) for k in sorted(_SHORTHAND, key=len, reverse=True)) + r")(?![\w'])")


def _titled(raw: Any) -> frozenset[str]:
    """Common words the listener WROTE AS A TITLE: in quotes ("play
    'Something' by the Beatles", "play “anything” next"). Only 'something'
    and 'anything' matter: they are the song titles that read like a
    category. Capital letters are NOT a signal (Owner, 11-18 final): "Play
    Something" and "play something" read the same, and the library decides
    (TITLE_OR_ANY, or SUBJECT with the word as `title`)."""
    text = str(raw or "")
    out = set()
    for m in re.finditer(r"[\"“'‘](something|anything)[\"”'’]", text, re.I):
        out.add(m.group(1).lower())
    return frozenset(out)


def _clean(text: Any) -> str:
    t = MD._clean(text)
    t = _SHORTHAND_RE.sub(lambda m: _SHORTHAND[m.group(0)], t)
    t = re.sub(r"[“”\"]", "", t)
    t = re.sub(r"\s+", " ", t).strip(" .!?,;:")
    t = _LEAD.sub("", t)
    return t.strip(" .!?,;:")


_LEAD = re.compile(r"^(?:(?:hey|hi|ok|okay|alright|all right|actually|so|um|uh|dj|please|"
                   r"and|now|oh|well|yo|listen|hmm|right|cool|great|thanks|thank you|"
                   r"and also|and then|oh and|also|plus|then)[\s,]+)+")

#: How often, in words: a light share ("now and then"), or a normal one
#: ("every few songs").
_OCCASIONAL = (r"(?:every (?:now and (?:then|again)|so often|once in a while)|once in a while|"
               r"now and (?:then|again)|from time to time|here and there|occasionally|sometimes|"
               r"once or twice)")
_EVERY_FEW = r"(?:every (?:few|couple(?: of)?) (?:songs?|tracks?|tunes?))"

_TAIL = re.compile(r"(?:\s+(?:please|thanks|thank you|too|as well|for a while|for a bit|"
                   r"for now|again|right now|now|today|tonight|instead|in there|in here|"
                   r"around here|or so|or something|i guess|maybe|if you can|if you could|"
                   r"if possible|" + _OCCASIONAL + r"|" + _EVERY_FEW + r"|"
                   r"into the mix|in the mix|into the rotation|in the rotation|"
                   r"into what we're listening to|into what's playing|into this|"
                   r"with what's playing|in with what's playing|on there))+$")


def _subject_words(s: str) -> str:
    """The music words of a slot: articles, fillers and pointer words off."""
    s = _TAIL.sub("", " " + s.strip()).strip()
    s = re.sub(r"\b(?:songs?|tracks?|tunes?|music|stuff|numbers?|records?) (?:by|from)\b", " ", s)
    words = s.split()
    lead = {"the", "some", "any", "a", "an", "of", "more", "my", "our", "your", "that",
            "those", "these", "this", "few", "couple", "little", "bit", "lot", "lots",
            "with", "on", "in", "into"}
    while words and words[0] in lead and len(words) > 1:
        words.pop(0)
    tail = {"songs", "song", "music", "tunes", "tune", "tracks", "track", "stuff", "part",
            "bit", "thing", "things", "mix", "too", "please", "now", "stuff", "records",
            "numbers", "ones", "in", "like", "kinda", "sorta"}
    while words and words[-1] in tail and len(words) > 1:
        words.pop()
    out = " ".join(words).strip(" ,.'")
    return "" if out in _POINTERS or out in ("songs", "music", "song", "tunes") else out


def _level(t: str, default: str) -> str:
    if _LOT.search(t):
        return HEAVY
    if _LITTLE.search(t) or re.search(r"\b(?:a few|a couple|now and (?:then|again)|occasional(?:ly)?|"
                                      r"every (?:so often|once in a while)|here and there|"
                                      r"sprinkle|from time to time)\b", t):
        return LIGHT
    return default


def _ttl_s(t: str) -> int | None:
    td = MD._ttl(t)
    return int(td.total_seconds()) if td else None


def _is_transport(t: str) -> bool:
    """MXR's rule, plus the pure playback verbs. A stop-word followed by
    words that name music ("stop playing Pearl Jam", "turn off the
    Beatles") is programming, not playback."""
    if _HARD_TRANSPORT.search(t):
        return True
    if not MD._transport(t, MD._theme_named(t)):
        return False
    m = re.search(r"\bturn off (?P<s>[a-z0-9' &]+)$|\bturn (?P<s2>[a-z0-9' &]+?) off$", t)
    obj = (m.group("s") or m.group("s2")) if m else ""
    if obj and _subject_words(obj) and not all(
            MD._plain(w) for w in re.findall(r"[a-z0-9']+", obj)):
        return False                     # "turn off the Beatles": programming
    return True


# --- the reader -----------------------------------------------------------------------------

#: "One Pearl Jam song out of every four", "a Christmas song in every three":
#: read as "Pearl Jam every four" (MXR's own pattern allows one word only).
_ONE_OF_RE = re.compile(
    r"\b(?:one|1|a|an)\s+(?P<s>[a-z0-9'&. ]+?)\s+(?:songs?|tracks?|tunes?)\s+(?:out of|in|of)\s+"
    r"(?:every\s+)?(?P<n>\d+|two|three|four|five|six|seven|eight|nine|ten)"
    r"(?:\s+(?:songs?|tracks?|tunes?))?\b")
#: Every song: as much as can be ("play Pearl Jam every song").
_EVERY_ONE_RE = re.compile(r"\bevery (?:single )?(?:song|track|tune)\b|\ball the time\b|"
                           r"\bnon-?stop\b|\bback to back\b")
#: "play Beatles once in a while", "throw in a Beatles tune now and then".
_FREQ_RE = re.compile(
    r"^" + _ASKING + r"(?:(?:play|put on|throw in|mix in|slip in|sprinkle in|work in|add|"
    r"give me|toss in)\s+)?(?:(?:a|an|some|the odd|the occasional|one)\s+)?"
    r"(?P<s>.+?)\s+(?P<f>" + _OCCASIONAL + r"|" + _EVERY_FEW + r")$")
#: "I'm in the mood for jazz", "I feel like hearing some Beatles".
_MOOD_RE = re.compile(
    r"^(?:i'm|i am|we're|we are)\s+(?:really\s+|kinda\s+|kind of\s+|totally\s+)?"
    r"in (?:the|a|the right) mood for\s+(?P<s>.+)$"
    r"|^(?:i|we)\s+(?:really\s+)?feel like\s+(?:(?:hearing|listening to)\s+(?P<s2>.+)|"
    r"(?P<s3>(?:some|a little|a bit of|more)\s+.+))$"
    r"|^(?:i'm|i am)\s+(?:really\s+)?craving\s+(?P<s4>.+)$")
_MOOD_NOT = re.compile(r"^(?:something|anything|music|a change|change|it|that|this|"
                       r"whatever|songs?|tunes)\b")
#: "actually make that Queen", "change it to jazz", "Queen instead".
_SWAP_RE = re.compile(
    r"^(?:make (?:it|that|them|those)|change (?:it|that|them) to|switch (?:it|that|them) to|"
    r"swap (?:it|that|them) (?:for|with|to|out for)|replace (?:it|that|them) with)\s+(?P<s>.+)$"
    r"|^(?:(?:let's |can we |could we |maybe )?(?:do|try|go with|play)\s+)?(?P<s2>.+?)"
    r" instead(?: of (?:that|it|them|those))?$")
#: "surprise me with some jazz": one song of it.
_SURPRISE_RE = re.compile(
    rf"^surprise (?:me|us)(?: with)?\s+(?:(?:something|anything|a song|a track|one)\s+"
    rf"(?:by|from|of)\s+|(?:some|a|an|one)\s+)?(?P<s>.+?)(?:\s+(?:song|track|tune|number))?"
    rf"{_NEXT_TAIL}$")
#: A single song is this door's only when it is SCHEDULED or MARKED as a
#: song; otherwise it is ordinary playback, the panel's own song flow.
_SCHEDULED = re.compile(r"\b(?:next|after this|right after|queue(?: it)?(?: up)?|"
                        r"line (?:it )?up|cue (?:it )?up)\b")
_SONG_MARK = re.compile(r"^(?:the )?(?:song|track|tune|single)\s+(?=\S)")
#: Words in a title slot that ask for ANY song ("something by the Beatles").
_CATEGORY_TITLE = re.compile(r"^(?:a|an|one|any|another)\s+(?:song|track|tune)$|^something$|"
                             r"^anything$|^another one$")
#: The music services a listener may name for one song (provider_music's
#: ON_DEMAND_DOMAINS; this module stays free of its imports).
SERVICES = ("pandora",)
_ON_SERVICE = re.compile(r"\s+(?:on|from|off|off of|through|via|using)\s+(?P<svc>"
                         + "|".join(SERVICES) + r")\b")


def read(text: str) -> list[Ask]:
    """Every instruction in one sentence, in order. Never raises; a
    sentence it cannot read is [Ask(NOT_MINE)]."""
    try:
        titled = _titled(text)
        t = _clean(text)
        if not t:
            return [Ask(NOT_MINE, text=str(text or ""))]
        if _is_transport(t):
            return [Ask(TRANSPORT, text=t)]
        parts = _split(t)
        if len(parts) >= 2:
            asks = [_clause(p, titled) for p in parts]
            if all(a.op not in (NOT_MINE, UNREADABLE, YES, NO, STATUS) for a in asks):
                return asks
        return [_clause(t, titled)]
    except Exception:  # noqa: BLE001 - a reader never breaks the station
        return [Ask(NOT_MINE, text=str(text or ""))]


def _split(t: str) -> list[str]:
    """Clauses of a sentence with two instructions. Every clause after the
    first must START with an instruction word, so "Simon and Garfunkel" or
    "Jeremy by Pearl Jam, please" is never split -- except between two
    cadences ("Pearl Jam every third song and jazz every fifth"), where
    each side carries its own."""
    out: list[str] = []
    for seg in _cadence_segments(t):
        out.extend(_split_ops(seg))
    return out if len(out) >= 2 else [t]


def _cadence_segments(t: str) -> list[str]:
    cads = list(MD._EVERY_RE.finditer(t))
    for a, b in zip(cads, cads[1:]):
        gap = t[a.end():b.start()]
        m = re.search(r"\s*,?\s*\b(?:and|plus|but|also)\b\s*|\s*[,;]\s*", gap)
        if m and re.search(r"[a-z]", gap[m.end():]):
            cut, resume = a.end() + m.start(), a.end() + m.end()
            return [t[:cut].strip(" ,.")] + _cadence_segments(t[resume:].strip(" ,."))
    return [t]


def _split_ops(t: str) -> list[str]:
    out: list[str] = []
    for part in _SPLIT.split(t):
        part = (part or "").strip(" ,.")
        if not part:
            continue
        pieces = re.split(r"\s+and\s+(?=" + _OP_START.pattern.lstrip("^") + r")", part)
        out.extend(p.strip(" ,.") for p in pieces if p and p.strip(" ,."))
    if len(out) < 2 or not all(_OP_START.search(p) for p in out[1:]):
        return [t]
    return out


def _cadence_rest(body: str, m: re.Match) -> str:
    """The subject words of a sentence around its cadence match."""
    rest = (body[:m.start()] + " " + body[m.end():]).strip()
    rest = re.sub(r"\b(?:one|a|an)\b(?=\s*$)", " ", rest)
    rest = re.sub(r"\b(?:songs?|tracks?|tunes?)\b", " ", _EVERY_STRIP.sub(" ", rest))
    subj = _subject_words(re.sub(r"\s+", " ", rest))
    return re.sub(r"^(?:(?:a|an|one)\s+)", "", subj).strip()


def _clause(t: str, titled: frozenset[str] = frozenset()) -> Ask:
    t = t.strip(" .!?,;:")
    t = _LEAD.sub("", t).strip()
    if not t:
        return Ask(NOT_MINE)
    if _is_transport(t):
        return Ask(TRANSPORT, text=t)
    if _STATION.search(t):
        return Ask(NOT_MINE, text=t)
    svc = _ON_SERVICE.search(t)
    if svc:
        # "Play Night Drive on Pandora": one song, from that service only (it
        # was once read as a Pandora playlist and refused). A saved
        # station of that name is listener_actions', asked first; anything
        # else naming a service is not this door's.
        a = _clause((t[:svc.start()] + t[svc.end():]).strip(), titled)
        song = a.title or a.subject
        if a.op == ONE_SHOT and a.kind in (SONG, EITHER, TITLE_OR_ANY) and song \
                and not _CATEGORY_TITLE.match(song):
            return replace(a, kind=SONG, title=song, subject=None,
                           provider=svc.group("svc"), text=t)
        return Ask(NOT_MINE, text=t)
    if _YES.match(t):
        return Ask(YES, text=t)
    if _NO.match(t):
        return Ask(NO, text=t)
    if _STATUS.search(t):
        return Ask(STATUS, text=t)
    if _CANCEL_ALL.search(t):
        return Ask(CANCEL_ALL, everything=bool(re.search(
            r"\b(?:everything|all of it|it all|requests)\b", t)), text=t)
    m = _CANCEL_REQUEST.match(t)
    if m:
        return Ask(CANCEL_REQUEST, subject=_subject_words(m.group("what") or "") or None, text=t)
    ttl = _ttl_s(t)
    body = MD._FOR_RE.sub(" ", t).strip() if ttl else t
    body = re.sub(r"\s+", " ", body).strip(" ,.")
    if ttl and (not body or _EXTEND.match(t) or body in ("keep it going", "keep going")):
        return Ask(EXTEND, ttl_s=ttl, text=t)
    if _EXTEND.match(t):
        return Ask(EXTEND, ttl_s=ttl, text=t)

    # 0. "one Pearl Jam song out of every four" is "Pearl Jam every four"
    m = _ONE_OF_RE.search(body)
    if m and _subject_words(m.group("s")):
        body = re.sub(r"\s+", " ", f"{body[:m.start()]} {m.group('s')} every {m.group('n')} "
                                   f"{body[m.end():]}").strip()

    # 1. a cadence ("every third song", "one in four")
    cad = MD._EVERY_RE.search(body)
    if cad:
        n = MD._number(cad.group(1) or cad.group(2))
        if n is None or not 2 <= n <= MD.EVERY_MAX:
            return Ask(UNREADABLE, problem="cadence_out_of_range", text=t)
        subj = _cadence_rest(body, cad)
        if not subj:
            return Ask(ADJUST, every=n, ttl_s=ttl, text=t)
        return Ask(SET, subject=subj, every=n, ttl_s=ttl, text=t)
    # 1b. "every song", "all the time": as much as can be (every 1)
    m = _EVERY_ONE_RE.search(body)
    if m:
        subj = _cadence_rest(body, m)
        if not subj:
            return Ask(ADJUST, every=1, ttl_s=ttl, text=t)
        return Ask(SET, subject=subj, every=1, ttl_s=ttl, text=t)

    # 2. "only Christmas", "all Christmas music", "nothing but jazz"
    m = re.match(r"^(?:(?:play |give me |i want |let's have |make it |make that |switch to |"
                 r"go to |just play )*)(?:only|all|nothing but|just)\s+(?P<s>.+?)"
                 r"(?:\s+(?:music|songs|tunes|from now on|from here on|please|now))*$", body)
    if m and not re.match(r"^(?:the )?(?:music|songs|tunes)$", m.group("s")) and \
            not re.match(r"^(?:a|one|an)\b", m.group("s")):
        subj = _subject_words(m.group("s"))
        if subj:
            return Ask(SET, subject=subj, every=1, ttl_s=ttl, text=t)

    # 2b. how often, in words: "play Beatles once in a while" (light),
    # "Pearl Jam every few songs" (normal)
    m = _FREQ_RE.match(body)
    if m:
        subj = _subject_words(m.group("s"))
        if subj and not _CATEGORY_TITLE.match(subj) and not _MOOD_NOT.match(subj):
            level = NORMAL if re.fullmatch(_EVERY_FEW, m.group("f")) else LIGHT
            return Ask(SET, subject=subj, level=level, ttl_s=ttl, text=t)

    # 2c. "I'm in the mood for jazz": more of it (a song, if they said one)
    m = _MOOD_RE.match(body)
    if m:
        raw = next(g for g in (m.group("s"), m.group("s2"), m.group("s3"), m.group("s4")) if g)
        one = re.match(r"^(?:a|an|one)\s+(?P<s>.+?)\s+(?:song|track|tune|number)$", raw)
        if one and _subject_words(one.group("s")):
            return Ask(ONE_SHOT, kind=SUBJECT, subject=_subject_words(one.group("s")),
                       explicit_next=True, text=t)
        subj = _subject_words(raw)
        if subj and not _MOOD_NOT.match(subj):
            return Ask(SET, subject=subj, level=_level(body, NORMAL), ttl_s=ttl, text=t)
        return Ask(NOT_MINE, text=t)

    # 3. requests: a song, any song by, any song of
    m = _SONG_BY_RE.match(body)
    if m and not re.match(r"^(?:some|more|a few|lots of|songs?|music|stuff|tracks?)\b",
                          m.group("t")):
        title = m.group("t").strip()
        marked = bool(_SONG_MARK.match(title))
        word = _strip_quotes(_SONG_MARK.sub("", title))
        named = marked or word in titled
        if _CATEGORY_TITLE.match(word) and not named:
            # "play something by the Beatles" (any case): ANY song of theirs.
            # A song called "Something" only with explicit title intent --
            # "the song Something", or quoted -- which is `named` above
            # (Owner, 11-18 delta2 review: capitalization never decides)
            return Ask(ONE_SHOT, kind=SUBJECT, subject=_subject_words(m.group("a")),
                       explicit_next=True, text=t)
        # "put on Jeremy by Pearl Jam" with no "next" is ordinary playback:
        # still one song next, through this door, so it is looked for on the
        # music services too and kept through a break or the news (it was
        # once the panel's library-only request, and refused).
        song, by, version = version_wish(
            word, _strip_quotes(_subject_words(m.group("a")) or m.group("a")))
        return Ask(ONE_SHOT, kind=SONG, title=song, artist=by, version=version,
                   explicit_next=bool(named or _SCHEDULED.search(body)), text=t)
    m = _SURPRISE_RE.match(body)
    if m and _subject_words(m.group("s")) and not _MOOD_NOT.match(_subject_words(m.group("s"))):
        return Ask(ONE_SHOT, kind=SUBJECT, subject=_subject_words(m.group("s")),
                   explicit_next=True, text=t)
    m = _SOMETHING_BY_RE.match(body)
    if m:
        return Ask(ONE_SHOT, kind=SUBJECT, subject=_subject_words(m.group("s")),
                   explicit_next=True, text=t)
    m = _ONE_SONG_RE.match(body)
    if m:
        return Ask(ONE_SHOT, kind=SUBJECT, subject=_subject_words(m.group("s")),
                   explicit_next=True, text=t)
    m = re.match(rf"^(?:add|put in|slip in|throw in)\s+(?:a|an|one)\s+(?P<s>.+?)\s+"
                 rf"(?:song|track|tune|carol|number){_NEXT_TAIL}$", body)
    if m:
        return Ask(ONE_SHOT, kind=SUBJECT, subject=_subject_words(m.group("s")),
                   explicit_next=True, text=t)

    # 4. less / remove / more / mix in, with or without a subject
    if _UP_ALONE.match(body):
        return Ask(ADJUST, direction=+1, level=_degree(body), text=t)
    if _DOWN_ALONE.match(body):
        return Ask(ADJUST, direction=-1, level=_degree(body), text=t)
    if _REMOVE_ALONE.match(body):
        return Ask(ADJUST, remove=True, text=t)
    m = _LESS_RE.match(body)
    if m:
        subj = _subject_words(m.group("s") or m.group("s2") or m.group("s3") or "")
        level = _degree(body)
        if m.group("s3") is not None or re.search(r"\bnot (?:so|as) (?:much|many)\b", body):
            # "that's too much Pearl Jam", "not so much Pearl Jam": one step
            level = HEAVY if re.search(r"\b(?:way|far) too\b", body) else NORMAL
        if subj in ("", "often", "frequently"):
            return Ask(ADJUST, direction=-1, level=level, text=t)
        return Ask(LESS, subject=subj, level=level, text=t)
    m = _REMOVE_RE.match(body)
    if m:
        subj = _subject_words(m.group("s"))
        verb = m.group("verb")
        if subj and not all(MD._plain(w) for w in subj.split()):
            return Ask(REMOVE, subject=subj, avoid=verb in _AVOID_VERBS, text=t)
        if not subj and verb in ("cancel", "drop", "forget", "scrap", "lose", "ditch"):
            return Ask(ADJUST, remove=True, text=t)
    m = _MORE_RE.match(body)
    if m:
        subj = _subject_words(m.group("s"))
        if subj in ("", "often", "frequently"):
            return Ask(ADJUST, direction=+1, level=_degree(body), text=t)
        return Ask(MORE, subject=subj, level=_level(body, NORMAL), ttl_s=ttl, text=t)
    m = _MIX_IN_RE.match(body)
    if m:
        raw = m.group("s1") or m.group("s2") or ""
        subj = _subject_words(raw)
        if subj:
            default = NORMAL if re.search(r"\bmore\b", raw) else LIGHT
            return Ask(SET, subject=subj, level=_level(body, default), ttl_s=ttl, text=t)
    m = _SOME_RE.match(body)
    if m:
        # "play some Alice in Chains next": a "next" is a when, not part of
        # the subject (it was read as a standing mix of "alice in chains
        # next"). It asks for them next, the same as "play Alice in Chains
        # next".
        nx = _SOME_NEXT_RE.match(m.group("s"))
        if nx and _subject_words(nx.group("s")):
            return Ask(ONE_SHOT, kind=EITHER, subject=_subject_words(nx.group("s")),
                       explicit_next=True, text=t)
        subj = _subject_words(m.group("s"))
        if subj:
            return Ask(SET, subject=subj, level=_level(body, NORMAL), ttl_s=ttl, text=t)

    # 4b. "actually make that Queen": the same amount, of other music
    m = _SWAP_RE.match(body)
    if m:
        raw = (m.group("s") or m.group("s2") or "").strip()
        if _UP_ALONE.match(raw):
            return Ask(ADJUST, direction=+1, level=_degree(raw), text=t)
        if _DOWN_ALONE.match(raw):
            return Ask(ADJUST, direction=-1, level=_degree(raw), text=t)
        subj = _subject_words(raw)
        if subj and not _MOOD_NOT.match(subj) and not _SCHEDULED.search(subj):
            return Ask(SWAP, subject=subj, ttl_s=ttl, text=t)

    # 5. "play X next", then a bare "play X" -- the library decides; only
    # a scheduled or marked song is this door's (ordinary playback is not)
    m = _BARE_TITLE_OR_ANY.match(body)
    if m and m.group("w") not in titled:
        song, _by, version = version_wish(m.group("w"), None)
        return Ask(ONE_SHOT, kind=TITLE_OR_ANY, subject=song, title=song, version=version,
                   explicit_next=bool(_SCHEDULED.search(body)), text=t)
    m = _NEXT_RE.match(body)
    if m:
        what = _SONG_MARK.sub("", m.group("s").strip())
        if not re.match(r"^(?:a|an|one|any)\s+(?:song|track)$|^something$|^anything$", what) \
                or _strip_quotes(what) in titled:
            return Ask(ONE_SHOT, kind=EITHER, subject=_strip_quotes(_subject_words(what) or what),
                       explicit_next=True, text=t)
    m = _PLAY_RE.match(body)
    if m:
        what = m.group("s").strip()
        marked = bool(_SONG_MARK.match(what))
        what = _SONG_MARK.sub("", what)
        named = marked or _strip_quotes(what) in titled
        if what and (named or not re.match(r"^(?:it|that|this|something|anything|music|some music|"
                                           r"songs?|a song|the music|whatever|random)$", what)):
            return Ask(ONE_SHOT, kind=EITHER, subject=_strip_quotes(_subject_words(what) or what),
                       explicit_next=bool(named or _SCHEDULED.search(body)), text=t)
    return Ask(NOT_MINE, text=t)


def _degree(t: str) -> str:
    if _LOT.search(t):
        return HEAVY
    if _LITTLE.search(t):
        return LIGHT
    return NORMAL


def _strip_quotes(s: str) -> str:
    return str(s or "").strip().strip("'\"").strip()
