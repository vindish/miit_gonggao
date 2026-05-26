"""
MIIT 公告 MD 文件 Obsidian 格式化脚本

两件事：
1. 删除文件名包含 "重复" 的 .md 文件。
2. 将剩余 .md 文件规范化为 Obsidian 友好格式：
   - 标题（# 开头）前后各保证 1 个空行
   - 表格（| 开头的连续行）前后各保证 1 个空行
   - 多于 1 个连续空行折叠为 1 个
   - 文件结尾仅保留 1 个换行
   - 围栏代码块（``` ... ```）内部不做任何改动

使用方法
--------
    python format_md.py                       # 默认 data/<site>/markdown 就地处理
    python format_md.py --dir some/dir        # 自定义目录
    python format_md.py --dry-run             # 预演
    python format_md.py --keep-duplicates     # 保留 "重复" 文件，仅格式化
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from miit_pipeline.config import MARKDOWN_DIR

logger = logging.getLogger("format_md")

DUPLICATE_TAG = "重复"
HEADING_RE = re.compile(r"^\s*#{1,6}\s")
FENCE_RE = re.compile(r"^\s*```")


# ---- 行分类与格式化 ------------------------------------------------------ #

def _is_blank(line: str) -> bool:
    return line.strip() == ""


def _is_heading(line: str) -> bool:
    return bool(HEADING_RE.match(line))


def _is_fence(line: str) -> bool:
    return bool(FENCE_RE.match(line))


def _is_table_row(line: str) -> bool:
    return line.lstrip().startswith("|")


def _ensure_blank_before(out: list[str]) -> None:
    """若 out 末尾不是空行（且非空），追加一个空行。"""
    if out and not _is_blank(out[-1]):
        out.append("")


def format_markdown(text: str) -> str:
    """
    返回经 Obsidian 友好规则规范化后的文本。

    规则：
      - 标题/表格 前后各加 1 个空行
      - 多个连续空行折叠为 1 个
      - 围栏代码块内部按原样保留
      - 末尾恰好 1 个换行
    """
    # 统一换行，避免 \r\n 混用
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    in_code = False
    i = 0

    while i < len(lines):
        line = lines[i]

        # --- 围栏代码块 ---
        if _is_fence(line):
            if not in_code:  # 进入代码块
                _ensure_blank_before(out)
            out.append(line)
            in_code = not in_code
            if not in_code:  # 刚刚关闭
                # 后面紧跟非空行时补一个空行
                if i + 1 < len(lines) and not _is_blank(lines[i + 1]):
                    out.append("")
            i += 1
            continue

        if in_code:
            out.append(line)
            i += 1
            continue

        # --- 空行：折叠 ---
        if _is_blank(line):
            if out and not _is_blank(out[-1]):
                out.append("")
            i += 1
            continue

        # --- 标题：前后空行 ---
        if _is_heading(line):
            _ensure_blank_before(out)
            out.append(line)
            if i + 1 < len(lines) and not _is_blank(lines[i + 1]):
                out.append("")
            i += 1
            continue

        # --- 表格块：整块前后留空行 ---
        if _is_table_row(line):
            _ensure_blank_before(out)
            while i < len(lines) and _is_table_row(lines[i]):
                out.append(lines[i])
                i += 1
            if i < len(lines) and not _is_blank(lines[i]):
                out.append("")
            continue

        # --- 普通段落 ---
        out.append(line)
        i += 1

    # 去掉末尾空行，保证恰好一个换行
    while out and _is_blank(out[-1]):
        out.pop()
    return "\n".join(out) + "\n"


# ---- 文件级动作 ---------------------------------------------------------- #

@dataclass
class Stats:
    deleted: int = 0
    formatted: int = 0
    unchanged: int = 0
    skipped: int = 0


def delete_duplicates(directory: Path, *, dry_run: bool, stats: Stats) -> None:
    for f in sorted(directory.glob("*.md")):
        if DUPLICATE_TAG in f.name:
            logger.info("DELETE  %s", f.name)
            if not dry_run:
                f.unlink()
            stats.deleted += 1


def format_directory(
    directory: Path,
    *,
    dry_run: bool,
    stats: Stats,
    formatter: Callable[[str], str] = format_markdown,
    skip_duplicates: bool = False,
) -> None:
    for f in sorted(directory.glob("*.md")):
        if skip_duplicates and DUPLICATE_TAG in f.name:
            continue
        try:
            original = f.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            logger.warning("SKIP    %s  (非 UTF-8)", f.name)
            stats.skipped += 1
            continue

        formatted = formatter(original)
        if formatted == original:
            logger.debug("UNCHG   %s", f.name)
            stats.unchanged += 1
            continue

        logger.info("FORMAT  %s", f.name)
        if not dry_run:
            f.write_text(formatted, encoding="utf-8", newline="\n")
        stats.formatted += 1


# ---- CLI ----------------------------------------------------------------- #

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--dir", type=Path, default=MARKDOWN_DIR, help="目标目录（默认当前站点 data/<site>/markdown）")
    p.add_argument("--dry-run", action="store_true", help="只打印操作，不修改文件")
    p.add_argument("--keep-duplicates", action="store_true", help="不删除 '重复' 文件，仅格式化")
    p.add_argument("-v", "--verbose", action="store_true", help="显示 DEBUG 日志")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(message)s",
        stream=sys.stdout,
    )

    if not args.dir.is_dir():
        logger.error("目录不存在: %s", args.dir)
        return 2

    stats = Stats()

    if not args.keep_duplicates:
        delete_duplicates(args.dir, dry_run=args.dry_run, stats=stats)

    format_directory(
        args.dir,
        dry_run=args.dry_run,
        stats=stats,
        skip_duplicates=not args.keep_duplicates,
    )

    logger.info(
        "完成 | 删除 %d | 格式化 %d | 未变 %d | 跳过 %d %s",
        stats.deleted,
        stats.formatted,
        stats.unchanged,
        stats.skipped,
        "(dry-run, 未实际修改)" if args.dry_run else "",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
