#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MinerU slice runner for dsh-textbook-mineru.

Task 2 of dsh_mineru_textbook_plugin_spec.md:
  * force PYTHONIOENCODING=utf-8 / PYTHONUTF8=1 for the mineru child
  * split by section / <=50 pages (one extra buffer page probed)
  * raise MINERU_FAILED when a scanned slice yields empty text
  * emit one JSONL progress event per line on stdout
  * section-boundary truncation (--next-section-title) using middle.json /
    content_list.json bbox.y0 on the buffer page
  * high-risk verification crops (10^{...}, pKa, delta) at 300 dpi

Output layout (adjudicated by Gemini, see .dsh-pilot/q2.txt):
  <out-dir>/markdown.md
  <out-dir>/middle.json
  <out-dir>/content_list.json
  <out-dir>/images/*
  <out-dir>/verify_crops/*.png
  <out-dir>/manifest.json

page_idx is normalized to the 1-based absolute PDF page. Each page also keeps
slice_page_idx (0-based within the slice) and print_page (1-based printed page).
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any, Iterable

try:
    import fitz  # PyMuPDF
except Exception:  # pragma: no cover - reported at runtime
    fitz = None

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BOOKS = PLUGIN_ROOT / "config" / "books.default.json"
DEFAULT_MINERU = Path(r"D:\dsh\selfstudy\mineru\.venv\Scripts\mineru-kit.exe")
DEFAULT_MINERU_HOME = Path(r"D:\dsh\selfstudy\mineru-home")
DEFAULT_TIER = "standard"
MAX_SLICE_PAGES = 50
VERIFY_PATTERNS = [
    re.compile(r"10\s*\^\s*\{"),
    re.compile(r"10\s*\^"),
    re.compile(r"pK_?[aA]\b"),
    re.compile(r"pKa"),
    re.compile(r"δ"),
    re.compile(r"\\delta"),
]
VERIFY_DPI = 300


class MineruFailed(RuntimeError):
    """Raised when MinerU produces no usable text for a scanned slice."""


def log(event: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(event, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def child_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env.setdefault("MINERU_HOME", str(DEFAULT_MINERU_HOME))
    return env


def load_books(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return data.get("books", data)


def resolve_pdf(book: dict[str, Any], textbook_dir: Path) -> Path:
    """Exact file first, then fileGlob fallback (adjudicated schema)."""
    exact = book.get("file")
    if exact:
        p = textbook_dir / exact
        if p.is_file():
            return p
    glob_pat = book.get("fileGlob")
    if glob_pat:
        for cand in sorted(textbook_dir.iterdir()):
            if cand.is_file() and cand.suffix.lower() == ".pdf" and fnmatch.fnmatch(cand.name, glob_pat):
                return cand
    raise FileNotFoundError(f"PDF not found for book: exact={exact!r} glob={glob_pat!r} dir={textbook_dir}")


def page_offset(book: dict[str, Any], chapter: str | int | None = None) -> int:
    """PDF page = print page + offset; chapterOverrides keyed by chapter number.

    Legacy two-argument calls still return the default unless their second
    argument matches a configured chapter key.
    """
    offset = int(book.get("pdfPageOffset", 0))
    overrides = book.get("chapterOverrides") or {}
    if chapter is not None:
        key = str(chapter).strip()
        if key in overrides:
            return int(overrides[key])
    return offset


def _toc_cache_candidates(out_dir: Path, book_id: str, explicit: str | None) -> list[Path]:
    """Return the single explicit target, or all ordered auto-discovery candidates."""
    filename = f"{book_id}.toc.json"
    if explicit is not None:
        p = Path(explicit)
        return [p / filename if p.is_dir() else p]
    candidates: list[Path] = []
    env_dir = os.environ.get("TB_TOC_CACHE_DIR")
    if env_dir:
        candidates.append(Path(env_dir) / filename)
    candidates.extend([out_dir.parent / "toc" / filename, out_dir / "toc" / filename])
    return candidates


def _load_runner_toc_cache(cache_path: Path, pdf_path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Validate a TOC cache against the live PDF without making cache use mandatory."""
    try:
        from textbook_mineru.toc_probe import compute_pdf_fingerprint, load_toc_cache

        expected = compute_pdf_fingerprint(pdf_path)
        cached = load_toc_cache(cache_path, expected)
        return (cached, None) if cached is not None else (None, "invalid_schema_or_fingerprint")
    except Exception as exc:
        return None, f"cache_validation_error: {type(exc).__name__}"


def _cached_chapter_range(cache: dict[str, Any], chapter: str | int) -> tuple[tuple[int, int] | None, str | None]:
    """Select the first exact chapter entry and require a complete print range."""
    key = str(chapter).strip()
    matches = [e for e in cache.get("entries", [])
               if isinstance(e, dict) and e.get("kind") == "chapter"
               and e.get("number") is not None and str(e.get("number")).strip() == key]
    if not matches:
        return None, "CHAPTER_NOT_FOUND"
    if len(matches) > 1:
        log({"event": "warning", "code": "DUPLICATE_CACHED_CHAPTER", "chapter": key, "count": len(matches)})
    entry = matches[0]
    start, end = entry.get("printPage"), entry.get("endPrintPage")
    valid = all(isinstance(v, int) and not isinstance(v, bool) for v in (start, end))
    if not valid or start > end:
        return None, "INCOMPLETE_CHAPTER_RANGE"
    return (start, end), None


def _effective_pdf_offset(book: dict[str, Any], chapter: str | int | None,
                          cache: dict[str, Any] | None, explicit: int | None) -> int:
    """Layered offset precedence agreed with Gemini: explicit > registry > cache > 0."""
    if explicit is not None:
        return int(explicit)
    key = None if chapter is None else str(chapter).strip()
    registry_overrides = book.get("chapterOverrides") or {}
    if key is not None and key in registry_overrides:
        return page_offset(book, key)
    if cache is not None and key is not None:
        cache_overrides = cache.get("chapterOverrides") or {}
        if isinstance(cache_overrides, dict):
            # Exact key first, then walk up the hierarchy: 6.1.2 -> 6.1 -> 6.
            parts = key.split(".")
            for end in range(len(parts), 0, -1):
                candidate = ".".join(parts[:end])
                value = cache_overrides.get(candidate)
                if isinstance(value, int) and not isinstance(value, bool):
                    return value
    if "pdfPageOffset" in book:
        return page_offset(book)
    if cache is not None:
        cached_default = cache.get("pdfPageOffset")
        if isinstance(cached_default, int) and not isinstance(cached_default, bool):
            return cached_default
    return 0


def text_of_block(block: dict[str, Any]) -> str:
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                for key in ("content", "text", "latex"):
                    v = item.get(key)
                    if isinstance(v, str):
                        parts.append(v)
                        break
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    if isinstance(content, dict):
        return json.dumps(content, ensure_ascii=False)
    return ""


def extract_markdown(zf: zipfile.ZipFile, names: Iterable[str]) -> str:
    names = list(names)
    for candidate in ("markdown.md", "full.md"):
        if candidate in names:
            return zf.read(candidate).decode("utf-8", "replace")
    for name in names:
        if name.lower().endswith(".md"):
            return zf.read(name).decode("utf-8", "replace")
    return ""


def read_json_member(zf: zipfile.ZipFile, names: Iterable[str], *candidates: str) -> Any:
    names = list(names)
    for candidate in candidates:
        if candidate in names:
            raw = zf.read(candidate).decode("utf-8", "replace")
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                return None
    for name in names:
        base = Path(name).name
        if base in candidates:
            try:
                return json.loads(zf.read(name).decode("utf-8", "replace"))
            except json.JSONDecodeError:
                return None
    return None


def iter_blocks(middle: Any) -> list[dict[str, Any]]:
    if not isinstance(middle, dict):
        return []
    pages = middle.get("pages") or []
    out = []
    for page in pages:
        for block in page.get("blocks") or []:
            if isinstance(block, dict):
                out.append(block)
    return out


def normalize_page(page: dict[str, Any], abs_page_idx_1based: int, slice_idx: int,
                    print_page: int | None) -> dict[str, Any]:
    """Normalize a middle.json page into the canonical 1-based form."""
    new_page = dict(page)
    new_page["page_idx"] = abs_page_idx_1based
    new_page["slice_page_idx"] = slice_idx
    new_page["print_page"] = print_page
    return new_page


def normalize_middle(middle: Any, start_pdf_1based: int, print_start: int | None) -> Any:
    """Rewrite pages so page_idx is the 1-based absolute PDF page.

    mineru-kit returns page_idx as a 0-based absolute PDF page for the parsed
    slice.  We convert to 1-based and keep slice_page_idx / print_page.
    """
    if not isinstance(middle, dict):
        return middle
    pages = middle.get("pages") or []
    base_pages = []
    for i, page in enumerate(pages):
        if not isinstance(page, dict):
            continue
        # mineru-kit 4.4.0: page_idx is 0-based absolute PDF page index.
        raw = page.get("page_idx")
        try:
            raw_int = int(raw)
        except (TypeError, ValueError):
            raw_int = 0
        abs_1 = raw_int + 1
        slice_idx = raw_int - (start_pdf_1based - 1)
        print_page = (print_start + slice_idx) if print_start is not None else None
        base_pages.append(normalize_page(page, abs_1, slice_idx, print_page))
    middle = dict(middle)
    middle["pages"] = base_pages
    return middle


def normalize_content_list(content_list: Any, start_pdf_1based: int, print_start: int | None) -> Any:
    """Minimal normalization when MinerU emits content_list style entries."""
    if not isinstance(content_list, list):
        return content_list
    out = []
    for item in content_list:
        if not isinstance(item, dict):
            continue
        it = dict(item)
        raw = it.get("page_idx", it.get("page_num", 0))
        try:
            raw_int = int(raw)
        except (TypeError, ValueError):
            raw_int = 0
        abs_1 = raw_int + 1
        it["page_idx"] = abs_1
        slice_idx = raw_int - (start_pdf_1based - 1)
        it["slice_page_idx"] = slice_idx
        if print_start is not None:
            it["print_page"] = print_start + slice_idx
        out.append(it)
    return out


# ---------------------------------------------------------------------------
# U-06: next-chapter boundary detection (manifest.detectedNextChapter)
# ---------------------------------------------------------------------------
CHAPTER_MARKDOWN_HEADING_RE = re.compile(r"^#{1,2}\s*第\s*\d+\s*章\b")
CHAPTER_PLAIN_HEADING_RE = re.compile(r"^第\s*\d+\s*章\b")


def _heading_plain_text(text: str) -> str:
    """Strip Markdown heading markers / surrounding whitespace from one line."""
    return text.lstrip("\ufeff").strip().lstrip("#").strip()


def _match_markdown_chapter(line: str) -> str | None:
    candidate = line.lstrip("\ufeff").strip()
    if CHAPTER_MARKDOWN_HEADING_RE.match(candidate):
        return _heading_plain_text(candidate)
    return None


def _match_content_chapter(item: Any) -> str | None:
    """Match a raw MinerU content_list heading entry (type=text, level 1/2)."""
    if not isinstance(item, dict) or item.get("type") != "text":
        return None
    level = item.get("text_level")
    if isinstance(level, bool) or level not in (1, 2):
        return None
    raw = item.get("text")
    if not isinstance(raw, str):
        return None
    candidate = _heading_plain_text(raw)
    if CHAPTER_PLAIN_HEADING_RE.match(candidate):
        return candidate
    return None


def _title_key(text: str) -> str:
    return re.sub(r"\s+", "", _heading_plain_text(text)).casefold()


def _content_page_as_abs_1based(item: dict[str, Any]) -> int | None:
    raw = item.get("page_idx")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return int(raw) + 1
    except (TypeError, ValueError):
        return None


def _pdf_page_for_markdown_title(content_list: Any, title: str) -> int | None:
    """Map a Markdown heading title to raw content_list.page_idx + 1."""
    if not isinstance(content_list, list):
        return None
    key = _title_key(title)
    # Prefer genuine heading entries; fall back to any text block with the same title.
    for require_heading in (True, False):
        for item in content_list:
            if not isinstance(item, dict) or item.get("type") != "text":
                continue
            if require_heading:
                level = item.get("text_level")
                if isinstance(level, bool) or level not in (1, 2):
                    continue
            raw_text = item.get("text")
            if not isinstance(raw_text, str) or _title_key(raw_text) != key:
                continue
            page = _content_page_as_abs_1based(item)
            if page is not None:
                return page
    return None


def detect_next_chapter(markdown_text: Any, content_list: Any = None) -> dict[str, Any] | None:
    """Detect the *next* chapter heading after the main chapter heading.

    Returns ``{"title": str, "line": int, "pdfPage": int | None}`` or ``None``.

    Primary source is markdown.md (first matching H1/H2 chapter heading opens the
    main chapter scope; the next match is reported).  ``line`` is the physical
    1-based line number in markdown.md.  The PDF page is resolved through a
    matching raw MinerU content_list entry using the absolute formula
    ``page_idx + 1`` (raw page_idx is 0-based).

    When Markdown has no later match, raw content_list entries with
    ``type == "text"`` and ``text_level in (1, 2)`` are used as fallback; there
    ``line`` is ``None`` and ``pdfPage`` is page_idx + 1 directly.
    """
    if not isinstance(markdown_text, str):
        markdown_text = ""
    lines = markdown_text.splitlines()
    first_seen = False
    for idx, line in enumerate(lines):
        title = _match_markdown_chapter(line)
        if title is None:
            continue
        if not first_seen:
            # The first chapter heading is the main chapter; start scanning
            # from its following line rather than assuming physical line 2.
            first_seen = True
            continue
        return {
            "title": title,
            "line": idx + 1,
            "pdfPage": _pdf_page_for_markdown_title(content_list, title),
        }

    # Markdown did not yield a later boundary: fall back to content_list.
    if isinstance(content_list, list):
        first_content_seen = False
        for item in content_list:
            title = _match_content_chapter(item)
            if title is None:
                continue
            if not first_content_seen:
                first_content_seen = True
                continue
            return {
                "title": title,
                "line": None,
                "pdfPage": _content_page_as_abs_1based(item),
            }
    return None


def truncate_by_title(middle: dict[str, Any], content_list: Any, title: str,
                      buffer_page: int | None = None) -> tuple[dict[str, Any], Any, dict[str, Any]]:
    """Drop blocks with bbox.y0 >= the matched title's y0 (and everything after).

    Searches the buffer page (the last page probe) first; if the title is not
    found there, searches the last page of the merged document.
    """
    info = {"title": title, "found": False, "page": None, "y0": None}
    title_norm = re.sub(r"\s+", "", title).lower()
    if not title_norm:
        return middle, content_list, info

    pages = middle.get("pages") or []
    target_page = None
    if buffer_page is not None:
        for p in pages:
            if p.get("page_idx") == buffer_page:
                target_page = p
                break
    search_pages = [target_page] if target_page is not None else ([pages[-1]] if pages else [])
    if not pages:
        return middle, content_list, info

    match_page = None
    match_y0 = None
    for p in search_pages:
        for b in p.get("blocks") or []:
            t = re.sub(r"\s+", "", text_of_block(b)).lower()
            if title_norm in t:
                bbox = b.get("bbox") or [0, 0, 0, 0]
                match_page = p
                match_y0 = float(bbox[1])
                break
        if match_page is not None:
            break

    if match_page is None:
        # fallback: search every page for the title
        for p in pages:
            for b in p.get("blocks") or []:
                t = re.sub(r"\s+", "", text_of_block(b)).lower()
                if title_norm in t:
                    bbox = b.get("bbox") or [0, 0, 0, 0]
                    match_page = p
                    match_y0 = float(bbox[1])
                    break
            if match_page is not None:
                break

    if match_page is None or match_y0 is None:
        return middle, content_list, info
    info.update({"found": True, "page": match_page.get("page_idx"), "y0": match_y0})

    cut_page_idx = match_page.get("page_idx")
    new_middle = dict(middle)
    new_pages = []
    for p in pages:
        if p.get("page_idx") == cut_page_idx:
            np = dict(p)
            kept = []
            for b in p.get("blocks") or []:
                bbox = b.get("bbox") or [0, 0, 0, 0]
                if float(bbox[1]) < match_y0:
                    kept.append(b)
            np["blocks"] = kept
            new_pages.append(np)
        elif p.get("page_idx") < cut_page_idx:
            new_pages.append(p)
    new_middle["pages"] = new_pages

    if isinstance(content_list, list):
        kept_cl = []
        for it in content_list:
            pg = it.get("page_idx")
            if pg is None or pg < cut_page_idx:
                kept_cl.append(it)
            elif pg == cut_page_idx:
                # content_list entries have page_idx only; keep the ones whose
                # bbox starts above the cut when bbox is available
                bbox = it.get("bbox")
                if not bbox or float(bbox[1]) < match_y0:
                    kept_cl.append(it)
        content_list = kept_cl
    return new_middle, content_list, info


def block_has_high_risk(block: dict[str, Any]) -> bool:
    t = text_of_block(block)
    return any(p.search(t) for p in VERIFY_PATTERNS)


def crop_verify(fitz_mod, pdf_path: Path, middle: dict[str, Any], out_dir: Path) -> list[dict[str, Any]]:
    """Crop every high-risk block from the original PDF at 300 dpi."""
    crops: list[dict[str, Any]] = []
    if fitz_mod is None:
        return crops
    verify_dir = out_dir / "verify_crops"
    verify_dir.mkdir(parents=True, exist_ok=True)
    doc = fitz_mod.open(str(pdf_path))
    try:
        for page in middle.get("pages") or []:
            abs_idx = page.get("page_idx")
            blocks = page.get("blocks") or []
            if abs_idx is None:
                continue
            try:
                pdf_page = doc[abs_idx - 1]
            except Exception:
                continue
            rect = pdf_page.rect
            for i, b in enumerate(blocks):
                if not block_has_high_risk(b):
                    continue
                bbox = b.get("bbox") or [0, 0, 1, 1]
                x0, y0, x1, y1 = [float(v) for v in bbox[:4]]
                # normalized bbox -> points
                px0, py0 = x0 * rect.width, y0 * rect.height
                px1, py1 = x1 * rect.width, y1 * rect.height
                # small margin so glyph edges are not cut
                margin = 4.0
                clip = fitz_mod.Rect(max(0, px0 - margin), max(0, py0 - margin),
                                     min(rect.width, px1 + margin), min(rect.height, py1 + margin))
                if clip.is_empty:
                    continue
                pix = pdf_page.get_pixmap(clip=clip, dpi=VERIFY_DPI, alpha=False)
                name = f"p{abs_idx:04d}_b{i}_{b.get('type', 'block')}.png"
                target = verify_dir / name
                pix.save(str(target))
                crops.append({
                    "page": abs_idx,
                    "block_index": b.get("index", i),
                    "type": b.get("type"),
                    "bbox": bbox,
                    "file": str(target.relative_to(out_dir)).replace("\\", "/"),
                })
    finally:
        doc.close()
    return crops


def run_mineru(mineru_exe: Path, pdf_path: Path, out_dir: Path, pages: str,
               tier: str, backend: str | None = None) -> Path:
    """Run mineru-kit parse and return the produced ZIP path."""
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [str(mineru_exe), "parse", str(pdf_path), "-o", str(out_dir), "-p", pages,
           "-f", "zip", "--tier", tier]
    started = time.time()
    log({"event": "mineru_start", "cmd": cmd, "pages": pages})
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=child_env())
    elapsed = round(time.time() - started, 2)
    if proc.returncode != 0:
        log({"event": "mineru_error", "returncode": proc.returncode,
             "stderr_tail": (proc.stderr or "")[-1200:], "elapsed_s": elapsed})
        raise MineruFailed(f"mineru-kit exited {proc.returncode}: {(proc.stderr or '')[-400:]}")
    zips = sorted(out_dir.glob("*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not zips:
        raise MineruFailed("mineru-kit produced no zip output")
    log({"event": "mineru_done", "zip": str(zips[0]), "elapsed_s": elapsed,
         "stdout_tail": (proc.stdout or "")[-400:]})
    return zips[0]


def unpack_zip(zip_path: Path, extract_dir: Path) -> None:
    if extract_dir.exists():
        shutil.rmtree(extract_dir)
    extract_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path) as zf:
        zf.extractall(extract_dir)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--book-id", required=True)
    ap.add_argument("--start-print", type=int, default=None)
    ap.add_argument("--end-print", type=int, default=None)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--books", default=str(DEFAULT_BOOKS))
    ap.add_argument("--textbook-dir", default=r"D:\workbuddy\教材")
    ap.add_argument("--mineru", default=str(DEFAULT_MINERU))
    ap.add_argument("--mineru-home", default=str(DEFAULT_MINERU_HOME))
    ap.add_argument("--tier", default=DEFAULT_TIER)
    ap.add_argument("--next-section-title", default=None)
    ap.add_argument("--verify-crops", action="store_true", default=True)
    ap.add_argument("--no-verify-crops", dest="verify_crops", action="store_false")
    ap.add_argument("--max-pages", type=int, default=MAX_SLICE_PAGES)
    ap.add_argument("--chapter", default=None)
    ap.add_argument("--pdf-offset", type=int, default=None)
    ap.add_argument("--toc-cache", default=None)
    args = ap.parse_args(argv)

    out_dir = Path(args.out_dir).resolve()
    books = load_books(Path(args.books))
    if args.book_id not in books:
        log({"event": "error", "code": "UNKNOWN_BOOK", "book_id": args.book_id})
        return 2
    book = books[args.book_id]
    if (args.start_print is None) != (args.end_print is None):
        log({"event": "error", "code": "BAD_RANGE", "start": args.start_print, "end": args.end_print})
        return 2
    if args.start_print is not None and args.start_print > args.end_print:
        log({"event": "error", "code": "BAD_RANGE", "start": args.start_print, "end": args.end_print})
        return 2
    if args.start_print is None and not args.chapter:
        log({"event": "error", "code": "MISSING_RANGE"})
        return 2

    try:
        pdf_path = resolve_pdf(book, Path(args.textbook_dir))
    except FileNotFoundError as exc:
        log({"event": "error", "code": "PDF_NOT_FOUND", "message": str(exc)})
        return 2

    toc_cache: dict[str, Any] | None = None
    for cache_path in _toc_cache_candidates(out_dir, args.book_id, args.toc_cache):
        if not cache_path.is_file():
            continue
        loaded, reason = _load_runner_toc_cache(cache_path, pdf_path)
        if loaded is not None:
            toc_cache = loaded
            break
        log({"event": "toc_cache_ignored", "reason": reason, "path": str(cache_path)})

    start_print, end_print = args.start_print, args.end_print
    if start_print is None:
        if toc_cache is None:
            log({"event": "error", "code": "TOC_CACHE_NOT_FOUND", "chapter": args.chapter})
            return 2
        chapter_range, cache_error = _cached_chapter_range(toc_cache, args.chapter)
        if cache_error is not None:
            log({"event": "error", "code": cache_error, "chapter": args.chapter})
            return 2
        start_print, end_print = chapter_range
    args.start_print, args.end_print = start_print, end_print
    offset = _effective_pdf_offset(book, args.chapter, toc_cache, args.pdf_offset)
    start_pdf = args.start_print + offset    # 1-based absolute PDF page
    end_pdf = args.end_print + offset
    # one extra buffer page (<=50 total)
    span = end_pdf - start_pdf + 1
    if span > args.max_pages:
        log({"event": "error", "code": "SLICE_TOO_LARGE", "pages": span, "max": args.max_pages})
        return 2
    buffer_page = end_pdf + 1 if span < args.max_pages else None

    log({"event": "start", "book_id": args.book_id, "pdf": str(pdf_path),
         "print": [args.start_print, args.end_print], "pdf_pages": [start_pdf, end_pdf],
         "offset": offset, "chapter": args.chapter, "buffer_page": buffer_page,
         "has_text_layer": bool(book.get("hasTextLayer"))})

    # Digital PDFs with a text layer are extracted directly from the text layer.
    if book.get("hasTextLayer") and fitz is not None:
        try:
            doc = fitz.open(str(pdf_path))
            chunks = []
            for pno in range(start_pdf - 1, end_pdf):
                if 0 <= pno < len(doc):
                    chunks.append(doc[pno].get_text("text"))
            doc.close()
            md = "\n\n".join(chunks).strip()
            if md:
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / "markdown.md").write_text(md, encoding="utf-8")
                (out_dir / "middle.json").write_text(json.dumps(
                    {"pages": [], "metadata": {"source": "text_layer"}}, ensure_ascii=False, indent=2),
                    encoding="utf-8")
                (out_dir / "content_list.json").write_text("[]", encoding="utf-8")
                manifest = {"bookId": args.book_id, "startPrint": args.start_print,
                            "endPrint": args.end_print, "pdfPages": [start_pdf, end_pdf],
                            "chapter": args.chapter, "effectivePdfOffset": offset,
                            "source": "text_layer", "truncatedByNextSection": False,
                            "detectedNextChapter": detect_next_chapter(md, []),
                            "verifyCrops": []}
                (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                                       encoding="utf-8")
                log({"event": "done", "mode": "text_layer", "out_dir": str(out_dir)})
                return 0
        except Exception as exc:
            log({"event": "text_layer_failed", "message": str(exc)})

    with tempfile.TemporaryDirectory(prefix="tb-mineru-") as tmp:
        tmp_path = Path(tmp)
        pages_spec = f"{start_pdf}-{end_pdf}"
        if buffer_page:
            pages_spec = f"{start_pdf}-{buffer_page}"
        try:
            zip_path = run_mineru(Path(args.mineru), pdf_path, tmp_path, pages_spec, args.tier)
            extract_dir = tmp_path / "x"
            unpack_zip(zip_path, extract_dir)
        except MineruFailed as exc:
            log({"event": "error", "code": "MINERU_FAILED", "message": str(exc)})
            return 3

        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
            md = extract_markdown(zf, names)
            middle = read_json_member(zf, names, "middle_json.json", "middle.json")
            content_list = read_json_member(zf, names, "content_list.json")
            # fall back to structured_content when content_list is absent
            if content_list is None:
                content_list = read_json_member(zf, names, "structured_content.json")

        # Guard: a scanned slice with no recognised text is a hard failure.
        blocks = iter_blocks(middle)
        total_text = "".join(text_of_block(b) for b in blocks)
        if not md.strip() and not total_text.strip():
            log({"event": "error", "code": "MINERU_FAILED", "message": "empty text from scanned slice"})
            return 3

        # Detect on raw MinerU content_list (raw page_idx is 0-based) before
        # normalization rewrites page_idx to 1-based absolute pages.
        detected_next_chapter = detect_next_chapter(md, content_list)

        middle = normalize_middle(middle, start_pdf, args.start_print)
        content_list = normalize_content_list(content_list, start_pdf, args.start_print)

        truncated = False
        cut_info: dict[str, Any] = {}
        if args.next_section_title:
            middle, content_list, cut_info = truncate_by_title(
                middle, content_list, args.next_section_title, buffer_page=end_pdf + 1)
            truncated = bool(cut_info.get("found"))

        # Restrict merged output to the requested print range if a buffer page
        # survived without truncation.
        pages = (middle.get("pages") or []) if isinstance(middle, dict) else []
        pages = [p for p in pages if start_pdf <= int(p.get("page_idx", 0)) <= end_pdf]
        if isinstance(middle, dict):
            middle["pages"] = pages
            middle["source"] = {"bookId": args.book_id, "startPrint": args.start_print,
                                "endPrint": args.end_print, "pdfPages": [start_pdf, end_pdf]}

        out_dir.mkdir(parents=True, exist_ok=True)
        if extract_dir.exists():
            for item in extract_dir.iterdir():
                target = out_dir / item.name
                if item.is_dir():
                    if target.exists():
                        shutil.rmtree(target)
                    shutil.copytree(item, target)
                else:
                    shutil.copy2(item, target)
        # Always write canonical merged files.
        (out_dir / "markdown.md").write_text(md, encoding="utf-8")
        (out_dir / "middle.json").write_text(json.dumps(middle, ensure_ascii=False, indent=2),
                                             encoding="utf-8")
        (out_dir / "content_list.json").write_text(json.dumps(content_list, ensure_ascii=False, indent=2),
                                                   encoding="utf-8")

        verify: list[dict[str, Any]] = []
        if args.verify_crops and isinstance(middle, dict):
            try:
                verify = crop_verify(fitz, pdf_path, middle, out_dir)
            except Exception as exc:
                log({"event": "verify_crops_failed", "message": str(exc)})

        manifest = {
            "bookId": args.book_id,
            "startPrint": args.start_print,
            "endPrint": args.end_print,
            "pdfPages": [start_pdf, end_pdf],
            "chapter": args.chapter,
            "effectivePdfOffset": offset,
            "bufferPage": buffer_page,
            "pageIdxBase": 1,
            "truncatedByNextSection": truncated,
            "truncation": cut_info,
            "detectedNextChapter": detected_next_chapter,
            "verifyCrops": verify,
            "pdf": str(pdf_path),
        }
        (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                               encoding="utf-8")
        log({"event": "done", "out_dir": str(out_dir), "pages": len(pages),
             "truncated": truncated, "verify_crops": len(verify)})
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
