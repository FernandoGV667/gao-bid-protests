"""Source-independent section assignment. HTML, PDF and plain-text front-ends produce Blocks; this
module turns them into a ParsedDecision with sections, subsections, footnotes and header fields."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .util import b_numbers_in, clean_text, parse_long_date

SECTIONS = ("HEADER_METADATA", "DIGEST", "BACKGROUND", "DISCUSSION", "DECISION")

_MAJOR = {
    "DIGEST": "DIGEST",
    "DECISION": "BACKGROUND",  # the untitled intro after the DECISION heading is background
    "BACKGROUND": "BACKGROUND",
    "FACTS": "BACKGROUND",
    "DISCUSSION": "DISCUSSION",
    "ANALYSIS": "DISCUSSION",
    "RECOMMENDATION": "DECISION",
    "RECOMMENDATIONS": "DECISION",
    "CONCLUSION": "DECISION",
    "CONCLUSION AND RECOMMENDATION": "DECISION",
    "CONCLUSION AND RECOMMENDATIONS": "DECISION",
}
_CLOSING_RE = re.compile(
    r"^(?:the|accordingly,? the|therefore,? the|as a result,? the)\s+(?:protests?|requests?|claims?|"
    r"supplemental protests?|request for reconsideration)\b.{0,160}?\b(?:is|are)\s+"
    r"(?:therefore\s+)?(?:sustained|denied|dismissed|granted|modified|affirmed)|^we\s+(?:therefore\s+)?"
    r"(?:sustain|deny|dismiss|grant|affirm|modify)\b.{0,120}\.$",
    re.I,
)
_SIGNATURE_RE = re.compile(r"\b(General Counsel|Comptroller General)\b")


@dataclass
class Block:
    text: str
    hint: str | None = None  # 'heading' | 'subheading' | 'header' | None
    footnote_refs: list[int] = field(default_factory=list)
    page_start: int | None = None
    page_end: int | None = None


@dataclass
class Paragraph:
    text: str
    section: str
    subsection: str | None
    footnote_refs: list[int]
    page_start: int | None = None
    page_end: int | None = None


@dataclass
class ParsedDecision:
    paragraphs: list[Paragraph] = field(default_factory=list)
    footnotes: dict[int, str] = field(default_factory=dict)
    matter_of: str | None = None
    file_numbers: list[str] = field(default_factory=list)
    decision_date: object | None = None
    counsel_lines: list[str] = field(default_factory=list)
    digest: str = ""
    opening: list[str] = field(default_factory=list)  # first body paragraphs after DECISION
    closing: list[str] = field(default_factory=list)  # DECISION-section paragraphs (outcome fallback)

    def full_text(self) -> str:
        return "\n".join(p.text for p in self.paragraphs) + "\n" + "\n".join(self.footnotes.values())


def is_major_heading(text: str) -> str | None:
    """All-caps section names, or title-case ones ('Background', seen in real decisions). A title-case
    'Decision' is the letterhead title in the header block, never the DECISION section heading."""
    t = clean_text(text).rstrip(":").strip()
    if not t or len(t) > 40:
        return None
    if t.upper() == t:
        return _MAJOR.get(t)
    if t.upper() == "DECISION":
        return None
    return _MAJOR.get(t.upper()) if t[:1].isupper() else None


def looks_like_heading(text: str) -> bool:
    t = clean_text(text)
    return bool(t) and len(t) <= 40 and t.upper() == t and any(c.isalpha() for c in t) and not t.endswith(".")


def looks_like_subheading(text: str) -> bool:
    t = clean_text(text)
    if not t or len(t) > 120 or t.endswith((".", ";", ",")) and not re.match(r"^[IVX\d]+\.$|^[A-Z]\.$", t):
        return False
    return len(t.split()) <= 14 and not _SIGNATURE_RE.search(t)


def text_to_blocks(text: str) -> list[Block]:
    """Plain-text front-end (JSONL `text` imports): paragraphs split on blank lines (or single newlines
    if there are none); all-caps short lines are headings."""
    raw = text.replace("\r\n", "\n")
    parts = re.split(r"\n\s*\n", raw) if re.search(r"\n\s*\n", raw) else raw.split("\n")
    blocks: list[Block] = []
    for part in parts:
        t = clean_text(part)
        if not t:
            continue
        refs = [int(n) for n in re.findall(r"\[(\d{1,3})\]", t)]
        hint = "heading" if looks_like_heading(t) else None
        blocks.append(Block(t, hint=hint, footnote_refs=refs))
    return blocks


_HEADER_FIELD_RE =re.compile(r"^(Matter of|File|Date)\s*:\s*(.*)$", re.I)


def assign_sections(blocks: list[Block], footnotes: dict[int, str] | None = None) -> ParsedDecision:
    out = ParsedDecision(footnotes=dict(footnotes or {}))
    has_body_marker = any(is_major_heading(b.text) in ("DIGEST", "BACKGROUND") or
                          clean_text(b.text).upper() == "DECISION" for b in blocks)
    section = "HEADER_METADATA" if has_body_marker else "DISCUSSION"
    subsection: str | None = None
    seen_decision_heading = False
    digest_parts: list[str] = []
    n = len(blocks)

    for i, b in enumerate(blocks):
        text = clean_text(b.text)
        if not text:
            continue

        # Header fields can appear anywhere before the body starts.
        if section == "HEADER_METADATA":
            m = _HEADER_FIELD_RE.match(text)
            if m:
                key, val = m.group(1).lower(), m.group(2).strip()
                if key == "matter of":
                    out.matter_of = val
                elif key == "file":
                    out.file_numbers = b_numbers_in(val)
                elif key == "date":
                    out.decision_date = parse_long_date(val)
            elif text.endswith("for the agency.") or ", for the " in text:
                out.counsel_lines.append(text)

        major = is_major_heading(text) if b.hint in (None, "heading", "subheading") else None
        if major is not None:
            if text.upper().rstrip(":") == "DECISION":
                seen_decision_heading = True
            section, subsection = major, None
            continue
        if b.hint == "heading" and looks_like_heading(text) and section != "HEADER_METADATA":
            # Unrecognized all-caps heading (e.g. 'PROTEST ISSUES'): treat as a subsection.
            subsection = text  # keep entity casing, e.g. 'GDOS'
            continue

        # Closing line / signature near the end flips into DECISION.
        if section not in ("HEADER_METADATA", "DIGEST") and i >= n - 8 and (
            _CLOSING_RE.search(text) or _SIGNATURE_RE.search(text)
        ):
            if section != "DECISION":
                section, subsection = "DECISION", None

        if b.hint == "subheading" and section not in ("HEADER_METADATA", "DIGEST"):
            subsection = text.rstrip(":")
            continue

        para = Paragraph(text, section, subsection, list(b.footnote_refs), b.page_start, b.page_end)
        out.paragraphs.append(para)
        if section == "DIGEST":
            digest_parts.append(text)
        elif section == "DECISION":
            out.closing.append(text)
        elif section in ("BACKGROUND", "DISCUSSION") and len(out.opening) < 3 and (
            seen_decision_heading or not has_body_marker
        ):
            out.opening.append(text)

    out.digest = " ".join(digest_parts)
    return out
