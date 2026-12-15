#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Archive unreferenced textbook figures and report broken image references.

Public API:
    archive_unreferenced_figs(md_paths, figs_dir, archive_dir=None) -> dict

The archive operation is deliberately stricter than the linter's single-file
mode: before moving anything it scans every supplied Markdown source, writes
``unused.txt`` / ``missing.txt`` / ``external.txt`` into the archive directory,
and aborts physical movement when any reference is missing or points outside
``figs_dir``.  ``unused.txt`` is always a snapshot of the planned archive set.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

_PYTHON_DIR = Path(__file__).resolve().parents[1]
if str(_PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(_PYTHON_DIR))

from md_hard_lint import (  # noqa: E402
    IMAGE_SUFFIXES,
    expand_markdown_paths,
    extract_markdown_images,
)


class FigureAuditConfigError(ValueError):
    """Invalid invocation or unsafe archive location (exit code 2)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_remote(ref: str) -> bool:
    return bool(re.match(r"^https?://", ref, re.I)) or ref.lower().startswith("data:")


def _is_within(path: Path, directory: Path) -> bool:
    try:
        common = os.path.commonpath([
            os.path.normcase(os.path.abspath(str(directory))),
            os.path.normcase(os.path.abspath(str(path))),
        ])
    except ValueError:
        return False
    return common == os.path.normcase(os.path.abspath(str(directory)))


def _write_lines(path: Path, lines: list[str]) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for line in lines:
            handle.write(line + "\n")


def archive_unreferenced_figs(md_paths, figs_dir, archive_dir=None) -> dict:
    """Archive images under ``figs_dir`` not referenced by any Markdown source.

    ``md_paths`` may be one path or an iterable of paths/globs.  A non-``None``
    ``archive_dir`` replaces the default ``<figs_dir.parent>/_work/figs-unref``.
    """
    if isinstance(md_paths, (str, os.PathLike)):
        patterns = [md_paths]
    else:
        patterns = list(md_paths)
    files = expand_markdown_paths(patterns)
    if not files:
        raise FigureAuditConfigError("E0_NO_INPUT_FILES", "no markdown files found")

    figs_abs = Path(os.path.abspath(str(figs_dir)))
    if archive_dir is None:
        archive_abs = figs_abs.parent / "_work" / "figs-unref"
    else:
        archive_abs = Path(os.path.abspath(str(archive_dir)))
    archive_abs = Path(os.path.normpath(str(archive_abs)))

    if _is_within(archive_abs, figs_abs):
        raise FigureAuditConfigError(
            "E0_ARCHIVE_INSIDE_FIGS",
            "archive directory must be outside figsDir; otherwise archived images remain in the figure set",
        )

    task_root = figs_abs.parent

    def display(path: Path) -> str:
        try:
            relative = os.path.relpath(str(path), str(task_root))
        except ValueError:
            relative = str(path)
        return Path(relative).as_posix()

    actual_files: list[Path] = []
    if figs_abs.is_dir():
        for candidate in sorted(figs_abs.rglob("*"), key=lambda p: p.relative_to(figs_abs).as_posix()):
            if candidate.is_file() and candidate.suffix.lower() in IMAGE_SUFFIXES:
                actual_files.append(candidate)

    missing: list[dict] = []
    external_refs: list[dict] = []
    referenced_names: set[str] = set()

    for md_path in files:
        text = md_path.read_text(encoding="utf-8", errors="replace")
        for _alt, raw_path, line in extract_markdown_images(text):
            ref = raw_path.strip()
            if _is_remote(ref):
                continue
            resolved = Path(os.path.abspath(os.path.join(str(md_path.parent), ref)))
            if not _is_within(resolved, figs_abs):
                external_refs.append({"file": str(md_path), "line": line, "ref": ref})
                continue
            if not resolved.is_file():
                missing.append({"file": str(md_path), "line": line, "ref": ref})
                continue
            referenced_names.add(resolved.name)

    unused_files = [path for path in actual_files if path.name not in referenced_names]
    unused_relative = [path.relative_to(figs_abs).as_posix() for path in unused_files]

    archive_abs.mkdir(parents=True, exist_ok=True)
    unused_txt = archive_abs / "unused.txt"
    missing_txt = archive_abs / "missing.txt"
    external_txt = archive_abs / "external.txt"
    _write_lines(unused_txt, unused_relative)
    _write_lines(
        missing_txt,
        [f"[MISSING] {Path(item['file']).name}:{item['line']} -> {item['ref']}" for item in missing],
    )
    _write_lines(
        external_txt,
        [f"[EXTERNAL] {Path(item['file']).name}:{item['line']} -> {item['ref']}" for item in external_refs],
    )

    result = {
        "ok": not missing and not external_refs,
        "abortedReason": None if not missing and not external_refs else "MISSING_OR_EXTERNAL_REFS_DETECTED",
        "figsDir": str(figs_abs),
        "archiveDir": str(archive_abs),
        "referencedCount": len(referenced_names),
        "actualCount": len(actual_files),
        "unusedCount": len(unused_files),
        "moved": [],
        "skippedDuplicates": [],
        "missing": missing,
        "externalRefs": external_refs,
        "unused": unused_relative,
        "lists": {
            "unused": str(unused_txt),
            "missing": str(missing_txt),
            "external": str(external_txt),
        },
    }
    if not result["ok"]:
        return result

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    for source in unused_files:
        relative_path = source.relative_to(figs_abs)
        destination = archive_abs / relative_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        renamed = False

        if destination.exists():
            source_hash = _sha256_file(source)
            if destination.is_file() and _sha256_file(destination) == source_hash:
                # The archive already holds this exact image.  Gemini ruling:
                # remove only this redundant source copy, never the archive copy.
                source.unlink()
                result["skippedDuplicates"].append({
                    "file": display(source),
                    "from": display(source),
                    "existingArchive": display(destination),
                    "sha256": source_hash,
                })
                continue
            stem, suffix = destination.stem, destination.suffix
            destination = destination.with_name(f"{stem}__dup{stamp}{suffix}")
            counter = 2
            while destination.exists():
                destination = destination.with_name(f"{stem}__dup{stamp}_{counter}{suffix}")
                counter += 1
            renamed = True

        shutil.move(str(source), str(destination))
        result["moved"].append({
            "from": display(source),
            "to": display(destination),
            "renamed": renamed,
        })

    return result


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("md_paths", nargs="+", help="Markdown source file(s), directory(ies), or glob(s)")
    parser.add_argument("--figs-dir", required=True, help="figure directory to audit and archive from")
    parser.add_argument("--archive-dir", default=None, help="archive directory (default: <figsDir>/../_work/figs-unref)")
    parser.add_argument("--json", action="store_true", help="(always) print JSON result")
    args = parser.parse_args(argv)
    try:
        result = archive_unreferenced_figs(args.md_paths, args.figs_dir, args.archive_dir)
    except FigureAuditConfigError as error:
        print(json.dumps({
            "ok": False,
            "error": error.code,
            "message": error.message,
        }, ensure_ascii=False, indent=2))
        return 2
    except Exception as error:  # keep machine-readable failures for the TS wrapper
        print(json.dumps({
            "ok": False,
            "error": "FIGURE_AUDIT_FAILED",
            "message": str(error),
        }, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
