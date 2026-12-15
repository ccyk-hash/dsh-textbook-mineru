#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Persistent, lock-safe page preview rendering for textbook review (U-05).

The legacy renderer wrote temporary files into the system TEMP directory and
could leave handles open.  This module always writes durable PNG previews to::

    <outDir>/_build/render/p{page:03d}_dpi{dpi}.png

and keeps the PyMuPDF document inside a context manager so the PDF handle is
released as soon as rendering finishes.  DOC/DOCX inputs are first converted to
`<outDir>/_build/render/<stem>.pdf` with headless LibreOffice.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

SUPPORTED_EXTENSIONS = {".pdf", ".docx", ".doc"}
MIN_DPI = 72
MAX_DPI = 600
DEFAULT_DPI = 150


class RenderError(RuntimeError):
    """Structured error carrying a stable machine-readable code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # pragma: no cover - exercised via CLI
        raise RenderError("E_USAGE", message)


def validate_dpi(value: Any) -> int:
    """Return an integer DPI in [72, 600], otherwise raise E_INVALID_DPI."""
    if isinstance(value, bool):
        raise RenderError("E_INVALID_DPI", "dpi 必须是 72–600 的整数")
    if isinstance(value, str):
        text = value.strip()
        if not re.fullmatch(r"[+-]?\d+", text):
            raise RenderError("E_INVALID_DPI", f"dpi 不是有效整数：{value!r}")
        value = int(text)
    if not isinstance(value, int):
        raise RenderError("E_INVALID_DPI", "dpi 必须是 72–600 的整数")
    if value < MIN_DPI or value > MAX_DPI:
        raise RenderError(
            "E_INVALID_DPI",
            f"dpi={value} 超出允许范围 [{MIN_DPI}, {MAX_DPI}]",
        )
    return value


def parse_pages_spec(pages: Any) -> list[int] | None:
    """Parse page ranges such as ``[1, 3, 5]`` or ``"1,3-5"``.

    ``None`` / empty string / empty list means all pages.  Parsed page numbers
    are de-duplicated while preserving their first-seen order.  Range bounds
    are validated against the PDF page count later by :func:`render_preview`.
    """
    if pages is None:
        return None
    if isinstance(pages, str):
        text = pages.strip()
        if not text:
            return None
        tokens: list[Any] = text.split(",")
    elif isinstance(pages, (list, tuple)):
        if len(pages) == 0:
            return None
        tokens = list(pages)
    else:
        raise RenderError("E_INVALID_PAGES", "pages 必须是整数数组或范围字符串")

    result: list[int] = []
    seen: set[int] = set()

    def add(page: int) -> None:
        if page < 1:
            raise RenderError("E_INVALID_PAGES", f"页码必须从 1 开始：{page}")
        if page not in seen:
            seen.add(page)
            result.append(page)

    for raw in tokens:
        if isinstance(raw, bool):
            raise RenderError("E_INVALID_PAGES", f"无效页码：{raw!r}")
        if isinstance(raw, int):
            add(raw)
            continue
        if not isinstance(raw, str):
            raise RenderError("E_INVALID_PAGES", f"无效页码：{raw!r}")
        token = raw.strip()
        match = re.fullmatch(r"(\d+)\s*(?:-\s*(\d+))?", token)
        if not match:
            raise RenderError("E_INVALID_PAGES", f"无效页码范围：{raw!r}")
        start = int(match.group(1))
        end = int(match.group(2)) if match.group(2) is not None else start
        if start < 1 or end < 1:
            raise RenderError("E_INVALID_PAGES", f"页码必须从 1 开始：{raw!r}")
        if start > end:
            raise RenderError("E_INVALID_PAGES", f"页码范围起点大于终点：{raw!r}")
        for page in range(start, end + 1):
            add(page)
    return result


def resolve_soffice(explicit: str | Path | None = None) -> str:
    """Locate a LibreOffice executable without relying on a hard-coded path."""
    candidates: list[str] = []
    for item in (explicit, os.environ.get("TEXTBOOK_SOFFICE"), os.environ.get("SOFFICE_EXE")):
        if item:
            candidates.append(str(item))
    for name in ("soffice", "soffice.exe", "libreoffice"):
        found = shutil.which(name)
        if found:
            candidates.append(found)
    candidates.extend([
        r"C:\Program Files\LibreOffice\program\soffice.exe",
        r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
        "/usr/bin/soffice",
        "/usr/local/bin/soffice",
        "/Applications/LibreOffice.app/Contents/MacOS/soffice",
    ])
    for candidate in candidates:
        path = Path(candidate)
        if path.is_file():
            return str(path)
        found = shutil.which(candidate)
        if found:
            return found
    raise RenderError(
        "E_SOFFICE_NOT_FOUND",
        "需要 LibreOffice 才能将 DOC/DOCX 转为 PDF；可用 TEXTBOOK_SOFFICE 指定 soffice 可执行文件",
    )


def convert_to_pdf(source: Path, render_dir: Path, soffice: str | Path | None = None) -> Path:
    """Convert DOC/DOCX to ``render_dir/<stem>.pdf`` using headless LibreOffice."""
    exe = resolve_soffice(soffice)
    render_dir.mkdir(parents=True, exist_ok=True)
    expected = render_dir / f"{source.stem}.pdf"
    if expected.exists():
        try:
            expected.unlink()
        except OSError as exc:
            raise RenderError("E_CONVERT_FAILED", f"无法清理旧的中间 PDF：{expected} ({exc})") from exc
    cmd = [
        exe,
        "--headless",
        "--convert-to",
        "pdf",
        "--outdir",
        str(render_dir),
        str(source),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RenderError("E_CONVERT_FAILED", f"LibreOffice 转换失败：{exc}") from exc
    if proc.returncode != 0 or not expected.is_file():
        stderr = (proc.stderr or "").strip()[-800:]
        stdout = (proc.stdout or "").strip()[-400:]
        detail = stderr or stdout or f"exit={proc.returncode}"
        raise RenderError(
            "E_CONVERT_FAILED",
            f"LibreOffice 未产出预期 PDF：{expected}（{detail}）",
        )
    return expected.resolve()


def _load_fitz():
    try:
        import pymupdf as fitz  # type: ignore
        return fitz
    except Exception:
        try:
            import fitz  # type: ignore
            return fitz
        except Exception as exc:
            raise RenderError("E_PDF_LIBRARY_MISSING", f"PyMuPDF (fitz) 不可用：{exc}") from exc


def render_preview(
    file_path: str | Path,
    out_dir: str | Path | None = None,
    *,
    pages: Any = None,
    dpi: Any = DEFAULT_DPI,
    soffice: str | Path | None = None,
) -> dict[str, Any]:
    """Render a PDF/DOC/DOCX to persistent PNG previews and return metadata."""
    source = Path(file_path).expanduser().resolve()
    if not source.is_file():
        raise RenderError("E_FILE_NOT_FOUND", f"找不到输入文件：{source}")
    if source.suffix.lower() not in SUPPORTED_EXTENSIONS:
        raise RenderError(
            "E_UNSUPPORTED_EXT",
            f"仅支持 .pdf/.docx/.doc，收到：{source.suffix or '(无扩展名)'}",
        )

    checked_dpi = validate_dpi(dpi)
    requested_pages = parse_pages_spec(pages)
    root = Path(out_dir).expanduser().resolve() if out_dir else source.parent
    render_dir = root / "_build" / "render"
    render_dir.mkdir(parents=True, exist_ok=True)

    if source.suffix.lower() == ".pdf":
        pdf_path = source
    else:
        pdf_path = convert_to_pdf(source, render_dir, soffice)

    fitz = _load_fitz()
    rendered_files: list[str] = []
    rendered_pages: list[dict[str, Any]] = []
    try:
        with fitz.open(str(pdf_path)) as doc:
            page_count = int(doc.page_count)
            if requested_pages is None:
                pages_to_render = list(range(1, page_count + 1))
            else:
                pages_to_render = requested_pages
            out_of_range = [p for p in pages_to_render if p < 1 or p > page_count]
            if out_of_range:
                raise RenderError(
                    "E_PAGE_OUT_OF_RANGE",
                    f"页码超出范围：{out_of_range}（文档共 {page_count} 页）",
                )
            for page_number in pages_to_render:
                page = doc.load_page(page_number - 1)
                pixmap = page.get_pixmap(dpi=checked_dpi, alpha=False)
                target = (render_dir / f"p{page_number:03d}_dpi{checked_dpi}.png").resolve()
                pixmap.save(str(target))
                rendered_files.append(str(target))
                rendered_pages.append({"page": page_number, "path": str(target), "dpi": checked_dpi})
    except RenderError:
        raise
    except Exception as exc:
        raise RenderError("E_RENDER_FAILED", f"渲染失败：{exc}") from exc

    return {
        "ok": True,
        "filePath": str(source),
        "pdfPath": str(pdf_path),
        "outDir": str(root),
        "renderDir": str(render_dir.resolve()),
        "dpi": checked_dpi,
        "pageCount": page_count,
        "pages": pages_to_render,
        "renderedFiles": rendered_files,
        "renderedPages": rendered_pages,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = _ArgumentParser(description="Render PDF pages into persistent PNG preview files")
    parser.add_argument("file_path", help="input .pdf/.docx/.doc path")
    parser.add_argument("--out-dir", default=None, help="output root (default: input parent directory)")
    parser.add_argument("--pages", default=None, help='1-based pages/ranges, e.g. "1,3-5" (default: all)')
    parser.add_argument("--dpi", default=str(DEFAULT_DPI), help="render DPI in [72, 600] (default: 150)")
    parser.add_argument("--soffice", default=None, help="optional explicit LibreOffice executable")
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        args = _build_parser().parse_args(argv)
        result = render_preview(
            args.file_path,
            args.out_dir,
            pages=args.pages,
            dpi=args.dpi,
            soffice=args.soffice,
        )
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except RenderError as exc:
        print(json.dumps({"ok": False, "code": exc.code, "message": exc.message}, ensure_ascii=False))
        return 1
    except Exception as exc:  # defensive: CLI always returns structured JSON
        print(json.dumps({"ok": False, "code": "E_RENDER_FAILED", "message": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
