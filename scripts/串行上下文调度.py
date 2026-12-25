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


def _real_ai_manifest(business: dict[str, Any]) -> dict[str, Any] | None:
    manifest = business.get("ai_batch_manifest")
    if isinstance(manifest, dict) and manifest.get("active_files"):
        return manifest
    return None


def _round_label_of(text: str) -> str:
    for label in ("A", "B", "C"):
        if f"；独立复核{label}：" in text:
            return label
    return ""


def _packet_task_ids_from_rows(packet: Path) -> list[str]:
    try:
        lines = packet.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        return []
    ids: list[str] = []
    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and row.get("task_id"):
            tid = str(row["task_id"])
            if tid not in ids:
                ids.append(tid)
    return ids


def _check_manifest_hash(packet: Path, file_sha_map: dict[str, Any]) -> None:
    expected = str(file_sha_map.get(packet.name, "") or "")
    if expected and sha256_file(packet) != expected:
        raise DispatchError(f"原任务文件哈希与当前放行批次不一致：{packet.name}")


def _resolve_start_params(
    run_dir: Path,
    business: dict[str, Any],
    task_id: str | None,
    packet: Path | str | None,
    bound_run_id: str,
) -> tuple[str, Path, list[str] | None, dict[str, Any] | None]:
    """解析开始参数，返回任务编号、任务包路径、AI包任务编号列表（非AI包为None）与清单。"""
    manifest = _real_ai_manifest(business)
    tid = str(task_id) if task_id is not None and str(task_id).strip() else None
    pkt = Path(packet) if packet is not None and str(packet).strip() else None

    if manifest is None:
        if not tid or pkt is None:
            raise DispatchError("无真实当前AI批次清单时不能省略--packet或--task-id；请显式指定任务文件与编号")
        return tid, pkt, None, None

    m_run = str(manifest.get("run_id", "") or "")
    if m_run and bound_run_id and m_run != bound_run_id:
        raise DispatchError("当前AI批次清单run_id与绑定运行不一致，禁止派发")

    active_files = [str(v) for v in manifest.get("active_files", ()) if str(v)]
    active_set = set(active_files)
    batches = [b for b in manifest.get("batches", ()) or () if isinstance(b, dict)]
    batch_by_file = {str(b.get("file")): b for b in batches if b.get("file")}
    deferred_ids = {str(v) for v in manifest.get("deferred_task_ids", ()) or ()}
    released_ids = {str(v) for v in manifest.get("task_ids", ()) or ()}
    file_sha_map = manifest.get("file_sha256") if isinstance(manifest.get("file_sha256"), dict) else {}
    superseded_files = {str(v) for v in manifest.get("superseded_files", ()) or ()}

    rounds_by_task: dict[str, str] = {}
    for item in business.get("ai_tasks", ()) or ():
        if isinstance(item, dict) and item.get("task_id"):
            label = _round_label_of(str(item.get("context", "")))
            if label:
                rounds_by_task[str(item["task_id"])] = label
    for batch in batches:
        if batch.get("round"):
            for member in batch.get("task_ids", ()) or ():
                rounds_by_task.setdefault(str(member), str(batch.get("round")))

    ai_ids = (
        {str(t["task_id"]) for t in business.get("ai_tasks", ()) or () if isinstance(t, dict) and t.get("task_id")}
        | released_ids | deferred_ids
        | {str(v) for b in batches for v in b.get("task_ids", ()) or ()}
    )
    valid_ids = {
        str(item.get("task_id"))
        for item in (business.get("structured_ai_validation") or {}).get("valid_results", ()) or ()
        if isinstance(item, dict)
    }

    def pick_first(candidates: Sequence[str]) -> str | None:
        uniq = list(dict.fromkeys(str(v) for v in candidates if str(v)))
        return next((v for v in uniq if v not in valid_ids), uniq[0] if uniq else None)

    def load_active(name: str) -> tuple[Path, dict[str, Any], list[str]]:
        batch = batch_by_file.get(name) or {}
        pkt = _trace_dir(run_dir) / name
        if not pkt.is_file():
            raise DispatchError("当前放行AI任务包文件不存在")
        _check_manifest_hash(pkt, file_sha_map)
        return pkt, batch, [str(v) for v in batch.get("task_ids", ()) or ()]

    def check_ai_task(tid_: str, batch: dict[str, Any]) -> None:
        # 统一在开始阶段校验放行状态与轮次，不再留到完成后拦截
        if tid_ in deferred_ids or (released_ids and tid_ not in released_ids):
            raise DispatchError("任务编号属于后轮或未放行任务，禁止拿后轮编号开前轮")
        pkt_round = str(batch.get("round", "") or "")
        task_round = rounds_by_task.get(tid_, "")
        if pkt_round in ("A", "B", "C") and task_round in ("A", "B", "C") and pkt_round != task_round:
            raise DispatchError("任务编号轮次与任务包轮次不一致，禁止跨轮次派发")

    if pkt is None and tid is None:
        pkt, batch, b_tasks = load_active(active_files[0])
        candidates = b_tasks or _packet_task_ids_from_rows(pkt)
        tid = pick_first(candidates)
        if not tid:
            raise DispatchError("当前放行AI包内没有可派发的任务编号")
        check_ai_task(tid, batch)
        return tid, pkt, candidates or [tid], manifest

    if pkt is None:
        if tid not in ai_ids:
            raise DispatchError("省略--packet时任务编号必须属于当前放行AI包；语义和结构等非AI任务请同时指定--packet")
        batch = next(
            (b for b in batches if str(b.get("file", "")) in active_set and tid in [str(v) for v in b.get("task_ids", ()) or ()]),
            None,
        )
        if batch is None:
            raise DispatchError("任务编号不属于当前放行包或对应轮次未放行，禁止开始")
        pkt, batch, b_tasks = load_active(str(batch.get("file")))
        check_ai_task(tid, batch)
        return tid, pkt, b_tasks, manifest

    if not pkt.is_file():
        raise DispatchError("原任务文件不存在")
    # 非清单已知文件且编号不属于AI任务时，按非AI独立语义包放行
    known_ai_file = pkt.name in active_set or pkt.name in batch_by_file or pkt.name in superseded_files
    if not known_ai_file and tid is not None and tid not in ai_ids:
        return tid, pkt, None, manifest
    if pkt.name not in active_set or pkt.name not in batch_by_file:
        raise DispatchError("指定AI任务包不属于当前放行批次或已过期，禁止开始")
    # AI任务包路径解析后必须严格等于留痕目录下的放行原件
    if pkt.resolve() != (_trace_dir(run_dir) / pkt.name).resolve():
        raise DispatchError("指定AI任务包不是留痕目录下的放行原件，禁止同名异目录绕过")
    pkt, batch, b_tasks = load_active(pkt.name)
    packet_ids = b_tasks or _packet_task_ids_from_rows(pkt)
    if tid is None:
        tid = pick_first(packet_ids)
        if not tid:
            raise DispatchError("指定任务包内没有可提取的任务编号")
    check_ai_task(tid, batch)
    if not packet_ids or tid not in packet_ids:
        raise DispatchError("任务编号不属于指定任务包，禁止混用其他任务包编号")
    return tid, pkt, list(packet_ids), manifest


def _manifest_updated(manifest: Any, active: dict[str, Any]) -> bool:
    if not isinstance(manifest, dict):
        return False
    if active.get("batch_id") and manifest.get("batch_id") and str(manifest.get("batch_id")) != str(active.get("batch_id")):
        return True
    if active.get("generation") is not None and manifest.get("generation") != active.get("generation"):
        return True
    if "active_files" in active and [str(v) for v in manifest.get("active_files", ()) or ()] != [str(v) for v in active.get("active_files") or ()]:
        return True
    return False


def _find_ai_completion_result(business: dict[str, Any], active: dict[str, Any]) -> Path | None:
    """仅凭运行状态中的真实接收票据与有效结果找完成凭据，不以文件存在代替导入成功。"""
    packet_ids = [str(v) for v in active.get("packet_task_ids", ()) or () if str(v)]
    ai_task_ids = {
        str(t.get("task_id")) for t in business.get("ai_tasks", ()) or ()
        if isinstance(t, dict) and t.get("task_id")
    }
    if not packet_ids:
        if str(active.get("task_id", "")) not in ai_task_ids:
            return None
        pkt = Path(str(active.get("packet_path", "")))
        packet_ids = _packet_task_ids_from_rows(pkt) if pkt.is_file() else [str(active["task_id"])]
    receipts = business.get("ai_task_receipts")
    if not isinstance(receipts, dict) or not receipts:
        return None
    valid_ids = {
        str(item.get("task_id"))
        for item in (business.get("structured_ai_validation") or {}).get("valid_results", ()) or ()
        if isinstance(item, dict)
    }
    business_run = str(business.get("run_id", "") or "")
    accepted: dict[str, Path] = {}
    for tid in packet_ids:
        receipt = receipts.get(tid)
        if not isinstance(receipt, dict) or tid not in valid_ids:
            continue
        r_run = str(receipt.get("run_id", "") or "")
        if r_run and business_run and r_run != business_run:
            continue
        raw_path = str(receipt.get("result_path", "") or "")
        if not raw_path:
            continue
        candidate = Path(raw_path)
        try:
            if not candidate.is_file() or not candidate.read_text(encoding="utf-8-sig").strip():
                continue
        except (OSError, UnicodeError):
            continue
        accepted[tid] = candidate
    if not accepted:
        return None
    full_done = bool(packet_ids) and all(tid in accepted for tid in packet_ids)
    if not full_done and not _manifest_updated(business.get("ai_batch_manifest"), active):
        return None
    return accepted.get(str(active.get("task_id", ""))) or next(accepted[tid] for tid in packet_ids if tid in accepted)


def _auto_complete_active(run_dir: Path, state: dict[str, Any], backup_root: Path) -> dict[str, Any] | None:
    active = state.get("active_dispatch")
    if not isinstance(active, dict):
        return None
    business = _business_state(run_dir)
    result = _find_ai_completion_result(business, active)
    if result is None:
        return None
    anchor = _trace_dir(run_dir) / "运行状态.json"
    try:
        return _finish_completion(run_dir, state, str(active["task_id"]), result, anchor, backup_root)
    except DispatchError:
        return None


def start_dispatch(
    run_dir: Path,
    task_id: str | None = None,
    packet: Path | str | None = None,
    window_id: str = "",
    backup_root: Path | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    run_dir = Path(run_dir)
    if backup_root is None:
        backup_root = Path.home() / "BackUp" / run_dir.name
    state = _load_128k_state(run_dir)
    _check_run_binding(run_dir, state, run_id)
    business = _business_state(run_dir)
    if business.get("context_mode") == "1M":
        raise DispatchError("当前运行预检为1M模式，不走128K调度；请按原1M流程执行")
    if business.get("context_mode") == "128K" and not state.get("run_id"):
        raise DispatchError("128K调度尚未绑定当前运行run_id，已拦住；请先重新执行初始化绑定当前运行")
    if state["active_dispatch"] is not None:
        if _auto_complete_active(run_dir, state, Path(backup_root)) is None:
            raise DispatchError("存在活动任务，禁止开始第二个任务")
        business = _business_state(run_dir)
    if int(state.get("controller_dispatch_count", 0)) >= CONTROLLER_DISPATCH_LIMIT:
        raise DispatchError("主控调度次数已达上限，必须先交接轮换后再派发")
    if not str(window_id).strip():
        raise DispatchError("窗口标识不能为空")
    bound_run_id = str(state.get("run_id", "") or "")
    task_id, packet, packet_ids, manifest = _resolve_start_params(run_dir, business, task_id, packet, bound_run_id)
    _assert_packet_run(packet, bound_run_id)
    packet_sha = sha256_file(packet)
    progress_sig = _progress_signature(run_dir, state)
    recent = list(state.get("recent_fingerprints", ())) if state.get("progress_signature") == progress_sig else []
    fingerprint = f"{task_id}:{packet_sha}"
    candidate_recent = (recent + [fingerprint])[-24:]
    if _is_looping(candidate_recent):
        raise DispatchError("同一任务无进展原样重复或循环派发，已停止；请核对结果、恢复条件或业务进展后再派")
    state["progress_signature"] = progress_sig
    state["recent_fingerprints"] = candidate_recent
    active: dict[str, Any] = {
        "task_id": task_id,
        "window_id": window_id,
        "packet_path": str(packet),
        "packet_sha256": packet_sha,
        "started_at": _now(),
        "run_id": bound_run_id,
        "valid_count_at_start": len((business.get("structured_ai_validation") or {}).get("valid_results", ()) or ()),
        "packet_task_ids": list(packet_ids or []),
    }
    if manifest is not None and packet_ids is not None:
        active["batch_id"] = str(manifest.get("batch_id", "") or "")
        active["generation"] = manifest.get("generation")
        active["active_files"] = [str(v) for v in manifest.get("active_files", ()) or ()]
    state["active_dispatch"] = active
    _save_state_with_backup(run_dir, state, Path(backup_root))
    _append_log_with_backup(run_dir, "start", state["active_dispatch"], Path(backup_root))
    return {
        "task_id": task_id,
        "packet_path": str(packet),
        "packet_sha256": packet_sha,
        "window_id": window_id,
        "controller_dispatch_count": int(state.get("controller_dispatch_count", 0)),
        "rotation_required": int(state.get("controller_dispatch_count", 0)) >= CONTROLLER_DISPATCH_LIMIT,
    }


def _check_completion_files(active: dict[str, Any], result: Path) -> None:
    packet_path = Path(active["packet_path"])
    if packet_path.is_file() and sha256_file(packet_path) != active["packet_sha256"]:
        raise DispatchError("原任务文件哈希已变化，禁止登记完成")
    if not result.is_file():
        raise DispatchError("结果文件不存在")
    try:
        result_text = result.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError) as exc:
        raise DispatchError(f"结果文件无法读取，不能登记完成：{exc}") from exc
    if not result_text:
        raise DispatchError("结果文件为空，禁止登记完成；请先提交非空结果并经原导入程序接受")


def _finish_completion(run_dir: Path, state: dict[str, Any], task_id: str, result: Path, business_anchor: Path, backup_root: Path) -> dict[str, Any]:
    active = state["active_dispatch"]
    result = Path(result)
    _check_completion_files(active, result)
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
    _save_state_with_backup(run_dir, state, Path(backup_root))
    _append_log_with_backup(run_dir, "完成", detail, Path(backup_root))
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
    _check_completion_files(active, Path(result))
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
    return _finish_completion(run_dir, state, task_id, result, business_anchor, backup_root)


def recover_dispatch(run_dir: Path, task_id: str, reason: str, backup_root: Path, run_id: str | None = None) -> dict[str, Any]:
    """无有效结果时只解除调度占用并留痕；已有真实接收凭据的AI包按完成登记，不能绕过计数与轮换。"""
    state = _load_128k_state(run_dir)
    _check_run_binding(run_dir, state, run_id)
    active = state["active_dispatch"]
    if active is None:
        raise DispatchError("没有活动任务占用，无需恢复")
    if active["task_id"] != task_id:
        raise DispatchError(f"任务编号与活动任务不匹配：{task_id} ≠ {active['task_id']}")
    completed_state = _auto_complete_active(run_dir, state, Path(backup_root))
    if completed_state is not None:
        return completed_state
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
    child.add_argument("--task-id", default=None)
    child.add_argument("--packet", default=None)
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
            info = start_dispatch(
                run_dir,
                args.task_id,
                Path(args.packet) if args.packet else None,
                args.window_id,
                Path(args.backup_root),
                run_id=run_id,
            )
            print(json.dumps(info, ensure_ascii=False, indent=2))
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
