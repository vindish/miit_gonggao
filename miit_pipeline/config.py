"""Project configuration.

The two MIIT columns use the same jpaas listing API and the same article
template.  The scraper therefore treats a column as data: a :class:`SiteProfile`
selects URLs, API params, output folders, and title classification rules.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=False)


# ---------------------------------------------------------------------------
# Site profiles
# ---------------------------------------------------------------------------

BASE = "https://www.miit.gov.cn"
LISTING_API_PATH = "/api-gateway/jpaas-publish-server/front/page/build/unit"
COMMON_LISTING_PARAMS = {
    "parseType": "buildstatic",
    "webId": "8d828e408d90447786ddbe128d495e9e",
    "tplSetId": "209741b2109044b5b7695700b2bec37e",
    "pageType": "column",
    "editType": "null",
}

PAGE_SIZE = 24

# Some article HTML links go through a separate inspection-system subdomain
# that 403s direct downloads. The same files are served from the main host.
ALT_HOSTS = {"jyhwzhq.miit.gov.cn": "www.miit.gov.cn"}

@dataclass(frozen=True)
class SiteProfile:
    key: str
    label: str
    listing_path: str
    listing_params: Mapping[str, str]
    interesting_title_re: re.Pattern[str]
    attachment_extensions: tuple[str, ...] = (
        ".doc", ".docx", ".wps", ".pdf", ".xls", ".xlsx", ".rtf",
    )

    @property
    def listing_url(self) -> str:
        return f"{BASE}{self.listing_path}"

    @property
    def listing_api(self) -> str:
        return f"{BASE}{LISTING_API_PATH}"


SITE_PROFILES: dict[str, SiteProfile] = {
    "gonggao": SiteProfile(
        key="gonggao",
        label="政策文件-文件发布-公告",
        listing_path="/zwgk/zcwj/wjfb/gg/index.html",
        listing_params={
            **COMMON_LISTING_PARAMS,
            "tagId": "右侧内容",
            "pageId": "cd969bf2ce7e4dd9a90f35e667f22255",
        },
        interesting_title_re=re.compile(
            r"(道路机动车辆生产企业及产品|车辆生产企业及产品).{0,30}"
            r"第\s*[一二三四五六七八九十百零〇\d]+\s*批"
        ),
    ),
    "zbys": SiteProfile(
        key="zbys",
        label="装备工业一司-文件发布",
        listing_path="/jgsj/zbys/wjfb/index.html",
        listing_params={
            **COMMON_LISTING_PARAMS,
            "tagId": "当前栏目_list",
            "pageId": "28ac65269a12494f81b5a832bce5f51c",
        },
        interesting_title_re=re.compile(r".+"),
        attachment_extensions=(
            ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
            ".zip", ".rar", ".7z", ".tar", ".gz", ".txt", ".csv", ".wps",
            ".et", ".rtf",
        ),
    ),
}


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parent.parent


def _site_from_env() -> SiteProfile:
    key = os.environ.get("MIIT_SITE", "gonggao").strip().lower()
    if key not in SITE_PROFILES:
        valid = ", ".join(sorted(SITE_PROFILES))
        raise ValueError(f"unknown MIIT_SITE={key!r}; valid values: {valid}")
    return SITE_PROFILES[key]


SITE = _site_from_env()
LISTING_URL = SITE.listing_url
LISTING_API = SITE.listing_api
LISTING_BASE_PARAMS = dict(SITE.listing_params)
VEHICLE_TITLE_RE = SITE.interesting_title_re
ATTACH_EXT = SITE.attachment_extensions

DATA_ROOT = ROOT / "data"
DATA_DIR = DATA_ROOT / SITE.key
LISTINGS_DIR = DATA_DIR / "listings"
ARTICLES_DIR = DATA_DIR / "articles"
DOCS_DIR = DATA_DIR / "docs"
MARKDOWN_DIR = DATA_DIR / "markdown"
LOG_DIR = DATA_DIR / "logs"
DB_PATH = DATA_DIR / "miit.sqlite"


def ensure_dirs() -> None:
    for d in (DATA_ROOT, DATA_DIR, LISTINGS_DIR, ARTICLES_DIR, DOCS_DIR, MARKDOWN_DIR, LOG_DIR):
        d.mkdir(parents=True, exist_ok=True)


ensure_dirs()


# ---------------------------------------------------------------------------
# Runtime settings
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Settings:
    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
    request_delay: float = 0.6
    request_timeout: int = 30
    retry_count: int = 3
    retry_backoff: float = 2.0

    # Updater stops walking the listing once it sees this many consecutive
    # known announcements. Defaults to one full page so a normal update
    # finishes after a single API call when nothing has changed.
    early_stop_streak: int = PAGE_SIZE

    # Hard ceiling for an incremental update. The listing has ~41 pages today;
    # if we somehow still haven't found a known entry by here, something is
    # wrong and we should bail out instead of crawling forever.
    max_pages: int = 60

    # Path to LibreOffice. Set MIIT_SOFFICE env var to override.
    soffice_path: str | None = os.environ.get(
        "MIIT_SOFFICE"
    ) or shutil.which("soffice")


settings = Settings()


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

LOG_FILE = LOG_DIR / "miit.log"


def configure_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    fmt = "%(asctime)s %(levelname)s %(name)s | %(message)s"
    handlers: list[logging.Handler] = [
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(),
    ]
    logging.basicConfig(level=level, format=fmt, handlers=handlers, force=True)
