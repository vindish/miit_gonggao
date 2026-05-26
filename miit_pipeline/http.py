"""HTTP session with simple retry/backoff and host normalization."""

from __future__ import annotations

import logging
import time
from urllib.parse import urlsplit, urlunsplit

import requests

from .config import ALT_HOSTS, settings

log = logging.getLogger(__name__)


def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update(
        {
            "User-Agent": settings.user_agent,
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
    )
    return s


def normalize_url(url: str) -> str:
    """Rewrite hosts that block direct download to the public mirror."""
    parts = urlsplit(url)
    if parts.netloc in ALT_HOSTS:
        parts = parts._replace(netloc=ALT_HOSTS[parts.netloc])
        return urlunsplit(parts)
    return url


def fetch(
    session: requests.Session,
    url: str,
    *,
    params: dict | None = None,
    referer: str | None = None,
    binary: bool = False,
) -> requests.Response:
    """GET with retry. Returns the Response on HTTP 200, raises otherwise."""
    last_exc: Exception | None = None
    headers = {"Referer": referer} if referer else None
    target = normalize_url(url)

    for attempt in range(1, settings.retry_count + 1):
        try:
            r = session.get(
                target,
                params=params,
                headers=headers,
                timeout=settings.request_timeout,
            )
            if r.status_code == 200:
                if not binary:
                    r.encoding = r.apparent_encoding or "utf-8"
                return r
            log.warning("HTTP %s for %s (attempt %s)", r.status_code, target, attempt)
        except requests.RequestException as exc:
            last_exc = exc
            log.warning("request error %s for %s (attempt %s)", exc, target, attempt)
        time.sleep(settings.retry_backoff * attempt)

    raise RuntimeError(f"failed to fetch {target}: {last_exc}")


def polite_sleep() -> None:
    time.sleep(settings.request_delay)
