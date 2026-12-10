"""Parse /legal/bid-protests/recent (a fixed 8-item Drupal view; no pager, `?page=` is ignored)."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from .config import BASE_URL
from .util import b_number_from_slug, b_numbers_in, clean_text, parse_month_day


@dataclass
class ListingItem:
    b_number: str
    file_numbers: list[str]
    title: str
    release_date: dt.date | None
    status_text: str
    detail_url: str


def parse_recent(html: str, today: dt.date) -> list[ListingItem]:
    soup = BeautifulSoup(html, "lxml")
    items: list[ListingItem] = []
    for art in soup.select("main .views-row article.node--type-product"):
        link = art.select_one("h3 a[href]")
        if link is None:
            continue
        href = link["href"]
        number_text = clean_text(art.select_one(".product-teaser-home-product-number").get_text(" ")
                                 if art.select_one(".product-teaser-home-product-number") else "")
        numbers = b_numbers_in(number_text) or b_number_from_slug(href)
        if not numbers:
            continue
        date_el = art.select_one(".product-teaser-home-date")
        status_el = art.select_one(".product-teaser-home-status")
        items.append(
            ListingItem(
                b_number=numbers[0],
                file_numbers=numbers,
                title=clean_text(art.get("aria-label") or link.get_text(" ")),
                release_date=parse_month_day(date_el.get_text(" "), today) if date_el else None,
                status_text=clean_text(status_el.get_text(" ")) if status_el else "",
                detail_url=urljoin(BASE_URL, href),
            )
        )
    return items
