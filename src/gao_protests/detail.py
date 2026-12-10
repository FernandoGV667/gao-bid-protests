"""Parse a /products/b-... decision page: header metadata, Highlights, PDF link, full HTML body."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from .config import BASE_URL
from .util import b_numbers_in, clean_text, parse_long_date


@dataclass
class DetailPage:
    title: str = ""
    file_numbers: list[str] = field(default_factory=list)
    decision_date: dt.date | None = None
    highlights: str = ""
    pdf_url: str | None = None
    body_html: str | None = None  # inner HTML of the full-decision block, if present


def _title(soup: BeautifulSoup) -> str:
    for sel in ('meta[name="twitter:title"]', 'meta[property="og:site_name"]'):
        el = soup.select_one(sel)
        if el and el.get("content"):
            return clean_text(el["content"])
    t = soup.title.get_text() if soup.title else ""
    return clean_text(t.split("|")[0])


def parse_detail(html: str) -> DetailPage:
    soup = BeautifulSoup(html, "lxml")
    page = DetailPage(title=_title(soup))

    header = soup.select_one(".block-post-title-info .block-content")
    if header is not None:
        text = clean_text(header.get_text(" "))
        page.file_numbers = b_numbers_in(text)
        page.decision_date = parse_long_date(text)

    hl = soup.select_one(".field--name-product-highlights-custom")
    if hl is not None:
        for h in hl.select("h2, h3, .field__label"):
            h.decompose()
        page.highlights = clean_text(hl.get_text(" "))
        if page.highlights.lower().startswith("highlights "):
            page.highlights = page.highlights[len("highlights "):]

    for a in soup.select('.field--name-field-full-reports a[href], a[href*="/assets/"]'):
        href = a.get("href", "")
        if href.lower().split("?")[0].endswith(".pdf"):
            page.pdf_url = urljoin(BASE_URL, href)
            break

    body = soup.select_one(".field--name-field-html-block .field__item") or soup.select_one(
        ".field--name-field-html-block"
    )
    if body is not None and len(clean_text(body.get_text(" "))) > 200:
        page.body_html = body.decode_contents()
        if page.decision_date is None:
            date_p = body.find("p", class_=lambda c: c and c.startswith("date"))
            page.decision_date = parse_long_date(date_p.get_text(" ") if date_p else None)
        if not page.file_numbers:
            file_p = body.find("p", class_="file")
            page.file_numbers = b_numbers_in(file_p.get_text(" ")) if file_p else []
    return page
