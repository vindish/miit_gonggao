"""Project-wide reconciliation and summary report.

Walks ``data/listings/*.html`` and ``data/articles/*.html`` directly so the
report doesn't depend on the DB being already populated, and cross-checks
the on-disk inventory against the SQLite catalog.

The report covers the three folders the user asked about:

  data/listings/  -> how many pages, how many entries per page
  data/articles/  -> how many article pages saved, total attachment refs
  data/docs/      -> how many physical attachment files, sizes, formats

Plus extended fields parsed from titles and bodies:

  - announcement publish year
  - vehicle-catalog batch number
  - document number 'YYYY年第N号'

Output:
  - a printed multi-section summary
  - a JSON file at data/report.json with the same data, machine-readable
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from . import db as dbmod
from . import parsing as parsing_mod
from .config import (
    ARTICLES_DIR,
    BASE,
    DATA_DIR,
    DOCS_DIR,
    LISTINGS_DIR,
    MARKDOWN_DIR,
    SITE,
)


# ---------------------------------------------------------------------------
# Disk inventory
# ---------------------------------------------------------------------------


@dataclass
class ListingPage:
    page: int
    file: Path
    article_count: int


@dataclass
class ArticleRef:
    """One announcement as discovered in a listing page."""

    article_id: str
    title: str
    url: str
    publish_date: str
    listing_page: int
    is_vehicle_catalog: bool


@dataclass
class ArticleAttachment:
    article_id: str
    article_title: str
    article_is_vehicle_catalog: bool
    url: str
    display_name: str
    extension: str
    local_match: Path | None  # the on-disk file we matched, if any


@dataclass
class DiskInventory:
    """Everything we can learn by walking data/ without touching the network."""

    pages: list[ListingPage] = field(default_factory=list)
    listing_articles: dict[str, ArticleRef] = field(default_factory=dict)
    article_files: list[Path] = field(default_factory=list)
    parsed_attachments: list[ArticleAttachment] = field(default_factory=list)
    docs_files: list[Path] = field(default_factory=list)
    markdown_files: list[Path] = field(default_factory=list)


_LISTING_ROW_RE = re.compile(r"art_([0-9a-f]+)\.html")
_ATTACH_EXT = SITE.attachment_extensions

# Tracks which on-disk files the matcher has already claimed during a single
# collect_disk() pass, so an article with three .doc attachments doesn't have
# all three rows pointing at the same physical file.
_CLAIMED_FILES: set[Path] = set()


def collect_disk() -> DiskInventory:
    inv = DiskInventory()
    _CLAIMED_FILES.clear()

    # listings
    for p in sorted(LISTINGS_DIR.glob("page_*.html")):
        page_no = int(p.stem.split("_")[1])
        rows = _parse_listing_rows(p, page_no)
        inv.pages.append(ListingPage(page=page_no, file=p, article_count=len(rows)))
        for r in rows:
            inv.listing_articles.setdefault(r.article_id, r)

    # articles + attachment refs from each saved article HTML
    inv.article_files = sorted(ARTICLES_DIR.glob("*.html"))
    for art in inv.article_files:
        inv.parsed_attachments.extend(
            _parse_article_attachments(art, inv.listing_articles)
        )

    # docs
    inv.docs_files = sorted(p for p in DOCS_DIR.iterdir() if p.is_file())

    # markdown
    if MARKDOWN_DIR.exists():
        inv.markdown_files = sorted(p for p in MARKDOWN_DIR.iterdir() if p.suffix == ".md")

    return inv


def _parse_listing_rows(path: Path, page_no: int) -> list[ArticleRef]:
    soup = BeautifulSoup(path.read_text(encoding="utf-8"), "lxml")
    rows: list[ArticleRef] = []
    for li in soup.select("ul li"):
        a = li.find("a", class_="fl")
        if not a or not a.get("href"):
            continue
        href = a["href"].strip()
        m = _LISTING_ROW_RE.search(href)
        article_id = m.group(1) if m else Path(href).stem
        title = (a.get("title") or a.get_text(strip=True)).strip()
        date_span = li.find("span", class_="fr")
        if date_span:
            for f in date_span.find_all("font"):
                f.extract()
            date_text = date_span.get_text(strip=True)
        else:
            date_text = ""
        rows.append(
            ArticleRef(
                article_id=article_id,
                title=title,
                url=urljoin(BASE, href),
                publish_date=date_text,
                listing_page=page_no,
                is_vehicle_catalog=bool(SITE.interesting_title_re.search(title)),
            )
        )
    return rows


def _parse_article_attachments(
    path: Path, listing_articles: dict[str, ArticleRef]
) -> list[ArticleAttachment]:
    article_id = path.stem
    soup = BeautifulSoup(path.read_text(encoding="utf-8"), "lxml")
    body = soup.find(id="con_con") or soup.select_one(".ccontent") or soup

    ref = listing_articles.get(article_id)
    title = ref.title if ref else (soup.title.get_text(strip=True) if soup.title else "")
    is_vehicle = ref.is_vehicle_catalog if ref else False

    out: list[ArticleAttachment] = []
    seen: set[str] = set()
    for a in body.find_all("a", href=True):
        href = a["href"].strip()
        ext = Path(href).suffix.lower()
        if ext not in _ATTACH_EXT:
            continue
        absolute = urljoin(BASE, href)
        if absolute in seen:
            continue
        seen.add(absolute)
        display = a.get_text(strip=True) or Path(href).name
        local = _find_local_match(article_id, display, ext)
        out.append(
            ArticleAttachment(
                article_id=article_id,
                article_title=title,
                article_is_vehicle_catalog=is_vehicle,
                url=absolute,
                display_name=display,
                extension=ext,
                local_match=local,
            )
        )
    return out


def _find_local_match(article_id: str, display_name: str, extension: str) -> Path | None:
    """Find the on-disk file that matches this declared attachment.

    The downloader names files ``<article_id>__<sanitize(display)><ext>``. We
    try the exact sanitized name first; if that misses (older runs used
    slightly different sanitization), we fall back to any
    ``<article_id>__*<ext>`` not yet claimed by an earlier match.
    """
    from . import attachments as attach_mod

    safe = attach_mod.sanitize_filename(display_name) or "attachment"
    expected = DOCS_DIR / f"{article_id}__{safe}{extension}"
    if expected.exists() and expected not in _CLAIMED_FILES:
        _CLAIMED_FILES.add(expected)
        return expected

    for cand in DOCS_DIR.glob(f"{article_id}__*{extension}"):
        if cand in _CLAIMED_FILES:
            continue
        _CLAIMED_FILES.add(cand)
        return cand
    return None


# ---------------------------------------------------------------------------
# Build the structured report
# ---------------------------------------------------------------------------


def build_report() -> dict[str, Any]:
    inv = collect_disk()

    # Per-page article counts.
    pages = [
        {"page": p.page, "file": p.file.name, "articles": p.article_count}
        for p in inv.pages
    ]

    # Reconciliation: announcements declared by listings vs. saved article HTML.
    listing_ids = set(inv.listing_articles)
    article_ids = {p.stem for p in inv.article_files}

    missing_articles = sorted(listing_ids - article_ids)
    extra_articles = sorted(article_ids - listing_ids)

    # Reconciliation: attachments declared by article pages vs. files on disk.
    declared_attachments = inv.parsed_attachments
    declared_count = len(declared_attachments)
    docs_on_disk = inv.docs_files
    docs_count = len(docs_on_disk)

    matched_files: set[Path] = {
        a.local_match for a in declared_attachments if a.local_match is not None
    }
    unmatched_declared_all = [a for a in declared_attachments if a.local_match is None]
    unmatched_declared_vehicle = [
        a for a in unmatched_declared_all if a.article_is_vehicle_catalog
    ]
    docs_set = set(docs_on_disk)
    orphan_docs = [str(p.relative_to(DATA_DIR)) for p in docs_set - matched_files]

    # Format / size summary.
    ext_count: Counter[str] = Counter()
    ext_bytes: Counter[str] = Counter()
    for p in docs_on_disk:
        ext = p.suffix.lower()
        ext_count[ext] += 1
        ext_bytes[ext] += p.stat().st_size
    formats = [
        {"extension": e, "count": ext_count[e], "bytes": ext_bytes[e]}
        for e in sorted(ext_count, key=lambda e: -ext_count[e])
    ]

    # Vehicle-catalog batch + year breakdowns (best-effort, parsed from titles).
    by_batch: dict[int, dict[str, Any]] = {}
    by_year: Counter[int] = Counter()
    by_doc_year: Counter[int] = Counter()
    by_year_vehicle: Counter[int] = Counter()
    declared_attachments_vehicle = sum(
        1 for a in declared_attachments if a.article_is_vehicle_catalog
    )

    for ref in inv.listing_articles.values():
        py = parsing_mod.publish_year(ref.publish_date)
        if py:
            by_year[py] += 1
            if ref.is_vehicle_catalog:
                by_year_vehicle[py] += 1

        facts = parsing_mod.parse_title(ref.title)
        if facts.doc_year:
            by_doc_year[facts.doc_year] += 1
        if facts.batch_no and ref.is_vehicle_catalog:
            entry = by_batch.setdefault(
                facts.batch_no,
                {
                    "batch_no": facts.batch_no,
                    "title": ref.title,
                    "publish_date": ref.publish_date,
                    "article_id": ref.article_id,
                },
            )
            if ref.publish_date > entry["publish_date"]:
                entry["publish_date"] = ref.publish_date
                entry["title"] = ref.title
                entry["article_id"] = ref.article_id

    vehicle_batches = sorted(by_batch.values(), key=lambda e: e["batch_no"])

    # Detect any gaps in the batch sequence so users know if a batch is missing.
    batch_numbers = [b["batch_no"] for b in vehicle_batches]
    batch_gaps: list[int] = []
    if batch_numbers:
        full_range = set(range(batch_numbers[0], batch_numbers[-1] + 1))
        batch_gaps = sorted(full_range - set(batch_numbers))

    # Markdown coverage (against on-disk attachments).
    md_stems = {m.stem for m in inv.markdown_files}
    md_covered = sum(1 for p in docs_on_disk if p.stem in md_stems)
    md_missing_examples = [
        str(p.relative_to(DATA_DIR))
        for p in docs_on_disk
        if p.stem not in md_stems
    ][:10]

    # DB cross-check.
    db_summary: dict[str, Any] | None = None
    try:
        with dbmod.connect() as db:
            cur = db.cursor()
            db_summary = {
                "announcements": cur.execute("SELECT COUNT(*) FROM announcements").fetchone()[0],
                "vehicle_catalog": cur.execute(
                    "SELECT COUNT(*) FROM announcements WHERE is_vehicle_catalog = 1"
                ).fetchone()[0],
                "attachments": cur.execute("SELECT COUNT(*) FROM attachments").fetchone()[0],
                "extracted_ok": cur.execute(
                    "SELECT COUNT(*) FROM extracted WHERE error IS NULL AND char_count > 0"
                ).fetchone()[0],
                "extract_errors": cur.execute(
                    "SELECT COUNT(*) FROM extracted WHERE error IS NOT NULL"
                ).fetchone()[0],
                "vehicle_catalog_batches": cur.execute(
                    "SELECT COUNT(*) FROM announcements WHERE is_vehicle_catalog=1 AND batch_no IS NOT NULL"
                ).fetchone()[0],
            }
    except sqlite3.DatabaseError:
        db_summary = None

    return {
        "totals": {
            "listing_pages": len(pages),
            "listing_articles_unique": len(listing_ids),
            "vehicle_catalog_articles": sum(
                1 for r in inv.listing_articles.values() if r.is_vehicle_catalog
            ),
            "saved_article_files": len(article_ids),
            "declared_attachments_all": declared_count,
            "declared_attachments_vehicle": declared_attachments_vehicle,
            "downloaded_files": docs_count,
            "matched_attachments": len(matched_files),
            "unmatched_declared_all": len(unmatched_declared_all),
            "unmatched_declared_vehicle": len(unmatched_declared_vehicle),
            "orphan_docs": len(orphan_docs),
            "markdown_files": len(inv.markdown_files),
            "markdown_covered_attachments": md_covered,
        },
        "consistency": {
            "listing_vs_articles": {
                "listing_only": missing_articles[:20],
                "article_only": extra_articles[:20],
                "overlap": len(listing_ids & article_ids),
            },
            "declared_vs_disk": {
                "first_unmatched_declared_all": [
                    {
                        "article_id": a.article_id,
                        "title": a.article_title[:80],
                        "url": a.url,
                        "display_name": a.display_name,
                        "is_vehicle": a.article_is_vehicle_catalog,
                    }
                    for a in unmatched_declared_all[:5]
                ],
                "first_unmatched_declared_vehicle": [
                    {
                        "article_id": a.article_id,
                        "title": a.article_title[:80],
                        "url": a.url,
                        "display_name": a.display_name,
                    }
                    for a in unmatched_declared_vehicle[:10]
                ],
                "first_orphan_docs": orphan_docs[:5],
            },
        },
        "pages": pages,
        "formats": formats,
        "vehicle_catalog_batches": {
            "count": len(vehicle_batches),
            "min_batch": vehicle_batches[0]["batch_no"] if vehicle_batches else None,
            "max_batch": vehicle_batches[-1]["batch_no"] if vehicle_batches else None,
            "batch_gaps": batch_gaps,
            "batches": vehicle_batches,
        },
        "by_publish_year": dict(sorted(by_year.items(), reverse=True)),
        "by_publish_year_vehicle": dict(sorted(by_year_vehicle.items(), reverse=True)),
        "by_doc_year": dict(sorted(by_doc_year.items(), reverse=True)),
        "missing_markdown_examples": md_missing_examples,
        "db_summary": db_summary,
    }


# ---------------------------------------------------------------------------
# Pretty-print
# ---------------------------------------------------------------------------


def format_report(report: dict[str, Any]) -> str:
    lines: list[str] = []
    add = lines.append

    t = report["totals"]
    add("=" * 70)
    add(" MIIT 公告 项目报告 / project report")
    add("=" * 70)
    add("")
    add("[Disk inventory]")
    add(f"  listing pages saved              : {t['listing_pages']}")
    add(f"  unique announcements in listings : {t['listing_articles_unique']}")
    add(f"  vehicle-catalog announcements    : {t['vehicle_catalog_articles']}")
    add(f"  saved article HTML files         : {t['saved_article_files']}")
    add(f"  attachments declared (all)       : {t['declared_attachments_all']}")
    add(f"  attachments declared (vehicle)   : {t['declared_attachments_vehicle']}")
    add(f"  attachment files on disk         : {t['downloaded_files']}")
    add(f"  declared <-> on-disk match       : {t['matched_attachments']}")
    add(f"  declared but no local file (any) : {t['unmatched_declared_all']}")
    add(f"  declared but no local file (veh) : {t['unmatched_declared_vehicle']}")
    add(f"  orphan files (no declaration)    : {t['orphan_docs']}")
    add(f"  markdown files                   : {t['markdown_files']}")
    add(f"  attachments with markdown        : {t['markdown_covered_attachments']}")

    add("")
    add("[Per-listing-page article count]")
    pages = report["pages"]
    page_total = sum(p["articles"] for p in pages)
    for p in pages:
        add(f"  page_{p['page']:02d}.html  -> {p['articles']:>3} articles")
    add(f"  TOTAL                : {page_total} articles across {len(pages)} pages")

    cons = report["consistency"]
    add("")
    add("[Consistency: listings vs saved articles]")
    add(f"  overlap                  : {cons['listing_vs_articles']['overlap']}")
    add(f"  in listing, no HTML saved: {len(cons['listing_vs_articles']['listing_only'])}")
    if cons["listing_vs_articles"]["listing_only"]:
        for aid in cons["listing_vs_articles"]["listing_only"][:5]:
            add(f"      - {aid}")
    add(f"  HTML saved, not in listing: {len(cons['listing_vs_articles']['article_only'])}")

    add("")
    add("[Consistency: declared attachments vs files on disk]")
    add("  Note: this project only downloads attachments inside vehicle-catalog")
    add("  (《道路机动车辆生产企业及产品》) announcements, so the 'all-categories'")
    add("  unmatched count is expected to be large.")
    add(f"  declared attachments (all)    : {t['declared_attachments_all']}")
    add(f"  declared attachments (vehicle): {t['declared_attachments_vehicle']}")
    add(f"  files on disk                 : {t['downloaded_files']}")
    add(f"  unmatched (vehicle-only)      : {t['unmatched_declared_vehicle']}")
    if cons["declared_vs_disk"]["first_unmatched_declared_vehicle"]:
        add("    first vehicle unmatched:")
        for u in cons["declared_vs_disk"]["first_unmatched_declared_vehicle"][:5]:
            add(f"      - {u['article_id'][:8]}  {u['display_name'][:60]}")
    add(f"  orphan files                  : {t['orphan_docs']}")
    if cons["declared_vs_disk"]["first_orphan_docs"]:
        for o in cons["declared_vs_disk"]["first_orphan_docs"]:
            add(f"      - {o}")

    add("")
    add("[File formats]")
    for f in report["formats"]:
        add(f"  {f['extension']:<6} count={f['count']:>4}  size={_humanize(f['bytes']):>10}")

    add("")
    add("[Vehicle-catalog batches]  (《道路机动车辆生产企业及产品》)")
    vb = report["vehicle_catalog_batches"]
    add(f"  unique batches : {vb['count']}")
    if vb["count"]:
        add(f"  range          : 第{vb['min_batch']}批 - 第{vb['max_batch']}批")
        if vb["batch_gaps"]:
            preview = ", ".join(f"第{n}批" for n in vb["batch_gaps"][:10])
            tail = "..." if len(vb["batch_gaps"]) > 10 else ""
            add(f"  missing batches: {len(vb['batch_gaps'])} ({preview}{tail})")
        else:
            add("  missing batches: 0 (sequence complete)")
    add("  (latest 10)")
    for b in sorted(vb["batches"], key=lambda e: -e["batch_no"])[:10]:
        add(f"    第{b['batch_no']:>3}批  {b['publish_date']}  {b['title'][:60]}")

    add("")
    add("[Announcements by publish year]")
    for y, n in report["by_publish_year"].items():
        nv = report["by_publish_year_vehicle"].get(y, 0)
        add(f"  {y}: total={n:>3}  vehicle={nv:>3}")

    add("")
    add("[Announcements by document-number year]")
    for y, n in report["by_doc_year"].items():
        add(f"  {y}: {n}")

    if report["db_summary"]:
        add("")
        add("[Database (data/<site>/miit.sqlite)]")
        for k, v in report["db_summary"].items():
            add(f"  {k}: {v}")

    add("")
    return "\n".join(lines)


def _humanize(n: int) -> str:
    units = ["B", "KB", "MB", "GB"]
    i = 0
    f = float(n)
    while f >= 1024 and i < len(units) - 1:
        f /= 1024
        i += 1
    return f"{f:.1f}{units[i]}"


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def write_report(json_path: Path | None = None) -> tuple[str, dict[str, Any]]:
    report = build_report()
    out = json_path or (DATA_DIR / "report.json")
    out.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    return format_report(report), report
