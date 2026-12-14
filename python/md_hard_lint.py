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

CLI (adjudicated by Gemini):
  python md_hard_lint.py <md_or_dir> [--figs-dir DIR] [--json]
Output:
  {"ok": bool, "files": [{"file":..., "errors":[...], "warnings":[...]}],
   "errors": int, "warnings": int}
Exit code: 0 if no ERROR, 1 if any ERROR, 2 if input missing.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# helpers to scan fenced code / inline code so that examples are not linted
# ---------------------------------------------------------------------------

FENCE_RE = re.compile(r"^```(.*)$")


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
    in_fence = False
    fence_lang = ""
    fence_start = 0
    in_display = False
    disp_buf: list[str] = []
    disp_start = 0
    for idx, line in enumerate(lines, start=1):
        s = line.strip()
        if in_fence:
            if s.startswith("```"):
                # closing fence
                segs.append(("code", fence_start, "\n".join(fence_lines)))
                in_fence = False
                fence_lines = []
            else:
                fence_lines.append(line)
            continue
        if not in_fence and s.startswith("```"):
            in_fence = True
            fence_lang = s[3:].strip()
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
    if in_fence:
        segs.append(("code", fence_start, "\n".join(fence_lines)))
    return segs


def strip_inline_code(s: str) -> str:
    return re.sub(r"`[^`]*`", lambda m: " " * len(m.group(0)), s)


def line_of_offset(text: str, off: int) -> int:
    return text.count("\n", 0, off) + 1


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
    for im in re.finditer(r"(?<!\$)\$(?!\$)([^$\n]+?)(?<!\$)\$(?!\$)", stripped):
        inner = im.group(1)
        errs.extend(check_banned_commands(inner))
        if re.search(r"\\(qquad|quad|hspace|tag)\b", inner):
            errs.append(("E1_FORMULA_NUM_SPACING", "forbidden spacing macro in inline math"))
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
    for m in re.finditer(r"!\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)", text):
        refs.append(m.group(1))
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


def lint_text(text: str, md_path: Path, figs_dir: Path | None = None):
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
                add(warns, rule, f"line {lno}: {msg}")

    for rule, msg in check_containers(segs):
        add(errs, rule, msg)
    for rule, msg in check_images(text, md_path, figs_dir):
        add(errs, rule, msg)
    for rule, msg in check_ordered_list_math(segs):
        add(warns, rule, msg)
    return errs, warns


def lint_file(path: Path, figs_dir: Path | None):
    text = path.read_text(encoding="utf-8", errors="replace")
    errs, warns = lint_text(text, path, figs_dir)
    return {"file": str(path), "errors": errs, "warnings": warns}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("path", help="markdown file or directory")
    ap.add_argument("--figs-dir", default=None, help="figures directory for rule 8")
    ap.add_argument("--json", action="store_true", help="(always) print JSON report")
    args = ap.parse_args(argv)
    p = Path(args.path)
    if not p.exists():
        print(json.dumps({"ok": False, "error": "INPUT_NOT_FOUND", "path": str(p)}, ensure_ascii=False))
        return 2
    files = [p] if p.is_file() else sorted([x for x in p.rglob("*.md") if x.is_file()])
    figs = Path(args.figs_dir) if args.figs_dir else None
    reports = [lint_file(f, figs) for f in files]
    n_err = sum(len(r["errors"]) for r in reports)
    n_warn = sum(len(r["warnings"]) for r in reports)
    ok = n_err == 0
    out = {"ok": ok, "files": reports, "errors": n_err, "warnings": n_warn}
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
