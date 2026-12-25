from __future__ import annotations

import json
from pathlib import Path

import pytest

import cashflow_direct.pipeline as p
from cashflow_direct.cli import build_parser
from cashflow_direct.pipeline import (
    confirm_cash_scope,
    finalize_run,
    import_ai_results,
    record_ai_dispatch,
    run_classification,
    run_preflight,
)
from tests.fixture_factory import (
    mark_dictionary_complete,
    write_ai_batch_case,
    write_ai_end_to_end_case,
)
from tests.test_pipeline import _structured_ai_payload
from tests.互盲合成辅助 import run_with_proof, session_log_path


def _start_run(tmp_path: Path, name: str = "case", batch_count: int | None = None) -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    source = (
        write_ai_batch_case(root, batch_count)
        if batch_count is not None
        else write_ai_end_to_end_case(root)
    )
    preflight = run_preflight([source], ("1000000", "50000", "10000"), root)
    confirm_cash_scope(preflight.run_dir, preflight.recommended_cash_decisions)
    mark_dictionary_complete(preflight.run_dir)
    run_classification(preflight.run_dir)
    return preflight.run_dir


def _write_rows(path: Path, rows: list[dict]) -> Path:
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8-sig",
    )
    return path


def _task_of_round(state: dict, slot: str) -> dict:
    return next(t for t in state["ai_tasks"] if f"；独立复核{slot}：" in t["context"])


def _valid_ids(run_dir: Path) -> set[str]:
    return {
        item["task_id"]
        for item in p._load_state(run_dir)["structured_ai_validation"]["valid_results"]
    }


def test_默认导入同批混交AB且strict_rounds为False也不能拿互盲票(tmp_path: Path) -> None:
    run_dir = _start_run(tmp_path)
    state = p._load_state(run_dir)
    task_a = _task_of_round(state, "A")
    task_b = _task_of_round(state, "B")
    result_path = _write_rows(
        tmp_path / "混交AB.jsonl",
        [_structured_ai_payload(task_a), _structured_ai_payload(task_b)],
    )

    result = import_ai_results(run_dir, result_path, strict_rounds=False)

    after = p._load_state(run_dir)
    assert after["decisions"][0]["decision_source"] != "ai_blind_consensus_decision"
    assert task_b["task_id"] not in _valid_ids(run_dir)
    assert task_a["task_id"] not in _valid_ids(run_dir)
    assert result.status != "AI 已完成" or after["decisions"][0]["decision_source"] != "ai_blind_consensus_decision"
    manifest = after["ai_batch_manifest"]
    active_rounds = {
        "A" if "；独立复核A：" in t["context"] else "B" if "；独立复核B：" in t["context"] else "C"
        for t in after["ai_tasks"]
        if t["task_id"] in set(manifest["task_ids"])
    }
    assert len(active_rounds) <= 1


def test_无证明不传窗口且未登记调度时自报A与B均按无有效结果出口(tmp_path: Path) -> None:
    run_dir = _start_run(tmp_path)
    state = p._load_state(run_dir)
    task_a = _task_of_round(state, "A")
    task_b = _task_of_round(state, "B")

    path_a = _write_rows(tmp_path / "自报A.jsonl", [_structured_ai_payload(task_a)])
    first = import_ai_results(run_dir, path_a)
    assert first.status != "AI 已完成" or p._load_state(run_dir)["decisions"][0]["decision_source"] != "ai_blind_consensus_decision"
    assert task_a["task_id"] not in _valid_ids(run_dir)

    manifest = p._load_state(run_dir)["ai_batch_manifest"]
    assert task_a["task_id"] not in set(manifest["task_ids"])
    assert task_b["task_id"] not in _valid_ids(run_dir)
    after = p._load_state(run_dir)
    assert after["decisions"][0]["decision_source"] != "ai_blind_consensus_decision"


def test_不传窗口但查调度登记可核验否则走无有效结果出口(tmp_path: Path) -> None:
    run_dir = _start_run(tmp_path)
    state = p._load_state(run_dir)
    task_a = _task_of_round(state, "A")
    manifest = state["ai_batch_manifest"]
    batch_id = manifest["task_batch_ids"][task_a["task_id"]]
    row = {**_structured_ai_payload(task_a), "batch_id": batch_id, "run_id": state["run_id"]}
    result_path = _write_rows(tmp_path / "A调度.jsonl", [row])

    record_ai_dispatch(
        run_dir,
        window_id="WD-1",
        session_id="SD-1",
        task_ids=[task_a["task_id"]],
        batch_id=batch_id,
        packet_path=str(Path(packet_for_name(run_dir, manifest, task_a["task_id"]))),
    )
    host_root = tmp_path / "host_projects"
    trace_file = Path(packet_for_name(run_dir, manifest, task_a["task_id"]))
    from tests.互盲合成辅助 import append_session_steps
    append_session_steps(host_root, "SD-1", [
        ("Read", {"file_path": str(trace_file)}),
        ("Write", {"file_path": str(result_path), "content": result_path.read_text(encoding="utf-8-sig")}),
    ], "合成互盲项目")

    from unittest import mock
    with mock.patch("cashflow_direct.互盲执行证明.default_host_log_root", return_value=host_root):
        imported = import_ai_results(run_dir, result_path)
    assert task_a["task_id"] in _valid_ids(run_dir), imported.errors

    run2 = _start_run(tmp_path, "only_dispatch_no_log")
    s2 = p._load_state(run2)
    ta2 = _task_of_round(s2, "A")
    b2 = s2["ai_batch_manifest"]["task_batch_ids"][ta2["task_id"]]
    r2 = _write_rows(tmp_path / "A仅登记.jsonl", [{**_structured_ai_payload(ta2), "batch_id": b2}])
    record_ai_dispatch(run2, window_id="WD-9", session_id="SD-9", task_ids=[ta2["task_id"]], batch_id=b2)
    with mock.patch("cashflow_direct.互盲执行证明.default_host_log_root", return_value=host_root):
        import_ai_results(run2, r2)
    assert ta2["task_id"] not in _valid_ids(run2)


def packet_for_name(run_dir: Path, manifest: dict, task_id: str) -> Path:
    for batch in manifest["batches"]:
        if task_id in batch["task_ids"]:
            return run_dir / "计算留痕数据" / batch["file"]
    return run_dir / "计算留痕数据" / manifest["active_files"][0]


def test_后续轮提前交被拒绝且不清空已完成A与回执(tmp_path: Path) -> None:
    run_dir = _start_run(tmp_path)
    state = p._load_state(run_dir)
    task_a = _task_of_round(state, "A")
    task_b = _task_of_round(state, "B")

    early_path = _write_rows(tmp_path / "提前B.jsonl", [_structured_ai_payload(task_b)])
    run_with_proof(run_dir, early_path, [_structured_ai_payload(task_b)], work_dir=tmp_path, run_kw={"strict_rounds": False})
    assert task_b["task_id"] not in _valid_ids(run_dir)

    a_row = _structured_ai_payload(task_a)
    a_path = _write_rows(tmp_path / "正常A.jsonl", [a_row])
    imported_a = run_with_proof(run_dir, a_path, [a_row], work_dir=tmp_path)
    assert task_a["task_id"] in _valid_ids(run_dir), imported_a.errors

    before_state = p._load_state(run_dir)
    receipt_a = dict(before_state["ai_task_receipts"][task_a["task_id"]])
    active_after_a = set(before_state["ai_batch_manifest"]["task_ids"])

    repeat_b_path = _write_rows(tmp_path / "重复B与A.jsonl", [
        _structured_ai_payload(task_b), {**a_row, "reviewer_id": "换名"},
    ])
    run_with_proof(run_dir, repeat_b_path, [_structured_ai_payload(task_b)], work_dir=tmp_path, run_kw={"strict_rounds": False})

    after = p._load_state(run_dir)
    assert task_a["task_id"] in _valid_ids(run_dir)
    assert after["ai_task_receipts"][task_a["task_id"]] == receipt_a
    assert task_b["task_id"] not in _valid_ids(run_dir) or task_b["task_id"] in active_after_a
    assert task_a["task_id"] not in after["ai_task_attempts"] or after["ai_task_attempts"][task_a["task_id"]] == before_state["ai_task_attempts"].get(task_a["task_id"], 0)


def test_验证日志缺sessionId不计入票数且CLI禁止指定宿主目录(tmp_path: Path) -> None:
    run_dir = _start_run(tmp_path)
    state = p._load_state(run_dir)
    task_a = _task_of_round(state, "A")
    manifest = state["ai_batch_manifest"]
    packet = packet_for_name(run_dir, manifest, task_a["task_id"])
    payload = _structured_ai_payload(task_a)
    result_path = _write_rows(tmp_path / "缺sessionId.jsonl", [payload])

    host_root = tmp_path / "host_projects"
    log_file = session_log_path(host_root, "S-NOSESS")
    log_file.parent.mkdir(parents=True, exist_ok=True)
    events = [
        {"type": "function_call", "id": "c1", "name": "Read", "arguments": json.dumps({"file_path": str(packet)}, ensure_ascii=False)},
        {"type": "function_call_result", "status": "completed", "callId": "c1"},
        {"type": "function_call", "id": "c2", "name": "Write", "arguments": json.dumps({"file_path": str(result_path), "content": result_path.read_text(encoding="utf-8-sig")}, ensure_ascii=False)},
        {"type": "function_call_result", "status": "completed", "callId": "c2"},
    ]
    log_file.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n", encoding="utf-8")

    from unittest import mock
    with mock.patch("cashflow_direct.互盲执行证明.default_host_log_root", return_value=host_root):
        import_ai_results(
            run_dir, result_path,
            execution_windows=[{"window_id": "W-NOSESS", "session_id": "S-NOSESS", "project_name": "合成互盲项目", "task_ids": [task_a["task_id"]]}],
        )
    assert task_a["task_id"] not in _valid_ids(run_dir)

    with pytest.raises(SystemExit):
        build_parser().parse_args([
            "import-ai", "--run-dir", str(run_dir), "--result-path", str(result_path),
            "--host-log-root", str(tmp_path),
        ])


def test_同一窗口同会话同轮多业务允许且同业务跨轮同会话拒绝(tmp_path: Path) -> None:
    multi_dir = _start_run(tmp_path, "multi", batch_count=2)
    m_state = p._load_state(multi_dir)
    active_ids = set(m_state["ai_batch_manifest"]["task_ids"])
    a_tasks = [t for t in m_state["ai_tasks"] if t["task_id"] in active_ids and "；独立复核A：" in t["context"]]
    assert len(a_tasks) >= 2
    a_rows = [_structured_ai_payload(t) for t in a_tasks]
    multi_result = _write_rows(tmp_path / "同轮同窗口A.jsonl", a_rows)
    imported_multi = run_with_proof(
        multi_dir, multi_result, a_rows, work_dir=tmp_path / "multi_host",
        session_id="S-MULTI", window_id="W-MULTI",
    )
    for row in a_rows:
        assert row["task_id"] in _valid_ids(multi_dir), imported_multi.errors

    run_dir = _start_run(tmp_path, "same_session_cross_round")
    state = p._load_state(run_dir)
    task_a = _task_of_round(state, "A")
    task_b = _task_of_round(state, "B")
    a_row = _structured_ai_payload(task_a)
    a_path = _write_rows(tmp_path / "跨轮A.jsonl", [a_row])
    run_with_proof(run_dir, a_path, [a_row], work_dir=tmp_path, session_id="S-CROSS", window_id="W-A")

    b_row = {**_structured_ai_payload(task_b), "reviewer_id": "换名后的复核人"}
    b_path = _write_rows(tmp_path / "跨轮B.jsonl", [b_row])
    run_with_proof(run_dir, b_path, [b_row], work_dir=tmp_path, session_id="S-CROSS", window_id="W-B")
    assert task_b["task_id"] not in _valid_ids(run_dir)


def test_真两会话相同结论放行且证明绑定当前运行与批次哈希(tmp_path: Path) -> None:
    run_dir = _start_run(tmp_path)
    state = p._load_state(run_dir)
    task_a = _task_of_round(state, "A")
    task_b = _task_of_round(state, "B")

    a_row = _structured_ai_payload(task_a)
    a_path = _write_rows(tmp_path / "真两A.jsonl", [a_row])
    run_with_proof(run_dir, a_path, [a_row], work_dir=tmp_path, session_id="S-REAL-A", window_id="W-REAL-A")
    assert task_a["task_id"] in _valid_ids(run_dir)

    b_row = _structured_ai_payload(task_b)
    b_path = _write_rows(tmp_path / "真两B.jsonl", [b_row])
    run_with_proof(run_dir, b_path, [b_row], work_dir=tmp_path, session_id="S-REAL-B", window_id="W-REAL-B")
    after = p._load_state(run_dir)
    assert task_b["task_id"] in _valid_ids(run_dir)
    assert after["decisions"][0]["decision_source"] == "ai_blind_consensus_decision"

    proof_a = after["ai_execution_proofs"][task_a["task_id"]]
    assert proof_a.get("run_id") == state["run_id"]
    assert proof_a.get("packet_sha256")


def test_当前有效批次文件内容被改哈希不符即拒绝导入(tmp_path: Path) -> None:
    run_dir = _start_run(tmp_path)
    state = p._load_state(run_dir)
    task_a = _task_of_round(state, "A")
    manifest = state["ai_batch_manifest"]
    packet = packet_for_name(run_dir, manifest, task_a["task_id"])
    original = packet.read_bytes()
    packet.write_bytes(original + b"\n")

    payload = _structured_ai_payload(task_a)
    result_path = _write_rows(tmp_path / "哈希篡改.jsonl", [payload])
    with pytest.raises(RuntimeError, match="哈希|批次|一致"):
        run_with_proof(run_dir, result_path, [payload], work_dir=tmp_path)

    packet.write_bytes(original)
    ok = run_with_proof(run_dir, result_path, [payload], work_dir=tmp_path)
    assert task_a["task_id"] in _valid_ids(run_dir), ok.errors


def test_finalize与恢复核验互盲执行凭据拒绝删除或伪造证明(tmp_path: Path) -> None:
    run_dir = _start_run(tmp_path)
    state = p._load_state(run_dir)
    task_a = _task_of_round(state, "A")
    task_b = _task_of_round(state, "B")
    for task, sid in ((task_a, "S-FIN-A"), (task_b, "S-FIN-B")):
        row = _structured_ai_payload(task)
        path = _write_rows(tmp_path / f"fin_{sid}.jsonl", [row])
        imported = run_with_proof(run_dir, path, [row], work_dir=tmp_path, session_id=sid)
        assert task["task_id"] in _valid_ids(run_dir), imported.errors

    state_path = run_dir / "计算留痕数据" / "运行状态.json"
    original_bytes = state_path.read_bytes()
    base = json.loads(original_bytes.decode("utf-8-sig"))
    try:
        for mode in ("delete", "no_session", "wrong_run"):
            tampered = json.loads(json.dumps(base, ensure_ascii=False))
            if mode == "delete":
                tampered["ai_execution_proofs"].pop(task_b["task_id"], None)
            elif mode == "no_session":
                tampered["ai_execution_proofs"][task_b["task_id"]]["session_id"] = ""
            else:
                tampered["ai_execution_proofs"][task_b["task_id"]]["run_id"] = "OLD-RUN"
            state_path.write_text(json.dumps(tampered, ensure_ascii=False), encoding="utf-8-sig")
            with pytest.raises(RuntimeError, match="证明|凭据|互盲"):
                finalize_run(run_dir)
            with pytest.raises(RuntimeError, match="证明|凭据|互盲"):
                run_classification(run_dir)
    finally:
        state_path.write_bytes(original_bytes)


def test_CLI普通importai默认拦截混交且旧协议批次拒绝(tmp_path: Path, capsys) -> None:
    from cashflow_direct.cli import main as cli_main

    run_dir = _start_run(tmp_path)
    state = p._load_state(run_dir)
    task_a = _task_of_round(state, "A")
    task_b = _task_of_round(state, "B")
    mixed_path = _write_rows(tmp_path / "CLI混交.jsonl", [
        _structured_ai_payload(task_a), _structured_ai_payload(task_b),
    ])
    code = cli_main(["import-ai", "--run-dir", str(run_dir), "--result-path", str(mixed_path)])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] != "AI 已完成"
    assert _valid_ids(run_dir) == set()

    manifest_path = run_dir / "计算留痕数据" / "AI当前有效批次.json"
    disk_manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    disk_manifest["protocol_version"] = "2026-12-24-blind-round-v1"
    manifest_path.write_text(json.dumps(disk_manifest, ensure_ascii=False), encoding="utf-8-sig")
    state["ai_batch_manifest"]["protocol_version"] = "2026-12-24-blind-round-v1"
    p._save_state(run_dir, state)
    with pytest.raises(RuntimeError, match="协议|版本"):
        import_ai_results(run_dir, mixed_path)


def test_互盲任务三次无效仍走三次失败出口且同结果幂等(tmp_path: Path) -> None:
    run_dir = _start_run(tmp_path)
    state = p._load_state(run_dir)
    task_a = _task_of_round(state, "A")
    bad_path = _write_rows(tmp_path / "盲A坏行.jsonl", [{"task_id": task_a["task_id"]}])
    for _ in range(3):
        import_ai_results(run_dir, bad_path)
    after = p._load_state(run_dir)
    assert task_a["task_id"] in set(after["ai_terminal_failure_ids"])

    run2 = _start_run(tmp_path, "idempotent")
    s2 = p._load_state(run2)
    ta2 = _task_of_round(s2, "A")
    row = _structured_ai_payload(ta2)
    good_path = _write_rows(tmp_path / "幂等A.jsonl", [row])
    run_with_proof(run2, good_path, [row], work_dir=tmp_path)
    receipts1 = p._load_state(run2)["ai_task_receipts"]
    second = import_ai_results(run2, good_path)
    after2 = p._load_state(run2)
    assert second.status in {"AI 未完成", "AI 已完成"}
    assert ta2["task_id"] in _valid_ids(run2)
    assert after2["ai_task_receipts"][ta2["task_id"]] == receipts1[ta2["task_id"]]


def test_128K互盲首次核验失败停原包保留已通过且真实缺证走原流程(tmp_path: Path) -> None:
    from unittest import mock

    from scripts.串行上下文调度 import initialize, start_dispatch
    from tests.互盲合成辅助 import append_session_steps

    root = tmp_path / "case128blind"
    root.mkdir()
    source = write_ai_batch_case(root, 2)
    pre = run_preflight(
        [source], ("1000000", "50000", "10000"), root / "out", context_mode="128K",
    )
    confirm_cash_scope(pre.run_dir, pre.recommended_cash_decisions)
    mark_dictionary_complete(pre.run_dir)
    run_classification(pre.run_dir)
    run_dir = pre.run_dir
    s0 = p._load_state(run_dir)
    run_id = str(s0["run_id"])
    manifest0 = s0["ai_batch_manifest"]
    active_a = [
        t for t in s0["ai_tasks"]
        if t["task_id"] in set(manifest0["task_ids"]) and "；独立复核A：" in t["context"]
    ]
    assert len(active_a) >= 2
    ta1, ta2 = active_a[0], active_a[1]
    packet = packet_for_name(run_dir, manifest0, ta1["task_id"])

    backup = tmp_path / "b128"
    initialize(run_dir, "128K", "m", backup, run_id=run_id)
    start_dispatch(run_dir, ta1["task_id"], packet, "W-start", backup, run_id=run_id)

    r1 = {**_structured_ai_payload(ta1), "run_id": run_id, "batch_id": manifest0["task_batch_ids"][ta1["task_id"]]}
    r2 = {**_structured_ai_payload(ta2), "run_id": run_id, "batch_id": manifest0["task_batch_ids"][ta2["task_id"]]}
    result_path = _write_rows(tmp_path / "混合盲A.jsonl", [r1, r2])

    host_root = tmp_path / "host_projects"
    append_session_steps(host_root, "S-ONLY-1", [
        ("Read", {"file_path": str(packet)}),
        ("Write", {"file_path": str(result_path), "content": json.dumps(r1, ensure_ascii=False)}),
    ])
    windows = [
        {"window_id": "W-OK1", "session_id": "S-ONLY-1", "project_name": "合成互盲项目", "task_ids": [ta1["task_id"]]},
        {"window_id": "W-MISS2", "session_id": "S-NO-LOG-2", "project_name": "合成互盲项目", "task_ids": [ta2["task_id"]]},
    ]
    with mock.patch("cashflow_direct.互盲执行证明.default_host_log_root", return_value=host_root):
        res = import_ai_results(run_dir, result_path, execution_windows=windows)

    after = p._load_state(run_dir)
    m_after = after["ai_batch_manifest"]
    assert res.status == "AI 未完成"
    assert after["stage"] == "waiting_ai"
    assert ta1["task_id"] in _valid_ids(run_dir)
    assert ta2["task_id"] not in _valid_ids(run_dir)
    assert ta2["task_id"] not in set(after["ai_terminal_failure_ids"])
    assert ta2["task_id"] not in set(after["ai_unverified_task_ids"])
    assert after["ai_task_attempts"].get(ta2["task_id"], 0) == 0
    assert m_after["generation"] == manifest0["generation"]
    assert m_after["batch_id"] == manifest0["batch_id"]
    assert tuple(m_after["active_files"]) == tuple(manifest0["active_files"])
    assert ta2["task_id"] in set(m_after["task_ids"])
    assert res.missing_count == len(after["ai_tasks"]) - 1
    short = p.build_short_progress(after)
    assert short["ai_unverified_count"] == 1
    assert ta2["task_id"] in short["pending_task_ids"]
    err2 = next(e for e in res.errors if e.get("task_id") == ta2["task_id"])
    assert "会话" in str(err2["reason"]) and "原任务包" in (str(err2["reason"]) + str(err2["action"]))

    with mock.patch("cashflow_direct.互盲执行证明.default_host_log_root", return_value=host_root):
        res_repeat = import_ai_results(run_dir, result_path, execution_windows=windows)
    after_repeat = p._load_state(run_dir)
    assert res_repeat.status == "AI 未完成"
    assert after_repeat["ai_task_attempts"] == after["ai_task_attempts"]
    assert after_repeat["ai_batch_manifest"]["generation"] == manifest0["generation"]

    append_session_steps(host_root, "S-OK-2", [
        ("Read", {"file_path": str(packet)}),
        ("Write", {"file_path": str(result_path), "content": result_path.read_text(encoding="utf-8-sig")}),
    ])
    win_ok2 = [{"window_id": "W-OK2", "session_id": "S-OK-2", "project_name": "合成互盲项目", "task_ids": [ta2["task_id"]]}]
    with mock.patch("cashflow_direct.互盲执行证明.default_host_log_root", return_value=host_root):
        res_fixed = import_ai_results(run_dir, result_path, execution_windows=win_ok2)
    assert ta2["task_id"] in _valid_ids(run_dir), res_fixed.errors
    assert p._load_state(run_dir)["ai_unverified_pending_task_ids"] == []

    root_ins = tmp_path / "缺证128原流程"
    root_ins.mkdir()
    source_ins = write_ai_end_to_end_case(root_ins)
    pre_ins = run_preflight(
        [source_ins], ("1000000", "50000", "10000"), root_ins / "out", context_mode="128K",
    )
    confirm_cash_scope(pre_ins.run_dir, pre_ins.recommended_cash_decisions)
    mark_dictionary_complete(pre_ins.run_dir)
    run_classification(pre_ins.run_dir)
    run2 = pre_ins.run_dir
    state2_path = run2 / "计算留痕数据" / "运行状态.json"
    s2 = p._load_state(run2)
    run_id2 = str(s2["run_id"])
    m2 = s2["ai_batch_manifest"]
    ta_ins = next(
        t for t in s2["ai_tasks"]
        if t["task_id"] in set(m2["task_ids"]) and "；独立复核A：" in t["context"]
    )
    pkt2 = packet_for_name(run2, m2, ta_ins["task_id"])
    backup2 = tmp_path / "b128_2"
    initialize(run2, "128K", "m", backup2, run_id=run_id2)
    start_dispatch(run2, ta_ins["task_id"], pkt2, "W-ins", backup2, run_id=run_id2)
    ins_row = _structured_ai_payload(ta_ins)
    ins_row["summary"] = {
        "candidate_item_id": "", "candidate_item_ids": [], "quality": "invalid",
        "basis_text": "", "classification_facts": [], "conflict": False,
    }
    ins_row["account_path"] = dict(ins_row["summary"])
    ins_row["sources_independent"] = False
    ins_row["run_id"] = run_id2
    ins_row["batch_id"] = m2["task_batch_ids"][ta_ins["task_id"]]
    ins_path = _write_rows(tmp_path / "真实缺证A.jsonl", [ins_row])
    imported_ins = run_with_proof(run2, ins_path, [ins_row], work_dir=tmp_path)
    assert ta_ins["task_id"] in _valid_ids(run2), imported_ins.errors
    assert p._load_state(run2).get("ai_unverified_pending_task_ids", []) == []
    assert state2_path.is_file()
