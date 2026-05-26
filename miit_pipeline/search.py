"""Convenience search helpers built on the FTS5 virtual tables."""

from __future__ import annotations

import sqlite3
from typing import Iterable

from .config import SITE


def search_announcements(
    db: sqlite3.Connection,
    query: str,
    *,
    limit: int = 20,
    vehicle_only: bool = False,
) -> list[sqlite3.Row]:
    """Match titles + body text. Returns announcements ordered by relevance."""
    where_extra = "AND a.is_vehicle_catalog = 1" if vehicle_only else ""
    sql = f"""
        SELECT a.article_id, a.title, a.url, a.publish_date,
               a.is_vehicle_catalog,
               snippet(announcements_fts, 1, '[', ']', ' … ', 12) AS title_snippet,
               snippet(announcements_fts, 2, '[', ']', ' … ', 18) AS body_snippet,
               bm25(announcements_fts) AS rank
          FROM announcements_fts
          JOIN announcements a ON a.article_id = announcements_fts.article_id
         WHERE announcements_fts MATCH ?
           AND a.site = ?
           {where_extra}
         ORDER BY rank
         LIMIT ?
    """
    return list(db.execute(sql, (query, SITE.key, limit)))


def search_attachments(
    db: sqlite3.Connection, query: str, *, limit: int = 20
) -> list[sqlite3.Row]:
    """Match against extracted markdown."""
    sql = """
        SELECT att.id, att.article_id, att.display_name, att.local_path,
               a.title, a.url, a.publish_date,
               snippet(extracted_fts, 1, '[', ']', ' … ', 24) AS snippet,
               bm25(extracted_fts) AS rank
          FROM extracted_fts
          JOIN attachments att ON att.id = extracted_fts.attachment_id
          JOIN announcements a ON a.article_id = att.article_id
         WHERE extracted_fts MATCH ?
           AND a.site = ?
         ORDER BY rank
         LIMIT ?
    """
    return list(db.execute(sql, (query, SITE.key, limit)))


def list_recent(db: sqlite3.Connection, limit: int = 20) -> list[sqlite3.Row]:
    return list(
        db.execute(
            """
            SELECT article_id, title, url, publish_date, is_vehicle_catalog
              FROM announcements
             WHERE site = ?
             ORDER BY publish_date DESC, article_id
             LIMIT ?
            """,
            (SITE.key, limit),
        )
    )


def attachments_for(db: sqlite3.Connection, article_id: str) -> Iterable[sqlite3.Row]:
    return db.execute(
        """
        SELECT att.*, e.char_count, e.error
          FROM attachments att
          LEFT JOIN extracted e ON e.attachment_id = att.id
         WHERE att.article_id = ?
         ORDER BY att.id
        """,
        (article_id,),
    ).fetchall()
