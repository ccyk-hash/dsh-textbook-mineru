#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Stage-2 regression tests for the shared DOCX OMML/glyph audit (U-02)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1]
PYTHON_DIR = PLUGIN_DIR / "python"
sys.path.insert(0, str(PYTHON_DIR))

from textbook_mineru import (  # noqa: E402
    HARD_OMML_KEYS,
    audit_docx_omml_and_glyphs,
    audit_docx_with_legacy,
)
import deliverable_pipeline as pipeline  # noqa: E402


W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
M = "http://schemas.openxmlformats.org/officeDocument/2006/math"


def make_docx(path: Path, body: str) -> Path:
    """Create a minimal valid DOCX whose document.xml body is supplied verbatim."""
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{W}" xmlns:m="{M}">'
        f"<w:body>{body}</w:body></w:document>"
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", xml)
    return path


def ssup(base_xml: str) -> str:
    return (
        "<m:sSup><m:sSupPr/><m:e>" + base_xml + "</m:e>"
        "<m:sup><m:r><m:t>2</m:t></m:r></m:sup></m:sSup>"
    )


def ssub(base_xml: str, superscript: str = "H") -> str:
    return (
        "<m:sSub><m:sSubPr/><m:e>" + base_xml + "</m:e>"
        f"<m:sub><m:r><m:t>{superscript}</m:t></m:r></m:sub></m:sSub>"
    )


def ssubsup(base_xml: str) -> str:
    return (
        "<m:sSubSup><m:sSubSupPr/><m:e>" + base_xml + "</m:e>"
        "<m:sub><m:r><m:t>i</m:t></m:r></m:sub>"
        "<m:sup><m:r><m:t>2</m:t></m:r></m:sup></m:sSubSup>"
    )


class DocxAuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def audit_body(self, body: str) -> dict:
        return audit_docx_omml_and_glyphs(make_docx(self.root / "sample.docx", body))

    def test_clean_document_returns_zero_counts_and_no_samples(self):
        body = (
            "<w:p><w:r><w:t>普通正文 a+b 与 H2O</w:t></w:r></w:p>"
            f"<w:p>{ssup('<m:r><m:t>x</m:t></m:r>')}</w:p>"
            f"<w:p>{ssub('<m:r><m:t>  y  </m:t></m:r>')}</w:p>"
            f"<w:p>{ssubsup('<m:r><m:t>z</m:t></m:r>')}</w:p>"
        )
        rep = self.audit_body(body)
        self.assertEqual({k: rep[k] for k in HARD_OMML_KEYS}, {k: 0 for k in HARD_OMML_KEYS})
        self.assertEqual(rep["samples"], [])

    def test_empty_or_whitespace_bases_are_counted_for_all_three_structures(self):
        body = (
            ssup("")  # m:e missing entirely
            + ssup("<m:r><m:t>   </m:t></m:r>")  # only whitespace in m:t
            + ssup("<m:r><m:t>ok</m:t></m:r>")  # valid, must not be counted
            + ssub("<m:r><m:t></m:t></m:r>")  # empty m:t
            + ssub("<m:r><m:t>α</m:t></m:r>")
            + ssubsup("<m:r><m:t> \t\n </m:t></m:r>")  # whitespace only
            + ssubsup("<m:r><m:t>x</m:t></m:r>")
        )
        rep = self.audit_body(body)
        self.assertEqual(rep["sSup_empty_base"], 2)
        self.assertEqual(rep["sSub_empty_base"], 1)
        self.assertEqual(rep["sSubSup_empty_base"], 1)
        self.assertEqual(rep["missing_glyph_box"], 0)
        self.assertEqual(rep["literal_tilde_sub"], 0)
        self.assertEqual(rep["samples"][:4], [
            "sSup_empty_base: ''",
            "sSup_empty_base: ''",
            "sSub_empty_base: ''",
            "sSubSup_empty_base: ''",
        ])

    def test_base_text_concatenates_all_nested_m_t_children(self):
        nested_nonempty = "<m:r><m:t> </m:t></m:r><m:r><m:t>x</m:t></m:r>"
        nested_split_empty = "<m:r><m:t> </m:t></m:r><m:r><m:t>\n</m:t></m:r>"
        body = ssup(nested_nonempty) + ssub(nested_split_empty)
        rep = self.audit_body(body)
        self.assertEqual(rep["sSup_empty_base"], 0)
        self.assertEqual(rep["sSub_empty_base"], 1)

    def test_missing_glyph_box_counts_per_node_in_w_t_and_m_t(self):
        body = (
            "<w:p><w:r><w:t>□ 一处占位</w:t></w:r>"
            "<w:r><w:t>□□ 同节点多个也只计一次 \ufffd</w:t></w:r></w:p>"
            f"<w:p><m:r><m:t>□</m:t></m:r><m:r><m:t>正常</m:t></m:r></w:p>"
        )
        rep = self.audit_body(body)
        self.assertEqual(rep["missing_glyph_box"], 3)
        self.assertEqual(rep["samples"], [
            "glyph_box: '□ 一处占位'",
            "glyph_box: '□□ 同节点多个也只计一次 \ufffd'",
            "glyph_box: '□'",
        ])

    def test_literal_tilde_sub_regex_only_scans_w_t_and_counts_once_per_node(self):
        body = (
            "<w:p><w:r><w:t>H~2~O</w:t></w:r>"
            "<w:r><w:t>x ~A+1~</w:t></w:r>"
            "<w:r><w:t>q~−2~/~ab/cd~</w:t></w:r></w:p>"
            "<w:p><w:r><w:t>~~ ~a_b~ ~a b~ ~1234567890123~</w:t></w:r></w:p>"
            f"<w:p><m:r><m:t>~2~</m:t></m:r><m:r><m:t>~Ab-09~</m:t></m:r></w:p>"
        )
        rep = self.audit_body(body)
        self.assertEqual(rep["literal_tilde_sub"], 3)
        self.assertEqual(rep["samples"], [
            "tilde_leak: 'H~2~O'",
            "tilde_leak: 'x ~A+1~'",
            "tilde_leak: 'q~−2~/~ab/cd~'",
        ])

    def test_tilde_sample_truncates_to_40_characters(self):
        text = "前" * 35 + "~2~" + "后" * 10
        rep = self.audit_body(f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>")
        self.assertEqual(rep["literal_tilde_sub"], 1)
        self.assertEqual(rep["samples"], [f"tilde_leak: '{text[:40]}'"])

    def test_samples_global_cap_is_ten(self):
        body = "".join(ssup("") for _ in range(12))
        rep = self.audit_body(body)
        self.assertEqual(rep["sSup_empty_base"], 12)
        self.assertEqual(len(rep["samples"]), 10)

        body2 = (
            "<w:p><w:r><w:t>H~2~O</w:t></w:r></w:p>"
            + "".join(ssub("") for _ in range(12))
            + "<w:p><w:r><w:t>□</w:t></w:r></w:p>"
        )
        rep2 = self.audit_body(body2)
        self.assertEqual(len(rep2["samples"]), 10)
        self.assertTrue(all(s.startswith("sSub_empty_base:") for s in rep2["samples"]))

    def test_shared_legacy_audit_keeps_old_fields_and_matches_wrapper(self):
        body = (
            f"<w:p>{ssup('')}{ssub('')}{ssubsup('')}</w:p>"
            "<m:oMath><m:r><m:t>□</m:t></m:r></m:oMath>"
            "<w:p><w:r><w:t>H~2~O</w:t></w:r></w:p>"
        )
        path = make_docx(self.root / "legacy.docx", body)
        new = audit_docx_omml_and_glyphs(path)
        shared = audit_docx_with_legacy(path)
        pipeline_audit = pipeline.omml_audit(path)
        self.assertEqual(shared, pipeline_audit)
        self.assertEqual(shared["ssup"], 1)
        self.assertEqual(shared["ssup_bad_e"], 1)
        self.assertEqual(shared["ssub"], 1)
        self.assertEqual(shared["ssub_bad_e"], 1)
        self.assertEqual(shared["omath"], 1)
        for key in HARD_OMML_KEYS:
            self.assertEqual(shared[key], new[key])
        self.assertEqual(shared["samples"], new["samples"])
        for key in ("rad", "rad_bad_e", "diaeresis", "dotabove", "ctrl", "p_ageref"):
            self.assertIn(key, shared)

    def test_merge_audit_into_accept_preserves_old_fields_and_blocks(self):
        audit = {
            "sSup_empty_base": 1,
            "sSub_empty_base": 0,
            "sSubSup_empty_base": 2,
            "missing_glyph_box": 1,
            "literal_tilde_sub": 0,
            "samples": ["sSup_empty_base: ''"],
            "rad": 3,
        }
        old = {
            "html": "x.html",
            "docx": "x.docx",
            "rows": [["④根号", "空 m:e", 0, "0", True]],
            "omml": {"rad": 3, "rad_bad_e": 0},
            "measured": {"rad": 3},
            "fail": 0,
            "custom_to_keep": "yes",
        }
        jpath = self.root / "_build" / "x.accept.json"
        merged = pipeline.merge_audit_into_accept(old, jpath, audit)
        self.assertIs(merged, old)
        self.assertEqual(merged["custom_to_keep"], "yes")
        self.assertEqual(merged["omml"]["rad"], 3)
        self.assertEqual(merged["omml"]["sSup_empty_base"], 1)
        self.assertEqual(merged["omml"]["sSubSup_empty_base"], 2)
        self.assertEqual(merged["omml"]["missing_glyph_box"], 1)
        self.assertEqual(merged["omml"]["samples"], ["sSup_empty_base: ''"])
        self.assertEqual(merged["measured"]["rad"], 3)
        self.assertEqual(merged["measured"]["sSubSup_empty_base"], 2)
        self.assertEqual(merged["fail"], 3)
        self.assertEqual(len(merged["rows"]), 1 + len(HARD_OMML_KEYS))
        self.assertEqual(sum(1 for row in merged["rows"] if row[4] is False), 3)
        saved = json.loads(jpath.read_text(encoding="utf-8"))
        self.assertEqual(saved, merged)

    def test_cli_clean_and_dirty_exit_codes_and_output(self):
        script = PYTHON_DIR / "textbook_mineru" / "docx_audit.py"
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
        clean = make_docx(self.root / "clean.docx", "<w:p><w:r><w:t>正常</w:t></w:r></w:p>")
        dirty = make_docx(self.root / "dirty.docx", "<w:p><w:r><w:t>□ H~2~O</w:t></w:r></w:p>")

        p_clean = subprocess.run([sys.executable, str(script), str(clean)],
                                 capture_output=True, text=True, encoding="utf-8", env=env)
        self.assertEqual(p_clean.returncode, 0, p_clean.stderr)
        data = json.loads(p_clean.stdout)
        self.assertEqual(set(data), set(HARD_OMML_KEYS) | {"samples"})
        self.assertEqual(data["samples"], [])

        p_dirty = subprocess.run([sys.executable, str(script), str(dirty)],
                                 capture_output=True, text=True, encoding="utf-8", env=env)
        self.assertEqual(p_dirty.returncode, 1, p_dirty.stderr)
        data2 = json.loads(p_dirty.stdout)
        self.assertEqual(data2["missing_glyph_box"], 1)
        self.assertEqual(data2["literal_tilde_sub"], 1)
        self.assertEqual(len(data2["samples"]), 2)

        p_missing = subprocess.run([sys.executable, str(script), str(self.root / "nope.docx")],
                                   capture_output=True, text=True, encoding="utf-8", env=env)
        self.assertEqual(p_missing.returncode, 2)
        self.assertEqual(json.loads(p_missing.stdout)["code"], "INPUT_NOT_FOUND")

        bad = self.root / "bad.docx"
        bad.write_text("not a zip", encoding="utf-8")
        p_bad = subprocess.run([sys.executable, str(script), str(bad)],
                               capture_output=True, text=True, encoding="utf-8", env=env)
        self.assertEqual(p_bad.returncode, 2)
        self.assertEqual(json.loads(p_bad.stdout)["code"], "DOCX_AUDIT_ERROR")


if __name__ == "__main__":
    unittest.main()
