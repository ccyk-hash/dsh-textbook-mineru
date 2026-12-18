"""Offline tests for the Stage-1 local textbook TOC/page-range probe.

All PDFs are generated in temporary directories.  The OCR-tier unit tests use
injected local engines; the optional real-engine smoke is enabled only with
TB_TOC_REAL_OCR_SMOKE=1.
"""
from __future__ import annotations

import contextlib
import copy
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
import zipfile
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "python") not in sys.path:
    sys.path.insert(0, str(ROOT / "python"))

import fitz
import numpy as np

from textbook_mineru import toc_probe as tp
import mineru_runner as runner


TOC_LINES = [
    "目录",
    "第1章 绪论 ........ 1",
    "1.1 化学基础 ........ 2",
    "第2章 原子结构 ...... 3",
    "2.1 电子云 .......... 4",
    "第3章 化学键 ........ 5",
    "3.1 共价键 .......... 6",
]


def make_textbook(path: Path, *, offset: int = 2, bookmarks: bool = False,
                  labels: bool = False) -> Path:
    """Create a searchable 6-body-page textbook with a chosen front-matter size."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = fitz.open()
    for index in range(offset + 6):
        page = doc.new_page(width=595, height=842)
        if index == 0:
            page.insert_text((72, 100), "Synthetic Chemistry Textbook", fontsize=20)
            page.insert_text((72, 135), "Offline layout probe fixture for local OCR and TOC analysis", fontsize=12)
        elif index == offset - 1:
            page.insert_text((80, 90), "Contents", fontsize=20)
            for row, line in enumerate(TOC_LINES[1:]):
                page.insert_text((80, 150 + row * 34), line, fontname="china-s", fontsize=12)
        elif index < offset:
            page.insert_text((72, 100), "Preface", fontsize=20)
            page.insert_text((72, 140), "This synthetic preface contains enough searchable words for text-layer probing.", fontsize=12)
        else:
            printed = index - offset + 1
            page.insert_text((80, 110), f"Chapter body sample {printed}", fontsize=18)
            page.insert_text((80, 150), f"Printed page {printed} contains ordinary textbook prose.", fontsize=12)
            page.insert_text((290, 805), str(printed), fontsize=11)
    if bookmarks:
        doc.set_toc([
            [1, "Cover", 1],
            [1, "Contents", offset],
            [1, "第1章 绪论", offset + 1],
            [1, "第2章 原子结构", offset + 3],
            [1, "第3章 化学键", offset + 5],
        ])
    if labels:
        # startpage is zero-based in PyMuPDF.
        doc.set_page_labels([{"startpage": offset, "style": "D", "firstpagenum": 1}])
    doc.save(path)
    doc.close()
    return path


def make_image_toc(path: Path) -> Path:
    """One-page PDF with a small dark mark and no text layer."""
    path = Path(path)
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.draw_rect(fitz.Rect(25, 25, 115, 80), color=(0, 0, 0), fill=(0, 0, 0))
    doc.save(path)
    doc.close()
    return path


def run_cli(*args: str) -> tuple[int, dict]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = tp.main(list(args))
    text = buf.getvalue().strip()
    return code, json.loads(text)


def box(x0: float, y0: float, x1: float, y1: float) -> list[list[float]]:
    return [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]


class OcrItem:
    def __init__(self, box_, text, score):
        self.boxes = [box_]
        self.txts = [text]
        self.scores = [score]


class FakeEngine:
    """Legacy-style (result, timing) fake; returns logical rows on one page."""

    def __init__(self, mode="normal"):
        self.mode = mode
        self.calls = 0

    def __call__(self, image, **kwargs):
        self.calls += 1
        if self.mode == "retry" and self.calls < 3:
            return [([[10, 10], [50, 10], [50, 30], [10, 30]], "目录", "0.50")], [0.01]
        h, w = image.shape[:2]
        rows = [
            ("目录", 0.93, 60),
            ("第1章 绪论  1", 0.92, 150),
            ("1.1 化学基础  2", 0.91, 220),
            ("第2章 原子结构  3", 0.90, 290),
        ]
        result = []
        for text, score, y in rows:
            result.append((box(w * 0.1, y, w * 0.72, y + 24), text, str(score)))
        return result, [0.02, 0.01, 0.01]


class FakeRect:
    width = 500.0
    height = 800.0


class FooterPage:
    rect = FakeRect()

    def __init__(self, footer: int | None):
        self.footer = footer

    def get_text(self, mode="text", clip=None):
        if clip is not None and clip.y0 > self.rect.height * 0.5 and self.footer is not None:
            return f"{self.footer}\n"
        return ""


class FakeDoc:
    def __init__(self, footers: list[int | None]):
        self.pages = [FooterPage(v) for v in footers]

    def __len__(self):
        return len(self.pages)

    def __getitem__(self, index):
        return self.pages[index]


class NullEngine:
    def __call__(self, image, **kwargs):
        return [], []


class CoreParsingTests(unittest.TestCase):
    def test_chinese_and_roman_numerals(self):
        cases = {"一": 1, "十": 10, "十二": 12, "二十三": 23, "九十九": 99,
                 "一百零二": 102, "一百二十三": 123, "零": 0, "05": 5}
        for text, expected in cases.items():
            self.assertEqual(tp.cn_to_int(text), expected, text)
        for bad in ("", "一二十", "一零二", "百", "一百百", "foo", None):
            self.assertIsNone(tp.cn_to_int(bad), bad)  # type: ignore[arg-type]
        for text, expected in {"i": 1, "IV": 4, "IX": 9, "xiv": 14, "XL": 40, "CMXCIX": 999, "MCMXCIV": 1994}.items():
            self.assertEqual(tp.roman_to_int(text), expected)
        for bad in ("", "IIII", "VX", "IC", "abc", None):
            self.assertIsNone(tp.roman_to_int(bad))  # type: ignore[arg-type]

    def test_normalization(self):
        self.assertEqual(tp.normalize_toc_line("\ufeff 第1章  绪论……12 \u200b"), "第1章  绪论  ... 12")
        self.assertEqual(tp.normalize_toc_line("1.1 化学基础 ······· 3"), "1.1 化学基础  ... 3")
        self.assertEqual(tp.normalize_toc_line("绪论． ． ． ．12"), "绪论 ... 12")
        self.assertEqual(tp.normalize_toc_line("Chapter 2   Structure // 12"), "Chapter 2  Structure // 12")

    def test_regular_rows(self):
        lines = [
            "第1章 绪论 ............ 1",
            "第一章：物质基础……2",
            "第二十三章 酯 ............ 3",
            "第一百零二章 杂环 ........ 120",
            "Chapter 3 Organic Chemistry // 30",
            "1.1 化学的研究对象 ........ 1",
            "1.2.3 立体结构 …… 4",
            "1.2.3.4 构象分析 ······ 5",
            "附录 A 实验 ........ 150",
            "Appendix B Data ...... 160",
            "参考文献 ............ 180",
        ]
        entries = tp.parse_toc_lines(lines, "text_layer", 11)
        self.assertEqual(len(entries), len(lines))
        self.assertEqual([e["number"] for e in entries[:4]], ["1", "1", "23", "102"])
        self.assertEqual([e["kind"] for e in entries[:5]], ["chapter"] * 5)
        self.assertEqual([e["level"] for e in entries[5:9]], [2, 3, 4, 1])
        self.assertEqual([e["kind"] for e in entries[-2:]], ["backmatter", "backmatter"])
        self.assertEqual(entries[8]["number"], "A")
        self.assertTrue(all(e["tocPagePdf"] == 11 and e["source"] == "text_layer" for e in entries))
        self.assertTrue(all(0.9 <= e["confidence"] <= 0.98 for e in entries))

    def test_compact_fallback_guards(self):
        lines = [
            "第1章 绪论 12",
            "1.1 基础 12",
            "第2章 原子结构 20",
            "第3章 化学键 2024",
            "第4章 不该回退 2",
            "普通正文最后数字 35",
        ]
        compact = tp.parse_toc_lines(lines, "rapidocr")
        self.assertEqual([e["number"] for e in compact], ["1", "1.1", "2"])
        self.assertTrue(all(e["confidence"] <= 0.8 for e in compact))
        self.assertEqual(tp.parse_toc_lines(lines, allow_compact=False), [])
        self.assertEqual(tp.parse_toc_lines(["第1章 绪论 9999", "1.1 xxx 2020"]), [])

    def test_candidate_and_stability(self):
        ok, score = tp.is_toc_page_candidate(TOC_LINES)
        self.assertTrue(ok)
        self.assertGreaterEqual(score, 0.9)
        self.assertEqual(tp.is_toc_page_candidate(["普通正文", "只有几行文字"]), (False, 0.0))
        self.assertFalse(tp.is_toc_page_candidate([])[0])
        seq = tp.parse_toc_lines(["第1章 绪论 ........ 10", "第2章 原子结构 ...... 5", "第3章 化学键 ........ 5"], "text_layer")
        ws = tp.validate_toc_sequence(seq)
        self.assertTrue(any("PAGE_REGRESSION" in w for w in ws))
        self.assertTrue(any("CHAPTER_GAP" in w for w in ws) is False)  # consecutive 1,2,3
        gaps = tp.validate_toc_sequence([
            {"level": 1, "kind": "chapter", "number": "1", "title": "a", "printPage": 1, "pdfPage": 10},
            {"level": 1, "kind": "chapter", "number": "3", "title": "c", "printPage": 9, "pdfPage": 18},
            {"level": 1, "kind": "chapter", "number": "3", "title": "dup", "printPage": 9, "pdfPage": 18},
        ])
        self.assertIn("CHAPTER_GAP: 1 -> 3", gaps)
        self.assertTrue(any(w.startswith("DUPLICATE_ENTRY") for w in gaps))

    def test_ocr_box_clustering_and_norm(self):
        items = [
            (box(250, 51, 350, 71), "结构", "0.8"),
            (box(50, 50, 140, 70), "第2章", "0.6"),
            (box(50, 100, 200, 120), "1.1", "0.9"),
        ]
        rows = tp._cluster_ocr_rows(items)
        self.assertEqual(len(rows), 2)
        self.assertIn("第2章", rows[0][0])
        self.assertIn("结构", rows[0][0])
        self.assertAlmostEqual(rows[0][1], 0.68, places=5)
        self.assertIn("1.1", tp.cluster_ocr_lines(items))
        # Modern result attributes, legacy tuple, dict and object item forms.
        legacy = ([([[0, 0], [2, 0], [2, 2], [0, 2]], "目录", "0.9")], [0.1])
        self.assertEqual(tp._normalize_ocr_raw(legacy), [([[0, 0], [2, 0], [2, 2], [0, 2]], "目录", 0.9)])
        modern = OcrItem(box(0, 0, 2, 2), "目录", "0.8")
        self.assertEqual(tp._normalize_ocr_raw(modern)[0][1], "目录")
        self.assertEqual(tp._normalize_ocr_raw({"texts": ["a"], "boxes": [box(0, 0, 1, 1)], "scores": [0.5]})[0][2], 0.5)
        self.assertEqual(tp._normalize_ocr_raw(([{"txt": "a", "score": 0.4}], [0.1])), [(None, "a", 0.4)])
        self.assertEqual(tp._normalize_ocr_raw(None), [])

    def test_image_helpers(self):
        gray = np.full((240, 480), 255, dtype=np.uint8)
        for y in (30, 70, 110, 150):
            gray[y:y + 12, 25:180] = 0
            gray[y:y + 12, 300:455] = 0
        parts = tp.split_two_column_gray(gray)
        self.assertEqual([p[0] for p in parts], ["left", "right"])
        self.assertEqual(sum(p[1].shape[1] for p in parts), 480)
        single = np.full((240, 480), 255, dtype=np.uint8)
        for y in (30, 70, 110, 150):
            single[y:y + 12, 25:455] = 0
        self.assertEqual([p[0] for p in tp.split_two_column_gray(single)], ["full"])
        self.assertEqual(len(tp.split_two_column_gray(np.zeros((0, 0), dtype=np.uint8))), 1)


class RangeAndCacheTests(unittest.TestCase):
    def test_fill_ranges_inheritance_and_immutability(self):
        entries = [
            {"level": 1, "number": "1", "printPage": 1, "pdfPage": None},
            {"level": 2, "number": "1.1", "printPage": 1, "pdfPage": None},
            {"level": 2, "number": "1.2", "printPage": 2, "pdfPage": None},
            {"level": 1, "number": "2", "printPage": 3, "pdfPage": None},
            {"level": 2, "number": "2.1", "printPage": 4, "pdfPage": None},
            {"level": 1, "number": "4", "printPage": 6, "pdfPage": None},
        ]
        original = copy.deepcopy(entries)
        out = tp.fill_entry_ranges(entries, 10, {"2": 11, "2.1": 11}, page_count=99)
        self.assertEqual(entries, original)
        self.assertEqual([e["pdfPage"] for e in out[:3]], [11, 11, 12])
        self.assertEqual([e["pdfPage"] for e in out[3:5]], [14, 15])
        self.assertEqual(out[0]["endPrintPage"], 2)
        self.assertEqual(out[0]["endPdfPage"], 13)
        self.assertEqual(out[1]["endPrintPage"], 1)
        self.assertEqual(out[2]["endPrintPage"], 2)
        self.assertEqual(out[3]["endPrintPage"], 5)
        self.assertEqual(out[3]["endPdfPage"], 15)
        self.assertEqual(out[4]["endPrintPage"], 5)
        # Final entries stay open even when page_count is supplied.
        self.assertIsNone(out[-1]["endPrintPage"])
        self.assertIsNone(out[-1]["endPdfPage"])
        same = tp.fill_entry_ranges([
            {"level": 1, "number": None, "pdfPage": 3},
            {"level": 1, "number": None, "pdfPage": 3},
        ], 0)
        self.assertEqual(same[0]["endPdfPage"], 3)
        self.assertTrue(tp.SAME_PAGE_WARNING in same[0]["warnings"])
        self.assertTrue(tp.LAST_OPEN_WARNING in same[-1]["warnings"])
        # Re-filling is deterministic with respect to previous range warnings.
        again = tp.fill_entry_ranges(out, 10, {"2": 20, "2.1": 25}, page_count=99)
        self.assertEqual(again[0]["warnings"].count(tp.SAME_PAGE_WARNING), out[0]["warnings"].count(tp.SAME_PAGE_WARNING))

    def test_cache_fingerprint_atomic_and_rejection(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            pdf = make_textbook(d / "book.pdf")
            fp = tp.compute_pdf_fingerprint(pdf)
            fp_from_doc = tp.compute_pdf_fingerprint(pdf, 8)
            self.assertEqual(fp, fp_from_doc)
            self.assertEqual(set(fp), {"size", "mtimeNs", "pageCount"})
            self.assertEqual(fp["pageCount"], 8)
            payload = {"schemaVersion": tp.SCHEMA_VERSION, "bookId": "x", "title": "t",
                       "pdfPath": str(pdf), "pdfFingerprint": fp, "generatedAt": "now",
                       "method": "text_layer", "tocPagesPdf": [2], "pdfPageOffset": 2,
                       "offsetConfidence": 0.98, "offsetSamples": [], "chapterOverrides": {},
                       "entries": [], "warnings": []}
            cache = d / "cache" / "x.toc.json"
            self.assertIsNone(tp.load_toc_cache(cache, fp))
            tp.save_toc_cache(cache, payload)
            self.assertEqual(tp.load_toc_cache(cache, fp)["title"], "t")
            self.assertEqual(list(cache.parent.glob("*.tmp")), [])
            with mock.patch.object(tp.os, "replace", side_effect=OSError("injected replace failure")):
                with self.assertRaises(OSError):
                    tp.save_toc_cache(cache, dict(payload, title="changed"))
            self.assertEqual(tp.load_toc_cache(cache, fp)["title"], "t")
            self.assertEqual(list(cache.parent.glob("*.tmp")), [])
            for key in ("size", "mtimeNs", "pageCount"):
                changed = dict(fp)
                changed[key] += 1
                self.assertIsNone(tp.load_toc_cache(cache, changed))
            for bad in ("{bad", "[]", "{}"):
                cache.write_text(bad, encoding="utf-8")
                self.assertIsNone(tp.load_toc_cache(cache, fp))
            payloads = [dict(payload, warnings="bad"), dict(payload, entries={}), dict(payload, schemaVersion=99)]
            for bad_payload in payloads:
                cache.write_text(json.dumps(bad_payload), encoding="utf-8")
                self.assertIsNone(tp.load_toc_cache(cache, fp))


class PdfTierAndCalibrationTests(unittest.TestCase):
    def test_tier1_bookmarks_labels_and_fit_z_dynamic(self):
        with tempfile.TemporaryDirectory() as td:
            pdf = make_textbook(Path(td) / "book.pdf", offset=3, bookmarks=True, labels=True)
            with fitz.open(pdf) as doc:
                self.assertEqual(tp._page_labels_offset(doc), 3)
                entries, offset, warnings = tp.probe_bookmarks_and_labels(doc)
                self.assertEqual(offset, 3)
                self.assertEqual(len(entries), 3)
                self.assertEqual([e["pdfPage"] for e in entries], [4, 6, 8])
                self.assertEqual([e["printPage"] for e in entries], [1, 3, 5])
                self.assertEqual([e["source"] for e in entries], ["bookmark"] * 3)
                self.assertIn("FRONT_MATTER_FILTERED: 2", warnings)
                self.assertEqual(entries[0]["title"], "第1章 绪论")
            # With labels, CLI overrides the raw probe proxy and uses the actual label offset.
            code, out = run_cli("--pdf", str(pdf), "--engine", "bookmark", "--json")
            self.assertEqual(code, 0)
            self.assertEqual(out["method"], "bookmark")
            self.assertEqual(out["pdfPageOffset"], 3)
            self.assertEqual([e["printPage"] for e in out["entries"]], [1, 3, 5])
            self.assertEqual([e["pdfPage"] for e in out["entries"]], [4, 6, 8])
            self.assertEqual([e["endPrintPage"] for e in out["entries"]], [2, 4, None])
            self.assertEqual([e["endPdfPage"] for e in out["entries"]], [5, 7, None])

    def test_tier1_without_labels_and_generic_levels(self):
        with tempfile.TemporaryDirectory() as td:
            pdf = make_textbook(Path(td) / "book.pdf", offset=2, bookmarks=True)
            with fitz.open(pdf) as doc:
                entries, offset, warnings = tp.probe_bookmarks_and_labels(doc)
                self.assertIsNone(offset)
                self.assertEqual(len(entries), 3)
                self.assertTrue(all(e["printPage"] is None for e in entries))
                self.assertEqual([e["pdfPage"] for e in entries], [3, 5, 7])
            # Generic bookmarks retain native depth and inherit a parent number.
            doc = fitz.open(pdf)
            doc.set_toc([[1, "Contents", 1], [1, "Mechanics", 1], [1, "Cover", 1], [2, "Details", 2], [3, "Fine point", 3]])
            entries, _, _ = tp.probe_bookmarks_and_labels(doc)
            doc.close()
            self.assertEqual([e["level"] for e in entries], [1, 2, 3])
            self.assertTrue(all(e["kind"] == "section" and e["number"] is None for e in entries))
            self.assertNotIn("Contents", [e["title"] for e in entries])  # filtered as front matter, other 3 remain
        # Bad bookmarks are dropped and warned.
        class BadDoc:
            def get_page_labels(self): return []
            def get_toc(self, simple=False): return [[1, "第1章 A", 1], [1, "bad", 0], [2, "第2章 B", 5], ["x", "bad", 1]]
            def __len__(self): return 8
        entries, _, warnings = tp.probe_bookmarks_and_labels(BadDoc())
        self.assertEqual([e["number"] for e in entries], ["1", "2"])
        self.assertIn("INVALID_BOOKMARKS_DROPPED: 2", warnings)

    def test_tier2_text_layer_and_early_stop(self):
        with tempfile.TemporaryDirectory() as td:
            pdf = make_textbook(Path(td) / "book.pdf", offset=2)
            with fitz.open(pdf) as doc:
                result = tp.probe_text_layer(doc, 6)
                self.assertIsNotNone(result)
                assert result is not None
                self.assertEqual(result["tocPagesPdf"], [2])
                self.assertEqual(len(result["entries"]), 6)
                self.assertEqual([e["number"] for e in result["entries"]], ["1", "1.1", "2", "2.1", "3", "3.1"])
                self.assertEqual([e["printPage"] for e in result["entries"]], [1, 2, 3, 4, 5, 6])
                self.assertTrue(all(e["source"] == "text_layer" for e in result["entries"]))
                self.assertTrue(all(e["pdfPage"] is None for e in result["entries"]))
                self.assertTrue(all(e["endPrintPage"] is None for e in result["entries"]))
                self.assertEqual(tp.probe_text_layer(doc, 1), None)
        class BlankDoc:
            def __len__(self): return 2
            class P:
                def get_text(self, mode): return ""
            def __getitem__(self, i): return self.P()
        self.assertIsNone(tp.probe_text_layer(BlankDoc()))

    def test_calibration_and_override_runs(self):
        with tempfile.TemporaryDirectory() as td:
            pdf = make_textbook(Path(td) / "book.pdf", offset=2)
            with fitz.open(pdf) as doc:
                entries = tp.probe_text_layer(doc, 25)["entries"]
                null_engine = NullEngine()
                cal = tp.calibrate_page_offset(doc, entries, 0, ocr_engine=null_engine)
                self.assertEqual(cal["pdfPageOffset"], 2)
                self.assertEqual(cal["offsetConfidence"], 0.98)
                self.assertEqual(len(cal["offsetSamples"]), 3)
                self.assertEqual(cal["chapterOverrides"], {})
                self.assertTrue(all(s["source"] == "footer_text" for s in cal["offsetSamples"]))
                self.assertEqual(tp._discover_initial_offset(doc, 1, len(doc), start_page=3, max_pages=5, ocr_engine=null_engine), 2)
        # Six samples: four at +2, two consecutive at +3 => override begins at chapter 7.
        footers: list[int | None] = [None] * 17
        for pdf_page, printed in {3: 1, 5: 3, 7: 5, 10: 7, 12: 9, 13: 11}.items():
            footers[pdf_page - 1] = printed
        chapters = [{"level": 1, "kind": "chapter", "number": str(p), "title": str(p),
                     "printPage": p, "pdfPage": None} for p in (1, 3, 5, 7, 9, 11)]
        blank_strip = np.full((12, 40), 255, dtype=np.uint8)
        with mock.patch.object(tp, "_render_gray", return_value=blank_strip):
            cal = tp.calibrate_page_offset(FakeDoc(footers), chapters, 2, ocr_engine=NullEngine())
        self.assertEqual(cal["pdfPageOffset"], 2)
        self.assertEqual(cal["chapterOverrides"], {"7": 3})
        self.assertAlmostEqual(cal["offsetConfidence"], 0.6667)
        self.assertEqual(len(cal["offsetSamples"]), 6)
        # No header/footer text, no OCR engine => explicit low-confidence/no-sample warnings.
        with mock.patch.object(tp, "_load_ocr_engine", side_effect=tp.TocOcrUnavailableError(tp.OCR_UNAVAILABLE)):
            empty = tp.calibrate_page_offset(FakeDoc([None] * 12), chapters[:3], 0)
        self.assertEqual(empty["pdfPageOffset"], 0)
        self.assertEqual(empty["offsetConfidence"], 0.0)
        self.assertEqual(empty["offsetSamples"], [])
        self.assertIn("OFFSET_OCR_UNAVAILABLE", empty["warnings"])
        self.assertIn("OFFSET_NO_SAMPLES", empty["warnings"])


class OcrTierTests(unittest.TestCase):
    def test_fake_engine_tier_and_weak_page_retry(self):
        with tempfile.TemporaryDirectory() as td:
            pdf = make_image_toc(Path(td) / "scan.pdf")
            engine = FakeEngine()
            result = tp.probe_toc_rapidocr(pdf, max_front_pages=3, dpi=150, ocr_engine=engine)
            self.assertEqual(result["tocPagesPdf"], [1])
            self.assertEqual(result["engine"], "rapidocr")
            self.assertEqual([e["number"] for e in result["entries"]], ["1", "1.1", "2"])
            self.assertEqual([e["printPage"] for e in result["entries"]], [1, 2, 3])
            self.assertTrue(all(e["source"] == "rapidocr" for e in result["entries"]))
            self.assertTrue(all(e["tocPagePdf"] == 1 for e in result["entries"]))
            # One cheap header-region screen plus one full-page OCR pass.
            self.assertEqual(engine.calls, 2)
            retry = FakeEngine("retry")
            result2 = tp.probe_toc_rapidocr(pdf, max_front_pages=1, dpi=150, ocr_engine=retry)
            self.assertEqual(len(result2["entries"]), 3)
            self.assertGreaterEqual(retry.calls, 3)
            self.assertGreater(result2["avgConfidence"], 0.72)
            self.assertEqual(tp.probe_toc_rapidocr(pdf, max_front_pages=0, ocr_engine=FakeEngine())["entries"], [])

    def test_adaptive_prefilter_crop_and_no_retry_for_enough_entries(self):
        # Blank white and dark full-bleed scans never reach OCR.
        self.assertFalse(tp._toc_gray_passes_prefilter(np.full((100, 100), 255, dtype=np.uint8)))
        self.assertFalse(tp._toc_gray_passes_prefilter(np.zeros((100, 100), dtype=np.uint8)))
        # A sparse mark and a text-like page: only the latter is useful ink.
        sparse = np.full((200, 300), 255, dtype=np.uint8)
        sparse[10, 10] = 0
        self.assertFalse(tp._toc_gray_passes_prefilter(sparse))
        page_like = np.full((200, 300), 255, dtype=np.uint8)
        page_like[60:120, 100:180] = 0
        self.assertTrue(tp._toc_gray_passes_prefilter(page_like))
        cropped = tp._crop_to_ocr_ink(page_like)
        self.assertEqual(cropped.shape, (92, 112))
        self.assertEqual(int(cropped.min()), 0)

        class LowConfidenceEngine:
            def __init__(self):
                self.calls = 0

            def __call__(self, image, **kwargs):
                self.calls += 1
                h, w = image.shape[:2]
                rows = [("目录", 120), ("第1章 绪论  1", 180),
                        ("1.1 化学基础  2", 260), ("第2章 原子结构  3", 340)]
                return [(box(w * 0.1, y, w * 0.7, y + 24), text, "0.60")
                        for text, y in rows], [0.01]

        with tempfile.TemporaryDirectory() as td:
            pdf = make_image_toc(Path(td) / "scan.pdf")
            engine = LowConfidenceEngine()
            with fitz.open(pdf) as doc:
                result = tp._ocr_one_toc_page(engine, doc[0], 1, 150)
            self.assertEqual(len(result["parsed"]), 3)
            self.assertLess(result["avgConfidence"], 0.72)
            # Enough parsed rows means no expensive 200-DPI rerun.
            self.assertEqual(engine.calls, 1)
            self.assertEqual(result["dpi"], 150)

    def test_single_pass_box_columns_spanning_title_and_single_column_guard(self):
        gray = np.full((520, 600), 255, dtype=np.uint8)

        class WideSingleColumnEngine:
            def __call__(self, image, **kwargs):
                h, w = image.shape[:2]
                return [(box(w * 0.2, 30 + i * 45, w * 0.8, 55 + i * 45),
                         f"单栏宽行{i + 1}", "0.9") for i in range(10)], [0.01]

        lines, _scores, _conf = tp._ocr_columns(WideSingleColumnEngine(), gray)
        self.assertEqual(lines, [f"单栏宽行{i + 1}" for i in range(10)])

        class TwoColumnBoxes:
            def __init__(self):
                self.calls = 0

            def __call__(self, image, **kwargs):
                self.calls += 1
                h, w = image.shape[:2]
                raw = []
                # Wide heading deliberately not first in raw order.
                raw.append((box(w * 0.15, 5, w * 0.85, 35), "目 录", "0.96"))
                for i in range(10):
                    raw.append((box(w * 0.05, 80 + i * 40, w * 0.42, 104 + i * 40),
                                f"左栏 {i + 1}   {10 + i}", "0.90"))
                    raw.append((box(w * 0.58, 80 + i * 40, w * 0.95, 104 + i * 40),
                                f"右栏 {i + 1}   {30 + i}", "0.90"))
                return raw, [0.01]

        engine = TwoColumnBoxes()
        lines, _scores, _conf = tp._ocr_columns(engine, gray)
        self.assertEqual(engine.calls, 1)
        self.assertEqual(lines[0], "目 录")
        self.assertEqual(lines[1:11], [f"左栏 {i + 1}   {10 + i}" for i in range(10)])
        self.assertEqual(lines[11:], [f"右栏 {i + 1}   {30 + i}" for i in range(10)])

    def test_ocr_unavailable_exit_code_and_auto_fallbacks(self):
        with tempfile.TemporaryDirectory() as td:
            scan = make_image_toc(Path(td) / "scan.pdf")
            with mock.patch.object(tp, "_load_ocr_engine", side_effect=tp.TocOcrUnavailableError(tp.OCR_UNAVAILABLE)):
                code, out = run_cli("--pdf", str(scan), "--engine", "rapidocr", "--json")
                self.assertEqual(code, 3)
                self.assertEqual(out["code"], tp.OCR_UNAVAILABLE)
                code, out = run_cli("--pdf", str(scan), "--engine", "auto", "--json")
                self.assertEqual(code, 3)
                self.assertEqual(out["code"], tp.OCR_UNAVAILABLE)
                textpdf = make_textbook(Path(td) / "book.pdf", offset=2)
                code, out = run_cli("--pdf", str(textpdf), "--engine", "auto", "--json")
                self.assertEqual(code, 0)
                self.assertEqual(out["method"], "text_layer")
                # Text exists but has no TOC rows: auto degrades to not_found rather than claiming OCR absence.
                doc = fitz.open()
                for _ in range(2):
                    page = doc.new_page()
                    page.insert_text((72, 100), "A searchable prose page with sufficient embedded text and no contents rows.", fontsize=12)
                plain = Path(td) / "plain.pdf"
                doc.save(plain); doc.close()
                code, out = run_cli("--pdf", str(plain), "--engine", "auto", "--json")
                self.assertEqual(code, 1)
                self.assertEqual(out["method"], "none")
                self.assertEqual(out["status"], "not_found")

    @unittest.skipUnless(os.environ.get("TB_TOC_REAL_OCR_SMOKE") == "1", "optional local RapidOCR smoke")
    def test_real_rapidocr_smoke(self):
        with tempfile.TemporaryDirectory() as td:
            pdf = make_textbook(Path(td) / "book.pdf", offset=2)
            result = tp.probe_toc_rapidocr(pdf, max_front_pages=3, dpi=150)
            self.assertEqual(result["tocPagesPdf"], [2])
            self.assertGreaterEqual(len(result["entries"]), 5)
            self.assertEqual([e["number"] for e in result["entries"][:3]], ["1", "1.1", "2"])


class CliWorkflowTests(unittest.TestCase):
    def test_text_auto_cache_invalidation_force_and_verify(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td); pdf = make_textbook(d / "book.pdf", offset=2); cache = d / "cache"
            code, first = run_cli("--pdf", str(pdf), "--cache-dir", str(cache), "--json")
            self.assertEqual(code, 0, first)
            self.assertEqual(first["status"], "ok")
            self.assertEqual(first["method"], "text_layer")
            self.assertEqual(first["pdfPageOffset"], 2)
            self.assertGreaterEqual(first["offsetConfidence"], 0.9)
            self.assertFalse(first["cacheHit"])
            self.assertEqual(first["tocPagesPdf"], [2])
            self.assertEqual([e["printPage"] for e in first["entries"]], [1, 2, 3, 4, 5, 6])
            self.assertEqual([e["pdfPage"] for e in first["entries"]], [3, 4, 5, 6, 7, 8])
            ch1 = first["entries"][0]
            self.assertEqual((ch1["endPrintPage"], ch1["endPdfPage"]), (2, 4))
            self.assertIsNone(first["entries"][-1]["endPrintPage"])
            self.assertIsNone(first["entries"][-1]["endPdfPage"])
            self.assertIn(tp.LAST_OPEN_WARNING, first["warnings"])
            self.assertTrue(Path(first["cachePath"]).is_file())
            saved = json.loads(Path(first["cachePath"]).read_text(encoding="utf-8"))
            self.assertEqual(saved["schemaVersion"], tp.SCHEMA_VERSION)
            self.assertEqual(saved["pdfPath"], str(pdf.resolve()))
            self.assertEqual(saved["bookId"], None)
            for key in tp._CACHE_REQUIRED:
                self.assertIn(key, saved)
            # Warm hit, no probing/recalibration required at high confidence.
            code, second = run_cli("--pdf", str(pdf), "--cache-dir", str(cache), "--json")
            self.assertEqual(code, 0)
            self.assertTrue(second["cacheHit"])
            self.assertEqual(second["entries"], first["entries"])
            self.assertEqual(second["offsetSamples"], first["offsetSamples"])
            # Force ignores a valid cache and rewrites it.
            code, forced = run_cli("--pdf", str(pdf), "--cache-dir", str(cache), "--force", "--json")
            self.assertEqual(code, 0)
            self.assertFalse(forced["cacheHit"])
            self.assertNotIn("CACHE_INVALIDATED", forced["warnings"])
            # Explicit verification on a warm hit attempts sampled headers again.
            code, verified = run_cli("--pdf", str(pdf), "--cache-dir", str(cache), "--verify-offset", "--json")
            self.assertEqual(code, 0)
            self.assertTrue(verified["cacheHit"])
            self.assertEqual(len(verified["offsetSamples"]), 3)
            self.assertEqual(verified["pdfPageOffset"], 2)
            # Modify the PDF: size/page-count change invalidates the cache.
            with fitz.open(pdf) as doc:
                doc.new_page()
                tmp_pdf = d / "modified.pdf"
                doc.save(tmp_pdf)
            os.replace(tmp_pdf, pdf)
            code, changed = run_cli("--pdf", str(pdf), "--cache-dir", str(cache), "--json")
            self.assertEqual(code, 0, changed)
            self.assertFalse(changed["cacheHit"])
            self.assertIn("CACHE_INVALIDATED", changed["warnings"])
            self.assertEqual(changed["entries"][0]["pdfPage"], 3)

    def test_verified_cache_skips_reverification_until_forced(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            pdf = make_textbook(d / "book.pdf", offset=2)
            cache = d / "cache"
            base = ["--pdf", str(pdf), "--cache-dir", str(cache), "--json"]
            original_calibrate = tp.calibrate_page_offset

            def invoke(*extra: str) -> tuple[int, dict]:
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    code = tp.main([*base, *extra])
                return code, json.loads(buf.getvalue().strip().splitlines()[-1])

            # An explicit high-confidence offset writes a cache that has not yet
            # sampled any page numbers (offsetSamples is empty).
            with mock.patch.object(tp, "calibrate_page_offset", wraps=original_calibrate) as spy:
                code, cold = invoke("--pdf-offset", "2")
                self.assertEqual(code, 0)
                self.assertFalse(cold["cacheHit"])
                self.assertEqual(cold["offsetSamples"], [])
                self.assertEqual(spy.call_count, 0)

            # First explicit verify on the cached rows samples pages and persists
            # the verification result.
            with mock.patch.object(tp, "calibrate_page_offset", wraps=original_calibrate) as spy:
                code, verified = invoke("--verify-offset")
                self.assertEqual(code, 0)
                self.assertTrue(verified["cacheHit"])
                self.assertEqual(len(verified["offsetSamples"]), 3)
                self.assertEqual(spy.call_count, 1)

            # A fingerprint-valid, already verified cache answers --verify-offset
            # without any new calibration/OCR work.
            with mock.patch.object(tp, "calibrate_page_offset", wraps=original_calibrate) as spy:
                code, again = invoke("--verify-offset")
                self.assertEqual(code, 0)
                self.assertTrue(again["cacheHit"])
                self.assertEqual(again["pdfPageOffset"], verified["pdfPageOffset"])
                self.assertEqual(again["offsetSamples"], verified["offsetSamples"])
                self.assertEqual(spy.call_count, 0)

            # --force ignores the cache, so verification runs again.
            with mock.patch.object(tp, "calibrate_page_offset", wraps=original_calibrate) as spy:
                code, forced = invoke("--verify-offset", "--force")
                self.assertEqual(code, 0)
                self.assertFalse(forced["cacheHit"])
                self.assertEqual(len(forced["offsetSamples"]), 3)
                self.assertEqual(spy.call_count, 1)

    def test_chapter_filter_and_offset_precedence(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td); pdf = make_textbook(d / "book.pdf", offset=2)
            base = ("--pdf", str(pdf), "--engine", "text", "--json")
            code, out = run_cli(*base, "--pdf-offset", "2", "--chapter", "第二章")
            self.assertEqual(code, 0, out)
            self.assertEqual([e["number"] for e in out["entries"]], ["2", "2.1"])
            cr = out["chapterRange"]
            self.assertEqual((cr["chapter"], cr["startPrint"], cr["endPrint"]), ("2", 3, 4))
            self.assertEqual((cr["startPdf"], cr["endPdf"], cr["effectiveOffset"]), (5, 6, 2))
            code, miss = run_cli(*base, "--pdf-offset", "2", "--chapter", "99")
            self.assertEqual(code, 1)
            self.assertFalse(miss["ok"])
            self.assertEqual(miss["code"], "CHAPTER_NOT_FOUND")
            self.assertEqual(len(miss["entries"]), 6)
            self.assertTrue(any(w.startswith("CHAPTER_NOT_FOUND:") for w in miss["warnings"]))
            # Explicit offset wins over native PageLabels on bookmarks.
            marked = make_textbook(d / "marked.pdf", offset=3, bookmarks=True, labels=True)
            code, over = run_cli("--pdf", str(marked), "--engine", "bookmark", "--pdf-offset", "2", "--json")
            self.assertEqual(code, 0, over)
            self.assertEqual(over["pdfPageOffset"], 2)
            self.assertEqual([e["printPage"] for e in over["entries"]], [2, 4, 6])
            self.assertEqual([e["pdfPage"] for e in over["entries"]], [4, 6, 8])

    def test_registry_errors_and_bad_args(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td); pdf = make_textbook(d / "book.pdf", offset=3, bookmarks=True, labels=True)
            registry = d / "books.json"
            registry.write_text(json.dumps({"books": [{"bookId": "chem-demo", "title": "合成化学", "pdf": "book.pdf", "pdfPageOffset": 7}]}), encoding="utf-8")
            cache = d / "cache"
            code, out = run_cli("--book-id", "chem-demo", "--books", str(registry), "--textbook-dir", str(d),
                                "--cache-dir", str(cache), "--engine", "auto", "--json")
            self.assertEqual(code, 0, out)
            self.assertEqual(out["bookId"], "chem-demo")
            self.assertEqual(out["method"], "bookmark")
            self.assertEqual(out["pdfPageOffset"], 3)  # PageLabels beats registry
            self.assertEqual(Path(out["cachePath"]).name, "chem-demo.toc.json")
            self.assertEqual(json.loads(Path(out["cachePath"]).read_text(encoding="utf-8"))["title"], "合成化学")
            cases = [
                (["--json"], "INVALID_ARGS"),
                (["--pdf", str(pdf), "--dpi", "999", "--json"], "INVALID_ARGS"),
                (["--pdf", str(d / "absent.pdf"), "--json"], "PDF_NOT_FOUND"),
                (["--book-id", "missing", "--books", str(registry), "--textbook-dir", str(d), "--json"], "UNKNOWN_BOOK"),
                (["--book-id", "chem-demo", "--books", str(d / "absent-reg.json"), "--textbook-dir", str(d), "--json"], "BOOKS_NOT_FOUND"),
            ]
            for argv, expected in cases:
                code, err = run_cli(*argv)
                self.assertEqual(code, 2, (argv, err))
                self.assertEqual(err["code"], expected)
                self.assertFalse(err["ok"])
            old = os.environ.pop("TB_TEXTBOOK_DIR", None)
            try:
                code, err = run_cli("--book-id", "chem-demo", "--books", str(registry), "--json")
            finally:
                if old is not None:
                    os.environ["TB_TEXTBOOK_DIR"] = old
            self.assertEqual(code, 2)
            self.assertEqual(err["code"], "MISSING_TEXTBOOK_DIR")
            # --pdf overrides registry pdf resolution, environment variable supplies directory.
            os.environ["TB_TEXTBOOK_DIR"] = str(d)
            try:
                code, ok = run_cli("--book-id", "chem-demo", "--books", str(registry), "--engine", "bookmark", "--json")
            finally:
                os.environ.pop("TB_TEXTBOOK_DIR", None)
            self.assertEqual(code, 0, ok)
            self.assertEqual(ok["pdfPageOffset"], 3)

    def test_no_entries_verify_warning_and_page_labels_only(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td); pdf = make_textbook(d / "book.pdf", offset=2, labels=False)
            # Bookmark engine finds no bookmarks; PageLabels exist but there are no entries.
            with fitz.open(pdf) as doc:
                doc.set_page_labels([{"startpage": 2, "style": "D", "firstpagenum": 1}])
                labeled = d / "labeled.pdf"; doc.save(labeled)
            code, out = run_cli("--pdf", str(labeled), "--engine", "bookmark", "--verify-offset", "--json")
            self.assertEqual(code, 1, out)
            self.assertEqual(out["method"], "page_labels")
            self.assertEqual(out["status"], "partial")
            self.assertEqual(out["pdfPageOffset"], 2)
            self.assertEqual(out["entries"], [])
            self.assertIn("OFFSET_VERIFY_SKIPPED_NO_ENTRIES", out["warnings"])


class RunnerTocIntegrationTests(unittest.TestCase):
    """Phase 2: chapter-aware offsets, range completion and cache validation in the real runner."""

    def _pdf(self, root: Path, pages: int = 16) -> Path:
        path = root / "book.pdf"
        doc = fitz.open()
        for i in range(pages):
            page = doc.new_page(width=300, height=150)
            page.insert_text((20, 40), f"Textbook page {i + 1} body text.", fontsize=10)
        doc.save(path)
        doc.close()
        return path

    def _registry(self, root: Path, book: dict) -> Path:
        path = root / "books.json"
        path.write_text(json.dumps({"books": {"demo": book}}, ensure_ascii=False), encoding="utf-8")
        return path

    def _payload(self, pdf: Path, *, offset: int = 0, overrides: dict | None = None,
                 entries: list[dict] | None = None, fingerprint: dict | None = None) -> dict:
        return {
            "schemaVersion": tp.SCHEMA_VERSION, "bookId": "demo", "title": "Synthetic",
            "pdfPath": str(pdf), "pdfFingerprint": fingerprint or tp.compute_pdf_fingerprint(pdf),
            "generatedAt": "2026-01-01T00:00:00Z", "method": "text_layer", "tocPagesPdf": [1],
            "pdfPageOffset": offset, "offsetConfidence": 0.98, "offsetSamples": [],
            "chapterOverrides": overrides or {}, "entries": entries or [], "warnings": [],
        }

    @staticmethod
    def _chapter(number, start, end) -> dict:
        return {"kind": "chapter", "number": number, "level": 1, "title": f"Chapter {number}",
                "printPage": start, "endPrintPage": end}

    def _run(self, root: Path, registry: Path, out_name: str, *extra: str,
             env_dir: Path | None = None) -> tuple[int, list[dict]]:
        out = root / "runs" / out_name
        argv = ["--book-id", "demo", "--books", str(registry), "--textbook-dir", str(root),
                "--out-dir", str(out), "--no-verify-crops", *extra]
        buf = io.StringIO()
        with mock.patch.dict(os.environ):
            os.environ.pop("TB_TOC_CACHE_DIR", None)
            if env_dir is not None:
                os.environ["TB_TOC_CACHE_DIR"] = str(env_dir)
            with contextlib.redirect_stdout(buf):
                code = runner.main(argv)
        events = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
        return code, events

    def test_registry_chapter_override_manifest_and_legacy_offset_compat(self) -> None:
        book = {"pdfPageOffset": 2, "chapterOverrides": {"5": 4}}
        self.assertEqual(runner.page_offset(book), 2)
        self.assertEqual(runner.page_offset(book, "5"), 4)
        self.assertEqual(runner.page_offset(book, 5), 4)
        self.assertEqual(runner.page_offset(book, " 5 "), 4)
        self.assertEqual(runner.page_offset(book, "6"), 2)
        self.assertEqual(runner.page_offset(book, 1), 2)  # legacy int offset still safe
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdf = self._pdf(root)
            registry = self._registry(root, {"file": pdf.name, "hasTextLayer": True, **book})
            code, events = self._run(root, registry, "chapter5", "--chapter", "5",
                                     "--start-print", "3", "--end-print", "4")
            self.assertEqual(code, 0, events)
            out = root / "runs" / "chapter5"
            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["pdfPages"], [7, 8])
            self.assertEqual(manifest["chapter"], "5")
            self.assertEqual(manifest["effectivePdfOffset"], 4)
            start = next(e for e in events if e["event"] == "start")
            self.assertEqual(start["offset"], 4)
            self.assertEqual(start["chapter"], "5")
            self.assertEqual(start["pdf_pages"], [7, 8])
            self.assertEqual(manifest["startPrint"], 3)
            self.assertEqual(manifest["endPrint"], 4)

            # Explicit offset wins even with a chapter override, and old callers need no --chapter.
            code, events = self._run(root, registry, "explicit", "--start-print", "3",
                                     "--end-print", "4", "--pdf-offset", "1")
            self.assertEqual(code, 0, events)
            manifest = json.loads((root / "runs" / "explicit" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["pdfPages"], [4, 5])
            self.assertIsNone(manifest["chapter"])
            self.assertEqual(manifest["effectivePdfOffset"], 1)

    def test_effective_offset_precedence_layers(self) -> None:
        cache = {"pdfPageOffset": 9, "chapterOverrides": {"5": 6, "6": 5, "6.1": 8}}
        self.assertEqual(runner._effective_pdf_offset(
            {"pdfPageOffset": 2, "chapterOverrides": {"5": 4}}, "5", cache, None), 4)
        self.assertEqual(runner._effective_pdf_offset(
            {"pdfPageOffset": 2, "chapterOverrides": {"5": 4}}, "5", cache, 3), 3)
        # Cache's explicit chapter override wins over the registry *default*.
        self.assertEqual(runner._effective_pdf_offset(
            {"pdfPageOffset": 2, "chapterOverrides": {"5": 4}}, "6", cache, None), 5)
        # Nested chapters walk upward to the nearest cached parent (6.1.2 -> 6.1 -> 6).
        self.assertEqual(runner._effective_pdf_offset(
            {"pdfPageOffset": 2}, "6.1.2", cache, None), 8)
        self.assertEqual(runner._effective_pdf_offset(
            {"pdfPageOffset": 2}, "6.2", cache, None), 5)
        # Registry default wins over cache default when no explicit chapter override applies.
        self.assertEqual(runner._effective_pdf_offset(
            {"pdfPageOffset": 2}, "7", cache, None), 2)
        self.assertEqual(runner._effective_pdf_offset(
            {}, "7", cache, None), 9)
        self.assertEqual(runner._effective_pdf_offset({}, None, cache, None), 9)
        self.assertEqual(runner._effective_pdf_offset({}, "7", None, None), 0)

    def test_cache_range_completion_directory_and_offset_layers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdf = self._pdf(root)
            registry = self._registry(root, {"file": pdf.name, "hasTextLayer": True,
                                             "pdfPageOffset": 2, "chapterOverrides": {"5": 4}})
            cache_dir = root / "cache"
            cache_dir.mkdir()
            tp.save_toc_cache(cache_dir / "demo.toc.json", self._payload(
                pdf, offset=9, overrides={"5": 6, "6": 5},
                entries=[self._chapter(5, 1, 2), self._chapter(6, 2, 3),
                         {"kind": "section", "number": "7", "printPage": 1, "endPrintPage": 2}]))

            # Directory shorthand; registry exact chapter override beats cache's chapter override.
            code, events = self._run(root, registry, "reg", "--toc-cache", str(cache_dir), "--chapter", "5")
            self.assertEqual(code, 0, events)
            manifest = json.loads((root / "runs" / "reg" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual((manifest["startPrint"], manifest["endPrint"]), (1, 2))
            self.assertEqual(manifest["pdfPages"], [5, 6])
            self.assertEqual(manifest["effectivePdfOffset"], 4)
            self.assertEqual(manifest["chapter"], "5")

            # Without a registry override, this chapter's cached override beats registry default.
            code, events = self._run(root, registry, "cache6", "--toc-cache", str(cache_dir / "demo.toc.json"),
                                     "--chapter", "6")
            self.assertEqual(code, 0, events)
            manifest = json.loads((root / "runs" / "cache6" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual((manifest["startPrint"], manifest["endPrint"]), (2, 3))
            self.assertEqual(manifest["pdfPages"], [7, 8])
            self.assertEqual(manifest["effectivePdfOffset"], 5)

            # Explicit offset is absolute even when chapter also contributes the range.
            code, events = self._run(root, registry, "exp", "--toc-cache", str(cache_dir), "--chapter", "6",
                                     "--pdf-offset", "3")
            self.assertEqual(code, 0, events)
            manifest = json.loads((root / "runs" / "exp" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["pdfPages"], [5, 6])
            self.assertEqual(manifest["effectivePdfOffset"], 3)

    def test_auto_cache_discovery_env_parent_outdir_and_cached_default(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdf = self._pdf(root)
            registry = self._registry(root, {"file": pdf.name, "hasTextLayer": True})
            env_dir = root / "envcache"
            env_dir.mkdir()
            tp.save_toc_cache(env_dir / "demo.toc.json", self._payload(
                pdf, offset=9, overrides={"5": 4}, entries=[self._chapter(5, 1, 2)]))
            parent_toc = root / "runs" / "toc"
            parent_toc.mkdir(parents=True)
            tp.save_toc_cache(parent_toc / "demo.toc.json", self._payload(
                pdf, offset=9, overrides={"5": 8}, entries=[self._chapter(5, 4, 5)]))

            # ENV beats out_dir.parent/toc; registry has no pdfPageOffset so cached default is fallback.
            code, events = self._run(root, registry, "env", "--chapter", "5", env_dir=env_dir)
            self.assertEqual(code, 0, events)
            manifest = json.loads((root / "runs" / "env" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["pdfPages"], [5, 6])
            # With no override for chapter 7, the cached default (9) is used when registry omits its default.
            tp.save_toc_cache(env_dir / "demo.toc.json", self._payload(
                pdf, offset=9, entries=[self._chapter(7, 4, 5)]))
            code, events = self._run(root, registry, "cached-default", "--chapter", "7", env_dir=env_dir)
            self.assertEqual(code, 0, events)
            manifest = json.loads((root / "runs" / "cached-default" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["pdfPages"], [13, 14])
            self.assertEqual(manifest["effectivePdfOffset"], 9)

            code, events = self._run(root, registry, "parent", "--chapter", "5")
            self.assertEqual(code, 0, events)
            manifest = json.loads((root / "runs" / "parent" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["pdfPages"], [12, 13])
            self.assertEqual(manifest["effectivePdfOffset"], 8)

            parent_toc.joinpath("demo.toc.json").unlink()
            local_toc = root / "runs" / "local" / "toc"
            local_toc.mkdir(parents=True)
            tp.save_toc_cache(local_toc / "demo.toc.json", self._payload(
                pdf, offset=4, overrides={"5": 6}, entries=[self._chapter(5, 2, 3)]))
            code, events = self._run(root, registry, "local", "--chapter", "5")
            self.assertEqual(code, 0, events)
            manifest = json.loads((root / "runs" / "local" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["pdfPages"], [8, 9])
            self.assertEqual(manifest["effectivePdfOffset"], 6)

    def test_range_errors_and_structured_cache_failures(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdf = self._pdf(root)
            registry = self._registry(root, {"file": pdf.name, "hasTextLayer": True, "pdfPageOffset": 2})

            cases = [
                (("--start-print", "2"), "BAD_RANGE"),
                (("--end-print", "2"), "BAD_RANGE"),
                (("--start-print", "3", "--end-print", "2"), "BAD_RANGE"),
                ((), "MISSING_RANGE"),
                (("--chapter", "5"), "TOC_CACHE_NOT_FOUND"),
            ]
            for i, (extra, expected) in enumerate(cases):
                code, events = self._run(root, registry, f"range-{i}", *extra)
                self.assertEqual(code, 2, events)
                self.assertEqual(events[-1]["code"], expected)
                self.assertFalse((root / "runs" / f"range-{i}" / "manifest.json").exists())

            # Cache file exists but is corrupt/stale: range-only fails with NOT_FOUND, explicit range still succeeds.
            bad = root / "bad.toc.json"
            bad.write_text("{broken", encoding="utf-8")
            code, events = self._run(root, registry, "bad-range", "--toc-cache", str(bad), "--chapter", "5")
            self.assertEqual(code, 2)
            self.assertEqual(events[0]["event"], "toc_cache_ignored")
            self.assertEqual(events[-1]["code"], "TOC_CACHE_NOT_FOUND")
            code, events = self._run(root, registry, "bad-ok", "--toc-cache", str(bad),
                                     "--start-print", "2", "--end-print", "3")
            self.assertEqual(code, 0, events)
            self.assertEqual(events[0]["event"], "toc_cache_ignored")
            manifest = json.loads((root / "runs" / "bad-ok" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["pdfPages"], [4, 5])

            # Valid structure but fingerprint from another PDF revision is refused.
            wrong_fp = tp.compute_pdf_fingerprint(pdf)
            wrong_fp["pageCount"] += 1
            stale = root / "stale.toc.json"
            tp.save_toc_cache(stale, self._payload(pdf, fingerprint=wrong_fp,
                                                   entries=[self._chapter(5, 1, 2)]))
            code, events = self._run(root, registry, "stale", "--toc-cache", str(stale), "--chapter", "5")
            self.assertEqual(code, 2)
            self.assertEqual(events[-1]["code"], "TOC_CACHE_NOT_FOUND")

            good = root / "good.toc.json"
            tp.save_toc_cache(good, self._payload(
                pdf, entries=[self._chapter(5, 1, 2), self._chapter(8, 2, None),
                              {"kind": "section", "number": "6", "printPage": 1, "endPrintPage": 2}]))
            for i, chapter, expected in [(0, "99", "CHAPTER_NOT_FOUND"), (1, "8", "INCOMPLETE_CHAPTER_RANGE"),
                                         (2, "6", "CHAPTER_NOT_FOUND")]:
                code, events = self._run(root, registry, f"good-{i}", "--toc-cache", str(good),
                                         "--chapter", chapter)
                self.assertEqual(code, 2)
                self.assertEqual(events[-1]["code"], expected)

    def test_duplicate_cached_chapter_uses_first_and_logs_warning(self) -> None:
        cache = {"entries": [self._chapter(5, 1, 2), self._chapter(5, 7, 8)]}
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result, error = runner._cached_chapter_range(cache, "5")
        self.assertEqual(result, (1, 2))
        self.assertIsNone(error)
        event = json.loads(buf.getvalue().strip())
        self.assertEqual(event["event"], "warning")
        self.assertEqual(event["code"], "DUPLICATE_CACHED_CHAPTER")
        self.assertEqual(event["count"], 2)

    def test_invalid_auto_candidate_falls_through_but_explicit_target_does_not(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdf = self._pdf(root)
            registry = self._registry(root, {"file": pdf.name, "hasTextLayer": True, "pdfPageOffset": 2})
            env_dir = root / "envcache"
            env_dir.mkdir()
            bad = env_dir / "demo.toc.json"
            tp.save_toc_cache(bad, {"schemaVersion": 999})
            parent_toc = root / "runs" / "toc"
            parent_toc.mkdir(parents=True)
            good = parent_toc / "demo.toc.json"
            tp.save_toc_cache(good, self._payload(
                pdf, overrides={"5": 4}, entries=[self._chapter(5, 1, 2)]))

            # Auto discovery logs the bad ENV candidate, then uses the next valid candidate.
            code, events = self._run(root, registry, "fallback", "--chapter", "5", env_dir=env_dir)
            self.assertEqual(code, 0, events)
            self.assertEqual(events[0]["event"], "toc_cache_ignored")
            self.assertEqual(events[0]["path"], str(bad))
            self.assertEqual(events[1]["event"], "start")
            manifest = json.loads((root / "runs" / "fallback" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["pdfPages"], [5, 6])
            self.assertEqual(manifest["effectivePdfOffset"], 4)

            # An explicit corrupt target does not fall through to the valid parent candidate.
            code, events = self._run(root, registry, "explicit-bad", "--toc-cache", str(bad), "--chapter", "5")
            self.assertEqual(code, 2, events)
            self.assertEqual([e["event"] for e in events], ["toc_cache_ignored", "error"])
            self.assertEqual(events[-1]["code"], "TOC_CACHE_NOT_FOUND")

    def test_scanned_mineru_manifest_also_records_chapter_and_effective_offset(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdf = self._pdf(root, pages=8)
            registry = self._registry(root, {"file": pdf.name, "hasTextLayer": False,
                                             "pdfPageOffset": 2, "chapterOverrides": {"5": 4}})

            def fake_mineru(exe, pdf_path, out_dir, pages, tier, backend=None):
                out_dir.mkdir(parents=True, exist_ok=True)
                archive = out_dir / "fake.zip"
                with zipfile.ZipFile(archive, "w") as zf:
                    zf.writestr("markdown.md", "# Chapter 5\nBody\n")
                    zf.writestr("middle.json", json.dumps({"pages": [{"page_idx": 0, "blocks": []}],
                                                          "metadata": {}}))
                    zf.writestr("content_list.json", json.dumps([
                        {"type": "text", "text": "Body", "page_idx": 0}], ensure_ascii=False))
                return archive

            with mock.patch.object(runner, "run_mineru", side_effect=fake_mineru):
                code, events = self._run(root, registry, "scanned", "--chapter", "5",
                                         "--start-print", "2", "--end-print", "2")
            self.assertEqual(code, 0, events)
            manifest = json.loads((root / "runs" / "scanned" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["pdfPages"], [6, 6])
            self.assertEqual(manifest["bufferPage"], 7)
            self.assertEqual(manifest["chapter"], "5")
            self.assertEqual(manifest["effectivePdfOffset"], 4)
            self.assertEqual(next(e for e in events if e["event"] == "start")["offset"], 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)
