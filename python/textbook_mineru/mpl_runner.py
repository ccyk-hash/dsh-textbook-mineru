"""Matplotlib / 中文字体解释器路由与受控绘图启动器。

本模块只依赖标准库，顶层绝不导入 matplotlib，因此没有 matplotlib 的
DSH 内置 Python 也能安全导入并把绘图脚本路由到合适的解释器。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

TENCENT_MIRROR = "https://mirrors.cloud.tencent.com/pypi/simple/"
TENCENT_HOST = "mirrors.cloud.tencent.com"

# 最终裁定版：同时检查 Windows 中文字体文件和配置 rcParams。
# 只在目标绘图子进程启动时生效，绝不在本模块顶层 import matplotlib。
MPL_CN_HEADER = r'''import os
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

if os.name == "nt":
    _WIN_FONTS = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
    _FONT_FILES = ["msyh.ttc", "simhei.ttf", "simsun.ttc"]
    if not any(os.path.isfile(os.path.join(_WIN_FONTS, f)) for f in _FONT_FILES):
        raise RuntimeError(f"Missing CJK font files in {_WIN_FONTS}: {_FONT_FILES}")

plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "SimSun", "Noto Sans CJK SC"]
plt.rcParams["axes.unicode_minus"] = False
'''

_SITECUSTOMIZE_CHAIN = r'''
def _mpl_load_original_sitecustomize():
    """Chain a pre-existing sitecustomize after our temporary hook."""
    import importlib.util as _importlib_util
    import os as _os
    import sys as _sys

    _here = _os.path.normcase(_os.path.realpath(_os.path.dirname(__file__)))
    _saved_path = list(_sys.path)
    _saved_module = _sys.modules.get("sitecustomize")
    try:
        _sys.path[:] = [
            _p for _p in _sys.path
            if _os.path.normcase(_os.path.realpath(_p or _os.curdir)) != _here
        ]
        _sys.modules.pop("sitecustomize", None)
        _spec = _importlib_util.find_spec("sitecustomize")
        if _spec is not None and _spec.loader is not None:
            _module = _importlib_util.module_from_spec(_spec)
            _sys.modules["sitecustomize"] = _module
            _spec.loader.exec_module(_module)
    except Exception as _exc:  # 原始 sitecustomize 的问题不应吞掉中文字体校验
        print(f"mpl_runner: original sitecustomize failed: {_exc}", file=_sys.stderr)
    finally:
        _sys.path[:] = _saved_path
        if _saved_module is not None:
            _sys.modules["sitecustomize"] = _saved_module


_mpl_load_original_sitecustomize()
del _mpl_load_original_sitecustomize
'''


def _base_env() -> dict[str, str]:
    """干净的子进程环境：禁用默认 pip.ini，避免继承外部 index 配置。"""
    env = os.environ.copy()
    env["PIP_CONFIG_FILE"] = os.devnull
    env["PYTHONIOENCODING"] = "utf-8"
    env["MPLBACKEND"] = "Agg"
    env.pop("PIP_INDEX_URL", None)
    env.pop("PIP_EXTRA_INDEX_URL", None)
    return env


def _dedupe_paths(paths: list[str | None]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in paths:
        if not item:
            continue
        candidate = str(Path(item).expanduser())
        key = os.path.normcase(os.path.realpath(candidate))
        if key in seen:
            continue
        seen.add(key)
        result.append(candidate)
    return result


def _standard_python_candidates() -> list[str]:
    roots: list[Path] = []
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            roots.append(Path(local) / "Programs" / "Python")
        pf = os.environ.get("ProgramFiles")
        if pf:
            roots.append(Path(pf))
        system_drive = os.environ.get("SystemDrive")
        if system_drive:
            roots.append(Path(system_drive + os.sep))
    found: list[tuple[int, str]] = []
    for root in roots:
        if not root.is_dir():
            continue
        try:
            dirs = list(root.glob("Python3*"))
        except OSError:
            continue
        for directory in dirs:
            exe = directory / ("python.exe" if os.name == "nt" else "bin/python3")
            if not exe.is_file():
                continue
            digits = re.sub(r"\D", "", directory.name)
            found.append((int(digits) if digits else 0, str(exe)))
    found.sort(key=lambda pair: (-pair[0], pair[1].lower()))
    return [path for _, path in found]


def _candidate_pythons() -> list[str]:
    """系统独立 Python 优先，DSH 内置运行时兜底；去重并保持顺序。"""
    candidates: list[str | None] = [
        shutil.which("python"),
        shutil.which("python3"),
        *_standard_python_candidates(),
        sys.executable,
    ]
    return _dedupe_paths(candidates)


def _require_python(python_bin: str) -> str:
    raw = str(python_bin)
    if os.path.isfile(raw):
        return str(Path(raw).resolve())
    located = shutil.which(raw)
    if located and os.path.isfile(located):
        return str(Path(located).resolve())
    raise FileNotFoundError(f"指定 Python 解释器不存在: {raw}")


def _probe_matplotlib(python_exe: str) -> str | None:
    try:
        proc = subprocess.run(
            [python_exe, "-c", "import matplotlib; print(matplotlib.__version__)"],
            env=_base_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    return lines[-1] if lines else None


def _resolve_wheel_dir(wheel_dir: str | None) -> Path | None:
    if wheel_dir:
        return Path(wheel_dir).expanduser()
    env_value = os.environ.get("TB_MPL_WHEEL_DIR")
    if env_value:
        return Path(env_value).expanduser()
    candidates = [Path.cwd() / "tools" / "mpl_wheels"]
    if sys.argv and sys.argv[0]:
        try:
            argv0 = Path(sys.argv[0]).resolve()
            if argv0.is_file():
                candidates.append(argv0.parent / "mpl_wheels")
        except OSError:
            pass
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return candidates[0]


def _wheel_abi_tags(wheel_dir: Path | None) -> set[str]:
    if wheel_dir is None or not wheel_dir.is_dir():
        return set()
    tags: set[str] = set()
    try:
        wheels = sorted(wheel_dir.glob("matplotlib-*.whl"))
    except OSError:
        return set()
    for wheel in wheels:
        for part in wheel.name.split("-"):
            if re.fullmatch(r"cp\d+", part):
                tags.add(part)
                break
    return tags


def _candidate_abi(python_exe: str) -> str | None:
    try:
        proc = subprocess.run(
            [
                python_exe,
                "-c",
                "import sys; print(f'cp{sys.version_info.major}{sys.version_info.minor}')",
            ],
            env=_base_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.strip().splitlines()[-1].strip() if proc.returncode == 0 and proc.stdout.strip() else None


def _offline_command(target: str, wheel_dir: Path) -> list[str]:
    return [
        target,
        "-m",
        "pip",
        "install",
        "--no-index",
        "--find-links",
        str(wheel_dir),
        "--no-cache-dir",
        "matplotlib",
    ]


def _mirror_command(target: str) -> list[str]:
    return [
        target,
        "-m",
        "pip",
        "install",
        "--no-cache-dir",
        "-i",
        TENCENT_MIRROR,
        "--trusted-host",
        TENCENT_HOST,
        "matplotlib",
    ]


def _install_offline(target: str, wheel_dir: Path) -> tuple[bool, str]:
    cmd = _offline_command(target, wheel_dir)
    try:
        proc = subprocess.run(
            cmd,
            env=_base_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=600,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    return proc.returncode == 0, (proc.stderr or proc.stdout or "").strip()


def _install_mirror(target: str) -> tuple[bool, str]:
    cmd = _mirror_command(target)
    try:
        proc = subprocess.run(
            cmd,
            env=_base_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=600,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    return proc.returncode == 0, (proc.stderr or proc.stdout or "").strip()


def _is_dsh_embedded(python_exe: str) -> bool:
    normalized = python_exe.replace("\\", "/").lower()
    return ".dsh/dsh-runtimes" in normalized


def _resolve_mpl_python_info(
    python_bin: str | None = None,
    wheel_dir: str | None = None,
    auto_install: bool = True,
) -> tuple[str, str, str]:
    """Return (python, matplotlib_version, source)."""
    explicit = python_bin if python_bin else os.environ.get("TB_MPL_PYTHON")
    resolved_wheel = _resolve_wheel_dir(wheel_dir)

    if explicit:
        target = _require_python(explicit)
        version = _probe_matplotlib(target)
        if version:
            return target, version, "resolved"
        if not auto_install:
            raise RuntimeError(f"Python 解释器 {target} 未安装 matplotlib（auto_install=False）")
        offline_attempted = False
        if _wheel_abi_tags(resolved_wheel):
            offline_attempted = True
            ok, _ = _install_offline(target, resolved_wheel)  # type: ignore[arg-type]
            if ok:
                version = _probe_matplotlib(target)
                if version:
                    return target, version, "installed_offline"
        ok, output = _install_mirror(target)
        if ok:
            version = _probe_matplotlib(target)
            if version:
                return target, version, "installed_mirror"
        hint = f"离线目录: {resolved_wheel}（{'已尝试' if offline_attempted else '无匹配 wheel'}）"
        raise RuntimeError(
            f"无法为指定解释器 {target} 安装 matplotlib；{hint}；"
            f"在线输出: {output[-800:] or '(空)'}。手动命令: {' '.join(_mirror_command(target))}"
        )

    candidates = _candidate_pythons()
    for candidate in candidates:
        version = _probe_matplotlib(candidate)
        if version:
            return candidate, version, "resolved"
    if not auto_install:
        raise RuntimeError("候选 Python 解释器均未安装 matplotlib（auto_install=False）")

    # 第一步：严格按离线 wheel ABI 匹配，只尝试第一个匹配的候选。
    abi_tags = _wheel_abi_tags(resolved_wheel)
    if abi_tags:
        for candidate in candidates:
            if _candidate_abi(candidate) in abi_tags:
                ok, _ = _install_offline(candidate, resolved_wheel)  # type: ignore[arg-type]
                if ok:
                    version = _probe_matplotlib(candidate)
                    if version:
                        return candidate, version, "installed_offline"
                break

    # 第二步：独立系统 Python 优先，绝不再给 DSH 嵌入式运行时灌重依赖。
    non_embedded = [candidate for candidate in candidates if not _is_dsh_embedded(candidate)]
    target = non_embedded[0] if non_embedded else (candidates[-1] if candidates else sys.executable)
    ok, output = _install_mirror(target)
    if ok:
        version = _probe_matplotlib(target)
        if version:
            return target, version, "installed_mirror"
    raise RuntimeError(
        f"无法为 {target} 安装 matplotlib。先尝试离线 wheel（目录 {resolved_wheel}，"
        f"ABI 标签 {sorted(abi_tags) or '无'}），再尝试腾讯云镜像均失败；"
        f"在线输出: {output[-800:] or '(空)'}。手动命令: {' '.join(_mirror_command(target))}"
    )


def resolve_mpl_python(
    python_bin: str | None = None,
    wheel_dir: str | None = None,
    auto_install: bool = True,
) -> str:
    """按确定性优先级路由到可用的 matplotlib Python 解释器。"""
    python_exe, _, _ = _resolve_mpl_python_info(python_bin, wheel_dir, auto_install)
    return python_exe


def run_mpl_script(
    script_path: str,
    args: list[str] | None = None,
    python_bin: str | None = None,
    wheel_dir: str | None = None,
) -> subprocess.CompletedProcess:
    """通过临时 sitecustomize 注入中文字体头，再原生执行目标脚本。"""
    target = resolve_mpl_python(python_bin=python_bin, wheel_dir=wheel_dir, auto_install=True)
    script = str(Path(script_path).resolve())
    hook_dir = Path(tempfile.mkdtemp(prefix="mpl_runner_site_"))
    try:
        (hook_dir / "sitecustomize.py").write_text(
            MPL_CN_HEADER + "\n" + _SITECUSTOMIZE_CHAIN,
            encoding="utf-8",
        )
        env = _base_env()
        env["MPLBACKEND"] = "Agg"
        env["PYTHONIOENCODING"] = "utf-8"
        old_pythonpath = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(hook_dir) + (os.pathsep + old_pythonpath if old_pythonpath else "")
        return subprocess.run(
            [target, script, *(args or [])],
            env=env,
            check=False,
        )
    finally:
        shutil.rmtree(hook_dir, ignore_errors=True)


def _error_text(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mpl_runner",
        description="路由 matplotlib 解释器，并以中文安全绘图配置执行脚本。",
    )
    parser.add_argument("--resolve-only", action="store_true", help="仅解析/探测解释器，不执行脚本")
    parser.add_argument("--json", action="store_true", help="--resolve-only 时输出 JSON")
    parser.add_argument("--python-bin", default=None, help="锁定指定 Python 解释器")
    parser.add_argument("--wheel-dir", default=None, help="离线 wheel 目录")
    parser.add_argument("script", nargs="?", help="要执行的绘图脚本")
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    parser = _build_parser()
    raw_args = list(sys.argv[1:] if argv is None else argv)
    script_args: list[str] = []
    if "--" in raw_args:
        separator = raw_args.index("--")
        ns = parser.parse_args(raw_args[:separator])
        script_args = raw_args[separator + 1 :]
    else:
        ns = parser.parse_args(raw_args)
    if ns.resolve_only:
        try:
            python_exe, version, source = _resolve_mpl_python_info(
                python_bin=ns.python_bin,
                wheel_dir=ns.wheel_dir,
                auto_install=True,
            )
            if ns.json:
                print(
                    json.dumps(
                        {
                            "ok": True,
                            "python": python_exe,
                            "mplVersion": version,
                            "source": source,
                        },
                        ensure_ascii=False,
                    )
                )
            else:
                print(f"{python_exe} (matplotlib {version}, {source})")
            return 0
        except Exception as exc:
            message = _error_text(exc)
            if ns.json:
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "python": None,
                            "mplVersion": None,
                            "error": message,
                        },
                        ensure_ascii=False,
                    )
                )
            else:
                print(message, file=sys.stderr)
            return 1

    if not ns.script:
        parser.error("需要绘图脚本路径，或显式使用 --resolve-only")
    try:
        proc = run_mpl_script(
            ns.script,
            args=script_args,
            python_bin=ns.python_bin,
            wheel_dir=ns.wheel_dir,
        )
        return int(proc.returncode)
    except Exception as exc:
        print(_error_text(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
