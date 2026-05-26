"""
MIIT 公告 MD 文件名标准化脚本

将 input/ 下命名混乱的 .md 文件按 "标准名称 + 批次号" 统一改名后输出到 data/<site>/markdown/。
同一批次出现多份原始文件时，第二份及以后追加 "（重复N）" 标记。

使用方法
--------
    python rename_files.py                       # 使用默认 input -> output
    python rename_files.py --src foo --dst bar   # 自定义输入/输出目录
    python rename_files.py --dry-run             # 预演，不实际拷贝
    python rename_files.py --move                # 用移动代替拷贝
"""

from __future__ import annotations

import argparse
import logging
import re
import shutil
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from miit_pipeline.config import MARKDOWN_DIR

# ---- 配置 ---------------------------------------------------------------- #

STANDARD_STEM = "道路机动车辆生产企业及产品（第{batch}批）"
SUFFIX = ".md"
DUP_TAG = "（重复{n}）"
BATCH_RE = re.compile(r"(\d+)\s*批")

logger = logging.getLogger("rename")


# ---- 数据模型 ------------------------------------------------------------ #

@dataclass(frozen=True)
class Renaming:
    src: Path
    dst_name: str
    batch: int
    duplicate_index: int  # 0 = 主文件，>=1 = 重复

    @property
    def is_duplicate(self) -> bool:
        return self.duplicate_index > 0


# ---- 核心逻辑 ------------------------------------------------------------ #

def extract_batch(name: str) -> int | None:
    """从原始文件名里抠出批次号；找不到返回 None。"""
    m = BATCH_RE.search(name)
    return int(m.group(1)) if m else None


def build_standard_name(batch: int, dup_index: int) -> str:
    stem = STANDARD_STEM.format(batch=batch)
    if dup_index > 0:
        stem += DUP_TAG.format(n=dup_index)
    return stem + SUFFIX


def plan(files: Iterable[Path]) -> tuple[list[Renaming], list[Path]]:
    """
    给定一组源文件，返回 (改名计划, 无法识别批次的文件)。

    同一批次按文件名排序保证稳定；首个文件不带重复标记。
    """
    grouped: dict[int, list[Path]] = defaultdict(list)
    skipped: list[Path] = []

    for f in files:
        batch = extract_batch(f.name)
        if batch is None:
            skipped.append(f)
        else:
            grouped[batch].append(f)

    plans: list[Renaming] = []
    for batch in sorted(grouped):
        for idx, src in enumerate(sorted(grouped[batch], key=lambda p: p.name)):
            plans.append(
                Renaming(
                    src=src,
                    dst_name=build_standard_name(batch, idx),
                    batch=batch,
                    duplicate_index=idx,
                )
            )
    return plans, skipped


def execute(plans: list[Renaming], dst_dir: Path, *, move: bool, dry_run: bool) -> None:
    dst_dir.mkdir(parents=True, exist_ok=True)
    op = shutil.move if move else shutil.copy2
    verb = "MOVE" if move else "COPY"

    for r in plans:
        target = dst_dir / r.dst_name
        tag = " [DUP]" if r.is_duplicate else ""
        logger.info("%s%s  %s  ->  %s", verb, tag, r.src.name, target.name)
        if not dry_run:
            op(str(r.src), str(target))


# ---- CLI ----------------------------------------------------------------- #

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    base = Path(__file__).resolve().parent
    p.add_argument("--src", type=Path, default=base / "input", help="源目录（默认 ./input）")
    p.add_argument("--dst", type=Path, default=MARKDOWN_DIR, help="目标目录（默认当前站点 data/<site>/markdown）")
    p.add_argument("--pattern", default="*.md", help="文件匹配模式（默认 *.md）")
    p.add_argument("--move", action="store_true", help="移动而不是拷贝")
    p.add_argument("--dry-run", action="store_true", help="只打印计划，不写文件")
    p.add_argument("-v", "--verbose", action="store_true", help="显示 DEBUG 级日志")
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

    files = sorted(args.src.glob(args.pattern))
    if not files:
        logger.warning("在 %s 下没有匹配 %s 的文件。", args.src, args.pattern)
        return 0

    plans, skipped = plan(files)

    dup_count = sum(1 for r in plans if r.is_duplicate)
    logger.info(
        "总计 %d 个文件 | 唯一批次 %d | 重复 %d | 无法识别 %d",
        len(files),
        len({r.batch for r in plans}),
        dup_count,
        len(skipped),
    )

    if skipped:
        logger.warning("以下文件未识别到批次号，已跳过：")
        for s in skipped:
            logger.warning("  - %s", s.name)

    execute(plans, args.dst, move=args.move, dry_run=args.dry_run)
    logger.info("完成。%s", "（dry-run，未实际写入）" if args.dry_run else "")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
