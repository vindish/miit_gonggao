"""
MIIT 公告 MD → SQLite 结构化入库（v2）

依据当前站点 `data/<site>/markdown/` 下所有 .md：
1. 解析每个文件中各 "## 第N部分 / **小节标题**" 下的表格，逐行入库（含批次号）；
2. 由 DOC 转 MD 的合并单元格会留空 → 对前置列做 **向下填充**，避免 "企业名称" 等关键列丢失；
3. 汇总所有出现过的企业名称（频次、首次/末次出现批次）；
4. 抽取所有 "注册地址 / 生产地址" 提及，按 新建 / 变更 / 扩展 / 注销 / 增加 等动作打标，
   通过中国省—市映射表（china_geo.py）严格解析省/市，尽量不留空。

仅用 Python 标准库（sqlite3 + re + pathlib）。

使用方法
--------
    python ingest_db.py                       # 默认 data/<site>/markdown -> ./structured.sqlite
    python ingest_db.py --rebuild             # 删库重建
    python ingest_db.py --src some/dir
    python ingest_db.py --db data.sqlite
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from china_geo import resolve as resolve_geo
from miit_pipeline.config import MARKDOWN_DIR

logger = logging.getLogger("ingest")


# ---- 解析模型 ------------------------------------------------------------ #

@dataclass
class TableRow:
    part: str
    section: str
    row_index: int
    columns: dict[str, str]


@dataclass
class AddressMention:
    enterprise: str | None
    kind: str          # 注册 / 生产
    action: str        # 新建 / 变更 / 扩展 / 注销 / 增加 / 提及
    address: str
    province: str | None
    city: str | None
    raw: str


@dataclass
class ParsedDoc:
    batch: int | None
    rows: list[TableRow] = field(default_factory=list)
    addresses: list[AddressMention] = field(default_factory=list)


# ---- 行级正则 ------------------------------------------------------------ #

BATCH_RE = re.compile(r"第\s*\**?\s*(\d[\d\s\*]*)\s*\**?\s*批")
HEADER_HASH_RE = re.compile(r"^\s*#{2,6}\s*(.+?)\s*$")
BOLD_LINE_RE = re.compile(r"^\s*\*\*(.+?)\*\*\s*$")
PART_RE = re.compile(r"第[一二三四五六七八九十]+部分")
TABLE_LINE_RE = re.compile(r"^\s*\|")
SEP_RE = re.compile(r"^\s*\|?\s*[:\-\s|]+\|[:\-\s|]+\s*\|?\s*$")

# 章节标题判定：要么以 "一、二、…" 开头、要么 "(一)" / "（一）" 开头，
# 要么含 "生产企业" / "改装车" / "摩托车" / "新发布车型" 等关键词。
SECTION_HEAD_RE = re.compile(
    r"^\s*(?:[一二三四五六七八九十][、.]|[（(][一二三四五六七八九十][）)])"
    r"|生产企业|改装车|摩托车|新发布车型|准入企业|车型目录|起重机|超限车|挂车"
)
# 仅是文档标题（如 "（第173批）" / "道路机动车辆生产企业及产品"）的标题不当作 section
TITLE_NOT_SECTION_RE = re.compile(r"^\s*[（(]?第[\d\s]+批")


def _strip_md_emphasis(s: str) -> str:
    s = re.sub(r"<br\s*/?>", "", s, flags=re.I)
    s = re.sub(r"\*+", "", s)
    return s.strip()


def _extract_batch(text: str, fallback_filename: str) -> int | None:
    m = BATCH_RE.search(_strip_md_emphasis(text))
    if m:
        digits = re.sub(r"\D", "", m.group(1))
        if digits:
            return int(digits)
    m = re.search(r"(\d+)\s*批", fallback_filename)
    return int(m.group(1)) if m else None


def _split_table_row(line: str) -> list[str]:
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|"):
        line = line[:-1]
    return [_strip_md_emphasis(c) for c in line.split("|")]


# ---- 表格"向下填充"：DOC 合并单元格还原 ---------------------------------- #

# 哪些列允许向下填充。两类规则：
#   1) 列名在白名单中（按子串匹配，覆盖各批次列名差异）
#   2) 该列是表格的"前置维度列"（即在 "产品名称" / "产品型号" 等明细列之前的列）
#
# 我们采取最稳的策略：默认对前置维度列做 ffill，遇到下面的明细列就停止。
FFILL_NAME_HINTS: tuple[str, ...] = (
    "序号", "企业名称", "目录", "商标", "类别", "分类",
    "变更内容", "扩展内容", "备注",
)
DETAIL_COL_HINTS: tuple[str, ...] = (
    "产品名称", "产品型号", "产品", "型号",
)


def _column_should_ffill(idx: int, name: str, detail_start: int) -> bool:
    """是否对该列做向下填充。"""
    if idx >= detail_start:
        return False
    return any(h in name for h in FFILL_NAME_HINTS) or idx < detail_start


def _detect_detail_start(headers: list[str]) -> int:
    """找到第一个 "产品名称/产品型号" 类列的位置；找不到返回 len(headers)。"""
    for i, h in enumerate(headers):
        if any(h2 in h for h2 in DETAIL_COL_HINTS):
            return i
    return len(headers)


def _forward_fill(rows: list[list[str]], headers: list[str]) -> list[list[str]]:
    """
    对 rows 做向下填充：仅填充 "前置维度列"（在产品明细列之前），
    保证每行的 企业名称 / 商标 / 《目录》序号 等不会因合并单元格导致空值。
    """
    if not rows:
        return rows
    detail_start = _detect_detail_start(headers)
    ncols = len(headers)
    last: list[str] = [""] * ncols
    out: list[list[str]] = []
    for row in rows:
        # 列对齐
        row = (row + [""] * ncols)[:ncols]
        new_row = list(row)
        for i in range(ncols):
            v = new_row[i].strip()
            if v == "" and _column_should_ffill(i, headers[i], detail_start):
                new_row[i] = last[i]
            else:
                last[i] = new_row[i]
        out.append(new_row)
    return out


# ---- 解析主体 ------------------------------------------------------------ #

def parse_md(text: str, source_file: str) -> ParsedDoc:
    lines = text.replace("\r\n", "\n").split("\n")
    batch = _extract_batch(text, source_file)
    doc = ParsedDoc(batch=batch)

    current_part = ""
    current_section = ""
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        stripped = line.strip()

        if (m := HEADER_HASH_RE.match(line)):
            title = _strip_md_emphasis(m.group(1))
            if PART_RE.search(title):
                current_part = title
                current_section = ""
            elif TITLE_NOT_SECTION_RE.match(title) or "生产企业及产品" in title:
                # 文档标题（"道路机动车辆生产企业及产品" / "（第N批）"），不当 section
                pass
            else:
                current_section = title
            i += 1
            continue

        if (m := BOLD_LINE_RE.match(line)):
            title = _strip_md_emphasis(m.group(1))
            if PART_RE.search(title):
                current_part = title
                current_section = ""
            else:
                current_section = title
            i += 1
            continue

        # 普通文本行：可能是无 ** 加粗的小节标题（"一、汽车生产企业" 等）
        if stripped and not TABLE_LINE_RE.match(line) and SECTION_HEAD_RE.match(stripped):
            # 不要太贪心：只在不是表格、不在表格中间时才接受
            current_section = stripped
            i += 1
            continue

        if TABLE_LINE_RE.match(line):
            headers = _split_table_row(line)
            # 兜底列名：表头空格用 col_k 占位
            headers = [h or f"col_{k}" for k, h in enumerate(headers)]
            i += 1
            if i < n and SEP_RE.match(lines[i]):
                i += 1

            raw_rows: list[list[str]] = []
            while i < n and TABLE_LINE_RE.match(lines[i]):
                raw_rows.append(_split_table_row(lines[i]))
                i += 1

            filled = _forward_fill(raw_rows, headers)
            for ri, cells in enumerate(filled):
                cols = dict(zip(headers, cells))
                doc.rows.append(TableRow(
                    part=current_part,
                    section=current_section,
                    row_index=ri,
                    columns=cols,
                ))
            continue

        i += 1

    plain = _strip_md_emphasis(text)
    doc.addresses = list(_extract_addresses(plain))
    return doc


# ---- 地址抽取 ------------------------------------------------------------ #

ADDR_PAREN_RE = re.compile(
    r'''(注册|生产)地址(?:变更|扩展|为|：|:)*\s*[（(\u201c\u201d\u2018\u2019"']?'''
    r'''([^：:\u201c\u201d\u2018\u2019"'；;。\n｜|]+?)'''
    r'''[)）\u201c\u201d\u2018\u2019"'；;。\n｜|]'''
)
ADDR_QUOTED_RE = re.compile(
    r'''(注册|生产)地址(?:变更为|扩展为|变更|扩展|注销)\s*'''
    r'''[\u201c\u201d\u2018\u2019"'](.+?)[\u201c\u201d\u2018\u2019"']'''
)
ENT_NAME_PREFIX_RE = re.compile(r"同意([^,，；;。\n]+?)(?:已列入|增加|申请注销|在《)")
ACTION_RE = re.compile(r"(新建|变更|扩展|注销|增加|新设立)")


def _extract_addresses(text: str) -> Iterable[AddressMention]:
    sentences = re.split(r"[。；;]", text)
    for s in sentences:
        s = s.strip()
        if "地址" not in s:
            continue

        ent: str | None = None
        if (m := re.search(r"企业名称[：:]\s*([^；;。\n,，]+)", s)):
            ent = m.group(1).strip()
        elif (m := ENT_NAME_PREFIX_RE.search(s)):
            ent = m.group(1).strip()

        action = "提及"
        if (m := ACTION_RE.search(s)):
            action = m.group(1)

        seen: set[tuple[str, str]] = set()

        def _emit(kind: str, addr: str) -> AddressMention | None:
            addr = addr.strip(' \t"\'\u201c\u201d\u2018\u2019')
            if not addr or len(addr) < 4:
                return None
            # 必须实际命中省/市才算有效地址；否则丢弃噪音片段
            province, city = resolve_geo(addr)
            if province is None and city is None:
                return None
            key = (kind, addr)
            if key in seen:
                return None
            seen.add(key)
            return AddressMention(
                enterprise=ent, kind=kind, action=action,
                address=addr, province=province, city=city, raw=s,
            )

        for m in ADDR_QUOTED_RE.finditer(s):
            if (a := _emit(m.group(1), m.group(2))):
                yield a
        for m in ADDR_PAREN_RE.finditer(s):
            if (a := _emit(m.group(1), m.group(2))):
                yield a


# ---- 数据库 ------------------------------------------------------------- #

SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    batch_no    INTEGER PRIMARY KEY,
    source_file TEXT NOT NULL,
    row_count   INTEGER NOT NULL,
    addr_count  INTEGER NOT NULL,
    ingested_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS table_rows (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_no     INTEGER NOT NULL,
    part         TEXT,
    section      TEXT,
    row_index    INTEGER,
    enterprise   TEXT,
    columns_json TEXT NOT NULL,
    source_file  TEXT NOT NULL,
    FOREIGN KEY (batch_no) REFERENCES batches(batch_no)
);
CREATE INDEX IF NOT EXISTS idx_rows_batch    ON table_rows(batch_no);
CREATE INDEX IF NOT EXISTS idx_rows_section  ON table_rows(section);
CREATE INDEX IF NOT EXISTS idx_rows_ent      ON table_rows(enterprise);

CREATE TABLE IF NOT EXISTS enterprises (
    name        TEXT PRIMARY KEY,
    occurrences INTEGER NOT NULL,
    first_batch INTEGER,
    last_batch  INTEGER,
    province    TEXT,
    city        TEXT
);

CREATE TABLE IF NOT EXISTS enterprise_batches (
    enterprise TEXT NOT NULL,
    batch_no   INTEGER NOT NULL,
    PRIMARY KEY (enterprise, batch_no)
);

CREATE TABLE IF NOT EXISTS addresses (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_no    INTEGER NOT NULL,
    enterprise  TEXT,
    kind        TEXT NOT NULL,
    action      TEXT NOT NULL,
    address     TEXT NOT NULL,
    province    TEXT,
    city        TEXT,
    source_file TEXT NOT NULL,
    FOREIGN KEY (batch_no) REFERENCES batches(batch_no)
);
CREATE INDEX IF NOT EXISTS idx_addr_province ON addresses(province);
CREATE INDEX IF NOT EXISTS idx_addr_ent      ON addresses(enterprise);
"""


def open_db(path: Path, rebuild: bool) -> sqlite3.Connection:
    if rebuild and path.exists():
        path.unlink()
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    return conn


def _row_enterprise(cols: dict[str, str]) -> str | None:
    """从一行 columns 中尝试抽取企业名称（按列名包含 '企业名称' 优先）。"""
    for k, v in cols.items():
        if "企业名称" in k and v.strip():
            return v.strip()
    return None


def ingest_doc(conn: sqlite3.Connection, doc: ParsedDoc, source_file: str) -> None:
    if doc.batch is None:
        logger.warning("跳过 %s（未识别批次号）", source_file)
        return

    cur = conn.cursor()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    # 同批次重灌：先清掉旧记录
    cur.execute("DELETE FROM table_rows         WHERE batch_no=?", (doc.batch,))
    cur.execute("DELETE FROM addresses          WHERE batch_no=?", (doc.batch,))
    cur.execute("DELETE FROM enterprise_batches WHERE batch_no=?", (doc.batch,))
    cur.execute("DELETE FROM batches            WHERE batch_no=?", (doc.batch,))

    cur.execute(
        "INSERT INTO batches(batch_no, source_file, row_count, addr_count, ingested_at)"
        " VALUES (?,?,?,?,?)",
        (doc.batch, source_file, len(doc.rows), len(doc.addresses), now),
    )

    cur.executemany(
        "INSERT INTO table_rows(batch_no, part, section, row_index, enterprise, columns_json, source_file)"
        " VALUES (?,?,?,?,?,?,?)",
        [
            (doc.batch, r.part, r.section, r.row_index,
             _row_enterprise(r.columns),
             json.dumps(r.columns, ensure_ascii=False),
             source_file)
            for r in doc.rows
        ],
    )

    cur.executemany(
        "INSERT INTO addresses(batch_no, enterprise, kind, action, address, province, city, source_file)"
        " VALUES (?,?,?,?,?,?,?,?)",
        [
            (doc.batch, a.enterprise, a.kind, a.action, a.address,
             a.province, a.city, source_file)
            for a in doc.addresses
        ],
    )

    ent_in_batch: set[str] = set()
    for r in doc.rows:
        if (e := _row_enterprise(r.columns)):
            ent_in_batch.add(e)
    for a in doc.addresses:
        if a.enterprise:
            ent_in_batch.add(a.enterprise)

    cur.executemany(
        "INSERT OR IGNORE INTO enterprise_batches(enterprise, batch_no) VALUES (?,?)",
        [(e, doc.batch) for e in ent_in_batch],
    )

    conn.commit()


def rebuild_enterprises(conn: sqlite3.Connection) -> None:
    """
    从 enterprise_batches 派生 enterprises 汇总表，
    并尽力推断每家企业的省/市，按以下优先级：
      1) 该企业在地址表里 action='新建'/'新设立' 的最早一条；
      2) 用企业名称本身做地名解析（例：'重庆长安汽车' 命中重庆）；
      3) 该企业在地址表里出现频次最高的 (province, city)。
    """
    cur = conn.cursor()
    cur.execute("DELETE FROM enterprises")

    rows = cur.execute(
        "SELECT enterprise, COUNT(*), MIN(batch_no), MAX(batch_no) "
        "FROM enterprise_batches GROUP BY enterprise"
    ).fetchall()

    # 1) 新建地址（最早一条）
    geo_new: dict[str, tuple[str | None, str | None]] = {}
    for ent, prov, city in cur.execute(
        "SELECT enterprise, province, city FROM addresses "
        "WHERE enterprise IS NOT NULL AND action IN ('新建','新设立') "
        "  AND province IS NOT NULL "
        "ORDER BY batch_no ASC"
    ):
        geo_new.setdefault(ent, (prov, city))

    # 3) 频次最高
    geo_top: dict[str, tuple[str | None, str | None]] = {}
    for ent, prov, city, _c in cur.execute(
        "SELECT enterprise, province, city, COUNT(*) AS c FROM addresses "
        "WHERE enterprise IS NOT NULL AND province IS NOT NULL "
        "GROUP BY enterprise, province, city ORDER BY enterprise, c DESC"
    ):
        geo_top.setdefault(ent, (prov, city))

    def _enterprise_geo(name: str) -> tuple[str | None, str | None]:
        if (g := geo_new.get(name)):
            return g
        # 2) 企业名称本身做地名解析
        prov, city = resolve_geo(name)
        if prov is not None:
            return (prov, city)
        return geo_top.get(name, (None, None))

    cur.executemany(
        "INSERT INTO enterprises(name, occurrences, first_batch, last_batch, province, city) "
        "VALUES (?,?,?,?,?,?)",
        [
            (name, occ, first, last, *_enterprise_geo(name))
            for (name, occ, first, last) in rows
        ],
    )
    conn.commit()


# ---- CLI ----------------------------------------------------------------- #

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    base = Path(__file__).resolve().parent
    p.add_argument("--src", type=Path, default=MARKDOWN_DIR, help="源 .md 目录（默认当前站点 data/<site>/markdown）")
    p.add_argument("--db",  type=Path, default=base / "structured.sqlite", help="SQLite 路径（默认 ./structured.sqlite）")
    p.add_argument("--rebuild", action="store_true", help="先删库再建（清空所有旧数据）")
    p.add_argument("-v", "--verbose", action="store_true", help="DEBUG 日志")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(message)s",
        stream=sys.stdout,
    )

    if not args.src.is_dir():
        logger.error("源目录不存在: %s", args.src)
        return 2

    files = sorted(args.src.glob("*.md"))
    if not files:
        logger.warning("没有 .md 文件: %s", args.src)
        return 0

    conn = open_db(args.db, rebuild=args.rebuild)
    for f in files:
        text = f.read_text(encoding="utf-8")
        doc = parse_md(text, f.name)
        ingest_doc(conn, doc, f.name)
        logger.debug("%-12s rows=%4d addr=%3d", f.name, len(doc.rows), len(doc.addresses))

    rebuild_enterprises(conn)

    cur = conn.cursor()
    n_batch = cur.execute("SELECT COUNT(*) FROM batches").fetchone()[0]
    n_rows  = cur.execute("SELECT COUNT(*) FROM table_rows").fetchone()[0]
    n_ent   = cur.execute("SELECT COUNT(*) FROM enterprises").fetchone()[0]
    n_addr  = cur.execute("SELECT COUNT(*) FROM addresses").fetchone()[0]
    n_prov  = cur.execute("SELECT COUNT(*) FROM addresses WHERE province IS NOT NULL").fetchone()[0]
    n_city  = cur.execute("SELECT COUNT(*) FROM addresses WHERE city IS NOT NULL").fetchone()[0]
    n_ent_geo = cur.execute("SELECT COUNT(*) FROM enterprises WHERE province IS NOT NULL").fetchone()[0]
    conn.close()

    logger.info(
        "完成 -> %s | batches=%d | rows=%d | enterprises=%d (有省/市归属 %d) | "
        "addresses=%d (province %d, city %d)",
        args.db, n_batch, n_rows, n_ent, n_ent_geo, n_addr, n_prov, n_city,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
