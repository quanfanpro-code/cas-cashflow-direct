from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from openpyxl import Workbook

from cashflow_direct import pipeline as p
from cashflow_direct.account_dictionary import (
    analyze_account_path,
    build_account_agent_task,
    load_account_semantic_rules,
    load_common_dictionary,
    path_basis_is_traceable,
    score_dictionary_hits,
)
from cashflow_direct.cli import main as cli_main
from cashflow_direct.models import CashflowComponent, NormalizedEntry, SourceLocator
from cashflow_direct.money import stable_id
from cashflow_direct.state_integrity import AI_REVIEW_ROUND_PROTOCOL_VERSION
from tests.fixture_factory import mark_dictionary_complete
from scripts.串行上下文调度 import (
    DispatchError,
    initialize,
    sha256_file,
    start_dispatch,
    status as sched_status,
)

ROOT = Path(__file__).resolve().parents[1]


def _write_origin_case(root: Path, same_voucher_two_origins: bool = False) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = "序时账"
    ws.append(["日期", "凭证号", "摘要", "科目", "对方科目", "借方", "贷方", "现流项目"])
    if same_voucher_two_origins:
        rows = [
            ["2026-01-01", "记-1", "收货款", "1002 银行存款", "客户专户甲_货款", 100, None, "销售商品、提供劳务收到的现金"],
            ["2026-01-01", "记-1", "收货款", "客户专户甲_货款", "银行存款_基本户", None, 60, "销售商品、提供劳务收到的现金"],
            ["2026-01-01", "记-1", "收货款", "客户专户乙_货款", "银行存款_基本户", None, 40, "销售商品、提供劳务收到的现金"],
        ]
    else:
        rows = [
            ["2026-01-01", "记-1", "收货款A", "1002 银行存款", "客户专户甲_货款", 100, None, "销售商品、提供劳务收到的现金"],
            ["2026-01-01", "记-1", "收货款A", "客户专户甲_货款", "银行存款_基本户", None, 100, "销售商品、提供劳务收到的现金"],
            ["2026-01-02", "记-2", "收货款B", "1002 银行存款", "客户专户乙_货款", 50, None, "销售商品、提供劳务收到的现金"],
            ["2026-01-02", "记-2", "收货款B", "客户专户乙_货款", "银行存款_基本户", None, 50, "销售商品、提供劳务收到的现金"],
            ["2026-01-03", "记-3", "收往来款", "1002 银行存款", "客户专户丙_待判词XYZ", 30, None, "收到其他与经营活动有关的现金"],
            ["2026-01-03", "记-3", "收往来款", "客户专户丙_待判词XYZ", "银行存款_基本户", None, 30, "收到其他与经营活动有关的现金"],
        ]
    for row in rows:
        ws.append(row)
    bs = wb.create_sheet("现金余额资料")
    for row in [
        ["项目", "金额"],
        ["期初现金及现金等价物余额", 0],
        ["期末现金及现金等价物余额", 180],
        ["汇率变动对现金及现金等价物的影响", 0],
    ]:
        bs.append(row)
    source = root / "合成序时账.xlsx"
    wb.save(source)
    wb.close()
    return source


def _prepare_origin_run(root: Path, same_voucher_two_origins: bool = False) -> Path:
    source = _write_origin_case(root, same_voucher_two_origins)
    pre = p.run_preflight([source], ("1000000", "750000", "50000"), output_parent=root)
    state = p._load_state(pre.run_dir)
    present = {r["original_level1"] for r in state.get("account_mapping_records", ())}
    mapping = {
        "客户专户甲": "主营业务收入",
        "客户专户乙": "主营业务收入",
        "客户专户丙": "其他应收款",
    }
    p.confirm_account_mapping(
        pre.run_dir, {k: v for k, v in mapping.items() if k in present}, source="user"
    )
    state = p._load_state(pre.run_dir)
    decisions = {c["account_key"]: c["system_suggestion"] for c in state["cash_scope_proposal"]["candidates"]}
    p.confirm_cash_scope(pre.run_dir, decisions)
    return pre.run_dir


def _make_entry(account: str, original_account: str, counterpart: str, original_counterpart: str) -> NormalizedEntry:
    return NormalizedEntry(
        entry_id=f"E-{account}-{counterpart}",
        source=SourceLocator("F1", "s", 1, 1, "A1"),
        voucher_key="V1",
        voucher_date="2026-01-01",
        voucher_no="1",
        summary="s",
        account_name=account,
        counterpart_name=counterpart,
        debit_cent=0,
        credit_cent=0,
        flow_amount_cent=0,
        original_flow_item="",
        original_account_name=original_account,
        original_counterpart_name=original_counterpart,
    )


def test_counterpart_side_originals_collected_without_cross_borrowing() -> None:
    entries = [
        _make_entry("银行存款", "1002 银行原名", "标准应收_货款", "对方原名_货款"),
        _make_entry("标准应收_货款", "本方原名_货款", "应付账款", "供应商原名_货款"),
        _make_entry("标准应收_货款", "", "应付账款", "不可借用原名"),
    ]
    found = p._same_side_originals_by_standard(entries, {"标准应收_货款"})
    assert found["标准应收_货款"] == ["对方原名_货款", "本方原名_货款", "标准应收_货款"]
    comp = CashflowComponent(
        component_id="CMP-C1", voucher_key="V1", summary="s", cash_delta_cent=100,
        counterpart_accounts=("标准应收_货款",),
    )
    pairs = p._component_path_pairs(comp, entries)
    assert {(raw, std) for raw, std in pairs} == {
        ("对方原名_货款", "标准应收_货款"),
        ("本方原名_货款", "标准应收_货款"),
        ("标准应收_货款", "标准应收_货款"),
    }


def test_scan_accounts_collects_same_side_originals(tmp_path: Path) -> None:
    run_dir = _prepare_origin_run(tmp_path)
    scan = p.scan_accounts(run_dir)
    assert scan["status"] == "待科目语义确认"
    state = p._load_state(run_dir)
    dict_state = state["account_dictionary"]
    base = {item["account"]: item for item in dict_state["base_results"]}

    multi = base["主营业务收入_货款"]
    assert set(multi["original_paths"]) == {"客户专户甲_货款", "客户专户乙_货款"}
    assert "银行存款_基本户" not in multi["original_paths"]
    assert multi["customer_level1"] in {"客户专户甲", "客户专户乙"}
    assert multi["standard_level1"] == "主营业务收入"

    tasks = {task["account"]: task for task in dict_state["tasks"]}
    pending = tasks["其他应收款_待判词XYZ"]
    assert pending["original_paths"] == ["客户专户丙_待判词XYZ"]
    assert pending["customer_level1"] == "客户专户丙"
    assert pending["task_id"] == stable_id("ACC", "其他应收款_待判词XYZ")
    assert state["semantic_account_paths"] == sorted(base)


def test_component_original_accounts_and_finalize_pairing(tmp_path: Path, monkeypatch) -> None:
    run_dir = _prepare_origin_run(tmp_path, same_voucher_two_origins=True)
    p.scan_accounts(run_dir)
    mark_dictionary_complete(run_dir)

    cls = p.run_classification(run_dir)
    assert cls.ai_tasks_missing == 0
    state = p._load_state(run_dir)
    comp = next(c for c in state["components"] if "主营业务收入_货款" in c["counterpart_accounts"])
    assert set(comp["original_counterpart_accounts"]) == {"客户专户甲_货款", "客户专户乙_货款"}

    captured: dict[str, object] = {}
    real_build = p.build_output_workbook

    def spy(model, output_path):
        captured["dictionary_rows"] = model.dictionary_rows
        return real_build(model, output_path)

    monkeypatch.setattr(p, "build_output_workbook", spy)
    p.finalize_run(run_dir, diagnostic_only=True)
    rows = [r for r in captured["dictionary_rows"] if r["规范化路径"] == "主营业务收入_货款"]
    assert {r["客户原路径"] for r in rows} == {"客户专户甲_货款", "客户专户乙_货款"}
    assert all(r["标准一级科目"] == "主营业务收入" for r in rows)
    all_pairs = {(r["客户原路径"], r["规范化路径"]) for r in captured["dictionary_rows"]}
    assert not any(raw.startswith("银行存款") and std.startswith("主营业务收入") for raw, std in all_pairs)


def _sched_setup(
    tmp_path: Path,
    packets: list[tuple[str, list[str]]],
    valid_ids: list[str],
    stage: str = "waiting_ai",
    extra_business: dict | None = None,
    manifest_override: dict | None = None,
):
    root = tmp_path / "sched_run"
    trace = root / "计算留痕数据"
    trace.mkdir(parents=True)
    backup = tmp_path / "sched_backup"
    batches = []
    active_files = []
    file_sha = {}
    all_ids: list[str] = []
    for name, ids in packets:
        pkt = trace / name
        pkt.write_text("".join(json.dumps({"task_id": tid}, ensure_ascii=False) + "\n" for tid in ids), encoding="utf-8-sig")
        active_files.append(name)
        file_sha[name] = sha256_file(pkt)
        batches.append({"batch_id": f"RUN-S-{len(batches)+1:02d}", "round": "", "file": name, "task_ids": ids})
        all_ids.extend(ids)
    manifest = {
        "run_id": "RUN-S",
        "generation": 1,
        "batch_id": "RUN-S-B001",
        "protocol_version": AI_REVIEW_ROUND_PROTOCOL_VERSION,
        "active_files": active_files,
        "task_ids": all_ids,
        "superseded_files": [],
        "batches": batches,
        "file_sha256": file_sha,
    }
    if manifest_override:
        manifest.update(manifest_override)
    business = {
        "run_id": "RUN-S",
        "context_mode": "128K",
        "stage": stage,
        "ai_tasks": [{"task_id": tid, "context": "普通任务"} for tid in all_ids],
        "ai_batch_manifest": manifest,
        "structured_ai_validation": {"valid_results": [{"task_id": t} for t in valid_ids], "missing_ids": []},
        "ai_task_receipts": {},
    }
    if extra_business:
        business.update(extra_business)
    (trace / "AI当前有效批次.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8-sig")
    (trace / "运行状态.json").write_text(json.dumps(business, ensure_ascii=False), encoding="utf-8-sig")
    initialize(root, "128K", "m", backup, run_id="RUN-S")
    return root, backup, trace


def _sem_setup(tmp_path: Path, stage: str = "waiting_dictionary", p1_ids=("D1", "D2"), p2_ids=("D3",), accepted=()):
    root = tmp_path / f"sem_{stage}"
    trace = root / "计算留痕数据"
    trace.mkdir(parents=True)
    backup = tmp_path / f"sem_bak_{stage}"
    prefix = "科目语义" if stage == "waiting_dictionary" else "摘要语义"
    sec_name = "account_dictionary" if stage == "waiting_dictionary" else "summary_semantics"
    comp_flag = "account_dictionary_completed" if stage == "waiting_dictionary" else "summary_semantics_completed"
    p1 = trace / f"{prefix}待判断_第01批.jsonl"
    p2 = trace / f"{prefix}待判断_第02批.jsonl"
    p1.write_text("".join(json.dumps({"task_id": t}) + "\n" for t in p1_ids), encoding="utf-8-sig")
    p2.write_text("".join(json.dumps({"task_id": t}) + "\n" for t in p2_ids), encoding="utf-8-sig")
    all_tasks = [{"task_id": t, "account": t, "summary": f"摘要{t}"} for t in [*p1_ids, *p2_ids]]
    section = {
        "tasks": all_tasks,
        "missing_ids": [t["task_id"] for t in all_tasks if t["task_id"] not in accepted],
        "import_locations": {},
        "batch_sha256": {p1.name: sha256_file(p1), p2.name: sha256_file(p2)},
    }
    if stage == "waiting_dictionary":
        section["valid_results"] = [{"task_id": t} for t in accepted]
    else:
        done_summaries = {t["summary"] for t in all_tasks if t["task_id"] in accepted}
        section["results"] = [{"summary": s, "status": "agent_complete"} for s in done_summaries]
    business = {
        "run_id": "RUN-SEM2",
        "context_mode": "128K",
        "stage": stage,
        sec_name: section,
        comp_flag: False,
    }
    (trace / "运行状态.json").write_text(json.dumps(business, ensure_ascii=False), encoding="utf-8-sig")
    initialize(root, "128K", "m", backup, run_id="RUN-SEM2")
    return root, trace, p1, p2, backup


def test_sched_auto_start_skips_completed_first_packet(tmp_path: Path) -> None:
    root, backup, _ = _sched_setup(
        tmp_path,
        [("AI复核请求_第01批.jsonl", ["A1", "A2"]), ("AI复核请求_第02批.jsonl", ["A3"])],
        ["A1", "A2"],
    )
    before_business = (root / "计算留痕数据" / "运行状态.json").read_bytes()
    info = start_dispatch(root, window_id="W-auto", backup_root=backup)
    assert info["task_id"] == "A3"
    assert Path(info["packet_path"]).name == "AI复核请求_第02批.jsonl"
    assert (root / "计算留痕数据" / "运行状态.json").read_bytes() == before_business


def test_sched_auto_start_partial_without_active_picks_remaining(tmp_path: Path) -> None:
    root, backup, _ = _sched_setup(tmp_path, [("AI复核请求_第01批.jsonl", ["A1", "A2"])], ["A1"])
    info = start_dispatch(root, window_id="W-part", backup_root=backup)
    assert info["task_id"] == "A2"


def test_sched_ai_closed_ids_block_auto_and_explicit(tmp_path: Path) -> None:
    root, backup, trace = _sched_setup(
        tmp_path,
        [("AI复核请求_第01批.jsonl", ["A1", "A2", "A3", "A4"])],
        ["A1"],
        extra_business={
            "ai_terminal_failure_ids": ["A2"],
            "ai_unverified_task_ids": ["A3"],
            "structured_ai_validation": {
                "valid_results": [{"task_id": "A1"}],
                "terminal_failure_ids": ["A2"],
                "unverified_ids": ["A3"],
            },
        },
    )
    pkt = trace / "AI复核请求_第01批.jsonl"
    with pytest.raises(DispatchError):
        start_dispatch(root, "A2", pkt, "W-exp-closed", backup)
    with pytest.raises(DispatchError):
        start_dispatch(root, "A3", pkt, "W-exp-unver", backup)
    info = start_dispatch(root, window_id="W-auto-closed", backup_root=backup)
    assert info["task_id"] == "A4"
    assert info["task_ids"] == ["A1", "A2", "A3", "A4"]


def test_sched_empty_active_files_rejects_expired_ai_packet(tmp_path: Path) -> None:
    root, backup, trace = _sched_setup(
        tmp_path,
        [],
        [],
        manifest_override={
            "active_files": [],
            "task_ids": ["A1"],
            "superseded_files": ["AI复核请求_旧批.jsonl"],
            "batches": [{"batch_id": "old", "round": "", "file": "AI复核请求_旧批.jsonl", "task_ids": ["A1"]}],
        },
    )
    old_pkt = trace / "AI复核请求_旧批.jsonl"
    old_pkt.write_text('{"task_id":"A1"}\n', encoding="utf-8-sig")
    before = (trace / "上下文调度状态.json").read_bytes()
    with pytest.raises(DispatchError):
        start_dispatch(root, "A1", old_pkt, "W-old-empty", backup)
    with pytest.raises(DispatchError):
        start_dispatch(root, window_id="W-auto-empty", backup_root=backup)
    assert (trace / "上下文调度状态.json").read_bytes() == before


def test_semantic_missing_packet_file_and_first_packet_pending_not_skipped(tmp_path: Path) -> None:
    root, trace, _, _, backup = _sem_setup(tmp_path)
    business = json.loads((trace / "运行状态.json").read_text(encoding="utf-8-sig"))
    business["account_dictionary"]["batch_sha256"]["科目语义待判断_第00批.jsonl"] = "0" * 64
    (trace / "运行状态.json").write_text(json.dumps(business, ensure_ascii=False), encoding="utf-8-sig")
    with pytest.raises(DispatchError, match="缺失|不存在|文件"):
        start_dispatch(root, window_id="W-missing-file", backup_root=backup)

    sub = tmp_path / "second"
    sub.mkdir()
    root2, trace2, p1b, _, backup2 = _sem_setup(
        sub, accepted=("D1",), p1_ids=("D1", "D2"), p2_ids=("D3",),
    )
    business2 = json.loads((trace2 / "运行状态.json").read_text(encoding="utf-8-sig"))
    business2["account_dictionary"]["missing_ids"] = []
    (trace2 / "运行状态.json").write_text(json.dumps(business2, ensure_ascii=False), encoding="utf-8-sig")
    info = start_dispatch(root2, window_id="W-first-pending", backup_root=backup2)
    assert info["task_id"] == "D2"
    assert Path(info["packet_path"]).resolve() == p1b.resolve()
    assert info["task_ids"] == ["D1", "D2"]


def test_semantic_explicit_blocks_structure_stage_and_other_stage(tmp_path: Path) -> None:
    root, trace, p1, _, backup = _sem_setup(tmp_path, stage="waiting_summary_semantics", p1_ids=("S1",), p2_ids=("S2",))
    d_pkt = trace / "科目语义待判断_第01批.jsonl"
    d_pkt.write_text('{"task_id":"D1","account":"A"}\n', encoding="utf-8-sig")
    business = json.loads((trace / "运行状态.json").read_text(encoding="utf-8-sig"))
    business["account_dictionary"] = {
        "tasks": [{"task_id": "D1", "account": "A"}],
        "valid_results": [],
        "missing_ids": ["D1"],
        "batch_sha256": {d_pkt.name: sha256_file(d_pkt)},
    }
    (trace / "运行状态.json").write_text(json.dumps(business, ensure_ascii=False), encoding="utf-8-sig")
    with pytest.raises(DispatchError, match="阶段|当前"):
        start_dispatch(root, "D1", d_pkt, "W-wrong-stage", backup)

    business["stage"] = "waiting_component_structure_ai"
    business["summary_semantics"]["batch_sha256"] = {
        p1.name: sha256_file(p1)
    }
    (trace / "运行状态.json").write_text(json.dumps(business, ensure_ascii=False), encoding="utf-8-sig")
    with pytest.raises(DispatchError, match="结构"):
        start_dispatch(root, "S1", p1, "W-struct-stage", backup)


def test_sched_all_accepted_and_superseded_batch_give_real_next_step(tmp_path: Path) -> None:
    root, backup, trace = _sched_setup(
        tmp_path, [("AI复核请求_第01批.jsonl", ["A1", "A2"])], ["A1", "A2"], stage="classification_completed"
    )
    business_path = trace / "运行状态.json"
    before_business = business_path.read_bytes()
    before_sched = (trace / "上下文调度状态.json").read_bytes()

    with pytest.raises(DispatchError) as exc_info:
        start_dispatch(root, window_id="W-done", backup_root=backup)
    assert "finalize" in str(exc_info.value)
    assert (trace / "上下文调度状态.json").read_bytes() == before_sched

    with pytest.raises(DispatchError):
        start_dispatch(root, "A1", trace / "AI复核请求_第01批.jsonl", "W-repeat", backup)
    assert (trace / "上下文调度状态.json").read_bytes() == before_sched

    old_pkt = trace / "AI复核请求_旧批.jsonl"
    old_pkt.write_text('{"task_id":"A1"}\n', encoding="utf-8-sig")
    with pytest.raises(DispatchError) as old_exc:
        start_dispatch(root, "A1", old_pkt, "W-old", backup)
    assert "finalize" in str(old_exc.value)
    assert business_path.read_bytes() == before_business
    assert (trace / "上下文调度状态.json").read_bytes() == before_sched

    sched_info = sched_status(root)
    assert "finalize" in sched_info["next_step"] and "可开始下一批" not in sched_info["next_step"]
    assert (trace / "上下文调度状态.json").read_bytes() == before_sched
    assert business_path.read_bytes() == before_business


def test_sched_status_direct_script_finds_cashflow_direct(tmp_path: Path) -> None:
    root, _, _ = _sched_setup(
        tmp_path, [("AI复核请求_第01批.jsonl", ["A1"])], [], stage="waiting_ai"
    )
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    proc = subprocess.run(
        [sys.executable, "-B", str(ROOT / "scripts" / "串行上下文调度.py"), "状态", "--run-dir", str(root)],
        cwd=str(tmp_path), env=env, capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    info = json.loads(proc.stdout)
    assert "开始" in info["next_step"] and "finalize" not in info["next_step"]


def _write_cli_state(run_dir: Path, state: dict) -> Path:
    trace = run_dir / "计算留痕数据"
    trace.mkdir(parents=True, exist_ok=True)
    path = trace / "运行状态.json"
    path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8-sig")
    return path


def test_status_brief_keeps_errors_first_and_compact(tmp_path: Path, capsys) -> None:
    run_dir = tmp_path / "cli_run"
    task_ids = [f"T-{i:04d}" for i in range(600)]
    state = {
        "run_id": "R-BRIEF",
        "stage": "waiting_ai",
        "context_mode": "1M",
        "ai_tasks": [{"task_id": t, "context": "普通"} for t in task_ids],
        "structured_ai_validation": {"valid_results": [{"task_id": t} for t in task_ids[:100]]},
        "ai_batch_manifest": {
            "batch_id": "B-X",
            "active_files": ["AI复核请求_第01批.jsonl"],
            "task_ids": task_ids[:20],
            "batches": [{"file": "AI复核请求_第01批.jsonl", "task_ids": task_ids[:20], "round": ""}],
        },
        "mapping_questions": [{"kind": "dataset", "file_id": f"F{i}", "file": f"f{i}.xlsx", "sheet": "s"} for i in range(50)],
    }
    state_path = _write_cli_state(run_dir, state)
    before = state_path.read_bytes()

    assert cli_main(["status", "--run-dir", str(run_dir), "--brief"]) == 0
    out_text = capsys.readouterr().out
    brief = json.loads(out_text)
    assert brief["ai_valid_count"] == 100
    assert brief["ai_task_count"] == 600
    assert brief["ai_batch_error"]
    assert brief["ai_batch_error"] in brief["next_step"]
    assert brief["next_step"].startswith("先核对并修复当前有效批次")
    for bulky in ("pending_task_ids", "active_batch_files", "mapping_questions", "structure_todos"):
        assert bulky not in brief
    assert len(out_text) < 4000
    assert state_path.read_bytes() == before

    assert cli_main(["status", "--run-dir", str(run_dir)]) == 0
    default_out = json.loads(capsys.readouterr().out)
    assert "pending_task_ids" in default_out and "active_batch_files" in default_out
    assert cli_main(["status", "--run-dir", str(run_dir), "--full"]) == 0
    full_out = json.loads(capsys.readouterr().out)
    assert full_out["ai_tasks"] == state["ai_tasks"]
    assert state_path.read_bytes() == before


def test_status_brief_semantic_counts_and_128k_next_actions(tmp_path: Path, capsys) -> None:
    run_dir = tmp_path / "sem_brief_128"
    trace = run_dir / "计算留痕数据"
    trace.mkdir(parents=True)
    pkt = trace / "科目语义待判断_第01批.jsonl"
    tids = [f"D{i}" for i in range(10)]
    pkt.write_text("".join(json.dumps({"task_id": t}) + "\n" for t in tids), encoding="utf-8-sig")
    base_state = {
        "run_id": "R-SEM-B",
        "context_mode": "128K",
        "stage": "waiting_dictionary",
        "decisions": [{"component_id": f"C{i}", "resolved": False, "decision_action": "AI复核"} for i in range(210)],
        "ai_tasks": [],
        "account_dictionary": {
            "tasks": [{"task_id": t, "account": t} for t in tids],
            "valid_results": [{"task_id": t} for t in tids[:7]],
            "missing_ids": tids[7:],
            "batch_sha256": {pkt.name: sha256_file(pkt)},
        },
    }
    state_path = _write_cli_state(run_dir, base_state)

    assert cli_main(["status", "--run-dir", str(run_dir), "--brief"]) == 0
    brief = json.loads(capsys.readouterr().out)
    assert (brief["stage_task_total"], brief["stage_received_count"], brief["stage_remaining_count"]) == (10, 7, 3)
    assert "business_pending_ai" not in brief and "ai_valid_count" not in brief
    assert "开始" in brief["next_step"] and "自动选取" in brief["next_step"]
    assert "pending_task_ids" not in brief

    sched_state = {
        "context_mode": "128K",
        "active_dispatch": {
            "task_id": "D4", "packet_path": str(pkt), "packet_task_ids": tids[4:9], "window_id": "W1",
        },
        "controller_dispatch_count": 0,
    }
    sched_path = trace / "上下文调度状态.json"
    sched_path.write_text(json.dumps(sched_state), encoding="utf-8-sig")
    assert cli_main(["status", "--run-dir", str(run_dir), "--brief"]) == 0
    active_brief = json.loads(capsys.readouterr().out)
    assert pkt.name in active_brief["next_step"] and "只补当前包缺项" in active_brief["next_step"]
    assert active_brief.get("active_packet_name") == pkt.name

    sched_state["active_dispatch"]["packet_task_ids"] = tids[:3]
    sched_path.write_text(json.dumps(sched_state), encoding="utf-8-sig")
    assert cli_main(["status", "--run-dir", str(run_dir), "--brief"]) == 0
    done_active_brief = json.loads(capsys.readouterr().out)
    assert "已收齐" in done_active_brief["next_step"] and "下一包" in done_active_brief["next_step"]

    st_with_struct = json.loads(state_path.read_text(encoding="utf-8-sig"))
    st_with_struct["component_structure_requests"] = [{"voucher_key": "V-STR"}]
    state_path.write_text(json.dumps(st_with_struct, ensure_ascii=False), encoding="utf-8-sig")
    sched_path.write_text(json.dumps({"context_mode": "128K", "active_dispatch": None, "controller_dispatch_count": 0}), encoding="utf-8-sig")
    assert cli_main(["status", "--run-dir", str(run_dir), "--brief"]) == 0
    struct_brief = json.loads(capsys.readouterr().out)
    assert "结构" in struct_brief["next_step"] and "自动选取" not in struct_brief["next_step"]

    one_m_state = dict(base_state, context_mode="1M")
    one_m_dir = tmp_path / "sem_brief_1m"
    _write_cli_state(one_m_dir, one_m_state)
    assert cli_main(["status", "--run-dir", str(one_m_dir), "--brief"]) == 0
    one_m_brief = json.loads(capsys.readouterr().out)
    assert (one_m_brief["stage_task_total"], one_m_brief["stage_remaining_count"]) == (10, 3)
    assert "调度" not in one_m_brief["next_step"]

    sum_dir = tmp_path / "sum_brief"
    sum_state = {
        "run_id": "R-SUM-B", "stage": "waiting_summary_semantics", "context_mode": "1M",
        "summary_semantics": {
            "tasks": [{"task_id": f"S{i}", "summary": f"s{i}"} for i in range(5)],
            "missing_ids": ["S3", "S4"],
            "results": [{"summary": f"s{i}", "status": "agent_complete"} for i in range(3)],
        },
    }
    _write_cli_state(sum_dir, sum_state)
    assert cli_main(["status", "--run-dir", str(sum_dir), "--brief"]) == 0
    sum_brief = json.loads(capsys.readouterr().out)
    assert (sum_brief["stage_task_total"], sum_brief["stage_received_count"], sum_brief["stage_remaining_count"]) == (5, 3, 2)
    assert "调度" not in sum_brief["next_step"]


def test_help_mentions_reason_and_brief(capsys) -> None:
    for argv in (["status", "--help"], ["confirm-components", "--help"], ["import-ai", "--help"]):
        with pytest.raises(SystemExit):
            cli_main(argv)
        text = capsys.readouterr().out
        if argv[0] == "status":
            assert "--brief" in text
        elif argv[0] == "confirm-components":
            assert "reason" in text and "..." not in text and "[...]" not in text
        else:
            assert "reason" in text


def test_account_basis_shows_full_layer_hit_word_and_source() -> None:
    rules = load_account_semantic_rules(ROOT)
    result = analyze_account_path("应收账款_北京钢材贸易有限公司", rules)
    assert "北京钢材贸易有限公司" in result.basis and "钢材" in result.basis
    assert "直接识别" in result.basis and "direct" not in result.basis
    assert "局部命中" in result.basis and "局部命中片段" not in result.basis
    assert path_basis_is_traceable(result.account, result.basis)
    assert result.candidate_item_ids == ()
    assert result.inflow_candidate_item_ids == ("CFO-01",)
    assert result.outflow_candidate_item_ids == ("CFO-01",)
    assert result.quality.value == 45 and result.status == "固定规则完整解释"
    assert result.unresolved_slots == ()

    component = CashflowComponent(
        component_id="CMP-T1", voucher_key="V-T1", summary="收货款",
        cash_delta_cent=10000, counterpart_accounts=(result.account,),
    )
    hits = score_dictionary_hits(component, load_common_dictionary(ROOT))
    assert [(h.score, h.candidate_item_ids) for h in hits] == [(45, ("CFO-01",))]


def test_account_basis_marks_inheritance_and_keeps_pending_scope() -> None:
    rules = load_account_semantic_rules(ROOT)
    inherited = analyze_account_path("应付职工薪酬_养老保险", rules)
    assert "第2层“养老保险”=staff_detail（父层继承）" in inherited.basis
    assert inherited.outflow_candidate_item_ids == ("CFO-05",)
    assert inherited.quality.value == 45 and inherited.unresolved_slots == ()

    partial = analyze_account_path("银行存款_活期利息收入", rules)
    task = build_account_agent_task(partial)
    assert set(task) == {
        "account", "account_levels", "recognized_concepts", "unresolved_slots", "instruction",
    }
    assert [s["level_index"] for s in task["unresolved_slots"]] == [s.level_index for s in partial.unresolved_slots]
    assert "item_id" not in json.dumps(task, ensure_ascii=False)
