"""
SQLite vs PostgreSQL 查询基准

跑一组业务相关的查询，分别在 miit.sqlite 和 PG 上计时（每个查询取多次最小值），
打印 ms 与 speedup（>1 = PG 更快）。

依赖 psycopg2-binary。

用法：
    python bench_query.py                          # 用 PG* 环境变量
    python bench_query.py --dsn "host=... dbname=miit user=... password=..."
"""

from __future__ import annotations
import argparse, os, site, sqlite3, sys, time
from pathlib import Path

for _p in (site.getusersitepackages(),):
    if _p and _p not in sys.path:
        sys.path.insert(0, _p)
import psycopg2

# 同一组查询会在 SQLite 和 PG 各跑 N 次取最小值
N = 5

# 注意：SQLite 用 TEXT 存 columns_json，PG 用 JSONB 存 columns；只有最后两条
# 利用了 JSONB 的索引能力，对应 SQLite 用 LIKE 字符串。
QUERIES: list[tuple[str, str, str]] = [
    ("count_all_rows",
        "SELECT COUNT(*) FROM table_rows",
        "SELECT COUNT(*) FROM table_rows"),
    ("rows_per_batch",
        "SELECT batch_no, COUNT(*) FROM table_rows GROUP BY batch_no ORDER BY 1",
        "SELECT batch_no, COUNT(*) FROM table_rows GROUP BY batch_no ORDER BY 1"),
    ("addr_by_province",
        "SELECT province, COUNT(*) FROM addresses WHERE province IS NOT NULL GROUP BY province ORDER BY 2 DESC",
        "SELECT province, COUNT(*) FROM addresses WHERE province IS NOT NULL GROUP BY province ORDER BY 2 DESC"),
    ("top_50_enterprises",
        "SELECT name, occurrences, province, city FROM enterprises ORDER BY occurrences DESC LIMIT 50",
        "SELECT name, occurrences, province, city FROM enterprises ORDER BY occurrences DESC LIMIT 50"),
    ("rows_by_enterprise",
        "SELECT batch_no, COUNT(*) FROM table_rows WHERE enterprise = '比亚迪汽车工业有限公司' GROUP BY batch_no",
        "SELECT batch_no, COUNT(*) FROM table_rows WHERE enterprise = '比亚迪汽车工业有限公司' GROUP BY batch_no"),
    ("rows_section_like",
        "SELECT COUNT(*) FROM table_rows WHERE section LIKE '%摩托车生产企业%'",
        "SELECT COUNT(*) FROM table_rows WHERE section LIKE '%摩托车生产企业%'"),
    ("addr_change_trail_for_top_ent",
        "SELECT a.batch_no, a.action, a.province, a.city FROM addresses a "
        "WHERE a.enterprise IN ("
        "  SELECT name FROM enterprises ORDER BY occurrences DESC LIMIT 5"
        ") ORDER BY a.enterprise, a.batch_no",
        "SELECT a.batch_no, a.action, a.province, a.city FROM addresses a "
        "WHERE a.enterprise IN ("
        "  SELECT name FROM enterprises ORDER BY occurrences DESC LIMIT 5"
        ") ORDER BY a.enterprise, a.batch_no"),
    # ---- JSONB 优势的关键查询：按列内容过滤 ----
    ("rows_with_brand_jiefang_full",  # 全表扫
        "SELECT COUNT(*) FROM table_rows WHERE columns_json LIKE '%\"商标\": \"解放牌\"%'",
        "SELECT COUNT(*) FROM table_rows WHERE columns @> '{\"商标\":\"解放牌\"}'"),
    ("rows_with_brand_jiefang_in_part1",  # 加 batch/section 过滤后
        "SELECT COUNT(*) FROM table_rows WHERE batch_no >= 400 "
        "AND columns_json LIKE '%\"商标\": \"解放牌\"%'",
        "SELECT COUNT(*) FROM table_rows WHERE batch_no >= 400 "
        "AND columns @> '{\"商标\":\"解放牌\"}'"),
    ("complex_join_count",
        "SELECT e.province, COUNT(DISTINCT t.batch_no) "
        "FROM enterprises e JOIN table_rows t ON t.enterprise = e.name "
        "WHERE e.province IS NOT NULL GROUP BY e.province ORDER BY 2 DESC",
        "SELECT e.province, COUNT(DISTINCT t.batch_no) "
        "FROM enterprises e JOIN table_rows t ON t.enterprise = e.name "
        "WHERE e.province IS NOT NULL GROUP BY e.province ORDER BY 2 DESC"),
]


def time_query(cur, sql: str, n: int = N) -> float:
    best = float("inf")
    for _ in range(n):
        t0 = time.perf_counter()
        cur.execute(sql)
        cur.fetchall()
        best = min(best, time.perf_counter() - t0)
    return best


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--sqlite", default="miit.sqlite")
    p.add_argument("--dsn"); p.add_argument("--host"); p.add_argument("--port", type=int)
    p.add_argument("--user"); p.add_argument("--password"); p.add_argument("--dbname")
    a = p.parse_args()

    sconn = sqlite3.connect(a.sqlite)
    if a.dsn:
        pconn = psycopg2.connect(a.dsn)
    else:
        pconn = psycopg2.connect(
            host=a.host or os.environ.get("PGHOST", "127.0.0.1"),
            port=a.port or int(os.environ.get("PGPORT", "5432")),
            user=a.user or os.environ.get("PGUSER", "postgres"),
            password=a.password if a.password is not None else os.environ.get("PGPASSWORD", ""),
            dbname=a.dbname or os.environ.get("PGDATABASE", "miit"),
        )

    # 预热：每个 query 先各跑一次（避开冷缓存）
    sc = sconn.cursor(); pc = pconn.cursor()
    for _, sq, pq in QUERIES:
        sc.execute(sq); sc.fetchall()
        pc.execute(pq); pc.fetchall()

    print(f"{'query':40}  {'sqlite ms':>10}  {'pg ms':>8}  {'speedup':>8}")
    print("-" * 78)
    for name, sq, pq in QUERIES:
        ts = time_query(sc, sq) * 1000
        tp = time_query(pc, pq) * 1000
        sp = ts / tp if tp > 0 else 0
        marker = "  ↑" if sp >= 1 else ""
        print(f"{name:40}  {ts:>10.2f}  {tp:>8.2f}  {sp:>7.2f}x{marker}")

    sconn.close(); pconn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
