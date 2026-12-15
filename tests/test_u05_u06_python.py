#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""U-05 / U-06 regressions: persistent preview rendering, boundary detection,
and structured chapter merging."""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import pymupdf as fitz

PYTHON_DIR = Path(__file__).resolve().parents[1] / "python"
if str(PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(PYTHON_DIR))

import mineru_runner as runner  # noqa: E402
from textbook_mineru import doc_render, merge_chapters  # noqa: E402


def make_pdf(path: Path, pages: list[str], *, size: tuple[float, float] = (144, 72)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = fitz.open()
    try:
        for text in pages:
            page = doc.new_page(width=size[0], height=size[1])
            if text:
                page.insert_text((8, 28), text, fontsize=10, fontname="china-s")
        doc.save(str(path))
    finally:
        doc.close()
    return path


def run_cli(main_func, argv: list[str]) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = main_func(argv)
    return code, stdout.getvalue(), stderr.getvalue()


class DocRenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="u05-render-")
        self.root = Path(self.tmp.name)
        self.pdf = make_pdf(self.root / "docs" / "sample.pdf", ["page one", "page two", "", "page four"])

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_default_outdir_names_all_pages_and_releases_pdf(self) -> None:
        report = doc_render.render_preview(self.pdf)
        render_dir = self.pdf.parent / "_build" / "render"
        self.assertTrue(report["ok"])
        self.assertEqual(report["filePath"], str(self.pdf.resolve()))
        self.assertEqual(report["pdfPath"], str(self.pdf.resolve()))
        self.assertEqual(report["outDir"], str(self.pdf.parent.resolve()))
        self.assertEqual(report["renderDir"], str(render_dir.resolve()))
        self.assertEqual(report["dpi"], 150)
        self.assertEqual(report["pageCount"], 4)
        self.assertEqual(report["pages"], [1, 2, 3, 4])
        expected = [str((render_dir / f"p{i:03d}_dpi150.png").resolve()) for i in range(1, 5)]
        self.assertEqual(report["renderedFiles"], expected)
        self.assertEqual(report["renderedPages"], [
            {"page": i, "path": expected[i - 1], "dpi": 150} for i in range(1, 5)
        ])
        for path in expected:
            self.assertTrue(Path(path).is_file())
        with open(expected[0], "rb") as handle:
            self.assertEqual(handle.read(8), b"\x89PNG\r\n\x1a\n")
        pix = fitz.Pixmap(expected[0])
        self.assertEqual((pix.width, pix.height), (300, 150))
        # Windows would raise PermissionError here if the PDF handle leaked.
        renamed = self.pdf.with_name("renamed-after-render.pdf")
        self.pdf.replace(renamed)
        self.assertTrue(renamed.is_file())
        self.pdf = renamed

    def test_explicit_outdir_pages_ranges_dedupe_and_dpi(self) -> None:
        out = self.root / "exports"
        report = doc_render.render_preview(
            self.pdf, out, pages="2,3-4,2", dpi=72, soffice=None,
        )
        self.assertEqual(report["pages"], [2, 3, 4])
        render_dir = out / "_build" / "render"
        self.assertEqual(report["renderDir"], str(render_dir.resolve()))
        self.assertEqual(
            [Path(p).name for p in report["renderedFiles"]],
            ["p002_dpi72.png", "p003_dpi72.png", "p004_dpi72.png"],
        )
        pix = fitz.Pixmap(report["renderedFiles"][0])
        self.assertEqual((pix.width, pix.height), (144, 72))

        by_list = doc_render.render_preview(self.pdf, out, pages=[3, 1, 3], dpi=150)
        self.assertEqual(by_list["pages"], [3, 1])
        self.assertEqual(
            [Path(p).name for p in by_list["renderedFiles"]],
            ["p003_dpi150.png", "p001_dpi150.png"],
        )
        for empty in (None, "", []):
            all_pages = doc_render.render_preview(self.pdf, out, pages=empty)
            self.assertEqual(all_pages["pages"], [1, 2, 3, 4])

    def test_dpi_and_page_validation(self) -> None:
        for invalid in (71, 601, 0, -1, True, 150.5, "abc"):
            with self.subTest(invalid=invalid):
                with self.assertRaises(doc_render.RenderError) as ctx:
                    doc_render.validate_dpi(invalid)
                self.assertEqual(ctx.exception.code, "E_INVALID_DPI")
        self.assertEqual(doc_render.validate_dpi("72"), 72)
        self.assertEqual(doc_render.validate_dpi(600), 600)

        bad_specs = ["0", "4-2", "a-b", [1, True], [1, 2.5], {"page": 1}]
        for spec in bad_specs:
            with self.subTest(spec=spec):
                with self.assertRaises(doc_render.RenderError) as ctx:
                    doc_render.parse_pages_spec(spec)
                self.assertEqual(ctx.exception.code, "E_INVALID_PAGES")

        with self.assertRaises(doc_render.RenderError) as ctx:
            doc_render.render_preview(self.pdf, pages=[0])
        self.assertEqual(ctx.exception.code, "E_INVALID_PAGES")
        with self.assertRaises(doc_render.RenderError) as ctx:
            doc_render.render_preview(self.pdf, pages=[5])
        self.assertEqual(ctx.exception.code, "E_PAGE_OUT_OF_RANGE")
        with self.assertRaises(doc_render.RenderError) as ctx:
            doc_render.render_preview(self.pdf, dpi=601)
        self.assertEqual(ctx.exception.code, "E_INVALID_DPI")

    def test_missing_and_unsupported_inputs(self) -> None:
        with self.assertRaises(doc_render.RenderError) as ctx:
            doc_render.render_preview(self.root / "missing.pdf")
        self.assertEqual(ctx.exception.code, "E_FILE_NOT_FOUND")
        txt = self.root / "lesson.txt"
        txt.write_text("x", encoding="utf-8")
        with self.assertRaises(doc_render.RenderError) as ctx:
            doc_render.render_preview(txt)
        self.assertEqual(ctx.exception.code, "E_UNSUPPORTED_EXT")

    def test_cli_success_and_error_json(self) -> None:
        out = self.root / "cli-out"
        code, stdout, _ = run_cli(doc_render.main, [
            str(self.pdf), "--out-dir", str(out), "--pages", "2", "--dpi", "100",
        ])
        self.assertEqual(code, 0)
        report = json.loads(stdout)
        self.assertTrue(report["ok"])
        self.assertEqual(report["renderedFiles"], [str((out / "_build" / "render" / "p002_dpi100.png").resolve())])
        code, stdout, _ = run_cli(doc_render.main, [str(self.pdf), "--dpi", "601"])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(stdout)["code"], "E_INVALID_DPI")
        code, stdout, _ = run_cli(doc_render.main, [str(self.pdf), "--pages", "9"])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(stdout)["code"], "E_PAGE_OUT_OF_RANGE")

    def test_docx_uses_headless_soffice_and_fixed_intermediate_pdf(self) -> None:
        fake_soffice = self.root / "fake-soffice.exe"
        fake_soffice.write_bytes(b"")
        docx = self.root / "lesson.docx"
        docx.write_bytes(b"not-a-real-docx")
        out = self.root / "converted"
        render_dir = out / "_build" / "render"
        render_dir.mkdir(parents=True)
        stale = render_dir / "lesson.pdf"
        stale.write_bytes(b"stale")
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            shutil.copy2(self.pdf, Path(cmd[cmd.index("--outdir") + 1]) / "lesson.pdf")
            return subprocess.CompletedProcess(cmd, 0, stdout="converted", stderr="")

        with mock.patch.object(doc_render.subprocess, "run", side_effect=fake_run):
            report = doc_render.render_preview(
                docx, out, pages=[1], dpi=72, soffice=fake_soffice,
            )
        self.assertTrue(report["ok"])
        self.assertEqual(report["pdfPath"], str(stale.resolve()))
        self.assertEqual(report["filePath"], str(docx.resolve()))
        self.assertEqual(report["renderDir"], str(render_dir.resolve()))
        self.assertEqual(report["renderedFiles"], [str((render_dir / "p001_dpi72.png").resolve())])
        self.assertEqual(len(calls), 1)
        cmd = calls[0]
        self.assertEqual(cmd[0], str(fake_soffice))
        self.assertIn("--headless", cmd)
        self.assertEqual(cmd[cmd.index("--convert-to") + 1], "pdf")
        self.assertEqual(cmd[cmd.index("--outdir") + 1], str(render_dir))
        self.assertEqual(Path(cmd[-1]), docx)
        self.assertGreater(stale.read_bytes().find(b"%PDF"), -1)

    def test_doc_conversion_failure_is_structured(self) -> None:
        fake_soffice = self.root / "fake-soffice.exe"
        fake_soffice.write_bytes(b"")
        doc = self.root / "legacy.doc"
        doc.write_bytes(b"legacy")

        def failed_run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="conversion exploded")

        with mock.patch.object(doc_render.subprocess, "run", side_effect=failed_run):
            with self.assertRaises(doc_render.RenderError) as ctx:
                doc_render.render_preview(doc, soffice=fake_soffice)
        self.assertEqual(ctx.exception.code, "E_CONVERT_FAILED")
        self.assertIn("conversion exploded", ctx.exception.message)


class NextChapterTests(unittest.TestCase):
    def test_markdown_primary_skips_first_chapter_and_maps_raw_page(self) -> None:
        md = "\n".join([
            "教材说明",
            "# 第9章 封面章不是目标",
            "正文",
            "  ##   第 12 章 下一章标题  ",
            "### 第13章 三级标题不参与",
        ])
        content_list = [
            {"type": "text", "text": "第12章 下一章标题", "page_idx": 1},
            {"type": "text", "text": "第12章 下一章标题", "text_level": 2, "page_idx": 6},
        ]
        self.assertEqual(runner.detect_next_chapter(md, content_list), {
            "title": "第 12 章 下一章标题", "line": 4, "pdfPage": 7,
        })

    def test_markdown_hit_without_content_mapping_keeps_null_page(self) -> None:
        md = "# 第1章 主\n## 第2章 下一章\n"
        self.assertEqual(runner.detect_next_chapter(md, [
            {"type": "text", "text": "第1章 主", "text_level": 1, "page_idx": 0},
        ]), {"title": "第2章 下一章", "line": 2, "pdfPage": None})

    def test_content_list_fallback_uses_one_based_absolute_page(self) -> None:
        md = "# 第1章 主\n这里没有后续的 Markdown 章标题\n"
        content_list = [
            {"type": "text", "text": "第1章 主", "text_level": 1, "page_idx": 0},
            {"type": "text", "text": "第2章 非标题文本", "page_idx": 3},
            {"type": "text", "text": "第2章 三级标题", "text_level": 3, "page_idx": 4},
            {"type": "image", "text": "第2章 图片说明", "text_level": 1, "page_idx": 5},
            {"type": "text", "text": "第 2 章 下一章", "text_level": 2, "page_idx": 6},
        ]
        self.assertEqual(runner.detect_next_chapter(md, content_list), {
            "title": "第 2 章 下一章", "line": None, "pdfPage": 7,
        })
        # Fallback also works when markdown yielded no chapter heading at all.
        self.assertEqual(runner.detect_next_chapter("", content_list), {
            "title": "第 2 章 下一章", "line": None, "pdfPage": 7,
        })

    def test_no_next_boundary_returns_none(self) -> None:
        self.assertIsNone(runner.detect_next_chapter("# 第1章 唯一\n正文\n", []))
        self.assertIsNone(runner.detect_next_chapter("没有任何章标题\n", [
            {"type": "text", "text": "第1章 唯一", "text_level": 1, "page_idx": 0},
        ]))
        self.assertIsNone(runner.detect_next_chapter(None, None))

    def test_text_layer_runner_writes_detected_next_chapter_to_manifest(self) -> None:
        with tempfile.TemporaryDirectory(prefix="u06-textlayer-") as tmp:
            root = Path(tmp)
            pdf = make_pdf(root / "textbook.pdf", [
                "第1章 主章", "这里是正文。", "第2章 下一章",
            ], size=(300, 120))
            books = root / "books.json"
            books.write_text(json.dumps({"books": {"demo": {
                "file": pdf.name, "hasTextLayer": True, "pdfPageOffset": 0,
            }}}, ensure_ascii=False), encoding="utf-8")
            out = root / "out"
            code, stdout, _ = run_cli(runner.main, [
                "--book-id", "demo", "--start-print", "1", "--end-print", "3",
                "--out-dir", str(out), "--books", str(books), "--textbook-dir", str(root),
                "--no-verify-crops",
            ])
            self.assertEqual(code, 0, stdout)
            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["source"], "text_layer")
            # Raw PyMuPDF text-layer output has no Markdown ``#`` headings and
            # emits an empty content_list, so the contract's primary regex
            # yields the explicit null value (the field must still be present).
            self.assertIn("detectedNextChapter", manifest)
            self.assertIsNone(manifest["detectedNextChapter"])

    def test_scanned_runner_manifest_uses_raw_content_list_pages(self) -> None:
        with tempfile.TemporaryDirectory(prefix="u06-scanned-") as tmp:
            root = Path(tmp)
            pdf = make_pdf(root / "scan.pdf", ["封面"], size=(300, 200))
            books = root / "books.json"
            books.write_text(json.dumps({"books": {"scan": {
                "file": pdf.name, "hasTextLayer": False, "pdfPageOffset": 0,
            }}}, ensure_ascii=False), encoding="utf-8")
            out = root / "out"
            md = "# 第1章 主章\n正文\n\n## 第2章 下一章\n"
            middle = {"pages": [{"page_idx": 0, "blocks": []}], "metadata": {}}
            content_list = [
                {"type": "text", "text": "第1章 主章", "text_level": 1, "page_idx": 0},
                {"type": "text", "text": "第2章 下一章", "text_level": 2, "page_idx": 1},
            ]

            def fake_mineru(exe, pdf_path, out_dir, pages, tier, backend=None):
                out_dir.mkdir(parents=True, exist_ok=True)
                zip_path = out_dir / "fake-result.zip"
                with zipfile.ZipFile(zip_path, "w") as zf:
                    zf.writestr("markdown.md", md)
                    zf.writestr("middle.json", json.dumps(middle, ensure_ascii=False))
                    zf.writestr("content_list.json", json.dumps(content_list, ensure_ascii=False))
                return zip_path

            with mock.patch.object(runner, "run_mineru", side_effect=fake_mineru):
                code, stdout, _ = run_cli(runner.main, [
                    "--book-id", "scan", "--start-print", "1", "--end-print", "1",
                    "--out-dir", str(out), "--books", str(books), "--textbook-dir", str(root),
                    "--no-verify-crops",
                ])
            self.assertEqual(code, 0, stdout)
            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["detectedNextChapter"], {
                "title": "第2章 下一章", "line": 4, "pdfPage": 2,
            })
            normalized = json.loads((out / "content_list.json").read_text(encoding="utf-8"))
            self.assertEqual(normalized[-1]["page_idx"], 2)


class MergeChapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="u06-merge-")
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write(self, name: str, text: str) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_chinese_numeral_roundtrip(self) -> None:
        cases = {
            "一": 1, "九": 9, "十": 10, "十一": 11, "二十": 20, "二十三": 23,
            "一百": 100, "一百零五": 105, "一百一十": 110, "一百一十一": 111,
            "九百九十九": 999, "一千零一": 1001, "一千零一十": 1010,
        }
        for text, value in cases.items():
            with self.subTest(text=text):
                self.assertEqual(merge_chapters.chinese_to_int(text), value)
                self.assertEqual(merge_chapters.int_to_chinese(value), text)
        self.assertEqual(merge_chapters.chinese_to_int("123"), 123)

    def test_valid_merge_strips_only_batch_override_notes(self) -> None:
        b1 = self.write("b1.md", "\n".join([
            "# 第一章 起始",
            "导语",
            ":::note 本批覆盖",
            "内部元数据必须剥离",
            ":::",
            "## 一、第一节",
            "### （一）小节 A",
            "#### 1. 条目一",
            "#### 2、条目二",
            ":::note",
            "教学正常提示必须保留",
            ":::",
            "## 二、第二节",
            "### （一）重置的小节",
            "#### 1. 重置的条目",
            "",
        ]))
        b2 = self.write("b2.md", "\n".join([
            "# 第二章 后续",
            "## 一、新章第一节",
            "### （一）新小节",
            "#### 1. 新条目",
            "#### 2. 第二条目",
            "",
        ]))
        original1, original2 = b1.read_bytes(), b2.read_bytes()
        out = self.root / "dist" / "merged.md"
        report = merge_chapters.merge_chapter_files([b1, b2], out)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["outputPath"], str(out.resolve()))
        self.assertEqual(report["mergedFiles"], 2)
        self.assertEqual(report["strippedNoteBlocks"], 1)
        self.assertEqual(report["renumbered"], [])
        self.assertEqual(report["conflicts"], [])
        merged = out.read_text(encoding="utf-8")
        self.assertNotIn("内部元数据必须剥离", merged)
        self.assertNotIn("本批覆盖", merged)
        self.assertIn(":::note\n教学正常提示必须保留\n:::", merged)
        self.assertIn("# 第二章 后续\n## 一、新章第一节", merged)
        self.assertEqual(b1.read_bytes(), original1)
        self.assertEqual(b2.read_bytes(), original2)
        self.assertFalse(Path(str(out) + ".tmp").exists())

    def test_unnumbered_headings_are_ignored_but_open_child_scopes(self) -> None:
        path = self.write("plain.md", "\n".join([
            "# 第一章 开始",
            "## 导读",
            "### （一）小节",
            "### （二）小节",
            "## 拓展阅读",
            "### （一）重新开始",
            "#### 1. 第一条",
            "### 补充说明",
            "#### 1. 重新开始",
            "#### 2. 第二条",
            "",
        ]))
        report = merge_chapters.merge_chapter_files([path], self.root / "out.md")
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["conflicts"], [])

    def test_duplicate_chapter_blocks_without_touching_existing_output(self) -> None:
        b1 = self.write("b1.md", "# 第一章 甲\n正文甲\n")
        b2 = self.write("b2.md", "# 第一章 乙\n正文乙\n")
        out = self.write("existing.md", "旧输出必须保留\n")
        report = merge_chapters.merge_chapter_files([b1, b2], out)
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "E_CHAPTER_MERGE_CONFLICT")
        self.assertEqual(report["strippedNoteBlocks"], 0)
        self.assertEqual(report["conflicts"], [{
            "level": "H1", "line": 3, "heading": "# 第一章 乙",
            "kind": "duplicate", "expected": 2, "actual": 1,
        }])
        self.assertEqual(out.read_text(encoding="utf-8"), "旧输出必须保留\n")
        self.assertFalse(Path(str(out) + ".tmp").exists())

    def test_gap_and_out_of_order_conflicts_report_every_level(self) -> None:
        path = self.write("broken.md", "\n".join([
            "# 第一章 开始",
            "## 一、正确",
            "### （一）正确",
            "#### 1. 正确",
            "## 三、跳号",
            "### （一）正确",
            "### （三）跳号",
            "#### 1. 正确",
            "#### 3. 跳号",
            "## 二、倒序",
            "# 第三章 章跳号",
            "## 二、新章倒序",
            "",
        ]))
        out = self.root / "never.md"
        report = merge_chapters.merge_chapter_files([path], out)
        self.assertFalse(report["ok"])
        self.assertFalse(out.exists())
        summary = [(c["level"], c["line"], c["kind"], c["expected"], c["actual"]) for c in report["conflicts"]]
        self.assertEqual(summary, [
            ("H2", 5, "gap", 2, 3),
            ("H3", 7, "gap", 2, 3),
            ("H4", 9, "gap", 2, 3),
            ("H2", 10, "out_of_order", 4, 2),
            ("H1", 11, "gap", 2, 3),
            ("H2", 12, "gap", 1, 2),
        ])

    def test_explicit_renumber_respects_parent_scopes_and_styles(self) -> None:
        b1 = self.write("bad1.md", "\n".join([
            "# 第三章 起始",
            "## 五、小节",
            "### （三）片段",
            "#### 4. 条目",
            "###### 普通六级标题",
            "## 八、第二节",
            "### (九) 片段",
            "#### 7、条目",
            "",
        ]))
        b2 = self.write("bad2.md", "\n".join([
            "# 第七章 后续",
            "## 二、首节",
            "### （一）已经连续的小节",
            "#### 2. 条目",
            "",
        ]))
        original = b1.read_text(encoding="utf-8")
        out = self.root / "renumbered.md"
        report = merge_chapters.merge_chapter_files([b1, b2], out, renumber=True)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["conflicts"], [])
        self.assertEqual(len(report["renumbered"]), 10)
        merged = out.read_text(encoding="utf-8")
        expected_lines = [
            "# 第一章 起始",
            "## 一、小节",
            "### （一）片段",
            "#### 1. 条目",
            "###### 普通六级标题",
            "## 二、第二节",
            "### (一) 片段",
            "#### 1、条目",
            "# 第二章 后续",
            "## 一、首节",
            "### （一）已经连续的小节",
            "#### 1. 条目",
        ]
        for line in expected_lines:
            self.assertIn(line, merged)
        self.assertEqual(b1.read_text(encoding="utf-8"), original)

    def test_arabic_chapter_style_is_preserved_when_renumbering(self) -> None:
        path = self.write("arabic.md", "# 第3章 数字章\n正文\n")
        out = self.root / "arabic-out.md"
        report = merge_chapters.merge_chapter_files([path], out, renumber=True)
        self.assertTrue(report["ok"], report)
        self.assertEqual(out.read_text(encoding="utf-8"), "# 第1章 数字章\n正文\n")
        self.assertEqual(report["renumbered"], ["# 第3章 数字章 -> # 第1章 数字章"])

    def test_unclosed_batch_note_is_error_and_output_not_written(self) -> None:
        path = self.write("unclosed.md", "# 第一章 开始\n:::note 本批覆盖\n丢失闭合\n")
        out = self.root / "unclosed-out.md"
        with self.assertRaises(merge_chapters.MergeError) as ctx:
            merge_chapters.merge_chapter_files([path], out)
        self.assertEqual(ctx.exception.code, "E_NOTE_BLOCK_UNCLOSED")
        self.assertFalse(out.exists())

    def test_output_cannot_overwrite_input_or_escape_atomic_failure(self) -> None:
        path = self.write("same.md", "# 第一章 不变\n")
        with self.assertRaises(merge_chapters.MergeError) as ctx:
            merge_chapters.merge_chapter_files([path], path)
        self.assertEqual(ctx.exception.code, "E_OUTPUT_IS_INPUT")
        self.assertEqual(path.read_text(encoding="utf-8"), "# 第一章 不变\n")

        out = self.write("atomic.md", "旧版本\n")
        with mock.patch.object(merge_chapters.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(merge_chapters.MergeError) as ctx:
                merge_chapters.merge_chapter_files([path], out)
        self.assertEqual(ctx.exception.code, "E_OUTPUT_WRITE")
        self.assertEqual(out.read_text(encoding="utf-8"), "旧版本\n")
        self.assertFalse(Path(str(out) + ".tmp").exists())

        with self.assertRaises(merge_chapters.MergeError) as ctx:
            merge_chapters.merge_chapter_files([self.root / "nope.md"], self.root / "out.md")
        self.assertEqual(ctx.exception.code, "E_INPUT_NOT_FOUND")
        with self.assertRaises(merge_chapters.MergeError) as ctx:
            merge_chapters.merge_chapter_files([path], "")
        self.assertEqual(ctx.exception.code, "E_OUTPUT_REQUIRED")

    def test_cli_json_conflict_and_usage_exit_codes(self) -> None:
        b1 = self.write("cli1.md", "# 第一章 甲\n")
        b2 = self.write("cli2.md", "# 第三章 丙\n")
        out = self.root / "cli-merged.md"
        code, stdout, _ = run_cli(merge_chapters.main, [
            "--json", "--renumber", str(b1), str(b2), "-o", str(out),
        ])
        self.assertEqual(code, 0, stdout)
        report = json.loads(stdout)
        self.assertTrue(report["ok"])
        self.assertEqual(out.read_text(encoding="utf-8"), "# 第一章 甲\n# 第二章 丙\n")

        conflict_out = self.root / "cli-conflict.md"
        code, stdout, _ = run_cli(merge_chapters.main, [
            "--json", str(b1), str(b1), "-o", str(conflict_out),
        ])
        self.assertEqual(code, 1)
        report = json.loads(stdout)
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "E_CHAPTER_MERGE_CONFLICT")
        self.assertFalse(conflict_out.exists())

        code, stdout, stderr = run_cli(merge_chapters.main, ["--json", str(b1)])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(stdout)["code"], "E_USAGE")
        code, stdout, stderr = run_cli(merge_chapters.main, [str(b1), str(b1), "-o", str(conflict_out)])
        self.assertEqual(code, 1)
        self.assertIn("冲突行", stdout)
        self.assertEqual(stderr, "")


if __name__ == "__main__":
    unittest.main()
