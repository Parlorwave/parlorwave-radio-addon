"""Text helpers shared by every music_talk stage: folding, hashing and
sentence segmentation (with run-together and abbreviation repairs)."""

from __future__ import annotations

import hashlib
import re
import unicodedata


def fold(s: str | None) -> str:
    """Lower-case, accent-free, punctuation-free form used for every name
    and wording comparison."""
    s = unicodedata.normalize("NFKD", s or "").replace("’", "'").replace("‘", "'")
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.replace("&", " and ")
    return re.sub(r"[\W_]+", " ", s.lower()).strip()


def words(s: str | None) -> list[str]:
    return [w for w in re.split(r"\s+", (s or "").strip()) if w]


def mentions(text: str | None, name: str | None, min_len: int = 3) -> bool:
    """`name` appears in `text` as whole words (folded)."""
    if not name or len(fold(name)) < min_len:
        return False
    return f" {fold(name)} " in f" {fold(text)} "


def sha256(text: str | None) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def cap(s: str) -> str:
    return s[:1].upper() + s[1:] if s else s


_ABBREV = ["St.", "Mr.", "Mrs.", "Ms.", "Dr.", "Jr.", "Sr.", "No.", "Nos.", "vs.", "Vol.", "U.S.", "U.K.", "Inc.",
           "Ltd.", "Co.", "Mt.", "Ft.", "e.g.", "i.e.", "approx.", "feat.", "ft.", "Jan.", "Feb.", "Mar.", "Apr.",
           "Aug.", "Sept.", "Sep.", "Oct.", "Nov.", "Dec.", "Calif.", "Bros.", "Op.", "Sgt.", "Lt.", "Gen.",
           "Col.", "Capt.", "Rev.", "Prof.", "Gov.", "Sen.", "Rep.", "Mk.", "Vols.", "pp.", "Pt."]
#: a sentence that ends on one of these was cut at an abbreviation
TRUNCATED = re.compile(r"\b(Sgt|Lt|Gen|Col|Capt|Rev|Prof|Gov|Sen|Rep|Mt|St|Dr|Mr|Mrs|Ms|Jr|Sr|Vol|No|Mk|Pt)\.$")
_HOLD = "⁣"


def _protect(text: str) -> str:
    for a in _ABBREV:
        text = text.replace(a, a.replace(".", _HOLD))
    return re.sub(r"\b([A-Z])\.(?=\s?[A-Z]\.?)", lambda m: m.group(1) + _HOLD, text)


def sentences(text: str | None) -> list[str]:
    """Content sentences in source order; headings run into the text are
    dropped. Deterministic: the same text always gives the same list, so a
    sentence index is a stable address inside one description hash."""
    out: list[str] = []
    # MA text sometimes loses the space after a full stop ("Ada Penrose.Photos").
    text = re.sub(r"(?<=[a-z]{2})\.(?=[A-Z][a-z])", ". ", text or "")
    for block in re.split(r"\n+", text):
        block = block.strip()
        if not block:
            continue
        b, parts, start = _protect(block), [], 0
        for m in re.finditer(r"[.!?][\"”’']?(\s+)(?=[\"“‘'(]?[A-Z0-9])", b):
            parts.append(b[start:m.start(1)])
            start = m.end(1)
        parts.append(b[start:])
        for p in parts:
            p = p.replace(_HOLD, ".").strip()
            if p and not (len(p.split()) <= 5 and not re.search(r"[.!?:][\"”’')]?\s*$", p)):
                out.append(p)
    return out


STOP = {"the", "a", "an", "and", "of", "in", "on", "to", "was", "is", "by", "for", "with", "his", "her",
        "their", "its", "it", "as", "at", "from", "that", "which", "s", "were", "are", "be", "been", "this"}


def content_bag(s: str, names: tuple[str, ...] = ()) -> set[str]:
    """Content words with shared names masked: two sentences that share
    only "The Harbor Lights" have not said the same thing."""
    t = f" {fold(s)} "
    for n in sorted({fold(x) for x in names if x and len(fold(x)) >= 3}, key=len, reverse=True):
        t = t.replace(f" {n} ", " ")
    return set(t.split()) - STOP


def overlap(a: str, b: str, names: tuple[str, ...] = ()) -> float:
    sa, sb = content_bag(a, names), content_bag(b, names)
    return len(sa & sb) / max(1, min(len(sa), len(sb)))


def grams(s: str, n: int = 4, names: tuple[str, ...] = ()) -> set[str]:
    """n-word runs after names are reduced to one token each."""
    t = f" {fold(s)} "
    for nm in sorted({fold(x) for x in names if x and fold(x)}, key=len, reverse=True):
        t = t.replace(f" {nm} ", " § ")
    w = t.split()
    return {" ".join(w[i:i + n]) for i in range(len(w) - n + 1)}
