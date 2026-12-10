"""Small shared helpers: B-number normalization, date parsing, text cleanup."""

from __future__ import annotations

import datetime as dt
import re
import unicodedata

_DASHES = dict.fromkeys(map(ord, "‐‑‒–—−"), "-")
B_NUMBER_RE = re.compile(r"\bB[-‐‑‒– ]?(\d{6})((?:\.\d+)*)", re.I)


def clean_text(s: str | None) -> str:
    """NFKC, unify dashes, collapse whitespace (incl. nbsp)."""
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", s).translate(_DASHES)
    return re.sub(r"\s+", " ", s).strip()


def b_numbers_in(s: str) -> list[str]:
    """All B-numbers in a string, canonical form 'B-424763.2', in order, de-duplicated."""
    out: list[str] = []
    for m in B_NUMBER_RE.finditer(s.translate(_DASHES)):
        b = f"B-{m.group(1)}{m.group(2)}"
        if b not in out:
            out.append(b)
    return out


def canonical_b_number(s: str) -> str | None:
    found = b_numbers_in(s)
    return found[0] if found else None


def b_number_from_slug(url_or_slug: str) -> list[str]:
    """'/products/b-424763%2Cb-424763.2' -> ['B-424763', 'B-424763.2']."""
    from urllib.parse import unquote

    return b_numbers_in(unquote(url_or_slug))


_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}


def parse_long_date(s: str | None) -> dt.date | None:
    """'November 25, 2026' / 'Nov 25, 2026' / 'Nov. 25, 2026' -> date."""
    if not s:
        return None
    m = re.search(r"([A-Za-z]{3,9})\.?\s+(\d{1,2}),\s*(\d{4})", clean_text(s))
    if not m or m.group(1)[:3].lower() not in _MONTHS:
        return None
    try:
        return dt.date(int(m.group(3)), _MONTHS[m.group(1)[:3].lower()], int(m.group(2)))
    except ValueError:
        return None


def parse_month_day(s: str, today: dt.date) -> dt.date | None:
    """Listing dates have no year ('Dec 04'). Pick the year that puts the date on or before today
    (with a 7-day grace for clock skew), handling the Dec->Jan rollover."""
    m = re.search(r"([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2})", clean_text(s))
    if not m or m.group(1).lower() not in _MONTHS:
        return None
    month, day = _MONTHS[m.group(1).lower()], int(m.group(2))
    for year in (today.year, today.year - 1):
        try:
            d = dt.date(year, month, day)
        except ValueError:
            continue
        if d <= today + dt.timedelta(days=7):
            return d
    return None


def decision_type_from_title(title: str) -> str:
    t = clean_text(title)
    if "--" not in t:
        return "PROTEST"
    suffix = t.rsplit("--", 1)[1].strip().lower()
    table = {
        "costs": "COSTS",
        "reconsideration": "RECONSIDERATION",
        "protest and reconsideration": "PROTEST_AND_RECONSIDERATION",
        "advisory opinion": "ADVISORY_OPINION",
        "entitlement": "ENTITLEMENT",
        "protest and costs": "PROTEST_AND_COSTS",
    }
    if suffix in table:
        return table[suffix]
    if "reconsideration" in suffix:
        return "RECONSIDERATION"
    if "cost" in suffix:
        return "COSTS"
    return re.sub(r"[^A-Z0-9]+", "_", suffix.upper()).strip("_")[:32] or "PROTEST"


def strip_title_suffix(title: str) -> str:
    t = clean_text(title)
    return t.split("--", 1)[0].strip() if "--" in t else t
