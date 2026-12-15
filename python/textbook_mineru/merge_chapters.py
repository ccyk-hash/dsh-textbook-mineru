#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Structured, atomic chapter-batch merger (U-06).

Default mode validates heading numbering and blocks on duplicate / skipped
numbers without touching the output file.  Explicit ``--renumber`` rewrites
each heading level sequentially inside its parent scope while preserving the
original title suffix and numeral style.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

# --- Heading regexes (adjudicated U-06 contract) ---------------------------
CHAPTER_RE = re.compile(r"^#\s*第\s*([一二三四五六七八九十百\d]+)\s*章\b")
SECTION_RE = re.compile(r"^##\s*([一二三四五六七八九十]+)、")
SUBSECTION_RE = re.compile(r"^###\s*([（(])([一二三四五六七八九十]+)([）)])")
ITEM_RE = re.compile(r"^####\s*(\d+)([.、])")
ANY_ATX_HEADING_RE = re.compile(r"^(#{1,6})(?:\s+|$)")

BATCH_NOTE_OPEN_RE = re.compile(r"^:::note\s*本批覆盖.*$")
BATCH_NOTE_CLOSE_RE = re.compile(r"^:::\s*$")


class MergeError(RuntimeError):
    """Parameter / IO error with a stable error code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # pragma: no cover - CLI path
        raise MergeError("E_USAGE", message)


_CN_DIGITS = "零一二三四五六七八九"
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}


def chinese_to_int(text: str) -> int:
    """Convert simple Chinese numerals such as 三、十二、一百零五 to int."""
    if not text:
        raise ValueError("empty Chinese numeral")
    if text.isdigit():
        return int(text)
    total = 0
    number = 0
    for ch in text:
        if ch in _CN_DIGITS:
            number = _CN_DIGITS.index(ch)
        elif ch in _CN_UNITS:
            unit = _CN_UNITS[ch]
            if number == 0:
                number = 1
            total += number * unit
            number = 0
        else:
            raise ValueError(f"unsupported Chinese numeral: {text!r}")
    return total + number


def int_to_chinese(value: int) -> str:
    """Convert 1..9999 to the conventional Chinese numeral sequence."""
    if value <= 0:
        return _CN_DIGITS[0] if value == 0 else str(value)
    if value >= 10000:
        return str(value)

    def below_100(n: int, tens_with_one: bool) -> str:
        tens, ones = divmod(n, 10)
        if tens == 0:
            return _CN_DIGITS[ones] if ones else ""
        if tens == 1 and not tens_with_one:
            head = "十"
        else:
            head = _CN_DIGITS[tens] + "十"
        return head + (_CN_DIGITS[ones] if ones else "")

    if value < 10:
        return _CN_DIGITS[value]
    if value < 100:
        return below_100(value, tens_with_one=False)
    if value < 1000:
        hundreds, rem = divmod(value, 100)
        head = _CN_DIGITS[hundreds] + "百"
        if rem == 0:
            return head
        if rem < 10:
            return head + "零" + _CN_DIGITS[rem]
        return head + below_100(rem, tens_with_one=True)
    thousands, rem = divmod(value, 1000)
    head = _CN_DIGITS[thousands] + "千"
    if rem == 0:
        return head
    if rem < 10:
        return head + "零" + _CN_DIGITS[rem]
    if rem < 100:
        return head + "零" + below_100(rem, tens_with_one=True)
    return head + int_to_chinese(rem)


def _normal_path(path: Path) -> str:
    return os.path.normcase(str(path.expanduser().resolve()))


def _strip_batch_note_blocks(text: str, source: Path) -> tuple[list[str], int]:
    """Remove only metadata blocks opening with ``:::note 本批覆盖``."""
    lines = text.splitlines()
    kept: list[str] = []
    stripped = 0
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if BATCH_NOTE_OPEN_RE.match(line):
            close = None
            for j in range(idx + 1, len(lines)):
                if BATCH_NOTE_CLOSE_RE.match(lines[j]):
                    close = j
                    break
            if close is None:
                raise MergeError(
                    "E_NOTE_BLOCK_UNCLOSED",
                    f"{source}:{idx + 1} 的本批覆盖 :::note 块缺少闭合 :::",
                )
            stripped += 1
            idx = close + 1
            continue
        kept.append(line)
        idx += 1
    return kept, stripped


def _rewrite_chapter(line: str, match: re.Match[str], expected: int) -> str:
    old_token = match.group(1)
    new_token = str(expected) if old_token.isdigit() else int_to_chinese(expected)
    suffix = line[match.end():]
    return f"# 第{new_token}章{suffix}"


def _rewrite_section(line: str, match: re.Match[str], expected: int) -> str:
    suffix = line[match.end():]
    return f"## {int_to_chinese(expected)}、{suffix}"


def _rewrite_subsection(line: str, match: re.Match[str], expected: int) -> str:
    opening, _old, closing = match.group(1), match.group(2), match.group(3)
    suffix = line[match.end():]
    return f"### {opening}{int_to_chinese(expected)}{closing}{suffix}"


def _rewrite_item(line: str, match: re.Match[str], expected: int) -> str:
    delimiter = match.group(2)
    suffix = line[match.end():]
    return f"#### {expected}{delimiter}{suffix}"


def _conflict(
    level: str,
    line_no: int,
    heading: str,
    expected: int,
    actual: int,
    previous: int,
) -> dict[str, Any]:
    if actual > expected:
        kind = "gap"
    elif actual == previous and previous > 0:
        kind = "duplicate"
    elif actual < expected:
        kind = "duplicate" if actual == previous else "out_of_order"
    else:
        kind = "gap"
    return {
        "level": level,
        "line": line_no,
        "heading": heading,
        "kind": kind,
        "expected": expected,
        "actual": actual,
    }


def _process_numbering(
    lines: list[str],
    *,
    renumber: bool,
) -> tuple[list[str], list[dict[str, Any]], list[str]]:
    """Validate or renumber all recognized heading levels."""
    conflicts: list[dict[str, Any]] = []
    renumbered: list[str] = []
    output: list[str] = []

    chapter_seq = 0
    section_seq = 0
    subsection_seq = 0
    item_seq = 0

    for idx, original in enumerate(lines):
        line_no = idx + 1
        # Four numbered heading kinds, from deepest to shallowest.
        m = ITEM_RE.match(original)
        if m:
            actual = int(m.group(1))
            expected = item_seq + 1
            if renumber:
                item_seq = expected
                rewritten = _rewrite_item(original, m, expected)
                if rewritten != original:
                    renumbered.append(f"{original} -> {rewritten}")
                output.append(rewritten)
            else:
                if actual != expected:
                    conflicts.append(_conflict("H4", line_no, original, expected, actual, item_seq))
                item_seq = actual
                output.append(original)
            continue

        m = SUBSECTION_RE.match(original)
        if m:
            actual = chinese_to_int(m.group(2))
            expected = subsection_seq + 1
            if renumber:
                subsection_seq = expected
                rewritten = _rewrite_subsection(original, m, expected)
                if rewritten != original:
                    renumbered.append(f"{original} -> {rewritten}")
                output.append(rewritten)
            else:
                if actual != expected:
                    conflicts.append(_conflict("H3", line_no, original, expected, actual, subsection_seq))
                subsection_seq = actual
                output.append(original)
            # A numbered H3 is also a new parent scope for H4 items.
            item_seq = 0
            continue

        m = SECTION_RE.match(original)
        if m:
            actual = chinese_to_int(m.group(1))
            expected = section_seq + 1
            if renumber:
                section_seq = expected
                rewritten = _rewrite_section(original, m, expected)
                if rewritten != original:
                    renumbered.append(f"{original} -> {rewritten}")
                output.append(rewritten)
            else:
                if actual != expected:
                    conflicts.append(_conflict("H2", line_no, original, expected, actual, section_seq))
                section_seq = actual
                output.append(original)
            # Every H2 heading opens a new H3/H4 parent scope.
            subsection_seq = 0
            item_seq = 0
            continue

        m = CHAPTER_RE.match(original)
        if m:
            actual = chinese_to_int(m.group(1))
            expected = chapter_seq + 1
            if renumber:
                chapter_seq = expected
                rewritten = _rewrite_chapter(original, m, expected)
                if rewritten != original:
                    renumbered.append(f"{original} -> {rewritten}")
                output.append(rewritten)
            else:
                if actual != expected:
                    conflicts.append(_conflict("H1", line_no, original, expected, actual, chapter_seq))
                chapter_seq = actual
                output.append(original)
            section_seq = 0
            subsection_seq = 0
            item_seq = 0
            continue

        # Unnumbered headings never participate in numbering, but they still
        # open a new child scope (e.g. an unnumbered H2 starts H3 at （一）).
        heading = ANY_ATX_HEADING_RE.match(original)
        if heading:
            depth = len(heading.group(1))
            if depth == 1:
                section_seq = 0
                subsection_seq = 0
                item_seq = 0
            elif depth == 2:
                subsection_seq = 0
                item_seq = 0
            elif depth == 3:
                item_seq = 0
        output.append(original)

    return output, conflicts, renumbered


def _human_conflicts(report: dict[str, Any]) -> list[str]:
    labels = {"H1": "章", "H2": "节", "H3": "小节", "H4": "条目"}
    lines: list[str] = []
    for item in report.get("conflicts", []):
        label = labels.get(str(item.get("level")), str(item.get("level")))
        lines.append(
            f"冲突行 {item.get('line')}｜{label}｜{item.get('kind')}："
            f"期望 {item.get('expected')}，实际 {item.get('actual')}｜{item.get('heading')}"
        )
    return lines


def merge_chapter_files(
    inputs: list[str | Path],
    output_path: str | Path,
    *,
    renumber: bool = False,
) -> dict[str, Any]:
    """Merge ordered batch files into output_path and return a JSON-safe report."""
    if not inputs:
        raise MergeError("E_NO_INPUTS", "至少需要一个输入分片 Markdown")
    if not output_path:
        raise MergeError("E_OUTPUT_REQUIRED", "必须用 -o/--output 指定输出路径")

    input_paths = [Path(p).expanduser().resolve() for p in inputs]
    output = Path(output_path).expanduser().resolve()
    output_norm = _normal_path(output)
    for source in input_paths:
        if _normal_path(source) == output_norm:
            raise MergeError("E_OUTPUT_IS_INPUT", f"输出路径不得覆盖任何输入文件：{source}")
        if not source.is_file():
            raise MergeError("E_INPUT_NOT_FOUND", f"找不到输入分片：{source}")

    merged_lines: list[str] = []
    stripped_blocks = 0
    for source in input_paths:
        try:
            text = source.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as exc:
            raise MergeError("E_INPUT_READ", f"无法读取输入分片 {source}：{exc}") from exc
        kept, count = _strip_batch_note_blocks(text, source)
        merged_lines.extend(kept)
        stripped_blocks += count

    processed, conflicts, renumbered = _process_numbering(merged_lines, renumber=renumber)
    base_report: dict[str, Any] = {
        "outputPath": str(output),
        "mergedFiles": len(input_paths),
        "strippedNoteBlocks": stripped_blocks,
        "renumbered": renumbered,
        "conflicts": conflicts,
        "warnings": [],
    }

    if conflicts and not renumber:
        message = f"检测到 {len(conflicts)} 处标题编号冲突，已阻断合并且未写出输出"
        return {
            "ok": False,
            "code": "E_CHAPTER_MERGE_CONFLICT",
            "message": message,
            **base_report,
        }

    merged_text = ("\n".join(processed) + "\n") if processed else ""
    temp = Path(str(output) + ".tmp")
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        temp.write_text(merged_text, encoding="utf-8", newline="\n")
        os.replace(temp, output)
    except OSError as exc:
        try:
            if temp.exists():
                temp.unlink()
        except OSError:
            pass
        raise MergeError("E_OUTPUT_WRITE", f"写出合并结果失败：{exc}") from exc

    return {"ok": True, **base_report}


def _build_parser() -> argparse.ArgumentParser:
    parser = _ArgumentParser(description="Merge ordered textbook batch Markdown files with numbering checks")
    parser.add_argument("inputs", nargs="+", help="ordered batch Markdown files")
    parser.add_argument("-o", "--output", required=True, help="output merged Markdown path")
    parser.add_argument("--renumber", action="store_true", help="explicitly rewrite heading numbers sequentially")
    parser.add_argument("--json", action="store_true", help="emit a machine-readable JSON report")
    return parser


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    want_json = "--json" in raw_argv
    try:
        args = _build_parser().parse_args(raw_argv)
        report = merge_chapter_files(args.inputs, args.output, renumber=bool(args.renumber))
    except MergeError as exc:
        report = {"ok": False, "code": exc.code, "message": exc.message}
        if want_json:
            print(json.dumps(report, ensure_ascii=False))
        else:
            print(f"[{exc.code}] {exc.message}", file=sys.stderr)
        return 1
    except Exception as exc:  # defensive: stable structured CLI output
        report = {"ok": False, "code": "E_MERGE_FAILED", "message": str(exc)}
        if want_json:
            print(json.dumps(report, ensure_ascii=False))
        else:
            print(f"[E_MERGE_FAILED] {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    elif report.get("ok"):
        print(
            f"合并完成：{report['mergedFiles']} 个分片 → {report['outputPath']}；"
            f"剥离本批覆盖 note {report['strippedNoteBlocks']} 个；"
            f"重编号 {len(report['renumbered'])} 处"
        )
    else:
        for line in _human_conflicts(report):
            print(line)
        print(report["message"])
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
