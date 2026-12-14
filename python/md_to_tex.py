#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Markdown relay -> XeLaTeX source compiler (Task 5, second path).

Targets exam / formula-heavy documents.  Output goes to
<out_dir>/_build/<name>.tex (or <md_dir>/_build/<name>.tex), UTF-8 + LF.

LaTeX mapping (adjudicated via Gemini, minimal package set so xelatex compiles):
  preamble: \\documentclass[UTF8]{ctexart} + amsmath, amssymb, graphicx, booktabs
  ::: deriv [标题]  -> \\par\\noindent\\textbf{【推导：标题】}
                        `第N步` -> \\textbf{第N步}
                        `[依据] ...` -> \\textit{（依据：...）}
  ::: gist|res|note|add|imp|cau|key -> \\begin{quote}\\textbf{【标签】} ... \\end{quote}
  ```rx            -> \\begin{verbatim} ... \\end{verbatim}
  $$\\ \\ \\ \\ \\ \\ (eq)$$ -> \\tag{eq}
  images           -> \\includegraphics[width=0.85\\linewidth]{<path>}
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from md_to_html import parse_frontmatter, img_src  # noqa: E402

CONTAINER_LABELS = {
    "add": "补充", "imp": "背诵句", "cau": "注意", "key": "要点",
    "gist": "结论概述", "res": "结果说明", "note": "易错提醒",
}
QUOTE_KINDS = set(CONTAINER_LABELS)

HEADING_CMDS = {1: "section*", 2: "subsection*", 3: "subsubsection*", 4: "paragraph*",
                5: "subparagraph*", 6: "subparagraph*"}

LATEX_ESCAPE = {
    "\\": r"\textbackslash{}", "&": r"\&", "%": r"\%", "$": r"\$", "#": r"\#",
    "_": r"\_", "{": r"\{", "}": r"\}", "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}",
}

HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
LIST_UL_RE = re.compile(r"^(\s*)[-*+]\s+(.*)$")
LIST_OL_RE = re.compile(r"^(\s*)(\d+)[.)]\s+(.*)$")
TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$")
HR_RE = re.compile(r"^\s*([-*_])\s*(\1\s*){2,}$")
IMG_LINE_RE = re.compile(r"^!\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)$")


def tex_escape(s: str) -> str:
    return "".join(LATEX_ESCAPE.get(ch, ch) for ch in s)


def protect_math(text: str):
    """Replace $...$ / $$...$$ with placeholders, escaping only text parts later."""
    store = []

    def keep(s):
        store.append(s)
        return "\x00%d\x00" % (len(store) - 1)

    out = []
    i = 0
    n = len(text)
    while i < n:
        if text.startswith("$$", i):
            j = text.find("$$", i + 2)
            if j != -1:
                out.append(keep(text[i:j + 2]))
                i = j + 2
                continue
        elif text[i] == "$":
            j = text.find("$", i + 1)
            if j != -1 and "\n" not in text[i + 1:j]:
                out.append(keep(text[i:j + 1]))
                i = j + 1
                continue
        out.append(text[i])
        i += 1
    return "".join(out), store


def inline_tex(text: str, ctx: dict, deriv: bool = False) -> str:
    """Convert one markdown inline span to LaTeX."""
    text, mstore = protect_math(text)
    cstore = []

    def keep_code(m):
        cstore.append(r"\texttt{%s}" % tex_escape(m.group(1)))
        return "\x01%d\x01" % (len(cstore) - 1)

    text = re.sub(r"`([^`]+)`", keep_code, text)

    # images inside inline text: keep as alt text only (block images handled separately)
    text = re.sub(r"!\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)", lambda m: m.group(1), text)
    text = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", lambda m: m.group(1), text)

    esc = tex_escape(text)

    # deriv markers
    lines = []
    for ln in esc.split("\n"):
        if deriv:
            ln = re.sub(r"第\s*(\d+)\s*步", r"\\textbf{第\1步}", ln)
            m = re.search(r"\[依据\]\s*(.*)$", ln)
            if m:
                ln = ln[:m.start()] + r"\textit{（依据：" + m.group(1).strip() + "）}"
        lines.append(ln)
    esc = "\n".join(lines)

    esc = re.sub(r"\*\*(.+?)\*\*", r"\\textbf{\1}", esc)
    esc = re.sub(r"__(.+?)__", r"\\textbf{\1}", esc)
    esc = re.sub(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", r"\\emph{\1}", esc)

    esc = re.sub(r"\x01(\d+)\x01", lambda m: cstore[int(m.group(1))], esc)
    esc = re.sub(r"\x00(\d+)\x00", lambda m: mstore[int(m.group(1))], esc)
    return esc


def _math_block(inner: str) -> str:
    """Display math inner → LaTeX display block; converts \\ \\ \\ (eq) to \\tag{eq}."""
    inner = inner.strip("\n")
    # remove escaped-space runs right before (label)
    inner = re.sub(r"(?:\\\s+)+\(([^()]+)\)\s*$", r"\\tag{\1}", inner, flags=re.S)
    return "\\[\n%s\n\\]" % inner


class TexConverter:
    def __init__(self, md_path: Path, build_dir: Path, meta: dict):
        self.md_path = md_path
        self.md_dir = md_path.parent
        self.build_dir = build_dir
        self.meta = meta
        self.ctx = {"html_dir": build_dir, "md_dir": self.md_dir}
        self.in_quote = False

    def inline(self, s: str, deriv: bool = False) -> str:
        return inline_tex(s, self.ctx, deriv=deriv)

    # ---- top-level ----
    def convert(self, body: str) -> str:
        lines = body.split("\n")
        out: list[str] = []
        i, n = 0, len(lines)
        while i < n:
            line = lines[i]
            s = line.strip()

            if s.startswith("```"):
                lang = s[3:].strip()
                buf = []
                i += 1
                while i < n and not lines[i].strip().startswith("```"):
                    buf.append(lines[i])
                    i += 1
                i += 1
                raw = "\n".join(buf)
                out.append("\\begin{verbatim}\n%s\n\\end{verbatim}" % raw)
                continue

            # multi-line display $$
            if s.startswith("$$") and "$$" not in s[2:]:
                buf = [s[2:]]
                j = i + 1
                while j < n and "$$" not in lines[j]:
                    buf.append(lines[j])
                    j += 1
                if j < n:
                    pre, _post = lines[j].split("$$", 1)
                    buf.append(pre)
                    out.append(_math_block("\n".join(buf)))
                    i = j + 1
                    continue

            i = self._block(lines, i, out)
        return self._wrap(out)

    def _block(self, lines, i, out):
        n = len(lines)
        line = lines[i]
        s = line.strip()

        if not s:
            return i + 1

        if s == "<!-- noindent -->":
            out.append("\\noindent")
            return i + 1

        if s.startswith(":::"):
            rest = s[3:].strip()
            if rest == "":
                if self.in_quote:
                    out.append("\\end{quote}")
                    self.in_quote = False
                return i + 1
            head = rest.split()[0]
            title = rest[len(head):].strip()
            if head in QUOTE_KINDS:
                out.append("\\begin{quote}\\textbf{【%s】} " % CONTAINER_LABELS[head])
                self.in_quote = True
                return i + 1
            if head == "deriv":
                if title:
                    out.append("\\par\\noindent\\textbf{【推导：%s】}" % self.inline(title))
                else:
                    out.append("\\par\\noindent\\textbf{【推导】}")
                return i + 1
            out.append(self.inline(s))
            return i + 1

        hm = HEADING_RE.match(s)
        if hm:
            lvl = min(6, len(hm.group(1)))
            cmd = HEADING_CMDS[lvl]
            out.append("\\%s{%s}" % (cmd, self.inline(hm.group(2))))
            return i + 1

        if HR_RE.match(s):
            out.append("\\par\\noindent\\rule{\\linewidth}{0.4pt}\\par")
            return i + 1

        if self._is_table_start(lines, i):
            return self._render_table(lines, i, out)

        # single-line display math
        if s.startswith("$$") and s.endswith("$$") and len(s) >= 4:
            out.append(_math_block(s[2:-2]))
            return i + 1

        if s.startswith(">"):
            buf = []
            while i < n and lines[i].strip().startswith(">"):
                buf.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            out.append("\\begin{quote}\n%s\n\\end{quote}" % self.inline("\n".join(buf)))
            return i

        if LIST_OL_RE.match(line):
            return self._render_list(lines, i, out, ordered=True)

        if LIST_UL_RE.match(line):
            return self._render_list(lines, i, out, ordered=False)

        im = IMG_LINE_RE.match(s)
        if im:
            alt, src = im.group(1), img_src(im.group(2), self.build_dir, self.md_dir)
            src_tex = src.replace("\\", "/")
            out.append("\\begin{center}\n\\includegraphics[width=0.85\\linewidth]{%s}\n\n%s\n\\end{center}" % (
                src_tex, self.inline(alt)))
            return i + 1

        # paragraph
        buf = [lines[i]]
        j = i + 1
        while j < n:
            ns = lines[j].strip()
            if not ns or ns.startswith((":::", "#", "```", "$$", "|", ">", "- ", "* ")) \
                    or LIST_OL_RE.match(lines[j]) or HR_RE.match(ns) or ns == "<!-- noindent -->":
                break
            buf.append(lines[j])
            j += 1
        out.append(self.inline("\n".join(buf).strip()) + "\n")
        return j

    @staticmethod
    def _split_row(line: str):
        s = line.strip()
        if s.startswith("|"):
            s = s[1:]
        if s.endswith("|"):
            s = s[:-1]
        return [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", s)]

    def _is_table_start(self, lines, i):
        return (i + 1 < len(lines) and lines[i].strip().startswith("|")
                and bool(TABLE_SEP_RE.match(lines[i + 1])))

    def _render_table(self, lines, i, out):
        header = self._split_row(lines[i])
        i += 2
        rows = []
        while i < len(lines) and lines[i].strip().startswith("|"):
            rows.append(self._split_row(lines[i]))
            i += 1
        ncol = len(header)
        t = ["\\begin{center}", "\\small", "\\begin{tabular}{%s}" % ("l" * ncol), "\\toprule"]
        t.append(" & ".join(self.inline(c) for c in header) + " \\\\")
        t.append("\\midrule")
        for r in rows:
            r = (r + [""] * ncol)[:ncol]
            t.append(" & ".join(self.inline(c) for c in r) + " \\\\")
        t.extend(["\\bottomrule", "\\end{tabular}", "\\end{center}"])
        out.append("\n".join(t))
        return i

    def _render_list(self, lines, i, out, ordered: bool):
        n = len(lines)
        pat = LIST_OL_RE if ordered else LIST_UL_RE
        items = []
        j = i
        while j < n:
            m = pat.match(lines[j])
            if m:
                items.append(m.group(m.lastindex))
                j += 1
                continue
            break
        env = "enumerate" if ordered else "itemize"
        body = "\n".join("\\item %s" % self.inline(t) for t in items)
        out.append("\\begin{%s}\n%s\n\\end{%s}" % (env, body, env))
        return j

    # ---- wrap ----
    def _wrap(self, body_out: list) -> str:
        meta = self.meta
        title = str(meta.get("title", "")).strip() or self.md_path.stem
        kicker = str(meta.get("kicker", "")).strip()
        subtitle = str(meta.get("subtitle", "")).strip()

        p = [
            r"\documentclass[UTF8]{ctexart}",
            r"\usepackage[a4paper,margin=2.5cm]{geometry}",
            r"\usepackage{amsmath,amssymb}",
            r"\usepackage{graphicx}",
            r"\usepackage{booktabs}",
            r"\usepackage{xcolor}",
            r"\setlength{\parindent}{2em}",
            r"\setlength{\parskip}{4pt}",
            r"\begin{document}",
            r"\begin{center}",
        ]
        if kicker:
            p.append(r"{\small\color{gray}%s}\\[4pt]" % tex_escape(kicker))
        p.append(r"{\LARGE\bfseries %s}\\[6pt]" % tex_escape(title))
        if subtitle:
            for ln in subtitle.split("\n"):
                p.append(r"{\normalsize %s}\\[2pt]" % tex_escape(ln))
        p.append(r"\end{center}")
        p.append("")
        p.extend(body_out)
        if self.in_quote:
            p.append("\\end{quote}")
        p.append(r"\end{document}")
        return "\n".join(p) + "\n"


def compile_md_to_tex(md_path: Path, out_dir: Path | None = None) -> Path:
    md_path = md_path.resolve()
    base_out = Path(out_dir) if out_dir is not None else md_path.parent
    build_dir = base_out / "_build"
    build_dir.mkdir(parents=True, exist_ok=True)
    tex_path = build_dir / (md_path.stem + ".tex")
    text = md_path.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\r", "\n")
    meta, body = parse_frontmatter(text)
    conv = TexConverter(md_path, build_dir, meta)
    src = conv.convert(body).replace("\r\n", "\n").replace("\r", "\n")
    tex_path.write_bytes(src.encode("utf-8"))
    return tex_path


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Markdown -> XeLaTeX compiler")
    ap.add_argument("md", help="input .md file")
    ap.add_argument("--out-dir", default=None,
                    help="output base dir (TeX goes to <out-dir>/_build/<name>.tex); default: md's directory")
    args = ap.parse_args(argv)
    md = Path(args.md)
    if not md.is_file():
        print("INPUT_NOT_FOUND: %s" % md, file=sys.stderr)
        return 2
    out = Path(args.out_dir) if args.out_dir else None
    print(str(compile_md_to_tex(md, out)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
