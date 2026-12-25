from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.串行上下文调度 import (
    DispatchError,
    complete_dispatch,
    handoff,
    initialize,
    recover_dispatch,
    sha256_file,
    start_dispatch,
    status,
)


def test_1m_bypasses_and_128k_rejects_second_active_task(tmp_path: Path):
    backup = tmp_path / "backup"
    assert initialize(tmp_path, "1M", "current-model", backup)["status"] == "bypassed"
    assert not (tmp_path / "计算留痕数据" / "上下文调度状态.json").exists()

    state = initialize(tmp_path, "128K", "current-model", backup)
    assert state["context_mode"] == "128K"
    packet = tmp_path / "计算留痕数据" / "AI复核请求_第01批.jsonl"
    packet.write_text('{"task_id":"AI-1"}\n', encoding="utf-8-sig")
    original_hash = sha256_file(packet)
    start_dispatch(tmp_path, "AI复核请求_第01批", packet, "window-A", backup)
    with pytest.raises(DispatchError, match="活动任务"):
        start_dispatch(tmp_path, "AI复核请求_第02批", packet, "window-B", backup)
    assert sha256_file(packet) == original_hash


def _initialized_run(root: Path) -> Path:
    trace = root / "计算留痕数据"
    trace.mkdir(parents=True, exist_ok=True)
    (trace / "运行状态.json").write_text(
        '{"stage":"waiting_ai"}', encoding="utf-8-sig"
    )
    initialize(root, "128K", "current-model", root / "backup")
    return root


def _packet(run_dir: Path) -> Path:
    packet = run_dir / "计算留痕数据" / "AI复核请求_第01批.jsonl"
    packet.write_text('{"task_id":"AI-1"}\n', encoding="utf-8-sig")
    return packet


def test_completion_requires_matching_active_task_and_rotates_at_20(tmp_path: Path):
    run_dir = _initialized_run(tmp_path)
    packet = _packet(run_dir)
    for index in range(20):
        task_id = f"task-{index}"
        start_dispatch(run_dir, task_id, packet, f"window-{index}", tmp_path / "backup")
        result = tmp_path / f"result-{index}.jsonl"
        result.write_text("{}\n", encoding="utf-8-sig")
        complete_dispatch(run_dir, task_id, result, packet, tmp_path / "backup")
    assert status(run_dir)["rotation_required"] is True
    assert status(run_dir)["active_dispatch"] is None
    assert "tasks" not in status(run_dir)
    assert "components" not in status(run_dir)


def test_recovery_clears_only_scheduler_occupancy(tmp_path: Path):
    run_dir = _initialized_run(tmp_path)
    packet = _packet(run_dir)
    start_dispatch(run_dir, "task-A", packet, "window-A", tmp_path / "backup")
    recovered = recover_dispatch(run_dir, "task-A", "窗口异常退出", tmp_path / "backup")
    assert recovered["active_dispatch"] is None
    assert json.loads((run_dir / "计算留痕数据" / "运行状态.json").read_text(encoding="utf-8-sig"))["stage"] == "waiting_ai"


def test_completion_rejects_mismatched_task_id(tmp_path: Path):
    run_dir = _initialized_run(tmp_path)
    packet = _packet(run_dir)
    start_dispatch(run_dir, "task-A", packet, "window-A", tmp_path / "backup")
    result = tmp_path / "result.jsonl"
    result.write_text("{}\n", encoding="utf-8-sig")
    with pytest.raises(DispatchError, match="任务编号"):
        complete_dispatch(run_dir, "task-B", result, packet, tmp_path / "backup")
    assert status(run_dir)["active_dispatch"] is not None


def test_handoff_resets_rotation_and_returns_summary(tmp_path: Path):
    run_dir = _initialized_run(tmp_path)
    packet = _packet(run_dir)
    start_dispatch(run_dir, "task-A", packet, "window-A", tmp_path / "backup")
    result = tmp_path / "result.jsonl"
    result.write_text("{}\n", encoding="utf-8-sig")
    complete_dispatch(run_dir, "task-A", result, packet, tmp_path / "backup")
    info = handoff(run_dir)
    assert set(info) == {"context_mode", "model_binding", "rotation_required", "current_packet", "rules", "short_receipt"}
    assert status(run_dir)["controller_dispatch_count"] == 0
    assert status(run_dir)["rotation_required"] is False


def test_router_contract_and_original_packet_hash(tmp_path: Path):
    root = Path(__file__).resolve().parents[1]
    skill = (root / "SKILL.md").read_text(encoding="utf-8-sig")
    guide = (root / "references" / "128K串行上下文.md").read_text(encoding="utf-8-sig")
    assert "本次使用 1M 还是 128K 上下文模型" in skill
    assert "前台" in guide and "串行" in guide
    assert "不得" in guide and "改写原任务" in guide
    assert "C" in guide and "A/B" in guide
    assert "result_sha256" in guide
    packet = tmp_path / "AI后续复核请求_第01批.jsonl"
    packet.write_text('{"task_id":"A","context":"；独立复核A："}\n{"task_id":"B","context":"；独立复核B："}\n', encoding="utf-8-sig")
    before = sha256_file(packet)
    initialize(tmp_path, "128K", "current-model", tmp_path / "backup")
    start_dispatch(tmp_path, "review-A", packet, "window-A", tmp_path / "backup")
    assert sha256_file(packet) == before


def test_cli_subcommands_dispatch(tmp_path: Path, capsys):
    from scripts.串行上下文调度 import main

    backup = tmp_path / "backup"
    base = ["--run-dir", str(tmp_path)]
    assert main(["初始化", *base, "--mode", "128K", "--model-binding", "current-model", "--backup-root", str(backup)]) == 0
    packet = _packet(tmp_path)
    assert main(["开始", *base, "--task-id", "T1", "--packet", str(packet), "--window-id", "W1", "--backup-root", str(backup)]) == 0
    started = json.loads(capsys.readouterr().out)
    assert started["task_id"] == "T1"
    result = tmp_path / "result.jsonl"
    result.write_text("{}\n", encoding="utf-8-sig")
    assert main(["完成", *base, "--task-id", "T1", "--result", str(result), "--business-anchor", str(packet), "--backup-root", str(backup)]) == 0
    assert main(["状态", *base]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["active_dispatch"] is None
    assert summary["controller_dispatch_count"] == 1
    assert main(["开始", *base, "--task-id", "T2", "--packet", str(packet), "--window-id", "W2", "--backup-root", str(backup)]) == 0
    capsys.readouterr()
    assert main(["恢复", *base, "--task-id", "T2", "--reason", "测试恢复", "--backup-root", str(backup)]) == 0
    assert main(["交接", *base]) == 0
    assert json.loads(capsys.readouterr().out)["context_mode"] == "128K"


def _save_business(root: Path, state: dict) -> None:
    (root / "计算留痕数据" / "运行状态.json").write_text(
        json.dumps(state, ensure_ascii=False), encoding="utf-8-sig"
    )


def _load_business(root: Path) -> dict:
    return json.loads((root / "计算留痕数据" / "运行状态.json").read_text(encoding="utf-8-sig"))


def _set_manifest_packet(root: Path, state: dict, name: str, task_ids: list[str], generation: int, round_label: str = "A") -> Path:
    trace = root / "计算留痕数据"
    packet = trace / name
    packet.write_text(
        "".join(
            json.dumps({"task_id": tid, "run_id": state["run_id"], "context": f"；独立复核{round_label}：" + tid}, ensure_ascii=False) + "\n"
            for tid in task_ids
        ),
        encoding="utf-8-sig",
    )
    batch_id = f"{state['run_id']}-B{generation:03d}"
    file_batch_id = f"{batch_id}-01"
    state["ai_batch_manifest"] = {
        "run_id": state["run_id"],
        "generation": generation,
        "batch_id": batch_id,
        "active_files": [name],
        "task_ids": list(task_ids),
        "superseded_files": [],
        "batches": [{"batch_id": file_batch_id, "round": round_label, "file": name, "task_ids": list(task_ids)}],
        "task_batch_ids": {tid: file_batch_id for tid in task_ids},
        "deferred_task_ids": ["B1"],
        "file_sha256": {name: sha256_file(packet)},
    }
    _save_business(root, state)
    return packet


def _ai_run(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "run_ai"
    trace = root / "计算留痕数据"
    trace.mkdir(parents=True, exist_ok=True)
    backup = tmp_path / "backup"
    state: dict = {
        "run_id": "RUN-128",
        "context_mode": "128K",
        "stage": "waiting_ai",
        "ai_tasks": [
            {"task_id": "A1", "context": "；独立复核A：a1"},
            {"task_id": "A2", "context": "；独立复核A：a2"},
            {"task_id": "B1", "context": "；独立复核B：b1"},
        ],
        "structured_ai_validation": {"valid_results": [], "missing_ids": ["A1", "A2"]},
        "ai_task_receipts": {},
    }
    _set_manifest_packet(root, state, "AI复核请求_第01批.jsonl", ["A1", "A2"], 1)
    initialize(root, "128K", "m", backup, run_id="RUN-128")
    return root, backup


def _accept_tasks(root: Path, task_ids: list[str], generation: int | None = None, next_packet: tuple[str, list[str]] | None = None) -> dict[str, Path]:
    state = _load_business(root)
    receipts = dict(state.get("ai_task_receipts", {}))
    valid = list(state.get("structured_ai_validation", {}).get("valid_results", []))
    paths: dict[str, Path] = {}
    for tid in task_ids:
        result = root / f"result_{tid}.jsonl"
        result.write_text(json.dumps({"task_id": tid}, ensure_ascii=False) + "\n", encoding="utf-8-sig")
        paths[tid] = result
        receipts[tid] = {"run_id": state["run_id"], "task_id": tid, "result_path": str(result), "batch_id": state["ai_batch_manifest"]["batch_id"]}
        if tid not in {v["task_id"] for v in valid}:
            valid.append({"task_id": tid})
    state["ai_task_receipts"] = receipts
    state["structured_ai_validation"]["valid_results"] = valid
    if next_packet is not None:
        assert generation is not None
        _set_manifest_packet(root, state, next_packet[0], next_packet[1], generation)
        state = _load_business(root)
        state["ai_task_receipts"] = receipts
        state["structured_ai_validation"]["valid_results"] = valid
        _save_business(root, state)
    else:
        _save_business(root, state)
    return paths


def test_auto_start_picks_current_packet_and_first_task_and_cli_prints(tmp_path: Path, capsys):
    from scripts.串行上下文调度 import main

    run_dir, backup = _ai_run(tmp_path)
    info = start_dispatch(run_dir, window_id="W-auto", backup_root=backup)
    assert info["task_id"] == "A1"
    assert Path(info["packet_path"]).name == "AI复核请求_第01批.jsonl"
    assert info["packet_sha256"] == sha256_file(Path(info["packet_path"]))
    assert status(run_dir)["active_dispatch"]["task_id"] == "A1"

    recover_dispatch(run_dir, "A1", "重测CLI", backup)
    base = ["--run-dir", str(run_dir)]
    assert main(["开始", *base, "--window-id", "W-cli", "--backup-root", str(backup)]) == 0
    cli_info = json.loads(capsys.readouterr().out)
    assert cli_info["task_id"] == "A1"
    assert Path(cli_info["packet_path"]).name == "AI复核请求_第01批.jsonl"


def test_explicit_params_validate_release_hash_round_and_task_ownership(tmp_path: Path):
    run_dir, backup = _ai_run(tmp_path)
    packet = run_dir / "计算留痕数据" / "AI复核请求_第01批.jsonl"

    with pytest.raises(DispatchError, match="轮次|放行|编号"):
        start_dispatch(run_dir, "B1", packet, "W-later", backup)
    with pytest.raises(DispatchError, match="轮次|放行|编号"):
        start_dispatch(run_dir, "B1", None, "W-later-auto", backup)

    old_packet = run_dir / "计算留痕数据" / "AI旧包.jsonl"
    old_packet.write_text('{"task_id":"A1"}\n', encoding="utf-8-sig")
    with pytest.raises(DispatchError, match="放行|归属|任务包"):
        start_dispatch(run_dir, None, old_packet, "W-old-auto", backup)

    other_packet = run_dir / "计算留痕数据" / "其他包.jsonl"
    other_packet.write_text('{"task_id":"A2"}\n', encoding="utf-8-sig")
    with pytest.raises(DispatchError, match="不属于|任务包|编号"):
        start_dispatch(run_dir, "A1", other_packet, "W-cross", backup)

    original = packet.read_bytes()
    try:
        packet.write_bytes(original + b"\n")
        with pytest.raises(DispatchError, match="哈希"):
            start_dispatch(run_dir, "A1", packet, "W-hash", backup)
    finally:
        packet.write_bytes(original)

    sem_packet = run_dir / "语义复核任务.jsonl"
    sem_packet.write_text('{"task_id":"SEM-1"}\n', encoding="utf-8-sig")
    started = start_dispatch(run_dir, "SEM-1", sem_packet, "W-sem", backup)
    assert started["task_id"] == "SEM-1"


def test_unreleased_and_same_name_other_dir_packets_rejected(tmp_path: Path):
    run_dir, backup = _ai_run(tmp_path)
    trace = run_dir / "计算留痕数据"
    active = trace / "AI复核请求_第01批.jsonl"

    rogue = trace / "未放行AI包.jsonl"
    rogue.write_text('{"task_id":"A2"}\n', encoding="utf-8-sig")
    with pytest.raises(DispatchError):
        start_dispatch(run_dir, "A2", rogue, "W-rogue", backup)

    other_dir = tmp_path / "别处目录"
    other_dir.mkdir()
    same_name = other_dir / active.name
    same_name.write_bytes(active.read_bytes())
    with pytest.raises(DispatchError):
        start_dispatch(run_dir, "A1", same_name, "W-same-name", backup)


def test_superseded_and_unreleased_batch_files_rejected_at_start(tmp_path: Path):
    run_dir, backup = _ai_run(tmp_path)
    trace = run_dir / "计算留痕数据"
    state = _load_business(run_dir)

    old_file = trace / "AI复核请求_旧批.jsonl"
    old_file.write_text('{"task_id":"A1","run_id":"RUN-128"}\n', encoding="utf-8-sig")
    future_file = trace / "AI复核请求_未来批.jsonl"
    future_file.write_text('{"task_id":"A2","run_id":"RUN-128"}\n', encoding="utf-8-sig")
    state["ai_batch_manifest"]["superseded_files"] = [old_file.name]
    state["ai_batch_manifest"]["batches"].extend([
        {"batch_id": "old", "round": "A", "file": old_file.name, "task_ids": ["A1"]},
        {"batch_id": "future", "round": "A", "file": future_file.name, "task_ids": ["A2"]},
    ])
    _save_business(run_dir, state)

    with pytest.raises(DispatchError):
        start_dispatch(run_dir, "A1", old_file, "W-old-expired", backup)
    with pytest.raises(DispatchError):
        start_dispatch(run_dir, "A2", future_file, "W-future-unreleased", backup)


def test_active_ai_packet_rejects_fake_or_outside_task_id(tmp_path: Path):
    run_dir, backup = _ai_run(tmp_path)
    packet = run_dir / "计算留痕数据" / "AI复核请求_第01批.jsonl"
    with pytest.raises(DispatchError):
        start_dispatch(run_dir, "FAKE-9", packet, "W-fake", backup)
    with pytest.raises(DispatchError):
        start_dispatch(run_dir, "FAKE-9", None, "W-fake-no-pkt", backup)


def test_next_start_auto_completes_imported_package_with_receipts_and_counts(tmp_path: Path):
    run_dir, backup = _ai_run(tmp_path)
    start_dispatch(run_dir, window_id="W1", backup_root=backup)

    # 只生成结果文件而没有接收票据，不能自动完成
    stray = run_dir / "stray.jsonl"
    stray.write_text('{"task_id":"A1"}\n', encoding="utf-8")
    with pytest.raises(DispatchError, match="活动任务"):
        start_dispatch(run_dir, window_id="W-no-receipt", backup_root=backup)
    assert status(run_dir)["controller_dispatch_count"] == 0

    _accept_tasks(run_dir, ["A1", "A2"], generation=2, next_packet=("AI复核请求_第02批.jsonl", ["A3"]))
    info = start_dispatch(run_dir, window_id="W2", backup_root=backup)
    assert info["task_id"] == "A3"
    state = status(run_dir)
    assert state["controller_dispatch_count"] == 1
    assert state["active_dispatch"]["task_id"] == "A3"


def test_partial_success_with_receipt_and_updated_manifest_can_continue(tmp_path: Path):
    run_dir, backup = _ai_run(tmp_path)
    start_dispatch(run_dir, window_id="W1", backup_root=backup)

    # 只接收了 A2，活动首编号 A1 未被接收；分发包未更新前不能自动跳过
    _accept_tasks(run_dir, ["A2"])
    with pytest.raises(DispatchError, match="活动任务"):
        start_dispatch(run_dir, window_id="W-not-updated", backup_root=backup)

    state = _load_business(run_dir)
    next_packet = _set_manifest_packet(run_dir, state, "AI重发请求_第002轮_第01批.jsonl", ["A1"], 2)
    assert next_packet.is_file()
    info = start_dispatch(run_dir, window_id="W2", backup_root=backup)
    assert info["task_id"] == "A1"
    assert status(run_dir)["controller_dispatch_count"] == 1


def test_recover_cannot_bypass_completed_count_and_rotation(tmp_path: Path):
    run_dir, backup = _ai_run(tmp_path)
    ai_business = _load_business(run_dir)
    _save_business(run_dir, {"run_id": "RUN-128", "stage": "waiting_ai"})
    synthetic_packet = run_dir / "合成任务.jsonl"
    synthetic_packet.write_text('{"task_id":"S"}\n', encoding="utf-8-sig")
    for index in range(19):
        task_id = f"S-{index}"
        start_dispatch(run_dir, task_id, synthetic_packet, f"WS-{index}", backup)
        result = run_dir / f"s_result_{index}.jsonl"
        result.write_text("{}\n", encoding="utf-8")
        complete_dispatch(run_dir, task_id, result, synthetic_packet, backup)
    assert status(run_dir)["controller_dispatch_count"] == 19

    _save_business(run_dir, ai_business)
    start_dispatch(run_dir, window_id="W-AI", backup_root=backup)
    _accept_tasks(run_dir, ["A1", "A2"], generation=2, next_packet=("AI复核请求_第02批.jsonl", ["A3"]))
    recovered = recover_dispatch(run_dir, "A1", "导入后试图恢复绕过计数", backup)
    assert recovered["active_dispatch"] is None
    assert recovered["controller_dispatch_count"] == 20
    with pytest.raises(DispatchError, match="轮换|交接"):
        start_dispatch(run_dir, window_id="W-blocked", backup_root=backup)

    handoff(run_dir, backup)
    next_packet = run_dir / "计算留痕数据" / "AI复核请求_第02批.jsonl"
    start_dispatch(run_dir, "A3", next_packet, "W-after-handoff", backup)
    # 无有效结果时保留原恢复动作，不增加已完成计数
    recovered2 = recover_dispatch(run_dir, "A3", "无结果正常恢复", backup)
    assert recovered2["active_dispatch"] is None
    assert recovered2["controller_dispatch_count"] == 0


def _semantic_setup(tmp_path: Path, kind: str) -> tuple[Path, Path, Path, Path]:
    root = tmp_path / f"sem_{kind}"
    trace = root / "计算留痕数据"
    trace.mkdir(parents=True)
    backup = tmp_path / f"backup_{kind}"
    if kind == "dictionary":
        p1 = trace / "科目语义待判断_第01批.jsonl"
        p2 = trace / "科目语义待判断_第02批.jsonl"
        p1.write_text('{"task_id":"D1","account":"科目一"}\n{"task_id":"D2","account":"科目二"}\n', encoding="utf-8-sig")
        p2.write_text('{"task_id":"D3","account":"科目三"}\n', encoding="utf-8-sig")
        business = {
            "run_id": "RUN-SEM",
            "context_mode": "128K",
            "stage": "waiting_dictionary",
            "ai_tasks": [{"task_id": "AI-X", "context": ""}],
            "account_dictionary": {
                "tasks": [
                    {"task_id": "D1", "account": "科目一"},
                    {"task_id": "D2", "account": "科目二"},
                    {"task_id": "D3", "account": "科目三"},
                ],
                "valid_results": [],
                "missing_ids": ["D1", "D2", "D3"],
                "import_locations": {},
                "batch_sha256": {p1.name: sha256_file(p1), p2.name: sha256_file(p2)},
            },
            "account_dictionary_completed": False,
        }
    else:
        p1 = trace / "摘要语义待判断_第01批.jsonl"
        p2 = trace / "摘要语义待判断_第02批.jsonl"
        p1.write_text('{"task_id":"S1","summary":"付货款甲"}\n', encoding="utf-8-sig")
        p2.write_text('{"task_id":"S2","summary":"收货款乙"}\n', encoding="utf-8-sig")
        business = {
            "run_id": "RUN-SEM",
            "context_mode": "128K",
            "stage": "waiting_summary_semantics",
            "ai_tasks": [{"task_id": "AI-X", "context": ""}],
            "summary_semantics": {
                "tasks": [
                    {"task_id": "S1", "summary": "付货款甲"},
                    {"task_id": "S2", "summary": "收货款乙"},
                ],
                "results": [],
                "missing_ids": ["S1", "S2"],
                "import_locations": {},
                "batch_sha256": {p1.name: sha256_file(p1), p2.name: sha256_file(p2)},
            },
            "summary_semantics_completed": False,
        }
    _save_business(root, business)
    initialize(root, "128K", "m", backup, run_id="RUN-SEM")
    return root, p1, p2, backup


def _accept_semantic(root: Path, kind: str, task_ids: list[str], result_file: Path) -> None:
    business = _load_business(root)
    anchor = root / "计算留痕数据" / "运行状态.json"
    if kind == "dictionary":
        pending = business["account_dictionary"]
        done = {item["task_id"] for item in pending["valid_results"]}
        for tid in task_ids:
            if tid not in done:
                pending["valid_results"].append({"task_id": tid, "account": tid})
        pending["missing_ids"] = [t["task_id"] for t in pending["tasks"] if t["task_id"] not in task_ids and t["task_id"] not in done]
        for tid in task_ids:
            pending["import_locations"][tid] = {"line": 1, "file": result_file.name}
        result_file.write_text(json.dumps({"task_id": task_ids[0]}) + "\n", encoding="utf-8")
    else:
        pending = business["summary_semantics"]
        summaries = {t["task_id"]: t["summary"] for t in pending["tasks"]}
        existing = {r["summary"] for r in pending["results"]}
        for tid in task_ids:
            if summaries[tid] not in existing:
                pending["results"].append({"summary": summaries[tid], "status": "agent_complete", "spans": []})
        pending["missing_ids"] = [t["task_id"] for t in pending["tasks"] if summaries[t["task_id"]] not in {r["summary"] for r in pending["results"]}]
        for tid in task_ids:
            pending["import_locations"][tid] = {"line": 1, "file": result_file.name}
        result_file.write_text(json.dumps({"summary": summaries[task_ids[0]]}) + "\n", encoding="utf-8")
    _save_business(root, business)
    assert anchor.is_file()


def test_dictionary_packet_requires_business_acceptance_and_chains_next(tmp_path: Path):
    root, p1, p2, backup = _semantic_setup(tmp_path, "dictionary")
    anchor = root / "计算留痕数据" / "运行状态.json"
    started = start_dispatch(root, window_id="W1", backup_root=backup)
    assert started["task_id"] == "D1"
    assert Path(started["packet_path"]).resolve() == p1.resolve()
    suggested = Path(started["suggested_result_path"])
    assert not suggested.exists()
    assert "import-dictionary" in started["import_command"]
    assert str(suggested) in started["import_command"]

    out = root / "语义结果1.jsonl"
    out.write_text('{"task_id":"D1"}\n', encoding="utf-8")
    # 仅写出结果文件、程序未接收，不能完成
    with pytest.raises(DispatchError, match="接收"):
        complete_dispatch(root, "D1", out, anchor, backup)

    # 部分接收也不能完成整个活动包
    _accept_semantic(root, "dictionary", ["D1"], out)
    with pytest.raises(DispatchError, match="接收"):
        complete_dispatch(root, "D1", out, anchor, backup)

    # 整包接收后，下一次开始自动完成上一包并直接选出下一包未完成任务
    _accept_semantic(root, "dictionary", ["D2"], out)
    nxt = start_dispatch(root, window_id="W2", backup_root=backup)
    assert nxt["task_id"] == "D3"
    assert Path(nxt["packet_path"]).resolve() == p2.resolve()
    st = status(root)
    assert st["controller_dispatch_count"] == 1
    assert st["active_dispatch"]["task_id"] == "D3"
    assert Path(st["active_dispatch"]["packet_path"]).resolve() == p2.resolve()

    out2 = root / "语义结果2.jsonl"
    _accept_semantic(root, "dictionary", ["D3"], out2)
    done = complete_dispatch(root, "D3", out2, anchor, backup)
    assert done["active_dispatch"] is None
    assert done["controller_dispatch_count"] == 2
    assert done["completed_task_ids"] == ["D1", "D3"]


def test_summary_packet_completion_ignores_unrelated_ai_tasks_and_output_only(tmp_path: Path):
    root, p1, p2, backup = _semantic_setup(tmp_path, "summary")
    anchor = root / "计算留痕数据" / "运行状态.json"
    started = start_dispatch(root, "S1", p1, "W1", backup)
    assert started["import_command"].find("import-summary") >= 0
    suggested = Path(started["suggested_result_path"])
    assert not suggested.exists()

    out = root / "摘要结果1.jsonl"
    out.write_text('{"task_id":"S1","outcome":"source_insufficient"}\n', encoding="utf-8")
    with pytest.raises(DispatchError, match="接收"):
        complete_dispatch(root, "S1", out, anchor, backup)

    _accept_semantic(root, "summary", ["S1"], out)
    complete_dispatch(root, "S1", out, anchor, backup)
    nxt = start_dispatch(root, window_id="W2", backup_root=backup)
    assert nxt["task_id"] == "S2"
    assert Path(nxt["packet_path"]).resolve() == p2.resolve()


def test_start_receipt_suggests_fresh_result_path_and_handoff_has_no_answers(tmp_path: Path, capsys):
    from scripts.串行上下文调度 import main as sched_main

    root, p1, p2, backup = _semantic_setup(tmp_path, "dictionary")
    first = start_dispatch(root, window_id="W1", backup_root=backup)
    info = handoff(root, backup)
    assert "business_anchor" not in info
    assert info.get("current_packet") is not None
    assert info["current_packet"]["packet_path"] == first["packet_path"]
    assert info["short_receipt"]["next_step"]
    assert info["rules"]
    text = json.dumps(info, ensure_ascii=False)
    assert "科目一" not in text and "node_concepts" not in text

    # 未接收活动包交接后仍保留占用，可续作登记
    assert status(root)["active_dispatch"]["task_id"] == "D1"
    recover_dispatch(root, "D1", "测试清理", backup)
    again = start_dispatch(root, window_id="W3", backup_root=backup)
    assert not Path(again["suggested_result_path"]).exists()
    assert again["suggested_result_path"] != first["suggested_result_path"]
    recover_dispatch(root, "D1", "切换下一包", backup)

    assert sched_main(["开始", "--run-dir", str(root), "--packet", str(p2), "--window-id", "W4", "--backup-root", str(backup)]) == 0
    cli_started = json.loads(capsys.readouterr().out)
    assert not Path(cli_started["suggested_result_path"]).exists()
    assert Path(cli_started["packet_path"]).resolve() == p2.resolve()


def test_semantic_start_checks_batch_hash_original_name_and_known_ids(tmp_path: Path):
    root, p1, p2, backup = _semantic_setup(tmp_path, "dictionary")
    original_bytes = p1.read_bytes()
    try:
        p1.write_bytes(original_bytes + b"\n")
        with pytest.raises(DispatchError, match="哈希|改动|原件|批次"):
            start_dispatch(root, "D1", p1, "W-tamper", backup)
        assert status(root)["active_dispatch"] is None
    finally:
        p1.write_bytes(original_bytes)

    # 不在批次清单内的同前缀批次文件，即使内容复制真实任务也拒绝放行
    fake_batch = p1.parent / "科目语义待判断_第99批.jsonl"
    fake_batch.write_bytes(original_bytes)
    with pytest.raises(DispatchError, match="批次|清单|哈希|原件|任务包"):
        start_dispatch(root, "D1", fake_batch, "W-renamed", backup)

    # 不在原语义任务清单中的未知编号，即使文件哈希登记过也拒绝
    unknown_packet = p1.parent / "科目语义待判断_第03批.jsonl"
    unknown_packet.write_text('{"task_id":"UNKNOWN-D"}\n', encoding="utf-8-sig")
    business = _load_business(root)
    business["account_dictionary"]["batch_sha256"][unknown_packet.name] = sha256_file(unknown_packet)
    _save_business(root, business)
    with pytest.raises(DispatchError, match="编号|任务|不属于"):
        start_dispatch(root, "UNKNOWN-D", unknown_packet, "W-unknown", backup)

    # 旧状态缺少 batch_sha256 时保留兼容，原始批次名与留痕目录仍可使用
    business = _load_business(root)
    business["account_dictionary"].pop("batch_sha256")
    _save_business(root, business)
    legacy = start_dispatch(root, "D1", p1, "W-legacy", backup)
    assert legacy["task_id"] == "D1"


def test_semantic_auto_complete_only_uses_restricted_result_and_explicit_complete_fallback(tmp_path: Path):
    root, p1, p2, backup = _semantic_setup(tmp_path, "dictionary")
    anchor = root / "计算留痕数据" / "运行状态.json"
    start_dispatch(root, "D1", p1, "W1", backup)

    # 结果在留痕/运行目录之外：不猜外部路径、不拿运行状态冒充结果，不自动假登记
    ext_result = tmp_path / "目录外结果.jsonl"
    ext_result.write_text('{"task_id":"D1"}\n', encoding="utf-8")
    business = _load_business(root)
    business["account_dictionary"]["valid_results"] = [{"task_id": "D1"}, {"task_id": "D2"}]
    business["account_dictionary"]["missing_ids"] = ["D3"]
    business["account_dictionary"]["import_locations"] = {
        "D1": {"line": 1, "file": str(ext_result)},
        "D2": {"line": 2, "file": str(ext_result)},
    }
    _save_business(root, business)

    with pytest.raises(DispatchError, match="活动任务"):
        start_dispatch(root, window_id="W2-auto", backup_root=backup)
    assert status(root)["active_dispatch"] is not None
    assert status(root)["controller_dispatch_count"] == 0

    # 无位置记录时同样不能用运行状态锚点冒充结果自动登记
    business = _load_business(root)
    business["account_dictionary"]["import_locations"] = {}
    _save_business(root, business)
    with pytest.raises(DispatchError, match="活动任务"):
        start_dispatch(root, window_id="W2-no-loc", backup_root=backup)

    # 显式 完成 传入真实外部路径，且整包已接收，可正常登记
    done = complete_dispatch(root, "D1", ext_result, anchor, backup)
    assert done["active_dispatch"] is None
    assert done["controller_dispatch_count"] == 1


def test_structure_pending_blocks_semantic_auto_start_and_handoff_uses_status_next_step(tmp_path: Path):
    from cashflow_direct.pipeline import build_short_progress

    root = tmp_path / "run_struct"
    trace = root / "计算留痕数据"
    trace.mkdir(parents=True)
    backup = tmp_path / "backup_struct"
    pkt = trace / "科目语义待判断_第01批.jsonl"
    pkt.write_text('{"task_id":"D1","account":"科目一"}\n', encoding="utf-8-sig")
    business = {
        "run_id": "R-STRUCT",
        "context_mode": "128K",
        "stage": "waiting_dictionary",
        "component_structure_requests": [{"voucher_key": "V1", "cash_delta_cent": 12}],
        "account_dictionary": {
            "tasks": [{"task_id": "D1", "account": "科目一"}],
            "valid_results": [],
            "missing_ids": ["D1"],
            "import_locations": {},
            "batch_sha256": {pkt.name: sha256_file(pkt)},
        },
        "account_dictionary_completed": False,
    }
    _save_business(root, business)
    initialize(root, "128K", "m", backup, run_id="R-STRUCT")

    expected_next = build_short_progress(_load_business(root), root)["next_step"]
    assert "结构" in expected_next
    info = handoff(root, backup)
    assert info["short_receipt"]["next_step"] == expected_next
    rules_text = "；".join(info["rules"])
    assert "session-id 与读写日志非必需" not in rules_text
    assert "科目" in rules_text and "record-ai-dispatch" in rules_text

    with pytest.raises(DispatchError, match="结构|status"):
        start_dispatch(root, window_id="W-auto", backup_root=backup)
    assert status(root)["active_dispatch"] is None

    explicit = start_dispatch(root, "D1", pkt, "W-explicit", backup)
    assert explicit["task_id"] == "D1"
