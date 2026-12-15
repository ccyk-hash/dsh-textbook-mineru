#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Markdown relay hard-rule linter for dsh-textbook-mineru (Task 4).

All hard rules are enforced at the .md stage with zero tolerance: any ERROR
blocks compilation.  Output is a JSON report on stdout.

Rules (numbered as in dsh_mineru_textbook_plugin_spec.md section 4, Task 4):
  1  formula-number spacing: inside $$...$$ no \\qquad, \\quad, \\hspace, \\tag{
  2  alignment: no \\begin{aligned}; only \\begin{array}{rl}; no \\\\[Npt]
  3  banned commands: \\dot{, \\ddot{ (use ' / ''), \\ce{} (use ```rx),
     empty-argument commands (\\sqrt{} , bare ^\\circ with empty base),
     Chinese characters inside formulas (including \\text{中文})
  4  inline delimiters: only $...$, no \\(...\\)
  5  headings: # .. #### lines must not contain $ or math
  6  container/badge syntax: ::: add|imp|cau|key|deriv|gist|res|note ... :::
     (nothing here is banned; the rule checks container balance/structure)
  7  tables: plain Markdown tables, no raw HTML colspan/rowspan
  8  image two-way consistency: every ![](...) exists under figs dir (or
     images dir) and every file in that dir is referenced
  9  placeholders / control chars: <!--PART, [TBD], \x00-\x08
 10  ordered lists interrupted by $$...$$ blocks: WARN, md_to_html.py converts
     them to explicit step paragraphs
 11  images in prose: a balanced-bracket scanner handles nested [...] in alt
     text and skips fenced/inline code; image paths/titles use the Markdown
     destination rules
 12  unsupported tilde subscripts in prose: WARN on ~sub~ notation outside
     fenced/inline code and math, while leaving numeric ranges such as 10~20
     alone

CLI (adjudicated by Gemini):
  python md_hard_lint.py <md_or_dir> [--figs-dir DIR] [--json]
Output:
  {"ok": bool, "files": [{"file":..., "errors":[...], "warnings":[...]}],
   "errors": int, "warnings": int}
Exit code: 0 if no ERROR, 1 if any ERROR, 2 if input missing.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# helpers to scan fenced code / inline code so that examples are not linted
# ---------------------------------------------------------------------------

INLINE_MATH_RE = re.compile(r"(?<!\$)\$(?!\$)([^$\n]+?)(?<!\$)\$(?!\$)")
TILDE_SUB_RE = re.compile(r"~[A-Za-z0-9+\-−/]{1,10}~")


def _opening_fence(line: str):
    """Return (marker_char, run_length) for a CommonMark-style fence opener."""
    m = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line.rstrip("\r"))
    if not m:
        return None
    run, info = m.groups()
    # A backtick fence's info string may not contain a backtick.
    if run[0] == "`" and "`" in info:
        return None
    return run[0], len(run)


def _is_closing_fence(line: str, marker: str, run_length: int) -> bool:
    m = re.match(r"^ {0,3}(`+|~+)[ \t]*\r?$", line)
    return bool(m and m.group(1)[0] == marker and len(m.group(1)) >= run_length)


def strip_fenced_blocks(text: str) -> str:
    """Blank fenced code blocks (``` or ~~~), preserving every newline/line number."""
    out: list[str] = []
    fence = None
    for line in text.split("\n"):
        if fence is not None:
            if _is_closing_fence(line, fence[0], fence[1]):
                fence = None
            out.append("")
            continue
        opened = _opening_fence(line)
        if opened is not None:
            fence = opened
            out.append("")
        else:
            out.append(line)
    return "\n".join(out)


def split_math_and_code(text: str):
    """Return a list of (kind, line_no, content) segments.

    kind in {"text", "code", "display"}:
      - "code": inside fenced ``` blocks (except ```rx which is a reaction block:
        scanned as "rx" text with no math rules, but control char rules apply)
      - "display": inside $$...$$ (may span several lines)
      - "text": ordinary markdown text
    """
    lines = text.split("\n")
    segs = []
    fence = None
    fence_start = 0
    fence_lines: list[str] = []
    in_display = False
    disp_buf: list[str] = []
    disp_start = 0
    for idx, line in enumerate(lines, start=1):
        s = line.strip()
        if fence is not None:
            if _is_closing_fence(line, fence[0], fence[1]):
                # closing fence
                segs.append(("code", fence_start, "\n".join(fence_lines)))
                fence = None
                fence_lines = []
            else:
                fence_lines.append(line)
            continue
        opened = _opening_fence(line)
        if opened is not None:
            fence = opened
            fence_start = idx
            fence_lines = []
            continue
        if in_display:
            if "$$" in line:
                # close display math at first $$
                pre, post = line.split("$$", 1)
                disp_buf.append(pre)
                segs.append(("display", disp_start, "\n".join(disp_buf)))
                disp_buf = []
                in_display = False
                # remainder of line handled below as text by re-queueing
                if post.strip():
                    segs.append(("text", idx, "$$" + post))
                continue
            disp_buf.append(line)
            continue
        # outside code/display: detect $$ opens
        if "$$" in line:
            before, rest = line.split("$$", 1)
            if "$$" in rest:
                # single-line display math
                disp, after = rest.split("$$", 1)
                if before.strip():
                    segs.append(("text", idx, before))
                segs.append(("display", idx, disp))
                if after.strip():
                    segs.append(("text", idx, after))
            else:
                if before.strip():
                    segs.append(("text", idx, before))
                in_display = True
                disp_start = idx
                disp_buf = [rest]
            continue
        segs.append(("text", idx, line))
    if in_display:
        segs.append(("display", disp_start, "\n".join(disp_buf)))
    if fence is not None:
        segs.append(("code", fence_start, "\n".join(fence_lines)))
    return segs


def _backtick_run_length(text: str, start: int) -> int:
    end = start
    while end < len(text) and text[end] == "`":
        end += 1
    return end - start


def _find_code_span_end(text: str, start: int) -> int | None:
    """Return the index just past a closing backtick run, or None if unmatched."""
    run_length = _backtick_run_length(text, start)
    i = start + run_length
    while i < len(text):
        if text[i] != "`":
            i += 1
            continue
        candidate_length = _backtick_run_length(text, i)
        i += candidate_length
        if candidate_length == run_length:
            return i
    return None


def strip_inline_code(s: str) -> str:
    """Blank inline code spans, including multi-backtick spans, keeping offsets."""
    chars = list(s)
    i = 0
    while i < len(s):
        if s[i] != "`":
            i += 1
            continue
        end = _find_code_span_end(s, i)
        if end is None:
            i += _backtick_run_length(s, i)
            continue
        chars[i:end] = [" "] * (end - i)
        i = end
    return "".join(chars)


def line_of_offset(text: str, off: int) -> int:
    return text.count("\n", 0, off) + 1


def _find_closing_bracket(text: str, opening: int) -> int | None:
    """Match a balanced [...] label, skipping escapes and inline code."""
    depth = 0
    i = opening
    while i < len(text):
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "`":
            end = _find_code_span_end(text, i)
            if end is not None:
                i = end
                continue
            i += _backtick_run_length(text, i)
            continue
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return None


def _parse_image_destination(text: str, lparen: int):
    """Parse '(destination "optional title")'; return (path, end_index) or None."""
    n = len(text)
    i = lparen + 1
    while i < n and text[i] in " \t\r\n":
        i += 1
    if i >= n:
        return None
    if text[i] == "<":
        start = i + 1
        i = start
        while i < n and text[i] != ">":
            if text[i] in "\r\n<":
                return None
            if text[i] == "\\" and i + 1 < n:
                i += 2
            else:
                i += 1
        if i >= n:
            return None
        path = text[start:i]
        i += 1
    else:
        start = i
        depth = 0
        while i < n:
            ch = text[i]
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch in " \t\r\n":
                break
            if ch == "(":
                depth += 1
            elif ch == ")":
                if depth == 0:
                    break
                depth -= 1
            i += 1
        if depth != 0:
            return None
        path = text[start:i]

    while i < n and text[i] in " \t\r\n":
        i += 1
    if i < n and text[i] == ")":
        return path, i + 1
    if i >= n or text[i] not in "\"'(":
        return None

    title_open = text[i]
    title_close = ")" if title_open == "(" else title_open
    title_depth = 1 if title_open == "(" else 0
    i += 1
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if title_open == "(":
            if ch == "(":
                title_depth += 1
            elif ch == ")":
                title_depth -= 1
                if title_depth == 0:
                    i += 1
                    break
        elif ch == title_close:
            i += 1
            title_depth = 0
            break
        i += 1
    if title_depth != 0:
        return None
    while i < n and text[i] in " \t\r\n":
        i += 1
    if i < n and text[i] == ")":
        return path, i + 1
    return None


def extract_markdown_images(md_text: str):
    """Extract (alt, path, line) for inline images in prose, not code blocks."""
    text = strip_fenced_blocks(md_text)
    images: list[tuple[str, str, int]] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "`":
            end = _find_code_span_end(text, i)
            if end is not None:
                i = end
                continue
            i += _backtick_run_length(text, i)
            continue
        if ch == "!" and i + 1 < n and text[i + 1] == "[":
            closing = _find_closing_bracket(text, i + 1)
            if closing is not None and closing + 1 < n and text[closing + 1] == "(":
                parsed = _parse_image_destination(text, closing + 1)
                if parsed is not None:
                    path, end = parsed
                    alt = text[i + 2:closing]
                    images.append((alt, path, line_of_offset(text, i)))
                    i = end
                    continue
        i += 1
    return images


# ---------------------------------------------------------------------------
# individual rule checks
# ---------------------------------------------------------------------------


def check_display_math(code: str):
    """Rules 1-3 for a display-math block."""
    errs = []
    # rule 1
    for m in re.finditer(r"\\(qquad|quad|hspace|tag)\b|\\(tag)\{", code):
        errs.append(("E1_FORMULA_NUM_SPACING",
                     f"forbidden spacing/number macro {m.group(0)} inside $$...$$ "
                     f"(only escaped space '\\ ' is allowed before the number)"))
    # rule 2
    if re.search(r"\\begin\{aligned\}", code):
        errs.append(("E2_ALIGNED", "\\begin{aligned} is forbidden; use \\begin{array}{rl}"))
    for m in re.finditer(r"\\\\\s*\[[0-9.]+\s*pt\]", code):
        errs.append(("E2_LINEBREAK_PT", f"forbidden line break spacing {m.group(0)!r}"))
    errs.extend(check_banned_commands(code))
    return errs


def check_banned_commands(code: str):
    errs = []
    if re.search(r"\\dot\{", code):
        errs.append(("E3_DOT", "\\dot{...} is forbidden; use prime notation ' "))
    if re.search(r"\\ddot\{", code):
        errs.append(("E3_DDOT", "\\ddot{...} is forbidden; use '' "))
    if re.search(r"\\ce\{", code):
        errs.append(("E3_CE", "\\ce{...} is forbidden; write a ```rx linear block"))
    # empty argument commands
    for m in re.finditer(r"\\sqrt\s*\{\s*\}", code):
        errs.append(("E3_EMPTY_SQRT", "empty \\sqrt{} argument"))
    if re.search(r"(^|[^\\\w\}])\^\s*\\circ", code):
        errs.append(("E3_EMPTY_SUP", "bare ^\\circ with empty base"))
    # Chinese characters inside formulas
    if re.search(r"[\u4e00-\u9fff]", code):
        errs.append(("E3_CJK_IN_MATH", "Chinese characters inside math (including \\text{中文})"))
    return errs


def check_text_segment(line: str, idx: int, text_state: dict):
    """Rules 4,5,7,9 and inline-math parts of 3 for one text line."""
    errs = []
    warns = []
    # rule 9 placeholders / control chars apply to raw text regardless
    if "<!--PART" in line:
        errs.append(("E9_PLACEHOLDER", "forbidden placeholder <!--PART"))
    if "[TBD]" in line:
        errs.append(("E9_PLACEHOLDER", "forbidden placeholder [TBD]"))
    if re.search(r"[\x00-\x08]", line):
        errs.append(("E9_CONTROL_CHAR", "control character U+0000..U+0008 found"))
    # rule 4: \( ... \)
    if re.search(r"\\\(|\\\)", line):
        errs.append(("E4_INLINE_DELIM", "inline math must use $...$; \\( ... \\) is forbidden"))
    # rule 5: heading lines
    m = re.match(r"^(#{1,4})\s+(.*)$", line)
    if m:
        if "$" in m.group(2) or re.search(r"\\[a-zA-Z]+", m.group(2)):
            errs.append(("E5_HEADING_MATH", "heading line must not contain $ or math"))
    # rule 7: raw html table spans
    if re.search(r"<t[dh][^>]*\b(rowspan|colspan)\b", line, re.I):
        errs.append(("E7_HTML_SPAN", "raw HTML colspan/rowspan in table; use Markdown table"))
    # inline math $...$ content
    stripped = strip_inline_code(line)
    for im in INLINE_MATH_RE.finditer(stripped):
        inner = im.group(1)
        errs.extend(check_banned_commands(inner))
        if re.search(r"\\(qquad|quad|hspace|tag)\b", inner):
            errs.append(("E1_FORMULA_NUM_SPACING", "forbidden spacing macro in inline math"))
    # rule 12: Pandoc-style ~sub~ in ordinary prose is not supported.
    # Mask inline math as well as code so formulas such as $k_{-1}$ never warn.
    prose = INLINE_MATH_RE.sub(lambda m: " " * len(m.group(0)), stripped)
    for tm in TILDE_SUB_RE.finditer(prose):
        token = tm.group(0)
        inner = token[1:-1]
        start, end = tm.span()
        inner_is_digits = bool(inner) and all("0" <= c <= "9" for c in inner)
        before_is_digit = start > 0 and "0" <= prose[start - 1] <= "9"
        after_is_digit = end < len(prose) and "0" <= prose[end] <= "9"
        # Adjacent ranges such as 10~20~30 can look like ~20~ to the regex;
        # both neighbouring characters being digits marks it as a numeric range.
        if inner_is_digits and before_is_digit and after_is_digit:
            continue
        warns.append((
            "W12_UNSUPPORTED_SUB_SUP",
            f"第 {idx} 行检测到疑似波浪号下标 '{token}'，当前转换器不支持 ~sub~，"
            r"请改写为行内公式（如 $\mathrm{H_2O}$ 或 $k_{-1}$）。",
        ))
    return errs, warns


def check_containers(segs):
    """Rule 6: ::: containers must be balanced and use known kinds."""
    errs = []
    KNOWN = {"add", "imp", "cau", "key", "deriv", "gist", "res", "note"}
    stack = []
    for kind, ln, content in segs:
        if kind != "text":
            continue
        for raw in content.split("\n"):
            s = raw.strip()
            if not s.startswith(":::"):
                continue
            rest = s[3:].strip()
            if rest == "":
                if not stack:
                    errs.append(("E6_CONTAINER", f"line {ln}: stray closing ':::' without opener"))
                else:
                    stack.pop()
            elif rest.startswith(":::"):
                # e.g. "::::" -> nested block opener, ignore
                continue
            else:
                parts = rest.split()
                name = parts[0]
                if name in KNOWN:
                    stack.append((name, ln))
                else:
                    errs.append(("E6_CONTAINER", f"line {ln}: unknown container '::: {name}'"))
    for name, ln in stack:
        errs.append(("E6_CONTAINER", f"line {ln}: container '::: {name}' is never closed"))
    return errs


def check_images(text: str, md_path: Path, figs_dir: Path | None):
    errs = []
    refs = []
    for _alt, image_path, _line in extract_markdown_images(text):
        refs.append(image_path)
    # candidate dirs: explicit figs dir, else md_dir/figs then md_dir/images
    if figs_dir is not None:
        dirs = [figs_dir]
    else:
        cand = []
        for nm in ("figs", "images"):
            d = md_path.parent / nm
            if d.is_dir():
                cand.append(d)
        dirs = cand if cand else [md_path.parent / "figs"]
    base_dirs = [md_path.parent] + dirs
    actual = set()
    for d in dirs:
        if d.is_dir():
            for p in d.rglob("*"):
                if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".svg"}:
                    actual.add(p.name)

    referenced_names = set()
    for r in refs:
        rp = r.strip()
        if re.match(r"^[a-zA-Z]+://", rp) or rp.startswith("data:"):
            continue
        found = None
        for base in base_dirs:
            cand = (base / rp)
            if cand.is_file():
                found = cand
                break
        if found is None:
            errs.append(("E8_IMAGE_MISSING", f"referenced image not found: {rp}"))
            continue
        referenced_names.add(found.name)
    for name in sorted(actual):
        if name not in referenced_names:
            errs.append(("E8_IMAGE_UNREFERENCED", f"image file not referenced in md: {name}"))
    return errs


def check_ordered_list_math(segs):
    """Rule 10: ordered list interrupted by a $$...$$ block -> WARN."""
    warns = []
    last_ol_line = None
    for kind, ln, content in segs:
        if kind == "text":
            for raw in content.split("\n"):
                s = raw.strip()
                if re.match(r"^\d+[.)]\s+", s):
                    last_ol_line = ln
                elif s and not s.startswith((" ", "\t")) and last_ol_line is not None:
                    # non-list, non-indented text ends the list (unless blank)
                    last_ol_line = None
        elif kind == "display":
            if last_ol_line is not None:
                warns.append(("W10_LIST_MATH_BREAK",
                              f"line {ln}: ordered list (started line {last_ol_line}) interrupted by $$...$$; md_to_html.py will convert it to explicit step paragraphs"))
                last_ol_line = None
    return warns


def lint_text(
    text: str,
    md_path: Path,
    figs_dir: Path | None = None,
    *,
    image_check: bool = True,
):
    errs: list[dict] = []
    warns: list[dict] = []
    segs = split_math_and_code(text)

    def add(bucket, rule, msg):
        bucket.append({"rule": rule, "message": msg})

    for kind, ln, content in segs:
        if kind == "code":
            if re.search(r"[\x00-\x08]", content):
                add(errs, "E9_CONTROL_CHAR", "control character in code block")
            continue
        if kind == "display":
            for rule, msg in check_display_math(content):
                add(errs, rule, f"line {ln}: {msg}")
            continue
        # text segment: may be multi-line
        for off, raw in enumerate(content.split("\n")):
            lno = ln + off
            sub = type(segs[0] if segs else ("text", 0, ""))
            e, w = check_text_segment(raw, lno, {})
            for rule, msg in e:
                add(errs, rule, f"line {lno}: {msg}")
            for rule, msg in w:
                if rule == "W12_UNSUPPORTED_SUB_SUP":
                    add(warns, rule, msg)
                else:
                    add(warns, rule, f"line {lno}: {msg}")

    for rule, msg in check_containers(segs):
        add(errs, rule, msg)
    if image_check:
        for rule, msg in check_images(text, md_path, figs_dir):
            add(errs, rule, msg)
    for rule, msg in check_ordered_list_math(segs):
        add(warns, rule, msg)
    return errs, warns


def lint_file(path: Path, figs_dir: Path | None):
    text = path.read_text(encoding="utf-8", errors="replace")
    errs, warns = lint_text(text, path, figs_dir)
    return {"file": str(path), "errors": errs, "warnings": warns}


IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".svg"}


class LintConfigError(ValueError):
    """A caller-actionable configuration error (exit code 2)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def expand_markdown_paths(patterns) -> list[Path]:
    """Expand files, directories and globs into a sorted, de-duplicated list."""
    found: list[Path] = []
    seen: set[str] = set()

    def add(candidate: Path):
        if not candidate.is_file() or candidate.suffix.lower() != ".md":
            return
        absolute = Path(os.path.abspath(str(candidate)))
        key = os.path.normcase(str(absolute))
        if key not in seen:
            seen.add(key)
            found.append(absolute)

    for raw in patterns:
        text = str(raw)
        if os.path.isdir(text):
            matches = sorted(Path(text).rglob("*.md"))
        elif os.path.isfile(text):
            matches = [Path(text)]
        else:
            matches = sorted(Path(x) for x in glob.glob(text, recursive=True))
        for candidate in matches:
            add(candidate)
    return found


def _infer_image_dirs(md_path: Path) -> list[Path]:
    """The existing single-file inference, as a set of candidate fig dirs."""
    candidates = [md_path.parent / name for name in ("figs", "images") if (md_path.parent / name).is_dir()]
    return candidates if candidates else [md_path.parent / "figs"]


def _resolve_global_image_dirs(files: list[Path], figs_dir: Path | None) -> list[Path]:
    if figs_dir is not None:
        return [Path(os.path.abspath(str(figs_dir)))]

    inferred_sets: dict[tuple[str, ...], list[Path]] = {}
    for md_path in files:
        dirs = _infer_image_dirs(md_path)
        key = tuple(os.path.normcase(os.path.abspath(str(d))) for d in dirs)
        inferred_sets.setdefault(key, dirs)
    if len(inferred_sets) > 1:
        raise LintConfigError(
            "E0_AMBIGUOUS_FIGS_DIR",
            "multiple md files resolve to different figs directories; pass --figs-dir explicitly",
        )
    return next(iter(inferred_sets.values()))


def _actual_images(dirs: list[Path]) -> set[str]:
    actual: set[str] = set()
    for directory in dirs:
        if directory.is_dir():
            for path in directory.rglob("*"):
                if path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES:
                    actual.add(path.name)
    return actual


def _scan_images(text: str, md_path: Path, dirs: list[Path], actual: set[str] | None = None):
    """Return (missing entries, referenced basenames, actual basenames)."""
    if actual is None:
        actual = _actual_images(dirs)
    base_dirs = [md_path.parent] + list(dirs)
    missing: list[dict] = []
    referenced_names: set[str] = set()
    for _alt, image_path, line in extract_markdown_images(text):
        ref = image_path.strip()
        if re.match(r"^[a-zA-Z]+://", ref) or ref.startswith("data:"):
            continue
        found = None
        for base in base_dirs:
            candidate = base / ref
            if candidate.is_file():
                found = candidate
                break
        if found is None:
            missing.append({"line": line, "ref": ref})
        else:
            referenced_names.add(found.name)
    return missing, referenced_names, actual


def lint_paths(paths, figs_dir: Path | None = None, scope: str = "full") -> dict:
    """Lint one or more markdown files; rules 1-9 unless single-file scope.

    In full mode E8 is a two-way consistency check over the union of all input
    markdown files and the selected figures directory.  In single scope,
    unreferenced figures become informational entries (``infos``) instead of
    errors.
    """
    if scope not in {"full", "single"}:
        raise ValueError("scope must be 'full' or 'single'")
    files = expand_markdown_paths(paths if isinstance(paths, (list, tuple)) else [paths])
    if not files:
        raise LintConfigError("E0_NO_INPUT_FILES", "no markdown files found")

    dirs = _resolve_global_image_dirs(files, figs_dir)
    actual = _actual_images(dirs)
    reports: list[dict] = []
    all_referenced_names: set[str] = set()

    for md_path in files:
        text = md_path.read_text(encoding="utf-8", errors="replace")
        errs, warns = lint_text(text, md_path, None, image_check=False)
        missing, referenced_names, _ = _scan_images(text, md_path, dirs, actual)
        all_referenced_names.update(referenced_names)
        for item in missing:
            if len(files) == 1:
                message = f"referenced image not found: {item['ref']}"
            else:
                message = (
                    f"[{md_path.name}:{item['line']}] referenced image not found: {item['ref']}"
                )
            errs.append({"rule": "E8_IMAGE_MISSING", "message": message})
        reports.append({"file": str(md_path), "errors": errs, "warnings": warns})

    unreferenced = sorted(actual - all_referenced_names)
    infos: list[dict] = []
    if scope == "single":
        infos = [
            {
                "rule": "I8_IMAGE_UNREFERENCED_SINGLE",
                "message": f"image file not referenced in md: {name}",
            }
            for name in unreferenced
        ]
    elif unreferenced:
        unreferenced_errors = [
            {
                "rule": "E8_IMAGE_UNREFERENCED",
                "message": f"image file not referenced in md: {name}",
            }
            for name in unreferenced
        ]
        if len(reports) == 1:
            # Keep the historical single-file report shape and error location.
            reports[0]["errors"].extend(unreferenced_errors)
        else:
            # Union-level findings do not belong to any one MD file.
            reports.append({"file": str(dirs[0]), "errors": unreferenced_errors, "warnings": []})

    n_err = sum(len(r["errors"]) for r in reports)
    n_warn = sum(len(r["warnings"]) for r in reports)
    return {
        "ok": n_err == 0,
        "files": reports,
        "errors": n_err,
        "warnings": n_warn,
        "scope": scope,
        "infos": infos,
    }


def main(argv=None) -> int:
    # The JSON report is always UTF-8, including on Windows pipes whose
    # legacy locale encoding cannot represent characters such as U+2212.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("path", nargs="+", help="markdown file(s), director(ies), or glob(s)")
    ap.add_argument("--figs-dir", default=None, help="figures directory for rule 8")
    ap.add_argument(
        "--scope",
        choices=["full", "single"],
        default="full",
        help="full: two-way E8; single: only mark referenced images, report unreferenced as infos",
    )
    ap.add_argument("--json", action="store_true", help="(always) print JSON report")
    args = ap.parse_args(argv)
    files = expand_markdown_paths(args.path)
    if not files:
        if len(args.path) == 1 and not any(ch in args.path[0] for ch in "*?["):
            p = Path(args.path[0])
            if not p.exists():
                print(json.dumps({"ok": False, "error": "INPUT_NOT_FOUND", "path": str(p)}, ensure_ascii=False))
                return 2
        print(json.dumps({
            "ok": False,
            "error": "E0_NO_INPUT_FILES",
            "message": "no markdown files found",
        }, ensure_ascii=False))
        return 2
    figs = Path(args.figs_dir) if args.figs_dir else None
    try:
        out = lint_paths(files, figs, scope=args.scope)
    except LintConfigError as error:
        print(json.dumps({
            "ok": False,
            "error": error.code,
            "message": error.message,
        }, ensure_ascii=False))
        return 2
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
