"""Where one aired sentence ends and the next begins.

Every repair that drops sentences from a DJ break (countdown_repair,
language_repair, required hosting's trims) and the recent-break memory split
with SENTENCE_SPLIT_RE, so a split in the wrong place airs a fragment. The
earlier pattern split after any "." followed by a space, and an artist named
with dots became a sentence of its own:

    "It's 4:05 PM. R.E.M. starts in 12 minutes. Here's ..."
    countdown_repair -> "It's 4:05 PM. R.E.M. Here's ..."

The rule now: a sentence ends at ., !, ?, or an ellipsis (optionally inside a
closing quote), followed by whitespace, EXCEPT

  * after a single letter and a period -- an initial or a dotted name:
    R.E.M., B.B. King, N.W.A., P.O.D., J. Cole, Mary J. Blige, a.m./p.m.;
  * after a short title or abbreviation: Dr. Dre, Mr. Mister, St. Vincent,
    Sgt. Pepper's, Sammy Davis Jr., Vol. 2, feat. ..., vs. ...;
  * after "!" when the next word starts lower-case: "Panic! at the Disco"
    ("Wham! What a chorus." still ends at the capital).

Each exception can only JOIN two sentences, never cut one. Joined, a repair
keeps or drops a little more text together; it never airs a stray name. A
sentence that really ends on such a word ("... by R.E.M. Next up ...") is the
accepted cost, and a capitalised word after "!" ("Godspeed You! Black
Emperor") still splits there.
"""

from __future__ import annotations

import re

#: Titles and abbreviations that are followed by a name or a number, never
#: by a new sentence in DJ copy. Grouped by length: Python's look-behind is
#: fixed width, so each group is one assertion.
_SHORT_2 = ("Dr", "Mr", "Ms", "St", "Jr", "Sr", "Mt", "Lt", "No", "vs", "Vs",
            "ft", "Ft", "Pt", "Op", "Co")
_SHORT_3 = ("Mrs", "Sgt", "Vol", "Rev", "Col", "Gen", "Gov", "Ave")
_SHORT_4 = ("feat", "Feat", "Capt", "Prof", "Bros")


def _not_after(words: tuple[str, ...], width: int) -> str:
    same = sorted(w for w in words if len(w) == width)
    return r"(?<!\b(?:" + "|".join(same) + r")\.)"


SENTENCE_SPLIT_RE = re.compile(
    # "!" ends a sentence only before a word that is not lower-case
    r"(?:(?<=[.?…])|(?<=!)(?!\s+[a-z])|(?<=[.!?…]['\"’”]))"
    r"(?<!\b[A-Za-z]\.)"
    + _not_after(_SHORT_2, 2) + _not_after(_SHORT_3, 3) + _not_after(_SHORT_4, 4)
    + r"\s+")


def split(text: str | None) -> list[str]:
    """`text` as its sentences, without empty pieces."""
    return [s for s in SENTENCE_SPLIT_RE.split((text or "").strip()) if s]
