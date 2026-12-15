#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Markdown relay -> html2docx-compatible semantic HTML compiler (Task 5).

Frozen html2docx.py is NOT modified; this compiler emits exactly the DOM it
understands (see html2docx SKILL.md).  Output goes to <out_dir>/_build/<name>.html
(or <md_dir>/_build/<name>.html when --out-dir is omitted), UTF-8 + LF.

CLI:
  python md_to_html.py <md_file> [--out-dir DIR]

Frontmatter (pure-Python line parser, no PyYAML dependency):
  ---
  title: ...
  kicker: ...
  subtitle: |
    line 1
    line 2
  is_collection: true
  ---

Markdown subset handled:
  # .. ######      headings
  paragraphs (blank-line separated), **bold** *em* `code` [text](url)
  $...$ inline math, $$...$$ display math (single- or multi-line)
  | a | b |        Markdown tables (no colspan/rowspan)
  - item           unordered lists;  1. item ordered lists
  > quote          blockquote
  ![alt](path)     images (relative src recomputed against the HTML dir).
                   In source Markdown, chemical formulas and sub/superscripts
                   must use inline LaTeX ($...$); Pandoc forms such as H~2~O
                   or k~-1~ are not supported. The linter emits
                   W12_UNSUPPORTED_SUB_SUP as a warning.
  ```rx ... ```    -> <pre class="rx"> (reaction block)
  ```lang ... ```  -> <pre>
  <!-- noindent --> -> following paragraph gets class="noindent"
  ::: add|imp|cau|key  -> <div class="card KIND"><span class="tagl t-KIND">LABEL</span>..</div>
  ::: gist|res|note    -> <div class="box KIND">..</div>
  ::: deriv [标题]      -> <div class="deriv"><div class="title">..</div>..</div>
                          `第N步` -> <span class="no">第N步</span>
                          `[依据] ...` -> <span class="why">...</span> (no "依据：" text)
  :::              closes the open container
Ordered lists interrupted by a $$...$$ block (or not starting at 1) are emitted
as explicit step paragraphs <p><strong>N.</strong> ...</p> so html2docx's
per-<ol> numbering reset cannot renumber them.
"""
from __future__ import annotations

import argparse
import html as htmlmod
import os
import re
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# constants
# ---------------------------------------------------------------------------

KATEX_HEAD = (
    '<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/KaTeX/0.16.9/katex.min.css">'
    '<script defer src="https://cdnjs.cloudflare.com/ajax/libs/KaTeX/0.16.9/katex.min.js"></script>'
    '<script defer src="https://cdnjs.cloudflare.com/ajax/libs/KaTeX/0.16.9/contrib/auto-render.min.js"></script>'
    '<script>document.addEventListener("DOMContentLoaded",function(){'
    'renderMathInElement(document.body,{delimiters:['
    '{left:"$$",right:"$$",display:true},{left:"$",right:"$",display:false}'
    '],throwOnError:false});});</script>'
)

BADGE_LABELS = {
    "add": ("card add", "t-add", "补充"),
    "imp": ("card imp", "t-imp", "背诵句"),
    "cau": ("card cau", "t-cau", "注意"),
    "key": ("card key", "t-key", "要点"),
}
BOX_CLASSES = {"gist": "box gist", "res": "box res", "note": "box note"}

CSS = """
body{margin:0;background:#f2f2f2;color:#222;font-family:"Microsoft YaHei","PingFang SC",sans-serif;}
.wrap{max-width:860px;margin:0 auto;padding:28px 32px;background:#fff;}
header.cover h1{font-size:28px;margin:8px 0;}
.kicker{color:#777;letter-spacing:2px;margin:0;}
.sub{color:#555;margin:4px 0 18px;}
h1,h2,h3,h4{color:#1f3864;}
table{border-collapse:collapse;width:100%;margin:12px 0;}
th,td{border:1px solid #bbb;padding:6px 10px;text-align:left;}
th{background:#e8eef7;}
pre{background:#f4f4f4;padding:10px 12px;border-left:3px solid #9dbfe8;white-space:pre-wrap;}
.card,.box,.deriv{border-radius:6px;padding:10px 14px;margin:12px 0;}
.card{background:#f7f8fa;}
.box.gist{background:#eaf2fc;}
.box.res{background:#e9f6ef;}
.box.note{background:#fdf1e7;}
.deriv{background:#f2f7fd;border-left:4px solid #1d5db8;}
.deriv .title{font-weight:bold;color:#1d5db8;margin-bottom:6px;}
.step{text-indent:0;}
.no{font-weight:bold;color:#1d5db8;}
.why{color:#5a6472;}
.why::before{content:"依据：";font-weight:bold;color:#1d5db8;}
.tagl{display:inline-block;font-weight:bold;font-size:13px;margin-right:6px;padding:1px 4px;border-radius:3px;}
.t-add{color:#1d6fb8;background:#e3f0fb;}
.t-imp{color:#b26a00;background:#fdf0dc;}
.t-cau{color:#b02020;background:#fbe6e6;}
.t-key{color:#1d6fb8;background:#e3f0fb;}
img{max-width:100%;display:block;margin:10px auto;}
figure{margin:10px 0;}
figcaption{color:#666;font-size:13px;text-align:center;}
.toc{background:#f7f8fa;padding:10px 16px;border:1px solid #e0e4ea;margin:12px 0;}
.toc .toc-title{font-weight:bold;margin:0 0 6px;}
.toc div{margin:2px 0;}
.noindent{text-indent:0;}
p{line-height:1.7;text-indent:2em;margin:8px 0;}
"""

# ---------------------------------------------------------------------------
# frontmatter (pure python)
# ---------------------------------------------------------------------------


def parse_frontmatter(text: str):
    """Return (meta: dict, body: str)."""
    if not text.startswith("---"):
        return {}, text
    lines = text.split("\n")
    if lines[0].strip() != "---":
        return {}, text
    meta = {}
    i = 1
    while i < len(lines):
        line = lines[i]
        if line.strip() == "---":
            return meta, "\n".join(lines[i + 1:])
        if not line.strip() or line.lstrip().startswith("#") or ":" not in line:
            i += 1
            continue
        key, val = line.split(":", 1)
        key = key.strip()
        val = val.strip()
        if val in ("|", ">", "|-", ">-"):
            block = []
            i += 1
            while i < len(lines):
                cur = lines[i]
                if cur.startswith((" ", "\t")):
                    block.append(cur.strip())
                    i += 1
                    continue
                break
            meta[key] = "\n".join(block).strip()
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "'\"":
            val = val[1:-1]
        low = val.lower()
        if low == "true":
            val = True
        elif low == "false":
            val = False
        meta[key] = val
        i += 1
    return {}, text


# ---------------------------------------------------------------------------
# inline conversion
# ---------------------------------------------------------------------------

PH_RE = re.compile(r"\x00(\d+)\x00")


def _protect_math(text: str):
    """Replace $...$ / $$...$$ with NUL placeholders; escape raw < > in math."""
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
                inner = text[i + 2:j].replace("<", "&lt;").replace(">", "&gt;")
                out.append(keep("$$" + inner + "$$"))
                i = j + 2
                continue
        elif text[i] == "$":
            j = text.find("$", i + 1)
            if j != -1 and "\n" not in text[i + 1:j]:
                inner = text[i + 1:j].replace("<", "&lt;").replace(">", "&gt;")
                out.append(keep("$" + inner + "$"))
                i = j + 1
                continue
        out.append(text[i])
        i += 1
    return "".join(out), store


def img_src(src: str, html_dir: Path, md_dir: Path) -> str:
    src = src.strip()
    if re.match(r"^[a-zA-Z]+://", src) or src.startswith("data:"):
        return src
    if os.path.isabs(src) or re.match(r"^[a-zA-Z]:[\\/]", src):
        target = Path(src)
    else:
        target = (md_dir / src).resolve()
    try:
        rel = os.path.relpath(target, html_dir)
    except ValueError:
        rel = str(target)
    return rel.replace(os.sep, "/")


def render_inline(text: str, ctx: dict) -> str:
    """Inline markdown → HTML.  ctx: {html_dir, md_dir, deriv(bool)}."""
    text, mstore = _protect_math(text)
    cstore = []

    def keep_code(m):
        cstore.append("<code>%s</code>" % htmlmod.escape(m.group(1), quote=False))
        return "\x01%d\x01" % (len(cstore) - 1)

    text = re.sub(r"`([^`]+)`", keep_code, text)
    esc = htmlmod.escape(text, quote=False)

    # images / links
    def mk_img(m):
        alt, src = m.group(1), img_src(m.group(2), ctx["html_dir"], ctx["md_dir"])
        return '<img src="%s" alt="%s">' % (htmlmod.escape(src, quote=True), htmlmod.escape(alt, quote=True))

    esc = re.sub(r"!\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)", mk_img, esc)
    esc = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", r'<a href="\2">\1</a>', esc)

    # deriv markers (operate per line)
    lines = []
    for ln in esc.split("\n"):
        if ctx.get("deriv"):
            ln = re.sub(r"第\s*(\d+)\s*步", r'<span class="no">第\1步</span>', ln)
            m = re.search(r"\[依据\]\s*(.*)$", ln)
            if m:
                ln = ln[:m.start()] + '<span class="why">' + m.group(1).strip() + "</span>"
        lines.append(ln)
    esc = "\n".join(lines)

    # emphasis
    esc = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", esc)
    esc = re.sub(r"__(.+?)__", r"<strong>\1</strong>", esc)
    esc = re.sub(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", r"<em>\1</em>", esc)

    esc = re.sub(r"\x01(\d+)\x01", lambda m: cstore[int(m.group(1))], esc)
    esc = PH_RE.sub(lambda m: mstore[int(m.group(1))], esc)
    return esc


# ---------------------------------------------------------------------------
# block parser
# ---------------------------------------------------------------------------

HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
LIST_UL_RE = re.compile(r"^(\s*)[-*+]\s+(.*)$")
LIST_OL_RE = re.compile(r"^(\s*)(\d+)[.)]\s+(.*)$")
TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$")
HR_RE = re.compile(r"^\s*([-*_])\s*(\1\s*){2,}$")
IMG_LINE_RE = re.compile(r"^!\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)$")


class Converter:
    def __init__(self, md_path: Path, html_dir: Path, meta: dict):
        self.md_path = md_path
        self.md_dir = md_path.parent
        self.html_dir = html_dir
        self.meta = meta
        self.ctx = {"html_dir": html_dir, "md_dir": self.md_dir, "deriv": False}
        self.toc_entries = []  # (level, raw_md_text) for H2/H3

    def inline(self, s: str, deriv: bool = False) -> str:
        c = dict(self.ctx, deriv=deriv)
        return render_inline(s, c)

    # ---- top-level block loop ----
    def convert(self, body: str) -> str:
        lines = body.split("\n")
        out: list[str] = []
        i = 0
        n = len(lines)
        while i < n:
            line = lines[i]
            s = line.strip()

            # fenced code
            if s.startswith("```"):
                lang = s[3:].strip()
                buf = []
                i += 1
                while i < n and not lines[i].strip().startswith("```"):
                    buf.append(lines[i])
                    i += 1
                i += 1  # closing fence
                raw = htmlmod.escape("\n".join(buf))
                if lang == "rx":
                    out.append('<pre class="rx">%s</pre>' % raw)
                else:
                    out.append("<pre>%s</pre>" % raw)
                continue

            # multi-line display math starting with standalone $$
            if s.startswith("$$") and "$$" not in s[2:]:
                buf = [s[2:]]
                j = i + 1
                while j < n and "$$" not in lines[j]:
                    buf.append(lines[j])
                    j += 1
                if j < n:
                    pre, _post = lines[j].split("$$", 1)
                    buf.append(pre)
                    inner = "\n".join(buf).replace("<", "&lt;").replace(">", "&gt;")
                    out.append('<div class="eq">$$%s$$</div>' % inner)
                    i = j + 1
                    continue
                # unclosed: fall through as text

            i, consumed = self._block(lines, i, out)
            if not consumed:
                i += 1
        return self._wrap(out)

    def _block(self, lines, i, out):
        """Handle one markdown block starting at lines[i]. Returns (new_i, consumed)."""
        n = len(lines)
        line = lines[i]
        s = line.strip()

        if not s:
            return i + 1, True

        if s == "<!-- noindent -->":
            j = i + 1
            while j < n and not lines[j].strip():
                j += 1
            if j < n:
                # the immediately-following paragraph gets class="noindent"
                buf = [lines[j]]
                k = j + 1
                while k < n:
                    ns = lines[k].strip()
                    if not ns or ns.startswith((":::", "#", "```", "$$", "|", ">", "- ", "* ")) \
                            or LIST_OL_RE.match(lines[k]) or HR_RE.match(ns):
                        break
                    buf.append(lines[k])
                    k += 1
                text = "\n".join(buf).strip()
                inner = self.inline(text, deriv=self.ctx.get("deriv", False)).replace("\n", "<br>")
                out.append('<p class="noindent">%s</p>' % inner)
                return k, True
            return j, True

        if s.startswith(":::"):
            rest = s[3:].strip()
            if rest == "":
                self.ctx["deriv"] = False
                out.append("</div>")
                return i + 1, True
            head = rest.split()[0]
            title = rest[len(head):].strip()
            if head in BADGE_LABELS:
                cls, tag, label = BADGE_LABELS[head]
                out.append('<div class="%s"><span class="tagl %s">%s</span>' % (cls, tag, label))
                return i + 1, True
            if head in BOX_CLASSES:
                out.append('<div class="%s">' % BOX_CLASSES[head])
                return i + 1, True
            if head == "deriv":
                self.ctx["deriv"] = True
                frag = '<div class="deriv">'
                if title:
                    frag += '<div class="title">%s</div>' % self.inline(title)
                out.append(frag)
                return i + 1, True
            out.append("<p>%s</p>" % self.inline(s))
            return i + 1, True

        hm = HEADING_RE.match(s)
        if hm:
            lvl = len(hm.group(1))
            txt = hm.group(2)
            if lvl in (2, 3):
                self.toc_entries.append((lvl, txt))
            out.append("<h%d>%s</h%d>" % (lvl, self.inline(txt), lvl))
            return i + 1, True

        if HR_RE.match(s):
            out.append("<hr>")
            return i + 1, True

        if self._is_table_start(lines, i):
            return self._render_table(lines, i, out), True

        # single-line display math
        if s.startswith("$$") and s.endswith("$$") and len(s) >= 4:
            inner = s[2:-2].replace("<", "&lt;").replace(">", "&gt;")
            out.append('<div class="eq">$$%s$$</div>' % inner)
            return i + 1, True

        if s.startswith(">"):
            buf = []
            while i < n and lines[i].strip().startswith(">"):
                buf.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            inner = self.inline("\n".join(buf)).replace("\n", "<br>")
            out.append("<blockquote><p>%s</p></blockquote>" % inner)
            return i, True

        if LIST_OL_RE.match(line):
            return self._render_ordered_list(lines, i, out), True

        if LIST_UL_RE.match(line):
            return self._render_ul_list(lines, i, out), True

        im = IMG_LINE_RE.match(s)
        if im:
            alt, src = im.group(1), img_src(im.group(2), self.html_dir, self.md_dir)
            out.append('<figure><img src="%s" alt="%s"><figcaption>%s</figcaption></figure>' % (
                htmlmod.escape(src, quote=True), htmlmod.escape(alt, quote=True),
                self.inline(alt)))
            return i + 1, True

        return self._block_noindent(lines, i, out)

    def _block_noindent(self, lines, i, out):
        """Paragraph block. Returns (new_i, True)."""
        n = len(lines)
        buf = [lines[i]]
        j = i + 1
        while j < n:
            ns = lines[j].strip()
            if not ns or ns.startswith((":::", "#", "```", "$$", "|", ">", "- ", "* ")) \
                    or LIST_OL_RE.match(lines[j]) or HR_RE.match(ns) or ns == "<!-- noindent -->":
                break
            buf.append(lines[j])
            j += 1
        text = "\n".join(buf).strip()
        inner = self.inline(text, deriv=self.ctx.get("deriv", False)).replace("\n", "<br>")
        out.append("<p>%s</p>" % inner)
        return j, True

    # ---- tables ----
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
        h = ["<table>", "<thead><tr>"]
        h.extend("<th>%s</th>" % self.inline(c) for c in header)
        h.append("</tr></thead><tbody>")
        for r in rows:
            h.append("<tr>")
            h.extend("<td>%s</td>" % self.inline(c) for c in r)
            h.append("</tr>")
        h.append("</tbody></table>")
        out.append("".join(h))
        return i

    # ---- lists ----
    def _render_ordered_list(self, lines, i, out):
        n = len(lines)
        block = []
        j = i
        while j < n:
            m = LIST_OL_RE.match(lines[j])
            if m:
                block.append((int(m.group(2)), m.group(3)))
                j += 1
                continue
            if not lines[j].strip():
                k = j + 1
                while k < n and not lines[k].strip():
                    k += 1
                if k < n and LIST_OL_RE.match(lines[k]):
                    j = k
                    continue
                break
            if LIST_UL_RE.match(lines[j]) or lines[j].strip().startswith(("$$", ":::", "#", "|", "```", ">")):
                break
            if block:
                num, txt = block[-1]
                block[-1] = (num, txt + "\n" + lines[j].strip())
                j += 1
                continue
            break

        # interrupted by a display math block, or numbering does not start at 1
        k = j
        while k < n and not lines[k].strip():
            k += 1
        interrupted = k < n and lines[k].strip().startswith("$$")
        explicit = interrupted or (block and block[0][0] != 1)

        if explicit:
            for num, txt in block:
                inner = self.inline(txt, deriv=self.ctx.get("deriv", False)).replace("\n", "<br>")
                out.append('<p class="block step"><strong>%d.</strong> %s</p>' % (num, inner))
        else:
            items = "".join("<li>%s</li>" % self.inline(t, deriv=self.ctx.get("deriv", False))
                            .replace("\n", "<br>") for _, t in block)
            out.append("<ol>%s</ol>" % items)
        return j

    def _render_ul_list(self, lines, i, out):
        n = len(lines)
        items = []
        j = i
        while j < n:
            m = LIST_UL_RE.match(lines[j])
            if m:
                items.append(m.group(2))
                j += 1
                continue
            if not lines[j].strip():
                k = j + 1
                while k < n and not lines[k].strip():
                    k += 1
                if k < n and LIST_UL_RE.match(lines[k]):
                    j = k
                    continue
                break
            break
        out.append("<ul>%s</ul>" % "".join(
            "<li>%s</li>" % self.inline(t, deriv=self.ctx.get("deriv", False)) for t in items))
        return j

    # ---- cover/toc/wrap ----
    def _wrap(self, body_out: list) -> str:
        meta = self.meta
        title = str(meta.get("title", "")).strip() or self.md_path.stem
        kicker = str(meta.get("kicker", "")).strip()
        subtitle = str(meta.get("subtitle", "")).strip()
        is_collection = meta.get("is_collection", False) is True

        parts = ["<!DOCTYPE html>", '<html lang="zh-CN"><head><meta charset="utf-8">',
                 "<title>%s</title>" % htmlmod.escape(title, quote=False), KATEX_HEAD,
                 "<style>%s</style></head><body>" % CSS, '<div class="wrap">']

        sub_html = "<br>".join(htmlmod.escape(x, quote=False)
                               for x in subtitle.split("\n")) if subtitle else ""

        if is_collection:
            # 合集：保留 <header class="cover">，html2docx 的 _kicker/_subtitle 依赖
            # class 精确成员 'kicker' / 'sub' 才能抽到封面文字，故此处不得改名。
            hdr = ['<header class="cover">']
            if kicker:
                hdr.append('<p class="kicker">%s</p>' % htmlmod.escape(kicker, quote=False))
            hdr.append("<h1>%s</h1>" % htmlmod.escape(title, quote=False))
            if sub_html:
                hdr.append('<p class="sub">%s</p>' % sub_html)
            hdr.append("</header>")
            parts.append("".join(hdr))
        else:
            # 单节：不生成封面。html2docx 在 --no-cover 下仍会走 _render_header()，
            # 并把 class 含 'sub'/'cover-only' 的 <p> 当作封面副标题丢弃（html2docx.py:1237），
            # 因此单节模式必须避开这两个类名，改用 doc-kicker / doc-sub 降级为正文段落，
            # 保证首尾文字零丢失、accept.py 探针缺失为 0（Gemini 裁定 B/1）。
            hdr = []
            if kicker:
                hdr.append('<p class="doc-kicker noindent" style="text-align:center;'
                           'color:#777;font-size:10.5pt;letter-spacing:2px">%s</p>'
                           % htmlmod.escape(kicker, quote=False))
            hdr.append("<h1>%s</h1>" % htmlmod.escape(title, quote=False))
            if sub_html:
                hdr.append('<p class="doc-sub noindent" style="text-align:center;'
                           'color:#555;font-size:12pt">%s</p>' % sub_html)
            parts.append("".join(hdr))

        if is_collection and self.toc_entries:
            t = ['<div class="toc"><p class="toc-title">目录</p>']
            for lvl, txt in self.toc_entries:
                indent = 0 if lvl == 2 else 14
                t.append('<div style="margin-left:%dpx">%s</div>' % (indent, htmlmod.escape(txt, quote=False)))
            t.append("</div>")
            parts.append("".join(t))

        parts.extend(body_out)
        parts.append("</div></body></html>")
        return "\n".join(parts)


def compile_md_to_html(md_path: Path, out_dir: Path | None = None) -> Path:
    """Compile md to <out_dir or md_dir>/_build/<name>.html; returns HTML path."""
    md_path = md_path.resolve()
    base_out = Path(out_dir) if out_dir is not None else md_path.parent
    build_dir = base_out / "_build"
    build_dir.mkdir(parents=True, exist_ok=True)
    html_path = build_dir / (md_path.stem + ".html")
    text = md_path.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\r", "\n")
    meta, body = parse_frontmatter(text)
    conv = Converter(md_path, build_dir, meta)
    html_out = conv.convert(body)
    html_out = html_out.replace("\r\n", "\n").replace("\r", "\n")
    html_path.write_bytes(html_out.encode("utf-8"))
    return html_path


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Markdown -> html2docx semantic HTML compiler")
    ap.add_argument("md", help="input .md file")
    ap.add_argument("--out-dir", default=None,
                    help="output base dir (HTML goes to <out-dir>/_build/<name>.html); default: md's directory")
    args = ap.parse_args(argv)
    md = Path(args.md)
    if not md.is_file():
        print("INPUT_NOT_FOUND: %s" % md, file=sys.stderr)
        return 2
    out = Path(args.out_dir) if args.out_dir else None
    print(str(compile_md_to_html(md, out)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
