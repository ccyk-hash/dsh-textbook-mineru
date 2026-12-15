#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""deliverable_pipeline.py —— 串联 MD→HTML→DOCX/PDF 与 MD→XeLaTeX→PDF 双路径交付（Task 6）。

冻结的 html2docx.py 不被修改；本脚本只做参数矩阵封装、后处理串联与验收。

CLI:
  python deliverable_pipeline.py <md_file> [--out-dir DIR]
        [--target docx|pdf-from-docx|pdf-xelatex|all]
        [--skip-com] [--is-collection|--no-collection]
        [--img-max-width N] [--config cfg.json] [--json report.json]

路径约定:
  * _build/ 内保留确定性编译产物 <name>.html / <name>.tex（keepBuildHtml）
  * 正式产物仅 <name>.docx / <name>.pdf 落在 --out-dir

退出码: 0 全通过；1 有 ERROR 项；2 输入/配置错误。
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from textbook_mineru import HARD_OMML_KEYS, audit_docx_with_legacy

DEFAULT_CONFIG = {
    "pythonExe": sys.executable,
    "html2docxScript": r"C:\Users\pgc\.workbuddy\skills\html2docx\scripts\html2docx.py",
    "toolsDir": r"D:\workbuddy\sutdy\tools",
    "xelatexExe": "xelatex",
    "keepBuildHtml": True,
    "buildHtmlDir": "_build",
    "imgMaxWidth": None,
}

# ----------------------------------------------------------------- 基础工具
def log(msg):
    print(msg, flush=True)


def warn(msg):
    print("WARN  " + msg, flush=True)


def err(msg):
    print("ERROR " + msg, flush=True)


def run(cmd, cwd=None, timeout=900, env=None):
    """跑子进程，返回 (rc, stdout+stderr 文本)。"""
    e = os.environ.copy()
    e["PYTHONIOENCODING"] = "utf-8"
    if env:
        e.update(env)
    try:
        p = subprocess.run([str(c) for c in cmd], cwd=str(cwd) if cwd else None,
                           capture_output=True, timeout=timeout, env=e)
    except FileNotFoundError:
        return 127, "COMMAND_NOT_FOUND: %s" % cmd[0]
    except subprocess.TimeoutExpired:
        return 124, "TIMEOUT: %s" % " ".join(str(c) for c in cmd)
    out = (p.stdout or b"") + (p.stderr or b"")
    return p.returncode, out.decode("utf-8", "replace")


def load_config(path):
    cfg = dict(DEFAULT_CONFIG)
    cand = []
    if path:
        cand.append(Path(path))
    cand.append(ROOT / "config" / "pipeline.local.json")
    for c in cand:
        if c.is_file():
            try:
                cfg.update(json.loads(c.read_text(encoding="utf-8")))
                log("配置: %s" % c)
                break
            except Exception as e:
                warn("配置读取失败 %s：%s" % (c, e))
    return cfg


def count_headings(html_text):
    return len(re.findall(r"<h[1-4][\s>]", html_text, re.I))


def parse_html2docx_log(text):
    """从 html2docx 输出里取 标题/表格/列表/图片/公式/告警 与 成功失败数。"""
    st = {"headings": None, "tables": None, "lists": None, "images": None,
          "math_omml": None, "math_unicode": None, "math_raw": None,
          "warn": None, "ok": None, "failed": None}
    m = re.search(r"公式\(原生 (\d+) / 文本 (\d+) / 源码 (\d+)\) · 告警 (\d+)", text)
    if m:
        st["math_omml"] = int(m.group(1))
        st["math_unicode"] = int(m.group(2))
        st["math_raw"] = int(m.group(3))
        st["warn"] = int(m.group(4))
    m = re.search(r"累计：标题 (\d+) · 段落 (\d+) · 表格 (\d+) · 列表 (\d+) · 图片 (\d+)", text)
    if m:
        st["headings"] = int(m.group(1))
        st["tables"] = int(m.group(3))
        st["lists"] = int(m.group(4))
        st["images"] = int(m.group(5))
    m = re.search(r"汇总：成功 (\d+) / 跳过 (\d+) / 失败 (\d+)", text)
    if m:
        st["ok"] = int(m.group(1))
        st["failed"] = int(m.group(3))
    return st


# ----------------------------------------------------------------- DOCX 后处理
def keep_with_next(docx_path):
    """表头行与图/表题段落 keep_with_next=True，消灭页末孤表头。"""
    from docx import Document
    doc = Document(str(docx_path))
    n = 0
    for table in doc.tables:
        if not table.rows:
            continue
        for cell in table.rows[0].cells:
            for p in cell.paragraphs:
                p.paragraph_format.keep_with_next = True
                n += 1
    # 图题/表题：以 图/表 + 编号 开头的短段落
    pat = re.compile(r"^\s*(图|表)\s*[0-9一二三四五六七八九十]+")
    for p in doc.paragraphs:
        t = (p.text or "").strip()
        if t and len(t) <= 60 and pat.match(t):
            p.paragraph_format.keep_with_next = True
            n += 1
    doc.save(str(docx_path))
    return n


def run_tool(cfg, name, args, timeout=300):
    script = Path(cfg["toolsDir"]) / name
    if not script.is_file():
        warn("缺少工具 %s，跳过" % script)
        return None
    rc, out = run([cfg["pythonExe"], str(script)] + [str(a) for a in args], timeout=timeout)
    if rc != 0:
        warn("%s 退出码 %s：%s" % (name, rc, out.strip().splitlines()[-1:] or ""))
    return rc


# ----------------------------------------------------------------- 验收
def omml_audit(docx_path):
    """共享审计入口：旧兼容字段 + 空基座/缺字/波浪线残留新字段。"""
    return audit_docx_with_legacy(docx_path)


_LEGACY_HARD_KEYS = ("rad_bad_e", "ssup_bad_e", "ssub_bad_e", "diaeresis", "dotabove", "ctrl")
_AUDIT_ROW_LABELS = {
    "sSup_empty_base": "m:sSup 空 m:e",
    "sSub_empty_base": "m:sSub 空 m:e",
    "sSubSup_empty_base": "m:sSubSup 空 m:e",
    "missing_glyph_box": "缺字占位符（□/U+FFFD）",
    "literal_tilde_sub": "w:t 字面量 ~下标~ 残留",
}


def merge_audit_into_accept(acc, jpath, audit):
    """把新审计字段并入外部 accept.py 的 JSON，保留其旧字段并同步 fail。"""
    if not isinstance(acc, dict):
        return acc
    omml = acc.get("omml")
    if not isinstance(omml, dict):
        omml = {}
        acc["omml"] = omml
    for key in HARD_OMML_KEYS:
        omml[key] = audit[key]
    omml["samples"] = list(audit.get("samples", []))

    measured = acc.get("measured")
    if isinstance(measured, dict):
        for key in HARD_OMML_KEYS:
            measured[key] = audit[key]

    rows = acc.get("rows")
    if not isinstance(rows, list):
        rows = []
        acc["rows"] = rows
    old_fail = acc.get("fail", 0)
    if not isinstance(old_fail, int) or isinstance(old_fail, bool):
        old_fail = 0
    new_fail = 0
    for key in HARD_OMML_KEYS:
        got = int(audit[key])
        passed = got == 0
        rows.append(["⑦DOCX审计", _AUDIT_ROW_LABELS[key], got, 0, passed])
        if not passed:
            new_fail += 1
    acc["fail"] = old_fail + new_fail

    if jpath is not None:
        p = Path(jpath)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(acc, ensure_ascii=False, indent=2), encoding="utf-8")
    return acc


def pdf_overflow(pdf_path, limit_pt=60.0):
    """pymupdf 扫描超宽块（右侧越过 page_width-60pt）。"""
    try:
        import fitz
    except ImportError:
        return None
    hits = []
    doc = fitz.open(str(pdf_path))
    for pno in range(len(doc)):
        page = doc[pno]
        right = page.rect.width - limit_pt
        for b in page.get_text("blocks"):
            x0, y0, x1, y1 = b[:4]
            if x1 > right:
                hits.append({"page": pno + 1, "x1": round(x1, 1),
                             "limit": round(right, 1),
                             "text": (b[4] or "").strip()[:40]})
    doc.close()
    return hits


def accept_check(cfg, html_path, docx_path, out_dir, skip_com=True):
    script = Path(cfg["toolsDir"]) / "accept.py"
    if not script.is_file():
        warn("缺少 accept.py，跳过六连验收")
        return None
    skip = "com,sdk" if skip_com else "sdk"
    jpath = Path(out_dir) / "_build" / (Path(docx_path).stem + ".accept.json")
    rc, out = run([cfg["pythonExe"], str(script), str(html_path), str(docx_path),
                   "--skip", skip, "--json", str(jpath)], timeout=900)
    data = None
    if jpath.is_file():
        try:
            data = json.loads(jpath.read_text(encoding="utf-8"))
        except Exception as e:
            warn("accept.json 解析失败：%s" % e)
    if data is None:
        warn("accept 未产出 JSON（rc=%s）：%s" % (rc, out.strip()[-300:]))
    return data


# ----------------------------------------------------------------- COM
def com_update(cfg, docx_path, pdf_out=None, timeout=30):
    ps = ROOT / "scripts" / "word_com_update.ps1"
    if not ps.is_file():
        return {"ok": False, "code": "COM_SCRIPT_MISSING", "pdf": ""}
    cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
           "-File", str(ps), "-Docx", str(docx_path), "-TimeoutSec", str(timeout)]
    if pdf_out:
        cmd += ["-PdfOut", str(pdf_out)]
    rc, out = run(cmd, timeout=timeout * 4)
    line = ""
    for ln in out.splitlines():
        ln = ln.strip()
        if ln.startswith("{"):
            line = ln
    if not line:
        return {"ok": False, "code": "COM_ERROR", "pdf": "",
                "detail": out.strip()[-300:]}
    try:
        return json.loads(line)
    except Exception:
        return {"ok": False, "code": "COM_ERROR", "pdf": "", "detail": line[:300]}


# ----------------------------------------------------------------- 主流程
def build_docx(cfg, md, out_dir, is_collection, img_max_width, skip_com):
    rep = {"target": "docx", "steps": [], "errors": [], "warnings": []}

    # Step 5 (前置): MD -> 语义 HTML
    sys.path.insert(0, str(HERE))
    from md_to_html import compile_md_to_html          # noqa: E402
    html_path = compile_md_to_html(md, out_dir)
    html_text = Path(html_path).read_text(encoding="utf-8")
    h_count = count_headings(html_text)
    rep["html"] = str(html_path)
    rep["steps"].append("md_to_html → %s（h1-h4=%d）" % (html_path.name, h_count))
    log("① MD→HTML: %s（h1-h4 %d）" % (html_path, h_count))

    # Step 6.1 html2docx
    docx_path = Path(out_dir) / (md.stem + ".docx")
    cmd = [cfg["pythonExe"], cfg["html2docxScript"], str(html_path),
           "-o", str(out_dir), "--images", "embed", "--css", "minimal",
           "--on-conflict", "overwrite"]
    if img_max_width:
        cmd += ["--img-max-width", str(img_max_width)]
    if not is_collection:
        cmd += ["--no-cover", "--no-toc"]
    rc, out = run(cmd, timeout=1800)
    st = parse_html2docx_log(out)
    rep["html2docx"] = st
    rep["docx"] = str(docx_path)
    if rc != 0 or not docx_path.is_file():
        rep["errors"].append("html2docx 失败（rc=%s）：%s" % (rc, out.strip()[-400:]))
        return rep
    log("② DOCX: %s（标题 %s / 公式 原生%s 文本%s 源码%s / 告警 %s）"
        % (docx_path.name, st["headings"], st["math_omml"], st["math_unicode"],
           st["math_raw"], st["warn"]))
    if st["math_unicode"] not in (None, 0):
        rep["errors"].append("公式降级为文本 %d 处（要求 0）" % st["math_unicode"])
    if st["math_raw"] not in (None, 0):
        rep["errors"].append("公式降级为源码 %d 处（要求 0）" % st["math_raw"])
    if st["warn"] not in (None, 0):
        rep["warnings"].append("html2docx 告警 %d 条" % st["warn"])
    if st["headings"] is not None and st["headings"] != h_count:
        rep["errors"].append("标题数守恒失败：日志 %d ≠ HTML %d" % (st["headings"], h_count))
    rep["steps"].append("html2docx（标题守恒 %s==%d）" % (st["headings"], h_count))

    # Step 6.2 表格/表头/列表
    run_tool(cfg, "cantsplit.py", [docx_path])
    try:
        n = keep_with_next(docx_path)
        rep["steps"].append("keep_with_next ×%d" % n)
    except Exception as e:
        rep["errors"].append("keep_with_next 失败：%s" % e)
    run_tool(cfg, "fix_listnum.py", [docx_path, docx_path, "480"])
    rep["steps"].append("cantsplit + keep_with_next + fix_listnum")

    # Step 6.3 合集目录与分页（依赖 COM）
    if is_collection:
        if skip_com:
            rep["warnings"].append("合集模式在 --skip-com 下跳过 fix_toc/COM/drop_toc_entry/fix_break")
        else:
            run_tool(cfg, "fix_toc.py", [docx_path, "1-3"])
            c = com_update(cfg, docx_path)
            rep["com"] = c
            if not c.get("ok"):
                rep["warnings"].append("COM 更新域失败：%s" % c.get("code"))
            run_tool(cfg, "drop_toc_entry.py", [docx_path])
            run_tool(cfg, "fix_break.py", [docx_path])
            rep["steps"].append("合集：fix_toc → COM → drop_toc_entry → fix_break")

    return rep


def make_pdf_from_docx(cfg, rep, docx_path, out_dir, skip_com):
    pdf_path = Path(out_dir) / (Path(docx_path).stem + ".pdf")
    rep["pdf"] = str(pdf_path)
    if not skip_com:
        c = com_update(cfg, docx_path, pdf_path)
        rep["com"] = c
        if c.get("ok") and c.get("pdf"):
            log("③ PDF(COM): %s" % c["pdf"])
            rep["steps"].append("word_com_update.ps1 → PDF")
            return True
        rep["warnings"].append("COM 导 PDF 未成功：%s" % c.get("code"))
    # 降级：LibreOffice
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        rep["pdfStatus"] = "skipped"
        rep["warnings"].append("未找到 LibreOffice，PDF 导出跳过（pdfStatus=skipped）")
        log("③ PDF: skipped（无 LibreOffice / COM 不可用）")
        return False
    profile = Path(out_dir) / "_build" / "lo_profile"
    profile.mkdir(parents=True, exist_ok=True)
    cmd = [soffice, "--headless", "--norestore",
           "-env:UserInstallation=file:///" + str(profile).replace("\\", "/"),
           "--convert-to", "pdf", "--outdir", str(out_dir), str(docx_path)]
    rc, out = run(cmd, timeout=600)
    if pdf_path.is_file():
        rep["pdfStatus"] = "ok"
        rep["steps"].append("libreoffice → PDF")
        log("③ PDF(libreoffice): %s" % pdf_path)
        return True
    rep["pdfStatus"] = "failed"
    rep["warnings"].append("LibreOffice 导 PDF 失败：%s" % out.strip()[-200:])
    return False


def build_xelatex(cfg, md, out_dir):
    rep = {"target": "pdf-xelatex", "steps": [], "errors": [], "warnings": []}
    sys.path.insert(0, str(HERE))
    from md_to_tex import compile_md_to_tex           # noqa: E402
    tex_path = compile_md_to_tex(md, out_dir)
    rep["tex"] = str(tex_path)
    log("① MD→TeX: %s" % tex_path)

    xelatex = cfg.get("xelatexExe") or "xelatex"
    if shutil.which(xelatex) is None and not Path(xelatex).is_file():
        rep["errors"].append("xelatex 不可用：%s" % xelatex)
        return rep
    logs = []
    for i in range(2):                     # 两遍确定交叉引用
        rc, out = run([xelatex, "-interaction=nonstopmode", "-halt-on-error",
                       tex_path.name], cwd=tex_path.parent, timeout=600)
        logs.append(out)
        if rc != 0:
            rep["errors"].append("xelatex 第 %d 遍失败（rc=%s）" % (i + 1, rc))
            tail = [ln for ln in out.splitlines() if ln.startswith("!")][:3]
            rep["errors"].extend(tail)
            return rep
    pdf_built = tex_path.with_suffix(".pdf")
    pdf_out = Path(out_dir) / (md.stem + ".pdf")
    if not pdf_built.is_file():
        rep["errors"].append("未生成 PDF：%s" % pdf_built)
        return rep
    shutil.copy2(pdf_built, pdf_out)
    rep["pdf"] = str(pdf_out)
    rep["steps"].append("xelatex ×2 → PDF")

    allog = "\n".join(logs)
    miss = re.findall(r"! LaTeX Error: File `([^']+)' not found", allog)
    if miss:
        rep["errors"].append("缺图/缺文件：%s" % ", ".join(sorted(set(miss))[:5]))
    undef = re.findall(r"LaTeX Warning: Reference `([^']+)' on page", allog)
    if undef:
        rep["warnings"].append("未定义引用：%s" % ", ".join(sorted(set(undef))[:5]))
    if re.search(r"Overfull \\hbox \((\d+\.\d+)pt", allog):
        pts = max(float(x) for x in re.findall(r"Overfull \\hbox \((\d+\.\d+)pt", allog))
        if pts > 30:
            rep["warnings"].append("Overfull hbox 最大 %.1fpt" % pts)
    log("② PDF(XeLaTeX): %s" % pdf_out)
    return rep


def main(argv=None):
    ap = argparse.ArgumentParser(description="双路径交付管线（DOCX / PDF）")
    ap.add_argument("md")
    ap.add_argument("--out-dir", default=None)
    ap.add_argument("--target", default="docx",
                    choices=["docx", "pdf-from-docx", "pdf-xelatex", "all"])
    ap.add_argument("--skip-com", action="store_true")
    ap.add_argument("--is-collection", dest="is_collection", action="store_true", default=None)
    ap.add_argument("--no-collection", dest="is_collection", action="store_false")
    ap.add_argument("--img-max-width", type=float, default=None)
    ap.add_argument("--config", default=None)
    ap.add_argument("--json", dest="json_out", default=None)
    a = ap.parse_args(argv)

    md = Path(a.md)
    if not md.is_file():
        err("找不到输入：%s" % md)
        return 2
    md = md.resolve()
    out_dir = Path(a.out_dir).resolve() if a.out_dir else md.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    cfg = load_config(a.config)
    if a.img_max_width is not None:
        cfg["imgMaxWidth"] = a.img_max_width
    img_max_width = cfg.get("imgMaxWidth")

    # 合集判定：CLI 优先，其次 frontmatter is_collection
    is_col = a.is_collection
    if is_col is None:
        head = md.read_text(encoding="utf-8")[:2000]
        is_col = bool(re.search(r"^is_collection:\s*true\s*$", head, re.M | re.I))
    log("输入 %s · 目标 %s · out %s · 合集=%s · skip-com=%s"
        % (md.name, a.target, out_dir, is_col, a.skip_com))

    reports = []
    ok = True

    if a.target in ("docx", "pdf-from-docx", "all"):
        rep = build_docx(cfg, md, out_dir, is_col, img_max_width, a.skip_com)
        if rep["errors"]:
            ok = False
        docx_path = Path(rep.get("docx", ""))
        if docx_path.is_file():
            # Step 6.5 验收
            acc = accept_check(cfg, rep.get("html", ""), docx_path, out_dir, a.skip_com)
            audit = omml_audit(docx_path)
            rep["omml_audit"] = audit
            if acc is not None:
                jpath = Path(out_dir) / "_build" / (docx_path.stem + ".accept.json")
                acc = merge_audit_into_accept(acc, jpath, audit)
            rep["accept"] = {"fail": acc.get("fail")} if acc else None
            if acc and acc.get("fail"):
                rep["errors"].append("accept 六连验收 FAIL %d 项" % acc["fail"])
                ok = False
            for k in _LEGACY_HARD_KEYS + tuple(HARD_OMML_KEYS):
                if audit.get(k):
                    rep["errors"].append("OMML 审计 %s=%d（要求 0）" % (k, audit[k]))
                    ok = False
            if is_col and audit.get("p_ageref", 0) <= 0:
                rep["warnings"].append("合集模式 PAGEREF=0（目录域可能未更新）")
            rep["steps"].append("accept + stdlib OMML/缺字审计")
            if a.target in ("pdf-from-docx", "all"):
                if make_pdf_from_docx(cfg, rep, docx_path, out_dir, a.skip_com):
                    hits = pdf_overflow(rep["pdf"])
                    if hits:
                        rep["pdf_overflow"] = hits
                        rep["warnings"].append("PDF 超宽块 %d 处（建议拆公式）" % len(hits))
        reports.append(rep)

    if a.target in ("pdf-xelatex", "all"):
        rep2 = build_xelatex(cfg, md, out_dir)
        if rep2["errors"]:
            ok = False
        if rep2.get("pdf"):
            hits = pdf_overflow(rep2["pdf"])
            if hits:
                rep2["pdf_overflow"] = hits
                rep2["warnings"].append("PDF 超宽块 %d 处" % len(hits))
        reports.append(rep2)

    summary = {"md": str(md), "outDir": str(out_dir), "target": a.target,
               "isCollection": bool(is_col), "skipCom": bool(a.skip_com),
               "ok": ok, "reports": reports}
    for r in reports:
        for w in r.get("warnings", []):
            warn(w)
        for e in r.get("errors", []):
            err(e)
    line = json.dumps(summary, ensure_ascii=False)
    if a.json_out:
        Path(a.json_out).parent.mkdir(parents=True, exist_ok=True)
        Path(a.json_out).write_text(json.dumps(summary, ensure_ascii=False, indent=2),
                                    encoding="utf-8")
    log("RESULT " + ("PASS" if ok else "FAIL"))
    log("JSON " + line)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
