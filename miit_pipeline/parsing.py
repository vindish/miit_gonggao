"""Title / article-body parsers that pull structured fields out of the
free-form announcement text.

Everything here is best-effort: the underlying announcements are written
by humans over ~18 years and the wording drifts. We extract what we can
and leave fields ``None`` when nothing matches; callers should treat
these values as informational, not authoritative.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# ---------------------------------------------------------------------------
# Chinese number conversion (covers all batch-number forms we've seen)
# ---------------------------------------------------------------------------

_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000, "万": 10000}


def cn_to_int(text: str) -> int | None:
    """Best-effort Chinese numeral parser.

    Handles forms like '三'(3), '二十'(20), '二十六'(26), '一百零六'(106),
    '三百四十五'(345), '四千零六'(4006). Returns None for anything we can't
    confidently parse so callers can fall back to other signals.
    """
    text = text.strip()
    if not text:
        return None

    # Pure Arabic digits.
    if text.isdigit():
        return int(text)

    # Mix-mode like '十5' or '五0' shouldn't happen but be safe.
    if any(c.isdigit() for c in text) and any(c in _CN_DIGITS or c in _CN_UNITS for c in text):
        return None

    total = 0
    section = 0
    current = 0

    for ch in text:
        if ch in _CN_DIGITS:
            current = _CN_DIGITS[ch]
        elif ch == "十":
            section += (current or 1) * 10
            current = 0
        elif ch == "百":
            section += (current or 0) * 100
            current = 0
        elif ch == "千":
            section += (current or 0) * 1000
            current = 0
        elif ch == "万":
            section = (section + current) * 10000
            total += section
            section = 0
            current = 0
        else:
            return None

    return total + section + current


# ---------------------------------------------------------------------------
# Public dataclass
# ---------------------------------------------------------------------------


@dataclass
class TitleFacts:
    """Structured metadata extracted from an announcement title or body."""

    batch_no: int | None = None             # e.g. 406 from 第406批
    batch_label: str | None = None          # the matched substring
    doc_no: str | None = None               # e.g. '中华人民共和国工业和信息化部公告2026年第10号'
    doc_year: int | None = None             # 2026
    doc_seq: int | None = None              # 10 (序号 inside doc_no)


# ---------------------------------------------------------------------------
# Regexes
# ---------------------------------------------------------------------------

# Matches "第406批", "第八十五批", "第三十批" inside a longer title. The
# batch number can be Arabic digits or Chinese numerals.
_BATCH_RE = re.compile(r"第\s*([0-9一二三四五六七八九十百零〇两千]+)\s*批")

# Matches the formal document number string typically found in 公告 titles or
# document headers, e.g. '中华人民共和国工业和信息化部公告2026年第10号'.
_DOC_NO_RE = re.compile(
    r"(?P<full>(?:[\u4e00-\u9fa5]{2,30}公告)?(?P<year>\d{4})年第\s*(?P<seq>\d+)\s*号)"
)

# Matches the "vehicle catalog" wording so callers can flag those rows.
_VEHICLE_RE = re.compile(
    r"(道路机动车辆生产企业及产品|车辆生产企业及产品)"
)


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


def parse_title(title: str, *, body_text: str | None = None) -> TitleFacts:
    """Pull batch + document-number facts out of a title (and optionally body).

    Body is consulted only when the title alone yields nothing - useful for
    older announcements that wrote '公告（2008年 第1号）' as the title and
    put '车辆生产企业及产品（第175批）' inside the body.
    """
    f = TitleFacts()

    m = _BATCH_RE.search(title)
    if m is None and body_text:
        m = _BATCH_RE.search(body_text)
    if m:
        f.batch_label = m.group(0)
        f.batch_no = cn_to_int(m.group(1))

    m = _DOC_NO_RE.search(title)
    if m is None and body_text:
        m = _DOC_NO_RE.search(body_text)
    if m:
        f.doc_no = m.group("full")
        f.doc_year = int(m.group("year"))
        f.doc_seq = int(m.group("seq"))

    return f


def is_vehicle_catalog_title(title: str) -> bool:
    """True if the title looks like a vehicle-catalog batch announcement."""
    return bool(_BATCH_RE.search(title) and _VEHICLE_RE.search(title))


def publish_year(date_str: str | None) -> int | None:
    """Extract the year from a 'YYYY-MM-DD' style publish_date, if possible."""
    if not date_str:
        return None
    m = re.match(r"(\d{4})-\d{2}-\d{2}", date_str)
    return int(m.group(1)) if m else None
