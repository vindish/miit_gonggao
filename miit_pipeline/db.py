"""SQLite catalog for announcements, attachments, and extracted content.

Schema:

  announcements
    article_id PK, title, url, publish_date, listing_page, source,
    is_vehicle_catalog, body_text, fetched_at, updated_at

  attachments
    id PK, article_id FK, url UNIQUE, display_name, extension, local_path,
    size_bytes, sha256, fetched_at

  extracted
    attachment_id PK FK, markdown, char_count, extracted_at, error

Plus FTS5 virtual tables that mirror the searchable columns of
`announcements` and `extracted`. We rebuild FTS rows from triggers so the
indexer doesn't need to think about them.
"""

from __future__ import annotations

import contextlib
import logging
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator

from .config import DB_PATH, SITE

log = logging.getLogger(__name__)


SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS announcements (
    article_id          TEXT PRIMARY KEY,
    site                TEXT NOT NULL DEFAULT 'gonggao',
    title               TEXT NOT NULL,
    url                 TEXT NOT NULL,
    publish_date        TEXT,
    listing_page        INTEGER,
    source              TEXT,
    is_vehicle_catalog  INTEGER NOT NULL DEFAULT 0,
    body_text           TEXT,
    article_html_path   TEXT,
    fetched_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS attachments (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    article_id      TEXT NOT NULL REFERENCES announcements(article_id) ON DELETE CASCADE,
    url             TEXT NOT NULL UNIQUE,
    display_name    TEXT,
    extension       TEXT,
    local_path      TEXT NOT NULL,
    size_bytes      INTEGER,
    sha256          TEXT,
    fetched_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS announcements_site_idx ON announcements(site);
CREATE INDEX IF NOT EXISTS attachments_article_idx ON attachments(article_id);

CREATE TABLE IF NOT EXISTS extracted (
    attachment_id   INTEGER PRIMARY KEY REFERENCES attachments(id) ON DELETE CASCADE,
    markdown        TEXT NOT NULL DEFAULT '',
    char_count      INTEGER NOT NULL DEFAULT 0,
    extracted_at    TEXT NOT NULL,
    error           TEXT
);

CREATE TABLE IF NOT EXISTS scrape_runs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    new_articles    INTEGER NOT NULL DEFAULT 0,
    updated_articles INTEGER NOT NULL DEFAULT 0,
    new_attachments INTEGER NOT NULL DEFAULT 0,
    extracted_files INTEGER NOT NULL DEFAULT 0,
    notes           TEXT
);

-- FTS over announcement title + body_text.
CREATE VIRTUAL TABLE IF NOT EXISTS announcements_fts USING fts5(
    article_id UNINDEXED,
    title,
    body_text,
    tokenize = 'unicode61'
);

CREATE TRIGGER IF NOT EXISTS announcements_ai AFTER INSERT ON announcements BEGIN
    INSERT INTO announcements_fts(article_id, title, body_text)
    VALUES (new.article_id, new.title, COALESCE(new.body_text, ''));
END;

CREATE TRIGGER IF NOT EXISTS announcements_ad AFTER DELETE ON announcements BEGIN
    DELETE FROM announcements_fts WHERE article_id = old.article_id;
END;

CREATE TRIGGER IF NOT EXISTS announcements_au AFTER UPDATE ON announcements BEGIN
    DELETE FROM announcements_fts WHERE article_id = old.article_id;
    INSERT INTO announcements_fts(article_id, title, body_text)
    VALUES (new.article_id, new.title, COALESCE(new.body_text, ''));
END;

-- FTS over extracted markdown, joinable to attachments.id.
CREATE VIRTUAL TABLE IF NOT EXISTS extracted_fts USING fts5(
    attachment_id UNINDEXED,
    markdown,
    tokenize = 'unicode61'
);

CREATE TRIGGER IF NOT EXISTS extracted_ai AFTER INSERT ON extracted BEGIN
    INSERT INTO extracted_fts(attachment_id, markdown)
    VALUES (new.attachment_id, COALESCE(new.markdown, ''));
END;

CREATE TRIGGER IF NOT EXISTS extracted_ad AFTER DELETE ON extracted BEGIN
    DELETE FROM extracted_fts WHERE attachment_id = old.attachment_id;
END;

CREATE TRIGGER IF NOT EXISTS extracted_au AFTER UPDATE ON extracted BEGIN
    DELETE FROM extracted_fts WHERE attachment_id = old.attachment_id;
    INSERT INTO extracted_fts(attachment_id, markdown)
    VALUES (new.attachment_id, COALESCE(new.markdown, ''));
END;
"""


# ---------------------------------------------------------------------------
# Connection helpers
# ---------------------------------------------------------------------------


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path: Path | None = None) -> sqlite3.Connection:
    db = sqlite3.connect(path or DB_PATH)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def initialize(path: Path | None = None) -> None:
    """Create the schema if needed. Safe to call repeatedly."""
    with connect(path) as db:
        db.executescript(SCHEMA)
        _migrate(db)


def _migrate(db: sqlite3.Connection) -> None:
    """Apply additive migrations. Each step is idempotent."""
    cols = {row["name"] for row in db.execute("PRAGMA table_info(announcements)")}

    additions = [
        ("site", "TEXT NOT NULL DEFAULT 'gonggao'"),
        ("batch_no", "INTEGER"),
        ("batch_label", "TEXT"),
        ("doc_no", "TEXT"),
        ("doc_year", "INTEGER"),
        ("doc_seq", "INTEGER"),
        ("publish_year", "INTEGER"),
    ]
    for name, decl in additions:
        if name not in cols:
            db.execute(f"ALTER TABLE announcements ADD COLUMN {name} {decl}")

    db.execute("CREATE INDEX IF NOT EXISTS announcements_batch_idx ON announcements(batch_no)")
    db.execute("CREATE INDEX IF NOT EXISTS announcements_year_idx ON announcements(publish_year)")
    db.execute("CREATE INDEX IF NOT EXISTS announcements_docyear_idx ON announcements(doc_year, doc_seq)")
    db.execute("CREATE INDEX IF NOT EXISTS announcements_site_idx ON announcements(site)")
    db.commit()


@contextlib.contextmanager
def transaction(db: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise


# ---------------------------------------------------------------------------
# Announcements
# ---------------------------------------------------------------------------


def known_article_ids(db: sqlite3.Connection) -> set[str]:
    return {
        row["article_id"]
        for row in db.execute(
            "SELECT article_id FROM announcements WHERE site = ?", (SITE.key,)
        )
    }


def get_announcement(db: sqlite3.Connection, article_id: str) -> sqlite3.Row | None:
    cur = db.execute("SELECT * FROM announcements WHERE article_id = ?", (article_id,))
    return cur.fetchone()


def upsert_announcement_listing(
    db: sqlite3.Connection,
    *,
    article_id: str,
    title: str,
    url: str,
    publish_date: str,
    listing_page: int,
    is_vehicle_catalog: bool,
) -> bool:
    """Insert a stub row from the listing page. Returns True if newly inserted."""
    now = now_iso()
    existed = db.execute(
        "SELECT 1 FROM announcements WHERE article_id = ?", (article_id,)
    ).fetchone() is not None
    db.execute(
        """
        INSERT INTO announcements (
            article_id, site, title, url, publish_date, listing_page,
            is_vehicle_catalog, fetched_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(article_id) DO UPDATE SET
            site = excluded.site,
            title = excluded.title,
            url = excluded.url,
            publish_date = excluded.publish_date,
            listing_page = excluded.listing_page,
            is_vehicle_catalog = excluded.is_vehicle_catalog,
            updated_at = excluded.updated_at
        """,
        (
            article_id,
            SITE.key,
            title,
            url,
            publish_date,
            listing_page,
            1 if is_vehicle_catalog else 0,
            now,
            now,
        ),
    )
    return not existed


def _was_actual_insert(db: sqlite3.Connection, article_id: str, now: str) -> bool:
    """Tell INSERT from UPDATE by comparing fetched_at == updated_at."""
    cur = db.execute(
        "SELECT fetched_at, updated_at FROM announcements WHERE article_id = ?",
        (article_id,),
    )
    row = cur.fetchone()
    if not row:
        return False
    return row["fetched_at"] == row["updated_at"] == now


def update_announcement_facts(
    db: sqlite3.Connection,
    article_id: str,
    *,
    batch_no: int | None,
    batch_label: str | None,
    doc_no: str | None,
    doc_year: int | None,
    doc_seq: int | None,
    publish_year: int | None,
) -> None:
    db.execute(
        """
        UPDATE announcements
           SET batch_no = ?,
               batch_label = ?,
               doc_no = ?,
               doc_year = ?,
               doc_seq = ?,
               publish_year = ?,
               updated_at = ?
         WHERE article_id = ?
        """,
        (
            batch_no,
            batch_label,
            doc_no,
            doc_year,
            doc_seq,
            publish_year,
            now_iso(),
            article_id,
        ),
    )


def update_announcement_body(
    db: sqlite3.Connection,
    article_id: str,
    *,
    body_text: str | None,
    source: str | None,
    article_html_path: str,
) -> None:
    db.execute(
        """
        UPDATE announcements
           SET body_text = ?,
               source = COALESCE(?, source),
               article_html_path = ?,
               updated_at = ?
         WHERE article_id = ?
        """,
        (body_text, source, article_html_path, now_iso(), article_id),
    )


# ---------------------------------------------------------------------------
# Attachments
# ---------------------------------------------------------------------------


def get_attachment_by_url(db: sqlite3.Connection, url: str) -> sqlite3.Row | None:
    cur = db.execute("SELECT * FROM attachments WHERE url = ?", (url,))
    return cur.fetchone()


def insert_attachment(
    db: sqlite3.Connection,
    *,
    article_id: str,
    url: str,
    display_name: str,
    extension: str,
    local_path: str,
    size_bytes: int,
    sha256: str,
) -> int:
    """Insert or update by URL. Returns the attachment row id."""
    cur = db.execute(
        """
        INSERT INTO attachments (
            article_id, url, display_name, extension,
            local_path, size_bytes, sha256, fetched_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(url) DO UPDATE SET
            article_id = excluded.article_id,
            display_name = excluded.display_name,
            extension = excluded.extension,
            local_path = excluded.local_path,
            size_bytes = excluded.size_bytes,
            sha256 = excluded.sha256
        """,
        (
            article_id,
            url,
            display_name,
            extension,
            local_path,
            size_bytes,
            sha256,
            now_iso(),
        ),
    )
    if cur.lastrowid:
        return cur.lastrowid
    row = db.execute("SELECT id FROM attachments WHERE url = ?", (url,)).fetchone()
    return row["id"]


def attachments_for_article(
    db: sqlite3.Connection, article_id: str
) -> list[sqlite3.Row]:
    cur = db.execute(
        "SELECT * FROM attachments WHERE article_id = ? ORDER BY id", (article_id,)
    )
    return cur.fetchall()


def attachments_pending_extraction(db: sqlite3.Connection) -> Iterable[sqlite3.Row]:
    cur = db.execute(
        """
        SELECT a.*
          FROM attachments a
          LEFT JOIN extracted e ON e.attachment_id = a.id
         WHERE e.attachment_id IS NULL
            OR (e.error IS NOT NULL AND length(e.markdown) = 0)
        """
    )
    return cur.fetchall()


# ---------------------------------------------------------------------------
# Extracted markdown
# ---------------------------------------------------------------------------


def upsert_extracted(
    db: sqlite3.Connection,
    *,
    attachment_id: int,
    markdown: str,
    error: str | None,
) -> None:
    db.execute(
        """
        INSERT INTO extracted (attachment_id, markdown, char_count, extracted_at, error)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(attachment_id) DO UPDATE SET
            markdown = excluded.markdown,
            char_count = excluded.char_count,
            extracted_at = excluded.extracted_at,
            error = excluded.error
        """,
        (attachment_id, markdown, len(markdown), now_iso(), error),
    )


# ---------------------------------------------------------------------------
# Scrape runs
# ---------------------------------------------------------------------------


def start_run(db: sqlite3.Connection) -> int:
    cur = db.execute(
        "INSERT INTO scrape_runs (started_at) VALUES (?)", (now_iso(),)
    )
    return cur.lastrowid


def finish_run(
    db: sqlite3.Connection,
    run_id: int,
    *,
    new_articles: int,
    updated_articles: int,
    new_attachments: int,
    extracted_files: int,
    notes: str | None = None,
) -> None:
    db.execute(
        """
        UPDATE scrape_runs
           SET finished_at = ?,
               new_articles = ?,
               updated_articles = ?,
               new_attachments = ?,
               extracted_files = ?,
               notes = ?
         WHERE id = ?
        """,
        (
            now_iso(),
            new_articles,
            updated_articles,
            new_attachments,
            extracted_files,
            notes,
            run_id,
        ),
    )


# ---------------------------------------------------------------------------
# Stats helpers
# ---------------------------------------------------------------------------


def stats(db: sqlite3.Connection) -> dict[str, int]:
    def n(q: str) -> int:
        return db.execute(q, (SITE.key,)).fetchone()[0]

    return {
        "announcements": n("SELECT COUNT(*) FROM announcements WHERE site = ?"),
        "vehicle_catalog": n(
            "SELECT COUNT(*) FROM announcements WHERE site = ? AND is_vehicle_catalog = 1"
        ),
        "attachments": n(
            """
            SELECT COUNT(*)
              FROM attachments att
              JOIN announcements a ON a.article_id = att.article_id
             WHERE a.site = ?
            """
        ),
        "extracted_ok": n(
            """
            SELECT COUNT(*)
              FROM extracted e
              JOIN attachments att ON att.id = e.attachment_id
              JOIN announcements a ON a.article_id = att.article_id
             WHERE a.site = ? AND e.error IS NULL AND e.char_count > 0
            """
        ),
        "extract_errors": n(
            """
            SELECT COUNT(*)
              FROM extracted e
              JOIN attachments att ON att.id = e.attachment_id
              JOIN announcements a ON a.article_id = att.article_id
             WHERE a.site = ? AND e.error IS NOT NULL
            """
        ),
    }
