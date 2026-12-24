"""合成宿主 Read/Write 已完成事件，供互盲分轮测试模拟真实执行，不触碰真实宿主日志。"""

from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

from cashflow_direct.pipeline import _load_state, import_ai_results

PROJECT = "合成互盲项目"


def packet_for(run_dir: Path, task_id: str) -> Path:
    state = _load_state(Path(run_dir))
    manifest = state.get("ai_batch_manifest", {})
    trace = Path(run_dir) / "计算留痕数据"
    for batch in manifest.get("batches", ()):
        if task_id in [str(v) for v in batch.get("task_ids", ())]:
            return trace / str(batch["file"])
    files = [str(v) for v in manifest.get("active_files", ())]
    if len(files) == 1:
        return trace / files[0]
    raise AssertionError(f"找不到任务当前放行任务包：{task_id}")


def session_log_path(host_root: Path, session_id: str, project: str = PROJECT) -> Path:
    return Path(host_root) / project / f"{session_id}.jsonl"


def append_session_steps(
    host_root: Path,
    session_id: str,
    steps: list[tuple[str, dict]],
    project: str = PROJECT,
) -> Path:
    path = session_log_path(host_root, session_id, project)
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    base = len(existing)
    lines: list[str] = []
    for index, (name, args) in enumerate(steps, start=1):
        call_id = f"{session_id}-call-{base + index}"
        lines.append(json.dumps({
            "sessionId": session_id,
            "type": "function_call",
            "id": call_id,
            "name": name,
            "arguments": json.dumps(args, ensure_ascii=False),
        }, ensure_ascii=False))
        lines.append(json.dumps({
            "sessionId": session_id,
            "type": "function_call_result",
            "status": "completed",
            "callId": call_id,
            "result": "ok",
        }, ensure_ascii=False))
    path.write_text("\n".join([*existing, *lines]) + "\n", encoding="utf-8")
    return path


def run_with_proof(
    run_dir: Path,
    result_path: Path,
    payloads: list[dict],
    *,
    work_dir: Path,
    windows: list[dict] | None = None,
    session_id: str | None = None,
    window_id: str | None = None,
    run_kw: dict | None = None,
) -> object:
    """合成每个任务先读放行任务包再写结果文件的宿主记录后调用 import_ai_results。"""
    run_dir = Path(run_dir)
    result_path = Path(result_path)
    host_root = Path(work_dir) / "host_projects"
    project = PROJECT
    content = result_path.read_text(encoding="utf-8-sig")
    task_ids = [str(row["task_id"]) for row in payloads]

    if windows is None:
        if session_id is not None:
            windows = [{
                "window_id": window_id or f"W-{session_id}",
                "session_id": session_id,
                "project_name": project,
                "task_ids": task_ids,
            }]
        else:
            windows = [
                {
                    "window_id": f"W-{tid}",
                    "session_id": f"S-{tid}",
                    "project_name": project,
                    "task_ids": [tid],
                }
                for tid in task_ids
            ]

    for window in windows:
        sid = str(window["session_id"])
        wid_tasks = {str(v) for v in window.get("task_ids", ())}
        covered = [tid for tid in task_ids if tid in wid_tasks]
        if not covered:
            continue
        steps: list[tuple[str, dict]] = [
            ("Read", {"file_path": str(packet_for(run_dir, tid))})
            for tid in covered
        ]
        steps.append(("Write", {"file_path": str(result_path), "content": content}))
        append_session_steps(host_root, sid, steps, str(window.get("project_name") or project))

    kwargs = dict(run_kw or {})
    with mock.patch(
        "cashflow_direct.互盲执行证明.default_host_log_root",
        return_value=host_root,
    ):
        return import_ai_results(
            run_dir,
            result_path,
            execution_windows=windows,
            **kwargs,
        )
