"""Editorial filtering of text-feed stories for a generated NEWS bulletin.

Newsroom V1.1. A publisher's feed is not all news: a technology site mixes
reported stories with shopping deals, gift guides, buying guides that rank
products, single-product reviews and promotional "10 best" lists. None of
those is a bulletin story, and a bulletin that read one out would sound
like an advertisement.

THE RULES ARE DETERMINISTIC AND CONSERVATIVE. No model is consulted (no
additional LLM calls), and a story is excluded only on EVIDENCE, of two
strengths:

  STRONG  sufficient alone: the publisher's own label (a Deals, Buying
          Guides or Product Reviews section; a /review/ or /gallery/best-
          address; a "Sponsored:" headline), unambiguous purchasing words
          (promo codes, an affiliate disclosure, "my picks", "tested and
          reviewed", a gift guide), or a ranking that IS the headline
          ("Best Wi-Fi Routers", "The Best Cat Water Fountains of 2026").
  WEAK    a commerce WORD -- "top", "best", "deal", "sale", "review",
          "lowest prices", "20% off", "save $1,000", "all-time low", "10
          best" -- which reporting uses every day ("Top Senate Negotiators
          Reach a Budget Deal", "Unemployment Claims Hit an All-Time Low").
          A weak word excludes a story only beside COMMERCE CONTEXT: a
          product section (Gear, Products, Gadgets), a deals or coupon
          address, a shopping event (Black Friday, Cyber Monday, Prime
          Day), a "(2026)" product tag, or a second weak word of a
          DIFFERENT kind ("Power Bank Deal: Save $80").

A story that carries a HARD-NEWS signal -- a recall, a lawsuit, a breach,
a layoff, a regulator, an injury, an agreement (a budget, trade or
ceasefire deal, a merger) or a public institution in its headline -- is
kept whatever else it says, because a story ABOUT a product, a sale or a
retailer is still news:

    KEEP     The Fridge-Hacking Spree Is an Internet-of-Things Wake-Up Call
    KEEP     Top Senate Negotiators Reach a Budget Deal
    KEEP     Unemployment Claims Hit an All-Time Low
    EXCLUDE  Best Wi-Fi Routers
    EXCLUDE  10 Best Black Friday Headphone Deals
    EXCLUDE  The Best Cat Water Fountains of 2026

Routine administrative notices (a service outage, opening times, a
committee meeting, a circular, "Daily News 06/11/2026") are a SEPARATE,
OPTIONAL exclusion, off by default: for some stations a council's notices
are exactly the local news they want. A text feed turns it on with its
own `skip_notices`.

An excluded story is an INELIGIBLE article, exactly like a story a source
rule filtered: the reservoir keeps it for the record with its reason, it
joins no story's evidence, it is never offered to the editor, and so it
can never be marked aired. The reason is a short phrase a person reads on
the Test result.
"""

from __future__ import annotations

import re
from typing import Iterable

SHOPPING = "shopping or deals"
GIFT_GUIDE = "gift guide"
BUYING_GUIDE = "buying guide or product ranking"
REVIEW = "product review"
LISTICLE = "promotional list"
NOTICE = "routine notice"

#: Every reason this module can give, in the order it is checked (the most
#: specific first), for a screen that lists them.
REASONS = (SHOPPING, GIFT_GUIDE, BUYING_GUIDE, REVIEW, LISTICLE, NOTICE)
DEFAULT_REASONS = REASONS[:-1]

MAX_TEXT = 2000

# --- categories: a publisher's own label for a section --------------------
# Matched as whole SEGMENTS ("Gear / Deals" -> "gear", "deals"), never as
# words inside a segment, so "Business / Retail Deals Desk" is not "deals".
CAT_SHOPPING = {"deals", "deal", "shopping", "coupons", "coupon", "coupon codes",
                "promo codes", "promotions", "sponsored", "sponsored content",
                "partner content", "paid content", "paid post", "advertorial",
                "affiliate", "commerce", "shop", "sales and deals"}
CAT_GIFT = {"gift guide", "gift guides", "gifts", "gift ideas"}
CAT_GUIDE = {"buying guide", "buying guides", "best products", "product roundups",
             "product roundup", "recommendations"}
CAT_REVIEW = {"product review", "product reviews"}
#: A PRODUCT section: commerce context for a weak word. Not "tech" or
#: "technology" -- a technology desk reports on regulators and safety
#: reviews -- and not "reviews" alone, which a books or theatre desk uses.
CAT_PRODUCT = {"gear", "products", "gadgets", "electronics", "consumer tech",
               "consumer electronics", "smart home", "computers", "phones",
               "home and garden", "kitchen"}

# --- headlines and summaries ------------------------------------------------
_I = re.I
NOT_BEST = r"(?!\s*(?:buy|practices?|picture|actor|actress|director|film|song|album|seller|western)\b)(?![-‑]selling)"
YEAR_TAG = re.compile(r"\(20\d\d\)")
EVENT = re.compile(r"\b(black friday|cyber monday|cyber week|prime (big deal )?days?|"
                   r"boxing day|singles'? day|amazon (big|prime)\b|"
                   r"(labor|memorial|presidents'?) day (sales?|deals?)|back[- ]to[- ]school (sales?|deals?)|"
                   r"holiday (sales?|deals?))\b", _I)
COMMERCE_PATH = re.compile(r"/(deals?|coupons?|promo-codes?|shopping|gallery)/|"
                           r"[-/](deals?|coupons?|promo-codes?|sale)(-|/|$)|-(promo-code|coupon)s?\b")

#: STRONG: sufficient alone.
SPONSORED = re.compile(r"^\s*(sponsored|paid post|partner content|advertorial|promoted|"
                       r"advertisement)\s*[:|\-–—]", _I)
CODES = re.compile(r"\b(promo|coupon|discount|voucher)\s+codes?\b", _I)
AFFILIATE = [re.compile(p, _I) for p in (
    r"\b(we|wired|our editors) (may )?(earn|receive|get) (a )?(small )?(commission|affiliate)",
    r"\baffiliate (link|commission)s?\b",
)]
GIFT_TEXT = re.compile(
    r"\bgift (guide|ideas)\b|\bgifts? for (him|her|kids|dad|mom|mum|everyone|"
    r"the [a-z]+ (in your life|lover)|teens|gamers|cooks)\b|\bstocking stuffers\b", _I)
GUIDE_STRONG = [re.compile(p, _I) for p in (
    # a ranking scoped to a year: "The Best Cat Water Fountains of 2026"
    rf"^(the\s+)?(\d{{1,3}}\s+)?best\b{NOT_BEST}[^:]{{2,80}}(\(20\d\d\)|\b(of|for|in) 20\d\d\b)",
    r"\b(my|our) (honest |top |favorite |favourite )?picks\b",
    r"\btested and reviewed\b",
    r"\bbuying guide\b",
)]
#: The headline IS a ranking: "[The] [10] Best" and a short noun phrase
#: with no verb in it -- "Best Wi-Fi Routers", "Best Laptops for Students",
#: not "Best Western Sold to Investors" or "The 10 Best Moments From the
#: Debate" (a verb or a preposition makes it a sentence, i.e. reporting).
BARE_BEST = re.compile(rf"^(the\s+)?(\d{{1,3}}\s+)?best\b{NOT_BEST}\s+((?:[\w'’&.+-]+\s*){{1,5}})(\(20\d\d\))?\s*$", _I)
SENTENCE_WORDS = {"is", "are", "was", "were", "be", "been", "has", "have", "had", "will", "would",
                  "can", "could", "may", "might", "must", "should", "to", "says", "said", "say",
                  "gets", "got", "wins", "won", "sold", "sells", "buys", "bought", "faces", "hits",
                  "hit", "reach", "reaches", "after", "as", "if", "not", "no", "than", "now", "again",
                  "friends", "wishes", "interest", "interests", "man", "woman",
                  # a preposition other than "for" turns the phrase into
                  # reporting: "The 10 Best Moments From the Debate"
                  "from", "of", "in", "on", "at", "about", "during", "since", "against",
                  "with", "over", "by", "and"}

#: WEAK: a word reporting uses too. Each family is a different KIND of
#: commerce word; two families together are context for each other.
DEAL_WORDS = [re.compile(p, _I) for p in (
    rf"\b(best{NOT_BEST}|top|early|biggest|hottest|cheapest)\b[^.:!?]{{0,50}}\bdeals?\b",
    r"^(the\s+)?\d{1,3}\s+[^.:!?]{0,50}\bdeals?\b",
    r"\bdeals?\s*(:|\(20\d\d\)|of the (day|week)\b|this week\b|today\b)",
)]
PRICE_WORDS = [re.compile(p, _I) for p in (
    r"\bsave (up to )?[$£€]\s?\d",
    r"\b(up to )?\d{1,2}\s?% off\b",
    r"\b(lowest|best) prices?\b",
    r"\b(on sale now|price drop|all-time low)\b",
    r"\b(under|less than) [$£€]\s?\d",
)]
SALE_WORDS = [re.compile(p, _I) for p in (
    r"\bsale\s*(:|\(20\d\d\)|$)",
)]
RANK_WORDS = [re.compile(p, _I) for p in (
    r"^(the\s+)?\d{1,3}\s+(best|top|favou?rite|must-haves?|essential|cheapest|coolest|"
    r"greatest)\b(?![-‑]selling)",
    r"^top\s+\d{1,3}\b",
)]
BUY_WORDS = [re.compile(p, _I) for p in (
    r"\b(i|we) recommend\b",
    r"\b(we|i) tested\b(?!\s+positive)",
    r"\bafter (\d+\+? (years?|months?|weeks?|hours?) of )?testing\b",
    rf"\bbest\b{NOT_BEST} [^.:!?]{{2,60}}\bto buy\b",
)]
REVIEW_STRONG = re.compile(r"\(20\d\d\)\s*review\b", _I)
REVIEW_WORDS = re.compile(r"\breview\s*:|\breview\s*$|\bhands[- ]on\s*:", _I)

#: A story carrying any of these is reported news, whatever else it says.
HARD_NEWS = re.compile(
    r"\b(recall(s|ed)?|lawsuits?|sued|sues|suing|fined|fines|ftc|sec|regulators?|"
    r"antitrust|breach(es|ed)?|hack(s|ed|ers?|ing)?|vulnerabilit(y|ies)|cyberattacks?|"
    r"ransomware|malware|scams?|scammers?|fraud|layoffs?|laid off|bankrupt\w*|"
    r"earnings|investigation|probe|injur\w*|died|dead|killed|deaths?|"
    r"strike|walkout|tariffs?|outage)\b|"
    r"\bsales (fell|rose|grew|dropped|jumped|slumped|surged|declined|climbed)\b|"
    r"\b(stock|share) (price|market)\b|\bsafety (recall|warning|alert|regulators?)\b", _I)
#: ... and so is an agreement, a legislature, a court, an election or an
#: official review in the HEADLINE (only the headline: a deals page's
#: summary may mention a court without being about one).
HARD_NEWS_TITLE = re.compile(
    r"\b(budget|trade|ceasefire|peace|merger|acquisition|takeover|labou?r|union|contract|"
    r"settlement|plea|debt|nuclear|climate|bipartisan|funding|transit) deals?\b|"
    r"\b(mergers?|acquisitions?|ceasefire|negotiators?|senate|congress|lawmakers|"
    r"parliament|court|judge|elections?|midterms?)\b|"
    r"\b(safety|federal|regulatory|government) (review|board|investigation)\b", _I)

#: Routine administrative notices -- excluded only when a feed asks.
NOTICE_TEXT = [re.compile(p, _I) for p in (
    r"^(public |legal |official )?notice( of)?\b",
    r"\b(warning|enforcement|statutory|legal|public|privacy|closure|tender|"
    r"procurement) notice\b",
    r"\btemporarily unavailable\b|\b(scheduled|planned) (maintenance|outage|downtime)\b|"
    r"\bservice (availability|disruption)\b",
    r"\bopening (times|hours)\b",
    r"\brates? update\b",
    r"\b(committee|board|council|management) meeting\b",
    r"\bcircular\s*:",
    r"\bappointment letters?\b",
    r"^daily news\b|\bdaily news\s+\d",
    r"\bweekly meeting of the\b",
    r"\b(corrigendum|erratum)\b",
    r"\b(agenda|minutes) (of|for) (the )?[\w ]{0,40}meeting\b",
    r"\bterms of reference\b",
    r"\btransparency data\b",
    r"\b(foi|freedom of information) (release|response|request)\b",
    r"\bvacanc(y|ies)\b|\bcall for tenders?\b",
    r"\b(annual|quarterly) (report and )?accounts\b",
    r"\brelease calendar\b",
)]


def _segments(categories: Iterable[str] | None) -> set[str]:
    out: set[str] = set()
    for c in categories or ():
        for part in re.split(r"[/|>,;]", str(c or "")[:200]):
            part = re.sub(r"\s+", " ", part).strip().lower()
            if part:
                out.add(part)
    return out


def is_notice(title: str | None, summary: str | None = "") -> bool:
    """A routine administrative notice, by its headline (and only its
    headline's opening of the summary)."""
    t = (title or "")[:MAX_TEXT]
    return any(rx.search(t) for rx in NOTICE_TEXT)


def _any(rules, text: str) -> bool:
    return any(rx.search(text) for rx in rules)


def _bare_ranking(title: str) -> bool:
    m = BARE_BEST.match(title)
    if not m:
        return False
    words = re.findall(r"[a-z'’]+", m.group(3).lower())
    return bool(words) and not (set(words) & SENTENCE_WORDS)


def evidence(title: str | None, summary: str | None = "",
             categories: Iterable[str] | None = (), link: str | None = "") -> dict:
    """What the classifier saw, for a test or a person asking why: the
    strong signals, the weak families and the context. Pure."""
    title = (title or "")[:MAX_TEXT].strip()
    summary = (summary or "")[:MAX_TEXT].strip()
    cats = _segments(categories)
    path = (link or "")[:500].lower()
    weak = {name for name, rules in (("deal", DEAL_WORDS), ("price", PRICE_WORDS),
                                     ("sale", SALE_WORDS), ("rank", RANK_WORDS),
                                     ("buy", BUY_WORDS)) if _any(rules, title)}
    if REVIEW_WORDS.search(title):
        weak.add("review")
    context = set()
    if cats & (CAT_PRODUCT | CAT_SHOPPING | CAT_GUIDE | CAT_REVIEW | CAT_GIFT):
        context.add("product section")
    if COMMERCE_PATH.search(path) or "/review/" in path:
        context.add("commerce address")
    if EVENT.search(title):
        context.add("shopping event")
    if YEAR_TAG.search(title):
        context.add("product year tag")
    return {"title": title, "summary": summary, "cats": cats, "path": path,
            "weak": weak, "context": context,
            "hard_news": bool(HARD_NEWS.search(f"{title} {summary}") or HARD_NEWS_TITLE.search(title))}


def classify(title: str | None, summary: str | None = "",
             categories: Iterable[str] | None = (), link: str | None = "",
             *, skip_notices: bool = False) -> str | None:
    """The reason this story is not bulletin news, or None to keep it.

    Pure and deterministic. `title` and `summary` are plain text (already
    stripped of markup); `categories` are the feed's own labels; `link` is
    the story's address (a "/review/" or "/gallery/best-" path is a
    publisher's own statement of what the page is). `skip_notices` adds
    the optional routine-notice exclusion.

    A strong signal excludes alone; a weak word excludes only with
    commerce context or a weak word of another kind beside it."""
    ev = evidence(title, summary, categories, link)
    title, summary, cats, path = ev["title"], ev["summary"], ev["cats"], ev["path"]
    if ev["hard_news"]:
        # reported news ABOUT a product, a sale or a retailer stays; the
        # optional notice rule is the feed's own choice and still applies
        return NOTICE if skip_notices and is_notice(title, summary) else None
    weak, context = ev["weak"], ev["context"]
    backed = bool(context) or len(weak) >= 2

    def has(*families: str) -> bool:
        return bool(weak & set(families)) and backed

    if (cats & CAT_SHOPPING or SPONSORED.search(title) or CODES.search(title)
            or _any(AFFILIATE, summary) or has("deal", "price", "sale")):
        return SHOPPING
    if cats & CAT_GIFT or GIFT_TEXT.search(title):
        return GIFT_GUIDE
    if (cats & CAT_GUIDE or _any(GUIDE_STRONG, title) or _bare_ranking(title)
            or re.search(r"/(buying-guide|gallery/best-)", path) or has("buy")):
        return BUYING_GUIDE
    product = bool(cats & CAT_PRODUCT) or "/review/" in path
    if (cats & CAT_REVIEW or REVIEW_STRONG.search(title) or "/review/" in path
            or ("reviews" in cats and product)
            or ("review" in weak and (product or "commerce address" in context))):
        return REVIEW
    if has("rank"):
        return LISTICLE
    if skip_notices and is_notice(title, summary):
        return NOTICE
    return None
