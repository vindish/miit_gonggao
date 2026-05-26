"""Fetch and parse listing pages from the 公告 column."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from .config import BASE, LISTINGS_DIR, PAGE_SIZE, SITE
from .http import fetch

log = logging.getLogger(__name__)


@dataclass
class ListingRow:
    """A single row from the listing page."""

    article_id: str
    title: str
    url: str          # absolute URL to the article page
    publish_date: str  # YYYY-MM-DD as shown in the listing
    listing_page: int
    is_vehicle_catalog: bool


# ---------------------------------------------------------------------------
# API access
# ---------------------------------------------------------------------------


def fetch_listing_page(session: requests.Session, page: int) -> tuple[str, dict]:
    """Return (html_fragment, raw_payload) for one listing page."""
    params = dict(SITE.listing_params)
    params["paramJson"] = json.dumps({"pageNo": page, "pageSize": PAGE_SIZE})
    resp = fetch(session, SITE.listing_api, params=params, referer=SITE.listing_url)
    payload = resp.json()
    if not payload.get("success"):
        raise RuntimeError(f"listing page {page} returned: {payload}")
    return payload.get("data", {}).get("html", ""), payload


def save_listing(html: str, page: int) -> Path:
    out = LISTINGS_DIR / f"page_{page:02d}.html"
    out.write_text(html, encoding="utf-8")
    return out


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def parse_listing(html: str, page: int) -> list[ListingRow]:
    """Pull every row from a listing HTML fragment."""
    soup = BeautifulSoup(html, "lxml")
    rows: list[ListingRow] = []

    for li in soup.select("ul li"):
        a = li.find("a", class_="fl")
        if not a or not a.get("href"):
            continue
        href = a["href"].strip()
        title = (a.get("title") or a.get_text(strip=True)).strip()
        date_text = _extract_date(li)
        absolute = urljoin(BASE, href)

        rows.append(
            ListingRow(
                article_id=_extract_article_id(href),
                title=title,
                url=absolute,
                publish_date=date_text,
                listing_page=page,
                is_vehicle_catalog=bool(SITE.interesting_title_re.search(title)),
            )
        )
    return rows


def parse_total_count(html: str) -> int | None:
    """Read the 'count' attribute on the .pagination div, if present."""
    soup = BeautifulSoup(html, "lxml")
    pag = soup.select_one(".pagination")
    if not pag:
        return None
    val = pag.get("count")
    return int(val) if val and val.isdigit() else None


def _extract_date(li) -> str:
    span = li.find("span", class_="fr")
    if not span:
        return ""
    # The 解读 marker hides inside a <font> element; drop it before reading.
    for f in span.find_all("font"):
        f.extract()
    return span.get_text(strip=True)


def _extract_article_id(href: str) -> str:
    m = re.search(r"art_([0-9a-f]+)\.html", href)
    if m:
        return m.group(1)
    return Path(href).stem
