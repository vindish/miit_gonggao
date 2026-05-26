"""Pipeline orchestration: incremental update and full reindex.

`update()` walks listing pages newest-first, stopping early once it has seen
a full streak of already-indexed announcements. For each new (or stale)
announcement it fetches the article HTML, downloads attachments, and runs
markdown extraction.

`reindex()` reruns markdown extraction for every attachment that has no
extracted row yet (or whose previous run errored). It does not re-download.

`bootstrap_from_disk()` ingests the legacy `data/` layout into the new DB
without touching the network. Useful right after migrating to v0.2.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path

import requests

from . import article as article_mod
from . import attachments as attach_mod
from . import db as dbmod
from . import listing as listing_mod
from . import parsing as parsing_mod
from .config import (
    ARTICLES_DIR,
    DATA_DIR,
    DOCS_DIR,
    MARKDOWN_DIR,
    ROOT,
    SITE,
    settings,
)
from .http import make_session, polite_sleep

log = logging.getLogger(__name__)


@dataclass
class RunStats:
    new_articles: int = 0
    updated_articles: int = 0
    new_attachments: int = 0
    extracted_files: int = 0
    pages_scanned: int = 0
    notes: str | None = None


# ---------------------------------------------------------------------------
# Update
# ---------------------------------------------------------------------------


def update(*, full: bool = False, skip_extract: bool = False) -> RunStats:
    """Incrementally update the local store from the live listing.

    With ``full=True`` we walk every page (up to ``settings.max_pages``) and
    fall back to the standard 41-page boundary using the listing's count
    attribute. Otherwise we stop as soon as we hit a full streak of known
    announcements.

    The extraction phase only runs over attachments that were freshly
    downloaded during this update. The full backlog of pending extractions
    is left for ``reindex()`` (or the standalone ``convert_to_markdown.py``
    script) so an `update` call always finishes quickly.
    """
    dbmod.initialize()
    stats = RunStats()
    session = make_session()
    new_attachment_ids: list[int] = []

    with dbmod.connect() as db:
        run_id = dbmod.start_run(db)
        db.commit()

        try:
            known_at_start = dbmod.known_article_ids(db)
            log.info("local store has %d known announcements", len(known_at_start))

            new_or_updated_articles = _crawl_listings(
                session, db, known_at_start, stats, full=full
            )

            log.info(
                "stage 2: fetching %d article pages",
                len(new_or_updated_articles),
            )
            for article_id, url in new_or_updated_articles:
                _fetch_article_and_attachments(
                    session, db, article_id, url, stats, new_attachment_ids
                )

            if not skip_extract and new_attachment_ids:
                log.info(
                    "stage 3: extracting markdown for %d new attachments",
                    len(new_attachment_ids),
                )
                stats.extracted_files = _extract_specific(db, new_attachment_ids)
            elif skip_extract:
                log.info("stage 3 skipped (--skip-extract)")
            else:
                log.info("stage 3: nothing to extract")

        finally:
            dbmod.finish_run(
                db,
                run_id,
                new_articles=stats.new_articles,
                updated_articles=stats.updated_articles,
                new_attachments=stats.new_attachments,
                extracted_files=stats.extracted_files,
                notes=stats.notes,
            )
            db.commit()

    return stats


def _crawl_listings(
    session: requests.Session,
    db: sqlite3.Connection,
    known_at_start: set[str],
    stats: RunStats,
    *,
    full: bool,
) -> list[tuple[str, str]]:
    """Walk listing pages newest-first.

    Returns a list of (article_id, url) for every announcement we want to
    fetch in the next stage: anything new, plus anything whose article HTML
    is missing on disk.
    """
    targets: list[tuple[str, str]] = []
    streak = 0
    page = 1

    while page <= settings.max_pages:
        log.info("listing page %d", page)
        try:
            html, _ = listing_mod.fetch_listing_page(session, page)
        except RuntimeError as exc:
            log.error("listing page %d failed: %s", page, exc)
            stats.notes = f"listing page {page} failed: {exc}"
            break

        listing_mod.save_listing(html, page)
        rows = listing_mod.parse_listing(html, page)
        stats.pages_scanned += 1

        if not rows:
            log.info("page %d empty, stopping", page)
            break

        page_had_new = False
        with dbmod.transaction(db):
            for row in rows:
                inserted = dbmod.upsert_announcement_listing(
                    db,
                    article_id=row.article_id,
                    title=row.title,
                    url=row.url,
                    publish_date=row.publish_date,
                    listing_page=row.listing_page,
                    is_vehicle_catalog=row.is_vehicle_catalog,
                )
                if inserted:
                    stats.new_articles += 1
                    page_had_new = True
                    targets.append((row.article_id, row.url))
                    streak = 0
                else:
                    # Refetch articles whose HTML is missing locally (e.g. user
                    # deleted data/articles or migrated DBs across machines).
                    if not article_mod.article_path(row.article_id).exists():
                        targets.append((row.article_id, row.url))
                    streak += 1

        if not full and streak >= settings.early_stop_streak and not page_had_new:
            log.info(
                "early stop: %d consecutive known entries on page %d",
                streak,
                page,
            )
            break

        page += 1
        polite_sleep()

    return targets


def _fetch_article_and_attachments(
    session: requests.Session,
    db: sqlite3.Connection,
    article_id: str,
    url: str,
    stats: RunStats,
    new_attachment_ids: list[int],
) -> None:
    try:
        html_path = article_mod.fetch_article(session, article_id, url)
    except RuntimeError as exc:
        log.error("article %s failed: %s", article_id, exc)
        return

    parsed = article_mod.parse_article(html_path.read_text(encoding="utf-8"))
    rel_html = str(html_path.relative_to(DATA_DIR)).replace("\\", "/")
    current = dbmod.get_announcement(db, article_id)
    facts = parsing_mod.parse_title(
        current["title"] if current else parsed.title or "",
        body_text=parsed.body_text,
    )
    py = parsing_mod.publish_year(current["publish_date"] if current else None)

    with dbmod.transaction(db):
        dbmod.update_announcement_body(
            db,
            article_id,
            body_text=parsed.body_text,
            source=parsed.source,
            article_html_path=f"data/{SITE.key}/{rel_html}",
        )
        dbmod.update_announcement_facts(
            db,
            article_id,
            batch_no=facts.batch_no,
            batch_label=facts.batch_label,
            doc_no=facts.doc_no,
            doc_year=facts.doc_year,
            doc_seq=facts.doc_seq,
            publish_year=py,
        )

    polite_sleep()

    for ref in parsed.attachments:
        try:
            path, size, digest = attach_mod.download_attachment(
                session,
                article_id=article_id,
                article_url=url,
                url=ref.url,
                display_name=ref.display_name,
                extension=ref.extension,
            )
        except RuntimeError as exc:
            log.error("attachment failed (%s): %s", ref.url, exc)
            continue

        rel_doc = str(path.relative_to(DATA_DIR)).replace("\\", "/")
        with dbmod.transaction(db):
            existed = dbmod.get_attachment_by_url(db, ref.url) is not None
            attach_id = dbmod.insert_attachment(
                db,
                article_id=article_id,
                url=ref.url,
                display_name=ref.display_name,
                extension=ref.extension,
                local_path=f"data/{SITE.key}/{rel_doc}",
                size_bytes=size,
                sha256=digest,
            )
        if not existed:
            stats.new_attachments += 1
            new_attachment_ids.append(attach_id)
            polite_sleep()


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------


def _extract_pending(db: sqlite3.Connection) -> int:
    """Run markdown extraction for every attachment without a successful row.

    Conversions run one file at a time. soffice spawn overhead is ~1-2s per
    file, far less than the cost of debugging a hung batched run. A 90s
    per-file timeout means a single problematic document can't block the
    whole job.
    """
    pending = list(dbmod.attachments_pending_extraction(db))
    return _extract_rows(db, pending)


def _extract_specific(db: sqlite3.Connection, attachment_ids: list[int]) -> int:
    """Extract markdown for an explicit subset of attachment ids."""
    if not attachment_ids:
        return 0
    placeholders = ",".join("?" * len(attachment_ids))
    rows = list(
        db.execute(
            f"SELECT * FROM attachments WHERE id IN ({placeholders})",
            attachment_ids,
        )
    )
    return _extract_rows(db, rows)


def _extract_rows(db: sqlite3.Connection, rows: list[sqlite3.Row]) -> int:
    if not rows:
        return 0
    log.info("extracting markdown for %d attachments", len(rows))

    # Lazily import to avoid pulling soffice deps when only `stats` is run.
    import convert_to_markdown as cv  # type: ignore

    extracted = 0
    for row in rows:
        rel = row["local_path"]
        stored = Path(rel)
        if stored.is_absolute():
            path = stored
        elif rel.startswith("data/"):
            path = ROOT / stored
        else:
            path = DATA_DIR / stored
        if not path.exists():
            log.warning("missing local file for attachment %s: %s", row["id"], path)
            continue

        success, error, _ = cv.convert_one(path, timeout=90)
        markdown = ""
        if success:
            md_path = MARKDOWN_DIR / f"{path.stem}.md"
            if md_path.exists():
                markdown = md_path.read_text(encoding="utf-8")
                extracted += 1

        with dbmod.transaction(db):
            dbmod.upsert_extracted(
                db, attachment_id=row["id"], markdown=markdown, error=error
            )

    return extracted


def _consume_converted(*_args, **_kwargs) -> int:  # pragma: no cover
    """Deprecated. Kept as a placeholder for older callers; no longer used."""
    return 0


def reindex() -> int:
    """Re-run extraction on every attachment with no successful markdown row."""
    dbmod.initialize()
    with dbmod.connect() as db:
        n = _extract_pending(db)
    return n


# ---------------------------------------------------------------------------
# Bootstrap from existing on-disk layout
# ---------------------------------------------------------------------------


def bootstrap_from_disk(*, run_extraction: bool = True) -> RunStats:
    """Populate the DB from files already in data/ without hitting the net.

    Walks data/listings/* to learn the article inventory, then reads each
    saved article's HTML for body text + attachments and matches each
    attachment URL to a file already in data/docs/. Also fills in the
    extended metadata fields (batch_no, doc_no, year, etc.) and links any
    pre-existing data/markdown/*.md files into the `extracted` table so
    full-text search works without re-running soffice.
    """
    dbmod.initialize()
    stats = RunStats()

    listings = sorted(Path(ARTICLES_DIR).parent.glob("listings/page_*.html"))
    if not listings:
        raise RuntimeError("no saved listings under data/listings/")

    with dbmod.connect() as db:
        # Pass 1: insert every announcement seen in any listing page.
        for path in listings:
            page_no = int(path.stem.split("_")[1])
            html = path.read_text(encoding="utf-8")
            with dbmod.transaction(db):
                for row in listing_mod.parse_listing(html, page_no):
                    inserted = dbmod.upsert_announcement_listing(
                        db,
                        article_id=row.article_id,
                        title=row.title,
                        url=row.url,
                        publish_date=row.publish_date,
                        listing_page=row.listing_page,
                        is_vehicle_catalog=row.is_vehicle_catalog,
                    )
                    if inserted:
                        stats.new_articles += 1
                    else:
                        stats.updated_articles += 1

        # Pass 2: ingest each saved article HTML.
        for art_path in ARTICLES_DIR.glob("*.html"):
            article_id = art_path.stem
            current = dbmod.get_announcement(db, article_id)
            if not current:
                # Listing did not include this id - skip.
                continue
            parsed = article_mod.parse_article(art_path.read_text(encoding="utf-8"))
            rel_html = str(art_path.relative_to(DATA_DIR)).replace("\\", "/")

            facts = parsing_mod.parse_title(
                current["title"], body_text=parsed.body_text
            )
            py = parsing_mod.publish_year(current["publish_date"])

            with dbmod.transaction(db):
                dbmod.update_announcement_body(
                    db,
                    article_id,
                    body_text=parsed.body_text,
                    source=parsed.source,
                    article_html_path=f"data/{SITE.key}/{rel_html}",
                )
                dbmod.update_announcement_facts(
                    db,
                    article_id,
                    batch_no=facts.batch_no,
                    batch_label=facts.batch_label,
                    doc_no=facts.doc_no,
                    doc_year=facts.doc_year,
                    doc_seq=facts.doc_seq,
                    publish_year=py,
                )

                for ref in parsed.attachments:
                    matched = _match_local_doc(article_id, ref)
                    if matched is None:
                        continue
                    size = matched.stat().st_size
                    import hashlib

                    digest = hashlib.sha256(matched.read_bytes()).hexdigest()
                    rel_doc = str(matched.relative_to(DATA_DIR)).replace("\\", "/")
                    existed = dbmod.get_attachment_by_url(db, ref.url) is not None
                    dbmod.insert_attachment(
                        db,
                        article_id=article_id,
                        url=ref.url,
                        display_name=ref.display_name,
                        extension=ref.extension,
                        local_path=f"data/{SITE.key}/{rel_doc}",
                        size_bytes=size,
                        sha256=digest,
                    )
                    if not existed:
                        stats.new_attachments += 1

        # Pass 3: link any pre-existing markdown files into `extracted`.
        stats.extracted_files += _link_existing_markdown(db)

        if run_extraction:
            stats.extracted_files += _extract_pending(db)

    return stats


def _link_existing_markdown(db: sqlite3.Connection) -> int:
    """For every data/markdown/*.md whose attachment exists but has no
    extracted row, insert the markdown into the DB. No soffice required.
    """
    if not MARKDOWN_DIR.exists():
        return 0

    attachments = {
        Path(row["local_path"]).name: row["id"]
        for row in db.execute("SELECT id, local_path FROM attachments")
    }
    have_extracted = {
        row[0] for row in db.execute("SELECT attachment_id FROM extracted")
    }

    added = 0
    for md in sorted(MARKDOWN_DIR.iterdir()):
        if md.suffix.lower() != ".md":
            continue
        attach_id = None
        for ext in (".doc", ".docx", ".wps", ".pdf", ".xls", ".xlsx", ".rtf"):
            if (md.stem + ext) in attachments:
                attach_id = attachments[md.stem + ext]
                break
        if attach_id is None or attach_id in have_extracted:
            continue
        text = md.read_text(encoding="utf-8")
        if not text.strip():
            continue
        with dbmod.transaction(db):
            dbmod.upsert_extracted(
                db, attachment_id=attach_id, markdown=text, error=None
            )
        added += 1
    return added


def _match_local_doc(article_id: str, ref: article_mod.AttachmentRef) -> Path | None:
    """Find the on-disk file matching a parsed attachment ref."""
    safe = attach_mod.sanitize_filename(ref.display_name) or "attachment"
    expected = DOCS_DIR / f"{article_id}__{safe}{ref.extension}"
    if expected.exists():
        return expected
    # Fall back: any file in DOCS_DIR with the article_id prefix and matching
    # extension. Older runs used slightly different sanitization.
    for cand in DOCS_DIR.glob(f"{article_id}__*{ref.extension}"):
        return cand
    return None
