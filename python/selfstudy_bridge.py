#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""dsh-textbook-mineru ↔ dsh-selfstudy 轻量桥接脚本。

模式：
  md2vault  正向入库预处理：把中继 .md 按 H2/H3 切分为知识单元、图片按 SHA-256
            去重、公式编号硬空格转 \\tag{eq}、提取 ::: imp/::: cau 与自测题为 FSRS 卡片，
            输出 slices/、assets/ 与 sync_manifest.json（TS 侧再逐单元 POST /api/import/commit）。
  vault2md  反向导出清洗：把 selfstudy 拉回的旧笔记 .md 做轻量语法清洗后写成标准中继 .md
            （交付给 tb_md_lint → tb_build_deliverable）。

所有进度与最终结果都以 JSONL 输出到 stdout；最终结果是一行 {"ok": true, ...}。
退出码：0 成功；1 失败（stderr/最终 JSON 带 code/message）。
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import io
import json
import re
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent
BOOKS_FILE = PLUGIN_ROOT / "config" / "books.default.json"

ASSET_REF_PREFIX = "../../assets/"
MAX_FRONT_LEN = 18


def emit(obj: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def progress(phase: str, message: str, **extra: Any) -> None:
    rec: Dict[str, Any] = {"event": "progress", "phase": phase, "message": message}
    rec.update(extra)
    emit(rec)


def fail(code: str, message: str, **extra: Any) -> int:
    rec: Dict[str, Any] = {"ok": False, "code": code, "message": message}
    rec.update(extra)
    emit(rec)
    return 1


# ──────────────────────────── 通用工具 ────────────────────────────

def slugify(text: str, fallback: str = "unit") -> str:
    s = re.sub(r"[\\/:*?\"<>|\r\n\t]+", "_", str(text or "")).strip(" ._")
    s = re.sub(r"\s+", "_", s)
    s = s[:60].strip("._")
    return s or fallback


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def chapter_key_of(title: str) -> List[int]:
    """与 dsh-selfstudy lib/md-normalizer.js chapterKeyOf 对齐。"""
    text = str(title or "")
    cn = re.match(r"^第\s*([0-9]+|[一二三四五六七八九十百零]+)\s*章", text)
    if cn:
        raw = cn.group(1)
        if raw.isdigit():
            n = int(raw)
        else:
            n = cn_number(raw)
        return [n, 0, 0]
    dotted = re.match(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?", text)
    if dotted:
        a = int(dotted.group(1))
        b = int(dotted.group(2)) if dotted.group(2) is not None else 0
        c = int(dotted.group(3)) if dotted.group(3) is not None else 0
        return [a, b, c]
    return [9999, 0, 0]


def cn_number(s: str) -> int:
    digits = {"零": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
    if s == "十":
        return 10
    total = 0
    cur = 0
    for ch in s:
        if ch == "百":
            total += (cur or 1) * 100
            cur = 0
        elif ch == "十":
            total += (cur or 1) * 10
            cur = 0
        elif ch in digits:
            cur = digits[ch]
    return total + cur


def read_books() -> Dict[str, Any]:
    if not BOOKS_FILE.exists():
        return {}
    try:
        data = json.loads(BOOKS_FILE.read_text(encoding="utf-8"))
        return data.get("books", data) if isinstance(data, dict) else {}
    except Exception:
        return {}


def strip_frontmatter(text: str) -> Tuple[str, Dict[str, str]]:
    """剥离 YAML frontmatter，返回 (正文, 字段字典)。"""
    meta: Dict[str, str] = {}
    if not text.startswith("---"):
        return text, meta
    lines = text.split("\n")
    if lines[0].strip() != "---":
        return text, meta
    end = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end = i
            break
    if end is None:
        return text, meta
    for raw in lines[1:end]:
        m = re.match(r"^\s*([A-Za-z0-9_]+)\s*:\s*(.*?)\s*$", raw)
        if m:
            meta[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    return "\n".join(lines[end + 1:]), meta


def split_units(body: str, doc_title: str) -> List[Dict[str, Any]]:
    """按 H2/H3 切分单元（代码围栏内不切）。返回 [{title, content, seq}]。"""
    lines = body.split("\n")
    in_fence = False
    units: List[Dict[str, Any]] = []
    current: Dict[str, Any] = {"title": doc_title.strip() or "正文", "lines": [], "has_heading": False}
    fallback_title = doc_title.strip() or "正文"
    unit_counter = 0
    for raw in lines:
        stripped = raw.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            current["lines"].append(raw)
            continue
        if not in_fence:
            # H1 是章标题，作为文档标题上下文；不单独成知识单元
            m1 = re.match(r"^\s*#\s+(.+?)\s*#*\s*$", raw)
            if m1:
                fallback_title = m1.group(1).strip()
                continue
            m = re.match(r"^\s*(#{2,3})\s+(.+?)\s*#*\s*$", raw)
            if m:
                if current["lines"] or current["has_heading"]:
                    unit_counter += 1
                    current["seq"] = unit_counter
                    units.append(current)
                current = {"title": m.group(2).strip(), "lines": [raw], "has_heading": True}
                continue
        current["lines"].append(raw)
    if current["lines"] or current["has_heading"]:
        unit_counter += 1
        current["seq"] = unit_counter
        units.append(current)
    out = []
    for u in units:
        content = "\n".join(u["lines"]).strip("\n")
        if not content.strip():
            continue
        title = u["title"]
        if not u.get("has_heading") and fallback_title:
            title = fallback_title
        out.append({"title": title, "content": content, "seq": len(out) + 1})
    return out


# ──────────────────────────── 正向：md2vault ────────────────────────────

# 行内图片 ![alt](src) / ![alt](<src> "title")
IMG_RE = re.compile(r"(!\[[^\]]*\]\()\s*(<[^>]+>|[^)\s]+)((?:\s+\"[^\"]*\")?\s*\))")


def normalize_vault_math(text: str) -> str:
    """$$ ... \\ \\ \\ \\ \\ \\ (eq)$$ → $$ ... \\tag{eq}$$（供 Web 端 KaTeX）。"""
    def repl(m: re.Match) -> str:
        inner = m.group(1)
        inner2 = re.sub(r"(?:\\[ \t]+)+\(([^()]+)\)\s*$", r" \\tag{\1}", inner, count=1)
        return "$$" + inner2 + "$$"

    # 只处理 $$ 块（非贪婪，允许跨行）
    parts = text.split("$$")
    if len(parts) < 3:
        return text
    out: List[str] = []
    for idx, seg in enumerate(parts):
        if idx % 2 == 1:
            seg2 = re.sub(r"(?:\\[ \t]+)+\(([^()]+)\)\s*$", r" \\tag{\1}", seg, count=1)
            out.append(seg2)
        else:
            out.append(seg)
    return "$$".join(out)


def roundtrip_asset_refs(unit_md: str, md_path: Path, out_dir: Path, assets: Dict[str, Dict[str, Any]],
                         warnings: List[str], dry_run: bool) -> str:
    """把本地图片按 SHA-256 去重复制到 out_dir/assets/，引用改写为 ../../assets/<sha>.<ext>。"""
    def repl(m: re.Match) -> str:
        prefix, raw_src, suffix = m.group(1), m.group(2), m.group(3)
        src = raw_src.strip("<>").strip()
        if re.match(r"^(?:https?:)?//", src) or src.startswith("data:"):
            return m.group(0)
        clean = src.split("#", 1)[0].split("?", 1)[0]
        local = (md_path.parent / clean).resolve()
        if not local.exists() or not local.is_file():
            # 也尝试 md 同目录 figs/ 或 images/
            alt = md_path.parent / "figs" / Path(clean).name
            if alt.exists() and alt.is_file():
                local = alt.resolve()
            else:
                warnings.append(f"图片不存在，保留原引用：{src}")
                return m.group(0)
        data = local.read_bytes()
        digest = sha256_bytes(data)
        ext = local.suffix.lower().lstrip(".") or "png"
        fname = f"{digest}.{ext}"
        if digest not in assets:
            assets[digest] = {"sha256": digest, "ext": ext, "bytes": len(data),
                              "from": str(local), "file": f"assets/{fname}", "copied": True}
            if not dry_run:
                adir = out_dir / "assets"
                adir.mkdir(parents=True, exist_ok=True)
                dest = adir / fname
                if not dest.exists() or dest.stat().st_size != len(data):
                    shutil.copyfile(local, dest)
        return f"{prefix}{ASSET_REF_PREFIX}{fname}{suffix}"

    return IMG_RE.sub(repl, unit_md)


def _first_sentence(text: str) -> str:
    t = text.strip()
    if not t:
        return ""
    m = re.search(r"[。！？!?\n]", t)
    s = t[:m.start()].strip() if m else t
    return s.strip()


def _eye_of(body: str) -> str:
    sent = _first_sentence(body)
    if not sent:
        sent = body.strip()
    # 冒号左侧题眼（冒号须落在首句内且长度合理）
    m = re.match(r"^([^：:]{1,40})[：:]", sent + ("：" if "：" in sent[:1] else ""))
    cm = re.search(r"[：:]", sent)
    if cm and 0 < cm.start() <= 40:
        eye = sent[:cm.start()].strip()
        if eye:
            return eye[:MAX_FRONT_LEN]
    if len(sent) <= MAX_FRONT_LEN:
        return sent
    cut = sent[:MAX_FRONT_LEN]
    # 不切断行内公式：若 18 字落在 $...$ 内部，延伸到闭合 $（保证卡片正面 KaTeX 可渲染）
    dollar_idx = [i for i, ch in enumerate(sent) if ch == "$" and (i == 0 or sent[i - 1] != "\\")]
    inside = len([d for d in dollar_idx if d < MAX_FRONT_LEN]) % 2 == 1
    if inside:
        nxt = next((d for d in dollar_idx if d >= MAX_FRONT_LEN), None)
        if nxt is not None:
            cut = sent[: nxt + 1]
    return cut


def _strip_label(body: str) -> str:
    return re.sub(r"^(?:背诵句|背诵|注意|易错提醒|提示)\s*[:：]\s*", "", body.strip(), count=1).strip()


def extract_container_blocks(lines: List[str]) -> List[Tuple[str, int, str]]:
    """返回 [(kind, start_line_no, body)]，忽略代码围栏内的 ::: 行。"""
    blocks: List[Tuple[str, int, str]] = []
    in_fence = False
    i = 0
    n = len(lines)
    while i < n:
        raw = lines[i]
        s = raw.strip()
        if s.startswith("```") or s.startswith("~~~"):
            in_fence = not in_fence
            i += 1
            continue
        if not in_fence:
            m = re.match(r"^:::\s*(imp|cau)\b.*$", s)
            if m:
                kind = m.group(1)
                start = i
                body_lines: List[str] = []
                i += 1
                while i < n and lines[i].strip() != ":::":
                    body_lines.append(lines[i])
                    i += 1
                blocks.append((kind, start, "\n".join(body_lines).strip("\n")))
                i += 1
                continue
        i += 1
    return blocks


Q_PREFIX_RE = re.compile(r"^\s*(?:Q|q|问|题|题目)\s*[:：]\s*(.*)$")
A_PREFIX_RE = re.compile(r"^\s*(?:A|a|答|答案)\s*[:：]\s*(.*)$")
NUMBERED_RE = re.compile(r"^\s*(?:\d+\s*[.、)）]|[-*])\s+(.+)$")


def parse_selftest_qa(text: str, chap: str, subject_id: str) -> List[Dict[str, Any]]:
    """自测题 Q:/A: 成对解析（也支持编号题 + 紧随的 答:/A: 行）。"""
    cards: List[Dict[str, Any]] = []
    lines = text.split("\n")
    in_fence = False
    q_parts: Optional[List[str]] = None
    a_parts: Optional[List[str]] = None
    # 跳过容器标记行与标题行
    def flush() -> None:
        nonlocal q_parts, a_parts
        if q_parts is not None and a_parts is not None:
            front = " ".join(x.strip() for x in q_parts if x.strip()).strip()
            back = "\n".join(a_parts).strip()
            if front and back:
                cards.append({"front": front, "back": back, "kind": "qa",
                              "subjectId": subject_id, "chap": chap, "src": "selftest"})
        q_parts = None
        a_parts = None

    for idx, raw in enumerate(lines):
        s = raw.strip()
        if s.startswith("```") or s.startswith("~~~"):
            in_fence = not in_fence
            if a_parts is not None:
                a_parts.append(raw)
            continue
        if in_fence:
            if a_parts is not None:
                a_parts.append(raw)
            continue
        if re.match(r"^#{1,4}\s+", s) or s.startswith(":::"):
            flush()
            continue
        mq = Q_PREFIX_RE.match(raw)
        if mq:
            flush()
            q_parts = [mq.group(1)]
            a_parts = None
            continue
        ma = A_PREFIX_RE.match(raw)
        if ma and q_parts is not None and a_parts is None:
            a_parts = [ma.group(1)]
            continue
        if q_parts is None:
            mn = NUMBERED_RE.match(raw)
            if mn:
                # 向后看一行（跳过空行）：若紧随 答:/答案:/A: 则作为自测题
                j = idx + 1
                while j < len(lines) and not lines[j].strip():
                    j += 1
                if j < len(lines) and A_PREFIX_RE.match(lines[j]):
                    q_parts = [mn.group(1)]
                    a_parts = None
                    continue
            continue
        if a_parts is not None:
            # 多行答案直到下一题/下一标题：空行保留，但若空行后是 Q 行会在上面 flush
            a_parts.append(raw)
        else:
            # 答案前缀之前的内容并入题干（多行题干）
            q_parts.append(s)
    flush()
    return cards


def card_from_container(kind: str, body: str, sec_title: str, subject_id: str) -> Optional[Dict[str, Any]]:
    if not body.strip():
        return None
    clean_body = _strip_label(body)
    if not clean_body:
        return None
    eye = _eye_of(clean_body)
    if kind == "imp":
        front = f"[背诵] {sec_title} — {eye}" if sec_title else f"[背诵] — {eye}"
        card_kind = "fact"
        src = "container:imp"
    else:
        front = f"[易错注意] {sec_title} — {eye}" if sec_title else f"[易错注意] — {eye}"
        card_kind = "note"
        src = "container:cau"
    back = clean_body
    return {"front": front, "back": back, "kind": card_kind,
            "subjectId": subject_id, "chap": sec_title or "", "src": src}


def cmd_md2vault(args: argparse.Namespace) -> int:
    md_path = Path(args.md).resolve()
    if not md_path.exists() or not md_path.is_file():
        return fail("INPUT_NOT_FOUND", f"找不到输入 Markdown：{md_path}")
    dry_run = bool(args.dry_run)

    book_id = args.book_id or md_path.stem
    books = read_books()
    subject_id = args.subject_id
    if not subject_id:
        book = books.get(book_id)
        if not isinstance(book, dict):
            return fail("BOOK_NOT_FOUND", f"教材注册表中找不到 book-id={book_id}，且未提供 --subject-id")
        subject_id = str(book.get("subjectId") or "").strip()
    if not subject_id:
        return fail("SUBJECT_ID_MISSING", f"无法确定 subjectId（book-id={book_id}）")

    doc_role = args.doc_role or "notes"
    out_dir = Path(args.out_dir).resolve() if args.out_dir else (md_path.parent / "_selfstudy_sync" / book_id)
    if not dry_run:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "slices").mkdir(parents=True, exist_ok=True)
        (out_dir / "assets").mkdir(parents=True, exist_ok=True)

    progress("start", f"读取 {md_path}")
    raw_text = md_path.read_text(encoding="utf-8")
    raw_text = raw_text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    raw_text = re.sub(r"[\x00-\x08]", "", raw_text)
    body, meta = strip_frontmatter(raw_text)
    doc_title = meta.get("title", "").strip() or md_path.stem

    units = split_units(body, doc_title)
    if not units:
        return fail("EMPTY_MARKDOWN", "中继 Markdown 中没有可切分的正文")

    assets: Dict[str, Dict[str, Any]] = {}
    warnings: List[str] = []
    manifest_units: List[Dict[str, Any]] = []
    cards: List[Dict[str, Any]] = []
    seen_cards: set = set()

    progress("slice", f"按 H2/H3 切分为 {len(units)} 个知识单元")
    for idx, u in enumerate(units):
        title = u["title"].strip() or f"单元{idx + 1}"
        content = u["content"]
        # 1) 图片：SHA-256 去重 + 引用改写
        content = roundtrip_asset_refs(content, md_path, out_dir, assets, warnings, dry_run)
        # 2) 公式编号：$$ \ \ \ \ \ \ (eq)$$ → $$ \tag{eq}$$
        content = normalize_vault_math(content)
        # 3) H2/H3 外若 title 重复，自study 同名会版本递增；保留原标题（chapterKeyOf 依赖编号前缀）
        seq = idx + 1
        fname = f"{seq:04d}_{slugify(title, 'unit')}.md"
        rel_file = f"slices/{fname}"
        slice_path = out_dir / "slices" / fname
        slice_text = content.rstrip() + "\n"
        if not dry_run:
            slice_path.parent.mkdir(parents=True, exist_ok=True)
            slice_path.write_text(slice_text, encoding="utf-8")
        manifest_units.append({
            "seq": seq,
            "title": title,
            "chapterKey": chapter_key_of(title),
            "subjectId": subject_id,
            "docRole": doc_role,
            "file": rel_file,
            "mdPath": str(slice_path),
            "bytes": len(slice_text.encode("utf-8")),
            "sha256": sha256_bytes(slice_text.encode("utf-8")),
        })

        # 4) 卡片提取
        lines = content.split("\n")
        # 4.1 容器 imp/cau
        for kind, ln, cbody in extract_container_blocks(lines):
            if "背诵句：" in cbody and kind == "imp":
                pass
            card = card_from_container(kind, cbody, title, subject_id)
            if card:
                key = (card["subjectId"], card["front"].strip(), card["back"].strip())
                if key not in seen_cards:
                    seen_cards.add(key)
                    cards.append(card)
        # 4.2 自测题（H2/H3 标题含 自测/自测题）
        if "自测" in title:
            # 去掉第一行标题行后解析
            selftest_text = "\n".join(lines[1:]) if lines and lines[0].strip().startswith("#") else "\n".join(lines)
            for card in parse_selftest_qa(selftest_text, title, subject_id):
                key = (card["subjectId"], card["front"].strip(), card["back"].strip())
                if key not in seen_cards:
                    seen_cards.add(key)
                    cards.append(card)

    # 写成 manifest
    manifest: Dict[str, Any] = {
        "ok": True,
        "mode": "md2vault",
        "dryRun": dry_run,
        "bookId": book_id,
        "subjectId": subject_id,
        "docRole": doc_role,
        "docTitle": doc_title,
        "sourceMd": str(md_path),
        "outDir": str(out_dir),
        "assetRefPrefix": ASSET_REF_PREFIX,
        "generatedAt": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "counts": {"units": len(manifest_units), "cards": len(cards), "assets": len(assets)},
        "units": manifest_units,
        "cards": cards,
        "assets": list(assets.values()),
        "warnings": warnings,
    }

    if not dry_run:
        (out_dir / "sync_manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    # 非 dry-run 且指定 vault-dir：按 SHA-256 去重把图片搬入 vault/<subject>/assets/
    vault_assets: List[str] = []
    if not dry_run and args.vault_dir:
        vdir = Path(args.vault_dir).resolve() / subject_id / "assets"
        vdir.mkdir(parents=True, exist_ok=True)
        for a in assets.values():
            dest = vdir / Path(a["file"]).name
            src = out_dir / a["file"]
            if not dest.exists() or dest.stat().st_size != src.stat().st_size:
                shutil.copyfile(src, dest)
            vault_assets.append(str(dest))
        manifest["vaultDir"] = str(Path(args.vault_dir).resolve())
        manifest["vaultAssets"] = vault_assets

    progress("done", f"切片 {len(manifest_units)} 个，卡片 {len(cards)} 张，图片 {len(assets)} 张")
    emit(manifest)
    return 0


# ──────────────────────────── 反向：vault2md 清洗 ────────────────────────────

SUB = str.maketrans("0123456789+-", "₀₁₂₃₄₅₆₇₈₉₊₋")
SUP = str.maketrans("0123456789+-", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻")


def chem_to_unicode(inner: str) -> str:
    """\\ce{} 内容 → 线性 Unicode 文本（基础箭头/下标/电荷转换）。"""
    s = inner.strip()
    s = re.sub(r"\\rightarrow|\\longrightarrow|-->|->", " → ", s)
    s = re.sub(r"\\rightleftharpoons|<=>|<->", " ⇌ ", s)
    s = re.sub(r"\\leftarrow|<--|<-", " ← ", s)
    s = re.sub(r"\\(?:mathrm|text|ce)\{([^{}]*)\}", r"\1", s)
    # 上标电荷：^2+ / ^{2+} / ^{2-}
    def sup_repl(m: re.Match) -> str:
        body = m.group(1)
        return body.translate(SUP)
    s = re.sub(r"\^\s*\{?\s*(\d*[+-])\s*\}?", lambda m: m.group(1).translate(SUP), s)
    # 下标 _2 / _{2}
    s = re.sub(r"_\s*\{?\s*(\d+)\s*\}?", lambda m: m.group(1).translate(SUB), s)
    # 化学式内数字下标：元素/右括号/右方括号后的数字
    s = re.sub(r"([A-Za-z\)\]])(\d+)", lambda m: m.group(1) + m.group(2).translate(SUB), s)
    s = s.replace("^", "").replace("_", "")
    s = re.sub(r"\s{2,}", " ", s)
    return s.strip()


def clean_vault_md(text: str) -> Tuple[str, Dict[str, int]]:
    stats = {"ceRxBlocks": 0, "ceInline": 0, "dot": 0, "aligned": 0,
             "delims": 0, "tagToSpacing": 0, "spacing": 0, "headingDollar": 0, "control": 0}
    text = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    cleaned, n_ctrl = re.subn(r"[\x00-\x08]", "", text)
    stats["control"] = n_ctrl
    text = cleaned

    # 1) 行级清洗（\ce 独立行→rx 块；标题行剥 $；跳过围栏内）
    lines = text.split("\n")
    out_lines: List[str] = []
    in_fence = False
    for raw in lines:
        s = raw.strip()
        if s.startswith("```") or s.startswith("~~~"):
            in_fence = not in_fence
            out_lines.append(raw)
            continue
        if in_fence:
            out_lines.append(raw)
            continue
        m_ce = re.match(r"^\\ce\{(.+)\}$", s)
        if m_ce and m_ce.group(1).count("{") == m_ce.group(1).count("}"):
            out_lines.append("```rx")
            out_lines.append(chem_to_unicode(m_ce.group(1)))
            out_lines.append("```")
            stats["ceRxBlocks"] += 1
            continue
        m_h = re.match(r"^(#{1,4}\s+)(.*)$", raw)
        if m_h and "$" in m_h.group(2):
            new_title = m_h.group(2).replace("$", "")
            out_lines.append(m_h.group(1) + new_title)
            stats["headingDollar"] += 1
            continue
        out_lines.append(raw)
    text = "\n".join(out_lines)

    # 2) 行内 \ce{...} → $\mathrm{...}$
    def ce_inline(m: re.Match) -> str:
        inner = m.group(1)
        inner2 = re.sub(r"\\rightarrow|\\longrightarrow|-->|->", r"\\rightarrow ", inner)
        inner2 = re.sub(r"\\rightleftharpoons|<=>", r"\\rightleftharpoons ", inner2)
        inner2 = inner2.strip()
        stats["ceInline"] += 1
        return r"$\mathrm{" + inner2 + "}$"
    text = re.sub(r"\\ce\{([^{}]*)\}", ce_inline, text)

    # 3) \dot{x}/\ddot{x} → x'/x''
    def dot2(m: re.Match) -> str:
        stats["dot"] += 1
        return m.group(1) + "''"
    def dot1(m: re.Match) -> str:
        stats["dot"] += 1
        return m.group(1) + "'"
    text = re.sub(r"\\ddot\{([^{}]+)\}", dot2, text)
    text = re.sub(r"\\dot\{([^{}]+)\}", dot1, text)

    # 4) aligned → array{rl}
    n_al = len(re.findall(r"\\begin\{aligned\}", text))
    text = text.replace(r"\begin{aligned}", r"\begin{array}{rl}").replace(r"\end{aligned}", r"\end{array}")
    stats["aligned"] = n_al
    # \begin{align} 同样处理
    text = text.replace(r"\begin{align}", r"\begin{array}{rl}").replace(r"\end{align}", r"\end{array}")

    # 5) \(...\) → $...$，\[...\] → $$...$$
    n1 = len(re.findall(r"\\\((.*?)\\\)", text, flags=re.S))
    text = re.sub(r"\\\((.*?)\\\)", lambda m: "$" + m.group(1) + "$", text, flags=re.S)
    n2 = len(re.findall(r"\\\[(.*?)\\\]", text, flags=re.S))
    text = re.sub(r"\\\[(.*?)\\\]", lambda m: "$$" + m.group(1) + "$$", text, flags=re.S)
    stats["delims"] = n1 + n2

    # 6) $$ 块内：\tag{eq} → \ \ \ \ \ \ (eq)；\qquad/\quad/\hspace → 转义空格
    def clean_display(inner: str) -> str:
        def tag_repl(m: re.Match) -> str:
            stats["tagToSpacing"] += 1
            return r"\ \ \ \ \ \ (" + m.group(1) + ")"
        inner2 = re.sub(r"\\tag\*?\{([^{}]+)\}", tag_repl, inner)
        n_q = len(re.findall(r"\\qquad\b", inner2))
        inner2 = re.sub(r"\\qquad\b", r"\\ \\ \\ \\ ", inner2)
        n_q2 = len(re.findall(r"\\quad\b", inner2))
        inner2 = re.sub(r"\\quad\b", r"\\ \\ ", inner2)
        n_h = len(re.findall(r"\\hspace\*?\{[^{}]*\}", inner2))
        inner2 = re.sub(r"\\hspace\*?\{[^{}]*\}", r"\\ ", inner2)
        stats["spacing"] += n_q + n_q2 + n_h
        return inner2
    parts = text.split("$$")
    if len(parts) >= 3:
        for i in range(1, len(parts), 2):
            parts[i] = clean_display(parts[i])
        text = "$$".join(parts)

    # 7) 统一 LF、末尾换行
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if not text.endswith("\n"):
        text += "\n"
    return text, stats


def cmd_vault2md(args: argparse.Namespace) -> int:
    src = Path(args.md or args.input or "").resolve()
    if not args.md and not args.input:
        return fail("INVALID_ARGS", "vault2md 需要 --md（或 --in）指定原始 .md 路径")
    if not src.exists() or not src.is_file():
        return fail("INPUT_NOT_FOUND", f"找不到输入 Markdown：{src}")
    out_path = Path(args.out).resolve() if args.out else src.with_name(src.stem + ".cleaned.md")
    dry_run = bool(args.dry_run)
    raw = src.read_text(encoding="utf-8")
    cleaned, stats = clean_vault_md(raw)
    if not dry_run:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(cleaned, encoding="utf-8")
    emit({
        "ok": True, "mode": "vault2md", "dryRun": dry_run,
        "in": str(src), "out": str(out_path),
        "bytes": len(cleaned.encode("utf-8")), "stats": stats,
    })
    return 0


# ──────────────────────────── CLI ────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="dsh-textbook-mineru ↔ dsh-selfstudy 桥接")
    ap.add_argument("--mode", required=True, choices=["md2vault", "vault2md"])
    ap.add_argument("--md", help="输入 Markdown 路径")
    ap.add_argument("--in", dest="input", help="vault2md 输入路径别名")
    ap.add_argument("--out", help="vault2md 输出路径")
    ap.add_argument("--out-dir", dest="out_dir", help="md2vault 输出目录（slices/assets/manifest）")
    ap.add_argument("--book-id", dest="book_id", help="教材 id（config/books.default.json）")
    ap.add_argument("--subject-id", dest="subject_id", help="覆盖 subjectId")
    ap.add_argument("--doc-role", dest="doc_role", default="notes", help="docRole（默认 notes）")
    ap.add_argument("--vault-dir", dest="vault_dir", help="selfstudy vault 根目录（非 dry-run 时搬图）")
    ap.add_argument("--dry-run", action="store_true", help="不写 vault/不写输出文件（仍输出 JSON 摘要）")
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    try:
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", line_buffering=True)
    except Exception:
        pass
    args = build_parser().parse_args(argv)
    try:
        if args.mode == "md2vault":
            if not args.md:
                return fail("INVALID_ARGS", "md2vault 需要 --md")
            return cmd_md2vault(args)
        return cmd_vault2md(args)
    except Exception as exc:  # noqa: BLE001
        return fail("BRIDGE_EXCEPTION", f"{type(exc).__name__}: {exc}")


if __name__ == "__main__":
    raise SystemExit(main())
