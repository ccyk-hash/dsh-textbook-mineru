#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""U-04 regressions: single-file lint scope, union E8, and figure archiving."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

PYTHON_DIR = Path(__file__).resolve().parents[1] / "python"
if str(PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(PYTHON_DIR))

import md_hard_lint as lint  # noqa: E402
from textbook_mineru import fig_audit  # noqa: E402


def run_main(main_func, argv):
    stream = io.StringIO()
    with contextlib.redirect_stdout(stream):
        code = main_func(argv)
    return code, json.loads(stream.getvalue())


class LintScopeAndUnionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.figs = self.root / "figs"
        self.figs.mkdir()
        self.md1 = self.root / "lesson_01.md"
        self.md2 = self.root / "lesson_02.md"

    def tearDown(self):
        self.tmp.cleanup()

    def touch(self, path: Path, data: bytes = b"img"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def test_single_scope_reports_orphans_as_infos_not_errors(self):
        self.touch(self.figs / "used.png")
        self.touch(self.figs / "orphan.png")
        self.md1.write_text("![ok](figs/used.png)\n", encoding="utf-8")
        report = lint.lint_paths([self.md1], self.figs, scope="single")
        self.assertTrue(report["ok"])
        self.assertEqual(report["errors"], 0)
        self.assertEqual(report["warnings"], 0)
        self.assertEqual(report["infos"], [{
            "rule": "I8_IMAGE_UNREFERENCED_SINGLE",
            "message": "image file not referenced in md: orphan.png",
        }])
        self.assertEqual(report["files"][0]["errors"], [])

    def test_full_scope_still_reports_single_file_orphan(self):
        self.touch(self.figs / "used.png")
        self.touch(self.figs / "orphan.png")
        self.md1.write_text("![ok](figs/used.png)\n", encoding="utf-8")
        report = lint.lint_paths([self.md1], self.figs, scope="full")
        self.assertFalse(report["ok"])
        self.assertEqual(report["errors"], 1)
        self.assertEqual(report["infos"], [])
        self.assertEqual(report["files"][0]["errors"][0]["rule"], "E8_IMAGE_UNREFERENCED")
        self.assertEqual(report["files"][0]["errors"][0]["message"], "image file not referenced in md: orphan.png")

    def test_single_scope_keeps_warnings(self):
        self.touch(self.figs / "used.png")
        self.touch(self.figs / "orphan.png")
        self.md1.write_text("正文 ~abc~ 与图 ![ok](figs/used.png)\n", encoding="utf-8")
        report = lint.lint_paths([self.md1], self.figs, scope="single")
        self.assertTrue(report["ok"])
        self.assertEqual(report["warnings"], 1)
        self.assertEqual(report["files"][0]["warnings"][0]["rule"], "W12_UNSUPPORTED_SUB_SUP")
        self.assertEqual(len(report["infos"]), 1)

    def test_multi_file_e8_uses_union_of_references(self):
        self.touch(self.figs / "a.png")
        self.touch(self.figs / "b.png")
        self.md1.write_text("# A\n![a](figs/a.png)\n", encoding="utf-8")
        self.md2.write_text("# B\n\n![b](figs/b.png)\n", encoding="utf-8")
        report = lint.lint_paths([self.md1, self.md2], self.figs, scope="full")
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["errors"], 0)
        self.assertEqual(len(report["files"]), 2)
        self.assertTrue(all(not item["errors"] for item in report["files"]))

    def test_multi_file_missing_reference_has_source_line(self):
        self.touch(self.figs / "a.png")
        self.touch(self.figs / "b.png")
        self.md1.write_text("# A\n\n![missing](figs/missing.png)\n", encoding="utf-8")
        self.md2.write_text("# B\n![b](figs/b.png)\n", encoding="utf-8")
        report = lint.lint_paths([self.md1, self.md2], self.figs, scope="single")
        self.assertFalse(report["ok"])
        self.assertEqual(report["errors"], 1)
        self.assertEqual(report["files"][0]["errors"], [{
            "rule": "E8_IMAGE_MISSING",
            "message": f"[{self.md1.name}:3] referenced image not found: figs/missing.png",
        }])
        self.assertEqual(report["files"][1]["errors"], [])

    def test_multi_file_orphan_is_a_single_union_error(self):
        self.touch(self.figs / "a.png")
        self.touch(self.figs / "b.png")
        self.touch(self.figs / "orphan.png")
        self.md1.write_text("![a](figs/a.png)\n", encoding="utf-8")
        self.md2.write_text("![b](figs/b.png)\n", encoding="utf-8")
        report = lint.lint_paths([self.md1, self.md2], self.figs, scope="full")
        self.assertFalse(report["ok"])
        self.assertEqual(report["errors"], 1)
        global_report = report["files"][2]
        self.assertEqual(global_report["file"], str(self.figs))
        self.assertEqual(global_report["errors"][0]["message"], "image file not referenced in md: orphan.png")
        self.assertEqual(report["files"][0]["errors"], [])
        self.assertEqual(report["files"][1]["errors"], [])

    def test_ambiguous_implicit_dirs_are_blocked(self):
        for name in ("a", "b"):
            (self.root / name / "figs").mkdir(parents=True)
        first = self.root / "a" / "first.md"
        second = self.root / "b" / "second.md"
        first.write_text("# A\n", encoding="utf-8")
        second.write_text("# B\n", encoding="utf-8")
        with self.assertRaises(lint.LintConfigError) as caught:
            lint.lint_paths([first, second], None, scope="single")
        self.assertEqual(caught.exception.code, "E0_AMBIGUOUS_FIGS_DIR")
        code, payload = run_main(lint.main, [str(first), str(second), "--scope", "single"])
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"], "E0_AMBIGUOUS_FIGS_DIR")
        self.assertIn("pass --figs-dir explicitly", payload["message"])

    def test_explicit_global_figs_dir_resolves_cross_directory_inputs(self):
        shared = self.root / "shared"
        self.touch(shared / "only.png")
        dir_a = self.root / "a"
        dir_b = self.root / "b"
        dir_a.mkdir()
        dir_b.mkdir()
        first = dir_a / "first.md"
        second = dir_b / "second.md"
        first.write_text("![only](../shared/only.png)\n", encoding="utf-8")
        second.write_text("# B\n", encoding="utf-8")
        report = lint.lint_paths([first, second], shared, scope="single")
        self.assertTrue(report["ok"], report)

    def test_glob_and_scope_single_cli(self):
        self.touch(self.figs / "a.png")
        self.touch(self.figs / "orphan.png")
        self.md1.write_text("![a](figs/a.png)\n", encoding="utf-8")
        code, payload = run_main(lint.main, [
            str(self.root / "*.md"), "--figs-dir", str(self.figs), "--scope", "single",
        ])
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["scope"], "single")
        self.assertEqual(len(payload["infos"]), 1)
        self.assertEqual(payload["files"][0]["errors"], [])


class FigureArchiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.figs = self.root / "figs"
        self.figs.mkdir()
        self.md = self.root / "lesson.md"

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, path: Path, data: bytes):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def test_archive_moves_unreferenced_images_and_writes_lists(self):
        self.put(self.figs / "used.png", b"used")
        self.put(self.figs / "orphan.jpg", b"orphan")
        self.put(self.figs / "notes.txt", b"not an image")
        self.md.write_text("![used](figs/used.png)\n", encoding="utf-8")
        result = fig_audit.archive_unreferenced_figs([self.md], self.figs)
        self.assertTrue(result["ok"], result)
        self.assertIsNone(result["abortedReason"])
        self.assertEqual(result["referencedCount"], 1)
        self.assertEqual(result["actualCount"], 2)
        self.assertEqual(result["unusedCount"], 1)
        self.assertTrue((self.figs / "used.png").is_file())
        self.assertTrue((self.figs / "notes.txt").is_file())
        self.assertFalse((self.figs / "orphan.jpg").exists())
        archive = self.root / "_work" / "figs-unref"
        self.assertEqual(result["archiveDir"], str(archive))
        self.assertEqual((archive / "orphan.jpg").read_bytes(), b"orphan")
        self.assertEqual((archive / "unused.txt").read_text(encoding="utf-8"), "orphan.jpg\n")
        self.assertEqual((archive / "missing.txt").read_text(encoding="utf-8"), "")
        self.assertEqual((archive / "external.txt").read_text(encoding="utf-8"), "")
        self.assertEqual(result["moved"], [{
            "from": "figs/orphan.jpg",
            "to": "_work/figs-unref/orphan.jpg",
            "renamed": False,
        }])
        self.assertEqual(result["skippedDuplicates"], [])
        self.assertEqual(result["missing"], [])
        self.assertEqual(result["externalRefs"], [])

    def test_multiple_markdown_sources_use_union_for_keep(self):
        other = self.root / "lesson_02.md"
        self.put(self.figs / "a.png", b"a")
        self.put(self.figs / "b.png", b"b")
        self.put(self.figs / "c.png", b"c")
        self.md.write_text("![a](figs/a.png)\n", encoding="utf-8")
        other.write_text("![b](figs/b.png)\n", encoding="utf-8")
        result = fig_audit.archive_unreferenced_figs([self.md, other], self.figs)
        self.assertTrue(result["ok"])
        self.assertEqual(result["unused"], ["c.png"])
        self.assertTrue((self.figs / "a.png").is_file())
        self.assertTrue((self.figs / "b.png").is_file())
        self.assertFalse((self.figs / "c.png").exists())

    def test_remote_refs_are_ignored(self):
        self.put(self.figs / "a.png", b"a")
        other = self.root / "lesson_02.md"
        self.md.write_text(
            "![a](figs/a.png)\n![http](https://example.com/a.png)\n![data](data:image/png;base64,AAAA)\n",
            encoding="utf-8",
        )
        other.write_text("# no refs\n", encoding="utf-8")
        result = fig_audit.archive_unreferenced_figs([self.md, other], self.figs)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["missing"], [])
        self.assertEqual(result["externalRefs"], [])
        self.assertEqual(result["moved"], [])

    def test_missing_reference_aborts_all_physical_moves_and_writes_lists(self):
        self.put(self.figs / "a.png", b"a")
        self.put(self.figs / "orphan.png", b"orphan")
        self.md.write_text("# T\n\n![used](figs/a.png)\n![gone](figs/missing.png)\n", encoding="utf-8")
        result = fig_audit.archive_unreferenced_figs([self.md], self.figs)
        self.assertFalse(result["ok"])
        self.assertEqual(result["abortedReason"], "MISSING_OR_EXTERNAL_REFS_DETECTED")
        self.assertEqual(result["moved"], [])
        self.assertEqual(result["skippedDuplicates"], [])
        self.assertEqual(result["missing"], [{
            "file": str(self.md),
            "line": 4,
            "ref": "figs/missing.png",
        }])
        self.assertEqual(result["externalRefs"], [])
        self.assertTrue((self.figs / "orphan.png").is_file())
        archive = self.root / "_work" / "figs-unref"
        self.assertEqual((archive / "missing.txt").read_text(encoding="utf-8"),
                         f"[MISSING] {self.md.name}:4 -> figs/missing.png\n")
        self.assertEqual((archive / "unused.txt").read_text(encoding="utf-8"), "orphan.png\n")
        self.assertEqual((archive / "external.txt").read_text(encoding="utf-8"), "")

    def test_external_reference_is_not_treated_as_missing_and_blocks_moves(self):
        shared = self.root / "shared"
        self.put(shared / "diagram.png", b"shared")
        self.put(self.figs / "orphan.png", b"orphan")
        self.md.write_text("# T\n\n![outside](../shared/diagram.png)\n", encoding="utf-8")
        result = fig_audit.archive_unreferenced_figs([self.md], self.figs)
        self.assertFalse(result["ok"])
        self.assertEqual(result["missing"], [])
        self.assertEqual(result["externalRefs"], [{
            "file": str(self.md),
            "line": 3,
            "ref": "../shared/diagram.png",
        }])
        self.assertEqual(result["moved"], [])
        self.assertTrue((self.figs / "orphan.png").is_file())
        archive = self.root / "_work" / "figs-unref"
        self.assertEqual((archive / "missing.txt").read_text(encoding="utf-8"), "")
        self.assertEqual((archive / "external.txt").read_text(encoding="utf-8"),
                         f"[EXTERNAL] {self.md.name}:3 -> ../shared/diagram.png\n")

    def test_reference_outside_figs_blocked_even_if_it_exists_beside_md(self):
        self.put(self.root / "beside.png", b"beside")
        self.put(self.figs / "orphan.png", b"orphan")
        self.md.write_text("![beside](beside.png)\n", encoding="utf-8")
        result = fig_audit.archive_unreferenced_figs([self.md], self.figs)
        self.assertFalse(result["ok"])
        self.assertEqual(len(result["externalRefs"]), 1)
        self.assertTrue((self.figs / "orphan.png").is_file())

    def test_same_name_same_content_deduplicates_source_only(self):
        archive = self.root / "_work" / "figs-unref"
        self.put(self.figs / "a.png", b"a")
        self.put(self.figs / "dup.png", b"same")
        self.put(archive / "dup.png", b"same")
        self.md.write_text("![a](figs/a.png)\n", encoding="utf-8")
        result = fig_audit.archive_unreferenced_figs([self.md], self.figs)
        self.assertTrue(result["ok"], result)
        self.assertFalse((self.figs / "dup.png").exists())
        self.assertEqual((archive / "dup.png").read_bytes(), b"same")
        self.assertEqual(result["moved"], [])
        self.assertEqual(len(result["skippedDuplicates"]), 1)
        item = result["skippedDuplicates"][0]
        self.assertEqual(item["file"], "figs/dup.png")
        self.assertEqual(item["from"], "figs/dup.png")
        self.assertEqual(item["existingArchive"], "_work/figs-unref/dup.png")
        self.assertEqual(item["sha256"], hashlib.sha256(b"same").hexdigest())

    def test_same_name_different_content_renames_and_preserves_both(self):
        archive = self.root / "_work" / "figs-unref"
        self.put(self.figs / "a.png", b"a")
        self.put(self.figs / "dup.png", b"new-content")
        self.put(archive / "dup.png", b"old-content")
        self.md.write_text("![a](figs/a.png)\n", encoding="utf-8")
        result = fig_audit.archive_unreferenced_figs([self.md], self.figs)
        self.assertTrue(result["ok"], result)
        self.assertFalse((self.figs / "dup.png").exists())
        self.assertEqual((archive / "dup.png").read_bytes(), b"old-content")
        self.assertEqual(len(result["moved"]), 1)
        moved = result["moved"][0]
        self.assertTrue(moved["renamed"])
        self.assertEqual(moved["from"], "figs/dup.png")
        self.assertRegex(moved["to"], r"^_work/figs-unref/dup__dup\d{8}_\d{6}(?:_\d+)?\.png$")
        target = self.root / moved["to"]
        self.assertTrue(target.is_file())
        self.assertEqual(target.read_bytes(), b"new-content")

    def test_explicit_archive_dir_and_nested_relative_path(self):
        custom = self.root / "custom-archive"
        self.put(self.figs / "a.png", b"a")
        self.put(self.figs / "sub" / "orphan.png", b"nested")
        self.md.write_text("![a](figs/a.png)\n", encoding="utf-8")
        result = fig_audit.archive_unreferenced_figs([self.md], self.figs, custom)
        self.assertTrue(result["ok"])
        self.assertEqual(result["archiveDir"], str(custom))
        self.assertEqual((custom / "sub" / "orphan.png").read_bytes(), b"nested")
        self.assertFalse((self.figs / "sub" / "orphan.png").exists())
        self.assertEqual(result["unused"], ["sub/orphan.png"])

    def test_archive_dir_inside_figs_is_rejected(self):
        self.md.write_text("# no refs\n", encoding="utf-8")
        with self.assertRaises(fig_audit.FigureAuditConfigError) as caught:
            fig_audit.archive_unreferenced_figs([self.md], self.figs, self.figs / "archive")
        self.assertEqual(caught.exception.code, "E0_ARCHIVE_INSIDE_FIGS")

    def test_python_cli_exit_codes_and_json(self):
        self.put(self.figs / "a.png", b"a")
        self.put(self.figs / "orphan.png", b"orphan")
        self.md.write_text("![a](figs/a.png)\n", encoding="utf-8")
        code, payload = run_main(fig_audit.main, [
            str(self.md), "--figs-dir", str(self.figs), "--json",
        ])
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["unusedCount"], 1)

        self.md.write_text("![a](figs/a.png)\n![m](figs/missing.png)\n", encoding="utf-8")
        code, payload = run_main(fig_audit.main, [
            str(self.md), "--figs-dir", str(self.figs), "--json",
        ])
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["abortedReason"], "MISSING_OR_EXTERNAL_REFS_DETECTED")


if __name__ == "__main__":
    unittest.main()
