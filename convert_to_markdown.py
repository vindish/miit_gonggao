"""Convert every attachment under data/<site>/docs/ to data/<site>/markdown/.

Usage:
    python convert_to_markdown.py            # convert everything new
    python convert_to_markdown.py --force    # rewrite even if .md exists
    python convert_to_markdown.py --only doc,pdf  # restrict by extension
    python convert_to_markdown.py --timeout 60    # per-file soffice timeout
    python convert_to_markdown.py --no-db    # only write .md files; skip DB update

Conversion strategy:
    .docx       -> mammoth
    .doc / .wps -> LibreOffice headless -> .docx -> mammoth
    .pdf        -> PyMuPDF, page by page
    .xlsx       -> openpyxl, one section per sheet, pipe-style rows
    .xls        -> LibreOffice headless -> .xlsx -> openpyxl
    .rtf        -> LibreOffice headless -> .docx -> mammoth

Output filenames mirror the source: data/<site>/markdown/<stem>.md.

Conversions run one file at a time with a per-file timeout so a single
problematic document (macros, embedded objects, corrupt OLE, etc.) cannot
block the whole job. Failed conversions are listed at the end and can be
retried later by re-running the script.

By default the script also updates the SQLite catalog (`extracted` table
plus the FTS5 mirror) so search-docs works against fresh content. Pass
``--no-db`` to skip that and only refresh the on-disk .md files.
"""

from __future__ import annotations

import argparse
import logging
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

import fitz  # PyMuPDF
import mammoth
import openpyxl

from miit_pipeline.config import DOCS_DIR, MARKDOWN_DIR, ROOT, settings
from miit_pipeline import db as dbmod


SOFFICE_TARGET = {
    ".doc": "docx",
    ".wps": "docx",
    ".rtf": "docx",
    ".xls": "xlsx",
}
DIRECT_EXT = {".docx", ".pdf", ".xlsx"}
LOG_FILE = MARKDOWN_DIR.parent / "logs" / "convert_to_markdown.log"


log = logging.getLogger("convert")


# ---------------------------------------------------------------------------
# File-format extractors (operate on a "ready" file, no shelling out)
# ---------------------------------------------------------------------------


def docx_to_md(path: Path) -> str:
    with path.open("rb") as f:
        result = mammoth.convert_to_markdown(f)
    md = result.value or ""
    # Strip mammoth's data-URI image placeholders.
    import re
    md = re.sub(r"!\[\]\(data:image/[^)]+\)", "", md)
    return md.strip()


def pdf_to_md(path: Path) -> str:
    parts: list[str] = []
    with fitz.open(path) as pdf:
        for i, page in enumerate(pdf, 1):
            text = (page.get_text("text") or "").strip()
            if text:
                parts.append(f"## Page {i}\n\n{text}")
    return "\n\n".join(parts).strip()


def xlsx_to_md(path: Path) -> str:
    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    try:
        sheets: list[str] = []
        for ws in wb.worksheets:
            rows: list[str] = []
            for row in ws.iter_rows(values_only=True):
                if not any(c not in (None, "") for c in row):
                    continue
                cells = [
                    str(c).replace("|", "\\|").replace("\n", " ").strip()
                    if c is not None
                    else ""
                    for c in row
                ]
                rows.append("| " + " | ".join(cells) + " |")
            if rows:
                sheets.append(f"## {ws.title}\n\n" + "\n".join(rows))
        return "\n\n".join(sheets).strip()
    finally:
        wb.close()


# ---------------------------------------------------------------------------
# LibreOffice helper
# ---------------------------------------------------------------------------


def soffice_convert(src: Path, target_ext: str, timeout: int) -> Path | None:
    """Convert one file via LibreOffice. Returns the produced path or None."""
    soffice = settings.soffice_path
    if not soffice or not Path(soffice).exists():
        raise RuntimeError(
            f"LibreOffice not found at {soffice!r}. "
            "Set MIIT_SOFFICE to override (needed for .doc/.wps/.xls/.rtf)."
        )

    # Per-call private user profile; avoids the 'profile already in use' lock
    # whenever a previous run left a stale instance behind.
    profile_dir = tempfile.mkdtemp(prefix="miit_lo_profile_")
    out_dir = Path(tempfile.mkdtemp(prefix="miit_lo_out_"))
    try:
        cmd = [
            soffice,
            f"-env:UserInstallation={Path(profile_dir).absolute().as_uri()}",
            "--headless",
            "--norestore",
            "--nologo",
            "--nofirststartwizard",
            "--convert-to",
            target_ext,
            "--outdir",
            str(out_dir),
            str(src),
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            log.warning("soffice timed out on %s after %ss", src.name, timeout)
            _kill_soffice()
            return None

        produced = out_dir / f"{src.stem}.{target_ext}"
        if produced.exists():
            return produced

        # Fall back: any file with the right extension in the output dir.
        candidates = [p for p in out_dir.iterdir() if p.suffix.lower() == "." + target_ext]
        if candidates:
            return candidates[0]
        log.warning(
            "soffice produced no .%s for %s (rc=%s, stderr=%s)",
            target_ext,
            src.name,
            proc.returncode,
            proc.stderr.strip()[:200],
        )
        return None
    finally:
        # Caller still needs the produced file, so we keep out_dir alive and
        # only clean the profile here. The output dir is removed by the
        # caller after it has consumed the file.
        shutil.rmtree(profile_dir, ignore_errors=True)


def _kill_soffice() -> None:
    """Forcefully terminate any lingering soffice processes (Windows + POSIX)."""
    try:
        if sys.platform.startswith("win"):
            subprocess.run(
                ["taskkill", "/F", "/IM", "soffice.bin", "/T"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            subprocess.run(
                ["taskkill", "/F", "/IM", "soffice.exe", "/T"],
                capture_output=True,
                text=True,
                timeout=10,
            )
        else:
            subprocess.run(["pkill", "-f", "soffice"], capture_output=True, timeout=10)
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# One-file conversion entry point
# ---------------------------------------------------------------------------


def convert_one(src: Path, *, timeout: int) -> tuple[bool, str | None, int]:
    """Convert a single file to markdown. Returns (ok, error, char_count)."""
    target = MARKDOWN_DIR / f"{src.stem}.md"
    ext = src.suffix.lower()

    try:
        if ext == ".docx":
            md = docx_to_md(src)
        elif ext == ".pdf":
            md = pdf_to_md(src)
        elif ext == ".xlsx":
            md = xlsx_to_md(src)
        elif ext in SOFFICE_TARGET:
            tgt_ext = SOFFICE_TARGET[ext]
            converted = soffice_convert(src, tgt_ext, timeout=timeout)
            if converted is None:
                return False, "soffice produced no output", 0
            try:
                md = docx_to_md(converted) if tgt_ext == "docx" else xlsx_to_md(converted)
            finally:
                shutil.rmtree(converted.parent, ignore_errors=True)
        else:
            return False, f"unsupported extension: {ext}", 0
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}", 0

    if not md.strip():
        return False, "empty conversion output", 0

    target.write_text(md, encoding="utf-8")
    return True, None, len(md)


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------


def collect_inputs(only: set[str] | None, force: bool) -> list[Path]:
    inputs: list[Path] = []
    skipped_done = 0
    skipped_unsupported = 0
    skipped_lockfile = 0
    for f in sorted(DOCS_DIR.iterdir()):
        if not f.is_file():
            continue
        # Word/Excel write a hidden 'owner' lockfile starting with '~$' while a
        # document is open; if one of those slipped into our archive, skip it.
        if f.name.startswith("~$"):
            skipped_lockfile += 1
            continue
        ext = f.suffix.lower()
        ext_short = ext.lstrip(".")
        if only and ext_short not in only:
            continue
        if ext not in SOFFICE_TARGET and ext not in DIRECT_EXT:
            skipped_unsupported += 1
            continue
        target = MARKDOWN_DIR / f"{f.stem}.md"
        if target.exists() and target.stat().st_size > 0 and not force:
            skipped_done += 1
            continue
        inputs.append(f)

    log.info(
        "queued %d files (skipped %d already-done, %d unsupported, %d lockfiles)",
        len(inputs),
        skipped_done,
        skipped_unsupported,
        skipped_lockfile,
    )
    return inputs


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--force", action="store_true", help="re-convert files that already have a .md output")
    p.add_argument("--only", default="", help="comma-separated extensions to keep, e.g. 'doc,pdf'")
    p.add_argument("--timeout", type=int, default=90, help="per-file soffice timeout in seconds")
    p.add_argument(
        "--no-db",
        action="store_true",
        help="only write .md files; do not touch the SQLite catalog",
    )
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()

    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(LOG_FILE, encoding="utf-8"), logging.StreamHandler()],
    )

    only = {e.strip().lstrip(".").lower() for e in args.only.split(",") if e.strip()}
    inputs = collect_inputs(only or None, args.force)
    if not inputs:
        log.info("nothing to convert")
        return 0

    # Build {filename -> attachment_id} map up front so we can update the DB
    # incrementally without a query per file.
    attachment_id_by_filename: dict[str, int] = {}
    if not args.no_db:
        dbmod.initialize()
        with dbmod.connect() as db:
            for row in db.execute("SELECT id, local_path FROM attachments"):
                local = Path(row["local_path"])
                if local.is_absolute():
                    key = local.name
                elif str(local).startswith("data/"):
                    key = (ROOT / local).name
                else:
                    key = (DOCS_DIR / local).name
                attachment_id_by_filename[key] = row["id"]
        log.info(
            "loaded %d attachment ids from catalog",
            len(attachment_id_by_filename),
        )

    ok = 0
    fails: list[tuple[Path, str]] = []
    ext_counts: Counter[str] = Counter()
    t_start = time.time()

    db_conn = None if args.no_db else dbmod.connect()
    try:
        for i, src in enumerate(inputs, 1):
            ext_counts[src.suffix.lower()] += 1
            t0 = time.time()
            success, err, chars = convert_one(src, timeout=args.timeout)
            dt = time.time() - t0

            if db_conn is not None:
                attach_id = attachment_id_by_filename.get(src.name)
                if attach_id is not None:
                    md_text = ""
                    if success:
                        md_text = (MARKDOWN_DIR / f"{src.stem}.md").read_text(encoding="utf-8")
                    with dbmod.transaction(db_conn):
                        dbmod.upsert_extracted(
                            db_conn,
                            attachment_id=attach_id,
                            markdown=md_text,
                            error=err,
                        )

            if success:
                ok += 1
                if i % 10 == 0 or i == len(inputs):
                    log.info(
                        "[%d/%d] ok=%d fail=%d (last: %s, %.1fs, %d chars)",
                        i,
                        len(inputs),
                        ok,
                        len(fails),
                        src.suffix,
                        dt,
                        chars,
                    )
            else:
                fails.append((src, err or "unknown"))
                log.warning("FAIL [%d/%d] %s: %s", i, len(inputs), src.name, err)
    finally:
        if db_conn is not None:
            db_conn.close()

    total = time.time() - t_start
    log.info("done: %d ok, %d failed, %d total in %.1fs", ok, len(fails), len(inputs), total)
    log.info("by extension: %s", dict(ext_counts))
    if fails:
        log.info("failures (first 10):")
        for s, e in fails[:10]:
            log.info("  %s -> %s", s.name, e)
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
