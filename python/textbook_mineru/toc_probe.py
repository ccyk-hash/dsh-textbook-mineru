#!/usr/bin/env python3
"""Low-cost, local TOC/page-range probe for textbook PDFs.

The public module imports only the Python standard library. PyMuPDF, NumPy and
RapidOCR are loaded lazily inside the functions that need them.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import math
import os
import re
import sys
import tempfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


DEFAULT_BOOKS_PATH = Path(__file__).resolve().parents[2] / "config" / "books.default.json"
SCHEMA_VERSION = 1
SAME_PAGE_WARNING = "SAME_PAGE_BOUNDARY"
LAST_OPEN_WARNING = "LAST_ENTRY_OPEN_ENDED"
OCR_UNAVAILABLE = "TOC_OCR_UNAVAILABLE"


class TocOcrUnavailableError(RuntimeError):
    """Raised when RapidOCR cannot be imported or initialized."""


def _load_pymupdf() -> Any:
    """Prefer the non-deprecated module name; support older PyMuPDF installs."""
    try:
        return importlib.import_module("pymupdf")
    except ModuleNotFoundError:
        return importlib.import_module("fitz")


# ---------------------------------------------------------------------------
# Numerals and TOC line parsing
# ---------------------------------------------------------------------------

_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}
_ROMAN_VALUES = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}


def cn_to_int(s: str) -> int | None:
    """Convert a Chinese numeral (一…九十九, and larger regular forms) or digits."""
    if not isinstance(s, str):
        return None
    text = s.strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    if any(ch not in _CN_DIGITS and ch not in _CN_UNITS for ch in text):
        return None
    if all(ch in _CN_DIGITS for ch in text):
        # Positional digit spelling is only useful for small cases here.
        if len(text) == 1:
            return _CN_DIGITS[text]
        return None
    total, pending = 0, None
    last_unit = 10000
    for ch in text:
        if ch in _CN_DIGITS:
            if pending is not None and pending != 0:
                return None
            pending = _CN_DIGITS[ch]
        else:
            unit = _CN_UNITS[ch]
            if unit >= last_unit:
                return None
            if pending is None:
                # A leading 十 means 一十; this is invalid after another unit.
                if unit != 10 or total:
                    return None
                pending = 1
            total += pending * unit
            pending = None
            last_unit = unit
    if pending is not None:
        total += pending
    return total if total > 0 else None


def _int_to_roman(n: int) -> str:
    pairs = [(1000, "M"), (900, "CM"), (500, "D"), (400, "CD"),
             (100, "C"), (90, "XC"), (50, "L"), (40, "XL"),
             (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")]
    out = []
    for value, token in pairs:
        count, n = divmod(n, value)
        out.append(token * count)
    return "".join(out)


def roman_to_int(s: str) -> int | None:
    """Convert a canonical, case-insensitive Roman numeral."""
    if not isinstance(s, str):
        return None
    text = s.strip().upper()
    if not text or any(ch not in _ROMAN_VALUES for ch in text):
        return None
    total, previous = 0, 0
    for ch in reversed(text):
        value = _ROMAN_VALUES[ch]
        total += -value if value < previous else value
        previous = max(previous, value)
    return total if total > 0 and _int_to_roman(total) == text else None


_ZERO_WIDTH = "\ufeff\u200b\u200c\u200d\u2060"


def normalize_toc_line(line: str) -> str:
    """Normalize spaces and leaders while retaining title wording and prefixes."""
    if not isinstance(line, str):
        line = str(line)
    s = line.strip(_ZERO_WIDTH + "\r\n")
    s = s.replace("\u3000", " ").replace("\t", " ")
    # An actual ellipsis glyph is common as a single OCR character too.
    s = re.sub(r"…+", " ... ", s)
    # Runs of two or more leader glyphs, optionally separated by spaces.
    s = re.sub(r"(?:[.．·•—－_][ ]*){2,}", " ... ", s)
    def collapse(m: re.Match[str]) -> str:
        return "  " if len(m.group(0)) >= 2 else " "
    s = re.sub(r"[ ]+", collapse, s)
    return s.strip()


_SEPARATORS = r"(?:\.\.\.|…+|·{2,}|•{2,}|//|\s{2,})"
_CHAPTER_CN_RE = re.compile(
    rf"^第\s*(?P<num>[零〇一二两三四五六七八九十百\d]+)\s*[章篇单元部]\s*[:：、.．]?\s*"
    rf"(?P<body>.*?)\s*{_SEPARATORS}\s*(?P<page>\d+)\s*$"
)
_CHAPTER_EN_RE = re.compile(
    rf"^Chapter\s+(?P<num>\d+)\b\s*[:：、.．]?\s*(?P<body>.*?)\s*{_SEPARATORS}\s*"
    rf"(?P<page>\d+)\s*$",
    re.I,
)
_SECTION_RE = re.compile(
    rf"^(?P<num>\d+(?:\.\d+){{1,3}})\s+(?P<body>.*?)\s*{_SEPARATORS}\s*(?P<page>\d+)\s*$"
)
_BACK_NAMES = r"(?:附录(?:\s*[A-Za-z0-9]+)?|参考文献|习题答案|索引|名词解释|Appendix(?:\s*[A-Za-z0-9]+)?)"
_BACKMATTER_RE = re.compile(
    rf"^(?P<title>{_BACK_NAMES}(?:\s*[:：、.．]?\s+.*?|[^\s]*?))\s*{_SEPARATORS}\s*"
    rf"(?P<page>\d+)\s*$",
    re.I,
)
_COMPACT_CHAPTER_RE = re.compile(
    r"^第\s*(?P<num>[零〇一二两三四五六七八九十百\d]+)\s*[章篇单元部]\s*[:：、.．]?\s*"
    r"(?P<body>.+?)\s+(?P<page>\d+)\s*$"
)
_COMPACT_SECTION_RE = re.compile(
    r"^(?P<num>\d+(?:\.\d+){1,3})\s+(?P<body>.+?)\s+(?P<page>\d+)\s*$"
)
_COMPACT_BACKMATTER_RE = re.compile(
    rf"^(?P<title>{_BACK_NAMES}(?:\s*[:：、.．]?\s+.*?|[^\s]*?))\s+(?P<page>\d+)\s*$",
    re.I,
)


def _has_title_text(text: str) -> bool:
    cleaned = re.sub(r"[\s:：、.．,，;；\-—_]+", "", text or "")
    if not cleaned:
        return False
    if re.search(r"[\u3400-\u9fff]", cleaned):
        return True
    return len(re.findall(r"[A-Za-z]", cleaned)) >= 2


def _default_confidence(source: str) -> float:
    if source == "text_layer":
        return 0.98
    if source == "rapidocr":
        return 0.92
    return 0.92


def _toc_entry(kind: str, number: str | None, level: int, title: str, page: int,
               source: str, confidence: float, toc_page_pdf: int | None) -> dict[str, Any]:
    return {
        "level": int(level),
        "kind": kind,
        "number": number,
        "title": title.strip(),
        "printPage": int(page),
        "pdfPage": None,
        "endPrintPage": None,
        "endPdfPage": None,
        "confidence": confidence,
        "source": source,
        "tocPagePdf": toc_page_pdf,
        "warnings": [],
    }


def parse_toc_lines(lines: list[str], source: str = "text_layer",
                    toc_page_pdf: int | None = None, *, line_scores: list[float] | None = None,
                    allow_compact: bool = True) -> list[dict[str, Any]]:
    """Parse normalized TOC lines into standardized entries.

    Regular leader-separated lines win over the compact fallback. The fallback
    accepts only anchored, meaningful, plausible and roughly monotone rows.
    """
    out: list[dict[str, Any]] = []
    last_valid_page: int | None = None
    for i, raw in enumerate(lines or []):
        if not isinstance(raw, str) or not raw.strip():
            continue
        s = normalize_toc_line(raw)
        if not s:
            continue
        score = None
        if line_scores is not None and i < len(line_scores):
            try:
                score = float(line_scores[i])
                if not math.isfinite(score):
                    score = None
            except (TypeError, ValueError):
                score = None
        base_conf = (round(min(0.95, score), 4) if score is not None
                     else _default_confidence(source))

        # 1) Chinese chapter-level rows.
        m = _CHAPTER_CN_RE.match(s)
        if m and _has_title_text(m.group("body")):
            num = cn_to_int(m.group("num"))
            if num is not None:
                title = s[:m.start("body")].rstrip().rstrip(":：、.．").strip() + " " + m.group("body").strip()
                page = int(m.group("page"))
                out.append(_toc_entry("chapter", str(num), 1, title, page, source, base_conf, toc_page_pdf))
                last_valid_page = page
                continue
        # 2) English chapter-level rows.
        m = _CHAPTER_EN_RE.match(s)
        if m and _has_title_text(m.group("body")):
            title = s[:m.start("body")].rstrip().rstrip(":：、.．").strip() + " " + m.group("body").strip()
            page = int(m.group("page"))
            out.append(_toc_entry("chapter", str(int(m.group("num"))), 1, title, page, source, base_conf, toc_page_pdf))
            last_valid_page = page
            continue
        # 3) Back matter must be tried before numeric sections.
        m = _BACKMATTER_RE.match(s)
        if m and _has_title_text(m.group("title")):
            title = m.group("title").strip()
            am = re.match(r"^(?:附录|Appendix)\s*([A-Za-z0-9]+)", title, re.I)
            number = am.group(1) if am else None
            page = int(m.group("page"))
            out.append(_toc_entry("backmatter", number, 1, title, page, source, base_conf, toc_page_pdf))
            last_valid_page = page
            continue
        # 4) Numbered section rows.
        m = _SECTION_RE.match(s)
        if m and _has_title_text(m.group("body")):
            number = m.group("num")
            title = number + " " + m.group("body").strip()
            page = int(m.group("page"))
            level = min(4, len(number.split(".")))
            out.append(_toc_entry("section", number, level, title, page, source, base_conf, toc_page_pdf))
            last_valid_page = page
            continue
        if not allow_compact:
            continue
        # 5) Compact OCR fallback (no leaders, single/irregular spaces only).
        candidates: list[tuple[str, str | None, int, str]] = []
        m = _COMPACT_CHAPTER_RE.match(s)
        if m and _has_title_text(m.group("body")):
            num = cn_to_int(m.group("num"))
            if num is not None:
                title = s[:m.start("body")].rstrip().rstrip(":：、.．").strip() + " " + m.group("body").strip()
                candidates.append(("chapter", str(num), 1, title))
        if not candidates:
            m = _COMPACT_BACKMATTER_RE.match(s)
            if m and _has_title_text(m.group("title")):
                title = m.group("title").strip()
                am = re.match(r"^(?:附录|Appendix)\s*([A-Za-z0-9]+)", title, re.I)
                candidates.append(("backmatter", am.group(1) if am else None, 1, title))
        if not candidates:
            m = _COMPACT_SECTION_RE.match(s)
            if m and _has_title_text(m.group("body")):
                number = m.group("num")
                candidates.append(("section", number, min(4, len(number.split("."))),
                                   number + " " + m.group("body").strip()))
        if not candidates:
            continue
        kind, number, level, title = candidates[0]
        # The last whitespace-delimited token is the candidate page number.
        pm = re.search(r"(\d+)\s*$", s)
        if not pm:
            continue
        page = int(pm.group(1))
        if not (1 <= page <= 1500):
            continue
        if 1900 <= page <= 2099 and "页" not in s:
            continue
        if last_valid_page is not None and page < last_valid_page - 1:
            continue
        conf = round(min(base_conf, 0.80), 4)
        out.append(_toc_entry(kind, number, level, title, page, source, conf, toc_page_pdf))
        last_valid_page = page
    return out


_TOC_TITLE_LINE_RE = re.compile(r"^(?:目\s*录|contents)$", re.I)


def _is_toc_title_line(line: str) -> bool:
    s = normalize_toc_line(line)
    return bool(_TOC_TITLE_LINE_RE.match(s))


def is_toc_page_candidate(lines: list[str]) -> tuple[bool, float]:
    """Score a page as a TOC page using title, page rows, leaders and parses."""
    rows = [normalize_toc_line(x) for x in (lines or []) if isinstance(x, str) and x.strip()]
    if not rows:
        return False, 0.0
    score = 0.0
    if any(_TOC_TITLE_LINE_RE.match(r) for r in rows):
        score += 0.45
    trailing = sum(bool(re.search(r"(?<!\d)(\d{1,4})\s*$", r) and 1 <= int(re.search(r"(\d{1,4})\s*$", r).group(1)) <= 2000)
                   for r in rows)
    if trailing:
        score += 0.35 * (trailing / len(rows))
    separated = sum(bool(re.search(r"\.\.\.|…|//|\s{2,}", r)) for r in rows)
    if separated:
        score += 0.25 * (separated / len(rows))
    parsed = parse_toc_lines(rows, source="text_layer", allow_compact=True)
    chapter_or_section = [e for e in parsed if e["kind"] in ("chapter", "section")]
    if len(chapter_or_section) >= 3:
        score += 0.45
    score = round(min(1.0, score), 6)
    return score >= 0.50, score


# ---------------------------------------------------------------------------
# Cache and fingerprints
# ---------------------------------------------------------------------------

def compute_pdf_fingerprint(pdf_path: Path, page_count: int | None = None) -> dict[str, int]:
    p = Path(pdf_path)
    stat = p.stat()
    if page_count is None:
        fitz = _load_pymupdf()
        with fitz.open(p) as doc:
            page_count = len(doc)
    return {"size": int(stat.st_size), "mtimeNs": int(stat.st_mtime_ns), "pageCount": int(page_count)}


_CACHE_REQUIRED = {
    "schemaVersion", "bookId", "title", "pdfPath", "pdfFingerprint", "generatedAt",
    "method", "tocPagesPdf", "pdfPageOffset", "offsetConfidence", "offsetSamples",
    "chapterOverrides", "entries", "warnings",
}


def load_toc_cache(cache_path: Path, expected_fingerprint: dict) -> dict[str, Any] | None:
    p = Path(cache_path)
    try:
        if not p.is_file():
            return None
        payload = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("schemaVersion") != SCHEMA_VERSION:
            return None
        if not _CACHE_REQUIRED.issubset(payload):
            return None
        if payload.get("pdfFingerprint") != expected_fingerprint:
            return None
        if not isinstance(payload.get("entries"), list) or not isinstance(payload.get("warnings"), list):
            return None
        return payload
    except (OSError, ValueError, TypeError):
        return None


def save_toc_cache(cache_path: Path, payload: dict) -> None:
    """Write UTF-8 JSON beside the destination and atomically replace it."""
    p = Path(cache_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=p.name + ".", suffix=".tmp", dir=str(p.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, p)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Entry ranges and sequence validation
# ---------------------------------------------------------------------------

def _resolve_offset(number: str | None, default_offset: int, overrides: dict[str, int] | None) -> int:
    if overrides and number is not None:
        key = str(number).strip()
        if key in overrides:
            return int(overrides[key])
        if "." in key:
            top = key.split(".", 1)[0]
            if top in overrides:
                return int(overrides[top])
    return int(default_offset)


def _add_warning(entry: dict[str, Any], code: str) -> None:
    ws = entry.setdefault("warnings", [])
    if code not in ws:
        ws.append(code)


def fill_entry_ranges(entries: list[dict], default_offset: int,
                      chapter_overrides: dict[str, int] | None = None, *,
                      page_count: int | None = None) -> list[dict[str, Any]]:
    """Fill PDF starts and hierarchical closed ranges, without mutating inputs."""
    overrides = chapter_overrides or {}
    rows = [dict(e) for e in entries]
    for e in rows:
        e["warnings"] = [w for w in (e.get("warnings") or []) if w not in (SAME_PAGE_WARNING, LAST_OPEN_WARNING)]
    # Resolve every start page first: a parent's PDF range needs the already
    # resolved PDF page of its following sibling, not its raw print page.
    for e in rows:
        num = e.get("number")
        print_page = e.get("printPage")
        if print_page is not None:
            try:
                e["printPage"] = int(print_page)
                e["pdfPage"] = e["printPage"] + _resolve_offset(None if num is None else str(num), default_offset, overrides)
            except (TypeError, ValueError):
                e["printPage"] = None
        if e.get("pdfPage") is not None:
            try:
                e["pdfPage"] = int(e["pdfPage"])
            except (TypeError, ValueError):
                e["pdfPage"] = None
    for i, e in enumerate(rows):
        e["endPrintPage"] = None
        e["endPdfPage"] = None
        level = int(e.get("level") or 1)
        nxt = next((rows[j] for j in range(i + 1, len(rows)) if int(rows[j].get("level") or 1) <= level), None)
        if nxt is None:
            _add_warning(e, LAST_OPEN_WARNING)
            # The final open range is deliberately not extended to page_count.
            continue
        same = False
        cur_print, next_print = e.get("printPage"), nxt.get("printPage")
        if cur_print is not None and next_print is not None:
            if next_print == cur_print:
                e["endPrintPage"] = cur_print
                same = True
            else:
                e["endPrintPage"] = int(next_print) - 1
        cur_pdf, next_pdf = e.get("pdfPage"), nxt.get("pdfPage")
        if cur_pdf is not None and next_pdf is not None:
            if next_pdf == cur_pdf:
                e["endPdfPage"] = cur_pdf
                same = True
            else:
                e["endPdfPage"] = int(next_pdf) - 1
        if same:
            _add_warning(e, SAME_PAGE_WARNING)
    return rows


def validate_toc_sequence(entries: list[dict]) -> list[str]:
    """Report regressions, missing chapter numbers and duplicate siblings."""
    warnings: list[str] = []
    # Each group is keyed by its level and nearest preceding lower-level entry.
    groups: dict[tuple[int, int | None], list[dict]] = {}
    ancestors: dict[int, int] = {}
    for idx, e in enumerate(entries):
        level = int(e.get("level") or 1)
        parent = None if level == 1 else ancestors.get(level - 1)
        if level > 1 and parent is None:
            # Skipped levels are grouped directly under the nearest shallower row.
            for lv in range(level - 1, 0, -1):
                if lv in ancestors:
                    parent = ancestors[lv]
                    break
        groups.setdefault((level, parent), []).append(e)
        ancestors[level] = idx
        for deeper in [k for k in ancestors if k > level]:
            del ancestors[deeper]
    for (level, _parent), rows in groups.items():
        seen_numbers: set[str] = set()
        prev: dict | None = None
        for e in rows:
            title = str(e.get("title", ""))
            num = e.get("number")
            num_key = None if num is None else str(num)
            if num_key is not None and num_key in seen_numbers:
                page = e.get("printPage") if e.get("printPage") is not None else e.get("pdfPage")
                warnings.append(f"DUPLICATE_ENTRY: {title} (page {page})")
            elif level == 1 and e.get("kind") == "chapter" and prev is not None and prev.get("kind") == "chapter":
                pnum, cnum = prev.get("number"), num_key
                if pnum is not None and cnum is not None and str(pnum).isdigit() and cnum.isdigit():
                    if int(cnum) > int(pnum) + 1:
                        warnings.append(f"CHAPTER_GAP: {pnum} -> {cnum}")
            if prev is not None:
                pv, cv = prev.get("printPage"), e.get("printPage")
                if pv is None or cv is None:
                    pv, cv = prev.get("pdfPage"), e.get("pdfPage")
                if pv is not None and cv is not None:
                    try:
                        if int(cv) < int(pv):
                            warnings.append(f"PAGE_REGRESSION: {title} ({int(pv)} -> {int(cv)})")
                    except (TypeError, ValueError):
                        pass
            if num_key is not None:
                seen_numbers.add(num_key)
            prev = e
    return list(dict.fromkeys(warnings))


def _dedupe(items: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(x for x in items if x))


# ---------------------------------------------------------------------------
# Tier 1/2: native metadata and embedded text
# ---------------------------------------------------------------------------

_FRONT_TOKENS = ("封面", "版权", "前言", "序言", "序", "目录", "扉页", "书名页", "内容简介")
_FRONT_EN = re.compile(r"^(?:cover|title\s*page|copyright|preface|foreword|contents|table\s+of\s+contents|front\s*matter)\b", re.I)
_CHAPTER_PREFIX = re.compile(r"^第\s*([零〇一二两三四五六七八九十百\d]+)\s*[章篇单元部]")
_EN_CHAPTER_PREFIX = re.compile(r"^Chapter\s+(\d+)\b", re.I)
_SECTION_PREFIX = re.compile(r"^(\d+(?:\.\d+){1,3})(?=\s|$|[、.．:：])")
_CHAPTER_ORDINAL = re.compile(r"^第\s*([一二两三四五六七八九十百\d]+)\s*节")
_BACK_PREFIX = re.compile(r"^(?:附录|参考文献|习题答案|索引|名词解释|Appendix)", re.I)
_BOOKMARK_BACK = re.compile(r"^(附录|参考文献|习题答案|索引|名词解释|Appendix)", re.I)


def _is_front_matter(title: str) -> bool:
    t = normalize_toc_line(title)
    if not t:
        return False
    if _FRONT_EN.match(t):
        return True
    for tok in _FRONT_TOKENS:
        if t == tok:
            return True
        if t.startswith(tok) and len(t) > len(tok) and t[len(tok)] in " \t:：、.．·—-（(":
            return True
    return False


def _classify_title(raw_title: str, raw_level: int) -> tuple[str, str | None, int, str]:
    """Return (kind, normalized number, level, normalized title)."""
    title = re.sub(r"\s+", " ", _ZERO_WIDTH and str(raw_title).strip(_ZERO_WIDTH)).strip()
    m = _CHAPTER_PREFIX.match(title)
    if m:
        n = cn_to_int(m.group(1))
        return "chapter", (str(n) if n is not None else None), 1, title
    m = _EN_CHAPTER_PREFIX.match(title)
    if m:
        return "chapter", str(int(m.group(1))), 1, title
    if _BACK_PREFIX.match(title):
        am = re.match(r"^(?:附录|Appendix)\s*([A-Za-z0-9]+)", title, re.I)
        return "backmatter", (am.group(1) if am else None), 1, title
    m = _CHAPTER_ORDINAL.match(title)
    if m:
        return "section", None, 2, title
    m = _SECTION_PREFIX.match(title)
    if m:
        num = m.group(1)
        return "section", num, min(4, len(num.split("."))), title
    # Generic bookmarks inherit their native depth (clamped to the plugin's 4 levels).
    try:
        native_depth = max(1, int(raw_level))
    except (TypeError, ValueError):
        native_depth = 1
    return "section", None, min(4, native_depth), title


def _page_labels_offset(doc: Any) -> int | None:
    """Infer offset from the first usable decimal PageLabels rule."""
    try:
        labels = doc.get_page_labels() or []
    except Exception:
        return None
    rules = [r for r in labels if isinstance(r, dict)]
    # Prefer a decimal rule that starts at printed page 1.
    chosen = next((r for r in rules if str(r.get("style", "")).upper() == "D"
                   and int(r.get("firstpagenum", 1) or 1) == 1), None)
    if chosen is None:
        chosen = next((r for r in rules if str(r.get("style", "")).upper() == "D"), None)
    if chosen is None:
        return None
    try:
        start = int(chosen.get("startpage", 0))
        first = int(chosen.get("firstpagenum", 1) or 1)
    except (TypeError, ValueError):
        return None
    offset = start - (first - 1)
    return offset if offset >= 0 else None


def probe_bookmarks_and_labels(doc: Any) -> tuple[list[dict[str, Any]], int | None, list[str]]:
    """Tier 1: convert useful native bookmarks and/or decimal PageLabels."""
    offset = _page_labels_offset(doc)
    warnings: list[str] = []
    try:
        toc = doc.get_toc(simple=False) or []
    except Exception:
        toc = []
    try:
        page_count = len(doc)
    except Exception:
        page_count = None
    valid: list[tuple[int, str, int]] = []
    invalid = 0
    for item in toc:
        if not isinstance(item, (list, tuple)) or len(item) < 3:
            invalid += 1
            continue
        raw_level, raw_title, raw_page = item[0], item[1], item[2]
        try:
            page = int(raw_page)
            level = int(raw_level)
        except (TypeError, ValueError):
            invalid += 1
            continue
        if isinstance(raw_page, bool) or page < 1 or (page_count is not None and page > page_count):
            invalid += 1
            continue
        valid.append((level, str(raw_title), page))
    if invalid:
        warnings.append(f"INVALID_BOOKMARKS_DROPPED: {invalid}")
    if len(valid) < 2 and not valid:
        return [], offset, warnings
    front_count = 0
    entries: list[dict[str, Any]] = []
    for raw_level, title, page in valid:
        if _is_front_matter(title):
            front_count += 1
            continue
        kind, number, level, title_norm = _classify_title(title, raw_level)
        print_page = page - offset if offset is not None and page - offset >= 1 else None
        entries.append({
            "level": level,
            "kind": kind,
            "number": number,
            "title": title_norm,
            "printPage": print_page,
            "pdfPage": page,
            "endPrintPage": None,
            "endPdfPage": None,
            "confidence": 0.98,
            "source": "bookmark",
            "tocPagePdf": None,
            "warnings": [],
        })
    if front_count:
        warnings.append(f"FRONT_MATTER_FILTERED: {front_count}")
    # Tier 1 succeeds only with at least two valid, useful bookmarks.
    if len(entries) < 2:
        return [], offset, warnings
    return entries, offset, warnings


_WORD_CHAR_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")


def _effective_char_count(text: str) -> int:
    return len(_WORD_CHAR_RE.findall(text or ""))


def probe_text_layer(doc: Any, max_front_pages: int = 25) -> dict[str, Any] | None:
    """Tier 2: locate and parse TOC pages in the embedded text layer."""
    total_pages = len(doc)
    limit = min(max(0, int(max_front_pages)), total_pages)
    if limit == 0:
        return None
    texts: list[tuple[int, str]] = []
    substantive = 0
    for i in range(limit):
        try:
            text = doc[i].get_text("text") or ""
        except Exception:
            text = ""
        texts.append((i + 1, text))
        if _effective_char_count(text) >= 30:
            substantive += 1
    if substantive < 2:
        return None

    toc_pages: list[int] = []
    entries: list[dict[str, Any]] = []
    page_confidences: list[float] = []
    misses = 0
    saw_header_grace = False
    for page_num, text in texts:
        lines = text.splitlines()
        candidate, _score = is_toc_page_candidate(lines)
        parsed = parse_toc_lines(lines, source="text_layer", toc_page_pdf=page_num,
                                 allow_compact=True) if candidate else []
        if candidate and parsed:
            toc_pages.append(page_num)
            entries.extend(parsed)
            conf = sum(float(e["confidence"]) for e in parsed) / len(parsed)
            page_confidences.append(conf)
            misses = 0
            saw_header_grace = False
            continue
        if toc_pages:
            title_only = any(_is_toc_title_line(x) for x in lines) and not parsed
            if title_only and not saw_header_grace:
                # A standalone heading promises one more look-ahead page.
                saw_header_grace = True
                misses = 0
            else:
                saw_header_grace = False
                misses += 1
            if misses >= 2:
                break
    warnings = validate_toc_sequence(entries)
    avg_conf = round(sum(page_confidences) / len(page_confidences), 4) if page_confidences else 0.0
    return {
        "tocPagesPdf": toc_pages,
        "entries": entries,
        "warnings": warnings,
        "hasTextLayer": True,
        "avgConfidence": avg_conf,
    }


# ---------------------------------------------------------------------------
# Tier 3: lightweight local OCR over TOC pages
# ---------------------------------------------------------------------------

def _load_ocr_engine() -> Any:
    """Load either RapidOCR generation, raising a stable, catchable code."""
    RapidOCR = None
    try:
        mod = importlib.import_module("rapidocr")
        RapidOCR = getattr(mod, "RapidOCR", None)
    except Exception:
        pass
    if RapidOCR is None:
        try:
            mod = importlib.import_module("rapidocr_onnxruntime")
            RapidOCR = getattr(mod, "RapidOCR", None)
        except Exception:
            pass
    if RapidOCR is None:
        raise TocOcrUnavailableError(OCR_UNAVAILABLE)
    try:
        return RapidOCR()
    except Exception as exc:
        raise TocOcrUnavailableError(OCR_UNAVAILABLE) from exc


def _normalize_ocr_raw(raw: Any) -> list[tuple[Any, str, float]]:
    """Normalize old/new RapidOCR outputs and injected fake engine outputs."""
    if raw is None:
        return []
    # Older API: ``engine(img) -> (result_list, elapsed)``.
    if isinstance(raw, tuple) and len(raw) == 2:
        raw = raw[0]
    if raw is None:
        return []
    # Newer API exposes output attributes instead of a plain list.
    if hasattr(raw, "boxes") and hasattr(raw, "txts"):
        boxes = getattr(raw, "boxes", None) or []
        texts = getattr(raw, "txts", None) or []
        scores = getattr(raw, "scores", None) or []
        out: list[tuple[Any, str, float]] = []
        for i, (box, text) in enumerate(zip(boxes, texts)):
            score = scores[i] if i < len(scores) else 0.0
            try:
                score = float(score)
            except (TypeError, ValueError):
                score = 0.0
            out.append((box, str(text), score))
        return out
    if isinstance(raw, dict):
        texts = raw.get("txts") or raw.get("texts") or []
        boxes = raw.get("boxes") or raw.get("dt_boxes") or []
        scores = raw.get("scores") or []
    else:
        try:
            raw = list(raw)
        except TypeError:
            return []
        if not raw:
            return []
        # A single ``(bbox, text, score)`` triple is not expected from a real
        # engine, but accepting it costs nothing for simple injected fakes.
        if len(raw) == 3 and isinstance(raw[1], str):
            raw = [raw]
        out = []
        for item in raw:
            if isinstance(item, dict):
                box = item.get("box") or item.get("bbox")
                text = item.get("text", item.get("txt", ""))
                score = item.get("score", 0.0)
            else:
                try:
                    box, text, score = item[0], item[1], item[2]
                except (TypeError, ValueError, IndexError):
                    continue
            try:
                score = float(score)
            except (TypeError, ValueError):
                score = 0.0
            out.append((box, str(text), score))
        return out
    out = []
    for i, text in enumerate(texts):
        box = boxes[i] if i < len(boxes) else None
        score = scores[i] if i < len(scores) else 0.0
        try:
            score = float(score)
        except (TypeError, ValueError):
            score = 0.0
        out.append((box, str(text), score))
    return out


def _run_ocr(engine: Any, image: Any, *, low_threshold: bool = False) -> list[tuple[Any, str, float]]:
    # The legacy onnxruntime generation retains detector thresholds on the
    # instance. Pass them explicitly on every call so a low-threshold retry
    # cannot leak into later pages.
    legacy = type(engine).__module__.startswith("rapidocr_onnxruntime")
    if legacy:
        if low_threshold:
            opts = {"box_thresh": 0.2, "text_score": 0.1, "unclip_ratio": 2.0}
        else:
            opts = {"box_thresh": 0.5, "text_score": 0.5, "unclip_ratio": 1.6}
        return _normalize_ocr_raw(engine(image, **opts))
    try:
        return _normalize_ocr_raw(engine(image))
    except TypeError as exc:
        # Some legacy engines accepted a keyword argument only.
        if "positional" not in str(exc).lower() and "argument" not in str(exc).lower():
            raise
        return _normalize_ocr_raw(engine(img=image))


def _bbox_xy(bbox: Any) -> tuple[float, float, float, float]:
    """Return x0,y0,x1,y1 from four-point or flat boxes."""
    if bbox is None:
        return 0.0, 0.0, 0.0, 0.0
    try:
        coords = bbox.tolist() if hasattr(bbox, "tolist") else bbox
        if len(coords) == 4 and all(isinstance(v, (int, float)) or hasattr(v, "item") for v in coords):
            vals = [float(v) for v in coords]
            return vals[0], vals[1], vals[2], vals[3]
        xs = [float(point[0]) for point in coords]
        ys = [float(point[1]) for point in coords]
        return min(xs), min(ys), max(xs), max(ys)
    except (TypeError, ValueError, IndexError):
        return 0.0, 0.0, 0.0, 0.0


def _cluster_ocr_rows(items: list[Any]) -> list[tuple[str, float]]:
    """Cluster OCR boxes into logical rows and retain a text-weighted score."""
    measured: list[dict[str, Any]] = []
    for item in items or []:
        try:
            bbox, text, score = item[0], item[1], item[2]
        except (TypeError, ValueError, IndexError):
            continue
        text = str(text).strip()
        if not text:
            continue
        x0, y0, x1, y1 = _bbox_xy(bbox)
        try:
            score = float(score)
        except (TypeError, ValueError):
            score = 0.0
        height = abs(y1 - y0)
        measured.append({"x0": x0, "x1": max(x1, x0), "y0": y0, "y1": y1,
                         "y_mid": (y0 + y1) / 2.0, "height": height,
                         "text": text, "score": score})
    if not measured:
        return []
    heights = sorted(max(0.0, m["height"]) for m in measured)
    median_h = heights[len(heights) // 2]
    if median_h <= 0:
        median_h = 1.0
    tol = 0.6 * median_h
    measured.sort(key=lambda m: (m["y_mid"], m["x0"]))
    rows: list[list[dict[str, Any]]] = []
    sums: list[float] = []
    for m in measured:
        if rows:
            avg_y = sums[-1] / len(rows[-1])
            if abs(m["y_mid"] - avg_y) <= tol:
                rows[-1].append(m)
                sums[-1] += m["y_mid"]
                continue
        rows.append([m])
        sums.append(m["y_mid"])
    out: list[tuple[str, float]] = []
    for row in rows:
        row.sort(key=lambda m: m["x0"])
        text = ""
        prev_x1: float | None = None
        prev_text = ""
        weighted_score = 0.0
        weight = 0
        for m in row:
            cur = m["text"]
            if text:
                gap = m["x0"] - (prev_x1 if prev_x1 is not None else m["x0"])
                if gap > 1.5 * median_h:
                    text += "  "
                else:
                    cjk_prev = bool(re.search(r"[\u3400-\u9fff]$", prev_text))
                    cjk_cur = bool(re.match(r"^[\u3400-\u9fff]", cur))
                    if not (cjk_prev and cjk_cur):
                        text += " "
            text += cur
            prev_x1 = m["x1"]
            prev_text = cur
            n = len(re.sub(r"\s", "", cur))
            weighted_score += m["score"] * n
            weight += n
        out.append((text, (weighted_score / weight) if weight else 0.0))
    return out


def cluster_ocr_lines(items: list[Any]) -> list[str]:
    """Public helper: merge OCR boxes into top-to-bottom logical lines."""
    return [text for text, _score in _cluster_ocr_rows(items)]


def split_two_column_gray(gray_arr: Any) -> list[tuple[str, Any]]:
    """Detect a central low-density gutter and split into left/right columns."""
    import numpy as np
    arr = np.asarray(gray_arr)
    if arr.ndim == 3:
        arr = arr[:, :, 0]
    if arr.ndim != 2 or arr.shape[0] < 1 or arr.shape[1] < 1:
        return [("full", arr)]
    h, w = arr.shape
    dark = arr < 200
    mean_dark = float(dark.mean())
    if mean_dark <= 0 or w < 4:
        return [("full", arr)]
    density = dark.mean(axis=0)
    lo = int(math.floor(0.42 * w))
    hi = int(math.ceil(0.58 * w)) - 1
    lo = max(0, min(lo, w - 1))
    hi = max(lo, min(hi, w - 1))
    low = density < mean_dark * 0.15
    best: tuple[int, int] | None = None
    i = lo
    while i <= hi:
        if not low[i]:
            i += 1
            continue
        start = i
        while i <= hi and low[i]:
            i += 1
        end = i - 1
        if best is None or (end - start) > (best[1] - best[0]):
            best = (start, end)
    if best is None:
        return [("full", arr)]
    run_width = best[1] - best[0] + 1
    if run_width < max(1, int(math.ceil(0.02 * w))):
        return [("full", arr)]
    mid_x = (best[0] + best[1] + 1) // 2
    if mid_x <= 0 or mid_x >= w:
        return [("full", arr)]
    left = arr[:, :mid_x]
    right = arr[:, mid_x:]
    if float((left < 200).mean()) < 0.008 or float((right < 200).mean()) < 0.008:
        return [("full", arr)]
    return [("left", left), ("right", right)]


def _render_gray(page: Any, dpi: int, clip: Any = None) -> Any:
    fitz = _load_pymupdf()
    np = importlib.import_module("numpy")
    kwargs: dict[str, Any] = {"colorspace": fitz.csGRAY, "alpha": False}
    if clip is not None:
        kwargs["clip"] = clip
    pix = page.get_pixmap(matrix=fitz.Matrix(dpi / 72.0, dpi / 72.0), **kwargs)
    raw = np.frombuffer(pix.samples, dtype=np.uint8)
    stride = int(getattr(pix, "stride", pix.width))
    rows = raw.reshape(pix.height, stride)
    return rows[:, :pix.width].copy()


def _toc_gray_passes_prefilter(gray: Any) -> bool:
    """Cheaply reject blank-backed, near-empty and dark full-bleed scans.

    Scanned books often have an almost-white paper background with tiny
    scanner marks or a dark cover image. A fixed ink threshold misclassifies
    both as content. Judge ink against the page's own paper brightness instead
    and require meaningful contrast and a TOC-compatible ink coverage.
    """
    np = importlib.import_module("numpy")
    arr = np.asarray(gray)
    if arr.ndim == 3:
        arr = arr[:, :, 0]
    if arr.size == 0:
        return False
    bg = float(np.percentile(arr, 85))
    ink = arr < min(200.0, bg - 35.0)
    ink_ratio = float(ink.mean())
    return not (float(arr.std()) < 12.0 or ink_ratio < 0.003 or ink_ratio > 0.35)


def _crop_to_ocr_ink(gray: Any, margin: int = 16) -> Any:
    """Crop a grayscale scan to its adaptive-ink bounding box plus a margin."""
    np = importlib.import_module("numpy")
    arr = np.asarray(gray)
    if arr.ndim == 3:
        arr = arr[:, :, 0]
    if arr.ndim != 2 or arr.size == 0:
        return np.ascontiguousarray(arr)
    bg = float(np.percentile(arr, 85))
    ink = arr < min(200.0, bg - 35.0)
    if not bool(ink.any()):
        return np.ascontiguousarray(arr)
    ys, xs = np.nonzero(ink)
    h, w = arr.shape
    y0 = max(0, int(ys.min()) - int(margin))
    y1 = min(h, int(ys.max()) + 1 + int(margin))
    x0 = max(0, int(xs.min()) - int(margin))
    x1 = min(w, int(xs.max()) + 1 + int(margin))
    return np.ascontiguousarray(arr[y0:y1, x0:x1])


def _ocr_text_ends_with_page_number(text: Any) -> bool:
    """Whether one OCR box ends in a plausible printed page number."""
    s = str(text or "").strip()
    if not s or re.fullmatch(r"\d+(?:[.．]\d+)+", s):
        return False
    match = re.search(r"(\d{1,4})\s*$", s)
    return bool(match and 1 <= int(match.group(1)) <= 1500)


def _ocr_columns(engine: Any, gray: Any, *, low_threshold: bool = False) -> tuple[list[str], list[float], float]:
    """OCR once, then cluster raw boxes in column reading order.

    Splitting the bitmap into two tall columns made RapidOCR upscale each
    narrow half and run detection/recognition twice. Instead, keep one full
    page inference and use the OCR geometry to read the columns in order.
    """
    np = importlib.import_module("numpy")
    parts = split_two_column_gray(gray)
    h, w = np.asarray(gray).shape[:2]
    rows: list[tuple[str, float]]
    # Prefer the gutter midpoint already found by the public split helper;
    # when it reports a single column, test the page centre geometrically.
    split_x = float(parts[0][1].shape[1]) if len(parts) == 2 else w / 2.0
    raw = _run_ocr(engine, np.ascontiguousarray(gray), low_threshold=low_threshold)
    spanning = []
    left = []
    right = []
    for item in raw:
        x0, _y0, x1, _y1 = _bbox_xy(item[0])
        if x0 < 0.45 * w and x1 > 0.55 * w:
            spanning.append(item)
        elif (x0 + x1) / 2.0 < split_x:
            left.append(item)
        else:
            right.append(item)
    two_columns = False
    if len(left) >= 6 and len(right) >= 6:
        left_inside = sum(1 for it in left if _bbox_xy(it[0])[2] <= 0.53 * w) / len(left)
        right_inside = sum(1 for it in right if _bbox_xy(it[0])[0] >= 0.47 * w) / len(right)
        if left_inside >= 0.70 and right_inside >= 0.70:
            left_pages = sum(1 for it in left if _ocr_text_ends_with_page_number(it[1]))
            right_pages = sum(1 for it in right if _ocr_text_ends_with_page_number(it[1]))
            page_number_signal = left_pages >= 2 and right_pages >= 2
            geometry_signal = len(left) >= 10 and len(right) >= 10 and left_inside >= 0.85 and right_inside >= 0.85
            two_columns = page_number_signal or geometry_signal
    if two_columns:
        rows = _cluster_ocr_rows(spanning) + _cluster_ocr_rows(left) + _cluster_ocr_rows(right)
    else:
        # Conservative fallback: a wide or ordinary single-column page is
        # clustered as a whole and never cut through its text lines.
        rows = _cluster_ocr_rows(raw)
    lines: list[str] = []
    scores: list[float] = []
    total_weight = 0
    total_score = 0.0
    for text, row_score in rows:
        lines.append(text)
        scores.append(row_score)
        n = len(text.replace(" ", ""))
        total_weight += n
        total_score += row_score * n
    page_conf = (total_score / total_weight) if total_weight else 0.0
    return lines, scores, float(page_conf)


def _is_ocr_title(lines: Iterable[str]) -> bool:
    for line in lines:
        s = re.sub(r"\s+", "", line or "")
        if re.search(r"^(?:目录|contents)$", s, re.I) or re.search(r"目\s*录", line or ""):
            return True
    return False


def _toc_header_region_candidate(engine: Any, page: Any, page_num: int) -> bool:
    """Cheaply screen the upper-left header for TOC title or entries."""
    fitz = _load_pymupdf()
    rect = page.rect
    clip = fitz.Rect(
        rect.x0 + 0.03 * rect.width,
        rect.y0 + 0.02 * rect.height,
        rect.x0 + 0.55 * rect.width,
        rect.y0 + 0.22 * rect.height,
    )
    region = _render_gray(page, 100, clip=clip)
    rows = _cluster_ocr_rows(_run_ocr(engine, region))
    lines = [text for text, _score in rows]
    joined = "".join("".join(str(line).split()) for line in lines).lower()
    if "目录" in joined or "contents" in joined:
        return True
    region_entries = parse_toc_lines(
        lines, source="rapidocr", toc_page_pdf=page_num,
        line_scores=[score for _text, score in rows], allow_compact=True,
    )
    return len(region_entries) >= 2


def _ocr_one_toc_page(engine: Any, page: Any, page_num: int, dpi: int) -> dict[str, Any]:
    gray = _render_gray(page, dpi)
    lines, scores, conf = _ocr_columns(engine, _crop_to_ocr_ink(gray))
    parsed = parse_toc_lines(lines, source="rapidocr", toc_page_pdf=page_num,
                             line_scores=scores, allow_compact=True)
    has_title = _is_ocr_title(lines)
    candidate, _ = is_toc_page_candidate(lines)
    # Three or more parsed entries are already useful signal; only spend a
    # second high-resolution pass on weak/empty pages where it can add value.
    if dpi < 200 and ((not parsed and has_title) or (conf < 0.72 and len(parsed) < 3)):
        # Retry this one weak page at exactly 200 DPI and keep the better result.
        retry_gray = _render_gray(page, 200)
        r_lines, r_scores, r_conf = _ocr_columns(engine, _crop_to_ocr_ink(retry_gray))
        r_parsed = parse_toc_lines(r_lines, source="rapidocr", toc_page_pdf=page_num,
                                   line_scores=r_scores, allow_compact=True)
        r_title = _is_ocr_title(r_lines)
        r_candidate, _ = is_toc_page_candidate(r_lines)
        if (len(r_parsed), r_conf) > (len(parsed), conf):
            lines, scores, conf, parsed, has_title, candidate = (
                r_lines, r_scores, r_conf, r_parsed, r_title, r_candidate)
            dpi = 200
    if not parsed and has_title:
        # Small isolated page numbers (and dotted leaders) are sometimes below
        # the legacy detector's default box threshold. Retry the title-bearing
        # page with a lower threshold before giving up.
        low_gray = _crop_to_ocr_ink(_render_gray(page, dpi))
        l_lines, l_scores, l_conf = _ocr_columns(engine, low_gray, low_threshold=True)
        l_parsed = parse_toc_lines(l_lines, source="rapidocr", toc_page_pdf=page_num,
                                   line_scores=l_scores, allow_compact=True)
        if l_parsed and (len(l_parsed), l_conf) > (len(parsed), conf):
            lines, scores, conf, parsed = l_lines, l_scores, l_conf, l_parsed
            has_title = _is_ocr_title(lines)
            candidate, _ = is_toc_page_candidate(lines)
    return {"lines": lines, "scores": scores, "parsed": parsed, "avgConfidence": float(conf),
            "hasTitle": has_title, "candidate": candidate, "dpi": dpi}


def probe_toc_rapidocr(pdf_path: Path, max_front_pages: int = 25, dpi: int = 150,
                       ocr_engine: Any = None) -> dict[str, Any]:
    """Tier 3: OCR only promising front-matter pages with local RapidOCR."""
    fitz = _load_pymupdf()
    engine = ocr_engine if ocr_engine is not None else _load_ocr_engine()
    toc_pages: list[int] = []
    entries: list[dict[str, Any]] = []
    page_confs: list[float] = []
    with fitz.open(Path(pdf_path)) as doc:
        limit = min(max(0, int(max_front_pages)), len(doc))
        misses = 0
        last_was_toc = False
        for idx in range(limit):
            page_num = idx + 1
            page = doc[idx]
            # A cheap 72-DPI grayscale pass rejects blank backed pages before
            # paying for OCR. Near-blank pages inside TOC runs are skipped
            # without counting as misses, so a blank verso cannot end a scan.
            preview = _render_gray(page, 72)
            if not _toc_gray_passes_prefilter(preview):
                last_was_toc = False
                continue
            # A confirmed TOC page guarantees one full-page look-ahead even
            # when the continuation has no repeated "目录" heading. Other
            # pages must pass a cheap header-region OCR screen first.
            allow_full = last_was_toc or _toc_header_region_candidate(engine, page, page_num)
            if not allow_full:
                last_was_toc = False
                if toc_pages:
                    misses += 1
                    if misses >= 2:
                        break
                continue
            result = _ocr_one_toc_page(engine, page, page_num, int(dpi))
            if result is not None and result["candidate"] and result["parsed"]:
                toc_pages.append(page_num)
                entries.extend(result["parsed"])
                page_confs.append(result["avgConfidence"])
                misses = 0
                last_was_toc = True
                continue
            last_was_toc = False
            if toc_pages:
                if result is not None and result["hasTitle"] and not result["parsed"]:
                    # Heading-only page: allow one look-ahead without stopping.
                    misses = 0
                else:
                    misses += 1
                if misses >= 2:
                    break
    warnings = validate_toc_sequence(entries)
    avg_conf = round(sum(page_confs) / len(page_confs), 4) if page_confs else 0.0
    return {
        "tocPagesPdf": toc_pages,
        "entries": entries,
        "warnings": warnings,
        "avgConfidence": avg_conf,
        "engine": "rapidocr",
    }


# ---------------------------------------------------------------------------
# Header/footer page-offset calibration
# ---------------------------------------------------------------------------

_STRIP_NUMBER_RE = re.compile(r"^[\-—–－·•\s]*(\d{1,4})[\-—–－·•\s]*$")


def _strip_numbers_from_text(text: str, page_count: int) -> list[int]:
    out: list[int] = []
    for raw in (text or "").splitlines():
        s = raw.strip()
        if not s or any(tok in s for tok in ("章", "节", "第", ":", "：", "(", ")", "（", "）")):
            continue
        m = _STRIP_NUMBER_RE.match(s)
        if not m:
            continue
        n = int(m.group(1))
        if not (1 <= n <= page_count):
            continue
        if 1900 <= n <= 2099 and n > page_count:
            continue
        if n not in out:
            out.append(n)
    return out


def _strip_numbers_from_items(items: list[tuple[Any, str, float]],
                              page_count: int) -> list[tuple[int, float]]:
    found: dict[int, float] = {}
    for _bbox, text, score in items:
        s = str(text).strip()
        if not s or any(tok in s for tok in ("章", "节", "第", ":", "：", "(", ")", "（", "）")):
            continue
        m = _STRIP_NUMBER_RE.match(s)
        if not m:
            continue
        n = int(m.group(1))
        if not (1 <= n <= page_count):
            continue
        if 1900 <= n <= 2099 and n > page_count:
            continue
        found[n] = max(found.get(n, -math.inf), float(score))
    return list(found.items())


def _pick_number(cands: list[tuple[int, float]], expected: float) -> tuple[int, float] | None:
    if not cands:
        return None
    # Closest to the expected printed page, then the most confident reading.
    return min(cands, key=lambda ns: (abs(ns[0] - expected), -ns[1]))


def _observe_page_number(page: Any, page_num: int, initial_offset: int, page_count: int,
                         ocr_engine: Any = None) -> tuple[dict[str, Any] | None, bool]:
    """Read one page's header/footer. Second result says OCR was needed but absent."""
    fitz = _load_pymupdf()
    rect = page.rect
    w, h = float(rect.width), float(rect.height)
    top_rect = fitz.Rect(0, 0, w, 0.10 * h)
    bot_rect = fitz.Rect(0, 0.88 * h, w, h)
    expected = page_num - initial_offset
    try:
        top_text = page.get_text("text", clip=top_rect) or ""
        bot_text = page.get_text("text", clip=bot_rect) or ""
    except Exception:
        top_text, bot_text = "", ""
    bot_nums = [(n, 0.98) for n in _strip_numbers_from_text(bot_text, page_count)]
    top_nums = [(n, 0.98) for n in _strip_numbers_from_text(top_text, page_count)]
    if bot_nums or top_nums:
        nums, source_kind = (bot_nums, "footer") if bot_nums else (top_nums, "header")
        picked = _pick_number(nums, expected)
        if picked is not None:
            n, conf = picked
            return ({"printPage": n, "pdfPage": page_num, "delta": page_num - n,
                     "source": source_kind + "_text", "confidence": float(conf)}, False)
    if ocr_engine is None:
        return None, True
    # OCR each narrow strip independently, never the full body page.
    top_img = _render_gray(page, 150, top_rect)
    bot_img = _render_gray(page, 150, bot_rect)
    bot_cands = _strip_numbers_from_items(_run_ocr(ocr_engine, bot_img), page_count)
    top_cands = _strip_numbers_from_items(_run_ocr(ocr_engine, top_img), page_count)
    if bot_cands or top_cands:
        nums, source_kind = (bot_cands, "footer") if bot_cands else (top_cands, "header")
        picked = _pick_number(nums, expected)
        if picked is not None:
            n, conf = picked
            return ({"printPage": n, "pdfPage": page_num, "delta": page_num - n,
                     "source": source_kind + "_ocr", "confidence": float(conf)}, False)
    return None, False


def calibrate_page_offset(doc: Any, entries: list[dict[str, Any]], initial_offset: int,
                          ocr_engine: Any = None) -> dict[str, Any]:
    """Check up to six chapters in a ±2 page window and infer offset shifts."""
    chapters = [e for e in entries if e.get("kind") == "chapter"]
    sampled_chapters: list[dict[str, Any]] = []
    if len(chapters) <= 6:
        sampled_chapters = list(chapters)
    elif chapters:
        indices = sorted({round(i * (len(chapters) - 1) / 5) for i in range(6)})
        sampled_chapters = [chapters[i] for i in indices]
    page_count = len(doc)
    engine = ocr_engine
    ocr_attempted = engine is not None
    ocr_unavailable = False

    def get_engine() -> Any:
        nonlocal engine, ocr_attempted, ocr_unavailable
        if not ocr_attempted:
            ocr_attempted = True
            try:
                engine = _load_ocr_engine()
            except TocOcrUnavailableError:
                ocr_unavailable = True
                engine = None
        return engine

    chosen: list[tuple[str | None, dict[str, Any] | None]] = []
    used_ocr_unavailable = False
    for chapter in sampled_chapters:
        p = chapter.get("printPage")
        if p is None:
            chosen.append((chapter.get("number"), None))
            continue
        try:
            p = int(p)
        except (TypeError, ValueError):
            chosen.append((chapter.get("number"), None))
            continue
        est = p + int(initial_offset)
        observations: list[dict[str, Any]] = []
        for pdf_page in range(max(1, est - 2), min(page_count, est + 2) + 1):
            obs, missing = _observe_page_number(doc[pdf_page - 1], pdf_page, int(initial_offset),
                                                page_count, get_engine())
            if missing:
                used_ocr_unavailable = True
                if get_engine() is not None:
                    obs, _ = _observe_page_number(doc[pdf_page - 1], pdf_page, int(initial_offset),
                                                  page_count, engine)
            if obs is not None:
                observations.append(obs)
        matches = [o for o in observations if o["printPage"] == p]
        if not matches:
            chosen.append((chapter.get("number"), None))
            continue
        best = min(matches, key=lambda o: (abs(o["pdfPage"] - est), -float(o["confidence"])))
        chosen.append((chapter.get("number"), best))

    samples: list[dict[str, Any]] = []
    paired: list[tuple[str | None, dict[str, Any] | None]] = []
    seen_pdf: set[int] = set()
    for chapter_num, sample in chosen:
        if sample is None or sample["pdfPage"] in seen_pdf:
            paired.append((chapter_num, None))
            continue
        seen_pdf.add(sample["pdfPage"])
        samples.append({
            "printPage": int(sample["printPage"]),
            "pdfPage": int(sample["pdfPage"]),
            "delta": int(sample["delta"]),
            "source": sample["source"],
            "confidence": float(sample["confidence"]),
        })
        paired.append((chapter_num, sample))

    warnings: list[str] = []
    if ocr_unavailable or used_ocr_unavailable:
        warnings.append("OFFSET_OCR_UNAVAILABLE")
    if not samples:
        warnings.append("OFFSET_NO_SAMPLES")
        return {"pdfPageOffset": int(initial_offset), "offsetConfidence": 0.0,
                "chapterOverrides": {}, "offsetSamples": [], "warnings": _dedupe(warnings)}
    counts = Counter(s["delta"] for s in samples)
    main_offset = max(counts, key=lambda d: (counts[d], -abs(d - int(initial_offset)), -d))
    confidence = round(min(0.98, counts[main_offset] / len(samples)), 4)

    overrides: dict[str, int] = {}
    run_delta: int | None = None
    run_start: str | None = None
    run_length = 0
    def close_run() -> None:
        nonlocal run_delta, run_start, run_length
        if run_delta is not None and run_start is not None and run_length >= 2 and run_delta != main_offset:
            overrides[run_start] = int(run_delta)
        run_delta, run_start, run_length = None, None, 0
    for chapter_num, sample in paired:
        if sample is None or chapter_num is None:
            close_run()
            continue
        delta = int(sample["delta"])
        if delta == run_delta:
            run_length += 1
        else:
            close_run()
            run_delta = delta
            run_start = str(chapter_num)
            run_length = 1
    close_run()
    return {
        "pdfPageOffset": int(main_offset),
        "offsetConfidence": confidence,
        "chapterOverrides": overrides,
        "offsetSamples": samples,
        "warnings": _dedupe(warnings),
    }


def _discover_initial_offset(doc: Any, target_print: int, page_count: int, *,
                             start_page: int = 1, max_pages: int = 40,
                             ocr_engine: Any = None) -> int | None:
    """Coarse anchor: first page whose header/footer matches the first TOC page."""
    engine = ocr_engine
    ocr_attempted = engine is not None
    end_page = min(page_count, start_page + max_pages - 1)
    for pdf_page in range(max(1, start_page), end_page + 1):
        obs, missing = _observe_page_number(doc[pdf_page - 1], pdf_page, 0, page_count, engine)
        if missing and not ocr_attempted:
            ocr_attempted = True
            try:
                engine = _load_ocr_engine()
            except TocOcrUnavailableError:
                engine = None
            if engine is not None:
                obs, _ = _observe_page_number(doc[pdf_page - 1], pdf_page, 0, page_count, engine)
        if obs is not None and obs["printPage"] == int(target_print):
            return int(obs["delta"])
    return None


# ---------------------------------------------------------------------------
# CLI orchestration
# ---------------------------------------------------------------------------

def _load_registry(path: Path) -> dict[str, dict[str, Any]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    out: dict[str, dict[str, Any]] = {}
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                bid = item.get("id", item.get("bookId", item.get("book_id")))
                if bid is not None:
                    out[str(bid)] = item
        return out
    if isinstance(data, dict):
        nested = data.get("books", data.get("textbooks"))
        if nested is not None:
            if isinstance(nested, list):
                return _load_registry_from_obj(nested)
            if isinstance(nested, dict):
                return _load_registry_from_obj(nested)
        return _load_registry_from_obj(data)
    return out


def _load_registry_from_obj(obj: Any) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if isinstance(obj, list):
        for item in obj:
            if isinstance(item, dict):
                bid = item.get("id", item.get("bookId", item.get("book_id")))
                if bid is not None:
                    out[str(bid)] = item
    elif isinstance(obj, dict):
        for key, item in obj.items():
            if isinstance(item, dict):
                out[str(key)] = item
    return out


def _json_error(code: str, message: str, json_mode: bool, exit_code: int = 2) -> int:
    payload = {"ok": False, "status": "error", "code": code, "exitCode": exit_code,
               "message": message, "warnings": []}
    if json_mode:
        print(json.dumps(payload, ensure_ascii=True, separators=(",", ":")))
    else:
        print(f"ERROR {code}: {message}", file=sys.stderr)
    return exit_code


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m textbook_mineru.toc_probe",
                                description="Zero-API-cost local textbook TOC/page-range probe")
    p.add_argument("--book-id")
    p.add_argument("--pdf")
    p.add_argument("--books", default=str(DEFAULT_BOOKS_PATH))
    p.add_argument("--textbook-dir")
    p.add_argument("--cache-dir")
    p.add_argument("--engine", choices=("auto", "bookmark", "text", "rapidocr"), default="auto")
    p.add_argument("--max-front-pages", type=int, default=25)
    p.add_argument("--dpi", type=int, default=150)
    p.add_argument("--verify-offset", action="store_true")
    p.add_argument("--chapter")
    p.add_argument("--force", action="store_true")
    p.add_argument("--json", action="store_true")
    p.add_argument("--pdf-offset", type=int)
    return p


def _human_summary(result: dict[str, Any]) -> str:
    lines = [f"method={result['method']} cacheHit={str(result['cacheHit']).lower()} "
             f"offset={result['pdfPageOffset']} tocPages={result['tocPagesPdf']}"]
    for e in result.get("entries", []):
        lines.append(f"[L{e.get('level')}] {e.get('title')} print={e.get('printPage')} pdf={e.get('pdfPage')}")
    cr = result.get("chapterRange")
    if cr:
        lines.append(f"CHAPTER {cr.get('chapter')}: print={cr.get('startPrint')}-{cr.get('endPrint')} "
                     f"pdf={cr.get('startPdf')}-{cr.get('endPdf')}")
    return "\n".join(lines)


def _emit_result(result: dict[str, Any], json_mode: bool) -> None:
    if json_mode:
        print(json.dumps(result, ensure_ascii=True, separators=(",", ":")))
    else:
        print(_human_summary(result))


def _range_warnings(entries: list[dict[str, Any]]) -> list[str]:
    out: list[str] = []
    for e in entries:
        for w in e.get("warnings") or []:
            if w in (SAME_PAGE_WARNING, LAST_OPEN_WARNING):
                out.append(w)
    return out


def _payload_for_cache(*, book_id: str | None, title: str, pdf_path: Path,
                       fingerprint: dict[str, int], method: str, toc_pages: list[int],
                       offset: int, confidence: float, samples: list[dict[str, Any]],
                       overrides: dict[str, int], entries: list[dict[str, Any]],
                       warnings: list[str]) -> dict[str, Any]:
    return {
        "schemaVersion": SCHEMA_VERSION,
        "bookId": book_id,
        "title": title,
        "pdfPath": str(pdf_path),
        "pdfFingerprint": fingerprint,
        "generatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "method": method,
        "tocPagesPdf": list(toc_pages),
        "pdfPageOffset": int(offset),
        "offsetConfidence": float(confidence),
        "offsetSamples": samples,
        "chapterOverrides": {str(k): int(v) for k, v in overrides.items()},
        "entries": entries,
        "warnings": _dedupe(warnings),
    }


def _chapter_filter(entries: list[dict[str, Any]], requested: str | None) -> tuple[list[dict[str, Any]], dict[str, Any] | None, str | None]:
    if requested is None:
        return entries, None, None
    wanted = str(requested).strip()
    if wanted.startswith("第") and wanted.endswith("章"):
        inner = wanted[1:-1].strip()
        n = cn_to_int(inner)
        if n is not None:
            wanted = str(n)
    elif wanted.isdigit():
        wanted = str(int(wanted))
    start = next((i for i, e in enumerate(entries)
                  if e.get("kind") == "chapter" and str(e.get("number")) == wanted), None)
    if start is None:
        return entries, None, "CHAPTER_NOT_FOUND"
    target = entries[start]
    level = int(target.get("level") or 1)
    end = len(entries)
    for j in range(start + 1, len(entries)):
        if int(entries[j].get("level") or 1) <= level:
            end = j
            break
    subset = entries[start:end]
    return subset, target, None


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    json_mode = bool(args.json)
    if not args.book_id and not args.pdf:
        return _json_error("INVALID_ARGS", "Provide --book-id or --pdf.", json_mode)
    if args.dpi < 100 or args.dpi > 300:
        return _json_error("INVALID_ARGS", "--dpi must be within 100..300.", json_mode)
    if args.max_front_pages < 1:
        return _json_error("INVALID_ARGS", "--max-front-pages must be positive.", json_mode)

    book: dict[str, Any] | None = None
    book_id = args.book_id
    if book_id:
        try:
            registry = _load_registry(Path(args.books))
        except (OSError, ValueError, TypeError) as exc:
            return _json_error("BOOKS_NOT_FOUND", f"Cannot read books registry: {exc}", json_mode)
        book = registry.get(str(book_id))
        if book is None:
            return _json_error("UNKNOWN_BOOK", f"Unknown bookId: {book_id}", json_mode)

    # Resolve the PDF path without hardcoded host directories.
    if args.pdf:
        pdf_path = Path(args.pdf)
    else:
        assert book is not None
        pdf_value = next((book.get(k) for k in ("pdfPath", "pdf", "pdfFile", "filename", "fileName", "file")
                          if isinstance(book.get(k), str) and book.get(k)), None)
        if not pdf_value:
            return _json_error("PDF_NOT_FOUND", "The registry entry has no PDF path.", json_mode)
        candidate = Path(pdf_value)
        if candidate.is_absolute():
            pdf_path = candidate
        else:
            tb_dir = args.textbook_dir or os.environ.get("TB_TEXTBOOK_DIR")
            if not tb_dir:
                return _json_error("MISSING_TEXTBOOK_DIR", "Provide --textbook-dir or TB_TEXTBOOK_DIR.", json_mode)
            pdf_path = Path(tb_dir) / candidate
    if not pdf_path.is_file():
        return _json_error("PDF_NOT_FOUND", f"PDF not found: {pdf_path}", json_mode)
    pdf_path = pdf_path.resolve()
    title = str((book or {}).get("title") or (book or {}).get("name") or pdf_path.stem)

    fitz = _load_pymupdf()
    cache_base = args.cache_dir or os.environ.get("TB_TOC_CACHE_DIR")
    cache_path: Path | None = None
    if cache_base:
        if book_id:
            cache_name = f"{book_id}.toc.json"
        else:
            digest = hashlib.sha1(str(pdf_path).encode("utf-8")).hexdigest()[:8]
            cache_name = f"{pdf_path.stem}_{digest}.toc.json"
        cache_path = Path(cache_base) / cache_name

    with fitz.open(pdf_path) as doc:
        page_count = len(doc)
        fingerprint = compute_pdf_fingerprint(pdf_path, page_count)
        warnings: list[str] = []
        cache_hit = False
        cached: dict[str, Any] | None = None
        if args.engine == "auto" and not args.force and cache_path is not None:
            cached = load_toc_cache(cache_path, fingerprint)
            if cached is not None:
                cache_hit = True
            elif cache_path.exists():
                warnings.append("CACHE_INVALIDATED")

        configured_overrides: dict[str, int] = {}
        if book:
            for k, v in (book.get("chapterOverrides") or {}).items():
                try:
                    configured_overrides[str(k)] = int(v)
                except (TypeError, ValueError):
                    continue
        fresh_generated = False
        if cached is not None:
            method = str(cached.get("method", "none"))
            toc_pages = [int(x) for x in cached.get("tocPagesPdf") or []]
            entries = [dict(e, warnings=list(e.get("warnings") or [])) for e in cached.get("entries") or []]
            offset = int(cached.get("pdfPageOffset", 0) or 0)
            offset_confidence = float(cached.get("offsetConfidence", 0.0) or 0.0)
            samples = list(cached.get("offsetSamples") or [])
            overrides = {str(k): int(v) for k, v in (cached.get("chapterOverrides") or {}).items()}
            warnings.extend(str(w) for w in cached.get("warnings") or [])
        else:
            fresh_generated = True
            entries = []
            toc_pages = []
            offset_samples: list[dict[str, Any]] = []
            overrides = dict(configured_overrides)
            # Offset priority: explicit CLI > PageLabels > books registry.
            labels_offset = _page_labels_offset(doc)
            if args.pdf_offset is not None:
                offset: int | None = int(args.pdf_offset)
                offset_confidence = 1.0
            elif labels_offset is not None:
                offset = labels_offset
                offset_confidence = 0.95
            elif book is not None and book.get("pdfPageOffset") is not None:
                try:
                    offset = int(book["pdfPageOffset"])
                    offset_confidence = 0.85
                except (TypeError, ValueError):
                    offset, offset_confidence = None, 0.0
            else:
                offset, offset_confidence = None, 0.0
            samples = []
            method = "none"
            done = False
            text_result: dict[str, Any] | None = None
            bookmark_entries: list[dict[str, Any]] = []
            bookmark_offset: int | None = None
            bookmark_warnings: list[str] = []
            if args.engine in ("auto", "bookmark"):
                bookmark_entries, bookmark_offset, bookmark_warnings = probe_bookmarks_and_labels(doc)
                warnings.extend(bookmark_warnings)
                if bookmark_entries:
                    # Apply explicit/registry offset precedence over native labels.
                    if offset is not None:
                        for e in bookmark_entries:
                            eff = _resolve_offset(None if e.get("number") is None else str(e["number"]),
                                                  offset, overrides)
                            p = int(e["pdfPage"]) - eff
                            e["printPage"] = p if p >= 1 else None
                    entries = bookmark_entries
                    method = "bookmark"
                    done = True
            if not done and args.engine in ("auto", "text"):
                text_result = probe_text_layer(doc, args.max_front_pages)
                if text_result is not None:
                    warnings.extend(text_result.get("warnings") or [])
                    if text_result.get("entries"):
                        entries = text_result["entries"]
                        toc_pages = text_result["tocPagesPdf"]
                        method = "text_layer"
                        done = True
            if not done and args.engine in ("auto", "rapidocr"):
                try:
                    ocr_result = probe_toc_rapidocr(pdf_path, args.max_front_pages, args.dpi)
                except TocOcrUnavailableError:
                    need_ocr = args.engine == "rapidocr" or (args.engine == "auto" and text_result is None)
                    if need_ocr:
                        return _json_error(OCR_UNAVAILABLE, OCR_UNAVAILABLE, json_mode, exit_code=3)
                else:
                    warnings.extend(ocr_result.get("warnings") or [])
                    if ocr_result.get("entries"):
                        entries = ocr_result["entries"]
                        toc_pages = ocr_result["tocPagesPdf"]
                        method = "rapidocr"
                        done = True
            if not done:
                entries, toc_pages = [], []
                if labels_offset is not None and args.engine in ("auto", "bookmark"):
                    method = "page_labels"
                else:
                    method = "none"
            if offset is None:
                offset = 0
                offset_confidence = 0.0

        # Fill/validate before optional calibration (sequence warnings precede calibration warnings).
        had_base_offset = offset_confidence > 0.0
        if entries and had_base_offset:
            entries = fill_entry_ranges(entries, offset, overrides)
            warnings.extend(_range_warnings(entries))
        elif entries:
            # Compute range-domain diagnostics without trusting a fabricated PDF mapping.
            probe_fill = fill_entry_ranges(entries, 0, overrides)
            warnings.extend(_range_warnings(probe_fill))
        warnings.extend(validate_toc_sequence(entries))

        calibration_applied = False
        empty_calibration = False
        # A fingerprint-valid cache that already carries a sampled calibration is
        # the persisted result of an earlier --verify-offset run.  Re-reading it
        # must not OCR every chapter again; --force deliberately skips cache load
        # (cached is None) and recomputes both the directory and the calibration.
        already_verified = bool(cached is not None
                                and cached.get("offsetSamples")
                                and offset_confidence >= 0.7)
        should_calibrate = bool(entries) and (
            (args.verify_offset and not already_verified) or not had_base_offset
            or offset_confidence < 0.7)
        if should_calibrate:
            calibration_applied = True
            initial = offset if had_base_offset else 0
            if not had_base_offset:
                target_entry = next((e for e in entries if e.get("kind") == "chapter" and e.get("printPage") is not None), None)
                if target_entry is None:
                    target_entry = next((e for e in entries if e.get("printPage") is not None), None)
                if target_entry is not None:
                    last_toc = max(toc_pages) if toc_pages else 0
                    anchor = _discover_initial_offset(
                        doc, int(target_entry["printPage"]), page_count,
                        start_page=max(1, last_toc + 1), max_pages=40)
                    if anchor is not None:
                        initial = int(anchor)
                offset = int(initial)
            cal = calibrate_page_offset(doc, entries, initial)
            offset = int(cal["pdfPageOffset"])
            offset_confidence = float(cal["offsetConfidence"])
            samples = list(cal["offsetSamples"])
            detected = {str(k): int(v) for k, v in (cal.get("chapterOverrides") or {}).items()}
            overrides = {**configured_overrides, **detected}
            warnings.extend(cal.get("warnings") or [])
            empty_calibration = not samples
            entries = fill_entry_ranges(entries, offset, overrides)
            warnings.extend(_range_warnings(entries))
            warnings.extend(validate_toc_sequence(entries))
        elif args.verify_offset and not entries:
            warnings.append("OFFSET_VERIFY_SKIPPED_NO_ENTRIES")

        warnings = _dedupe(warnings)

        if entries:
            status = "ok"
            exit_code = 0
            if any(e.get("pdfPage") is None for e in entries):
                status, exit_code = "partial", 1
            if calibration_applied and empty_calibration and any(e.get("printPage") is not None for e in entries):
                status, exit_code = "partial", 1
        elif method == "page_labels":
            status, exit_code = "partial", 1
        else:
            status, exit_code = "not_found", 1

        cache_payload = _payload_for_cache(
            book_id=str(book_id) if book_id else None, title=title, pdf_path=pdf_path,
            fingerprint=fingerprint, method=method, toc_pages=toc_pages, offset=offset,
            confidence=offset_confidence, samples=samples, overrides=overrides,
            entries=entries, warnings=warnings)
        if cache_path is not None and (fresh_generated or calibration_applied) and method != "none":
            save_toc_cache(cache_path, cache_payload)

    full_entries = entries
    returned_entries, chapter_entry, chapter_error = _chapter_filter(full_entries, args.chapter)
    chapter_range = None
    if chapter_entry is not None:
        num = chapter_entry.get("number")
        effective = _resolve_offset(None if num is None else str(num), offset, overrides)
        chapter_range = {
            "chapter": str(num),
            "title": chapter_entry.get("title"),
            "startPrint": chapter_entry.get("printPage"),
            "endPrint": chapter_entry.get("endPrintPage"),
            "startPdf": chapter_entry.get("pdfPage"),
            "endPdf": chapter_entry.get("endPdfPage"),
            "effectiveOffset": int(effective),
        }
    result_code = None
    ok = exit_code == 0
    if chapter_error == "CHAPTER_NOT_FOUND":
        exit_code, status, ok, result_code = 1, "partial", False, "CHAPTER_NOT_FOUND"
        warnings = _dedupe([*warnings, f"CHAPTER_NOT_FOUND: {args.chapter}"])
    result = {
        "ok": ok,
        "status": status,
        "code": result_code,
        "exitCode": exit_code,
        "cacheHit": cache_hit,
        "cachePath": str(cache_path) if cache_path is not None else None,
        "method": method,
        "bookId": str(book_id) if book_id else None,
        "pdfPath": str(pdf_path),
        "tocPagesPdf": toc_pages,
        "pdfPageOffset": int(offset),
        "offsetConfidence": float(offset_confidence),
        "offsetSamples": samples,
        "chapterOverrides": {str(k): int(v) for k, v in overrides.items()},
        "entries": returned_entries,
        "warnings": warnings,
        "chapterRange": chapter_range,
    }
    _emit_result(result, json_mode)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
