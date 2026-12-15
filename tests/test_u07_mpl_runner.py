#!/usr/bin/env python3
"""U-07 core routing / hook contract tests (stdlib only; no real pip installs)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_ROOT / "python"))
from textbook_mineru import mpl_runner  # noqa: E402


class RoutingTests(unittest.TestCase):
    def test_core_import_does_not_import_matplotlib(self) -> None:
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from textbook_mineru import mpl_runner; "
                "print('matplotlib' in sys.modules)",
            ],
            env={**os.environ, "PYTHONPATH": str(PLUGIN_ROOT / "python")},
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(proc.stdout.strip(), "False")

    def test_missing_explicit_interpreter_is_strict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = str(Path(tmp) / "missing-python.exe")
            with mock.patch.dict(os.environ, {"TB_MPL_PYTHON": ""}):
                with mock.patch.object(mpl_runner, "_candidate_pythons") as candidates:
                    with self.assertRaises(FileNotFoundError):
                        mpl_runner.resolve_mpl_python(python_bin=missing, auto_install=False)
                    candidates.assert_not_called()

    def test_env_python_lock_is_strict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = str(Path(tmp) / "missing-env-python.exe")
            with mock.patch.dict(os.environ, {"TB_MPL_PYTHON": missing}):
                with self.assertRaises(FileNotFoundError):
                    mpl_runner.resolve_mpl_python(auto_install=False)

    def test_explicit_target_installs_offline_first(self) -> None:
        target = "C:/chosen/python.exe"
        with mock.patch.object(mpl_runner, "_require_python", return_value=target), \
             mock.patch.object(mpl_runner, "_wheel_abi_tags", return_value={"cp314"}), \
             mock.patch.object(mpl_runner, "_probe_matplotlib", side_effect=[None, "3.11.2"]), \
             mock.patch.object(mpl_runner, "_install_offline", return_value=(True, "")) as offline, \
             mock.patch.object(mpl_runner, "_install_mirror") as mirror:
            result = mpl_runner._resolve_mpl_python_info(python_bin=target, auto_install=True)
        self.assertEqual(result, (target, "3.11.2", "installed_offline"))
        offline.assert_called_once()
        self.assertEqual(offline.call_args.args[0], target)
        mirror.assert_not_called()

    def test_explicit_target_falls_back_to_mirror(self) -> None:
        target = "C:/chosen/python.exe"
        with mock.patch.object(mpl_runner, "_require_python", return_value=target), \
             mock.patch.object(mpl_runner, "_wheel_abi_tags", return_value={"cp314"}), \
             mock.patch.object(mpl_runner, "_probe_matplotlib", side_effect=[None, "3.11.2"]), \
             mock.patch.object(mpl_runner, "_install_offline", return_value=(False, "abi mismatch")) as offline, \
             mock.patch.object(mpl_runner, "_install_mirror", return_value=(True, "")) as mirror:
            result = mpl_runner._resolve_mpl_python_info(python_bin=target, auto_install=True)
        self.assertEqual(result, (target, "3.11.2", "installed_mirror"))
        self.assertEqual(offline.call_args.args[0], target)
        self.assertEqual(mirror.call_args.args[0], target)

    def test_default_offline_only_first_abi_match(self) -> None:
        candidates = ["C:/sysA/python.exe", "C:/sysB/python.exe", "C:/Users/x/.dsh/dsh-runtimes/rt/python.exe"]
        abis = {candidates[0]: "cp312", candidates[1]: "cp314", candidates[2]: "cp314"}
        with mock.patch.object(mpl_runner, "_candidate_pythons", return_value=candidates), \
             mock.patch.object(mpl_runner, "_probe_matplotlib", side_effect=[None, None, None, "3.11.2"]), \
             mock.patch.object(mpl_runner, "_wheel_abi_tags", return_value={"cp314"}), \
             mock.patch.object(mpl_runner, "_candidate_abi", side_effect=lambda p: abis[p]), \
             mock.patch.object(mpl_runner, "_install_offline", return_value=(True, "")) as offline, \
             mock.patch.object(mpl_runner, "_install_mirror") as mirror:
            result = mpl_runner._resolve_mpl_python_info(auto_install=True)
        self.assertEqual(result, (candidates[1], "3.11.2", "installed_offline"))
        offline.assert_called_once()
        self.assertEqual(offline.call_args.args[0], candidates[1])
        mirror.assert_not_called()

    def test_default_online_skips_dsh_embedded_runtime(self) -> None:
        candidates = ["C:/sysA/python.exe", "C:/Users/x/.dsh/dsh-runtimes/rt/python.exe"]
        with mock.patch.object(mpl_runner, "_candidate_pythons", return_value=candidates), \
             mock.patch.object(mpl_runner, "_probe_matplotlib", side_effect=[None, None, "3.11.2"]), \
             mock.patch.object(mpl_runner, "_wheel_abi_tags", return_value=set()), \
             mock.patch.object(mpl_runner, "_install_offline") as offline, \
             mock.patch.object(mpl_runner, "_install_mirror", return_value=(True, "")) as mirror:
            result = mpl_runner._resolve_mpl_python_info(auto_install=True)
        self.assertEqual(result, (candidates[0], "3.11.2", "installed_mirror"))
        offline.assert_not_called()
        self.assertEqual(mirror.call_args.args[0], candidates[0])

    def test_only_embedded_runtime_falls_back_to_sys_executable(self) -> None:
        embedded = sys.executable
        with mock.patch.object(mpl_runner, "_candidate_pythons", return_value=[embedded]), \
             mock.patch.object(mpl_runner, "_probe_matplotlib", side_effect=[None, "3.11.2"]), \
             mock.patch.object(mpl_runner, "_wheel_abi_tags", return_value=set()), \
             mock.patch.object(mpl_runner, "_install_mirror", return_value=(True, "")) as mirror:
            result = mpl_runner._resolve_mpl_python_info(auto_install=True)
        self.assertEqual(result[0], embedded)
        self.assertEqual(result[2], "installed_mirror")
        mirror.assert_called_once()

    def test_no_auto_install_is_honored(self) -> None:
        with mock.patch.object(mpl_runner, "_candidate_pythons", return_value=["C:/sysA/python.exe"]), \
             mock.patch.object(mpl_runner, "_probe_matplotlib", return_value=None):
            with self.assertRaises(RuntimeError):
                mpl_runner._resolve_mpl_python_info(auto_install=False)


class SiteHookTests(unittest.TestCase):
    def test_script_sees_header_and_original_path_argv_file(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows CJK header test")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            original_site = tmp_path / "orig_site"
            original_site.mkdir()
            (original_site / "sitecustomize.py").write_text(
                "import os\nos.environ['TB_U07_CHAINED_SITECUSTOMIZE'] = 'yes'\n",
                encoding="utf-8",
            )
            out_file = tmp_path / "out.json"
            script = tmp_path / "probe_script.py"
            script.write_text(
                "\n".join(
                    [
                        "import json, os, sys",
                        "from matplotlib import rcParams",
                        "payload = {",
                        "  'file': __file__,",
                        "  'argv': sys.argv,",
                        "  'name': __name__,",
                        "  'fonts': list(rcParams['font.sans-serif']),",
                        "  'minus': rcParams['axes.unicode_minus'],",
                        "  'chained': os.environ.get('TB_U07_CHAINED_SITECUSTOMIZE'),",
                        "}",
                        "open(sys.argv[1], 'w', encoding='utf-8').write(json.dumps(payload))",
                    ]
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"PYTHONPATH": str(original_site)}):
                proc = mpl_runner.run_mpl_script(
                    str(script),
                    args=[str(out_file)],
                    python_bin=sys.executable,
                )
            self.assertEqual(proc.returncode, 0)
            payload = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertEqual(Path(payload["file"]).resolve(), script.resolve())
            self.assertEqual(payload["argv"][1], str(out_file))
            self.assertEqual(payload["name"], "__main__")
            self.assertEqual(
                payload["fonts"],
                ["Microsoft YaHei", "SimHei", "SimSun", "Noto Sans CJK SC"],
            )
            self.assertFalse(payload["minus"])
            self.assertEqual(payload["chained"], "yes")

    def test_cli_json_shapes(self) -> None:
        env = {**os.environ, "PYTHONPATH": str(PLUGIN_ROOT / "python")}
        ok = subprocess.run(
            [sys.executable, "-m", "textbook_mineru.mpl_runner", "--resolve-only", "--json"],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if ok.returncode == 0:
            data = json.loads(ok.stdout)
            self.assertEqual(set(data), {"ok", "python", "mplVersion", "source"})
            self.assertTrue(data["ok"])
            self.assertIn(data["source"], {"resolved", "installed_offline", "installed_mirror"})
        else:
            data = json.loads(ok.stdout)
            self.assertEqual(set(data), {"ok", "python", "mplVersion", "error"})
            self.assertFalse(data["ok"])
        with tempfile.TemporaryDirectory() as tmp:
            missing = str(Path(tmp) / "missing.exe")
            bad = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "textbook_mineru.mpl_runner",
                    "--resolve-only",
                    "--json",
                    "--python-bin",
                    missing,
                ],
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
        self.assertEqual(bad.returncode, 1)
        payload = json.loads(bad.stdout)
        self.assertEqual(
            set(payload),
            {"ok", "python", "mplVersion", "error"},
        )
        self.assertFalse(payload["ok"])
        self.assertIsNone(payload["python"])
        self.assertIsNone(payload["mplVersion"])
        self.assertTrue(payload["error"].startswith("FileNotFoundError:"))

    def test_cli_passthrough_exit_code_and_args(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "exit_probe.py"
            script.write_text(
                "import sys, json\nfrom pathlib import Path\n"
                "Path(sys.argv[1]).write_text(json.dumps(sys.argv[2:]), encoding='utf-8')\n"
                "raise SystemExit(7)\n",
                encoding="utf-8",
            )
            out = Path(tmp) / "argv.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "textbook_mineru.mpl_runner",
                    str(script),
                    "--python-bin",
                    sys.executable,
                    "--",
                    str(out),
                    "--target-option",
                    "中文",
                ],
                env={**os.environ, "PYTHONPATH": str(PLUGIN_ROOT / "python")},
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(proc.returncode, 7, proc.stderr)
            self.assertEqual(json.loads(out.read_text(encoding="utf-8")), ["--target-option", "中文"])


if __name__ == "__main__":
    unittest.main()
