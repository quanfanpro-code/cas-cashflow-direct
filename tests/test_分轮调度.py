from __future__ import annotations

import json
from pathlib import Path

import pytest

import cashflow_direct.pipeline as p
from cashflow_direct.cli import main as cli_main
from cashflow_direct.pipeline import (
    confirm_cash_scope,
    import_ai_results,
    run_classification,
    run_preflight,
)
from scripts.串行上下文调度 import (
    DispatchError,
    complete_dispatch,
    handoff,
    initialize,
    recover_dispatch,
    start_dispatch,
    status as scheduler_status,
)
from tests.fixture_factory import mark_dictionary_complete, write_ai_end_to_end_case
from tests.test_pipeline import _structured_ai_payload
from tests.互盲合成辅助 import run_with_proof


def _start_blind_run(tmp_path: Path, name: str = "case") -> Path:
    root = tmp_path / name
    root.mkdir()
    source = write_ai_end_to_end_case(root)
    preflight = run_preflight([source], ("1000000", "750000", "50000"), root)
    confirm_cash_scope(preflight.run_dir, preflight.recommended_cash_decisions)
    mark_dictionary_complete(preflight.run_dir)
    run_classification(preflight.run_dir)
    return preflight.run_dir


def _write_result(path: Path, payloads: list[dict]) -> Path:
    path.write_text(
        "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in payloads),
        encoding="utf-8-sig",
    )
    return path


def _packet_rows(run_dir: Path, filename: str) -> list[dict]:
    raw = (run_dir / "计算留痕数据" / filename).read_text(encoding="utf-8-sig")
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


def _make_session_log(
    host_root: Path,
    project_name: str,
    session_id: str,
    steps: list[tuple[str, dict]],
) -> Path:
    project_dir = host_root / project_name
    project_dir.mkdir(parents=True, exist_ok=True)
    path = project_dir / f"{session_id}.jsonl"
    events: list[dict] = []
    for index, (name, args) in enumerate(steps, start=1):
        call_id = f"call-{session_id}-{index}"
        events.append({
            "sessionId": session_id,
            "timestamp": 1000 + index * 10,
            "type": "function_call",
            "id": call_id,
            "name": name,
            "arguments": json.dumps(args, ensure_ascii=False),
        })
        events.append({
            "sessionId": session_id,
            "timestamp": 1001 + index * 10,
            "type": "function_call_result",
            "status": "completed",
            "callId": call_id,
            "result": "ok",
        })
    path.write_text(
        "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in events),
        encoding="utf-8",
    )
    return path


def _win(window_id: str, session_id: str, task_ids: list[str], project: str = "虚构项目") -> dict:
    return {
        "window_id": window_id,
        "session_id": session_id,
        "project_name": project,
        "task_ids": task_ids,
    }


def test_初次A先于B放行且批次与导入归属严格核对(tmp_path: Path) -> None:
    run_dir = _start_blind_run(tmp_path)
    state = p._load_state(run_dir)
    manifest = json.loads(
        (run_dir / "计算留痕数据" / "AI当前有效批次.json").read_text(encoding="utf-8-sig")
    )
    assert manifest["run_id"] == state["run_id"]
    active_rows = [
        row
        for name in manifest["active_files"]
        for row in _packet_rows(run_dir, name)
    ]
    assert active_rows
    assert all("；独立复核A：" in row["context"] for row in active_rows)
    assert not {row["task_id"] for row in active_rows} & set(manifest.get("deferred_task_ids", ()))

    tasks = state["ai_tasks"]
    task_a = next(t for t in tasks if "；独立复核A：" in t["context"])
    task_b = next(t for t in tasks if "；独立复核B：" in t["context"])
    row_a = _structured_ai_payload(task_a)
    row_a["batch_id"] = manifest["task_batch_ids"][task_a["task_id"]]

    wrong_run = {**row_a, "run_id": "OTHER-RUN", "reviewer_id": "换名也不收"}
    bad_path = _write_result(tmp_path / "错run.jsonl", [wrong_run])
    rejected = import_ai_results(run_dir, bad_path, strict_rounds=True)
    assert rejected.status != "AI 已完成"
    assert not state.get("ai_task_attempts", {}).get(task_a["task_id"])
    assert task_a["task_id"] not in {
        item["task_id"] for item in p._load_state(run_dir)["structured_ai_validation"]["valid_results"]
    }

    a_path = _write_result(tmp_path / "A结果.jsonl", [row_a])
    imported_a = run_with_proof(
        run_dir, a_path, [row_a], work_dir=tmp_path,
        run_kw={"run_id": state["run_id"], "batch_id": row_a["batch_id"], "strict_rounds": True},
    )
    assert imported_a.status == "AI 未完成"
    after_a = p._load_state(run_dir)
    assert task_a["task_id"] in {
        item["task_id"] for item in after_a["structured_ai_validation"]["valid_results"]
    }
    manifest_b = after_a["ai_batch_manifest"]
    b_rows = [
        row
        for name in manifest_b["active_files"]
        for row in _packet_rows(run_dir, name)
    ]
    assert b_rows and all("；独立复核B：" in row["context"] for row in b_rows)
    b_batch_id = manifest_b["task_batch_ids"][task_b["task_id"]]
    assert b_batch_id != row_a["batch_id"]

    stale_a = {**_structured_ai_payload(task_b), "batch_id": row_a["batch_id"], "run_id": state["run_id"]}
    stale_path = _write_result(tmp_path / "过期批次.jsonl", [stale_a])
    stale_result = import_ai_results(run_dir, stale_path, strict_rounds=True)
    assert stale_result.status != "AI 已完成"
    assert task_b["task_id"] not in {
        item["task_id"] for item in p._load_state(run_dir)["structured_ai_validation"]["valid_results"]
    }


def test_当前有效批次文件被换运行后拒绝导入(tmp_path: Path) -> None:
    run_dir = _start_blind_run(tmp_path)
    trace = run_dir / "计算留痕数据"
    manifest_path = trace / "AI当前有效批次.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    manifest["run_id"] = "被替换的运行"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8-sig")
    task = p._load_state(run_dir)["ai_tasks"][0]
    result_path = _write_result(tmp_path / "任意.jsonl", [_structured_ai_payload(task)])
    with pytest.raises(RuntimeError, match="批次|归属|run_id"):
        import_ai_results(run_dir, result_path)


def test_无进展重复导入不生成新批号和重复批次文件(tmp_path: Path) -> None:
    run_dir = _start_blind_run(tmp_path)
    state = p._load_state(run_dir)
    bad_task = state["ai_tasks"][0]
    bad_path = _write_result(tmp_path / "坏.jsonl", [{"task_id": bad_task["task_id"]}])
    import_ai_results(run_dir, bad_path)
    first_state = p._load_state(run_dir)
    first_gen = first_state["ai_batch_manifest"]["generation"]
    first_files = tuple(first_state["ai_batch_manifest"]["active_files"])
    trace_files = set((run_dir / "计算留痕数据").glob("AI重发请求_*.jsonl"))

    import_ai_results(run_dir, bad_path)
    second_state = p._load_state(run_dir)
    assert second_state["ai_batch_manifest"]["generation"] == first_gen
    assert tuple(second_state["ai_batch_manifest"]["active_files"]) == first_files
    assert set((run_dir / "计算留痕数据").glob("AI重发请求_*.jsonl")) == trace_files


def test_只读执行证明核验真实读写配对与路径边界(tmp_path: Path, monkeypatch) -> None:
    from cashflow_direct.互盲执行证明 import verify_blind_execution

    host_root = tmp_path / "projects"
    monkeypatch.setattr("cashflow_direct.互盲执行证明.default_host_log_root", lambda: host_root)
    packet = tmp_path / "任务包.jsonl"
    packet.write_text('{"task_id":"T-A"}\n', encoding="utf-8-sig")
    result_path = tmp_path / "结果.jsonl"
    row = {"task_id": "T-A", "answer": "相同结论"}
    result_path.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
    _make_session_log(host_root, "项目甲", "S-001", [
        ("Read", {"file_path": str(packet)}),
        ("Write", {"file_path": str(result_path), "content": json.dumps(row, ensure_ascii=False)}),
    ])
    windows = [_win("W-1", "S-001", ["T-A"], "项目甲")]
    proofs = verify_blind_execution(
        task_packets={"T-A": packet},
        result_rows={"T-A": row},
        result_path=result_path,
        windows=windows,
    )
    assert proofs["T-A"]["verified"] is True

    escaped = verify_blind_execution(
        task_packets={"T-A": packet},
        result_rows={"T-A": row},
        result_path=result_path,
        windows=[_win("W-2", "../../outside", ["T-A"], "项目甲")],
    )
    assert escaped["T-A"]["verified"] is False

    mismatch_path = tmp_path / "另一结果.jsonl"
    mismatch_path.write_text(json.dumps({**row, "answer": "改写"}), encoding="utf-8")
    mismatch = verify_blind_execution(
        task_packets={"T-A": packet},
        result_rows={"T-A": {**row, "answer": "改写"}},
        result_path=mismatch_path,
        windows=windows,
    )
    assert mismatch["T-A"]["verified"] is False


def test_有独立来源相同结论可放行同会话换名拒绝且C单独成批(tmp_path: Path, monkeypatch) -> None:
    host_root_patch = tmp_path / "fake_projects"
    monkeypatch.setattr("cashflow_direct.互盲执行证明.default_host_log_root", lambda: host_root_patch)
    run_dir = _start_blind_run(tmp_path, "positive")
    state = p._load_state(run_dir)
    task_a = next(t for t in state["ai_tasks"] if "；独立复核A：" in t["context"])
    task_b = next(t for t in state["ai_tasks"] if "；独立复核B：" in t["context"])
    manifest = state["ai_batch_manifest"]
    packet_a = run_dir / "计算留痕数据" / manifest["active_files"][0]
    payload_a = _structured_ai_payload(task_a)
    host_root = tmp_path / "fake_projects"
    result_a_path = tmp_path / "结果A.jsonl"
    result_b_path = tmp_path / "结果B.jsonl"
    _write_result(result_a_path, [payload_a])
    _make_session_log(host_root, "项目", "SESS-A", [
        ("Read", {"file_path": str(packet_a)}),
        ("Write", {"file_path": str(result_a_path), "content": json.dumps(payload_a, ensure_ascii=False)}),
    ])
    imported_a = import_ai_results(
        run_dir, result_a_path, strict_rounds=True,
        execution_windows=[_win("WIN-A", "SESS-A", [task_a["task_id"]], "项目")],
    )
    assert imported_a.status == "AI 未完成"

    packet_b_name = imported_a.active_batch_files[0]
    payload_b = _structured_ai_payload(task_b)
    payload_b["reviewer_id"] = "另一个不同名字"
    _write_result(result_b_path, [payload_b])
    _make_session_log(host_root, "项目", "SESS-B", [
        ("Read", {"file_path": str(run_dir / "计算留痕数据" / packet_b_name)}),
        ("Write", {"file_path": str(result_b_path), "content": json.dumps(payload_b, ensure_ascii=False)}),
    ])
    imported_b = import_ai_results(
        run_dir, result_b_path, strict_rounds=True,
        execution_windows=[_win("WIN-B", "SESS-B", [task_b["task_id"]], "项目")],
    )
    assert imported_b.status == "AI 已完成"
    after_b = p._load_state(run_dir)
    decision = after_b["decisions"][0]
    assert decision["decision_source"] == "ai_blind_consensus_decision"
    assert decision["decision_action"] == "automatic_fill"

    negative_dir = _start_blind_run(tmp_path, "negative")
    neg_state = p._load_state(negative_dir)
    neg_a = next(t for t in neg_state["ai_tasks"] if "；独立复核A：" in t["context"])
    neg_b = next(t for t in neg_state["ai_tasks"] if "；独立复核B：" in t["context"])
    neg_packet_a = negative_dir / "计算留痕数据" / neg_state["ai_batch_manifest"]["active_files"][0]
    neg_a_payload = _structured_ai_payload(neg_a)
    _write_result(result_a_path, [neg_a_payload])
    _make_session_log(host_root, "项目", "SESS-SAME", [
        ("Read", {"file_path": str(neg_packet_a)}),
        ("Write", {"file_path": str(result_a_path), "content": json.dumps(neg_a_payload, ensure_ascii=False)}),
    ])
    import_ai_results(
        negative_dir, result_a_path, strict_rounds=True,
        execution_windows=[_win("WIN-A1", "SESS-SAME", [neg_a["task_id"]], "项目")],
    )
    neg_b_manifest = p._load_state(negative_dir)["ai_batch_manifest"]
    neg_b_packet = negative_dir / "计算留痕数据" / neg_b_manifest["active_files"][0]
    neg_b_payload = _structured_ai_payload(neg_b)
    neg_b_payload["reviewer_id"] = "冒充另一个复核人"
    _write_result(result_b_path, [neg_b_payload])
    with (host_root / "项目" / "SESS-SAME.jsonl").open("a", encoding="utf-8") as handle:
        for idx, (name, args) in enumerate([
            ("Read", {"file_path": str(neg_b_packet)}),
            ("Write", {"file_path": str(result_b_path), "content": json.dumps(neg_b_payload, ensure_ascii=False)}),
        ], start=10):
            cid = f"extra-{idx}"
            handle.write(json.dumps({"sessionId": "SESS-SAME", "timestamp": idx * 100, "type": "function_call", "id": cid, "name": name, "arguments": json.dumps(args, ensure_ascii=False)}, ensure_ascii=False) + "\n")
            handle.write(json.dumps({"sessionId": "SESS-SAME", "timestamp": idx * 100 + 1, "type": "function_call_result", "status": "completed", "callId": cid}, ensure_ascii=False) + "\n")

    imported_neg_b = import_ai_results(
        negative_dir, result_b_path, strict_rounds=True,
        execution_windows=[_win("WIN-B2", "SESS-SAME", [neg_b["task_id"]], "项目")],
    )
    neg_after = p._load_state(negative_dir)
    assert neg_b["task_id"] not in {
        item["task_id"] for item in neg_after["structured_ai_validation"]["valid_results"]
    }
    assert imported_neg_b.status != "AI 已完成" or neg_after["decisions"][0]["decision_source"] != "ai_blind_consensus_decision"
    active_rounds = set()
    for name in neg_after["ai_batch_manifest"]["active_files"]:
        for row in _packet_rows(negative_dir, name):
            for slot in ("A", "B", "C"):
                if f"；独立复核{slot}：" in row["context"]:
                    active_rounds.add(slot)
    assert active_rounds <= {"C"}


def test_128K调度绑定运行轮换硬拦截与无进展循环恢复(tmp_path: Path) -> None:
    run_dir = tmp_path / "run128"
    trace = run_dir / "计算留痕数据"
    trace.mkdir(parents=True)
    (trace / "运行状态.json").write_text(
        json.dumps({"run_id": "RUN-128", "stage": "waiting_ai"}), encoding="utf-8-sig"
    )
    backup = tmp_path / "backup"
    initialize(run_dir, "128K", "model", backup, run_id="RUN-128")
    packet = trace / "批次.jsonl"
    packet.write_text('{"task_id":"T1","run_id":"RUN-128"}\n', encoding="utf-8-sig")

    with pytest.raises(DispatchError, match="run_id|运行"):
        initialize(run_dir, "128K", "model", backup, run_id="OTHER")

    for index in range(3):
        start_dispatch(run_dir, "T1", packet, f"W{index}", backup, run_id="RUN-128")
        recover_dispatch(run_dir, "T1", "窗口退出", backup, run_id="RUN-128")
    with pytest.raises(DispatchError, match="无进展|循环|重复"):
        start_dispatch(run_dir, "T1", packet, "W-loop", backup, run_id="RUN-128")

    # 三次技术重试（共三次执行）不被循环门禁提前拦死；有进展后计数清零
    run2 = tmp_path / "run20"
    (run2 / "计算留痕数据").mkdir(parents=True)
    (run2 / "计算留痕数据" / "运行状态.json").write_text(
        json.dumps({"run_id": "RUN-20", "stage": "waiting_ai"}), encoding="utf-8-sig"
    )
    initialize(run2, "128K", "model", backup, run_id="RUN-20")
    packet2 = run2 / "计算留痕数据" / "批次.jsonl"
    packet2.write_text('{"task_id":"T20","run_id":"RUN-20"}\n', encoding="utf-8-sig")
    for index in range(20):
        task_id = f"task-{index}"
        start_dispatch(run2, task_id, packet2, f"w-{index}", backup, run_id="RUN-20")
        result = run2 / f"r-{index}.jsonl"
        result.write_text("{}\n", encoding="utf-8-sig")
        complete_dispatch(run2, task_id, result, packet2, backup, run_id="RUN-20")
    assert scheduler_status(run2)["rotation_required"] is True
    with pytest.raises(DispatchError, match="轮换|交接"):
        start_dispatch(run2, "task-20", packet2, "w-20", backup, run_id="RUN-20")
    handoff(run2, backup)
    start_dispatch(run2, "task-20", packet2, "w-20", backup, run_id="RUN-20")
    recover_dispatch(run2, "task-20", "清理", backup, run_id="RUN-20")

    (run2 / "计算留痕数据" / "运行状态.json").write_text(
        json.dumps({"run_id": "OTHER-RUN", "stage": "waiting_ai"}), encoding="utf-8-sig"
    )
    with pytest.raises(DispatchError, match="run_id|运行"):
        status_checked(run2)


def status_checked(run_dir: Path) -> dict:
    return scheduler_status(run_dir)


def test_短状态提示下一步且full保持原结构(tmp_path: Path, capsys) -> None:
    trace = tmp_path / "计算留痕数据"
    trace.mkdir()
    (trace / "运行状态.json").write_text(
        json.dumps({"run_id": "R-SHORT", "stage": "waiting_ai"}), encoding="utf-8-sig"
    )
    assert cli_main(["status", "--run-dir", str(tmp_path)]) == 0
    short = json.loads(capsys.readouterr().out)
    assert short["next_step"]
    assert "ai_batch_error" in short or short["next_step"]
    assert cli_main(["status", "--run-dir", str(tmp_path), "--full"]) == 0
    assert json.loads(capsys.readouterr().out)["run_id"] == "R-SHORT"
