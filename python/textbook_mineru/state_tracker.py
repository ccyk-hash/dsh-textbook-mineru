"""教材整理工作的轻量状态账本（纯标准库，无第三方依赖）。

状态文件是运行日志的机器可读补充：记录每个批次的真实进度、门禁摘要、
跳过项及交付物，不替代权威 Markdown，也不推测尚未执行的结果。

命令行示例::

    python -m textbook_mineru.state_tracker state.json --init --chapter 第7章 --total-batches 5
    python -m textbook_mineru.state_tracker state.json --update-batch 1 --status done --file 第7章_批次1.md --lint-ok
    python -m textbook_mineru.state_tracker state.json --skip-item batch_docx_build --reason "已确认仅交付全章合集"
    python -m textbook_mineru.state_tracker state.json --validate --json
"""

from __future__ import annotations

import argparse
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any

SCHEMA_VERSION = 1
REQUIRED_KEYS = (
    "chapter",
    "updatedAt",
    "gates",
    "batches",
    "skippedItems",
    "deliverables",
)
BATCH_STATUSES = ("pending", "in_progress", "done", "failed", "skipped")
GATE_STATUSES = ("pending", "in_progress", "done", "failed", "skipped", "blocked")
GATE_NAMES = (
    "extract",
    "figures",
    "source",
    "batch_lint",
    "merge",
    "audit",
    "build",
    "preview",
    "delivery",
)


class StateError(ValueError):
    """状态文件不合法或本次状态变更请求不合法。"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _new_batch(batch_id: int) -> dict[str, Any]:
    return {
        "id": batch_id,
        "file": None,
        "actualSections": [],
        "status": "pending",
        "lintOk": False,
    }


def _new_state(chapter: str, total_batches: int) -> dict[str, Any]:
    return {
        "version": SCHEMA_VERSION,
        "chapter": chapter,
        "updatedAt": _now(),
        "totalBatches": total_batches,
        "gates": {name: "pending" for name in GATE_NAMES},
        "batches": [_new_batch(i) for i in range(1, total_batches + 1)],
        "mergedFile": None,
        "lintStatus": {"errors": None, "warnings": None},
        "auditStatus": {},
        "skippedItems": [],
        "deliverables": [],
    }


def validate_state(state: Any) -> list[str]:
    """返回完整性错误列表；空列表表示结构校验通过。"""
    errors: list[str] = []
    if not isinstance(state, dict):
        return ["状态文件顶层必须是 JSON 对象"]
    for key in REQUIRED_KEYS:
        if key not in state:
            errors.append(f"缺少必填键: {key}")
    if errors:
        return errors

    if not isinstance(state["chapter"], str) or not state["chapter"].strip():
        errors.append("chapter 必须是非空字符串")
    if not isinstance(state["updatedAt"], str) or not state["updatedAt"].strip():
        errors.append("updatedAt 必须是非空时间字符串")
    else:
        try:
            datetime.fromisoformat(state["updatedAt"].replace("Z", "+00:00"))
        except ValueError:
            errors.append("updatedAt 必须是 ISO-8601 时间")

    gates = state["gates"]
    if not isinstance(gates, dict):
        errors.append("gates 必须是对象")
    else:
        for name, status in gates.items():
            if not isinstance(name, str) or not name.strip():
                errors.append("gates 的键必须是非空字符串")
            if status not in GATE_STATUSES:
                errors.append(f"gates.{name} 的状态非法: {status!r}")

    batches = state["batches"]
    if not isinstance(batches, list):
        errors.append("batches 必须是数组")
    else:
        seen: set[int] = set()
        for index, batch in enumerate(batches):
            where = f"batches[{index}]"
            if not isinstance(batch, dict):
                errors.append(f"{where} 必须是对象")
                continue
            batch_id = batch.get("id")
            if not isinstance(batch_id, int) or isinstance(batch_id, bool) or batch_id < 1:
                errors.append(f"{where}.id 必须是正整数")
            elif batch_id in seen:
                errors.append(f"{where}.id 重复: {batch_id}")
            else:
                seen.add(batch_id)
            status = batch.get("status")
            if status not in BATCH_STATUSES:
                errors.append(f"{where}.status 非法: {status!r}")
            if "file" not in batch:
                errors.append(f"{where} 缺少 file")
            elif status == "done" and (not isinstance(batch["file"], str) or not batch["file"].strip()):
                errors.append(f"{where} 已完成但 file 为空")
            if "actualSections" in batch and not isinstance(batch["actualSections"], list):
                errors.append(f"{where}.actualSections 必须是数组")
            if "lintOk" in batch and not isinstance(batch["lintOk"], bool):
                errors.append(f"{where}.lintOk 必须是布尔值")
        total = state.get("totalBatches")
        if total is not None:
            if not isinstance(total, int) or isinstance(total, bool) or total < 1:
                errors.append("totalBatches 必须是正整数")
            elif len(batches) != total:
                errors.append(f"批次数不完整: totalBatches={total}, batches={len(batches)}")

    skipped = state["skippedItems"]
    if not isinstance(skipped, list):
        errors.append("skippedItems 必须是数组")
    else:
        for index, entry in enumerate(skipped):
            where = f"skippedItems[{index}]"
            if not isinstance(entry, dict):
                errors.append(f"{where} 必须是对象")
                continue
            if not isinstance(entry.get("item"), str) or not entry["item"].strip():
                errors.append(f"{where}.item 必须是非空字符串")
            if not isinstance(entry.get("reason"), str) or not entry["reason"].strip():
                errors.append(f"{where}.reason 必须是非空字符串")

    if not isinstance(state["deliverables"], list):
        errors.append("deliverables 必须是数组")
    return errors


def _read_json(path: Path) -> dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except json.JSONDecodeError as exc:
        raise StateError(f"状态不是合法 JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise StateError("状态文件顶层必须是 JSON 对象")
    return data


def _atomic_write_json(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(state, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _require_valid(state: dict[str, Any]) -> None:
    errors = validate_state(state)
    if errors:
        raise StateError("; ".join(errors))


def init_state(path: str | os.PathLike[str], chapter: str, total_batches: int) -> dict[str, Any]:
    """创建状态文件；已有同章节状态时保留历史批次、跳过项与未知字段。"""
    if not isinstance(chapter, str) or not chapter.strip():
        raise StateError("chapter 必须是非空字符串")
    if not isinstance(total_batches, int) or isinstance(total_batches, bool) or total_batches < 1:
        raise StateError("total_batches 必须是正整数")
    target = Path(path)
    if target.exists():
        old = _read_json(target)
        old_chapter = old.get("chapter")
        if old_chapter is not None and old_chapter != chapter:
            raise StateError(f"状态文件已属于其他章节: {old_chapter!r}")
        state = deepcopy(old)
        state["chapter"] = chapter
        state["totalBatches"] = total_batches
        state.setdefault("version", SCHEMA_VERSION)
        state.setdefault("mergedFile", None)
        state.setdefault("lintStatus", {"errors": None, "warnings": None})
        state.setdefault("auditStatus", {})
        state.setdefault("skippedItems", [])
        state.setdefault("deliverables", [])
        gates = state.setdefault("gates", {})
        if isinstance(gates, dict):
            for name in GATE_NAMES:
                gates.setdefault(name, "pending")
        batches = state.setdefault("batches", [])
        if isinstance(batches, list):
            by_id = {
                item.get("id"): item for item in batches
                if isinstance(item, dict) and isinstance(item.get("id"), int)
            }
            for i in range(1, total_batches + 1):
                if i not in by_id:
                    batches.append(_new_batch(i))
            batches.sort(key=lambda item: item.get("id", 0) if isinstance(item, dict) else 0)
        state["updatedAt"] = _now()
    else:
        state = _new_state(chapter, total_batches)
    _require_valid(state)
    _atomic_write_json(target, state)
    return state


def _load_valid(path: Path) -> dict[str, Any]:
    state = _read_json(path)
    _require_valid(state)
    return state


def _refresh_derived_gates(state: dict[str, Any]) -> None:
    gates = state["gates"]
    batches = [b for b in state["batches"] if b.get("status") != "skipped"]
    if batches and all(b.get("status") == "done" for b in batches):
        gates["source"] = "done"
    elif any(b.get("status") == "done" for b in state["batches"]):
        gates["source"] = "in_progress"
    if batches and all(b.get("lintOk") is True for b in batches):
        gates["batch_lint"] = "done"
    elif any(b.get("lintOk") is True for b in state["batches"]):
        gates["batch_lint"] = "in_progress"


def update_batch(
    path: str | os.PathLike[str],
    batch_id: int,
    status: str,
    *,
    file: str | None = None,
    lint_ok: bool = False,
) -> dict[str, Any]:
    """更新一个批次的真实状态；未提供的字段保持原值。"""
    target = Path(path)
    state = _load_valid(target)
    if status not in BATCH_STATUSES:
        raise StateError(f"status 非法: {status!r}")
    match = next((b for b in state["batches"] if b.get("id") == batch_id), None)
    if match is None:
        raise StateError(f"批次不存在: {batch_id}")
    if status == "done" and not ((file if file is not None else match.get("file")) or "").strip():
        raise StateError("done 批次必须提供非空 file")
    match["status"] = status
    if file is not None:
        if not isinstance(file, str) or not file.strip():
            raise StateError("file 必须是非空字符串")
        match["file"] = file
    if lint_ok:
        match["lintOk"] = True
    match["updatedAt"] = _now()
    state["updatedAt"] = match["updatedAt"]
    _refresh_derived_gates(state)
    _require_valid(state)
    _atomic_write_json(target, state)
    return state


def skip_item(path: str | os.PathLike[str], item: str, reason: str) -> dict[str, Any]:
    """记录经用户确认后跳过的步骤；追加历史，不删除既有记录。"""
    if not isinstance(item, str) or not item.strip():
        raise StateError("item 必须是非空字符串")
    if not isinstance(reason, str) or not reason.strip():
        raise StateError("reason 必须是非空字符串")
    target = Path(path)
    state = _load_valid(target)
    now = _now()
    state["skippedItems"].append({"item": item, "reason": reason, "recordedAt": now})
    state["updatedAt"] = now
    _require_valid(state)
    _atomic_write_json(target, state)
    return state


def load_state(path: str | os.PathLike[str]) -> dict[str, Any]:
    """读取并校验状态。"""
    return _load_valid(Path(path))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="教材整理状态账本（纯标准库）")
    parser.add_argument("state_path", help="state.json 路径")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--init", action="store_true", help="创建状态（已有同章节时保留历史）")
    action.add_argument("--update-batch", type=int, metavar="ID", help="更新批次状态")
    action.add_argument("--skip-item", metavar="ITEM", help="记录经确认跳过的项目")
    action.add_argument("--validate", action="store_true", help="只校验状态文件")
    parser.add_argument("--chapter", help="章节名（--init 必填）")
    parser.add_argument("--total-batches", type=int, help="批次总数（--init 必填）")
    parser.add_argument("--status", choices=BATCH_STATUSES, help="批次状态（--update-batch 必填）")
    parser.add_argument("--file", help="批次权威 Markdown 文件")
    parser.add_argument("--lint-ok", action="store_true", help="标记该批次 lint 已通过")
    parser.add_argument("--reason", help="跳过原因（--skip-item 必填）")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    target = Path(args.state_path)
    try:
        if args.init:
            if args.chapter is None or args.total_batches is None:
                raise StateError("--init 需要 --chapter 与 --total-batches")
            state = init_state(target, args.chapter, args.total_batches)
            action = "init"
        elif args.update_batch is not None:
            if args.status is None:
                raise StateError("--update-batch 需要 --status")
            state = update_batch(
                target,
                args.update_batch,
                args.status,
                file=args.file,
                lint_ok=args.lint_ok,
            )
            action = "update_batch"
        elif args.skip_item is not None:
            if args.reason is None:
                raise StateError("--skip-item 需要 --reason")
            state = skip_item(target, args.skip_item, args.reason)
            action = "skip_item"
        else:
            state = load_state(target)
            action = "validate"
        errors = validate_state(state)
    except (OSError, StateError) as exc:
        payload = {"ok": False, "action": None, "statePath": str(target), "errors": [str(exc)]}
        if args.json:
            # ASCII-escaped JSON is safe even on a Windows GBK console/pipe.
            print(json.dumps(payload, ensure_ascii=True))
        else:
            print(f"错误: {exc}", file=sys.stderr)
        return 1

    done = sum(1 for b in state["batches"] if b.get("status") == "done")
    payload = {
        "ok": not errors,
        "action": action,
        "statePath": str(target),
        "errors": errors,
        "summary": {
            "chapter": state["chapter"],
            "batchesDone": done,
            "batchesTotal": len(state["batches"]),
            "skippedItems": len(state["skippedItems"]),
            "deliverables": len(state["deliverables"]),
        },
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=True))
    else:
        print(
            f"{action}: ok={payload['ok']} chapter={state['chapter']} "
            f"batches={done}/{len(state['batches'])} skipped={len(state['skippedItems'])}"
        )
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
