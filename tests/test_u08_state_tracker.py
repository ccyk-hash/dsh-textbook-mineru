#!/usr/bin/env python3
"""U-08 state_tracker contract tests (stdlib only)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_ROOT / "python"))
from textbook_mineru import state_tracker  # noqa: E402


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONPATH": str(PLUGIN_ROOT / "python")}
    return subprocess.run(
        [sys.executable, "-m", "textbook_mineru.state_tracker", *args],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


class StateTrackerTests(unittest.TestCase):
    def test_init_update_skip_validate_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "_work" / "state.json"
            state = state_tracker.init_state(path, "第7章 酶动力学", 2)
            self.assertEqual(
                {"chapter", "updatedAt", "gates", "batches", "skippedItems", "deliverables"}
                - set(state),
                set(),
            )
            self.assertEqual([b["id"] for b in state["batches"]], [1, 2])
            self.assertTrue(path.is_file())

            state = state_tracker.update_batch(
                path, 1, "done", file="第7章_批次1.md", lint_ok=True
            )
            first = state["batches"][0]
            self.assertEqual(first["status"], "done")
            self.assertEqual(first["file"], "第7章_批次1.md")
            self.assertTrue(first["lintOk"])
            self.assertEqual(state["batches"][1]["status"], "pending")
            self.assertEqual(state["gates"]["source"], "in_progress")
            self.assertEqual(state["gates"]["batch_lint"], "in_progress")

            state = state_tracker.skip_item(
                path, "batch_docx_build", "已与用户确认仅交付全章合集"
            )
            self.assertEqual(
                state["skippedItems"][0]["item"], "batch_docx_build"
            )
            self.assertEqual(
                state["skippedItems"][0]["reason"], "已与用户确认仅交付全章合集"
            )
            self.assertEqual(state_tracker.validate_state(state_tracker.load_state(path)), [])
            self.assertEqual(list(path.parent.glob("*.tmp")), [])

    def test_unknown_fields_preserved_and_deep_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            state_tracker.init_state(path, "第7章", 1)
            data = json.loads(path.read_text(encoding="utf-8"))
            data["custom"] = {"keep": "yes"}
            data["auditStatus"] = {"sSub_empty_base": 0, "missing_glyph_box": 2}
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            updated = state_tracker.update_batch(path, 1, "done", file="batch1.md")
            self.assertEqual(updated["custom"], {"keep": "yes"})
            self.assertEqual(updated["auditStatus"]["missing_glyph_box"], 2)
            self.assertEqual(updated["custom"], state_tracker.load_state(path)["custom"])

    def test_rejects_done_without_file_and_invalid_skip_reason(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            state_tracker.init_state(path, "第7章", 1)
            before = path.read_bytes()
            with self.assertRaises(state_tracker.StateError):
                state_tracker.update_batch(path, 1, "done")
            self.assertEqual(path.read_bytes(), before)
            with self.assertRaises(state_tracker.StateError):
                state_tracker.update_batch(path, 9, "done", file="missing.md")
            with self.assertRaises(state_tracker.StateError):
                state_tracker.skip_item(path, "batch_docx_build", "")
            self.assertEqual(path.read_bytes(), before)

    def test_validation_detects_missing_keys_and_incomplete_batches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            state = state_tracker.init_state(path, "第7章", 2)
            self.assertTrue(state_tracker.validate_state({}))
            broken = dict(state)
            del broken["gates"]
            self.assertTrue(any("gates" in e for e in state_tracker.validate_state(broken)))
            broken = json.loads(json.dumps(state))
            broken["batches"].pop()
            self.assertTrue(any("批次数不完整" in e for e in state_tracker.validate_state(broken)))
            broken = json.loads(json.dumps(state))
            broken["skippedItems"].append({"item": "x", "reason": " "})
            self.assertTrue(any("reason" in e for e in state_tracker.validate_state(broken)))

    def test_reinit_same_chapter_preserves_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            state_tracker.init_state(path, "第7章", 1)
            state_tracker.update_batch(path, 1, "done", file="batch1.md", lint_ok=True)
            state_tracker.skip_item(path, "batch_docx_build", "confirmed")
            again = state_tracker.init_state(path, "第7章", 1)
            self.assertEqual(again["batches"][0]["status"], "done")
            self.assertTrue(again["batches"][0]["lintOk"])
            self.assertEqual(len(again["skippedItems"]), 1)
            with self.assertRaises(state_tracker.StateError):
                state_tracker.init_state(path, "第8章", 1)

    def test_cli_json_flow_and_validation_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "state.json")
            p = run_cli(path, "--init", "--chapter", "第7章", "--total-batches", "1", "--json")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertTrue(json.loads(p.stdout)["ok"])
            p = run_cli(
                path,
                "--update-batch",
                "1",
                "--status",
                "done",
                "--file",
                "第7章_批次5.md",
                "--lint-ok",
                "--json",
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            payload = json.loads(p.stdout)
            self.assertEqual(payload["summary"]["batchesDone"], 1)
            p = run_cli(
                path,
                "--skip-item",
                "batch_docx_build",
                "--reason",
                "已与用户确认仅交付全章合集",
                "--json",
            )
            self.assertEqual(p.returncode, 0)
            self.assertEqual(json.loads(p.stdout)["summary"]["skippedItems"], 1)
            p = run_cli(path, "--validate", "--json")
            self.assertEqual(p.returncode, 0, p.stderr)
            payload = json.loads(p.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["errors"], [])
            self.assertEqual(payload["action"], "validate")

            bad = Path(tmp) / "bad.json"
            bad.write_text('{"chapter": "x"}', encoding="utf-8")
            p = run_cli(str(bad), "--validate", "--json")
            self.assertEqual(p.returncode, 1)
            payload = json.loads(p.stdout)
            self.assertFalse(payload["ok"])
            self.assertTrue(payload["errors"])

    def test_package_lazy_export(self) -> None:
        from textbook_mineru import state_tracker as exported
        self.assertIs(exported, state_tracker)


if __name__ == "__main__":
    unittest.main()
