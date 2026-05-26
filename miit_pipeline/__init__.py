"""miit_pipeline - incremental scraper and search index for MIIT 公告.

The package mirrors the four stages of the original one-shot scraper and adds
a SQLite catalog so updates only fetch what's new.
"""

from .config import settings  # noqa: F401

__all__ = ["settings"]
__version__ = "0.2.0"
