"""
MIIT 公告 MD → PostgreSQL 高速结构化入库

延续 ingest_db.py 的解析逻辑（forward-fill + china_geo），但改用 PostgreSQL，
通过以下手段把 ~33 万行的批量入库压到 SQLite 不可比的速度：

  - 单次会话先建 UNLOGGED 表 + 关闭 synchronous_commit + 加大 work_mem，最后再
    ALTER TABLE … SET LOGGED 切换为持久化表；
  - 全程使用 COPY FROM STDIN 流式写入，比 INSERT 快一个数量级；
  - 索引 / 外键全部在数据导入完成后再创建，避免每行写入触发索引维护；
  - columns 列以 JSONB 存储，配合 GIN 索引做按键值查询。

依赖：psycopg2-binary

使用方法
--------
    # 通过环境变量
    set PGHOST=127.0.0.1 & set PGPORT=5432 & set PGUSER=postgres ^
        & set PGPASSWORD=*** & set PGDATABASE=miit
    python ingest_pg.py --rebuild

    # 或者用 DSN
    python ingest_pg.py --dsn "host=127.0.0.1 user=postgres password=*** dbname=miit"

    # 自定义源目录
    python ingest_pg.py --src some/dir
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import os
import site
import sys
import time
from pathlib import Path

# 兜底：把 user site-packages 加进 sys.path（解决 pip --user 安装的包默认不被找到的环境）
for _p in (site.getusersitepackages(),):
    if _p and _p not in sys.path:
        sys.path.insert(0, _p)

import psycopg2
import psycopg2.extras

from ingest_db import (
    ParsedDoc,
    parse_md,
)
from china_geo import resolve as resolve_geo  # noqa: F401  (依赖被 parse_md 间接调用)
from miit_pipeline.config import MARKDOWN_DIR

logger = logging.getLogger("ingest_pg")


# ---- DDL ----------------------------------------------------------------- #

# 装载阶段使用 UNLOGGED + 无索引，最后再补全
DDL_LOAD = """
DROP TABLE IF EXISTS table_rows         CASCADE;
DROP TABLE IF EXISTS addresses          CASCADE;
DROP TABLE IF EXISTS enterprise_batches CASCADE;
DROP TABLE IF EXISTS enterprises        CASCADE;
DROP TABLE IF EXISTS batches            CASCADE;

CREATE UNLOGGED TABLE batches (
    batch_no    INTEGER PRIMARY KEY,
    source_file TEXT NOT NULL,
    row_count   INTEGER NOT NULL,
    addr_count  INTEGER NOT NULL,
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE UNLOGGED TABLE table_rows (
    id           BIGSERIAL PRIMARY KEY,
    batch_no     INTEGER NOT NULL,
    part         TEXT,
    section      TEXT,
    row_index    INTEGER,
    enterprise   TEXT,
    columns      JSONB NOT NULL,
    source_file  TEXT NOT NULL
);

CREATE UNLOGGED TABLE enterprise_batches (
    enterprise TEXT NOT NULL,
    batch_no   INTEGER NOT NULL,
    PRIMARY KEY (enterprise, batch_no)
);

CREATE UNLOGGED TABLE addresses (
    id          BIGSERIAL PRIMARY KEY,
    batch_no    INTEGER NOT NULL,
    enterprise  TEXT,
    kind        TEXT NOT NULL,
    action      TEXT NOT NULL,
    address     TEXT NOT NULL,
    province    TEXT,
    city        TEXT,
    source_file TEXT NOT NULL
);

CREATE UNLOGGED TABLE enterprises (
    name        TEXT PRIMARY KEY,
    occurrences INTEGER NOT NULL,
    first_batch INTEGER,
    last_batch  INTEGER,
    province    TEXT,
    city        TEXT
);
"""

# 装载完成后建索引、FK、统计、并切换为 LOGGED
DDL_FINALIZE = """
-- 把表切回普通持久化表
ALTER TABLE batches            SET LOGGED;
ALTER TABLE table_rows         SET LOGGED;
ALTER TABLE enterprise_batches SET LOGGED;
ALTER TABLE addresses          SET LOGGED;
ALTER TABLE enterprises        SET LOGGED;

-- 索引（一次性建，避免装载阶段的维护开销）
CREATE INDEX idx_rows_batch     ON table_rows(batch_no);
CREATE INDEX idx_rows_section   ON table_rows(section);
CREATE INDEX idx_rows_ent       ON table_rows(enterprise);
CREATE INDEX idx_rows_ent_batch ON table_rows(enterprise, batch_no);
CREATE INDEX idx_rows_columns_g ON table_rows USING GIN (columns jsonb_path_ops);

CREATE INDEX idx_addr_batch     ON addresses(batch_no);
CREATE INDEX idx_addr_province  ON addresses(province);
CREATE INDEX idx_addr_city      ON addresses(city);
CREATE INDEX idx_addr_ent       ON addresses(enterprise);
CREATE INDEX idx_addr_action    ON addresses(action);

CREATE INDEX idx_eb_batch       ON enterprise_batches(batch_no);
CREATE INDEX idx_ent_province   ON enterprises(province);

-- 外键（最后建，跳过装载阶段的检查）
ALTER TABLE table_rows         ADD CONSTRAINT fk_rows_batch  FOREIGN KEY (batch_no) REFERENCES batches(batch_no);
ALTER TABLE addresses          ADD CONSTRAINT fk_addr_batch  FOREIGN KEY (batch_no) REFERENCES batches(batch_no);
ALTER TABLE enterprise_batches ADD CONSTRAINT fk_eb_batch    FOREIGN KEY (batch_no) REFERENCES batches(batch_no);

-- 让查询计划器知道全表已变化
ANALYZE batches;
ANALYZE table_rows;
ANALYZE addresses;
ANALYZE enterprises;
ANALYZE enterprise_batches;
"""

# 用 SQL 直接派生大部分字段，余下的"靠企业名解析省市"的兜底由 Python 跑一遍 UPDATE
SQL_BUILD_ENTERPRISES = """
TRUNCATE enterprises;

WITH counts AS (
    SELECT enterprise AS name,
           COUNT(*)      AS occurrences,
           MIN(batch_no) AS first_batch,
           MAX(batch_no) AS last_batch
    FROM enterprise_batches
    GROUP BY enterprise
),
-- 1) 优先：企业最早出现的 "新建/新设立" 地址
geo_new AS (
    SELECT DISTINCT ON (enterprise) enterprise AS name, province, city
    FROM addresses
    WHERE enterprise IS NOT NULL
      AND action IN ('新建','新设立')
      AND province IS NOT NULL
    ORDER BY enterprise, batch_no ASC
),
-- 3) 兜底：该企业出现频次最高的 (province, city)
geo_top AS (
    SELECT DISTINCT ON (enterprise) enterprise AS name, province, city
    FROM (
        SELECT enterprise, province, city, COUNT(*) AS c
        FROM addresses
        WHERE enterprise IS NOT NULL AND province IS NOT NULL
        GROUP BY enterprise, province, city
    ) t
    ORDER BY enterprise, c DESC
)
INSERT INTO enterprises(name, occurrences, first_batch, last_batch, province, city)
SELECT c.name, c.occurrences, c.first_batch, c.last_batch,
       COALESCE(n.province, t.province) AS province,
       COALESCE(n.city,     t.city)     AS city
FROM counts c
LEFT JOIN geo_new n ON n.name = c.name
LEFT JOIN geo_top t ON t.name = c.name;
"""

# 第二步：对 province IS NULL 的企业，从企业名做地名解析填补（在 Python 端调用 china_geo）
SQL_FETCH_NO_GEO = "SELECT name FROM enterprises WHERE province IS NULL"
SQL_UPDATE_GEO   = "UPDATE enterprises SET province=%s, city=%s WHERE name=%s"


# ---- COPY 流式写入工具 --------------------------------------------------- #

# 用 \N 表示 NULL，TAB 分列，与 PostgreSQL 默认 COPY 文本格式一致。
COPY_NULL = r"\N"


def _esc(v) -> str:
    """把 Python 值转成 COPY 文本格式的一格内容。"""
    if v is None:
        return COPY_NULL
    if isinstance(v, (int, float)):
        return str(v)
    s = str(v)
    # 文本格式必须转义反斜杠、TAB、CR、LF
    return (s.replace("\\", "\\\\")
             .replace("\t", "\\t")
             .replace("\n", "\\n")
             .replace("\r", "\\r"))


def _row_enterprise(cols: dict[str, str]) -> str | None:
    for k, v in cols.items():
        if "企业名称" in k and v.strip():
            return v.strip()
    return None


def _build_buffers(docs: list[tuple[str, ParsedDoc]]) -> dict[str, io.StringIO]:
    """
    把所有解析结果展平到 5 个 StringIO，准备一次性 COPY 进 PG。
    """
    buf_batches  = io.StringIO()
    buf_rows     = io.StringIO()
    buf_addr     = io.StringIO()
    buf_eb       = io.StringIO()

    seen_eb: set[tuple[str, int]] = set()

    for source_file, doc in docs:
        if doc.batch is None:
            logger.warning("跳过 %s（未识别批次号）", source_file)
            continue
        b = doc.batch

        buf_batches.write("\t".join(map(_esc, [
            b, source_file, len(doc.rows), len(doc.addresses)
        ])) + "\n")

        for r in doc.rows:
            ent = _row_enterprise(r.columns)
            buf_rows.write("\t".join(map(_esc, [
                b, r.part, r.section, r.row_index, ent,
                json.dumps(r.columns, ensure_ascii=False),
                source_file,
            ])) + "\n")
            if ent:
                key = (ent, b)
                if key not in seen_eb:
                    seen_eb.add(key)
                    buf_eb.write(f"{_esc(ent)}\t{b}\n")

        for a in doc.addresses:
            buf_addr.write("\t".join(map(_esc, [
                b, a.enterprise, a.kind, a.action, a.address,
                a.province, a.city, source_file,
            ])) + "\n")
            if a.enterprise:
                key = (a.enterprise, b)
                if key not in seen_eb:
                    seen_eb.add(key)
                    buf_eb.write(f"{_esc(a.enterprise)}\t{b}\n")

    for buf in (buf_batches, buf_rows, buf_addr, buf_eb):
        buf.seek(0)

    return {
        "batches": buf_batches,
        "table_rows": buf_rows,
        "addresses": buf_addr,
        "enterprise_batches": buf_eb,
    }


# ---- 入库主流程 ---------------------------------------------------------- #

# 各表 COPY 时使用的列顺序（与 _build_buffers 写入顺序对应）
COPY_COLUMNS = {
    "batches":            ("batch_no", "source_file", "row_count", "addr_count"),
    "table_rows":         ("batch_no", "part", "section", "row_index", "enterprise", "columns", "source_file"),
    "addresses":          ("batch_no", "enterprise", "kind", "action", "address", "province", "city", "source_file"),
    "enterprise_batches": ("enterprise", "batch_no"),
}


def connect(args: argparse.Namespace):
    if args.dsn:
        return psycopg2.connect(args.dsn)
    return psycopg2.connect(
        host=args.host or os.environ.get("PGHOST", "127.0.0.1"),
        port=args.port or int(os.environ.get("PGPORT", "5432")),
        user=args.user or os.environ.get("PGUSER", "postgres"),
        password=args.password if args.password is not None else os.environ.get("PGPASSWORD", ""),
        dbname=args.dbname or os.environ.get("PGDATABASE", "miit"),
    )


def run_ingest(conn, src: Path) -> dict[str, int]:
    files = sorted(src.glob("*.md"))
    if not files:
        return {}

    t0 = time.perf_counter()

    # 1) 解析所有文件（CPU bound, 串行即可）
    docs: list[tuple[str, ParsedDoc]] = []
    for f in files:
        text = f.read_text(encoding="utf-8")
        docs.append((f.name, parse_md(text, f.name)))
    t_parse = time.perf_counter() - t0

    # 2) 展平到 buffer
    bufs = _build_buffers(docs)
    t_buffer = time.perf_counter() - t0

    # 3) 装载会话调优
    cur = conn.cursor()
    cur.execute("SET synchronous_commit = OFF")  # 单会话内允许的优化
    cur.execute("SET work_mem            = '256MB'")
    cur.execute("SET maintenance_work_mem = '512MB'")
    cur.execute("SET temp_buffers        = '64MB'")

    # 4) 重建 schema + COPY
    cur.execute(DDL_LOAD)
    for table, cols in COPY_COLUMNS.items():
        sql = f"COPY {table} ({', '.join(cols)}) FROM STDIN WITH (FORMAT text)"
        cur.copy_expert(sql, bufs[table])
    t_copy = time.perf_counter() - t0

    # 5) 派生 enterprises（纯 SQL）
    cur.execute(SQL_BUILD_ENTERPRISES)

    # 6) 兜底：用企业名解析省/市，UPDATE 仍 NULL 的行（少量，几千次更新）
    cur.execute(SQL_FETCH_NO_GEO)
    no_geo = [r[0] for r in cur.fetchall()]
    update_rows: list[tuple[str | None, str | None, str]] = []
    for name in no_geo:
        prov, city = resolve_geo(name)
        if prov is not None:
            update_rows.append((prov, city, name))
    if update_rows:
        psycopg2.extras.execute_batch(cur, SQL_UPDATE_GEO, update_rows, page_size=1000)

    # 7) 建索引、外键、统计、切回 LOGGED
    cur.execute(DDL_FINALIZE)

    # 8) 设置数据库级参数：让以后任何新连接默认有较大的 work_mem
    #    （仅作用于这个数据库，对其他业务库无影响）
    cur.execute("SELECT current_database()")
    db_name = cur.fetchone()[0]
    # 用 psycopg2 的 SQL composition 安全拼接标识符
    from psycopg2 import sql as pg_sql
    cur.execute(pg_sql.SQL("ALTER DATABASE {} SET work_mem TO '64MB'")
                .format(pg_sql.Identifier(db_name)))
    cur.execute(pg_sql.SQL("ALTER DATABASE {} SET maintenance_work_mem TO '256MB'")
                .format(pg_sql.Identifier(db_name)))
    conn.commit()
    t_total = time.perf_counter() - t0

    # 8) 统计
    cur.execute("SELECT COUNT(*) FROM batches");            n_batch = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM table_rows");         n_rows  = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM enterprises");        n_ent   = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM enterprises WHERE province IS NOT NULL"); n_ent_geo = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM addresses");          n_addr  = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM addresses WHERE province IS NOT NULL"); n_addr_p = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM addresses WHERE city IS NOT NULL");     n_addr_c = cur.fetchone()[0]

    return {
        "files":      len(files),
        "batches":    n_batch,
        "rows":       n_rows,
        "ents":       n_ent,
        "ents_geo":   n_ent_geo,
        "addr":       n_addr,
        "addr_prov":  n_addr_p,
        "addr_city":  n_addr_c,
        "t_parse":    t_parse,
        "t_buffer":   t_buffer - t_parse,
        "t_copy":     t_copy - t_buffer,
        "t_total":    t_total,
    }


# ---- CLI ----------------------------------------------------------------- #

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--src", type=Path, default=MARKDOWN_DIR, help="源 .md 目录（默认当前站点 data/<site>/markdown）")
    # 连接参数（如未指定则回退到 PG* 环境变量）
    p.add_argument("--dsn", help='完整 libpq DSN，如 "host=127.0.0.1 user=postgres password=*** dbname=miit"')
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.add_argument("--user")
    p.add_argument("--password")
    p.add_argument("--dbname")
    p.add_argument("--rebuild", action="store_true",
                   help="（默认行为）：脚本始终全量重建。保留此参数以保持调用界面一致。")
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

    try:
        conn = connect(args)
    except psycopg2.OperationalError as e:
        logger.error("连不上 PostgreSQL：%s", e)
        return 3

    try:
        stats = run_ingest(conn, args.src)
    finally:
        conn.close()

    if not stats:
        logger.warning("没有处理任何文件")
        return 0

    logger.info(
        "完成 | files=%d batches=%d rows=%d "
        "enterprises=%d (geo %d) addresses=%d (prov %d, city %d)",
        stats["files"], stats["batches"], stats["rows"],
        stats["ents"], stats["ents_geo"],
        stats["addr"], stats["addr_prov"], stats["addr_city"],
    )
    logger.info(
        "耗时 | parse=%.2fs buffer=%.2fs copy=%.2fs total=%.2fs",
        stats["t_parse"], stats["t_buffer"], stats["t_copy"], stats["t_total"],
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
