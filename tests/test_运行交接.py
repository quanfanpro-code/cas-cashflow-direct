from __future__ import annotations

import json
from pathlib import Path

import pytest

from cashflow_direct.cli import build_parser, main as cli_main
from cashflow_direct.pipeline import (
    confirm_cash_scope,
    import_ai_results,
    record_ai_dispatch,
    run_classification,
    run_preflight,
)
from scripts.串行上下文调度 import (
    DispatchError,
    complete_dispatch,
    handoff,
    initialize,
    main as sched_main,
    recover_dispatch,
    start_dispatch,
    status as sched_status,
)
from tests.fixture_factory import mark_dictionary_complete, write_ai_end_to_end_case
from tests.test_128K确定性等价 import business_decisions, workbook_business_signature
from tests.test_pipeline import _structured_ai_payload
from tests.互盲合成辅助 import packet_for, run_with_proof
from cashflow_direct.pipeline import finalize_run, import_summary_results


def _state(run_dir: Path) -> dict:
    return json.loads((Path(run_dir) / "计算留痕数据" / "运行状态.json").read_text(encoding="utf-8-sig"))


def _prepare_to_ai(root: Path, source: Path, mode: str, materiality=("1000000", "750000", "50000")) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    preflight = run_preflight([source], materiality, output_parent=root, context_mode=mode)
    confirm_cash_scope(preflight.run_dir, preflight.recommended_cash_decisions)
    mark_dictionary_complete(preflight.run_dir)
    run_classification(preflight.run_dir)
    return preflight.run_dir


def _active_pending(state: dict) -> list[dict]:
    manifest = state.get("ai_batch_manifest") or {}
    active_ids = {str(v) for v in manifest.get("task_ids", ())}
    closed = (
        {str(v["task_id"]) for v in state.get("structured_ai_validation", {}).get("valid_results", ())}
        | {str(v) for v in state.get("ai_terminal_failure_ids", ())}
        | {str(v) for v in state.get("ai_unverified_task_ids", ())}
    )
    return [t for t in state.get("ai_tasks", ()) if str(t["task_id"]) in active_ids and str(t["task_id"]) not in closed]


def _write_payloads(path: Path, payloads: list[dict]) -> Path:
    path.write_text("".join(json.dumps(p, ensure_ascii=False) + "\n" for p in payloads), encoding="utf-8-sig")
    return path


def test_preflight_context_mode_cli_and_state(tmp_path: Path, capsys) -> None:
    in_dir = tmp_path / "in"
    in_dir.mkdir(parents=True, exist_ok=True)
    source = write_ai_end_to_end_case(in_dir)
    parser = build_parser()
    default_args = parser.parse_args([
        "preflight", "--overall", "1000000", "--performance", "750000", "--trivial", "50000",
        "--paths", str(source),
    ])
    assert default_args.context_mode == "1M"
    assert cli_main([
        "preflight", "--overall", "1000000", "--performance", "750000", "--trivial", "50000",
        "--context-mode", "128K", "--output-parent", str(tmp_path / "out128"), "--paths", str(source),
    ]) == 0
    pre = json.loads(capsys.readouterr().out)
    run_dir = Path(pre["run_dir"])
    assert _state(run_dir)["context_mode"] == "128K"
    sched = json.loads((run_dir / "计算留痕数据" / "上下文调度状态.json").read_text(encoding="utf-8-sig"))
    assert sched["context_mode"] == "128K" and sched["run_id"] == _state(run_dir)["run_id"]

    run_1m = run_preflight([source], ("1000000", "750000", "50000"), output_parent=tmp_path / "out1m")
    assert _state(run_1m.run_dir)["context_mode"] == "1M"
    assert not (run_1m.run_dir / "计算留痕数据" / "上下文调度状态.json").exists()


def test_128k_uninitialized_and_wrong_run_blocked_before_dispatch_and_import(tmp_path: Path) -> None:
    in_dir = tmp_path / "in"
    in_dir.mkdir(parents=True, exist_ok=True)
    source = write_ai_end_to_end_case(in_dir)
    run_dir = _prepare_to_ai(tmp_path / "r128", source, "128K")
    state = _state(run_dir)
    pending = _active_pending(state)
    assert pending
    task_id = pending[0]["task_id"]
    packet = packet_for(run_dir, task_id)
    result_path = _write_payloads(tmp_path / "res.jsonl", [_structured_ai_payload(pending[0])])

    with pytest.raises(DispatchError, match="初始化|调度"):
        start_dispatch(run_dir, task_id, packet, "W1", tmp_path / "b1")
    with pytest.raises(RuntimeError, match="初始化|调度|128K"):
        record_ai_dispatch(run_dir, window_id="W1", task_ids=[task_id])
    with pytest.raises(RuntimeError, match="初始化|调度|128K"):
        import_ai_results(run_dir, result_path)

    backup = tmp_path / "b2"
    with pytest.raises(DispatchError, match="run_id|运行"):
        initialize(run_dir, "128K", "m", backup, run_id="OTHER-RUN")
    initialize(run_dir, "128K", "m", backup)
    sched_file = run_dir / "计算留痕数据" / "上下文调度状态.json"
    sched = json.loads(sched_file.read_text(encoding="utf-8-sig"))
    sched["run_id"] = "OTHER-RUN"
    sched_file.write_text(json.dumps(sched, ensure_ascii=False), encoding="utf-8-sig")
    with pytest.raises(RuntimeError, match="run_id|运行"):
        import_ai_results(run_dir, result_path)


def test_128k_import_needs_active_dispatch_and_current_packet(tmp_path: Path) -> None:
    in_dir = tmp_path / "in"
    in_dir.mkdir(parents=True, exist_ok=True)
    source = write_ai_end_to_end_case(in_dir)
    run_dir = _prepare_to_ai(tmp_path / "r128", source, "128K")
    state = _state(run_dir)
    pending = _active_pending(state)
    task = pending[0]
    task_id = task["task_id"]
    packet = packet_for(run_dir, task_id)
    result_path = _write_payloads(tmp_path / "res.jsonl", [_structured_ai_payload(task)])
    backup = tmp_path / "backup"
    initialize(run_dir, "128K", "m", backup)

    with pytest.raises(RuntimeError, match="活动调度|调度"):
        import_ai_results(run_dir, result_path)

    stale = run_dir / "计算留痕数据" / "AI旧批次_第99批.jsonl"
    stale.write_text(packet.read_text(encoding="utf-8-sig"), encoding="utf-8-sig")
    # 最终须在开始即拦；集成过渡阶段若放行旧包，导入也必须拦下
    try:
        start_dispatch(run_dir, task_id, stale, "W-stale", backup)
    except RuntimeError as exc:
        assert any(word in str(exc) for word in ("有效", "过期", "任务包", "批次")), str(exc)
        assert sched_status(run_dir)["active_dispatch"] is None
        with pytest.raises(RuntimeError, match="活动调度|有效|任务包"):
            import_ai_results(run_dir, result_path)
    else:
        with pytest.raises(RuntimeError, match="有效|任务包|活动调度"):
            import_ai_results(run_dir, result_path)
        recover_dispatch(run_dir, task_id, "恢复旧包测试", backup)

    start_dispatch(run_dir, task_id, packet, "W-real", backup)
    record_ai_dispatch(run_dir, window_id="W-real", task_ids=[task_id], packet_path=str(packet), run_id=state["run_id"])
    imported = run_with_proof(run_dir, result_path, [_structured_ai_payload(task)], work_dir=tmp_path)
    after = _state(run_dir)
    assert task_id in {v["task_id"] for v in after["structured_ai_validation"]["valid_results"]}
    complete_dispatch(run_dir, task_id, result_path, run_dir / "计算留痕数据" / "运行状态.json", backup)
    assert sched_status(run_dir)["active_dispatch"] is None


def test_complete_dispatch_rejects_empty_and_unaccepted_for_real_business_task(tmp_path: Path) -> None:
    in_dir = tmp_path / "in"
    in_dir.mkdir(parents=True, exist_ok=True)
    source = write_ai_end_to_end_case(in_dir)
    run_dir = _prepare_to_ai(tmp_path / "r128", source, "128K")
    state = _state(run_dir)
    task = _active_pending(state)[0]
    task_id = task["task_id"]
    packet = packet_for(run_dir, task_id)
    backup = tmp_path / "backup"
    initialize(run_dir, "128K", "m", backup)
    start_dispatch(run_dir, task_id, packet, "W1", backup)

    empty = tmp_path / "empty.jsonl"
    empty.write_text("", encoding="utf-8")
    with pytest.raises(DispatchError, match="空|不存在"):
        complete_dispatch(run_dir, task_id, empty, packet, backup)
    dummy = tmp_path / "dummy.jsonl"
    dummy.write_text('{"task_id":"OTHER"}\n', encoding="utf-8")
    with pytest.raises(DispatchError, match="接收|运行状态|未"):
        complete_dispatch(run_dir, task_id, dummy, packet, backup)
    assert sched_status(run_dir)["active_dispatch"] is not None


def test_loop_detects_7_step_3_round_cycle_and_allows_distinct(tmp_path: Path) -> None:
    run_dir = tmp_path / "loop"
    trace = run_dir / "计算留痕数据"
    trace.mkdir(parents=True)
    (trace / "运行状态.json").write_text('{"run_id":"R-LOOP","stage":"waiting_ai"}', encoding="utf-8-sig")
    backup = tmp_path / "backup"
    initialize(run_dir, "128K", "m", backup, run_id="R-LOOP")
    packets = []
    for i in range(7):
        p = trace / f"任务{i}.jsonl"
        p.write_text(f'{{"task_id":"T{i}"}}\n', encoding="utf-8-sig")
        packets.append(p)
    for i in range(20):
        start_dispatch(run_dir, f"T{i % 7}", packets[i % 7], f"W{i}", backup, run_id="R-LOOP")
        recover_dispatch(run_dir, f"T{i % 7}", "无进展重派", backup, run_id="R-LOOP")
    with pytest.raises(DispatchError, match="循环|重复|无进展"):
        start_dispatch(run_dir, "T6", packets[6], "W20", backup, run_id="R-LOOP")

    other = tmp_path / "distinct"
    (other / "计算留痕数据").mkdir(parents=True)
    initialize(other, "128K", "m", tmp_path / "b2")
    for i in range(8):
        p = other / f"p{i}.jsonl"
        p.write_text(f'{{"task_id":"D{i}"}}\n', encoding="utf-8-sig")
        start_dispatch(other, f"D{i}", p, f"W{i}", tmp_path / "b2")
        recover_dispatch(other, f"D{i}", "正常切换", tmp_path / "b2")


def test_handoff_default_backup_not_in_project_and_cli_root(tmp_path: Path) -> None:
    run_dir = tmp_path / "proj" / "run_x"
    trace = run_dir / "计算留痕数据"
    trace.mkdir(parents=True)
    (trace / "运行状态.json").write_text('{"stage":"waiting_ai"}', encoding="utf-8-sig")
    backup = tmp_path / "b"
    initialize(run_dir, "128K", "m", backup)
    packet = trace / "p.jsonl"
    packet.write_text('{"task_id":"T"}\n', encoding="utf-8-sig")
    start_dispatch(run_dir, "T1", packet, "W1", backup)
    result = tmp_path / "r.jsonl"
    result.write_text('{"task_id":"T1"}\n', encoding="utf-8")
    complete_dispatch(run_dir, "T1", result, packet, backup)
    handoff(run_dir)
    assert not (run_dir / "backup").exists()
    assert not (tmp_path / "proj" / "backup").exists()
    assert sched_status(run_dir)["controller_dispatch_count"] == 0

    start_dispatch(run_dir, "T2", packet, "W2", backup)
    result2 = tmp_path / "r2.jsonl"
    result2.write_text('{"task_id":"T2"}\n', encoding="utf-8")
    complete_dispatch(run_dir, "T2", result2, packet, backup)
    custom = tmp_path / "custom_backup"
    assert sched_main(["交接", "--run-dir", str(run_dir), "--backup-root", str(custom)]) == 0
    assert (custom / "计算留痕数据" / "上下文调度状态.json").is_file()
    assert sched_status(run_dir)["controller_dispatch_count"] == 0


def test_short_status_waiting_human_finalize_and_1m_no_progress_hint(tmp_path: Path, capsys) -> None:
    trace = tmp_path / "s" / "计算留痕数据"
    trace.mkdir(parents=True)
    (trace / "运行状态.json").write_text(json.dumps({"run_id": "R", "stage": "waiting_human"}), encoding="utf-8-sig")
    assert cli_main(["status", "--run-dir", str(trace.parent)]) == 0
    short = json.loads(capsys.readouterr().out)
    assert short["next_step"].startswith("执行 finalize")
    assert "无需" in short["next_step"] or "confirm-manual" not in short["next_step"]

    in_dir = tmp_path / "in"
    in_dir.mkdir(parents=True, exist_ok=True)
    source = write_ai_end_to_end_case(in_dir)
    run_dir = _prepare_to_ai(tmp_path / "r1m", source, "1M")
    state1 = _state(run_dir)
    gen1 = state1["ai_batch_manifest"]["generation"]
    files1 = tuple(state1["ai_batch_manifest"]["active_files"])
    ntasks1 = len(state1["ai_tasks"])
    empty = tmp_path / "空结果.jsonl"
    empty.write_text("", encoding="utf-8")
    for _ in range(2):
        res = import_ai_results(run_dir, empty)
        assert res.status != "AI 已完成"
        assert any("停止" in e["reason"] and ("恢复" in e["action"] or "恢复" in e["reason"]) for e in res.errors)
    state2 = _state(run_dir)
    assert state2["ai_batch_manifest"]["generation"] == gen1
    assert tuple(state2["ai_batch_manifest"]["active_files"]) == files1
    assert len(state2["ai_tasks"]) == ntasks1
    assert cli_main(["status", "--run-dir", str(run_dir)]) == 0
    assert "停止" in json.loads(capsys.readouterr().out)["next_step"]


def _finish_1m(run_dir: Path, root: Path) -> None:
    for round_no in range(1, 17):
        state = _state(run_dir)
        if state.get("stage") == "waiting_human":
            return
        summary_tasks = state.get("summary_semantics", {}).get("tasks", ())
        summary_results = {item["summary"]: item["status"] for item in state.get("summary_semantics", {}).get("results", ())}
        pending_summary = [t for t in summary_tasks if summary_results.get(t["summary"]) not in {"agent_complete", "agent_insufficient"}]
        if pending_summary:
            rp = _write_payloads(root / f"sum_{round_no}.jsonl", [
                {"task_id": t["task_id"], "summary": t["summary"], "outcome": "source_insufficient", "spans": []}
                for t in pending_summary
            ])
            import_summary_results(run_dir, rp)
            run_classification(run_dir)
            continue
        pending = _active_pending(state)
        if not pending:
            return
        payloads = [_structured_ai_payload(t) for t in pending]
        rp = _write_payloads(root / f"ai_{round_no}.jsonl", payloads)
        run_with_proof(run_dir, rp, payloads, work_dir=root)
    raise AssertionError("1M 未完成")


def test_real_128k_with_business_receipts_matches_1m(tmp_path: Path) -> None:
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    source = write_ai_end_to_end_case(input_dir)

    base_root = tmp_path / "base1m"
    base_root.mkdir()
    pre_1m = run_preflight([source], ("1000000", "750000", "50000"), output_parent=base_root)
    confirm_cash_scope(pre_1m.run_dir, pre_1m.recommended_cash_decisions)
    mark_dictionary_complete(pre_1m.run_dir)
    run_classification(pre_1m.run_dir)
    _finish_1m(pre_1m.run_dir, base_root)
    final_1m = finalize_run(pre_1m.run_dir)

    root_128 = tmp_path / "opt128k"
    root_128.mkdir()
    pre_128 = run_preflight([source], ("1000000", "750000", "50000"), output_parent=root_128, context_mode="128K")
    confirm_cash_scope(pre_128.run_dir, pre_128.recommended_cash_decisions)
    mark_dictionary_complete(pre_128.run_dir)
    run_classification(pre_128.run_dir)
    run_dir = pre_128.run_dir
    run_id = _state(run_dir)["run_id"]
    backup = tmp_path / "backups_128"
    initialize(run_dir, "128K", "m", backup, run_id=run_id)

    for round_no in range(1, 17):
        state = _state(run_dir)
        if state.get("stage") == "waiting_human":
            break
        summary_tasks = state.get("summary_semantics", {}).get("tasks", ())
        summary_results = {item["summary"]: item["status"] for item in state.get("summary_semantics", {}).get("results", ())}
        pending_summary = [t for t in summary_tasks if summary_results.get(t["summary"]) not in {"agent_complete", "agent_insufficient"}]
        if pending_summary:
            rp = _write_payloads(root_128 / f"sum_{round_no}.jsonl", [
                {"task_id": t["task_id"], "summary": t["summary"], "outcome": "source_insufficient", "spans": []}
                for t in pending_summary
            ])
            import_summary_results(run_dir, rp)
            run_classification(run_dir)
            continue
        pending = _active_pending(state)
        if not pending:
            break
        for idx, task in enumerate(pending):
            state = _state(run_dir)
            if str(task["task_id"]) not in {str(v) for v in (state.get("ai_batch_manifest") or {}).get("task_ids", ())}:
                continue
            closed = {v["task_id"] for v in state.get("structured_ai_validation", {}).get("valid_results", ())}
            if task["task_id"] in closed:
                continue
            tid = str(task["task_id"])
            packet = packet_for(run_dir, tid)
            wid = f"W-{round_no}-{idx}-{tid}"
            start_dispatch(run_dir, tid, packet, wid, backup, run_id=run_id)
            record_ai_dispatch(run_dir, window_id=wid, task_ids=[tid], packet_path=str(packet), run_id=run_id)
            payload = _structured_ai_payload(task)
            rp = _write_payloads(root_128 / f"ai_{round_no}_{idx}_{tid}.jsonl", [payload])
            run_with_proof(run_dir, rp, [payload], work_dir=root_128, run_kw={"run_id": run_id})
            after = _state(run_dir)
            assert tid in {v["task_id"] for v in after["structured_ai_validation"]["valid_results"]}
            assert tid in after.get("ai_task_receipts", {})
            complete_dispatch(run_dir, tid, rp, run_dir / "计算留痕数据" / "运行状态.json", backup, run_id=run_id)
    else:
        raise AssertionError("128K 未完成")

    final_128 = finalize_run(run_dir)
    assert business_decisions(run_dir) == business_decisions(pre_1m.run_dir)
    assert workbook_business_signature(final_128.workbook_path, root_128) == workbook_business_signature(
        final_1m.workbook_path, base_root
    )


def test_128k导入核对解析路径原始哈希与任务包归属(tmp_path: Path) -> None:
    in_dir = tmp_path / "in"
    in_dir.mkdir(parents=True, exist_ok=True)
    source = write_ai_end_to_end_case(in_dir)
    run_dir = _prepare_to_ai(tmp_path / "r128", source, "128K", ("1000000", "50000", "10000"))
    state = _state(run_dir)
    pending = _active_pending(state)
    task = pending[0]
    task_id = str(task["task_id"])
    packet = packet_for(run_dir, task_id)
    payload = _structured_ai_payload(task)
    result_path = _write_payloads(tmp_path / "res.jsonl", [payload])
    backup = tmp_path / "backup"
    initialize(run_dir, "128K", "m", backup)

    other_dir = tmp_path / "other_dir"
    other_dir.mkdir()
    copied = other_dir / packet.name
    copied.write_bytes(packet.read_bytes())
    # 最终须在开始即拦同名异目录；过渡阶段若放行，导入前也必须拒绝
    try:
        start_dispatch(run_dir, task_id, copied, "W-copy", backup)
    except RuntimeError as exc:
        assert any(word in str(exc) for word in ("原件", "目录", "路径", "任务包")), str(exc)
        assert sched_status(run_dir)["active_dispatch"] is None
        with pytest.raises(RuntimeError, match="活动调度|任务包|有效"):
            import_ai_results(run_dir, result_path)
    else:
        with pytest.raises(RuntimeError, match="活动调度|任务包|有效"):
            import_ai_results(run_dir, result_path)
        recover_dispatch(run_dir, task_id, "同名异目录测试恢复", backup)

    original_bytes = packet.read_bytes()
    start_dispatch(run_dir, task_id, packet, "W-tamper", backup)
    packet.write_bytes(original_bytes + b"\n")
    try:
        with pytest.raises(RuntimeError, match="活动调度|任务包|有效"):
            import_ai_results(run_dir, result_path)
    finally:
        packet.write_bytes(original_bytes)
    recover_dispatch(run_dir, task_id, "哈希变动测试恢复", backup)

    start_dispatch(run_dir, task_id, packet, "W-real2", backup)
    other_task = next(
        item for item in state["ai_tasks"] if str(item["task_id"]) != task_id
    )
    other_id = str(other_task["task_id"])
    mixed_payload = {**_structured_ai_payload(other_task), "run_id": state["run_id"]}
    mixed_path = _write_payloads(tmp_path / "mixed.jsonl", [payload, mixed_payload])
    run_with_proof(run_dir, mixed_path, [payload], work_dir=tmp_path)
    after = _state(run_dir)
    accepted_ids = {str(v["task_id"]) for v in after["structured_ai_validation"]["valid_results"]}
    assert other_id not in accepted_ids
    assert task_id in accepted_ids


def test_short_status_mapping_cash_semantics_and_next_steps(tmp_path: Path, capsys) -> None:
    from openpyxl import Workbook
    from cashflow_direct import pipeline as p

    source = tmp_path / "科目待确认.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["日期", "凭证号", "摘要", "科目", "借方", "贷方", "现流项目"])
    ws.append(["2026-01-01", "记-1", "付款", "银行存款_一般户", None, 100, "支付其他经营现金"])
    ws.append(["2026-01-01", "记-1", "付款", "客户自定义成本_检验费", 100, None, "支付其他经营现金"])
    wb.save(source)
    wb.close()

    pre = run_preflight([source], (2_200_000, 1_100_000, 55_000), output_parent=tmp_path / "out")
    run = pre.run_dir
    assert cli_main(["status", "--run-dir", str(run)]) == 0
    short = json.loads(capsys.readouterr().out)
    assert short["stage"] == "waiting_account_mapping"
    assert "confirm-account-mapping" in short["next_step"]
    pending_items = short["account_mapping_pending"]
    assert any(i["original_level1"] == "客户自定义成本" and i["basis"] for i in pending_items)
    item = next(i for i in pending_items if i["original_level1"] == "客户自定义成本")
    assert "suggestions" in item
    assert "客户自定义成本" in short["next_step"]

    assert cli_main(["confirm-account-mapping", "--run-dir", str(run), "--decisions", json.dumps({"客户自定义成本": "生产成本"}, ensure_ascii=False)]) == 0
    capsys.readouterr()
    mapped_state = _state(run)
    mapped = next(i for i in mapped_state["account_mapping_records"] if i["original_level1"] == "客户自定义成本")
    assert mapped["basis"].startswith("模型") and "用户" not in mapped["basis"]

    # cash_scope 阶段：0 不是缺，只指出真正缺的期末和汇率
    st = p._load_state(run)
    st["cash_balances"] = {"opening_cent": 0, "closing_cent": None, "fx_cent": None}
    p._save_state(run, st)
    assert cli_main(["status", "--run-dir", str(run)]) == 0
    short = json.loads(capsys.readouterr().out)
    assert "期末" in short["next_step"] and "汇率" in short["next_step"]
    assert "缺期初" not in short["next_step"]
    assert "supplement-cash" in short["next_step"]

    res = confirm_cash_scope(run, st["recommended_cash_decisions"])
    assert "supplement-cash" in res.next_action and "期末" in res.next_action
    assert "期初" not in res.next_action

    res = p.supplement_cash_balances(run, "0", "100", "0", "测试来源")
    assert "classify" in res.next_action or "分类" in res.next_action
    assert "finalize" not in res.next_action and "最终工作簿" not in res.next_action

    # 语义、结构、AI、可出表分别指向正确下一步，结构待办不被其它阶段掩盖
    st = p._load_state(run)
    st["stage"] = "waiting_dictionary"
    st["account_dictionary"] = {"missing_ids": ["D-1"]}
    p._save_state(run, st)
    assert cli_main(["status", "--run-dir", str(run)]) == 0
    assert "import-dictionary" in json.loads(capsys.readouterr().out)["next_step"]

    st["stage"] = "waiting_summary_semantics"
    st["summary_semantics"] = {"missing_ids": ["S-1"]}
    p._save_state(run, st)
    assert cli_main(["status", "--run-dir", str(run)]) == 0
    assert "import-summary" in json.loads(capsys.readouterr().out)["next_step"]

    st["stage"] = "waiting_ai"
    st["component_structure_requests"] = [{"voucher_key": "V-STR", "reason": "待确认"}]
    p._save_state(run, st)
    assert cli_main(["status", "--run-dir", str(run)]) == 0
    short = json.loads(capsys.readouterr().out)
    assert short["structure_todo_count"] >= 1
    assert "confirm-components" in short["next_step"] or "import-component-ai" in short["next_step"]

    st["component_structure_requests"] = []
    st["stage"] = "classification_completed"
    st["classification_summary"] = {"status": "classification_completed", "ai_tasks_missing": 0}
    p._save_state(run, st)
    assert cli_main(["status", "--run-dir", str(run)]) == 0
    assert "finalize" in json.loads(capsys.readouterr().out)["next_step"]

    # CLI confirm-components 非对象 --decisions 报错
    assert cli_main(["confirm-components", "--run-dir", str(run), "--decisions", "123"]) == 1


def test_short_status_progress_and_import_finalize_receipts(tmp_path: Path, capsys) -> None:
    from cashflow_direct import pipeline as p

    in_dir = tmp_path / "in"
    in_dir.mkdir()
    source = write_ai_end_to_end_case(in_dir)
    run_dir = _prepare_to_ai(tmp_path / "r1m", source, "1M")
    state = _state(run_dir)
    assert cli_main(["status", "--run-dir", str(run_dir)]) == 0
    short = json.loads(capsys.readouterr().out)
    for key in (
        "business_count", "business_auto", "business_manual",
        "business_pending_ai", "business_pending_human",
        "ai_task_count", "ai_valid_count", "ai_terminal_failure_count",
        "ai_unverified_count", "ai_todo_count", "structure_todo_count", "next_step",
    ):
        assert key in short, key
    assert short["business_count"] == len(state["decisions"])
    assert short["ai_task_count"] == len(state["ai_tasks"])
    assert short["ai_todo_count"] > 0

    # 跨轮：ai_tasks 追加了尚未放行的后续任务，不能用总任务数减 valid，也不能泄露未放行编号
    manifest_ids = list(state["ai_batch_manifest"]["task_ids"])
    unreleased_id = "TASK-UNRELEASED-FUTURE"
    extra = dict(state["ai_tasks"][0])
    extra["task_id"] = unreleased_id
    extra["context"] = str(extra.get("context", "")) + "；独立复核B：未放行"
    st = p._load_state(run_dir)
    st["ai_tasks"].append(extra)
    p._save_state(run_dir, st)
    assert cli_main(["status", "--run-dir", str(run_dir)]) == 0
    cross_short = json.loads(capsys.readouterr().out)
    assert unreleased_id not in cross_short["pending_task_ids"]
    closed_for_todo = (
        {str(v["task_id"]) for v in state.get("structured_ai_validation", {}).get("valid_results", ())}
        | {str(v) for v in state.get("ai_terminal_failure_ids", ())}
        | {str(v) for v in state.get("ai_unverified_task_ids", ())}
    )
    assert cross_short["ai_todo_count"] == sum(
        1 for t in st["ai_tasks"] if str(t["task_id"]) not in closed_for_todo
    )
    assert cross_short["ai_active_todo_count"] == sum(1 for t in _active_pending(state))
    assert unreleased_id not in cross_short["pending_task_ids"]

    # 清理注入的假任务后再做真实导入
    clean_st = p._load_state(run_dir)
    clean_st["ai_tasks"] = [t for t in clean_st["ai_tasks"] if t["task_id"] != unreleased_id]
    p._save_state(run_dir, clean_st)

    # import-ai 回执带同一简短核心统计且保留原字段
    pending = _active_pending(state)
    rp = _write_payloads(tmp_path / "one.jsonl", [_structured_ai_payload(pending[0])])
    assert cli_main(["import-ai", "--run-dir", str(run_dir), "--result-path", str(rp)]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert "status" in receipt and "valid_count" in receipt and "errors" in receipt
    assert "progress" in receipt
    assert receipt["progress"]["ai_task_count"] == len(_state(run_dir)["ai_tasks"])
    assert "business_count" in receipt["progress"] and "next_step" in receipt["progress"]

    finish_dir = tmp_path / "finish"
    finish_dir.mkdir()
    _finish_1m(run_dir, finish_dir)
    assert cli_main(["finalize", "--run-dir", str(run_dir)]) == 0
    final_receipt = json.loads(capsys.readouterr().out)
    assert "workbook_path" in final_receipt and "overall_status" in final_receipt
    assert final_receipt["progress"]["business_count"] > 0
    assert final_receipt["progress"]["next_step"]


def test_短状态无进展提示与结构异常同时体现不互相遮盖(tmp_path: Path) -> None:
    from cashflow_direct import pipeline as p

    trace = tmp_path / "计算留痕数据"
    trace.mkdir()
    state = {
        "run_id": "R-BOTH",
        "stage": "waiting_ai",
        "ai_no_progress_imports": 2,
        "component_structure_requests": ["坏格式待办行"],
    }
    (trace / "运行状态.json").write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8-sig")
    short = p.build_short_progress(state, tmp_path)
    assert short.get("structure_tampered") is True
    assert "无进展" in short["next_step"]
    assert "结构" in short["next_step"]
