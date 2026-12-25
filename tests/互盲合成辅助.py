"""构造互盲分轮测试的派发窗口记录，直接交由 import_ai_results 校验，不模拟宿主日志。"""

from __future__ import annotations

from pathlib import Path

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
    """按测试给定的窗口会话分配直接传入派发记录调用 import_ai_results。"""
    run_dir = Path(run_dir)
    result_path = Path(result_path)
    project = PROJECT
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

    return import_ai_results(
        run_dir,
        result_path,
        execution_windows=windows,
        **dict(run_kw or {}),
    )
