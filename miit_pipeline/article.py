"""Fetch article pages and extract their text body and attachment links."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from .config import ARTICLES_DIR, BASE, SITE
from .http import fetch, normalize_url

log = logging.getLogger(__name__)


@dataclass
class AttachmentRef:
    url: str           # absolute, host-normalized URL
    display_name: str  # link text from the article page
    extension: str     # lowercase, with leading dot


@dataclass
class ParsedArticle:
    title: str | None
    publish_date: str | None
    source: str | None
    body_text: str
    attachments: list[AttachmentRef]


def article_path(article_id: str) -> Path:
    return ARTICLES_DIR / f"{article_id}.html"


def fetch_article(session: requests.Session, article_id: str, url: str) -> Path:
    """Download an article page and persist it to disk. Idempotent."""
    target = article_path(article_id)
    if target.exists() and target.stat().st_size > 0:
        return target
    resp = fetch(session, url, referer=SITE.listing_url)
    target.write_text(resp.text, encoding="utf-8")
    return target


def parse_article(html: str) -> ParsedArticle:
    """Extract title, body text, and attachment refs from an article page."""
    soup = BeautifulSoup(html, "lxml")

    title_el = soup.select_one("#con_title")
    title = title_el.get_text(strip=True) if title_el else None

    time_el = soup.select_one("#con_time")
    publish_date = time_el.get_text(strip=True) if time_el else None

    source_meta = soup.find("meta", attrs={"name": "ContentSource"})
    source = source_meta["content"].strip() if source_meta and source_meta.get("content") else None

    content = soup.select_one("#con_con") or soup.select_one(".ccontent") or soup
    body_text = content.get_text(separator="\n", strip=True)

    seen: set[str] = set()
    attachments: list[AttachmentRef] = []
    for a in content.find_all("a", href=True):
        href = a["href"].strip()
        ext = Path(href).suffix.lower()
        if ext not in SITE.attachment_extensions:
            continue
        absolute = normalize_url(urljoin(BASE, href))
        if absolute in seen:
            continue
        seen.add(absolute)
        display = a.get_text(strip=True) or Path(href).name
        attachments.append(AttachmentRef(url=absolute, display_name=display, extension=ext))

    return ParsedArticle(
        title=title,
        publish_date=publish_date,
        source=source,
        body_text=body_text,
        attachments=attachments,
    )
