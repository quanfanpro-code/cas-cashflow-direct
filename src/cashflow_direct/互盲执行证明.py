"""互盲复核只读执行证明：核对宿主会话中的真实读取与直接写入事件，不保存原始日志。"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path

_SESSION_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


def _norm_path(value: object) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return os.path.normcase(str(Path(text).expanduser().resolve()))
    except (OSError, ValueError):
        return os.path.normcase(os.path.abspath(text))


def _canonical(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def default_host_log_root() -> Path:
    base = os.environ.get("USERPROFILE") or str(Path.home())
    return Path(base) / ".workbuddy" / "projects"


def _session_file(host_root: Path, session_id: str, project_name: str = "") -> Path | None:
    if not _SESSION_ID_PATTERN.fullmatch(session_id) or ".." in session_id:
        return None
    root = Path(host_root).resolve()
    try:
        if project_name:
            if project_name in {".", ".."} or "/" in project_name or "\\" in project_name:
                return None
            candidate = (root / project_name / f"{session_id}.jsonl").resolve()
            if candidate.parent.parent != root or candidate.parent.name != project_name:
                return None
            return candidate if candidate.is_file() else None
        matches = []
        for candidate in root.glob(f"*/{session_id}.jsonl"):
            resolved = candidate.resolve()
            if resolved.parent.parent == root and resolved.is_file():
                matches.append(resolved)
        return matches[0] if len(matches) == 1 else None
    except OSError:
        return None


def _completed_tool_events(path: Path, session_id: str) -> list[tuple[int, int, str, dict, str]]:
    calls: list[tuple[int, str, dict, str]] = []
    results: dict[str, list[int]] = {}
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        return []
    for index, raw in enumerate(lines):
        if not raw.strip():
            continue
        try:
            event = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if not event.get("sessionId") or str(event.get("sessionId")) != session_id:
            continue
        event_type = event.get("type")
        if event_type == "function_call" and event.get("name") in {"Read", "Write"}:
            call_id = str(event.get("callId") or event.get("id") or "")
            raw_args = event.get("arguments")
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except json.JSONDecodeError:
                continue
            if call_id and isinstance(args, dict):
                calls.append((index, str(event["name"]), args, call_id))
        elif event_type == "function_call_result" and event.get("status") == "completed":
            results.setdefault(str(event.get("callId") or ""), []).append(index)

    paired: list[tuple[int, int, str, dict, str]] = []
    for call_index, name, args, call_id in calls:
        later = [idx for idx in results.get(call_id, ()) if idx > call_index]
        if later:
            paired.append((call_index, min(later), name, args, call_id))
    paired.sort(key=lambda item: item[0])
    return paired


def _written_rows(content: object) -> list[dict]:
    if not isinstance(content, str) or not content.strip():
        return []
    text = content.lstrip("\ufeff")
    try:
        whole = json.loads(text)
    except json.JSONDecodeError:
        whole = None
    if isinstance(whole, dict):
        return [whole]
    if isinstance(whole, list):
        return [item for item in whole if isinstance(item, dict)]
    rows = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            rows.append(item)
    return rows


def _content_has_row(content: object, expected: Mapping[str, object]) -> bool:
    expected_json = _canonical(dict(expected))
    task_id = expected.get("task_id")
    for row in _written_rows(content):
        if row.get("task_id") == task_id and _canonical(row) == expected_json:
            return True
    return False


def _match_windows(
    task_id: str,
    windows: Sequence[Mapping[str, object]],
    batch_id: str,
) -> list[Mapping[str, object]]:
    matched = []
    for window in windows:
        ids = [str(v) for v in window.get("task_ids", ())] if isinstance(window.get("task_ids"), (list, tuple)) else []
        single_id = str(window.get("task_id", ""))
        window_batch = str(window.get("batch_id", ""))
        if task_id in ids or (single_id and single_id == task_id) or (batch_id and window_batch and window_batch == batch_id):
            matched.append(window)
    if not matched and len(windows) == 1:
        window = windows[0]
        if not window.get("task_ids") and not window.get("task_id") and not window.get("batch_id"):
            matched = [window]
    return matched


def verify_blind_execution(
    *,
    task_packets: Mapping[str, Path | str],
    result_rows: Mapping[str, Mapping[str, object]],
    result_path: Path | str,
    windows: Sequence[Mapping[str, object]],
    batch_by_task: Mapping[str, str] | None = None,
) -> dict[str, dict[str, object]]:
    """返回各任务的执行证明核验结果；只保留会话/窗口标识，不写回原始日志内容。"""
    root = Path(default_host_log_root())
    batch_map = dict(batch_by_task or {})
    packet_norm = {task_id: _norm_path(path) for task_id, path in task_packets.items()}
    result_norm = _norm_path(result_path)
    proofs: dict[str, dict[str, object]] = {}
    event_cache: dict[Path, list[tuple[int, int, str, dict, str]]] = {}

    for task_id, row in result_rows.items():
        outcome: dict[str, object] = {"verified": False, "session_id": "", "window_id": "", "reason": ""}
        proofs[task_id] = outcome
        candidates = _match_windows(task_id, windows, batch_map.get(task_id, ""))
        if len(candidates) != 1:
            outcome["reason"] = "未唯一匹配执行窗口记录"
            continue
        window = candidates[0]
        session_id = str(window.get("session_id", "")).strip()
        window_id = str(window.get("window_id", "")).strip()
        outcome["session_id"] = session_id
        outcome["window_id"] = window_id
        packet_norm_value = packet_norm.get(task_id, "")
        if not session_id or not window_id or not packet_norm_value:
            outcome["reason"] = "缺少会话、窗口或任务包标识"
            continue
        session_file = _session_file(root, session_id, str(window.get("project_name", "")))
        if session_file is None:
            outcome["reason"] = "会话文件不存在或路径超出宿主项目目录边界"
            continue
        if session_file not in event_cache:
            event_cache[session_file] = _completed_tool_events(session_file, session_id)
        events = event_cache[session_file]
        reads = [
            item for item in events
            if item[2] == "Read" and _norm_path(item[3].get("file_path")) == packet_norm_value
        ]
        found = False
        for read in reads:
            for write in events:
                if write[0] <= read[1] or write[2] != "Write":
                    continue
                if _norm_path(write[3].get("file_path")) != result_norm:
                    continue
                if _content_has_row(write[3].get("content"), row):
                    found = True
                    break
            if found:
                break
        if found:
            outcome["verified"] = True
            outcome["reason"] = "会话内按序读取派发任务并直接写入相符结果"
        else:
            outcome["reason"] = "会话内无先读取本批次任务再直接写入导入结果的已完成配对记录"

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
