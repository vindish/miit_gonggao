"""Download attachment files referenced by article pages."""

from __future__ import annotations

import hashlib
import logging
import re
from pathlib import Path

import requests

from .config import DOCS_DIR
from .http import fetch

log = logging.getLogger(__name__)


def sanitize_filename(name: str) -> str:
    """Make a name safe to use as a filename on Windows + Linux."""
    name = re.sub(r"\.(doc|docx|wps|pdf|xls|xlsx|rtf|zip|rar|7z)$", "", name, flags=re.I)
    name = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", name)
    name = name.strip(" ._")
    if len(name) > 80:
        name = name[:80]
    return name


def local_filename(article_id: str, display_name: str, extension: str) -> str:
    safe = sanitize_filename(display_name) or "attachment"
    return f"{article_id}__{safe}{extension}"


def download_attachment(
    session: requests.Session,
    article_id: str,
    article_url: str,
    url: str,
    display_name: str,
    extension: str,
) -> tuple[Path, int, str]:
    """Download an attachment if missing. Returns (path, size, sha256)."""
    fname = local_filename(article_id, display_name, extension)
    path = DOCS_DIR / fname

    if path.exists() and path.stat().st_size > 0:
        size, digest = _stat(path)
        return path, size, digest

    resp = fetch(session, url, referer=article_url, binary=True)
    path.write_bytes(resp.content)
    size, digest = _stat(path)
    return path, size, digest


def _stat(path: Path) -> tuple[int, str]:
    data = path.read_bytes()
    return len(data), hashlib.sha256(data).hexdigest()
