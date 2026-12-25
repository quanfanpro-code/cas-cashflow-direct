from __future__ import annotations

import json
from pathlib import Path

import pytest

from cashflow_direct.cli import build_parser, main as cli_main
from cashflow_direct.pipeline import build_short_progress
from tests.fixture_factory import (
    mark_dictionary_complete,
    write_end_to_end_case,
    write_ai_end_to_end_case,
)


def _read_state(run_dir: Path) -> dict:
    return json.loads((Path(run_dir) / "计算留痕数据" / "运行状态.json").read_text(encoding="utf-8-sig"))


def _preflight_args(source: Path, out: Path, mode: str = "1M") -> list[str]:
    return [
        "preflight",
        "--overall", "1000000",
        "--performance", "750000",
        "--trivial", "50000",
        "--context-mode", mode,
        "--output-parent", str(out),
        "--paths", str(source),
    ]


def test_cli_preflight_merges_explicit_statement_and_reports_dedup_conflict(tmp_path: Path, capsys):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    journal, statement = write_end_to_end_case(in_dir, include_existing_statement=True)
    statement_only_args = [
        "preflight",
        "--overall", "1000000", "--performance", "750000", "--trivial", "50000",
        "--paths", str(journal), "--statement-path", str(statement),
        "--output-parent", str(tmp_path / "out_merge"),
    ]
    assert cli_main(statement_only_args) == 0
    receipt = json.loads(capsys.readouterr().out)
    run_dir = Path(receipt["run_dir"])
    state = _read_state(run_dir)
    assert state["existing_statement_path"] == str(statement)
    assert receipt["source_entry_count"] > 0
    statement_files = [f for f in state["files"] if Path(f["path"]).resolve() == statement.resolve()]
    assert len(statement_files) == 1
    assert "next_step" in receipt and receipt["next_step"] == build_short_progress(state, run_dir)["next_step"]
    assert "mapping_questions" in receipt

    # 同一路径同时出现在 --paths 与 --statement-path 时按路径去重，不重复登记
    dup_args = [
        "preflight",
        "--overall", "1000000", "--performance", "750000", "--trivial", "50000",
        "--paths", str(journal), str(statement), str(statement),
        "--statement-path", str(statement),
        "--output-parent", str(tmp_path / "out_dup"),
    ]
    assert cli_main(dup_args) == 0
    dup_receipt = json.loads(capsys.readouterr().out)
    dup_state = _read_state(Path(dup_receipt["run_dir"]))
    assert [f for f in dup_state["files"] if Path(f["path"]).resolve() == statement.resolve()]

    # 指定正表与另一不同路径输入内容完全相同：去重冲突必须明确报错列出冲突文件，不静默排除
    copy_stmt = statement.parent / "正表副本_不同文件名.xlsx"
    copy_stmt.write_bytes(statement.read_bytes())
    conflict_args = [
        "preflight",
        "--overall", "1000000", "--performance", "750000", "--trivial", "50000",
        "--paths", str(journal), str(copy_stmt), str(statement),
        "--statement-path", str(statement),
        "--output-parent", str(tmp_path / "out_conflict"),
    ]
    assert cli_main(conflict_args) == 1
    err = json.loads(capsys.readouterr().out)
    assert "重复" in err["message"] or "冲突" in err["message"]
    assert "正表副本_不同文件名.xlsx" in err["message"]


def test_cli_preflight_128k_auto_initializes_bound_scheduler_and_1m_untouched(tmp_path: Path, capsys):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    source = write_ai_end_to_end_case(in_dir)
    assert cli_main(_preflight_args(source, tmp_path / "out128", "128K")) == 0
    receipt = json.loads(capsys.readouterr().out)
    run_dir = Path(receipt["run_dir"])
    sched_path = run_dir / "计算留痕数据" / "上下文调度状态.json"
    assert sched_path.is_file()
    sched = json.loads(sched_path.read_text(encoding="utf-8-sig"))
    assert sched["context_mode"] == "128K"
    assert sched["run_id"] == _read_state(run_dir)["run_id"]
    assert receipt["context_mode"] == "128K" or _read_state(run_dir)["context_mode"] == "128K"
    assert "next_step" in receipt

    # 重复初始化沿用已有调度，不清空进度
    from scripts.串行上下文调度 import initialize

    sched["completed_task_ids"] = ["KEEP-1"]
    sched["controller_dispatch_count"] = 3
    sched_path.write_text(json.dumps(sched, ensure_ascii=False), encoding="utf-8-sig")
    again = initialize(run_dir, "128K", "other-model", tmp_path / "b", run_id=sched["run_id"])
    assert again["completed_task_ids"] == ["KEEP-1"]
    assert again["controller_dispatch_count"] == 3

    assert cli_main(_preflight_args(source, tmp_path / "out1m", "1M")) == 0
    pre_1m = json.loads(capsys.readouterr().out)
    assert not (Path(pre_1m["run_dir"]) / "计算留痕数据" / "上下文调度状态.json").exists()


def test_mapping_help_examples_and_stage_classify_short_receipts(tmp_path: Path, capsys):
    parser = build_parser()
    sub_actions = [a for a in parser._actions if hasattr(a, "choices") and a.choices]
    mapping_help = sub_actions[0].choices["confirm-mapping"].format_help()
    account_help = sub_actions[0].choices["confirm-account-mapping"].format_help()
    assert "debit" in mapping_help and "statement" in mapping_help
    assert "生产成本" in account_help
    import_ai_help = sub_actions[0].choices["import-ai"].format_help()
    import_sem_help = sub_actions[0].choices["import-dictionary"].format_help()
    assert "非必需" in import_ai_help or "可选" in import_ai_help
    assert "非必需" in import_sem_help

    # 先跑科目映射与现金范围回执，均给出 build_short_progress 的真实下一步
    from openpyxl import Workbook

    source = tmp_path / "映射待确认.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["日期", "凭证号", "摘要", "科目", "借方", "贷方", "现流项目"])
    ws.append(["2026-01-01", "记-1", "付款", "银行存款_一般户", None, 100, "支付其他经营现金"])
    ws.append(["2026-01-01", "记-1", "付款", "客户自定义成本_检验费", 100, None, "支付其他经营现金"])
    wb.save(source)
    wb.close()

    assert cli_main(_preflight_args(source, tmp_path / "out_map")) == 0
    pre = json.loads(capsys.readouterr().out)
    run_dir = Path(pre["run_dir"])
    state = _read_state(run_dir)
    assert "account_mapping_pending" in pre or state["stage"] == "waiting_account_mapping"

    decisions = json.dumps({item["original_level1"]: (item.get("candidate_standard_names")[0] if item.get("candidate_standard_names") else "生产成本") for item in state["account_mapping_records"] if item["status"] != "confirmed"}, ensure_ascii=False)
    assert cli_main(["confirm-account-mapping", "--run-dir", str(run_dir), "--decisions", decisions]) == 0
    mapped_receipt = json.loads(capsys.readouterr().out)
    state = _read_state(run_dir)
    expected_next = build_short_progress(state, run_dir)["next_step"]
    assert mapped_receipt["next_step"] == expected_next
    assert mapped_receipt["next_action"] == expected_next

    assert cli_main(["confirm-cash", "--run-dir", str(run_dir), "--decisions", json.dumps(_recommended_cash(run_dir), ensure_ascii=False)]) == 0
    cash_receipt = json.loads(capsys.readouterr().out)
    state = _read_state(run_dir)
    assert cash_receipt["next_step"] == build_short_progress(state, run_dir)["next_step"]

    assert cli_main(["supplement-cash", "--run-dir", str(run_dir), "--opening", "0", "--closing", "0", "--fx", "0", "--source-note", "测试现金资料"]) == 0
    supplement = json.loads(capsys.readouterr().out)
    assert supplement["next_step"] == build_short_progress(_read_state(run_dir), run_dir)["next_step"]

    mark_dictionary_complete(run_dir)
    assert cli_main(["classify", "--run-dir", str(run_dir)]) == 0
    cls = json.loads(capsys.readouterr().out)
    state = _read_state(run_dir)
    assert cls["next_step"] == build_short_progress(state, run_dir)["next_step"]
    assert cls["progress"]["next_step"] == cls["next_step"]


def _recommended_cash(run_dir: Path) -> dict:
    return _read_state(run_dir)["recommended_cash_decisions"]


def test_real_128k_two_summary_packets_flow_via_cli_and_suggested_import_command(tmp_path: Path, capsys, monkeypatch):
    import os
    import subprocess
    from openpyxl import Workbook
    from scripts.串行上下文调度 import main as sched_main

    wb = Workbook()
    ws = wb.active
    ws.append(["日期", "凭证号", "摘要", "科目编码", "科目", "借方", "贷方", "现流项目"])
    for i in range(1, 31):
        text = f"某笔代垫不明杂费尾款{i:02d}号"
        ws.append(["2026-01-01", f"记-{i}", text, "1002", "银行存款", None, 1000, "收到其他与经营活动有关的现金"])
        ws.append(["2026-01-01", f"记-{i}", text, "2202", "其他应付款_待核", 1000, None, "收到其他与经营活动有关的现金"])
    balances = wb.create_sheet("现金余额资料")
    balances.append(["项目", "金额"])
    balances.append(["期初现金及现金等价物余额", 0])
    balances.append(["期末现金及现金等价物余额", -30000])
    balances.append(["汇率变动对现金及现金等价物的影响", 0])
    source = tmp_path / "摘要两批.xlsx"
    wb.save(source)
    wb.close()

    assert cli_main(_preflight_args(source, tmp_path / "out_real", "128K")) == 0
    pre = json.loads(capsys.readouterr().out)
    run_dir = Path(pre["run_dir"])
    assert cli_main(["confirm-cash", "--run-dir", str(run_dir), "--decisions", json.dumps(pre["recommended_cash_decisions"], ensure_ascii=False)]) == 0
    capsys.readouterr()
    mark_dictionary_complete(run_dir)
    assert cli_main(["classify", "--run-dir", str(run_dir)]) == 0
    capsys.readouterr()
    assert _read_state(run_dir)["stage"] == "waiting_summary_semantics"

    backup = tmp_path / "backup_real"
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    names = []
    last_out = None
    for step in (1, 2):
        assert sched_main(["开始", "--run-dir", str(run_dir), "--window-id", f"W{step}", "--backup-root", str(backup)]) == 0
        started = json.loads(capsys.readouterr().out)
        packet = Path(started["packet_path"])
        names.append(packet.name)
        rows = [json.loads(line) for line in packet.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
        out_path = Path(started["suggested_result_path"])
        assert not out_path.exists()
        out_path.write_text(
            "".join(
                json.dumps({"task_id": r["task_id"], "summary": r["summary"], "outcome": "source_insufficient", "spans": []}, ensure_ascii=False) + "\n"
                for r in rows
            ),
            encoding="utf-8",
        )
        last_out = out_path
        proc = subprocess.run(started["import_command"], capture_output=True, text=True, encoding="utf-8", env=env)
        assert proc.returncode == 0, proc.stdout or proc.stderr
        imported = json.loads(proc.stdout)
        assert imported.get("next_step")

    assert names[0].endswith("第01批.jsonl") and names[1].endswith("第02批.jsonl"), names
    from scripts.串行上下文调度 import status as sched_status

    active = sched_status(run_dir)["active_dispatch"]
    assert active is not None and active["packet_task_ids"]
    assert sched_main([
        "完成", "--run-dir", str(run_dir), "--task-id", active["task_id"],
        "--result", str(last_out), "--business-anchor", str(run_dir / "计算留痕数据" / "运行状态.json"),
        "--backup-root", str(backup),
    ]) == 0
    capsys.readouterr()
    assert sched_status(run_dir)["active_dispatch"] is None
    assert sched_status(run_dir)["controller_dispatch_count"] == 2
    assert cli_main(["classify", "--run-dir", str(run_dir)]) == 0


def test_cli_preflight_128k_subprocess_init_and_size_first_hash_check(tmp_path: Path, capsys, monkeypatch):
    import subprocess
    import cashflow_direct.cli as cli_mod

    in_dir = tmp_path / "in_size"
    in_dir.mkdir()
    journal, statement = write_end_to_end_case(in_dir, include_existing_statement=True)
    assert journal.stat().st_size != statement.stat().st_size

    calls: list[str] = []
    real_sha = cli_mod._sha256

    def sha_spy(path):
        calls.append(str(path))
        return real_sha(path)

    monkeypatch.setattr(cli_mod, "_sha256", sha_spy)
    real_run = subprocess.run
    run_cmds: list[list[str]] = []

    def run_spy(cmd, *args, **kwargs):
        run_cmds.append([str(c) for c in cmd])
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(cli_mod.subprocess, "run", run_spy)

    args = [
        "preflight", "--overall", "1000000", "--performance", "750000", "--trivial", "50000",
        "--context-mode", "128K", "--output-parent", str(tmp_path / "out_sub"),
        "--paths", str(journal), "--statement-path", str(statement),
    ]
    assert cli_mod.main(args) == 0
    pre = json.loads(capsys.readouterr().out)
    assert calls == [], f"不同大小文件不应触发CLI预读哈希：{calls}"
    assert any("初始化" in cmd and any("串行上下文调度.py" in part for part in cmd) for cmd in run_cmds), run_cmds
    sched = json.loads((Path(pre["run_dir"]) / "计算留痕数据" / "上下文调度状态.json").read_text(encoding="utf-8-sig"))
    assert sched["run_id"] == pre["run_id"]

    # 同大小不同路径时才调用哈希核验：直接测试内部合并函数，不触发底层登记
    same_copy = tmp_path / "同大小副本.xlsx"
    same_copy.write_bytes(journal.read_bytes())
    calls.clear()
    with pytest.raises(ValueError, match="重复|冲突"):
        cli_mod._merge_statement_input([Path(journal)], Path(same_copy))
    assert len(calls) >= 1

    # 1M 绝不调用调度子命令
    run_cmds.clear()
    args_1m = list(args)
    args_1m[args_1m.index("128K")] = "1M"
    args_1m[args_1m.index(str(tmp_path / "out_sub"))] = str(tmp_path / "out_1m_sub")
    assert cli_mod.main(args_1m) == 0
    capsys.readouterr()
    assert run_cmds == []


def test_ai_start_commands_register_dispatch_then_import_without_host_logs(tmp_path: Path, capsys):
    import shlex
    from scripts.串行上下文调度 import main as sched_main
    from tests.fixture_factory import write_ai_batch_case
    from tests.test_pipeline import _structured_ai_payload

    in_dir = tmp_path / "ai_in"
    in_dir.mkdir()
    source = write_ai_batch_case(in_dir, 2)
    assert cli_main([
        "preflight", "--overall", "1000000", "--performance", "50000", "--trivial", "10000",
        "--context-mode", "128K", "--output-parent", str(tmp_path / "out_ai"), "--paths", str(source),
    ]) == 0
    pre = json.loads(capsys.readouterr().out)
    run_dir = Path(pre["run_dir"])
    assert cli_main(["confirm-cash", "--run-dir", str(run_dir), "--decisions", json.dumps(pre["recommended_cash_decisions"], ensure_ascii=False)]) == 0
    capsys.readouterr()
    mark_dictionary_complete(run_dir)
    assert cli_main(["classify", "--run-dir", str(run_dir)]) == 0
    capsys.readouterr()
    assert _read_state(run_dir)["stage"] == "waiting_ai"

    # 测试显式给定的真实测试窗口与上下文标识，不由调度器生成
    real_window = "W-REAL-TEST-01"
    real_session = "TEST-CTX-REAL-001"
    backup = tmp_path / "ai_backup"
    assert sched_main(["开始", "--run-dir", str(run_dir), "--window-id", real_window, "--backup-root", str(backup)]) == 0
    started = json.loads(capsys.readouterr().out)
    assert "record_dispatch_command" not in started
    assert "session_id" not in started
    assert "import-ai" in started["import_command"]
    assert "--execution-windows" not in started["import_command"]
    assert "--session-id" not in started["import_command"]
    assert started["task_ids"] and started["batch_id"]
    assert "record-ai-dispatch" in started["next_step"] and "真实" in started["next_step"]
    assert not list((run_dir / "计算留痕数据").glob("调度窗口_*.json"))

    st = _read_state(run_dir)
    target_ids = [str(v) for v in started["task_ids"]]
    task_by_id = {str(t["task_id"]): t for t in st["ai_tasks"]}
    tasks = [task_by_id[tid] for tid in target_ids if tid in task_by_id]
    assert tasks
    out_path = Path(started["suggested_result_path"])
    assert out_path.name.startswith("结果_")
    manifest = st["ai_batch_manifest"]
    rows = [
        {**_structured_ai_payload(t), "run_id": st["run_id"], "batch_id": manifest.get("task_batch_ids", {}).get(t["task_id"], manifest["batch_id"])}
        for t in tasks
    ]
    out_path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")

    assert cli_main([
        "record-ai-dispatch", "--run-dir", str(run_dir),
        "--window-id", real_window, "--session-id", real_session,
        "--task-ids", *target_ids, "--batch-id", started["batch_id"],
        "--packet-path", started["packet_path"], "--run-id", st["run_id"],
    ]) == 0
    capsys.readouterr()
    after_rec = _read_state(run_dir)
    assert any(r.get("session_id") == real_session and r.get("window_id") == real_window for r in after_rec.get("ai_dispatches", ()))

    tokens = [t.strip('"') for t in shlex.split(started["import_command"], posix=False)]
    import_args = tokens[tokens.index("import-ai"):]
    assert cli_main(import_args) == 0
    capsys.readouterr()
    accepted = {v["task_id"] for v in _read_state(run_dir)["structured_ai_validation"]["valid_results"]}
    assert all(str(t["task_id"]) in accepted for t in tasks)


def test_classify_cli_status_reflects_structure_todo_over_pending_dictionary(tmp_path: Path, capsys, monkeypatch):
    from cashflow_direct import pipeline as p
    from tests.test_structure_pipeline import start_run

    run_dir = start_run(tmp_path)
    st = p._load_state(run_dir)
    st["account_dictionary_completed"] = False
    p._save_state(run_dir, st)

    def fake_scan(target):
        cur = p._load_state(target)
        cur["account_dictionary_completed"] = False
        cur["stage"] = "waiting_dictionary"
        cur["account_dictionary"] = {"missing_ids": ["D1", "D2", "D3"], "tasks": []}
        p._save_state(target, cur)
        return {"status": "待科目语义确认", "missing": 3}

    monkeypatch.setattr(p, "scan_accounts", fake_scan)
    assert cli_main(["classify", "--run-dir", str(run_dir)]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["progress"]["structure_todo_count"] == 1
    assert "结构" in receipt["next_step"]
    assert receipt["status"] == "待确认业务组成结构"
    assert receipt["ai_tasks_missing"] == 3

    raw = p.run_classification(run_dir)
    assert raw.status == "待科目语义确认" and raw.ai_tasks_missing == 3
