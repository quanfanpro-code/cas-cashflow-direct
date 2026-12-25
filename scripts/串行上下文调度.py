"""128K 串行上下文窗口调度外壳。

只管理调度占用、哈希与短状态，不是业务真相：任务完成与否以运行状态、
SQLite 和原 JSONL 为准。除交接按需读取 build_short_progress 外不调用业务计算模块。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

PROJECT_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = str(PROJECT_ROOT / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)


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


def _business_next_step(run_dir: Path, business: dict[str, Any]) -> str:
    from cashflow_direct.pipeline import build_short_progress

    return str(build_short_progress(business, run_dir).get("next_step") or "")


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


SEMANTIC_PREFIXES = {"dictionary": "科目语义待判断_", "summary": "摘要语义待判断_"}


def _semantic_section(business: dict[str, Any], kind: str) -> dict[str, Any]:
    section = business.get("account_dictionary" if kind == "dictionary" else "summary_semantics")
    return section if isinstance(section, dict) else {}


def _semantic_ids(business: dict[str, Any], kind: str) -> set[str]:
    return {
        str(t["task_id"])
        for t in _semantic_section(business, kind).get("tasks", ()) or ()
        if isinstance(t, dict) and t.get("task_id")
    }


def _semantic_kind(business: dict[str, Any], packet: Path, task_ids: Sequence[str]) -> str | None:
    ids = {str(v) for v in task_ids if str(v)}
    for kind in ("dictionary", "summary"):
        known = _semantic_ids(business, kind)
        if ids and known and ids.issubset(known):
            return kind
    ai_ids = {str(t["task_id"]) for t in business.get("ai_tasks", ()) or () if isinstance(t, dict) and t.get("task_id")}
    if ids and not (ids & ai_ids):
        for kind, prefix in SEMANTIC_PREFIXES.items():
            if packet.name.startswith(prefix):
                return kind
    return None


def _semantic_accepted_ids(section: dict[str, Any], kind: str) -> set[str]:
    if kind == "dictionary":
        return {
            str(v["task_id"]) for v in section.get("valid_results", ()) or ()
            if isinstance(v, dict) and v.get("task_id")
        }
    done = {
        str(r.get("summary")) for r in section.get("results", ()) or ()
        if isinstance(r, dict) and r.get("status") in ("agent_complete", "agent_insufficient")
    }
    return {
        str(t["task_id"]) for t in section.get("tasks", ()) or ()
        if isinstance(t, dict) and t.get("task_id") and str(t.get("summary", "")) in done
    }


def _semantic_missing_acceptance(business: dict[str, Any], kind: str, check_ids: Sequence[str]) -> list[str]:
    known = _semantic_ids(business, kind)
    accepted = _semantic_accepted_ids(_semantic_section(business, kind), kind)
    return [tid for tid in check_ids if tid not in known or tid not in accepted]


def _semantic_result_file(run_dir: Path, section: dict[str, Any], check_ids: Sequence[str]) -> Path | None:
    locations = section.get("import_locations")
    if not isinstance(locations, dict):
        return None
    for tid in check_ids:
        loc = locations.get(tid)
        name = Path(str(loc.get("file", "") or "")).name if isinstance(loc, dict) else ""
        if not name:
            continue
        for candidate in (_trace_dir(run_dir) / name, Path(run_dir) / name):
            if candidate.is_file():
                return candidate
    return None


def _active_packet_ids(active: dict[str, Any]) -> list[str]:
    ids = [str(v) for v in active.get("packet_task_ids", ()) or () if str(v)]
    if ids:
        return ids
    pkt = Path(str(active.get("packet_path", "") or ""))
    return _packet_task_ids_from_rows(pkt) if pkt.is_file() else []


def _check_semantic_packet(run_dir: Path, business: dict[str, Any], kind: str, pkt: Path) -> list[str]:
    pattern = rf"{re.escape(SEMANTIC_PREFIXES[kind])}第\d+批\.jsonl"
    if not re.fullmatch(pattern, pkt.name) or pkt.resolve() != (_trace_dir(run_dir) / pkt.name).resolve() or not pkt.is_file():
        raise DispatchError("指定语义任务包不是留痕目录下对应批次的原始文件（禁止改名、同名异目录或伪造包）")
    sha_map = _semantic_section(business, kind).get("batch_sha256")
    sha_map = sha_map if isinstance(sha_map, dict) else {}
    if sha_map and (pkt.name not in sha_map or sha256_file(pkt) != str(sha_map[pkt.name])):
        raise DispatchError(f"原语义任务包哈希与当前批次记录不一致或不在批次清单内，文件可能被改动：{pkt.name}")
    file_ids = _packet_task_ids_from_rows(pkt)
    if not file_ids or not set(file_ids).issubset(_semantic_ids(business, kind)):
        raise DispatchError("语义任务包内编号不属于当前语义任务清单，禁止未知编号")
    return file_ids


def _semantic_start_params(
    run_dir: Path,
    business: dict[str, Any],
    tid: str | None,
    pkt: Path | None,
) -> tuple[str, Path, list[str], None] | None:
    stage = str(business.get("stage", "") or "")
    stage_kinds = {"waiting_dictionary": "dictionary", "waiting_summary_semantics": "summary"}
    if pkt is not None:
        named_kind = next((k for k, p in SEMANTIC_PREFIXES.items() if pkt.name.startswith(p)), None)
        kind = named_kind or (
            _semantic_kind(business, pkt, _packet_task_ids_from_rows(pkt) or ([tid] if tid else []))
            if pkt.is_file() else None
        )
        if kind is None:
            return None
        if stage in ("waiting_component_structure_ai", "waiting_component_structure_confirmation") or (
            business.get("component_structure_requests") and stage not in stage_kinds
        ):
            raise DispatchError("存在未处理业务组成结构待办，结构未完成前不得用显式语义包绕过；请先按 status 处理结构")
        if stage in stage_kinds and kind != stage_kinds[stage]:
            raise DispatchError(f"指定语义包不属于当前阶段（当前 {stage}，指定 {kind}），禁止跨阶段混用")
        file_ids = _check_semantic_packet(run_dir, business, kind, pkt)
        accepted = _semantic_accepted_ids(_semantic_section(business, kind), kind)
        unfinished = [v for v in file_ids if v not in accepted]
        if not unfinished:
            next_text = _business_next_step(run_dir, business)
            raise DispatchError(
                "指定语义任务包内任务均已由程序接收完成，无需重复开始"
                + (f"；下一步：{next_text}" if next_text else "")
            )
        if tid is not None and tid not in file_ids:
            raise DispatchError("任务编号不属于指定语义任务包")
        if tid is not None and tid in accepted:
            raise DispatchError("指定语义任务编号已由程序接收完成，请开始剩余待办")
        return tid or unfinished[0], pkt, file_ids, None

    if business.get("component_structure_requests"):
        raise DispatchError("存在未处理的业务组成结构待办，无显式包时不自动派发语义任务；请先按 status 给出的下一步处理结构待办")
    kinds = {"waiting_dictionary": ("dictionary", "summary"), "waiting_summary_semantics": ("summary", "dictionary")}.get(
        stage, (),
    )
    for kind in kinds:
        if business.get("account_dictionary_completed" if kind == "dictionary" else "summary_semantics_completed"):
            continue
        section = _semantic_section(business, kind)
        accepted = _semantic_accepted_ids(section, kind)
        sha_map = section.get("batch_sha256") if isinstance(section.get("batch_sha256"), dict) else {}
        prefix = re.escape(SEMANTIC_PREFIXES[kind])
        names = (
            sorted(str(n) for n in sha_map if re.fullmatch(rf"{prefix}第\d+批\.jsonl", str(n)))
            if sha_map
            else sorted(p.name for p in _trace_dir(run_dir).glob(f"{SEMANTIC_PREFIXES[kind]}第*.jsonl"))
        )
        for name in names:
            candidate = _trace_dir(run_dir) / name
            if not candidate.is_file():
                raise DispatchError(f"批次清单中的语义任务包文件缺失：{name}，不能跳过该包选后续批；请先恢复原始任务包")
            file_ids = _check_semantic_packet(run_dir, business, kind, candidate)
            pending_ids = [v for v in file_ids if v not in accepted]
            if tid is not None:
                if tid not in file_ids:
                    continue
                if tid in accepted:
                    raise DispatchError("指定语义任务编号已由程序接收完成，请开始剩余待办")
                if pending_ids:
                    return tid, candidate, file_ids, None
            elif pending_ids:
                return pending_ids[0], candidate, file_ids, None
    return None


def _new_result_path(run_dir: Path) -> Path:
    while True:
        candidate = _trace_dir(run_dir) / f"结果_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.jsonl"
        if not candidate.exists():
            return candidate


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

    semantic_params = _semantic_start_params(run_dir, business, tid, pkt)
    if semantic_params is not None:
        return semantic_params

    stage = str(business.get("stage", "") or "")
    if pkt is None and tid is None and stage in ("waiting_dictionary", "waiting_summary_semantics"):
        kind = "dictionary" if stage == "waiting_dictionary" else "summary"
        remaining_n = len(_semantic_section(business, kind).get("missing_ids", ()) or ())
        next_text = _business_next_step(run_dir, business)
        if not remaining_n:
            raise DispatchError(
                f"当前阶段语义任务均已由程序接收完成，无需重复开始；下一步：{next_text or '执行 classify 继续分类'}"
            )
        raise DispatchError(
            f"当前阶段语义尚缺 {remaining_n} 项但未匹配到可开始的原始批次文件，请核对批次文件与 status"
            + (f"；下一步：{next_text}" if next_text else "")
        )

    if manifest is None:
        raw_manifest = business.get("ai_batch_manifest")
        if isinstance(raw_manifest, dict) and raw_manifest:
            m_batches = [b for b in raw_manifest.get("batches", ()) or () if isinstance(b, dict)]
            ai_file_names = (
                {str(v) for v in raw_manifest.get("active_files", ()) or ()}
                | {str(v) for v in raw_manifest.get("superseded_files", ()) or ()}
                | {str(b.get("file")) for b in m_batches if b.get("file")}
            )
            ai_task_ids = (
                {str(t.get("task_id")) for t in business.get("ai_tasks", ()) or () if isinstance(t, dict) and t.get("task_id")}
                | {str(v) for v in raw_manifest.get("task_ids", ()) or ()}
                | {str(v) for b in m_batches for v in b.get("task_ids", ()) or ()}
            )
            expired_ai_packet = pkt is not None and (
                pkt.name in ai_file_names or pkt.name.startswith("AI") or (tid is not None and tid in ai_task_ids)
            )
            expired_ai_tid = pkt is None and tid is not None and tid in ai_task_ids
            if pkt is None or tid is None or expired_ai_packet or expired_ai_tid:
                next_text = _business_next_step(run_dir, business)
                raise DispatchError(
                    "当前AI批次清单无有效 active_files 放行包，禁止用已过期AI包当普通包或自动选包"
                    + (f"；下一步：{next_text}" if next_text else "；请执行 status 核对")
                )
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
    validation_map = business.get("structured_ai_validation") or {}
    valid_ids = {
        str(item.get("task_id"))
        for item in validation_map.get("valid_results", ()) or ()
        if isinstance(item, dict)
    }
    terminal_ids = {str(v) for v in business.get("ai_terminal_failure_ids", ()) or ()} | {
        str(v) for v in validation_map.get("terminal_failure_ids", ()) or ()
    }
    unverified_ids = {str(v) for v in business.get("ai_unverified_task_ids", ()) or ()} | {
        str(v) for v in validation_map.get("unverified_ids", ()) or ()
    }
    closed_ids = valid_ids | terminal_ids | unverified_ids

    def unfinished_first(candidates: Sequence[str]) -> str | None:
        uniq = list(dict.fromkeys(str(v) for v in candidates if str(v)))
        return next((v for v in uniq if v not in closed_ids), None)

    def load_active(name: str) -> tuple[Path, dict[str, Any], list[str]]:
        batch = batch_by_file.get(name) or {}
        pkt = _trace_dir(run_dir) / name
        if not pkt.is_file():
            raise DispatchError("当前放行AI任务包文件不存在")
        _check_manifest_hash(pkt, file_sha_map)
        return pkt, batch, [str(v) for v in batch.get("task_ids", ()) or ()]

    def check_ai_task(tid_: str, batch: dict[str, Any]) -> None:
        # 统一在开始阶段校验放行状态与轮次，不再留到完成后拦截
        if tid_ in closed_ids:
            raise DispatchError(f"任务编号 {tid_} 已接收或已终止/未核实关闭，不属于未完成编号，禁止重复派发")
        if tid_ in deferred_ids or (released_ids and tid_ not in released_ids):
            raise DispatchError("任务编号属于后轮或未放行任务，禁止拿后轮编号开前轮")
        pkt_round = str(batch.get("round", "") or "")
        task_round = rounds_by_task.get(tid_, "")
        if pkt_round in ("A", "B", "C") and task_round in ("A", "B", "C") and pkt_round != task_round:
            raise DispatchError("任务编号轮次与任务包轮次不一致，禁止跨轮次派发")

    if pkt is None and tid is None:
        if business.get("component_structure_requests"):
            next_text = _business_next_step(run_dir, business)
            raise DispatchError(
                "存在未处理的业务组成结构待办，凭证结构优先，无显式包时不自动派发AI任务"
                + (f"；下一步：{next_text}" if next_text else "；请先按 status 给出的下一步处理结构待办")
            )
        for name in active_files:
            cand_pkt, cand_batch, b_tasks = load_active(name)
            candidates = b_tasks or _packet_task_ids_from_rows(cand_pkt)
            cand_tid = unfinished_first(candidates)
            if cand_tid is None:
                continue
            check_ai_task(cand_tid, cand_batch)
            return cand_tid, cand_pkt, candidates or [cand_tid], manifest
        scope_ids = released_ids or {str(v) for b in batches for v in b.get("task_ids", ()) or ()}
        accepted = len(scope_ids & valid_ids)
        next_text = _business_next_step(run_dir, business)
        raise DispatchError(
            f"当前放行AI任务包内任务均已闭合，无可自动开始的新任务（已收{accepted}/范围内{len(scope_ids)}），禁止重复派发；"
            f"下一步：{next_text or '执行 status 查看当前进度'}"
        )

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
        next_text = _business_next_step(run_dir, business)
        raise DispatchError(
            "指定AI任务包不属于当前放行批次或已过期，禁止开始（不挪用旧批结果）"
            + (f"；下一步：{next_text}" if next_text else "；请用调度开始自动选取当前未完成包")
        )
    # AI任务包路径解析后必须严格等于留痕目录下的放行原件
    if pkt.resolve() != (_trace_dir(run_dir) / pkt.name).resolve():
        raise DispatchError("指定AI任务包不是留痕目录下的放行原件，禁止同名异目录绕过")
    pkt, batch, b_tasks = load_active(pkt.name)
    packet_ids = b_tasks or _packet_task_ids_from_rows(pkt)
    if tid is None:
        tid = unfinished_first(packet_ids)
        if not tid:
            next_text = _business_next_step(run_dir, business)
            raise DispatchError(
                "指定AI任务包内任务均已接收或关闭，无需重复开始"
                + (f"；下一步：{next_text}" if next_text else "；请执行 status 查看下一步")
            )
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
    check_ids = _active_packet_ids(active)
    kind = _semantic_kind(business, Path(str(active.get("packet_path", "") or "")), check_ids or [str(active.get("task_id", ""))])
    if kind is not None:
        ids = check_ids or [str(active["task_id"])]
        if _semantic_missing_acceptance(business, kind, ids):
            return None
        result = _semantic_result_file(run_dir, _semantic_section(business, kind), ids)
    else:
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
            raise DispatchError("存在活动任务，禁止开始第二个任务；若已提交结果，请先确认原 import-* 已接收并登记完成，或按恢复处理")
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
    suggested_result = _new_result_path(run_dir)
    kind = _semantic_kind(business, packet, packet_ids or [task_id])
    import_name = (
        {"dictionary": "import-dictionary", "summary": "import-summary"}.get(kind)
        or ("import-component-ai" if packet.name.startswith("业务组成") else "import-ai")
    )
    runner = Path(__file__).resolve().parent / "run_cashflow_direct.py"
    run_dir_abs = run_dir.resolve()
    import_command = f'"{sys.executable}" "{runner}" {import_name} --run-dir "{run_dir_abs}" --result-path "{suggested_result}"'
    task_ids = list(packet_ids or [task_id]) or [task_id]
    batch_id = str((manifest or {}).get("batch_id", "") or "")
    next_step = f"读取原任务包 {packet.name} 并将结果写入未占用的新文件后执行导入命令；被原导入程序接收后才算完成"
    if import_name == "import-ai":
        context = next(
            (str(t.get("context", "")) for t in business.get("ai_tasks", ()) or () if isinstance(t, dict) and str(t.get("task_id")) == str(task_id)),
            "",
        )
        batch_round = next(
            (str(b.get("round", "") or "") for b in (manifest or {}).get("batches", ()) or () if isinstance(b, dict) and str(b.get("file")) == packet.name),
            "",
        )
        blind_round = batch_round if batch_round in ("A", "B", "C") else _round_label_of(context)
        if blind_round in ("A", "B", "C"):
            next_step = (
                f"当前为互盲{blind_round}轮：主控必须先在实际隔离上下文派发本次任务，再用 record-ai-dispatch 传入真实 --session-id、--window-id "
                "以及本回执 task_ids、batch_id 绑定真实派发后，写入新结果文件并执行 import_command；没有真实派发不得编造标识"
            )
        else:
            next_step = f"读取原任务包 {packet.name} 并将结果写入未占用的新文件后直接执行 import_command（单次任务无需额外会话凭据）；被原导入程序接收后才算完成"
    active: dict[str, Any] = {
        "task_id": task_id,
        "window_id": window_id,
        "packet_path": str(packet),
        "packet_sha256": packet_sha,
        "started_at": _now(),
        "run_id": bound_run_id,
        "valid_count_at_start": len((business.get("structured_ai_validation") or {}).get("valid_results", ()) or ()),
        "packet_task_ids": list(packet_ids or []),
        "suggested_result_path": str(suggested_result),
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
        "suggested_result_path": str(suggested_result),
        "import_command": import_command,
        "task_ids": task_ids,
        "batch_id": batch_id,
        "next_step": next_step,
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
    check_ids = _active_packet_ids(active) or [task_id]
    packet_path = Path(str(active.get("packet_path", "") or ""))
    semantic_kind = _semantic_kind(business, packet_path, check_ids)
    if semantic_kind is not None:
        missing_acc = _semantic_missing_acceptance(business, semantic_kind, check_ids)
        if missing_acc:
            raise DispatchError(
                f"运行状态中本语义包仍有 {len(missing_acc)} 项未获程序接收（如 {missing_acc[:3]}），不能仅凭结果文件登记完成；"
                "请先执行对应 import-dictionary / import-summary 并确认结果被接受"
            )
        return _finish_completion(run_dir, state, task_id, result, business_anchor, backup_root)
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
    if rotation:
        next_step = "先执行交接轮换主控窗口"
    else:
        next_step = _business_next_step(run_dir, _business_state(run_dir)) or (
            "完成当前活动任务并经原导入接受后登记完成"
            if state.get("active_dispatch")
            else "可开始下一批串行任务（可不传--task-id和--packet自动选取）"
        )
    return {
        "context_mode": state["context_mode"],
        "model_binding": state.get("model_binding"),
        "active_dispatch": state.get("active_dispatch"),
        "business_anchor": state.get("business_anchor"),
        "controller_dispatch_count": count,
        "rotation_required": rotation,
        "next_step": next_step,
    }


def handoff(run_dir: Path, backup_root: Path | None = None, run_id: str | None = None) -> dict[str, Any]:
    """生成新主控窗口的简短续作信息，并重置主控调度计数；只含当前包位置、规则与短回执。"""
    run_dir = Path(run_dir)
    state = _load_128k_state(run_dir)
    changed = _check_run_binding(run_dir, state, run_id)
    if backup_root is None:
        backup_root = Path.home() / "BackUp" / run_dir.name
    completed = _auto_complete_active(run_dir, state, Path(backup_root))
    if completed is not None:
        state = completed
    count = int(state.get("controller_dispatch_count", 0))
    active = state.get("active_dispatch") if isinstance(state.get("active_dispatch"), dict) else None
    current = (
        {
            "task_id": active.get("task_id"),
            "packet_path": active.get("packet_path"),
            "window_id": active.get("window_id"),
            "suggested_result_path": active.get("suggested_result_path"),
        }
        if active
        else None
    )
    business = _business_state(run_dir)
    stage = str(business.get("stage", "") or "")
    if current is not None:
        next_step = f"继续当前活动任务包 {Path(str(current['packet_path'])).name}，经原 import-* 接收后登记完成或开始下一包"
    else:
        try:
            from cashflow_direct.pipeline import build_short_progress

            next_step = str(build_short_progress(business, run_dir).get("next_step") or "")
        except ImportError:
            next_step = f"执行主程序 status --run-dir \"{run_dir}\" 查询当前下一步并按其处理"
    info = {
        "context_mode": state["context_mode"],
        "model_binding": state.get("model_binding"),
        "rotation_required": count >= CONTROLLER_DISPATCH_LIMIT,
        "current_packet": current,
        "rules": [
            "只处理当前指定的原任务包，不读取或夹带其他批次、前轮意见、答案或拟定结论",
            "同一时刻只执行一个任务包，由同模型独立会话处理，结果写入未占用的新文件",
            "须经原 import-* 命令被程序接收才算完成，仅有结果文件不算完成",
            "科目/摘要语义导入无需 session-id 或读写日志；多轮互盲须先在真实隔离上下文派发并用 record-ai-dispatch 绑定真实会话与窗口标识，短回执不回传答案",
        ],
        "short_receipt": {
            "stage": stage,
            "controller_dispatch_count": 0,
            "next_step": next_step,
        },
    }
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
