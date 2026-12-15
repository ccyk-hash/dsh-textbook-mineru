#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Stage-1 regression tests for md_hard_lint.py (U-01 images, U-03 subscripts)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PYTHON_DIR = Path(__file__).resolve().parents[1] / "python"
sys.path.insert(0, str(PYTHON_DIR))

import md_hard_lint as lint  # noqa: E402


RULE_W12 = "W12_UNSUPPORTED_SUB_SUP"


class ImageScannerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.figs = self.root / "figs"
        self.figs.mkdir()
        self.md_path = self.root / "note.md"

    def tearDown(self):
        self.tmp.cleanup()

    def make_figure(self, name: str) -> None:
        (self.figs / name).write_bytes(b"fixture")

    def test_nested_alt_exact_dod_example_has_no_error(self):
        self.make_figure("fig7-15B.jpg")
        text = "![图 7-15 B. 1/v0 对 1/[B] 作图](figs/fig7-15B.jpg)\n"
        images = lint.extract_markdown_images(text)
        self.assertEqual(
            images,
            [("图 7-15 B. 1/v0 对 1/[B] 作图", "figs/fig7-15B.jpg", 1)],
        )
        errs, _warns = lint.lint_text(text, self.md_path, self.figs)
        self.assertEqual(errs, [])

    def test_alt_supports_multiple_nested_bracket_levels(self):
        self.make_figure("deep.png")
        text = "说明\n![图 A [B [C [D]]] 镜像](figs/deep.png)\n"
        self.assertEqual(
            lint.extract_markdown_images(text),
            [("图 A [B [C [D]]] 镜像", "figs/deep.png", 2)],
        )
        errs, _ = lint.lint_text(text, self.md_path, self.figs)
        self.assertEqual(errs, [])

    def test_escaped_brackets_and_code_inside_alt_are_balanced(self):
        self.make_figure("ok.png")
        text = (
            r"![a \[b\] [c] `[d]` [e]](figs/ok.png)" + "\n"
        )
        images = lint.extract_markdown_images(text)
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0][1], "figs/ok.png")
        self.assertEqual(images[0][2], 1)

    def test_title_angle_destination_and_balanced_parentheses(self):
        self.make_figure("my fig (1).png")
        self.make_figure("fig(2).png")
        text = (
            '![带 [嵌套] 的图](<figs/my fig (1).png> "题注 (含括号)")' + "\n"
            "![第二张](figs/fig(2).png 'title with )')\n"
        )
        self.assertEqual(
            lint.extract_markdown_images(text),
            [
                ("带 [嵌套] 的图", "figs/my fig (1).png", 1),
                ("第二张", "figs/fig(2).png", 2),
            ],
        )
        errs, _ = lint.lint_text(text, self.md_path, self.figs)
        self.assertEqual(errs, [])

    def test_fenced_blocks_are_skipped_for_both_fence_markers(self):
        self.make_figure("real.png")
        text = "\n".join(
            [
                "![真图 [A]](figs/real.png)",
                "```md",
                "![假图 [B]](figs/in-fence-missing.png)",
                "```",
                "~~~markdown",
                "![假图 [C]](figs/in-tilde-missing.png)",
                "~~~",
                "",
            ]
        )
        self.assertEqual(
            lint.extract_markdown_images(text),
            [("真图 [A]", "figs/real.png", 1)],
        )
        errs, _ = lint.lint_text(text, self.md_path, self.figs)
        self.assertEqual(errs, [])

    def test_longer_fence_requires_matching_closer(self):
        self.make_figure("real.png")
        text = "\n".join(
            [
                "````md",
                "```",
                "![在四反引号围栏内 [A]](figs/not-real.png)",
                "````",
                "![真图 [B]](figs/real.png)",
                "",
            ]
        )
        self.assertEqual(
            lint.extract_markdown_images(text),
            [("真图 [B]", "figs/real.png", 5)],
        )

    def test_inline_code_with_backtick_runs_is_skipped(self):
        self.make_figure("real.png")
        text = "\n".join(
            [
                "`![单反引号 [A]](figs/no1.png)`",
                "``含 ` 单个反引号 ![双反引号 [B]](figs/no2.png)``",
                "![真图 [C]](figs/real.png)",
                "",
            ]
        )
        self.assertEqual(
            lint.extract_markdown_images(text),
            [("真图 [C]", "figs/real.png", 3)],
        )
        errs, _ = lint.lint_text(text, self.md_path, self.figs)
        self.assertEqual(errs, [])

    def test_escaped_image_is_ignored_and_unclosed_alt_does_not_crash(self):
        self.make_figure("real.png")
        text = (
            r"\![转义 [A]](figs/not-real.png)" + "\n"
            "![未闭合 [B](figs/not-real.png)\n"
            "![真图 [C]](figs/real.png)\n"
        )
        self.assertEqual(
            lint.extract_markdown_images(text),
            [("真图 [C]", "figs/real.png", 3)],
        )

    def test_unreferenced_and_missing_figures_still_reported(self):
        self.make_figure("shown.png")
        self.make_figure("unused.png")
        text = "![展示 [A]](figs/shown.png)\n![缺失 [B]](figs/missing.png)\n"
        errs, _ = lint.lint_text(text, self.md_path, self.figs)
        rules = [entry["rule"] for entry in errs]
        self.assertIn("E8_IMAGE_MISSING", rules)
        self.assertIn("E8_IMAGE_UNREFERENCED", rules)


class SubscriptWarningTests(unittest.TestCase):
    def lint(self, text: str):
        return lint.lint_text(text, Path("sample.md"))

    def warnings(self, text: str):
        return self.lint(text)[1]

    def test_tilde_subscripts_emit_w12_with_location_and_advice(self):
        text = "第一行\n化学式 H~2~O 与速率常数 k~−1~。\n"
        _errs, warns = self.lint(text)
        self.assertEqual([w["rule"] for w in warns], [RULE_W12, RULE_W12])
        self.assertIn("第 2 行", warns[0]["message"])
        self.assertIn("'~2~'", warns[0]["message"])
        self.assertIn("~sub~", warns[0]["message"])
        self.assertIn(r"$\mathrm{H_2O}$", warns[0]["message"])
        self.assertIn(r"$k_{-1}$", warns[0]["message"])
        self.assertIn("'~−1~'", warns[1]["message"])

    def test_supported_subscript_characters_and_length_limit(self):
        text = (
            "x~n~ x~n+1~ x~a-b~ x~a/b~ x~−1~ x~2~O\n"
            "x~1234567890~ x~12345678901~ x~~ x~带中文~\n"
        )
        warns = self.warnings(text)
        tokens = [w["message"].split("'")[1] for w in warns]
        self.assertEqual(
            tokens,
            [
                "~n~",
                "~n+1~",
                "~a-b~",
                "~a/b~",
                "~−1~",
                "~2~",
                "~1234567890~",
            ],
        )

    def test_numeric_ranges_do_not_warn(self):
        for text in (
            "温度范围 10~20 ℃，压强范围 2~3 kPa。",
            "连续区间 10~20~30 是数值范围。",
            "范围 10~20~30~40 与 1~2~3。",
        ):
            with self.subTest(text=text):
                self.assertEqual(self.warnings(text), [])

    def test_warning_is_visible_in_ordinary_prose(self):
        warns = self.warnings("化学式 H~2~O 应写在正文中。")
        self.assertEqual(len(warns), 1)
        self.assertEqual(warns[0]["rule"], RULE_W12)

    def test_inline_and_fenced_code_are_excluded(self):
        text = "\n".join(
            [
                "正文 `H~2~O` 与 ``k~−1~ 和 `H~2~O` ``。",
                "```text",
                "H~2~O k~−1~ fenced",
                "```",
                "~~~rx",
                "H~2~O k~−1~ tilde-fenced",
                "~~~",
            ]
        )
        self.assertEqual(self.warnings(text), [])

    def test_inline_and_display_math_are_excluded(self):
        text = "\n".join(
            [
                r"行内 $H_2O$、$\mathrm{H~2~O}$、$k_{-1}$。",
                r"同一行公式 $$x~m~ + k~−1~$$ 后面正文没有写法。",
                "$$",
                "H~2~O + k~−1~",
                "$$",
                "正文 $a$ 中间 H~2~O 后面 $b$。",
            ]
        )
        warns = self.warnings(text)
        self.assertEqual(len(warns), 1)
        self.assertIn("第 6 行", warns[0]["message"])
        self.assertIn("'~2~'", warns[0]["message"])

    def test_unclosed_code_fence_hides_remaining_prose(self):
        text = "正文 H~2~O\n```\n代码 H~2~O\n"
        warns = self.warnings(text)
        self.assertEqual(len(warns), 1)
        self.assertIn("第 1 行", warns[0]["message"])

    def test_warning_only_report_keeps_ok_true_and_cli_utf8_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "warn.md"
            path.write_text("化学式 H~2~O 与 k~−1~。\n", encoding="utf-8")
            env = os.environ.copy()
            env.pop("PYTHONIOENCODING", None)
            env.pop("PYTHONUTF8", None)
            proc = subprocess.run(
                [sys.executable, str(PYTHON_DIR / "md_hard_lint.py"), str(path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            report = json.loads(proc.stdout.decode("utf-8"))
            self.assertTrue(report["ok"])
            self.assertEqual(report["errors"], 0)
            self.assertEqual(report["warnings"], 2)
            self.assertEqual(report["files"][0]["warnings"][0]["rule"], RULE_W12)


class RegressionTests(unittest.TestCase):
    def test_existing_ordered_list_math_warning_is_unchanged(self):
        text = "1. 第一步\n$$x=1$$\n"
        _errs, warns = lint.lint_text(text, Path("sample.md"))
        self.assertIn("W10_LIST_MATH_BREAK", [w["rule"] for w in warns])

    def test_existing_heading_and_placeholder_rules_are_unchanged(self):
        errs, _warns = lint.lint_text("# 标题 $x$\n[TBD]\n", Path("sample.md"))
        rules = {e["rule"] for e in errs}
        self.assertIn("E5_HEADING_MATH", rules)
        self.assertIn("E9_PLACEHOLDER", rules)

    def test_tilde_fences_are_classified_as_code(self):
        segs = lint.split_math_and_code("a\n~~~\nx~2~\n~~~\nb")
        self.assertEqual([s[0] for s in segs], ["text", "code", "text"])
        self.assertEqual(segs[1][2], "x~2~")


if __name__ == "__main__":
    unittest.main()
