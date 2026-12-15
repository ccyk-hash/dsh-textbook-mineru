#!/usr/bin/env python3
"""DOCX OMML 结构与缺字占位符审计（纯标准库）。

供两处复用：
1. deliverable_pipeline.py 在 DOCX 构建后审计并阻断不合格产物；
2. DSH 工具 tb_docx_audit 对既有 DOCX 单独给出结构化审计结果。

用法：
    python textbook_mineru/docx_audit.py <docx>
    python -m textbook_mineru.docx_audit <docx>

输出：stdout 仅一个 JSON 对象；任一计数大于 0 时退出码为 1。
"""

from __future__ import annotations

import json
import re
import sys
import zipfile
from pathlib import Path
import xml.etree.ElementTree as ET


W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
M_NS = "http://schemas.openxmlformats.org/officeDocument/2006/math"

W_T = f"{{{W_NS}}}t"
M_T = f"{{{M_NS}}}t"

# 结构名 -> 返回字段名；对应 OMML 中基座 e 为空的三种上下标结构。
OMML_STRUCTURES = {
    "sSup": "sSup_empty_base",
    "sSub": "sSub_empty_base",
    "sSubSup": "sSubSup_empty_base",
}

# 这些计数任一大于 0 即判定审计未通过。
HARD_OMML_KEYS = (
    "sSup_empty_base",
    "sSub_empty_base",
    "sSubSup_empty_base",
    "missing_glyph_box",
    "literal_tilde_sub",
)

_GLYPH_BOX_CHARS = ("\u25a1", "\ufffd")
_TILDE_SUB_RE = re.compile(r"~[A-Za-z0-9+\-\u2212/]{1,12}~")
_MAX_SAMPLES = 10
_SAMPLE_TEXT_LIMIT = 40


def _empty_counts() -> dict[str, int]:
    return {
        "sSup_empty_base": 0,
        "sSub_empty_base": 0,
        "sSubSup_empty_base": 0,
        "missing_glyph_box": 0,
        "literal_tilde_sub": 0,
    }


def _base_text(elem: ET.Element) -> str:
    """取 m:e 下所有 m:t（含嵌套）的拼接文本并去除首尾空白。"""
    return "".join((t.text or "") for t in elem.iter(M_T)).strip()


def _load_document(docx_path: str | Path) -> tuple[bytes, ET.Element]:
    """读取并解析 DOCX 主文档，返回原始字节与根节点。"""
    path = Path(docx_path)
    if not path.is_file():
        raise FileNotFoundError(f"找不到 DOCX：{path}")

    with zipfile.ZipFile(path, "r") as zf:
        xml_bytes = zf.read("word/document.xml")
    root = ET.fromstring(xml_bytes)
    return xml_bytes, root


def _audit_tree(root: ET.Element, xml_bytes: bytes | None = None,
                include_legacy: bool = False) -> dict:
    """在已解析的根节点上完成审计；可选附带旧管线兼容字段。"""
    counts = _empty_counts()
    samples: list[str] = []

    def add_sample(sample: str) -> None:
        if len(samples) < _MAX_SAMPLES:
            samples.append(sample)

    # 1) 上下标结构：基座 m:e 为空。按文档顺序扫描，保证样本顺序稳定。
    for local_name, count_key in OMML_STRUCTURES.items():
        tag = f"{{{M_NS}}}{local_name}"
        for elem in root.iter(tag):
            base = elem.find(f"{{{M_NS}}}e")
            base_text = "" if base is None else _base_text(base)
            if base_text:
                continue
            counts[count_key] += 1
            add_sample(f"{count_key}: '{base_text}'")

    # 2) 缺字占位符：任意 w:t / m:t 节点含 □ 或替换字符；每节点最多计一次。
    #    同时统计正文 w:t 中的字面量波浪线下标残留。
    for elem in root.iter():
        if elem.tag not in (W_T, M_T):
            continue
        text = elem.text or ""
        if any(ch in text for ch in _GLYPH_BOX_CHARS):
            counts["missing_glyph_box"] += 1
            add_sample(f"glyph_box: '{text[:_SAMPLE_TEXT_LIMIT]}'")
        if elem.tag == W_T and _TILDE_SUB_RE.search(text):
            counts["literal_tilde_sub"] += 1
            add_sample(f"tilde_leak: '{text[:_SAMPLE_TEXT_LIMIT]}'")

    result = {**counts, "samples": samples}
    if not include_legacy:
        return result

    # 旧 deliverable_pipeline 兼容字段：同一棵已解析的树，不再二次解压/遍历结构。
    m = lambda local: f"{{{M_NS}}}{local}"
    legacy = {
        "rad": 0, "rad_bad_e": 0,
        "ssup": 0, "ssup_bad_e": 0,
        "ssub": 0, "ssub_bad_e": 0,
        "diaeresis": 0, "dotabove": 0, "ctrl": 0,
        "p_ageref": 0, "omath": 0,
    }
    for elem in root.iter():
        tag = elem.tag
        if tag == m("rad"):
            legacy["rad"] += 1
            e = elem.find(m("e"))
            if e is None or len(e) == 0:
                legacy["rad_bad_e"] += 1
        elif tag == m("sSup"):
            legacy["ssup"] += 1
            e = elem.find(m("e"))
            if e is None or (len(e) == 0 and not (e.text or "").strip()):
                legacy["ssup_bad_e"] += 1
        elif tag == m("sSub"):
            legacy["ssub"] += 1
            e = elem.find(m("e"))
            if e is None or (len(e) == 0 and not (e.text or "").strip()):
                legacy["ssub_bad_e"] += 1
        elif tag == m("oMath"):
            legacy["omath"] += 1

    # 旧逻辑对 document.xml 的解码文本做字面量统计，保持完全一致。
    if xml_bytes is None:
        xml_bytes = b""
    text = xml_bytes.decode("utf-8", "replace")
    legacy["diaeresis"] = text.count("\u00a8")
    legacy["dotabove"] = text.count("\u02d9")
    legacy["ctrl"] = len(re.findall(r"[\x00-\x08]", text))
    legacy["p_ageref"] = len(re.findall(r"PAGEREF", text))
    return {**legacy, **result}


def audit_docx_omml_and_glyphs(docx_path: str | Path) -> dict:
    """只读审计 DOCX 的 ``word/document.xml``，返回计数与最多 10 条样本。

    统计规则：
    - sSup/sSub/sSubSup：直接子元素 m:e 缺失，或其内全部 m:t 拼接后 strip
      为空，对应 ``*_empty_base`` 加一；
    - missing_glyph_box：每个 w:t / m:t 节点若含 ``□`` 或 U+FFFD，计一次；
    - literal_tilde_sub：仅看 w:t 节点，每节点若匹配
      ``~[A-Za-z0-9+\\-−/]{1,12}~``，计一次；
    - samples 为全局列表，最多保留 10 条。

    文件不存在或不是有效 DOCX/XML 时抛出异常，由调用方处理。
    """
    xml_bytes, root = _load_document(docx_path)
    return _audit_tree(root, xml_bytes, include_legacy=False)


def audit_docx_with_legacy(docx_path: str | Path) -> dict:
    """供 deliverable_pipeline 复用：一次解析同时返回新审计与旧兼容字段。"""
    xml_bytes, root = _load_document(docx_path)
    return _audit_tree(root, xml_bytes, include_legacy=True)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1 or args[0] in ("-h", "--help"):
        text = "用法: python textbook_mineru/docx_audit.py <docx>"
        if len(args) == 1 and args[0] in ("-h", "--help"):
            print(text)
            return 0
        print(json.dumps({"code": "INVALID_ARGS", "message": text}, ensure_ascii=False))
        return 2

    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    path = Path(args[0])
    try:
        report = audit_docx_omml_and_glyphs(path)
    except FileNotFoundError:
        print(json.dumps({"code": "INPUT_NOT_FOUND", "message": f"找不到 DOCX：{path}"}, ensure_ascii=False))
        return 2
    except (zipfile.BadZipFile, KeyError, ET.ParseError, OSError) as exc:
        print(json.dumps({"code": "DOCX_AUDIT_ERROR", "message": f"读取 DOCX 审计失败：{exc}"}, ensure_ascii=False))
        return 2

    print(json.dumps(report, ensure_ascii=False))
    return 1 if any(report[key] > 0 for key in HARD_OMML_KEYS) else 0


if __name__ == "__main__":
    raise SystemExit(main())
