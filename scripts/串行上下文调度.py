"""128K 串行上下文窗口调度外壳。

只管理调度占用、哈希与短状态，不是业务真相：任务完成与否以运行状态、
SQLite 和原 JSONL 为准。本模块不得导入任何 cashflow_direct 业务模块。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import time
from pathlib import Path
from typing import Any, Sequence


class DispatchError(RuntimeError):
    """调度状态不允许当前动作。"""


STATE_NAME = "上下文调度状态.json"
LOG_NAME = "上下文调度记录.jsonl"
TRACE_DIR_NAME = "计算留痕数据"
CHUNK_SIZE = 1 << 20
CONTROLLER_DISPATCH_LIMIT = 20


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def _trace_dir(run_dir: Path) -> Path:
    return Path(run_dir) / TRACE_DIR_NAME


def _state_path(run_dir: Path) -> Path:
    return _trace_dir(run_dir) / STATE_NAME


def _log_path(run_dir: Path) -> Path:
    return _trace_dir(run_dir) / LOG_NAME


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _backup_file(run_dir: Path, path: Path, backup_root: Path) -> None:
    """覆盖前把既有文件复制到备份目录并做字节比较，失败即停止。"""
    if not path.is_file():
        return
    target = Path(backup_root) / Path(path).relative_to(Path(run_dir))
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(path, target)
    if target.read_bytes() != path.read_bytes():
        raise DispatchError(f"备份字节校验失败：{path.name}")


def _load_state_if_any(run_dir: Path) -> dict[str, Any] | None:
    path = _state_path(run_dir)
    if not path.is_file():
        return None
    state = json.loads(path.read_text(encoding="utf-8-sig"))
    if state.get("context_mode") not in ("1M", "128K"):
        raise DispatchError("调度状态文件损坏：context_mode 缺失或非法")
    return state


def _load_128k_state(run_dir: Path) -> dict[str, Any]:
    state = _load_state_if_any(run_dir)
    if state is None:
        raise DispatchError(
            f"尚未初始化 128K 调度状态，已拦住；请先执行：初始化 --run-dir \"{Path(run_dir)}\" "
            "--mode 128K --backup-root <BackUp目录> 绑定当前运行后再派发"
        )
    if state["context_mode"] != "128K":
        raise DispatchError("当前运行不是 128K 模式，禁止调度")
    return state


def _os_replace_retry(tmp: Path, path: Path) -> None:
    # Windows 下新文件可能被杀毒扫描短暂锁定，replace 偶发拒绝访问，需重试
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.05 * (attempt + 1))


def _save_state_with_backup(run_dir: Path, state: dict[str, Any], backup_root: Path) -> None:
    path = _state_path(run_dir)
    _backup_file(run_dir, path, backup_root)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8-sig")
    _os_replace_retry(tmp, path)


def _append_log_with_backup(run_dir: Path, event: str, detail: dict[str, Any], backup_root: Path) -> None:
    path = _log_path(run_dir)
    _backup_file(run_dir, path, backup_root)
    line = json.dumps({"event": event, "time": _now(), "detail": detail}, ensure_ascii=False)
    data = line.encode("utf-8") + b"\n"
    if not path.is_file() or path.stat().st_size == 0:
        data = b"\xef\xbb\xbf" + data
    with open(path, "ab") as handle:
        handle.write(data)


def _business_state(run_dir: Path) -> dict[str, Any]:
    path = _trace_dir(run_dir) / "运行状态.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _check_run_binding(run_dir: Path, state: dict[str, Any], run_id: str | None = None) -> bool:
    bound = str(state.get("run_id", "") or "")
    business_run_id = str(_business_state(run_dir).get("run_id", "") or "")
    explicit = str(run_id or "")
    if explicit and bound and explicit != bound:
        raise DispatchError("调度状态已绑定其他run_id，禁止跨运行使用；请核对--run-dir是否指向当前运行目录")
    if explicit and business_run_id and explicit != business_run_id:
        raise DispatchError("传入run_id与当前运行run_id不匹配；请确认运行目录后重新初始化或恢复")
    if business_run_id and bound and business_run_id != bound:
        raise DispatchError("128K调度run_id与当前运行run_id不匹配，禁止继续派发；请核对运行目录或重新执行初始化绑定当前run_id")
    effective = bound or explicit or business_run_id
    if effective and not bound:
        state["run_id"] = effective
        return True
    return False


def _progress_signature(run_dir: Path, state: dict[str, Any]) -> str:
    business = _business_state(run_dir)
    summary = business.get("classification_summary")
    summary = summary if isinstance(summary, dict) else {}
    validation = business.get("structured_ai_validation")
    validation = validation if isinstance(validation, dict) else {}
    payload = [
        business.get("stage", ""),
        summary.get("ai_tasks_missing", ""),
        summary.get("status", ""),
        len(validation.get("valid_results", ()) or ()),
        state.get("business_anchor"),
        state.get("completed_task_ids", []),
    ]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()


def _is_looping(fingerprints: list[str]) -> bool:
    tail = fingerprints[-4:]
    if len(tail) == 4 and len(set(tail)) == 1:
        return True
    for period in (2, 3, 7):
        size = period * 3
        block_source = fingerprints[-size:]
        if len(block_source) == size:
            unit = block_source[:period]
            if len(set(unit)) == period and block_source == unit * 3:
                return True
    return False


def _assert_packet_run(packet: Path, bound_run_id: str) -> None:
    if not bound_run_id:
        return
    try:
        lines = packet.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        return
    for line in lines[:200]:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and row.get("run_id") and str(row["run_id"]) != bound_run_id:
            raise DispatchError("任务包内run_id与当前调度运行不匹配，禁止派发过期任务")


def initialize(run_dir: Path, mode: str, model_binding: str, backup_root: Path, run_id: str | None = None) -> dict[str, Any]:
    run_dir = Path(run_dir)
    mode = str(mode).strip()
    if mode == "1M":
        return {"status": "bypassed"}
    if mode != "128K":
        raise DispatchError(f"不支持的上下文模式：{mode}")
    _trace_dir(run_dir).mkdir(parents=True, exist_ok=True)
    existing = _load_state_if_any(run_dir)
    if existing is not None:
        if _check_run_binding(run_dir, existing, run_id):
            _save_state_with_backup(run_dir, existing, backup_root)
        return existing
    state: dict[str, Any] = {
        "context_mode": "128K",
        "model_binding": model_binding,
        "run_id": "",
        "active_dispatch": None,
        "controller_dispatch_count": 0,
        "business_anchor": None,
        "completed_task_ids": [],
        "progress_signature": "",
        "recent_fingerprints": [],
        "created_at": _now(),
    }
    _check_run_binding(run_dir, state, run_id)
    _save_state_with_backup(run_dir, state, backup_root)
    _append_log_with_backup(run_dir, "初始化", {"model_binding": model_binding, "run_id": state["run_id"]}, backup_root)
    return state


def start_dispatch(run_dir: Path, task_id: str, packet: Path, window_id: str, backup_root: Path, run_id: str | None = None) -> dict[str, Any]:
    run_dir = Path(run_dir)
    state = _load_128k_state(run_dir)
    _check_run_binding(run_dir, state, run_id)
    business = _business_state(run_dir)
    if business.get("context_mode") == "1M":
        raise DispatchError("当前运行预检为1M模式，不走128K调度；请按原1M流程执行")
    if business.get("context_mode") == "128K" and not state.get("run_id"):
        raise DispatchError("128K调度尚未绑定当前运行run_id，已拦住；请先重新执行初始化绑定当前运行")
    if state["active_dispatch"] is not None:
        raise DispatchError("存在活动任务，禁止开始第二个任务")
    if int(state.get("controller_dispatch_count", 0)) >= CONTROLLER_DISPATCH_LIMIT:
        raise DispatchError("主控调度次数已达上限，必须先交接轮换后再派发")
    if not str(window_id).strip():
        raise DispatchError("窗口标识不能为空")
    packet = Path(packet)
    if not packet.is_file():
        raise DispatchError("原任务文件不存在")
    bound_run_id = str(state.get("run_id", "") or "")
    _assert_packet_run(packet, bound_run_id)
    progress_sig = _progress_signature(run_dir, state)
    recent = list(state.get("recent_fingerprints", ())) if state.get("progress_signature") == progress_sig else []
    fingerprint = f"{task_id}:{sha256_file(packet)}"
    candidate_recent = (recent + [fingerprint])[-24:]
    if _is_looping(candidate_recent):
        raise DispatchError("同一任务无进展原样重复或循环派发，已停止；请核对结果、恢复条件或业务进展后再派")
    state["progress_signature"] = progress_sig
    state["recent_fingerprints"] = candidate_recent
    state["active_dispatch"] = {
        "task_id": task_id,
        "window_id": window_id,
        "packet_path": str(packet),
        "packet_sha256": sha256_file(packet),
        "started_at": _now(),
        "run_id": bound_run_id,
        "valid_count_at_start": len((business.get("structured_ai_validation") or {}).get("valid_results", ()) or ()),
    }
    _save_state_with_backup(run_dir, state, backup_root)
    _append_log_with_backup(run_dir, "start", state["active_dispatch"], backup_root)
    return state


def complete_dispatch(run_dir: Path, task_id: str, result: Path, business_anchor: Path, backup_root: Path, run_id: str | None = None) -> dict[str, Any]:
    """登记调度完成；实际业务任务须核对运行状态中的接收记录和业务变化。"""
    state = _load_128k_state(run_dir)
    _check_run_binding(run_dir, state, run_id)
    active = state["active_dispatch"]
    if active is None:
        raise DispatchError("没有活动任务可登记完成")
    if active["task_id"] != task_id:
        raise DispatchError(f"任务编号与活动任务不匹配：{task_id} ≠ {active['task_id']}")
    packet_path = Path(active["packet_path"])
    if packet_path.is_file() and sha256_file(packet_path) != active["packet_sha256"]:
        raise DispatchError("原任务文件哈希已变化，禁止登记完成")
    result = Path(result)
    if not result.is_file():
        raise DispatchError("结果文件不存在")
    try:
        result_text = result.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError) as exc:
        raise DispatchError(f"结果文件无法读取，不能登记完成：{exc}") from exc
    if not result_text:
        raise DispatchError("结果文件为空，禁止登记完成；请先提交非空结果并经原导入程序接受")
    business = _business_state(run_dir)
    ai_tasks = [t for t in business.get("ai_tasks", ()) if isinstance(t, dict)]
    ai_task_ids = {str(t.get("task_id")) for t in ai_tasks}
    if task_id in ai_task_ids or (business.get("context_mode") == "128K" and ai_task_ids):
        receipts = business.get("ai_task_receipts") or {}
        valid_results = (business.get("structured_ai_validation") or {}).get("valid_results", ()) or ()
        valid_ids = {str(item.get("task_id")) for item in valid_results if isinstance(item, dict)}
        if task_id in ai_task_ids:
            accepted = task_id in receipts and task_id in valid_ids
        else:
            accepted = len(valid_results) > int(active.get("valid_count_at_start", 0)) and bool(receipts)
        if not accepted:
            raise DispatchError(
                "运行状态中尚无本任务的程序接收记录或业务状态变化，不能凭结果文件登记完成；"
                "请先执行原 import-ai 并确认结果被接受（写入接收记录）后再登记完成"
            )
    business_anchor = Path(business_anchor)
    if not business_anchor.is_file():
        raise DispatchError("业务锚点文件不存在")
    detail = {
        "task_id": task_id,
        "window_id": active["window_id"],
        "result_path": str(result),
        "result_sha256": sha256_file(result),
        "business_anchor_path": str(business_anchor),
        "business_anchor_sha256": sha256_file(business_anchor),
    }
    state["active_dispatch"] = None
    state["business_anchor"] = {
        "path": detail["business_anchor_path"],
        "sha256": detail["business_anchor_sha256"],
    }
    completed = list(state.get("completed_task_ids", ()))
    if task_id not in completed:
        completed.append(task_id)
    state["completed_task_ids"] = completed
    state["controller_dispatch_count"] = int(state.get("controller_dispatch_count", 0)) + 1
    _save_state_with_backup(run_dir, state, backup_root)
    _append_log_with_backup(run_dir, "完成", detail, backup_root)
    return state


def recover_dispatch(run_dir: Path, task_id: str, reason: str, backup_root: Path, run_id: str | None = None) -> dict[str, Any]:
    """只解除调度占用并留痕，不修改运行状态、SQLite 或任何业务任务文件。"""
    state = _load_128k_state(run_dir)
    _check_run_binding(run_dir, state, run_id)
    active = state["active_dispatch"]
    if active is None:
        raise DispatchError("没有活动任务占用，无需恢复")
    if active["task_id"] != task_id:
        raise DispatchError(f"任务编号与活动任务不匹配：{task_id} ≠ {active['task_id']}")
    state["active_dispatch"] = None
    _save_state_with_backup(run_dir, state, backup_root)
    _append_log_with_backup(run_dir, "恢复", {"task_id": task_id, "window_id": active["window_id"], "reason": reason}, backup_root)
    return state


def status(run_dir: Path) -> dict[str, Any]:
    """只返回调度摘要；不读入完整运行状态或任务正文。"""
    state = _load_128k_state(run_dir)
    _check_run_binding(run_dir, state)
    count = int(state.get("controller_dispatch_count", 0))
    rotation = count >= CONTROLLER_DISPATCH_LIMIT
    return {
        "context_mode": state["context_mode"],
        "model_binding": state.get("model_binding"),
        "active_dispatch": state.get("active_dispatch"),
        "business_anchor": state.get("business_anchor"),
        "controller_dispatch_count": count,
        "rotation_required": rotation,
        "next_step": (
            "先执行交接轮换主控窗口"
            if rotation
            else "完成当前活动任务并经原导入接受后登记完成"
            if state.get("active_dispatch")
            else "可开始下一批串行任务"
        ),
    }


def handoff(run_dir: Path, backup_root: Path | None = None, run_id: str | None = None) -> dict[str, Any]:
    """生成新主控窗口的简短续作信息，并重置主控调度计数。"""
    state = _load_128k_state(run_dir)
    changed = _check_run_binding(run_dir, state, run_id)
    info = {
        "context_mode": state["context_mode"],
        "model_binding": state.get("model_binding"),
        "active_dispatch": state.get("active_dispatch"),
        "business_anchor": state.get("business_anchor"),
        "rotation_required": int(state.get("controller_dispatch_count", 0)) >= CONTROLLER_DISPATCH_LIMIT,
    }
    if backup_root is None:
        backup_root = Path.home() / "BackUp" / Path(run_dir).name
    if state.get("controller_dispatch_count") or changed:
        state["controller_dispatch_count"] = 0
        _save_state_with_backup(run_dir, state, backup_root)
        _append_log_with_backup(run_dir, "主控轮换", {"handed_off": True}, backup_root)
    return info


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="128K 串行上下文窗口调度")
    sub = parser.add_subparsers(dest="command", required=True)

    def with_run_dir(name: str) -> argparse.ArgumentParser:
        child = sub.add_parser(name)
        child.add_argument("--run-dir", required=True)
        child.add_argument("--run-id", default=None)
        return child

    child = with_run_dir("初始化")
    child.add_argument("--mode", required=True)
    child.add_argument("--model-binding", default="")
    child.add_argument("--backup-root", required=True)
    child = with_run_dir("开始")
    child.add_argument("--task-id", required=True)
    child.add_argument("--packet", required=True)
    child.add_argument("--window-id", required=True)
    child.add_argument("--backup-root", required=True)
    child = with_run_dir("完成")
    child.add_argument("--task-id", required=True)
    child.add_argument("--result", required=True)
    child.add_argument("--business-anchor", required=True)
    child.add_argument("--backup-root", required=True)
    with_run_dir("状态")
    child = with_run_dir("交接")
    child.add_argument("--backup-root", default=None)
    child = with_run_dir("恢复")
    child.add_argument("--task-id", required=True)
    child.add_argument("--reason", required=True)
    child.add_argument("--backup-root", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    run_dir = Path(args.run_dir)
    run_id = getattr(args, "run_id", None)
    try:
        if args.command == "初始化":
            initialize(run_dir, args.mode, args.model_binding, Path(args.backup_root), run_id=run_id)
        elif args.command == "开始":
            start_dispatch(run_dir, args.task_id, Path(args.packet), args.window_id, Path(args.backup_root), run_id=run_id)
        elif args.command == "完成":
            complete_dispatch(run_dir, args.task_id, Path(args.result), Path(args.business_anchor), Path(args.backup_root), run_id=run_id)
        elif args.command == "状态":
            print(json.dumps(status(run_dir), ensure_ascii=False, indent=2))
        elif args.command == "交接":
            print(json.dumps(handoff(run_dir, backup_root=Path(args.backup_root) if args.backup_root else None, run_id=run_id), ensure_ascii=False, indent=2))
        elif args.command == "恢复":
            recover_dispatch(run_dir, args.task_id, args.reason, Path(args.backup_root), run_id=run_id)
    except DispatchError as exc:
        print(f"ERROR={exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
