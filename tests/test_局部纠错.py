from __future__ import annotations

import json
from pathlib import Path

import pytest
from openpyxl import Workbook

import cashflow_direct.pipeline as p
from cashflow_direct.ai_review import merge_structured_ai_results
from cashflow_direct.component_structure_ai import build_structure_ai_tasks
from cashflow_direct.models import AITask
from cashflow_direct.pipeline import (
    confirm_cash_scope,
    import_ai_results,
    import_component_structure_ai_results,
    import_dictionary_results,
    import_summary_results,
    run_classification,
    run_preflight,
    scan_accounts,
)
from cashflow_direct.summary_semantics import (
    analyze_summary,
    build_summary_agent_task,
    load_summary_rules,
)
from tests.fixture_factory import mark_dictionary_complete

ROOT = Path(__file__).resolve().parents[1]


def _write_jsonl(path: Path, lines: list[str]) -> None:
    path.write_text("".join(line + "\n" for line in lines), encoding="utf-8-sig")


def _json_line(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _ai_payload(task: dict, *, candidate: str | None = None) -> dict:
    item = candidate or str(task["candidate_item_ids"][0])
    context = str(task["context"])
    summary_text = context.split("摘要原文：", 1)[1].split("；", 1)[0]
    account_path = context.split("完整对方科目路径：", 1)[1].split("；", 1)[0]
    summary_candidates = task.get("summary_candidate_item_ids")
    account_candidates = task.get("account_path_candidate_item_ids")
    summary_ok = candidate is not None or (
        item in (task["candidate_item_ids"] if summary_candidates is None else summary_candidates)
    )
    account_ok = candidate is not None or (
        item in (task["candidate_item_ids"] if account_candidates is None else account_candidates)
    )

    def side(ok: bool, basis: str, fact: str) -> dict:
        return {
            "candidate_item_id": item if ok else "",
            "candidate_item_ids": [item] if ok else [],
            "quality": "strong" if ok else "invalid",
            "basis_text": basis if ok else "",
            "classification_facts": [fact] if ok else [],
            "conflict": False,
        }

    review_round = (
        "A" if "；独立复核A：" in context
        else "B" if "；独立复核B：" in context
        else "C" if "；独立复核C：" in context
        else "single"
    )
    return {
        "task_id": task["task_id"],
        "component_id": task["component_id"],
        "summary": side(summary_ok, summary_text, "summary:collect"),
        "account_path": side(account_ok, account_path, "account:revenue"),
        "sources_independent": summary_ok and account_ok,
        "business_conflict": False,
        "direction_status": "compatible",
        "reason": "核对摘要与对方科目原文后判断",
        "alternative_item_ids": [],
        "note_ids": [],
        "review_round": review_round,
        "reviewer_id": f"复核人-{task['task_id']}",
        "model_id": "虚构模型",
        "reviewed_at": "2020-01-01T00:00:00+00:00",
        "prior_result_difference": (
            "首轮复核，无前序结果" if review_round in {"single", "A"}
            else "第二轮重新核对原文结构差异"
        ),
    }


def _write_classification_case(root: Path, *, count: int = 1) -> Path:
    path = root / "虚构分类账.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "序时账"
    sheet.append(["日期", "凭证号", "摘要", "科目", "借方", "贷方", "现流项目"])
    pairs = (("销售回款", "主营业务收入"), ("销售回款", "其他应收款_甲单位"))
    total = 0
    for index in range(count):
        voucher = f"记-{index + 1}"
        summary, counterpart = pairs[index % len(pairs)]
        amount = 5000 - index * 1000
        total += amount
        sheet.append(["2026-01-01", voucher, summary, "1002 银行存款", amount, None, "收到其他与经营活动有关的现金"])
        sheet.append(["2026-01-01", voucher, summary, counterpart, None, amount, "收到其他与经营活动有关的现金"])
    balances = workbook.create_sheet("现金余额资料")
    balances.append(["项目", "金额"])
    balances.append(["期初现金及现金等价物余额", 0])
    balances.append(["期末现金及现金等价物余额", total])
    balances.append(["汇率变动对现金及现金等价物的影响", 0])
    workbook.save(path)
    workbook.close()
    return path


def _start_classification_run(tmp_path: Path, *, count: int = 1) -> tuple[Path, list[dict]]:
    source = _write_classification_case(tmp_path, count=count)
    preflight = run_preflight([source], ("10000", "5000", "500"), tmp_path)
    confirm_cash_scope(preflight.run_dir, dict(preflight.recommended_cash_decisions))
    mark_dictionary_complete(preflight.run_dir)
    run_classification(preflight.run_dir)
    state = p._load_state(preflight.run_dir)
    return preflight.run_dir, state["ai_tasks"]


def test_摘要逐行隔离坏行保留进度与不足终态(monkeypatch, tmp_path: Path) -> None:
    rules = load_summary_rules(ROOT)
    summaries = ["代甲方向乙方转处理尾款", "支付鉴定试验费"]
    tasks = [build_summary_agent_task(analyze_summary(s, rules)) for s in summaries]
    state = {
        "summary_semantics": {
            "tasks": tasks,
            "results": [p._summary_result_to_dict(analyze_summary(s, rules)) for s in summaries],
            "missing_ids": [t["task_id"] for t in tasks],
        },
        "summary_semantics_completed": False,
    }
    saved = []
    monkeypatch.setattr(p, "_load_state", lambda _path: state)
    monkeypatch.setattr(p, "_assert_inputs_unchanged", lambda _state: None)
    monkeypatch.setattr(p, "_save_state", lambda _path, s: saved.append(s))

    bad_span = {
        "task_id": tasks[1]["task_id"],
        "summary": summaries[1],
        "outcome": "resolved",
        "spans": [{"slot": "purpose", "value": "pay_debt", "text": "不存在", "start": 0, "end": 3}],
    }
    duplicate = {
        "task_id": tasks[0]["task_id"],
        "summary": summaries[0],
        "outcome": "resolved",
        "spans": [],
    }
    path = tmp_path / "摘要混合.jsonl"
    _write_jsonl(path, [
        "{坏JSON",
        _json_line({"task_id": tasks[0]["task_id"], "summary": summaries[0], "outcome": "source_insufficient", "spans": []}),
        _json_line(bad_span),
        _json_line({"task_id": "UNKNOWN-S", "summary": "x", "outcome": "source_insufficient", "spans": []}),
        _json_line(duplicate),
    ])

    first = import_summary_results(tmp_path, path)
    assert first["status"] == "AI 未完成"
    assert first["missing_ids"] == [tasks[1]["task_id"]]
    lines = {err["line"] for err in first["errors"]}
    assert {1, 3, 4, 5} <= lines
    assert all(err["reason"] and err["action"] for err in first["errors"])
    stored_results = {r["summary"]: r for r in state["summary_semantics"]["results"]}
    insufficient = stored_results[summaries[0]]
    assert insufficient["status"] == "agent_insufficient"
    assert insufficient["unexplained_spans"]
    assert state["summary_semantics"]["import_locations"][tasks[0]["task_id"]]["line"] == 2
    assert saved

    second_path = tmp_path / "摘要补齐.jsonl"
    _write_jsonl(second_path, [
        _json_line({"task_id": tasks[1]["task_id"], "summary": summaries[1], "outcome": "source_insufficient", "spans": []}),
    ])
    second = import_summary_results(tmp_path, second_path)
    assert second["status"] == "摘要语义已导入"
    assert state["summary_semantics_completed"] is True
    after = {r["summary"]: r["status"] for r in state["summary_semantics"]["results"]}
    assert after == {summaries[0]: "agent_insufficient", summaries[1]: "agent_insufficient"}


def test_科目语义部分成功落盘并给逐行原因(tmp_path: Path) -> None:
    path = tmp_path / "虚构科目账.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "序时账"
    sheet.append(["日期", "凭证号", "摘要", "科目编码", "科目", "借方", "贷方", "现流项目"])
    sheet.append(["2026-01-01", "记-1", "支付设备款", "1002", "银行存款", None, 1000, "购建固定资产支付的现金"])
    sheet.append(["2026-01-01", "记-1", "支付设备款", "2202", "应付账款_全新明细段XYZ", 1000, None, "购建固定资产支付的现金"])
    sheet.append(["2026-01-02", "记-2", "支付服务费", "1002", "银行存款", None, 2000, "支付其他与经营活动有关的现金"])
    sheet.append(["2026-01-02", "记-2", "支付尾款", "2202", "应付账款_神秘尾款段QWERT", 2000, None, "支付其他与经营活动有关的现金"])
    balances = workbook.create_sheet("现金余额资料")
    balances.append(["项目", "金额"])
    balances.append(["期初现金及现金等价物余额", 0])
    balances.append(["期末现金及现金等价物余额", -3000])
    balances.append(["汇率变动对现金及现金等价物的影响", 0])
    workbook.save(path)
    workbook.close()

    preflight = run_preflight([path], ("1000000", "750000", "50000"), tmp_path)
    confirm_cash_scope(preflight.run_dir, dict(preflight.recommended_cash_decisions))
    scan_accounts(preflight.run_dir)
    state = p._load_state(preflight.run_dir)
    tasks = state["account_dictionary"]["tasks"]
    assert len(tasks) >= 2
    chosen = tasks[:2]
    result_path = tmp_path / "科目混合.jsonl"
    _write_jsonl(result_path, [
        "不是JSON",
        _json_line({"task_id": "NOPE", "account": "x", "node_concepts": [], "relations": []}),
        _json_line({"task_id": chosen[0]["task_id"], "account": "错误科目名", "node_concepts": [], "relations": []}),
        _json_line({"task_id": chosen[1]["task_id"], "account": chosen[1]["account"], "node_concepts": [], "relations": []}),
    ])
    result = import_dictionary_results(preflight.run_dir, result_path)
    assert result["status"] == "AI 未完成"
    assert {1, 2, 3} <= {err["line"] for err in result["errors"]}
    saved = p._load_state(preflight.run_dir)["account_dictionary"]
    assert [item["task_id"] for item in saved["valid_results"] if item.get("task_id")] == [chosen[1]["task_id"]]
    assert chosen[0]["task_id"] in saved["missing_ids"]
    assert chosen[1]["task_id"] not in saved["missing_ids"]


def test_结构复核混合坏行隔离并给出逐行原因(monkeypatch, tmp_path: Path) -> None:
    request = {
        "voucher_key": "V-1",
        "cash_delta_cent": -10000,
        "candidate_entry_id_combinations": (("E-1", "E-3"), ("E-2", "E-3")),
        "search_complete": True,
    }
    tasks = build_structure_ai_tasks(request, "M2", ("A", "B"))
    state: dict[str, object] = {
        "run_id": "RUN-S",
        "component_structure_requests": [request],
        "component_structure_ai_tasks": [p.asdict(t) for t in tasks],
        "component_structure_ai_results": [],
    }
    monkeypatch.setattr(p, "_load_state", lambda _path: state)
    monkeypatch.setattr(p, "_assert_inputs_unchanged", lambda _state: None)
    monkeypatch.setattr(p, "_save_state", lambda _path, _state: None)

    def valid(task, reviewer: str) -> dict:
        return {
            "task_id": task.task_id,
            "voucher_key": task.voucher_key,
            "review_round": task.review_round,
            "selected_entry_ids": list(task.candidate_entry_id_combinations[0]),
            "confidence": "high",
            "reason": "金额守恒且对应既有候选",
            "reviewer_id": reviewer,
            "model_id": "M-1",
            "reviewed_at": "2026-01-01T00:00:00+08:00",
        }

    good_a = valid(tasks[0], "R-A")
    bad_b = {**valid(tasks[1], "R-B"), "selected_entry_ids": ["E-999"]}
    result_path = tmp_path / "结构混合.jsonl"
    _write_jsonl(result_path, [
        "{坏行",
        _json_line(good_a),
        _json_line(bad_b),
        _json_line({"task_id": "SAI-UNKNOWN"}),
    ])
    result = import_component_structure_ai_results(tmp_path, result_path)
    assert result["status"] == "AI 未完成"
    assert [item["task_id"] for item in state["component_structure_ai_results"]] == [tasks[0].task_id]
    error_lines = {err["line"] for err in result["errors"]}
    assert {1, 3, 4} <= error_lines
    assert all(err["reason"] and err["action"] for err in result["errors"])


def test_分类越界空集合事实质量失败指侧别且仅重发未完成项(tmp_path: Path) -> None:
    from tests.fixture_factory import write_ai_batch_case
    case_root = tmp_path / "两互盲业务"
    case_root.mkdir()
    source = write_ai_batch_case(case_root, 2)
    preflight = run_preflight([source], ("1000000", "50000", "10000"), case_root)
    confirm_cash_scope(preflight.run_dir, preflight.recommended_cash_decisions)
    mark_dictionary_complete(preflight.run_dir)
    run_classification(preflight.run_dir)
    run_dir = preflight.run_dir
    state0 = p._load_state(run_dir)
    active_ids = set(state0["ai_batch_manifest"]["task_ids"])
    tasks = [
        t for t in state0["ai_tasks"]
        if t["task_id"] in active_ids and "；独立复核A：" in t["context"]
    ]
    assert len(tasks) >= 2
    trace_dir = run_dir / "计算留痕数据"
    old_batches = sorted(pth.name for pth in trace_dir.glob("AI复核请求_*.jsonl"))
    assert old_batches

    good = _ai_payload(tasks[0])
    bad = _ai_payload(tasks[1])
    bad["summary"] = {
        "candidate_item_id": "CFI-06",
        "quality": "strong",
        "basis_text": "不在任务上下文里的依据",
        "classification_facts": [],
        "conflict": False,
    }
    bad["account_path"] = {
        "candidate_item_id": "",
        "candidate_item_ids": [],
        "quality": "strong",
        "basis_text": "主营业务收入",
        "classification_facts": ["account:revenue"],
        "conflict": False,
    }
    result_path = tmp_path / "分类混合.jsonl"
    _write_jsonl(result_path, ["{坏JSON", _json_line(good), _json_line(bad)])

    from tests.互盲合成辅助 import run_with_proof
    imported = run_with_proof(run_dir, result_path, [good], work_dir=tmp_path)
    assert imported.status == "AI 未完成"
    assert imported.valid_count == 1
    state = p._load_state(run_dir)
    validation = state["structured_ai_validation"]
    task_errors = [e for e in validation["errors"] if e.get("task_id") == tasks[1]["task_id"]]
    summary_errors = [e for e in task_errors if e.get("side") == "summary"]
    account_errors = [e for e in task_errors if e.get("side") == "account_path"]
    assert summary_errors and account_errors
    assert all(e["reason"] and e["action"] for e in task_errors)
    assert any("候选" in e["reason"] or "依据" in e["reason"] or "事实" in e["reason"] for e in summary_errors)
    assert any("候选" in e["reason"] for e in account_errors)
    assert state["ai_task_attempts"].get(tasks[1]["task_id"]) == 1
    assert tasks[0]["task_id"] not in state["ai_task_attempts"]

    receipt = state["ai_task_receipts"][tasks[0]["task_id"]]
    assert receipt["run_id"] == state["run_id"]
    assert receipt["received_at"] != good["reviewed_at"]
    assert receipt["review_round"] == good["review_round"]

    manifest = json.loads((trace_dir / "AI当前有效批次.json").read_text(encoding="utf-8-sig"))
    assert manifest["run_id"] == state["run_id"]
    assert set(manifest["task_ids"]) == {tasks[1]["task_id"]}
    assert set(old_batches) <= set(manifest["superseded_files"])
    assert manifest["active_files"]
    for name in manifest["active_files"]:
        lines = (trace_dir / name).read_text(encoding="utf-8-sig").splitlines()
        ids = {json.loads(line)["task_id"] for line in lines if line.strip()}
        assert ids == {tasks[1]["task_id"]}
    for name in old_batches:
        assert (trace_dir / name).is_file()


def test_分类重复提交时间变化幂等改名不覆盖与真冲突拦截(tmp_path: Path) -> None:
    from tests.互盲合成辅助 import run_with_proof
    run_dir, tasks = _start_classification_run(tmp_path, count=1)
    active_ids = p._load_state(run_dir)["ai_batch_manifest"]["task_ids"]
    task = next(t for t in tasks if t["task_id"] in set(active_ids))
    first_path = tmp_path / "首次.jsonl"
    original = _ai_payload(task)
    _write_jsonl(first_path, [_json_line(original)])
    run_with_proof(run_dir, first_path, [original], work_dir=tmp_path)
    before = p._load_state(run_dir)
    assert [r["task_id"] for r in before["structured_ai_validation"]["valid_results"]] == [task["task_id"]]
    prior_result = before["structured_ai_validation"]["valid_results"][0]
    attempts_before = dict(before["ai_task_attempts"])
    receipt_before = before["ai_task_receipts"][task["task_id"]]

    changed_time = {**original, "reviewed_at": "2026-12-24T10:00:00+08:00"}
    second_path = tmp_path / "改时间.jsonl"
    _write_jsonl(second_path, [_json_line(changed_time)])
    import_ai_results(run_dir, second_path)
    after_time = p._load_state(run_dir)
    assert after_time["structured_ai_validation"]["valid_results"] == [prior_result]
    assert after_time["ai_task_attempts"] == attempts_before
    assert after_time["ai_technical_failure_log"] == before["ai_technical_failure_log"]
    assert after_time["ai_task_receipts"][task["task_id"]] == receipt_before

    renamed = {**changed_time, "reviewer_id": "换名复核人"}
    rename_path = tmp_path / "只改名.jsonl"
    _write_jsonl(rename_path, [_json_line(renamed)])
    import_ai_results(run_dir, rename_path)
    after_rename = p._load_state(run_dir)
    assert after_rename["structured_ai_validation"]["valid_results"] == [prior_result]
    assert task["task_id"] in after_rename["structured_ai_validation"].get("rejected_rename_ids", [])

    conflict = {**changed_time, "reason": "业务结论理由发生实质改变"}
    conflict_path = tmp_path / "真冲突.jsonl"
    _write_jsonl(conflict_path, [_json_line(conflict)])
    with pytest.raises(ValueError, match="冲突"):
        import_ai_results(run_dir, conflict_path)
    persisted = p._load_state(run_dir)
    assert persisted["structured_ai_validation"]["valid_results"] == [prior_result]


def test_无效重试三次终态后不再累加且未提交不计次(tmp_path: Path) -> None:
    run_dir, tasks = _start_classification_run(tmp_path, count=1)
    task_id = tasks[0]["task_id"]
    bad_path = tmp_path / "无效.jsonl"
    _write_jsonl(bad_path, [_json_line({"task_id": task_id})])
    for _ in range(4):
        import_ai_results(run_dir, bad_path)
    state = p._load_state(run_dir)
    assert state["ai_task_attempts"][task_id] == 3
    assert state["ai_terminal_failure_ids"] == [task_id]
    assert len(state["ai_technical_failure_log"]) == 3

    other = {"ai_task_attempts": {}, "ai_terminal_failure_ids": [], "ai_technical_failure_log": []}
    p._register_ai_technical_attempts(other, [{"task_id": "甲"}], [], [], ["乙"], allowed_ids={"甲", "乙"})
    assert other["ai_task_attempts"] == {}


def test_合并层忽略时间差异但拒绝业务冲突() -> None:
    from cashflow_direct.ai_review import structured_ai_result_from_mapping

    task = AITask(
        task_id="AI-T", component_id="C-1", context="测试上下文",
        original_item="原项目", system_item_id="CFO-01", rule_evidence="",
        candidate_item_ids=("CFO-01",),
    )
    source = {
        "candidate_item_id": "CFO-01", "candidate_item_ids": ["CFO-01"],
        "quality": "strong", "basis_text": "测试", "classification_facts": ["a"], "conflict": False,
    }
    item_dict = {
        "task_id": "AI-T", "component_id": "C-1",
        "summary": {**source, "classification_facts": ["a"]},
        "account_path": {**source, "classification_facts": ["b"]},
        "sources_independent": True, "business_conflict": False, "direction_status": "compatible",
        "reason": "理由", "alternative_item_ids": [], "note_ids": [], "review_round": "single",
        "reviewer_id": "甲", "model_id": "M", "reviewed_at": "2026-01-01T00:00:00+08:00",
        "prior_result_difference": "首轮",
    }
    first = structured_ai_result_from_mapping(item_dict)
    later_payload = {**item_dict, "reviewed_at": "2026-02-02T00:00:00+08:00"}
    merged = merge_structured_ai_results([task], [first], [later_payload], {"CFO-01"})
    assert merged.status == "AI 已完成"
    assert merged.valid_results == (first,)
    with pytest.raises(ValueError, match="冲突"):
        merge_structured_ai_results(
            [task], [first], [{**later_payload, "reason": "另一业务理由"}], {"CFO-01"}
        )


def test_CLI状态默认短摘要并保留兼容参数(capsys, tmp_path: Path) -> None:
    from cashflow_direct.cli import build_parser, main

    parsed = build_parser().parse_args(["import-ai", "--run-dir", "运行", "--result-path", "结果.jsonl"])
    assert parsed.command == "import-ai"
    trace = tmp_path / "计算留痕数据"
    trace.mkdir()
    state = {"run_id": "R-1", "stage": "waiting_ai", "decisions": [{"big": "x" * 500}], "ai_tasks": [{"id": 1}]}
    (trace / "运行状态.json").write_text(_json_line(state), encoding="utf-8-sig")

    assert main(["status", "--run-dir", str(tmp_path)]) == 0
    short = json.loads(capsys.readouterr().out)
    assert short["stage"] == "waiting_ai"
    assert "decisions" not in short
    assert main(["status", "--run-dir", str(tmp_path), "--full"]) == 0
    full = json.loads(capsys.readouterr().out)
    assert full["decisions"] == state["decisions"]


def test_已通过重交冲突与同批新正确记录按行隔离(tmp_path: Path) -> None:
    from tests.fixture_factory import write_ai_batch_case
    from tests.互盲合成辅助 import run_with_proof

    case_root = tmp_path / "两互盲业务"
    case_root.mkdir()
    source = write_ai_batch_case(case_root, 2)
    preflight = run_preflight([source], ("1000000", "50000", "10000"), case_root)
    confirm_cash_scope(preflight.run_dir, preflight.recommended_cash_decisions)
    mark_dictionary_complete(preflight.run_dir)
    run_classification(preflight.run_dir)
    run_dir = preflight.run_dir
    state0 = p._load_state(run_dir)
    active_ids = set(state0["ai_batch_manifest"]["task_ids"])
    tasks = [
        t for t in state0["ai_tasks"]
        if t["task_id"] in active_ids and "；独立复核A：" in t["context"]
    ]
    assert len(tasks) >= 2

    good_a = _ai_payload(tasks[0])
    first_path = tmp_path / "首次单条.jsonl"
    _write_jsonl(first_path, [_json_line(good_a)])
    first = run_with_proof(run_dir, first_path, [good_a], work_dir=tmp_path)
    assert first.valid_count == 1
    before = p._load_state(run_dir)
    prior_results = before["structured_ai_validation"]["valid_results"]
    assert [r["task_id"] for r in prior_results] == [tasks[0]["task_id"]]
    prior_first = prior_results[0]

    conflict_a = {**good_a, "reason": "重交结论与首次实质冲突"}
    good_b = _ai_payload(tasks[1])
    mixed_path = tmp_path / "混合重交.jsonl"
    _write_jsonl(mixed_path, [_json_line(conflict_a), _json_line(good_b)])
    mixed = run_with_proof(run_dir, mixed_path, [conflict_a, good_b], work_dir=tmp_path)
    assert mixed.valid_count == 2
    after = p._load_state(run_dir)
    stored = after["structured_ai_validation"]["valid_results"]
    by_task = {r["task_id"]: r for r in stored}
    assert tasks[1]["task_id"] in by_task
    assert by_task[tasks[0]["task_id"]] == prior_first
    assert tasks[0]["task_id"] not in after["structured_ai_validation"]["invalid_ids"]
    assert any(err.get("task_id") == tasks[0]["task_id"] and "冲突" in err["reason"] for err in mixed.errors)


def test_科目部分导入后重新classify保留已接受结果且只重发待办(tmp_path: Path) -> None:
    path = tmp_path / "虚构科目账.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "序时账"
    sheet.append(["日期", "凭证号", "摘要", "科目编码", "科目", "借方", "贷方", "现流项目"])
    sheet.append(["2026-01-01", "记-1", "支付设备款", "1002", "银行存款", None, 1000, "购建固定资产支付的现金"])
    sheet.append(["2026-01-01", "记-1", "支付设备款", "2202", "应付账款_全新明细段XYZ", 1000, None, "购建固定资产支付的现金"])
    sheet.append(["2026-01-02", "记-2", "支付服务费", "1002", "银行存款", None, 2000, "支付其他与经营活动有关的现金"])
    sheet.append(["2026-01-02", "记-2", "支付尾款", "2202", "应付账款_神秘尾款段QWERT", 2000, None, "支付其他与经营活动有关的现金"])
    balances = workbook.create_sheet("现金余额资料")
    balances.append(["项目", "金额"])
    balances.append(["期初现金及现金等价物余额", 0])
    balances.append(["期末现金及现金等价物余额", -3000])
    balances.append(["汇率变动对现金及现金等价物的影响", 0])
    workbook.save(path)
    workbook.close()

    preflight = run_preflight([path], ("1000000", "750000", "50000"), tmp_path)
    confirm_cash_scope(preflight.run_dir, dict(preflight.recommended_cash_decisions))
    scan_accounts(preflight.run_dir)
    run_dir = preflight.run_dir
    tasks = p._load_state(run_dir)["account_dictionary"]["tasks"]
    chosen = tasks[:2]
    first_path = tmp_path / "科目部分.jsonl"
    _write_jsonl(first_path, [
        _json_line({"task_id": chosen[1]["task_id"], "account": chosen[1]["account"], "node_concepts": [], "relations": []}),
    ])
    first = import_dictionary_results(run_dir, first_path)
    assert first["missing_ids"] == [chosen[0]["task_id"]]

    run_classification(run_dir)
    saved = p._load_state(run_dir)["account_dictionary"]
    assert chosen[1]["task_id"] not in saved["missing_ids"]
    assert chosen[0]["task_id"] in saved["missing_ids"]
    accepted_ids = [item["task_id"] for item in saved["valid_results"] if item.get("task_id")]
    assert accepted_ids == [chosen[1]["task_id"]]
    locations = saved.get("import_locations", {})
    assert locations.get(chosen[1]["task_id"], {}).get("file") == "科目部分.jsonl"
    for batch_file in (run_dir / "计算留痕数据").glob("科目语义待判断_第*.jsonl"):
        ids = [json.loads(line)["task_id"] for line in batch_file.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
        assert chosen[1]["task_id"] not in ids


def test_摘要部分导入后重新classify只列未完成待办(tmp_path: Path) -> None:
    path = tmp_path / "虚构摘要账.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "序时账"
    sheet.append(["日期", "凭证号", "摘要", "科目编码", "科目", "借方", "贷方", "现流项目"])
    pairs = (("代甲方向乙方转处理尾款", "其他应收款_甲"), ("支付鉴定试验费", "管理费用_鉴定费"))
    for index, (summary, counterpart) in enumerate(pairs, 1):
        sheet.append(["2026-01-01", f"记-{index}", summary, "1002", "银行存款", None, 1000, "收到其他与经营活动有关的现金"])
        sheet.append(["2026-01-01", f"记-{index}", summary, "2202", counterpart, 1000, None, "收到其他与经营活动有关的现金"])
    balances = workbook.create_sheet("现金余额资料")
    balances.append(["项目", "金额"])
    balances.append(["期初现金及现金等价物余额", 0])
    balances.append(["期末现金及现金等价物余额", -2000])
    balances.append(["汇率变动对现金及现金等价物的影响", 0])
    workbook.save(path)
    workbook.close()

    preflight = run_preflight([path], ("1000000", "750000", "50000"), tmp_path)
    confirm_cash_scope(preflight.run_dir, dict(preflight.recommended_cash_decisions))
    mark_dictionary_complete(preflight.run_dir)
    run_classification(preflight.run_dir)
    run_dir = preflight.run_dir
    pending_summary = p._load_state(run_dir).get("summary_semantics", {})
    tasks = pending_summary.get("tasks", [])
    if not tasks:
        pytest.skip("虚构摘要未触发摘要语义待办")
    chosen = tasks[0]
    chosen_summary = chosen["summary"]
    rest_tasks = [t for t in tasks if t["task_id"] != chosen["task_id"]]
    part_path = tmp_path / "摘要部分.jsonl"
    _write_jsonl(part_path, [
        _json_line({"task_id": chosen["task_id"], "summary": chosen_summary, "outcome": "source_insufficient", "spans": []}),
    ])
    imported = import_summary_results(run_dir, part_path)
    pending_after_import = sorted(t["task_id"] for t in rest_tasks)
    assert sorted(imported["missing_ids"]) == pending_after_import

    run_classification(run_dir)
    saved = p._load_state(run_dir)["summary_semantics"]
    assert sorted(saved["missing_ids"]) == pending_after_import
    assert saved.get("import_locations", {}).get(chosen["task_id"], {}).get("file") == "摘要部分.jsonl"
    stored_by_summary = {r["summary"]: r for r in saved["results"]}
    assert stored_by_summary[chosen_summary]["status"] == "agent_insufficient"
    if rest_tasks:
        for batch_file in (run_dir / "计算留痕数据").glob("摘要语义待判断_第*.jsonl"):
            ids = [json.loads(line)["task_id"] for line in batch_file.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
            assert chosen["task_id"] not in ids


def test_默认短状态列出仍待办编号且科目摘要结构补交过滤已完成(tmp_path: Path, capsys) -> None:
    from cashflow_direct.cli import main

    trace = tmp_path / "计算留痕数据"
    trace.mkdir()
    state = {
        "run_id": "R-P", "stage": "waiting_summary_semantics",
        "summary_semantics": {
            "tasks": [{"task_id": "S-1"}, {"task_id": "S-2"}],
            "missing_ids": ["S-2"],
        },
    }
    (trace / "运行状态.json").write_text(_json_line(state), encoding="utf-8-sig")
    assert main(["status", "--run-dir", str(tmp_path)]) == 0
    short = json.loads(capsys.readouterr().out)
    assert short.get("pending_task_ids") == ["S-2"]


def _write_semantic_case_workbook(path: Path) -> Path:
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "序时账"
    sheet.append(["日期", "凭证号", "摘要", "科目编码", "科目", "借方", "贷方", "现流项目"])
    sheet.append(["2026-01-01", "记-1", "支付设备款", "1002", "银行存款", None, 1000, "购建固定资产支付的现金"])
    sheet.append(["2026-01-01", "记-1", "支付设备款", "2202", "应付账款_全新明细段XYZ", 1000, None, "购建固定资产支付的现金"])
    sheet.append(["2026-01-02", "记-2", "支付服务费", "1002", "银行存款", None, 2000, "支付其他与经营活动有关的现金"])
    sheet.append(["2026-01-02", "记-2", "支付尾款", "2202", "应付账款_神秘尾款段QWERT", 2000, None, "支付其他与经营活动有关的现金"])
    balances = workbook.create_sheet("现金余额资料")
    balances.append(["项目", "金额"])
    balances.append(["期初现金及现金等价物余额", 0])
    balances.append(["期末现金及现金等价物余额", -3000])
    balances.append(["汇率变动对现金及现金等价物的影响", 0])
    workbook.save(path)
    workbook.close()
    return path


def test_128K科目语义导入需真实调度原包与读写证明且混入按行隔离(tmp_path: Path) -> None:
    from unittest import mock

    from cashflow_direct.cli import main as cli_main
    from scripts.串行上下文调度 import initialize, recover_dispatch, start_dispatch
    from tests.互盲合成辅助 import append_session_steps

    source = _write_semantic_case_workbook(tmp_path / "科目.xlsx")
    pre = run_preflight([source], ("1000000", "750000", "50000"), tmp_path / "out", context_mode="128K")
    confirm_cash_scope(pre.run_dir, pre.recommended_cash_decisions)
    scan_accounts(pre.run_dir)
    run_dir = pre.run_dir
    state = p._load_state(run_dir)
    run_id = str(state["run_id"])
    tasks = state["account_dictionary"]["tasks"]
    t0, t1 = tasks[0], tasks[1]
    trace = run_dir / "计算留痕数据"
    packet = trace / "科目语义待判断_第01批.jsonl"
    row0 = {"task_id": t0["task_id"], "account": t0["account"], "node_concepts": [], "relations": []}
    res_path = tmp_path / "科目结果.jsonl"
    _write_jsonl(res_path, [_json_line(row0)])

    with pytest.raises(RuntimeError, match="调度|初始化"):
        import_dictionary_results(run_dir, res_path)

    backup = tmp_path / "b-dict"
    initialize(run_dir, "128K", "m", backup, run_id=run_id)
    with pytest.raises(RuntimeError, match="活动调度|开始"):
        import_dictionary_results(run_dir, res_path)

    outside = tmp_path / "科目语义待判断_第01批.jsonl"
    outside.write_bytes(packet.read_bytes())
    try:
        start_dispatch(run_dir, t0["task_id"], outside, "W-out", backup)
    except RuntimeError:
        pass
    else:
        with pytest.raises(RuntimeError, match="任务包|原件|路径"):
            import_dictionary_results(run_dir, res_path, session_id="S-OUT")
        recover_dispatch(run_dir, t0["task_id"], "恢复异目录包", backup)

    start_dispatch(run_dir, t0["task_id"], packet, "W-real", backup)
    host_root = tmp_path / "host_dict"
    with mock.patch("cashflow_direct.互盲执行证明.default_host_log_root", return_value=host_root):
        no_proof = import_dictionary_results(run_dir, res_path)
        assert no_proof["status"] == "AI 未完成"
        assert t0["task_id"] in no_proof["missing_ids"]
        assert no_proof["errors"]

        fake_log_import = import_dictionary_results(run_dir, res_path, session_id="S-DICT-EMPTY")
        assert fake_log_import["status"] == "AI 未完成"
        assert t0["task_id"] in fake_log_import["missing_ids"]

        res_mix = tmp_path / "科目混合.jsonl"
        row1 = {"task_id": t1["task_id"], "account": t1["account"], "node_concepts": [], "relations": []}
        _write_jsonl(res_mix, [_json_line(row0), _json_line(row1), _json_line({"task_id": "OUTSIDE-X", "account": "无"})])
        append_session_steps(host_root, "S-DICT-OK", [
            ("Read", {"file_path": str(packet)}),
            ("Write", {"file_path": str(res_mix), "content": res_mix.read_text(encoding="utf-8-sig")}),
        ])
        mix_out = import_dictionary_results(run_dir, res_mix, session_id="S-DICT-OK")
        assert t0["task_id"] not in mix_out["missing_ids"]
        assert t1["task_id"] not in mix_out["missing_ids"]
        assert mix_out["status"] == "科目语义已导入"
        assert any(e.get("task_id") == "OUTSIDE-X" for e in mix_out["errors"])

    # 已完成后的重复导入不要求重新建立活动调度，也不破坏已接受结果
    done = import_dictionary_results(run_dir, res_path)
    assert done["status"] == "科目语义已导入"
    assert cli_main(["status", "--run-dir", str(run_dir)]) == 0


def test_128K摘要导入单会话多条不误判且全填不足有提醒不改结果(tmp_path: Path, capsys) -> None:
    from unittest import mock

    from openpyxl import Workbook
    from scripts.串行上下文调度 import initialize, start_dispatch
    from tests.互盲合成辅助 import append_session_steps

    source = tmp_path / "摘要.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["日期", "凭证号", "摘要", "科目编码", "科目", "借方", "贷方", "现流项目"])
    pairs = [
        ("代甲方向乙方转处理尾款", "其他应收款_甲"),
        ("支付鉴定试验费", "管理费用_鉴定费"),
        ("收一笔说不清的往来款", "其他应收款_神秘"),
        ("付一笔性质待定的杂项", "其他应付款_待定"),
        ("某笔暂收待查款项", "其他应付款_待查"),
        ("某笔代垫不明费用", "其他应收款_待核"),
    ]
    for index, (summary, counterpart) in enumerate(pairs, 1):
        ws.append(["2026-01-01", f"记-{index}", summary, "1002", "银行存款", None, 1000, "收到其他与经营活动有关的现金"])
        ws.append(["2026-01-01", f"记-{index}", summary, "2202", counterpart, 1000, None, "收到其他与经营活动有关的现金"])
    balances = wb.create_sheet("现金余额资料")
    balances.append(["项目", "金额"])
    balances.append(["期初现金及现金等价物余额", 0])
    balances.append(["期末现金及现金等价物余额", -2000])
    balances.append(["汇率变动对现金及现金等价物的影响", 0])
    wb.save(source)
    wb.close()

    pre = run_preflight([source], ("1000000", "750000", "50000"), tmp_path / "out_s", context_mode="128K")
    confirm_cash_scope(pre.run_dir, pre.recommended_cash_decisions)
    mark_dictionary_complete(pre.run_dir)
    run_classification(pre.run_dir)
    run_dir = pre.run_dir
    state = p._load_state(run_dir)
    run_id = str(state["run_id"])
    tasks = state["summary_semantics"]["tasks"]
    assert len(tasks) >= 3
    trace = run_dir / "计算留痕数据"
    packet = trace / "摘要语义待判断_第01批.jsonl"
    backup = tmp_path / "b-sum"
    initialize(run_dir, "128K", "m", backup, run_id=run_id)

    with pytest.raises(RuntimeError, match="活动调度|开始"):
        import_summary_results(run_dir, tmp_path / "不存在结果.jsonl")

    start_dispatch(run_dir, tasks[0]["task_id"], packet, "W-s", backup)
    two_rows = [
        {"task_id": t["task_id"], "summary": t["summary"], "outcome": "source_insufficient", "spans": []}
        for t in tasks[:2]
    ]
    two_path = tmp_path / "摘要两条不足.jsonl"
    _write_jsonl(two_path, [_json_line(r) for r in two_rows])
    host_root = tmp_path / "host_sum"
    append_session_steps(host_root, "S-SUM-ONE", [
        ("Read", {"file_path": str(packet)}),
        ("Write", {"file_path": str(two_path), "content": two_path.read_text(encoding="utf-8-sig")}),
    ])
    with mock.patch("cashflow_direct.互盲执行证明.default_host_log_root", return_value=host_root):
        imported_two = import_summary_results(run_dir, two_path, session_id="S-SUM-ONE")
    assert imported_two["status"] == "AI 未完成", imported_two
    assert imported_two["missing_ids"] == [tasks[2]["task_id"]]

    # 同包部分导入后继续交剩余项不被整包编号误拒，且 --execution-windows 路径可用
    from cashflow_direct.cli import build_parser

    parsed_win = build_parser().parse_args([
        "import-summary", "--run-dir", str(run_dir), "--result-path", str(tmp_path / "x.jsonl"),
        "--execution-windows", json.dumps([{"window_id": "W-EW", "session_id": "S-SUM-EW", "task_ids": [tasks[2]["task_id"]]}]),
    ])
    assert parsed_win.execution_windows and parsed_win.session_id is None

    third_row = {"task_id": tasks[2]["task_id"], "summary": tasks[2]["summary"], "outcome": "source_insufficient", "spans": []}
    third_path = tmp_path / "摘要第三条.jsonl"
    _write_jsonl(third_path, [_json_line(third_row)])
    append_session_steps(host_root, "S-SUM-EW", [
        ("Read", {"file_path": str(packet)}),
        ("Write", {"file_path": str(third_path), "content": third_path.read_text(encoding="utf-8-sig")}),
    ])
    ew_windows = [{"window_id": "W-EW", "session_id": "S-SUM-EW", "project_name": "合成互盲项目", "task_ids": [tasks[2]["task_id"]]}]
    with mock.patch("cashflow_direct.互盲执行证明.default_host_log_root", return_value=host_root):
        imported_third = import_summary_results(run_dir, third_path, execution_windows=ew_windows)
    assert imported_third["status"] == "摘要语义已导入", imported_third
    assert imported_third["missing_ids"] == []

    pre2 = run_preflight([source], ("1000000", "750000", "50000"), tmp_path / "out_s2", context_mode="128K")
    confirm_cash_scope(pre2.run_dir, pre2.recommended_cash_decisions)
    mark_dictionary_complete(pre2.run_dir)
    run_classification(pre2.run_dir)
    run2 = pre2.run_dir
    st2 = p._load_state(run2)
    run_id2 = str(st2["run_id"])
    tasks2 = st2["summary_semantics"]["tasks"]
    packet2 = run2 / "计算留痕数据" / "摘要语义待判断_第01批.jsonl"
    backup2 = tmp_path / "b-sum2"
    initialize(run2, "128K", "m", backup2, run_id=run_id2)
    start_dispatch(run2, tasks2[0]["task_id"], packet2, "W-s2", backup2)
    all_ins = [
        {"task_id": t["task_id"], "summary": t["summary"], "outcome": "source_insufficient", "spans": []}
        for t in tasks2
    ]
    all_path = tmp_path / "摘要全部不足.jsonl"
    _write_jsonl(all_path, [_json_line(r) for r in all_ins])
    append_session_steps(host_root, "S-SUM-ALL", [
        ("Read", {"file_path": str(packet2)}),
        ("Write", {"file_path": str(all_path), "content": all_path.read_text(encoding="utf-8-sig")}),
    ])
    from cashflow_direct.cli import main as cli_main

    with mock.patch("cashflow_direct.互盲执行证明.default_host_log_root", return_value=host_root):
        exit_code = cli_main([
            "import-summary", "--run-dir", str(run2), "--result-path", str(all_path), "--session-id", "S-SUM-ALL",
        ])
    assert exit_code == 0
    imported_all = json.loads(capsys.readouterr().out)
    assert imported_all["status"] == "摘要语义已导入"
    assert imported_all["missing_ids"] == []
    assert imported_all.get("reminders") and "不足" in imported_all["reminders"][0]
    stored_statuses = {
        r["status"] for r in p._load_state(run2)["summary_semantics"]["results"]
        if r["summary"] in {t["summary"] for t in tasks2}
    }
    assert stored_statuses == {"agent_insufficient"}


def test_语义批量敷衍提醒不改动正常结果且识别模板同答() -> None:
    reminders_tpl = p._semantic_batch_reminders([
        {"summary": f"摘要{i}", "outcome": "resolved", "slot_key": (("direction", "other"),)}
        for i in range(3)
    ])
    assert reminders_tpl and any("模板" in r or "相同" in r for r in reminders_tpl)

    reminders_ok = p._semantic_batch_reminders([
        {"summary": f"摘要{i}", "outcome": "resolved", "slot_key": ((f"slot{i}", f"val{i}"),)}
        for i in range(3)
    ])
    assert reminders_ok == []


def test_128K语义批次指纹拦截错文件名与改动原文且兼容多包(monkeypatch, tmp_path: Path) -> None:
    import hashlib

    run_dir = tmp_path / "run"
    trace = run_dir / "计算留痕数据"
    trace.mkdir(parents=True)
    tasks = [{"task_id": f"T-{i:02d}", "摘要": f"原文{i}"} for i in range(30)]
    digests = p._write_summary_batches(run_dir, tasks)
    assert len(digests) == 2
    trace_p = trace / "摘要语义待判断_第01批.jsonl"
    packet2 = trace / "摘要语义待判断_第02批.jsonl"
    all_ids = {t["task_id"] for t in tasks}
    active: dict = {}

    def _fake_sched(_rd, _st):
        return {"active_dispatch": dict(active)}

    monkeypatch.setattr(p, "_load_128k_business_scheduler", _fake_sched)
    state = {"summary_semantics": {"batch_sha256": digests}}

    def _check(packet: Path):
        active.clear()
        active.update({
            "packet_path": str(packet),
            "packet_sha256": hashlib.sha256(packet.read_bytes()).hexdigest(),
            "task_id": "",
        })
        return p._load_128k_semantic_packet(
            run_dir, state, packet_prefix="摘要语义待判断_",
            expected_ids=all_ids, unfinished_ids=all_ids,
            expected_batch_sha256=state["summary_semantics"].get("batch_sha256"),
        )

    _, ids1 = _check(trace_p)
    assert len(ids1) == 25

    # 伪造第99批：编号属于原始任务，且调度记录哈希同步造假，仍须被原派发指纹拦截
    fake99 = trace / "摘要语义待判断_第99批.jsonl"
    fake99.write_bytes(trace_p.read_bytes())
    with pytest.raises(RuntimeError, match="批次|指纹|派发"):
        _check(fake99)

    # 原文件名但内容删改（删一行后调度哈希也同步更新），仍须被原内容哈希拦截
    orig2 = packet2.read_bytes()
    lines2 = orig2.decode("utf-8-sig").splitlines()
    packet2.write_text("\n".join(lines2[:-1]) + "\n", encoding="utf-8-sig")
    with pytest.raises(RuntimeError, match="批次|指纹|原|改动"):
        _check(packet2)
    packet2.write_bytes(orig2)

    # 第二包正常调度原件仍可核验，且不重新按剩余项分包
    _, ids2 = _check(packet2)
    assert ids2 == {t["task_id"] for t in tasks[25:]}

    # 老运行无指纹时保持原行为（只核对调度时哈希与编号子集）
    state["summary_semantics"].pop("batch_sha256")
    _, legacy_ids = _check(fake99)
    assert legacy_ids == ids1


def test_结构待办无原始留痕不丢弃且原始关键字段防调换(tmp_path: Path) -> None:
    req = {
        "voucher_key": "V-1",
        "materiality_level": "M1",
        "candidate_entry_id_combinations": [["E-1", "E-2"]],
        "source_entries": [{"entry_id": "E-1"}, {"entry_id": "E-2"}],
    }
    state = {"component_structure_requests": [dict(req)]}
    audit = p._structure_request_audit(tmp_path, state)
    assert not audit["tampered"], audit
    reconciled = p._reconcile_structure_requests(tmp_path, state)
    assert [r["voucher_key"] for r in reconciled] == ["V-1"]

    trace = tmp_path / "计算留痕数据"
    trace.mkdir()
    (trace / "业务组成Agent分析请求.jsonl").write_text(
        json.dumps(req, ensure_ascii=False) + "\n", encoding="utf-8-sig"
    )
    # 伪造空映射清空待办仍判异常，不能算已确认
    cleared = p._structure_request_audit(tmp_path, {"component_structure_requests": []})
    assert cleared["tampered"] and cleared["missing"] == ["V-1"]
    # 非空但调换 source_entries / materiality_level 也判异常
    swapped = {**req, "source_entries": [{"entry_id": "E-9"}], "materiality_level": "M3"}
    sw_audit = p._structure_request_audit(tmp_path, {"component_structure_requests": [swapped]})
    assert sw_audit["tampered"] and sw_audit["incomplete"] == ["V-1"]
    # 空确认、空白确认或缺少业务组的伪造Agent确认都不能放行结构待办
    for fake in ({}, [], "   ", {"noncash_groups": []}, {"business_groups": []}):
        s0 = {
            "component_structure_plans": [{"voucher_key": "test", "unresolved_entry_ids": ["E1"]}],
            "component_structure_requests": [],
            "component_structure_agent_plans": {"test": fake},
        }
        with pytest.raises(RuntimeError):
            p._assert_agent_gates_closed(s0)
    # 正常方案与真实Agent业务组确认仍视为已确认
    ok = p._confirmed_structure_vouchers({
        "component_structure_plan_selections": {"V1": "P1"},
        "component_structure_selections": {"V2": ["E1", "E2"]},
        "component_structure_agent_plans": {"V3": {"business_groups": [{"main_entry_ids": ["E3"]}], "noncash_groups": []}},
    })
    assert ok == {"V1", "V2", "V3"}
