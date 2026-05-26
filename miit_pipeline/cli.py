"""Command-line interface for the unified MIIT pipeline."""

from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path

from .config import SITE, SITE_PROFILES, configure_logging

log = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m miit_pipeline",
        description="Manage the unified MIIT mirror and search index. "
        "Select a column with MIIT_SITE=gonggao or MIIT_SITE=zbys.",
    )
    p.add_argument("-v", "--verbose", action="store_true", help="enable debug logging")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("sites", help="list built-in MIIT column profiles")

    up = sub.add_parser("update", help="fetch listings, articles, attachments, and markdown")
    up.add_argument("--full", action="store_true", help="walk every listing page")
    up.add_argument("--skip-extract", action="store_true", help="download files but skip markdown extraction")

    sub.add_parser("reindex", help="extract markdown for attachments missing extracted content")

    boot = sub.add_parser("bootstrap", help="populate DB from existing data/<site>/ files")
    boot.add_argument("--no-extract", action="store_true", help="skip markdown extraction")

    sub.add_parser("stats", help="print local catalog counts")

    st = sub.add_parser("search-titles", help="search announcement titles and bodies")
    st.add_argument("query")
    st.add_argument("--limit", type=int, default=10)
    st.add_argument("--vehicle-only", action="store_true")

    sd = sub.add_parser("search-docs", help="search extracted attachment markdown")
    sd.add_argument("query")
    sd.add_argument("--limit", type=int, default=10)

    show = sub.add_parser("show", help="show one announcement and its attachments")
    show.add_argument("article_id")

    rep = sub.add_parser("report", help="print a disk/database reconciliation report")
    rep.add_argument("--json-out", type=Path, help="override JSON report output path")

    return p


def _cmd_sites() -> int:
    active = os.environ.get("MIIT_SITE", "gonggao").strip().lower()
    for key, profile in SITE_PROFILES.items():
        marker = "*" if key == active else " "
        print(f"{marker} {key:8} {profile.label}  {profile.listing_url}")
    return 0


def _cmd_update(args: argparse.Namespace) -> int:
    from . import pipeline

    stats = pipeline.update(full=args.full, skip_extract=args.skip_extract)
    if stats.new_articles == 0 and stats.new_attachments == 0:
        print("Up to date - nothing new to download.")
    print(
        f"new_articles={stats.new_articles}  "
        f"new_attachments={stats.new_attachments}  "
        f"extracted={stats.extracted_files}  "
        f"pages_scanned={stats.pages_scanned}"
    )
    if stats.notes:
        print(f"note: {stats.notes}")
    return 0


def _cmd_reindex() -> int:
    from . import pipeline

    print(f"extracted {pipeline.reindex()} attachment(s)")
    return 0


def _cmd_bootstrap(args: argparse.Namespace) -> int:
    from . import pipeline

    stats = pipeline.bootstrap_from_disk(run_extraction=not args.no_extract)
    print(
        f"new_articles={stats.new_articles}  "
        f"updated_articles={stats.updated_articles}  "
        f"new_attachments={stats.new_attachments}  "
        f"extracted={stats.extracted_files}"
    )
    return 0


def _cmd_stats() -> int:
    from . import db as dbmod

    dbmod.initialize()
    with dbmod.connect() as db:
        stats = dbmod.stats(db)
    print(f"{'site':>16}: {SITE.key} ({SITE.label})")
    for key, value in stats.items():
        print(f"{key:>16}: {value}")
    return 0


def _cmd_search_titles(args: argparse.Namespace) -> int:
    from . import db as dbmod
    from . import search

    dbmod.initialize()
    with dbmod.connect() as db:
        rows = search.search_announcements(
            db, args.query, limit=args.limit, vehicle_only=args.vehicle_only
        )
    if not rows:
        print("(no matches)")
        return 0
    for row in rows:
        flag = " [车辆]" if row["is_vehicle_catalog"] else ""
        print(f"{row['publish_date']}{flag}  {row['title']}")
        print(f"   {row['url']}")
        snippet = (row["body_snippet"] or "").replace("\n", " ")[:160]
        if snippet:
            print(f"   ... {snippet}")
    return 0


def _cmd_search_docs(args: argparse.Namespace) -> int:
    from . import db as dbmod
    from . import search

    dbmod.initialize()
    with dbmod.connect() as db:
        rows = search.search_attachments(db, args.query, limit=args.limit)
    if not rows:
        print("(no matches)")
        return 0
    for row in rows:
        print(f"{row['publish_date']}  {row['title']}")
        print(f"   {row['display_name']}  ({row['local_path']})")
        snippet = (row["snippet"] or "").replace("\n", " ")[:200]
        if snippet:
            print(f"   ... {snippet}")
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    from . import db as dbmod
    from . import search

    dbmod.initialize()
    with dbmod.connect() as db:
        row = dbmod.get_announcement(db, args.article_id)
        if not row:
            print(f"unknown article id: {args.article_id}")
            return 1
        print(f"title       : {row['title']}")
        print(f"url         : {row['url']}")
        print(f"publish_date: {row['publish_date']}")
        print(f"source      : {row['source']}")
        print(f"is_vehicle  : {bool(row['is_vehicle_catalog'])}")
        print(f"html        : {row['article_html_path']}")
        print("attachments :")
        for att in search.attachments_for(db, args.article_id):
            tag = "ok" if (att["char_count"] and not att["error"]) else (att["error"] or "no extract")
            print(
                f"  - {att['display_name']}  [{att['extension']}, "
                f"{att['size_bytes']} bytes, {att['char_count'] or 0} md chars, {tag}]"
            )
            print(f"      {att['local_path']}")
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    from . import report as report_mod

    text, _data = report_mod.write_report(json_path=args.json_out)
    print(text)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    configure_logging(verbose=args.verbose)
    log.info("active site: %s (%s)", SITE.key, SITE.label)

    dispatch = {
        "sites": lambda _args: _cmd_sites(),
        "update": _cmd_update,
        "reindex": lambda _args: _cmd_reindex(),
        "bootstrap": _cmd_bootstrap,
        "stats": lambda _args: _cmd_stats(),
        "search-titles": _cmd_search_titles,
        "search-docs": _cmd_search_docs,
        "show": _cmd_show,
        "report": _cmd_report,
    }
    return dispatch[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
