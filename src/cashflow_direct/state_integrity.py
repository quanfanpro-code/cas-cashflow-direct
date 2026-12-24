from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path

from cashflow_direct.versions import AI_REVIEW_ROUND_PROTOCOL_VERSION


def _records_by_id(records: object, key: str = "component_id") -> dict[str, object]:
    if not isinstance(records, (list, tuple)):
        return {}
    result: dict[str, object] = {}
    for record in records:
        if not isinstance(record, Mapping):
            continue
        record_id = str(record.get(key, "")).strip()
        if record_id:
            result[record_id] = record
    return result


def _load_table(connection: sqlite3.Connection, table: str) -> dict[str, object]:
    return {
        str(record_id): json.loads(payload_json)
        for record_id, payload_json in connection.execute(
            f'SELECT record_id, payload_json FROM "{table}"'
        )
    }


def _canonical(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def assert_decision_store_consistent(
    run_dir: Path,
    state: Mapping[str, object],
    *,
    allow_finalized_recovery: bool = False,
) -> None:
    """阻止直接编辑运行状态绕过SQLite计算留痕。"""
    database = Path(run_dir) / "计算留痕数据" / "计算留痕.sqlite3"
    if not database.is_file() or "decisions" not in state:
        return
    with closing(sqlite3.connect(database)) as connection:
        stored_decisions = _load_table(connection, "classification_decision")
        stored_human = _load_table(connection, "human_decision")
    state_decisions = _records_by_id(state.get("decisions", ()))
    if stored_decisions and (
        set(stored_decisions) != set(state_decisions)
        or any(
            _canonical(stored_decisions[record_id])
            != _canonical(state_decisions[record_id])
            for record_id in stored_decisions
        )
    ):
        raise RuntimeError("运行状态与计算留痕不一致：分类决定可能被直接修改")

    state_human = _records_by_id(state.get("human_decisions", ()))
    if stored_human and (
        set(stored_human) != set(state_human)
        or any(
            _canonical(stored_human[record_id]) != _canonical(state_human[record_id])
            for record_id in stored_human
        )
    ):
        raise RuntimeError("运行状态与计算留痕不一致：人工决定可能被直接修改")

    pending = [
        record
        for record in state_decisions.values()
        if not bool(record.get("resolved")) and not bool(record.get("excluded"))
    ]
    if pending:
        has_ai = any(
            str(record.get("decision_action", ""))
            in {
                "ai_review",
                "double_ai_review",
                "ai_double_followup_review",
                "ai_third_review",
            }
            for record in pending
        )
        expected_stage = "waiting_ai" if has_ai else "waiting_human"
        actual_stage = str(state.get("stage", ""))
        finalized_recovery = (
            allow_finalized_recovery
            and actual_stage == "finalized"
            and bool(state.get("overall_status"))
            and bool(state.get("workbook_path"))
        )
        if actual_stage != expected_stage and not finalized_recovery:
            raise RuntimeError(
                "运行阶段与待处理事项不一致：运行状态可能被直接修改"
            )


def assert_ai_batch_manifest_consistent(
    run_dir: Path,
    state: Mapping[str, object],
) -> dict[str, object] | None:
    """核对磁盘AI当前有效批次与运行状态、当前运行编号归属一致。"""
    path = Path(run_dir) / "计算留痕数据" / "AI当前有效批次.json"
    state_manifest = state.get("ai_batch_manifest")
    if not path.is_file():
        if isinstance(state_manifest, Mapping) and state_manifest.get("batch_id"):
            raise RuntimeError("AI当前有效批次文件缺失，不能仅凭运行状态自报批次导入")
        return None
    manifest = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(manifest, dict):
        raise RuntimeError("AI当前有效批次文件格式异常，不能混用批次")
    run_id = str(state.get("run_id", ""))
    if run_id and str(manifest.get("run_id", "")) != run_id:
        raise RuntimeError("AI当前有效批次run_id与当前运行归属不一致，拒绝导入旧运行批次")
    if manifest.get("protocol_version") != AI_REVIEW_ROUND_PROTOCOL_VERSION:
        raise RuntimeError("AI当前有效批次协议版本过旧或缺失，不能沿用旧批次")
    active_files = [str(v) for v in manifest.get("active_files", ())]
    file_sha256 = manifest.get("file_sha256")
    if not isinstance(file_sha256, Mapping):
        raise RuntimeError("AI当前有效批次缺少文件内容哈希记录")
    trace_dir = Path(run_dir) / "计算留痕数据"
    for name in active_files:
        expected_hash = str(file_sha256.get(name, ""))
        target = trace_dir / name
        if not expected_hash or not target.is_file():
            raise RuntimeError("AI当前有效批次文件缺失或未登记内容哈希：" + name)
        actual_hash = hashlib.sha256(target.read_bytes()).hexdigest()
        if actual_hash != expected_hash:
            raise RuntimeError("AI当前有效批次实际文件内容哈希不一致，拒绝导入：" + name)
    if isinstance(state_manifest, Mapping):
        for key in ("generation", "batch_id", "protocol_version", "file_sha256"):
            if manifest.get(key) != state_manifest.get(key):
                raise RuntimeError("AI当前有效批次与运行状态记录不一致：" + key)
        for key in ("task_ids", "active_files"):
            if sorted(manifest.get(key, ())) != sorted(state_manifest.get(key, ())):
                raise RuntimeError("AI当前有效批次任务或文件与运行状态不一致：" + key)
    tasks = state.get("ai_tasks")
    if isinstance(tasks, (list, tuple)) and tasks:
        task_map = {
            str(item.get("task_id")): item for item in tasks if isinstance(item, Mapping)
        }
        active_ids = {str(v) for v in manifest.get("task_ids", ())}
        if not active_ids.issubset(task_map):
            raise RuntimeError("AI当前有效批次包含不属于当前运行的任务编号")
        batches = manifest.get("batches")
        if isinstance(batches, list):
            active_files = set(manifest.get("active_files", ()))
            for batch in batches:
                if not isinstance(batch, Mapping):
                    raise RuntimeError("AI当前有效批次明细格式异常")
                members = [str(v) for v in batch.get("task_ids", ())]
                if not set(members).issubset(active_ids):
                    raise RuntimeError("AI批次明细包含非当前放行任务")
                if batch.get("file") not in active_files:
                    raise RuntimeError("AI批次明细文件不在当前放行文件内")
                rounds = {
                    str(
                        "A" if "；独立复核A：" in str(task_map[m].get("context", ""))
                        else "B" if "；独立复核B：" in str(task_map[m].get("context", ""))
                        else "C" if "；独立复核C：" in str(task_map[m].get("context", ""))
                        else "other"
                    )
                    for m in members
                    if m in task_map
                }
                if len(rounds) > 1:
                    raise RuntimeError("同一AI批次混发多个互盲轮次，拒绝使用")
    return manifest
