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
    preflight = run_preflight([source], ("1000000", "50000", "10000"), root)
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


def test_128K仅放行首包其余延后且短状态区分总待办与当前包(tmp_path: Path) -> None:
    from dataclasses import asdict

    run_dir = tmp_path / "r128"
    (run_dir / "计算留痕数据").mkdir(parents=True)
    tasks = [
        p.AITask(
            task_id=f"AI-{i:03d}",
            component_id=f"C-{i:03d}",
            context="普通分类任务",
            original_item="原项目",
            system_item_id="CFO-01",
            rule_evidence="",
            candidate_item_ids=("CFO-01",),
        )
        for i in range(30)
    ]
    state: dict = {"run_id": "RUN-128", "context_mode": "128K", "stage": "waiting_ai"}
    files1 = p._write_active_ai_batches(
        run_dir, state, tasks, reason="测试", stem="AI复核请求", initial=True,
    )
    manifest = state["ai_batch_manifest"]
    assert len(files1) == 1
    assert len(manifest["task_ids"]) == 25
    assert len(manifest["deferred_task_ids"]) == 5
    assert set(manifest["task_ids"]).isdisjoint(manifest["deferred_task_ids"])
    assert len(manifest["batches"]) == 1 and manifest["signature"]

    files2 = p._write_active_ai_batches(
        run_dir, state, tasks, reason="测试", stem="AI复核请求",
    )
    assert files2 == files1
    assert state["ai_batch_manifest"]["generation"] == 1

    state["ai_tasks"] = [asdict(t) for t in tasks]
    short = p.build_short_progress(state)
    assert short["ai_todo_count"] == 30
    assert short["ai_active_todo_count"] == 25
    assert set(short["pending_task_ids"]) == set(manifest["task_ids"])
    assert not set(short["pending_task_ids"]) & set(manifest["deferred_task_ids"])

    state_1m: dict = {"run_id": "RUN-1M", "context_mode": "1M"}
    p._write_active_ai_batches(
        run_dir, state_1m, tasks, reason="1M", initial=True,
    )
    assert len(state_1m["ai_batch_manifest"]["task_ids"]) == 30
    assert not state_1m["ai_batch_manifest"]["deferred_task_ids"]


def test_128K技术重复错误不耗机会且回执用总待办并保留三次出口(tmp_path: Path) -> None:
    from tests.fixture_factory import write_ai_batch_case
    from tests.互盲合成辅助 import packet_for

    root = tmp_path / "case128"
    root.mkdir()
    source = write_ai_batch_case(root, 2)
    pre = run_preflight(
        [source], ("1000000", "50000", "10000"), root / "out", context_mode="128K",
    )
    confirm_cash_scope(pre.run_dir, pre.recommended_cash_decisions)
    mark_dictionary_complete(pre.run_dir)
    run_classification(pre.run_dir)
    run_dir = pre.run_dir
    run_id = p._load_state(run_dir)["run_id"]
    backup = tmp_path / "backup128"
    initialize(run_dir, "128K", "m", backup, run_id=run_id)

    state0 = p._load_state(run_dir)
    task_a1 = next(
        t for t in state0["ai_tasks"]
        if t["task_id"] in set(state0["ai_batch_manifest"]["task_ids"])
        and "；独立复核A：" in t["context"]
    )
    packet0 = packet_for(run_dir, task_a1["task_id"])
    start_dispatch(run_dir, task_a1["task_id"], packet0, "W-init", backup, run_id=run_id)
    row1 = {**_structured_ai_payload(task_a1), "run_id": run_id}
    path1 = _write_result(tmp_path / "首次A.jsonl", [row1])
    imported = run_with_proof(run_dir, path1, [row1], work_dir=tmp_path, run_kw={"run_id": run_id})
    assert row1["task_id"] in {
        v["task_id"] for v in p._load_state(run_dir)["structured_ai_validation"]["valid_results"]
    }, imported.errors

    s1 = p._load_state(run_dir)
    recover_dispatch(run_dir, task_a1["task_id"], "切换当前包", backup, run_id=run_id)
    valid_now = {v["task_id"] for v in s1["structured_ai_validation"]["valid_results"]}
    active_ids1 = list(s1["ai_batch_manifest"]["task_ids"])
    task_b = next(t for t in s1["ai_tasks"] if t["task_id"] in active_ids1 and t["task_id"] not in valid_now)
    tb_id = task_b["task_id"]
    packet1 = packet_for(run_dir, tb_id)
    start_dispatch(run_dir, tb_id, packet1, "W-now", backup, run_id=run_id)

    total_tasks = len(s1["ai_tasks"])
    expected_todo = total_tasks - 1
    assert expected_todo < total_tasks

    empty_path = _write_result(tmp_path / "空.jsonl", [])
    res_empty = import_ai_results(run_dir, empty_path)
    assert res_empty.missing_count == expected_todo

    bad_json = tmp_path / "坏格式.jsonl"
    bad_json.write_text("{坏JSON\n[1,2]\n", encoding="utf-8")
    import_ai_results(run_dir, bad_json)

    wrong_batch_row = {
        **{k: v for k, v in _structured_ai_payload(task_b).items()},
        "run_id": run_id,
        "batch_id": "过期批次-X",
    }
    import_ai_results(run_dir, _write_result(tmp_path / "错批行.jsonl", [wrong_batch_row]))
    res_reject = import_ai_results(run_dir, empty_path, batch_id="不存在的批次编号")
    assert res_reject.status != "AI 已完成"
    assert res_reject.missing_count == expected_todo
    assert p._load_state(run_dir)["ai_task_attempts"] == {}

    row_b = {
        **_structured_ai_payload(task_b),
        "run_id": run_id,
        "batch_id": s1["ai_batch_manifest"]["task_batch_ids"][tb_id],
    }
    dup_path = _write_result(tmp_path / "重复行.jsonl", [row_b, dict(row_b)])
    import_ai_results(run_dir, dup_path)
    after_dup = p._load_state(run_dir)
    assert tb_id not in {v["task_id"] for v in after_dup["structured_ai_validation"]["valid_results"]}
    assert after_dup["ai_task_attempts"] == {}

    gen_before = after_dup["ai_batch_manifest"]["generation"]
    files_before = tuple(after_dup["ai_batch_manifest"]["active_files"])
    bad1 = _write_result(tmp_path / "无效1.jsonl", [{"task_id": tb_id}])
    import_ai_results(run_dir, bad1)
    assert p._load_state(run_dir)["ai_task_attempts"].get(tb_id) == 1
    import_ai_results(run_dir, bad1)
    after_same = p._load_state(run_dir)
    assert after_same["ai_task_attempts"][tb_id] == 1
    assert after_same["ai_batch_manifest"]["generation"] == gen_before
    assert tuple(after_same["ai_batch_manifest"]["active_files"]) == files_before

    for idx in (2, 3):
        changed = _write_result(
            tmp_path / f"无效{idx}.jsonl", [{"task_id": tb_id, "reason": f"第{idx}种错误内容"}],
        )
        res_last = import_ai_results(run_dir, changed)
    after3 = p._load_state(run_dir)
    assert after3["ai_task_attempts"][tb_id] == 3
    assert tb_id in after3["ai_terminal_failure_ids"]
    assert res_last.missing_count == expected_todo - 1
