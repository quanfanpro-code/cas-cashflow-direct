"""互盲复核派发一致性核验：核对窗口、会话、批次与任务对应关系，不读取平台日志。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path


def _match_windows(
    task_id: str,
    windows: Sequence[Mapping[str, object]],
    batch_id: str = "",
) -> list[Mapping[str, object]]:
    matched = []
    for window in windows:
        ids = [str(v) for v in window.get("task_ids", ())] if isinstance(window.get("task_ids"), (list, tuple)) else []
        single_id = str(window.get("task_id", "") or "").strip()
        if task_id in ids or (single_id and single_id == task_id):
            matched.append(window)
    return matched


def verify_blind_execution(
    *,
    task_packets: Mapping[str, Path | str],
    result_rows: Mapping[str, Mapping[str, object]],
    result_path: Path | str,
    windows: Sequence[Mapping[str, object]],
    batch_by_task: Mapping[str, str] | None = None,
    dispatches: Sequence[Mapping[str, object]] | None = None,
    top_batch_id: str = "",
    run_id: str = "",
) -> dict[str, dict[str, object]]:
    """核对窗口、会话与具体任务及有效批次的一致性；宿主真实隔离由执行层负责，不声称已核查平台。"""
    batch_map = dict(batch_by_task or {})
    window_list = [w for w in windows if isinstance(w, Mapping)]
    registered = [
        d for d in (dispatches or ())
        if isinstance(d, Mapping) and (not run_id or not d.get("run_id") or str(d.get("run_id")) == run_id)
    ]
    proofs: dict[str, dict[str, object]] = {}

    for task_id, _row in result_rows.items():
        outcome: dict[str, object] = {"verified": False, "session_id": "", "window_id": "", "reason": ""}
        proofs[task_id] = outcome
        if not str(task_packets.get(task_id, "") or "").strip():
            outcome["reason"] = "缺少任务对应的原任务包记录"
            continue
        candidates = _match_windows(task_id, window_list, batch_map.get(task_id, ""))
        if len(candidates) != 1:
            outcome["reason"] = "未唯一匹配绑定具体任务的执行窗口会话派发记录"
            continue
        window = candidates[0]
        session_id = str(window.get("session_id", "")).strip()
        window_id = str(window.get("window_id", "")).strip()
        outcome["session_id"] = session_id
        outcome["window_id"] = window_id
        if not window_id or not session_id or "/" in session_id or "\\" in session_id or ".." in session_id:
            outcome["reason"] = "缺少独立会话或窗口标识，或会话标识含非法路径字符"
            continue
        valid_batches = {v for v in (batch_map.get(task_id, ""), str(top_batch_id or "")) if v}
        window_batch = str(window.get("batch_id", "") or "").strip()
        if window_batch and (not valid_batches or window_batch not in valid_batches):
            outcome["reason"] = "执行窗口批次与当前有效批次不一致"
            continue
        if run_id and window.get("run_id") and str(window.get("run_id")) != run_id:
            outcome["reason"] = "执行窗口记录run_id与当前运行不一致"
            continue
        related = [
            d for d in registered
            if task_id in [str(v) for v in d.get("task_ids", ())] or str(d.get("task_id", "") or "") == task_id
        ]
        if related:
            usable = [
                d for d in related
                if not str(d.get("batch_id", "") or "").strip() or str(d.get("batch_id", "")).strip() in valid_batches
            ]
            win_related = [d for d in usable if str(d.get("window_id", "")).strip() == window_id]
            if not win_related:
                outcome["reason"] = "执行窗口与事前登记派发记录或有效批次不一致，疑似篡改派发"
                continue
            if not any(
                not str(d.get("session_id", "") or "").strip()
                or str(d.get("session_id", "") or "").strip() == session_id
                for d in win_related
            ):
                outcome["reason"] = "执行会话与事前登记派发记录不一致，疑似篡改派发"
                continue
        outcome["verified"] = True
        outcome["reason"] = "派发窗口、会话与具体任务对应关系一致"

    by_business_session: dict[tuple[str, str], list[str]] = {}
    window_rounds: dict[str, set[str]] = {}
    by_window: dict[str, list[str]] = {}
    for task_id, outcome in proofs.items():
        if outcome["verified"]:
            row = result_rows[task_id]
            session_id = str(outcome["session_id"])
            window_id = str(outcome["window_id"])
            by_business_session.setdefault((str(row.get("component_id", "")), session_id), []).append(task_id)
            window_rounds.setdefault(window_id, set()).add(str(row.get("review_round", "")))
            by_window.setdefault(window_id, []).append(task_id)
    duplicated: set[str] = set()
    for group in by_business_session.values():
        if len(set(group)) > 1:
            duplicated.update(group)
    for window_id, rounds in window_rounds.items():
        if len(rounds) > 1:
            duplicated.update(by_window[window_id])
    for task_id in duplicated:
        proofs[task_id]["verified"] = False
        proofs[task_id]["reason"] = "同一业务跨互盲轮次共用会话或同一窗口混发多轮，不能冒充独立双人"
    return proofs
