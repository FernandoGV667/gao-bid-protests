"""Decision metadata: agency, protester, solicitation number, normalized FAR/DFARS/4 C.F.R. citations."""

from __future__ import annotations

import re

from .structure import ParsedDecision
from .util import clean_text, strip_title_suffix

_ACRONYM_TAIL = re.compile(r"\s*\([A-Z][A-Za-z&.\-]{1,12}\)\s*$")
_ISSUED_BY = re.compile(r"\bissued by (?:the )?(.+?)(?:,|;| for | to | under | on |\.(?:\s|$))", re.I)


def _tidy_agency(s: str) -> str:
    s = clean_text(s).strip(" ,;.")
    s = re.sub(r"^(?:and|the)\s+", "", s, flags=re.I)
    s = _ACRONYM_TAIL.sub("", s)
    return s.strip(" ,;")


def extract_agency(parsed: ParsedDecision) -> str | None:
    for line in parsed.counsel_lines:
        # The agency line can run into the next sentence when the source has no line break.
        m = re.search(r"^(.*?),?\s+for the agenc(?:y|ies)\b", line, re.I)
        if not m:
            continue
        s = re.split(r"\bfor the (?:protester|intervenor)s?\b[^.]*\.", m.group(1))[-1]
        if "Esq." in s:
            s = s.rsplit("Esq.", 1)[1]
        else:  # 'Jane Doe, Department of the Army' -> drop leading personal-name segments
            segs = [x.strip() for x in s.split(",")]
            org = [x for x in segs if re.search(
                r"Department|Agency|Administration|Army|Navy|Air Force|Marine|Service|Office|Command|Bureau|"
                r"Commission|Corps|Authority|Institute|Center|Coast Guard|Board|Council", x)]
            s = ", ".join(org) if org else ""
        agency = _tidy_agency(s)
        if agency:
            return agency
    for para in parsed.opening:
        m = _ISSUED_BY.search(para)
        if m:
            return _tidy_agency(m.group(1))
    return None


def extract_protester(parsed: ParsedDecision, title: str | None) -> str | None:
    raw = parsed.matter_of or title
    if not raw:
        return None
    parts = [strip_title_suffix(p) for p in re.split(r";\s*", clean_text(raw)) if p.strip()]
    return "; ".join(dict.fromkeys(p for p in parts if p)) or None


_SOL_RE = re.compile(
    r"(?:request for (?:proposals?|quotations?|quotes|information)|invitation for bids?|solicitation|"
    r"\bRFP|\bRFQ|\bIFB|\bRFI|task order request(?: for proposals?)?|\bTORP)"
    r"(?:\s*\((?:RFP|RFQ|IFB|RFI|TORP|TOR)\))?\s*(?:No\.|Number|number|#)\s*([A-Z0-9][A-Za-z0-9\-_./]{3,}[A-Za-z0-9])",
    re.I,
)


def extract_solicitation(parsed: ParsedDecision) -> str | None:
    candidates = parsed.opening + [p.text for p in parsed.paragraphs[:15]]
    for para in candidates:
        for m in _SOL_RE.finditer(para):
            sol = m.group(1)
            if any(c.isdigit() for c in sol):
                return sol
    return None


_SEC = r"\d{1,3}\.\d{1,4}(?:-\d+)*(?:\([A-Za-z0-9]{1,4}\))*"
_LIST = rf"(?P<list>{_SEC}(?:\s*(?:,|and|&|,\s*and)\s*{_SEC})*)"
_FAR_RE = re.compile(rf"\b(?:FAR|Federal Acquisition Regulation)\s*(?:§§?|sections?|clauses?)?\s*{_LIST}")
_FAR_PART_RE = re.compile(r"\bFAR\s+(part|subpart)\s+(\d{1,2}(?:\.\d{1,3})?)\b", re.I)
_DFARS_RE = re.compile(
    rf"\b(?:DFARS|Defense Federal Acquisition Regulation Supplement)\s*(?:§§?|sections?|clauses?)?\s*{_LIST}"
)
_CFR48_RE = re.compile(rf"\b48\s*C\.?\s?F\.?\s?R\.?\s*(?:§§?|sections?)?\s*{_LIST}")
_CFR4_RE = re.compile(rf"\b4\s*C\.?\s?F\.?\s?R\.?\s*(?:§§?|sections?)?\s*{_LIST}")
_ONE = re.compile(_SEC)


def extract_citations(text: str) -> list[str]:
    t = clean_text(text)
    found: set[str] = set()
    for m in _FAR_RE.finditer(t):
        found.update(f"FAR {s}" for s in _ONE.findall(m.group("list")))
    for m in _FAR_PART_RE.finditer(t):
        found.add(f"FAR {m.group(1).lower()} {m.group(2)}")
    for m in _DFARS_RE.finditer(t):
        found.update(f"DFARS {s}" for s in _ONE.findall(m.group("list")))
    for m in _CFR48_RE.finditer(t):
        for s in _ONE.findall(m.group("list")):
            part = int(s.split(".", 1)[0])
            if part < 100:
                found.add(f"FAR {s}")
            elif 200 <= part < 300:
                found.add(f"DFARS {s}")
            else:
                found.add(f"48 C.F.R. § {s}")
    for m in _CFR4_RE.finditer(t):
        found.update(f"4 C.F.R. § {s}" for s in _ONE.findall(m.group("list")) if s.startswith("21."))
    return sorted(found)
