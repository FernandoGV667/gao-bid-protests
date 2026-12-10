"""Outcome normalization. gao.gov exposes no structured outcome field; it lives in sentences like
'We sustain the protest.' (listing status + end of Highlights) or 'The protest is denied.' (closing)."""

from __future__ import annotations

import re

from .util import clean_text

OUTCOMES = (
    "SUSTAINED",
    "SUSTAINED_IN_PART",
    "DENIED",
    "DENIED_IN_PART_DISMISSED_IN_PART",
    "DISMISSED",
    "GRANTED",
    "GRANTED_IN_PART",
    "MODIFIED",
    "AFFIRMED",
    "WITHDRAWN",
    "UNKNOWN",
)

_STEMS = {
    "sustain": "sustain", "deny": "deny", "denie": "deny", "dismiss": "dismiss", "grant": "grant",
    "modify": "modify", "modifie": "modify", "affirm": "affirm", "withdraw": "withdraw", "withdrawn": "withdraw",
}
_WE_RE = re.compile(r"\bwe\s+(?:therefore\s+|also\s+)?(sustain|deny|dismiss|grant|modify|affirm)\b", re.I)
_IS_RE = re.compile(
    r"\b(?:is|are)\s+(?:therefore\s+|also\s+)?(sustain|denie|dismiss|grant|modifie|affirm|withdrawn)(?:ed|d)?\b", re.I
)
_BARE_RE = re.compile(r"\b(sustain|deny|dismiss|grant|modify|affirm)\b", re.I)
_PAST = {"sustained": "sustain", "denied": "deny", "dismissed": "dismiss", "granted": "grant",
         "modified": "modify", "affirmed": "affirm", "withdrawn": "withdraw"}
_PAST_RE = re.compile(r"\b(" + "|".join(_PAST) + r")\b", re.I)
_PART_RE = re.compile(r"\bin part\b", re.I)


def classify(text: str) -> str | None:
    """Map decision language to a normalized outcome, or None if no decision phrase is present."""
    t = clean_text(text)
    verbs: set[str] = set()
    for m in _WE_RE.finditer(t):
        # 'We deny the protest in part and dismiss it in part.' -> pick up every verb in the clause.
        clause = t[m.start(): (t.find(".", m.end()) + 1) or len(t)]
        verbs |= {_STEMS[v.lower()] for v in _BARE_RE.findall(clause)}
    for m in _IS_RE.finditer(t):
        # 'The protest is denied in part and dismissed in part.'
        clause = t[m.start(): (t.find(".", m.end()) + 1) or len(t)]
        verbs |= {_PAST[v.lower()] for v in _PAST_RE.findall(clause)}
    if not verbs:
        return None
    partial = bool(_PART_RE.search(t))
    if "sustain" in verbs:
        return "SUSTAINED_IN_PART" if (partial or verbs & {"deny", "dismiss"}) else "SUSTAINED"
    if "grant" in verbs:
        return "GRANTED_IN_PART" if (partial or verbs & {"deny", "dismiss"}) else "GRANTED"
    if {"deny", "dismiss"} <= verbs:
        return "DENIED_IN_PART_DISMISSED_IN_PART"
    if "deny" in verbs:
        return "DENIED"
    if "dismiss" in verbs:
        return "DISMISSED"
    if "modify" in verbs:
        return "MODIFIED"
    if "affirm" in verbs:
        return "AFFIRMED"
    if "withdraw" in verbs:
        return "WITHDRAWN"
    return None


def _sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?])\s+", clean_text(text)) if s]


def resolve(
    listing_status: str | None = None,
    highlights: str | None = None,
    closing: list[str] | None = None,
    digest: str | None = None,
) -> tuple[str, str | None]:
    """Fallback chain: listing status line -> last sentences of Highlights -> closing paragraphs
    (searched from the end) -> digest. Returns (outcome, raw_sentence)."""
    if listing_status and (o := classify(listing_status)):
        return o, clean_text(listing_status)
    if highlights:
        for s in reversed(_sentences(highlights)[-3:]):
            if o := classify(s):
                return o, s
    for para in reversed(closing or []):
        for s in reversed(_sentences(para)):
            if o := classify(s):
                return o, s
    if digest and (o := classify(digest)):
        return o, clean_text(digest)[:500]
    return "UNKNOWN", None
