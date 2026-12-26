from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook
from openpyxl import load_workbook

from cashflow_direct.cli import build_parser

import cashflow_direct.pipeline as pipeline_module
from cashflow_direct.pipeline import (
    confirm_company_notes,
    confirm_mapping,
    confirm_cash_scope,
    finalize_run,
    import_ai_results,
    import_dictionary_results,
    import_summary_results,
    run_classification,
    run_preflight,
    scan_accounts,
    supplement_cash_balances,
)
from tests.fixture_factory import (
    mark_dictionary_complete,
    write_ai_batch_case,
    write_ai_end_to_end_case,
    write_ambiguous_money_fixture,
    write_detail_plus_statement_fixture,
    write_end_to_end_case,
    write_existing_statement_fixture,
)
from cashflow_direct.models import CashflowComponent, ClassificationDecision
from cashflow_direct.summary_semantics import (
    analyze_summary,
    build_summary_agent_task,
    load_summary_rules,
)
from tests.互盲合成辅助 import run_with_proof


ROOT = Path(__file__).resolve().parents[1]


def test_preflight_persists_customer_automatic_change_threshold() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        preflight = run_preflight(
            write_end_to_end_case(root),
            ("1000000", "750000", "50000"),
            output_parent=root,
            automatic_change_threshold=55,
        )
        state = json.loads(
            (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(
                encoding="utf-8-sig"
            )
        )

    assert state["automatic_change_threshold"] == 55


def test_preflight_cli_exposes_five_customer_threshold_choices() -> None:
    arguments = build_parser().parse_args(
        [
            "preflight",
            "--overall", "1000000",
            "--performance", "750000",
            "--trivial", "50000",
            "--automatic-change-threshold", "45",
            "--paths", "示例.xlsx",
        ]
    )

    assert arguments.automatic_change_threshold == 45


class SummarySemanticsPipelineTests(unittest.TestCase):
    def test_summary_import_rejects_agent_accounting_decision_fields(self) -> None:
        unresolved = analyze_summary(
            "代甲方向乙方转处理尾款",
            load_summary_rules(ROOT),
        )
        task = build_summary_agent_task(unresolved)
        self.assertIsNotNone(task)
        state = {
            "summary_semantics": {
                "tasks": [task],
                "results": [pipeline_module._summary_result_to_dict(unresolved)],
                "missing_ids": [task["task_id"]],
            },
            "summary_semantics_completed": False,
        }

        with tempfile.TemporaryDirectory() as tmp:
            result_path = Path(tmp) / "摘要补槽位.jsonl"
            result_path.write_text(
                json.dumps(
                    {
                        "task_id": task["task_id"],
                        "summary": unresolved.summary,
                        "item_id": "CFO-07",
                        "spans": [],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8-sig",
            )
            with (
                patch.object(pipeline_module, "_load_state", return_value=state),
                patch.object(pipeline_module, "_assert_inputs_unchanged"),
                patch.object(pipeline_module, "_save_state"),
            ):
                with self.assertRaisesRegex(ValueError, "不得返回"):
                    import_summary_results(Path(tmp), result_path)

    def test_summary_import_accepts_an_explicit_source_insufficient_result(self) -> None:
        unresolved = analyze_summary(
            "支付鉴定试验费",
            load_summary_rules(ROOT),
        )
        task = build_summary_agent_task(unresolved)
        self.assertIsNotNone(task)
        state = {
            "summary_semantics": {
                "tasks": [task],
                "results": [pipeline_module._summary_result_to_dict(unresolved)],
                "missing_ids": [task["task_id"]],
            },
            "summary_semantics_completed": False,
        }

        with tempfile.TemporaryDirectory() as tmp:
            result_path = Path(tmp) / "摘要原文不足.jsonl"
            result_path.write_text(
                json.dumps(
                    {
                        "task_id": task["task_id"],
                        "summary": unresolved.summary,
                        "outcome": "source_insufficient",
                        "spans": [],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8-sig",
            )
            with (
                patch.object(pipeline_module, "_load_state", return_value=state),
                patch.object(pipeline_module, "_assert_inputs_unchanged"),
                patch.object(pipeline_module, "_save_state"),
            ):
                imported = import_summary_results(Path(tmp), result_path)

        self.assertEqual("摘要语义已导入", imported["status"])
        self.assertTrue(state["summary_semantics_completed"])
        self.assertEqual([], state["summary_semantics"]["missing_ids"])
        self.assertEqual(
            "agent_insufficient",
            state["summary_semantics"]["results"][0]["status"],
        )


def test_dictionary_display_uses_the_confirmed_full_path_result() -> None:
    confirmed = {
        "应付账款_应付设备款": {
            "semantic": "设备购建形成的应付款",
            "item_id": "CFI-06",
        }
    }

    result = pipeline_module._dictionary_display_result(
        confirmed,
        "应付账款_应付设备款",
        "客户应付账款_应付设备款",
    )

    assert result["semantic"] == "设备购建形成的应付款"
    assert result["item_id"] == "CFI-06"


def test_pipeline_builds_two_blind_followups_when_first_ai_cannot_confirm_change() -> None:
    component = CashflowComponent(
        component_id="CMP-FOLLOWUP",
        voucher_key="V-1",
        summary="支付设备尾款",
        cash_delta_cent=-100_000,
        counterpart_accounts=("应付账款_应付设备款",),
    )
    decision = ClassificationDecision(
        component_id=component.component_id,
        system_item_id="CFI-06",
        system_item_name="购建固定资产、无形资产和其他长期资产支付的现金",
        normal_direction="outflow",
        matched_rule_id="TEST",
        reason="首轮未确认保留原项目",
        evidence_level="medium",
        candidate_item_ids=("CFI-06", "CFO-04"),
        decision_action="ai_double_followup_review",
        ai_review_policy="valid_original_retention",
        resolved=False,
    )

    tasks = pipeline_module._build_pending_ai_followups(
        (decision,), (component,), (), ()
    )

    assert len(tasks) == 2
    assert "独立复核A" in tasks[0].context
    assert "独立复核B" in tasks[1].context


def test_pipeline_builds_only_round_c_after_two_blind_reviews_disagree() -> None:
    component = CashflowComponent(
        component_id="CMP-THIRD",
        voucher_key="V-2",
        summary="收到往来款",
        cash_delta_cent=100_000,
        counterpart_accounts=("其他应付款_往来款",),
    )
    decision = ClassificationDecision(
        component_id=component.component_id,
        system_item_id="CFO-03",
        system_item_name="收到其他与经营活动有关的现金",
        normal_direction="inflow",
        matched_rule_id="TEST",
        reason="前两份互盲结果不一致",
        evidence_level="weak",
        candidate_item_ids=("CFO-01", "CFO-03"),
        decision_action="ai_third_review",
        ai_review_policy="blank_low_majority",
        resolved=False,
    )

    tasks = pipeline_module._build_pending_ai_followups(
        (decision,), (component,), (), ()
    )

    assert len(tasks) == 1
    assert "独立复核C" in tasks[0].context
    assert "不得查看独立复核A、B结果" in tasks[0].context


def test_round_c_keeps_the_original_allowed_candidates_after_a_b_disagree() -> None:
    component = CashflowComponent(
        component_id="CMP-THIRD-ORIGINAL-CANDIDATES",
        voucher_key="V-3",
        summary="收到往来款",
        cash_delta_cent=100_000,
        counterpart_accounts=("其他应付款_往来款",),
    )
    original = ClassificationDecision(
        component_id=component.component_id,
        system_item_id="CFO-03",
        system_item_name="收到其他与经营活动有关的现金",
        normal_direction="inflow",
        matched_rule_id="TEST",
        reason="A、B生成前的原始候选",
        evidence_level="weak",
        candidate_item_ids=("CFO-01", "CFO-03"),
        summary_candidate_item_ids=("CFO-01", "CFO-03"),
        account_path_candidate_item_ids=("CFO-03",),
    )
    blind_a_b = pipeline_module.build_blind_ai_tasks(
        component,
        original,
        ("A", "B"),
    )
    waiting_third = ClassificationDecision(
        component_id=component.component_id,
        system_item_id="",
        system_item_name="",
        normal_direction="net",
        matched_rule_id="NO-BUSINESS-CANDIDATE",
        reason="A、B不一致后等待第三份互盲判断",
        evidence_level="invalid",
        candidate_item_ids=(),
        summary_candidate_item_ids=(),
        account_path_candidate_item_ids=(),
        decision_action="ai_third_review",
        ai_review_policy="blank_low_majority",
        resolved=False,
    )

    tasks = pipeline_module._build_pending_ai_followups(
        (waiting_third,),
        (component,),
        blind_a_b,
        (),
    )

    assert len(tasks) == 1
    assert tasks[0].candidate_item_ids == ("CFO-01", "CFO-03")
    assert tasks[0].summary_candidate_item_ids == ("CFO-01", "CFO-03")
    assert tasks[0].account_path_candidate_item_ids == ("CFO-03",)


def test_overall_materiality_blank_score_90_ai_fill_is_not_forced_back_to_human() -> None:
    decision = ClassificationDecision(
        component_id="CMP-M3-90",
        system_item_id="CFO-01",
        system_item_name="销售商品、提供劳务收到的现金",
        normal_direction="inflow",
        matched_rule_id="TEST",
        reason="90分且AI确认",
        evidence_level="strong",
        evidence_score=90,
        original_item_state="blank",
        decision_action="automatic_fill",
        decision_source="ai_reviewed_system_decision",
        resolved=True,
    )

    assert pipeline_module._requires_overall_manual_override(decision) is False


def test_overall_materiality_blank_score_90_ai_fill_is_not_listed_for_manual_review() -> None:
    decision = ClassificationDecision(
        component_id="CMP-M3-BLANK-90",
        system_item_id="CFO-01",
        system_item_name="销售商品、提供劳务收到的现金",
        normal_direction="inflow",
        matched_rule_id="AI",
        reason="两个独立强来源经AI确认",
        evidence_level="strong",
        decision_source="ai_reviewed_system_decision",
        resolved=True,
        evidence_score=90,
        original_item_state="blank",
        decision_action="automatic_fill",
    )

    assert pipeline_module._needs_overall_manual_listing(
        decision, 2_200_000_00, 2_200_000_00
    ) is False


def test_overall_materiality_other_nonmanual_decisions_still_require_human() -> None:
    decision = ClassificationDecision(
        component_id="CMP-M3-OTHER",
        system_item_id="CFO-01",
        system_item_name="销售商品、提供劳务收到的现金",
        normal_direction="inflow",
        matched_rule_id="TEST",
        reason="不属于90分空白项目例外",
        evidence_level="strong",
        evidence_score=70,
        original_item_state="blank",
        decision_action="automatic_fill",
        decision_source="ai_reviewed_system_decision",
        resolved=True,
    )

    assert pipeline_module._requires_overall_manual_override(decision) is True


def _structured_ai_payload(
    task: dict[str, object],
    *,
    summary_quality: str = "strong",
    account_quality: str = "strong",
    candidate_item_id: str | None = None,
) -> dict[str, object]:
    context = str(task["context"])
    summary = context.split("摘要原文：", 1)[1].split("；", 1)[0]
    account_path = context.split("完整对方科目路径：", 1)[1].split("；", 1)[0]
    candidate = candidate_item_id or str(task["candidate_item_ids"][0])
    summary_candidates = task.get("summary_candidate_item_ids")
    account_candidates = task.get("account_path_candidate_item_ids")
    summary_supported = candidate_item_id is not None or candidate in (
        task["candidate_item_ids"] if summary_candidates is None else summary_candidates)
    account_supported = candidate_item_id is not None or candidate in (
        task["candidate_item_ids"] if account_candidates is None else account_candidates)

    def source_payload(supported: bool, basis: str, fact: str, quality: str) -> dict[str, object]:
        return {
            "candidate_item_id": candidate if supported else "",
            "quality": quality if supported else "invalid",
            "basis_text": basis if supported else "",
            "classification_facts": [fact] if supported else [],
            "conflict": False,
        }
    review_round = (
        "A"
        if "；独立复核A：" in context
        else "B"
        if "；独立复核B：" in context
        else "C"
        if "；独立复核C：" in context
        else "single"
    )
    return {
        "task_id": task["task_id"],
        "component_id": task["component_id"],
        "summary": source_payload(summary_supported, summary, f"summary:{summary}", summary_quality),
        "account_path": source_payload(account_supported, account_path, f"account:{account_path}", account_quality),
        "sources_independent": summary_supported and account_supported,
        "business_conflict": False,
        "direction_status": "compatible",
        "reason": "只重新解释本行摘要和完整对方科目路径",
        "alternative_item_ids": [],
        "note_ids": [],
        "review_round": review_round,
        "reviewer_id": f"test-reviewer-{review_round}-{task['task_id']}",
        "model_id": "test-model",
        "reviewed_at": "2026-08-21T00:00:00+08:00",
        "prior_result_difference": (
            "互盲复核，未查看另一结果"
            if review_round in {"A", "B", "C"}
            else "第二轮重新核对原文结构与第一次解释的差异"
            if review_round == "second"
            else "首轮复核，无前序结果"
        ),
    }


def _complete_all_pending_ai(run_dir: Path, root: Path) -> None:
    state_path = run_dir / "计算留痕数据" / "运行状态.json"
    for round_no in range(1, 17):
        state = json.loads(state_path.read_text(encoding="utf-8-sig"))
        if state.get("stage") == "waiting_human":
            return
        summary_tasks = state.get("summary_semantics", {}).get("tasks", ())
        summary_results = {
            item["summary"]: item["status"]
            for item in state.get("summary_semantics", {}).get("results", ())
        }
        pending_summary = [
            task
            for task in summary_tasks
            if summary_results.get(task["summary"])
            not in {"agent_complete", "agent_insufficient"}
        ]
        if pending_summary:
            result_path = root / f"自动完成摘要语义_{round_no}.jsonl"
            result_path.write_text(
                "".join(
                    json.dumps(
                        {
                            "task_id": task["task_id"],
                            "summary": task["summary"],
                            "outcome": "source_insufficient",
                            "spans": [],
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                    for task in pending_summary
                ),
                encoding="utf-8-sig",
            )
            import_summary_results(run_dir, result_path)
            run_classification(run_dir)
            continue
        completed_ids = {
            item["task_id"]
            for item in state.get("structured_ai_validation", {}).get(
                "valid_results", ()
            )
        }
        closed_ids = completed_ids | {
            str(v) for v in state.get("ai_terminal_failure_ids", ())
        } | {
            str(v) for v in state.get("ai_unverified_task_ids", ())
        }
        manifest = state.get("ai_batch_manifest") or {}
        active_ids = {str(v) for v in manifest.get("task_ids", ())}
        pending = [
            task for task in state.get("ai_tasks", ())
            if task["task_id"] in active_ids and task["task_id"] not in closed_ids
        ]
        if not pending:
            return
        payloads = [_structured_ai_payload(task) for task in pending]
        result_path = root / f"自动完成AI复核_{round_no}.jsonl"
        result_path.write_text(
            "".join(
                json.dumps(payload, ensure_ascii=False) + "\n"
                for payload in payloads
            ),
            encoding="utf-8-sig",
        )
        run_with_proof(run_dir, result_path, payloads, work_dir=root)
    raise AssertionError("测试用摘要和分类AI在十六轮内仍未完成")


class PipelineTests(unittest.TestCase):
    def test_flow_detail_without_confirmed_cash_leg_requests_row_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "现流明细加排除账户完整分录.xlsx"
            workbook = Workbook()
            journal = workbook.active
            journal.title = "现流明细"
            journal.append(
                [
                    "日期", "凭证字", "凭证号", "摘要", "科目编码", "科目",
                    "借方", "贷方", "流量金额", "现流项目",
                ]
            )
            journal.append(
                [
                    "2026/1/1", "记", "1", "支付货款", "2202.01", "应付账款_货款",
                    1000, None, 1000, "购买商品、接受劳务支付的现金",
                ]
            )
            journal.append(
                [
                    "2026/1/2", "记", "2", "转入理财户", "1101.02", "交易性金融资产_一般户",
                    500, None, 500, "收到其他与投资活动有关的现金",
                ]
            )
            journal.append(
                [
                    "2026/1/3", "记", "3", "保证金账户收款", "1012.01", "其他货币资金_保证金",
                    300, None, 300, "收到其他与经营活动有关的现金",
                ]
            )
            balances = workbook.create_sheet("现金余额资料")
            balances.append(["项目", "金额"])
            balances.append(["期初现金及现金等价物余额", 1000])
            balances.append(["汇率变动对现金及现金等价物的影响", 0])
            balances.append(["期末现金及现金等价物余额", 0])
            workbook.save(source)
            workbook.close()

            preflight = run_preflight([source], ("100000", "50000", "5000"), root)
            preflight_state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(
                    encoding="utf-8-sig"
                )
            )
            confirm_cash_scope(
                preflight.run_dir,
                {
                    item["account_key"]: "exclude"
                    for item in preflight_state["cash_scope_proposal"]["candidates"]
                },
            )
            mark_dictionary_complete(preflight.run_dir)

            result = run_classification(preflight.run_dir)
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(
                    encoding="utf-8-sig"
                )
            )

            self.assertEqual("待用户清洗现金分录", result.status)
            self.assertEqual(0, result.component_count)
            self.assertEqual("waiting_cash_row_cleanup", state["stage"])
            self.assertTrue(state["cash_row_cleanup_requests"])
            self.assertTrue((preflight.run_dir / "现金分录清洗请求.md").is_file())

    def test_standard_original_flow_item_cannot_bypass_cash_row_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "现金分录不明确.xlsx"
            workbook = Workbook()
            journal = workbook.active
            journal.title = "现流明细"
            journal.append(
                [
                    "日期",
                    "凭证字",
                    "凭证号",
                    "摘要",
                    "科目编码",
                    "科目",
                    "借方",
                    "贷方",
                    "流量金额",
                    "现流项目",
                ]
            )
            journal.append(
                [
                    "2026/1/1",
                    "记",
                    "1",
                    "票据背书",
                    "1121",
                    "应收票据",
                    None,
                    1000,
                    1000,
                    "销售商品、提供劳务收到的现金",
                ]
            )
            balances = workbook.create_sheet("现金余额资料")
            balances.append(["项目", "金额"])
            balances.append(["期初现金及现金等价物余额", 0])
            balances.append(["汇率变动对现金及现金等价物的影响", 0])
            balances.append(["期末现金及现金等价物余额", 0])
            workbook.save(source)
            workbook.close()

            preflight = run_preflight([source], ("100000", "50000", "5000"), root)
            confirm_cash_scope(
                preflight.run_dir, preflight.recommended_cash_decisions
            )

            result = run_classification(preflight.run_dir)

            self.assertEqual("待用户清洗现金分录", result.status)
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(
                    encoding="utf-8-sig"
                )
            )
            self.assertEqual("waiting_cash_row_cleanup", state["stage"])
            self.assertTrue(state["cash_row_cleanup_requests"])
            self.assertTrue((preflight.run_dir / "现金分录清洗请求.md").is_file())

    def test_cash_scope_sheet_lists_confirmed_included_and_excluded_accounts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "两个现金账户.xlsx"
            source_workbook = Workbook()
            journal = source_workbook.active
            journal.title = "序时账"
            journal.append(
                [
                    "日期",
                    "凭证字",
                    "凭证号",
                    "摘要",
                    "科目编码",
                    "科目",
                    "借方",
                    "贷方",
                    "流量金额",
                    "现流项目",
                ]
            )
            journal.append(
                [
                    "2026/1/1",
                    "记",
                    "1",
                    "支付材料采购款",
                    "1002.01",
                    "银行存款_一般户",
                    None,
                    1000,
                    1000,
                    "购买商品、接受劳务支付的现金",
                ]
            )
            journal.append(
                [
                    "2026/1/1",
                    "记",
                    "1",
                    "支付材料采购款",
                    "2202.01",
                    "应付账款_应付商品款",
                    1000,
                    None,
                    1000,
                    "购买商品、接受劳务支付的现金",
                ]
            )
            journal.append(
                [
                    "2026/1/2",
                    "记",
                    "2",
                    "保证金账户付款",
                    "1002.02",
                    "银行存款_保证金账户",
                    None,
                    500,
                    500,
                    "支付其他与经营活动有关的现金",
                ]
            )
            journal.append(
                [
                    "2026/1/2",
                    "记",
                    "2",
                    "保证金账户付款",
                    "2241.01",
                    "其他应付款_保证金",
                    500,
                    None,
                    500,
                    "支付其他与经营活动有关的现金",
                ]
            )
            balances = source_workbook.create_sheet("现金余额资料")
            balances.append(["项目", "金额"])
            balances.append(["期初现金及现金等价物余额", 1000])
            balances.append(["汇率变动对现金及现金等价物的影响", 0])
            balances.append(["期末现金及现金等价物余额", 0])
            source_workbook.save(source)
            source_workbook.close()
            preflight = run_preflight(
                [source],
                ("1000000", "750000", "50000"),
                output_parent=root,
            )
            state_path = preflight.run_dir / "计算留痕数据" / "运行状态.json"
            state = json.loads(state_path.read_text(encoding="utf-8-sig"))
            decisions = {}
            excluded_key = ""
            for candidate in state["cash_scope_proposal"]["candidates"]:
                key = candidate["account_key"]
                if any("保证金" in name for name in candidate["account_names"]):
                    decisions[key] = "exclude"
                    excluded_key = key
                else:
                    decisions[key] = "include"
            confirm_cash_scope(preflight.run_dir, decisions)
            mark_dictionary_complete(preflight.run_dir)
            classified = run_classification(preflight.run_dir)
            if classified.ai_tasks_missing:
                tasks = json.loads(state_path.read_text(encoding="utf-8-sig"))[
                    "ai_tasks"
                ]
                ai_path = root / "AI结果.jsonl"
                ai_path.write_text(
                    "\n".join(
                        json.dumps(_structured_ai_payload(task), ensure_ascii=False)
                        for task in tasks
                    )
                    + "\n",
                    encoding="utf-8-sig",
                )
                import_ai_results(preflight.run_dir, ai_path)
            final = finalize_run(preflight.run_dir)
            workbook = load_workbook(final.workbook_path, data_only=False)
            try:
                sheet = workbook[
                    "05 现金勾稽"
                ]
                rows = {
                    str(sheet.cell(row, 1).value): sheet.cell(row, 2).value
                    for row in range(2, sheet.max_row + 1)
                }
                self.assertIn("不纳入", rows.values())
                excluded_names = next(
                    names
                    for key, names in json.loads(state_path.read_text(encoding="utf-8-sig"))[
                        "cash_scope"
                    ]["account_names_by_key"]
                    if key == excluded_key
                )
                self.assertIn("、".join(excluded_names), rows)
            finally:
                workbook.close()

    def test_original_and_auto_item_difference_is_exported_without_affecting_result(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "原项目与自动判定不一致.xlsx"
            workbook = Workbook()
            detail = workbook.active
            detail.title = "序时账"
            detail.append(
                [
                    "日期",
                    "凭证字",
                    "凭证号",
                    "摘要",
                    "科目编码",
                    "科目名称",
                    "借方",
                    "贷方",
                    "主表项目名称",
                ]
            )
            detail.append(
                ["2026/1/1", "记", "1", "支付税收滞纳金", "1002", "银行存款", None, 100, None]
            )
            detail.append(
                [
                    "2026/1/1",
                    "记",
                    "1",
                    "支付税收滞纳金",
                    "6711",
                    "营业外支出_罚款、滞纳金",
                    100,
                    None,
                    "客户自定义项目",
                ]
            )
            balances = workbook.create_sheet("现金余额资料")
            balances.append(["项目", "金额"])
            balances.append(["期初现金及现金等价物余额", 1_000])
            balances.append(["汇率变动影响", 0])
            balances.append(["期末现金及现金等价物余额", 900])
            workbook.save(source)
            workbook.close()

            preflight = run_preflight(
                [source], ("1000000", "750000", "50000"), output_parent=root
            )
            confirm_cash_scope(preflight.run_dir, preflight.recommended_cash_decisions)
            supplement_cash_balances(
                preflight.run_dir, "1000", "900", "0", "测试现金余额"
            )
            # 本用例不涉及词典机制，直接标记齐备（门禁通行）
            mark_dictionary_complete(preflight.run_dir)
            run_classification(preflight.run_dir)
            _complete_all_pending_ai(preflight.run_dir, root)
            final = finalize_run(preflight.run_dir)

            self.assertEqual("最终可使用", final.overall_status)
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(
                    encoding="utf-8-sig"
                )
            )
            self.assertEqual(0, state["reconciliation"]["difference_cent"])
            workbook = load_workbook(final.workbook_path, data_only=False)
            try:
                self.assertNotIn("原表与系统决定差异", workbook.sheetnames)
                sheet = workbook["06 全量分类留痕"]
                headers = [cell.value for cell in sheet[1]]
                row = {
                    header: sheet.cell(2, column).value
                    for column, header in enumerate(headers, start=1)
                }
                self.assertEqual("记", row["凭证字"])
                self.assertEqual("1", str(row["凭证号"]))
                self.assertEqual("支付其他与经营活动有关的现金", row["最终决定项目"])
            finally:
                workbook.close()

    def test_unresolved_consistency_group_does_not_duplicate_human_review_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "待人工业务组.xlsx"
            workbook = Workbook()
            detail = workbook.active
            detail.title = "明细"
            detail.append(
                ["日期", "凭证字", "凭证号", "分录号", "摘要", "科目编码", "科目", "对方科目", "借方", "贷方", "流量金额", "现流项目"]
            )
            detail.append(
                ["2026/6/15", "记", "70", "2", "支付款项", "2001.03", "短期借款_财务", "银行存款", None, 60_000, 60_000, None]
            )
            detail.append(
                ["2026/6/15", "记", "70", "3", "支付款项", "2211.03", "应付职工薪酬_财务", "银行存款", None, 60_000, 60_000, None]
            )
            balances = workbook.create_sheet("现金余额资料")
            balances.append(["项目", "金额"])
            balances.append(["期初现金及现金等价物余额", 0])
            balances.append(["汇率变动影响", 0])
            balances.append(["期末现金及现金等价物余额", 120_000])
            workbook.save(source)
            workbook.close()

            preflight = run_preflight([source], ("100000", "50000", "5000"), root)
            confirm_cash_scope(
                preflight.run_dir, preflight.recommended_cash_decisions
            )
            supplement_cash_balances(preflight.run_dir, "0", "120000", "0", "测试现金余额")
            # 本用例不涉及词典机制，直接标记齐备（门禁通行）
            mark_dictionary_complete(preflight.run_dir)
            run_classification(preflight.run_dir)
            state_path = preflight.run_dir / "计算留痕数据" / "运行状态.json"
            state = json.loads(state_path.read_text(encoding="utf-8-sig"))
            result_path = root / "结构化逐条结果.jsonl"
            result_path.write_text(
                "".join(
                    json.dumps(_structured_ai_payload(task), ensure_ascii=False)
                    + "\n"
                    for task in state["ai_tasks"]
                ),
                encoding="utf-8-sig",
            )
            import_ai_results(preflight.run_dir, result_path)
            state = json.loads(state_path.read_text(encoding="utf-8-sig"))
            self.assertEqual([], state.get("consistency_groups", []))

    def test_same_summary_with_different_counterpart_paths_never_forms_one_ai_group(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "同一业务组.xlsx"
            workbook = Workbook()
            detail = workbook.active
            detail.title = "明细"
            detail.append(
                ["日期", "凭证字", "凭证号", "分录号", "摘要", "科目编码", "科目", "对方科目", "借方", "贷方", "流量金额", "现流项目"]
            )
            detail.append(
                ["2026/6/15", "记", "70", "2", "支付款项", "2001.03", "短期借款_财务", "银行存款", None, 60_000, 60_000, None]
            )
            detail.append(
                ["2026/6/15", "记", "71", "3", "支付款项", "2211.03", "应付职工薪酬_财务", "银行存款", None, 60_000, 60_000, None]
            )
            balances = workbook.create_sheet("现金余额资料")
            balances.append(["项目", "金额"])
            balances.append(["期初现金及现金等价物余额", 0])
            balances.append(["汇率变动影响", 0])
            balances.append(["期末现金及现金等价物余额", 120_000])
            workbook.save(source)
            workbook.close()

            preflight = run_preflight(
                [source], ("100000", "50000", "5000"), root
            )
            confirm_cash_scope(
                preflight.run_dir, preflight.recommended_cash_decisions
            )
            supplement_cash_balances(
                preflight.run_dir, "0", "120000", "0", "测试现金余额"
            )
            # 本用例不涉及词典机制，直接标记齐备（门禁通行）
            mark_dictionary_complete(preflight.run_dir)
            classified = run_classification(preflight.run_dir)
            # 两笔按各自完整路径分别形成A、B两份互盲任务，不能因摘要相同而合并。
            self.assertEqual(4, classified.ai_tasks_missing)
            state_path = preflight.run_dir / "计算留痕数据" / "运行状态.json"
            state = json.loads(state_path.read_text(encoding="utf-8-sig"))

            result_path = root / "结构化逐条结果.jsonl"
            imported = None
            for _round_no in range(1, 7):
                state = json.loads(state_path.read_text(encoding="utf-8-sig"))
                active_ids = set(state["ai_batch_manifest"]["task_ids"])
                selected = [
                    task for task in state["ai_tasks"] if task["task_id"] in active_ids
                ]
                if not selected:
                    break
                rows = [
                    {
                        **_structured_ai_payload(
                            task,
                            candidate_item_id=task[
                                "account_path_candidate_item_ids"
                            ][0],
                        ),
                        "sources_independent": False,
                        "summary": {
                            "candidate_item_id": "",
                            "candidate_item_ids": [],
                            "quality": "invalid",
                            "basis_text": "",
                            "classification_facts": [],
                            "conflict": False,
                        },
                    }
                    for task in selected
                ]
                result_path.write_text(
                    "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
                    encoding="utf-8-sig",
                )
                imported = run_with_proof(preflight.run_dir, result_path, rows, work_dir=root)
                if imported.status == "AI 已完成":
                    break
            validation_state = json.loads(
                state_path.read_text(encoding="utf-8-sig")
            )["structured_ai_validation"]
            self.assertEqual(
                [],
                validation_state["invalid_ids"],
                [
                    (
                        task["task_id"],
                        task["candidate_item_ids"],
                        task["account_path_candidate_item_ids"],
                        task["context"],
                    )
                    for task in state["ai_tasks"]
                ],
            )
            self.assertEqual([], validation_state["missing_ids"])
            self.assertEqual("AI 已完成", imported.status)
            state = json.loads(state_path.read_text(encoding="utf-8-sig"))
            # 相同摘要不能跨越不同的完整对方科目路径拼成一个证据组。
            self.assertEqual([], state.get("consistency_groups", []))
            self.assertEqual(
                2,
                len({item["system_item_id"] for item in state["decisions"]}),
            )

            final = finalize_run(preflight.run_dir)
            self.assertEqual("最终可使用", final.overall_status)

    def test_statement_path_is_honored_and_failure_stops(self) -> None:
        # 指定的文件识别不出正表 → 报错停下（不静默降级为编制模式）
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (journal,) = write_end_to_end_case(root)
            bogus = root / "指定但不是正表.xlsx"
            workbook = Workbook()
            workbook.active.append(["不是", "正表", "内容"])
            workbook.save(bogus)
            with self.assertRaises(ValueError):
                run_preflight(
                    [journal, bogus], ("1000000", "750000", "50000"), statement_path=bogus
                )

    def test_statement_path_success_skips_auto_detection_for_others(self) -> None:
        # 指定合法正表：该文件走正表识别并登记，其余文件只按明细处理
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            journal, existing = write_end_to_end_case(root, include_existing_statement=True)
            preflight = run_preflight(
                [journal, existing],
                ("1000000", "750000", "50000"),
                output_parent=root,
                statement_path=existing,
            )
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(
                    encoding="utf-8-sig"
                )
            )
            self.assertEqual(str(existing), state["existing_statement_path"])
            self.assertIn(str(state["files"][0]["file_id"]), state["evidence_profiles"])
            profile = state["evidence_profiles"][str(state["files"][0]["file_id"])]
            self.assertTrue(profile["has_flow_item"])
            self.assertTrue(profile["full_voucher"])
            self.assertEqual(340_000, state["cash_balances"]["opening_cent"])
            self.assertEqual(350_000, state["cash_balances"]["closing_cent"])
            self.assertEqual(320_000, state["cash_balances"]["fx_cent"])

    def test_statement_path_outside_inputs_raises(self) -> None:
        # 指定的正表文件不在已选输入中 → 必须报错，不得静默跳过
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (journal,) = write_end_to_end_case(root)
            missing = root / "未选中的文件.xlsx"
            with self.assertRaises(ValueError):
                run_preflight(
                    [journal], ("1000000", "750000", "50000"), statement_path=missing
                )

    def test_trace_marks_direction_source(self) -> None:
        # 06 全量分类留痕表含"现金方向依据"列，序时账明细（无流量金额列）标"借贷差额"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inputs = write_end_to_end_case(root)
            preflight = run_preflight(
                inputs, ("1000000", "750000", "50000"), output_parent=root
            )
            confirm_cash_scope(preflight.run_dir, preflight.recommended_cash_decisions)
            mark_dictionary_complete(preflight.run_dir)
            run_classification(preflight.run_dir)
            _complete_all_pending_ai(preflight.run_dir, root)
            final = finalize_run(preflight.run_dir)
            workbook = load_workbook(final.workbook_path, data_only=False)
            try:
                sheet = workbook["06 全量分类留痕"]
                headers = [cell.value for cell in sheet[1]]
                self.assertIn("现金方向依据", headers)
                column = headers.index("现金方向依据") + 1
                values = {
                    sheet.cell(row, column).value for row in range(2, sheet.max_row + 1)
                }
                self.assertIn("借贷差额", values)
            finally:
                workbook.close()

    def test_multiple_statement_sheet_names_survive_preflight_for_user_action(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "多张客户正表.xlsx"
            write_existing_statement_fixture(source, header_row=7, with_custom_rows=False)
            workbook = load_workbook(source)
            duplicate = workbook.copy_worksheet(workbook.worksheets[0])
            duplicate.title = "另一张现金流量表"
            workbook.save(source)
            workbook.close()

            preflight = run_preflight(
                [source], ("1000000", "750000", "50000"), output_parent=root
            )
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(
                    encoding="utf-8-sig"
                )
            )
            question = state["mapping_questions"][0]
            self.assertEqual("statement_sheet", question["role"])
            self.assertIn("报表页_随机", question["message"])
            self.assertIn("另一张现金流量表", question["message"])
            with self.assertRaisesRegex(RuntimeError, "报表页_随机.*另一张现金流量表"):
                confirm_mapping(preflight.run_dir, {})

    def test_ai_result_batches_accumulate_without_resubmitting_completed_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            preflight = run_preflight(
                [write_ai_batch_case(root)],
                ("100000000", "50000", "10000"),
                root,
            )
            confirm_cash_scope(
                preflight.run_dir, preflight.recommended_cash_decisions
            )
            mark_dictionary_complete(preflight.run_dir)
            classified = run_classification(preflight.run_dir)
            self.assertEqual(52, classified.ai_tasks_missing)
            state_path = preflight.run_dir / "计算留痕数据" / "运行状态.json"
            tasks = json.loads(state_path.read_text(encoding="utf-8-sig"))["ai_tasks"]

            def write_results(path: Path, selected: list[dict[str, object]]) -> None:
                path.write_text(
                    "".join(
                        json.dumps(
                            _structured_ai_payload(item),
                            ensure_ascii=False,
                        ) + "\n"
                        for item in selected
                    ),
                    encoding="utf-8-sig",
                )

            initial_state = json.loads(state_path.read_text(encoding="utf-8-sig"))
            active_ids = list(initial_state["ai_batch_manifest"]["task_ids"])
            task_by_id = {item["task_id"]: item for item in tasks}
            first_selected = [task_by_id[tid] for tid in active_ids[:25]]
            self.assertEqual({"A"}, {
                "A" if "；独立复核A：" in item["context"] else "other"
                for item in first_selected
            })

            first_path = root / "第一批结果.jsonl"
            write_results(first_path, first_selected)
            first = run_with_proof(
                preflight.run_dir, first_path,
                [_structured_ai_payload(item) for item in first_selected],
                work_dir=root,
            )
            self.assertEqual(25, first.valid_count)
            self.assertEqual(27, first.missing_count)

            second = None
            for round_no in range(1, 6):
                state_now = json.loads(state_path.read_text(encoding="utf-8-sig"))
                active_now = set(state_now["ai_batch_manifest"]["task_ids"])
                done_now = {
                    item["task_id"]
                    for item in state_now["structured_ai_validation"]["valid_results"]
                }
                remaining_active = [
                    item for item in tasks
                    if item["task_id"] in active_now and item["task_id"] not in done_now
                ]
                if not remaining_active:
                    break
                second_path = root / f"第二批结果_{round_no}.jsonl"
                write_results(second_path, remaining_active)
                second = run_with_proof(
                    preflight.run_dir, second_path,
                    [_structured_ai_payload(item) for item in remaining_active],
                    work_dir=root,
                )
            self.assertIsNotNone(second)
            self.assertEqual(52, second.valid_count)
            self.assertEqual(0, second.missing_count)
            self.assertEqual("AI 已完成", second.status)

            conflicting_path = root / "冲突结果.jsonl"
            conflicting_path.write_text(
                json.dumps(
                    _structured_ai_payload(
                        tasks[0], summary_quality="medium"
                    ),
                    ensure_ascii=False,
                ) + "\n",
                encoding="utf-8-sig",
            )
            with self.assertRaisesRegex(ValueError, "冲突"):
                import_ai_results(preflight.run_dir, conflicting_path)

    def test_preflight_reads_every_data_sheet_and_keeps_row_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "按月序时账.xlsx"
            workbook = Workbook()
            for index, title in enumerate(("一月", "二月")):
                sheet = workbook.active if index == 0 else workbook.create_sheet()
                sheet.title = title
                sheet.append(["日期", "凭证号", "摘要", "科目", "借方", "贷方"])
                amount = 100 if index == 0 else "坏金额"
                sheet.append([f"2026-0{index + 1}-01", "记-1", "匿名收款", "银行存款", amount, None])
            workbook.save(source)
            preflight = run_preflight(
                [source], ("1000000", "750000", "50000"), output_parent=root
            )
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(
                    encoding="utf-8-sig"
                )
            )
            file_id = str(state["files"][0]["file_id"])
            self.assertEqual(
                {"一月", "二月"}, {item["sheet"] for item in state["dataset_candidates"]}
            )
            self.assertEqual(0, preflight.source_entry_count)
            confirm_mapping(
                preflight.run_dir,
                {
                    f"{file_id}:dataset:一月": "use",
                    f"{file_id}:dataset:二月": "use",
                },
            )
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(
                    encoding="utf-8-sig"
                )
            )
            self.assertEqual({"一月", "二月"}, {item["sheet"] for item in state["mappings"]})
            self.assertEqual(1, len(state["entries"]))
            self.assertTrue(any(item["kind"] == "错误" for item in state["normalization_issues"]))
            confirm_cash_scope(preflight.run_dir, state["recommended_cash_decisions"])
            with self.assertRaisesRegex(RuntimeError, "补充期初、期末现金余额和汇率影响"):
                run_classification(preflight.run_dir)
            supplement_cash_balances(preflight.run_dir, "0", "100", "0", "匿名余额资料")
            run_classification(preflight.run_dir)
            final = finalize_run(preflight.run_dir)
            self.assertEqual("诊断材料，不可作为最终表", final.overall_status)

    def test_duplicate_like_dataset_sheets_require_user_choice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "同账两表.xlsx"
            workbook = Workbook()
            for title in ("生成结果", "原始数据"):
                sheet = workbook.active if title == "生成结果" else workbook.create_sheet(title)
                sheet.title = title
                sheet.append(["日期", "凭证号", "摘要", "科目", "借方", "贷方"])
                sheet.append(["2026-01-01", "记-1", "匿名收款", "银行存款", 100, None])
                sheet.append(["2026-01-01", "记-1", "匿名收款", "主营业务收入", None, 100])
            workbook.save(source)
            preflight = run_preflight(
                [source], ("1000000", "750000", "50000"), output_parent=root
            )
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(
                    encoding="utf-8-sig"
                )
            )
            file_id = str(state["files"][0]["file_id"])
            self.assertEqual(
                {"生成结果", "原始数据"}, {item["sheet"] for item in state["dataset_candidates"]}
            )
            self.assertEqual(0, len(state["entries"]))
            with self.assertRaisesRegex(RuntimeError, "等待疑似数据工作表确认"):
                confirm_mapping(preflight.run_dir, {})
            confirm_mapping(
                preflight.run_dir,
                {
                    f"{file_id}:dataset:生成结果": "use",
                    f"{file_id}:dataset:原始数据": "ignore",
                },
            )
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(
                    encoding="utf-8-sig"
                )
            )
            self.assertEqual(["生成结果"], [item["sheet"] for item in state["mappings"]])
            self.assertEqual(2, len(state["entries"]))

    def test_cash_balance_sheet_in_ten_thousand_yuan_is_scaled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "万元余额.xlsx"
            workbook = Workbook()
            journal = workbook.active
            journal.append(["日期", "凭证号", "摘要", "科目", "借方", "贷方"])
            journal.append(["2026-01-01", "记-1", "匿名收款", "银行存款", 100, None])
            journal.append(["2026-01-01", "记-1", "匿名收款", "主营业务收入", None, 100])
            balance = workbook.create_sheet("现金余额资料")
            balance.append(["金额单位：万元", None])
            balance.append(["期初现金及现金等价物余额", 1])
            balance.append(["期末现金及现金等价物余额", 1.01])
            balance.append(["汇率变动对现金及现金等价物的影响", 0])
            workbook.save(source)
            preflight = run_preflight(
                [source], ("1000000", "750000", "50000"), output_parent=root
            )
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(
                    encoding="utf-8-sig"
                )
            )
            self.assertEqual(1_000_000, state["cash_balances"]["opening_cent"])
            self.assertEqual(1_010_000, state["cash_balances"]["closing_cent"])

    def test_compile_and_verify_flow_produces_workbook_and_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inputs = write_end_to_end_case(root, include_existing_statement=True)
            preflight = run_preflight(inputs, ("1000000", "750000", "50000"), output_parent=root)
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(
                    encoding="utf-8-sig"
                )
            )
            statement_question = next(
                question
                for question in state["mapping_questions"]
                if question.get("kind") == "statement"
            )
            confirm_mapping(
                preflight.run_dir,
                {
                    f"{statement_question['file_id']}:statement:{statement_question['sheet']}": "use"
                },
            )
            supplement_cash_balances(preflight.run_dir, "1000", "1060", "0", "匿名余额资料")
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(
                    encoding="utf-8-sig"
                )
            )
            confirm_cash_scope(preflight.run_dir, state["recommended_cash_decisions"])
            mark_dictionary_complete(preflight.run_dir)
            classified = run_classification(preflight.run_dir)
            self.assertEqual(0, classified.ai_tasks_missing)
            final = finalize_run(preflight.run_dir)
            self.assertTrue(final.workbook_path.is_file())
            self.assertTrue((final.run_dir / "计算留痕数据" / "计算留痕.sqlite3").is_file())
            self.assertEqual("最终可使用", final.overall_status)
            workbook = load_workbook(final.workbook_path, data_only=False)
            try:
                self.assertIsNotNone(workbook["03 现金流量表正表"]["C4"].value)
            finally:
                workbook.close()

    def test_resume_does_not_duplicate_completed_components(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            preflight = run_preflight(
                write_end_to_end_case(root),
                ("1000000", "750000", "50000"),
                output_parent=root,
            )
            confirm_cash_scope(preflight.run_dir, preflight.recommended_cash_decisions)
            first = run_classification(preflight.run_dir)
            second = run_classification(preflight.run_dir)
            self.assertEqual(first.component_count, second.component_count)
            self.assertEqual(first.component_hash, second.component_hash)

    def test_finalize_skips_partial_file_left_by_prior_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            preflight = run_preflight(
                write_end_to_end_case(root),
                ("1000000", "750000", "50000"),
                output_parent=root,
            )
            confirm_cash_scope(preflight.run_dir, preflight.recommended_cash_decisions)
            mark_dictionary_complete(preflight.run_dir)
            run_classification(preflight.run_dir)
            _complete_all_pending_ai(preflight.run_dir, root)
            partial = preflight.run_dir / "现金流量表正表及复核底稿_生成中.xlsx"
            partial.write_bytes("模拟中断残留".encode("utf-8"))
            final = finalize_run(preflight.run_dir)
            self.assertEqual("现金流量表正表及复核底稿_重建2.xlsx", final.workbook_path.name)
            self.assertEqual("模拟中断残留".encode("utf-8"), partial.read_bytes())

    def test_cash_confirmation_and_input_hash_are_hard_boundaries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inputs = write_end_to_end_case(root)
            preflight = run_preflight(inputs, ("1000000", "750000", "50000"), root)
            with self.assertRaisesRegex(RuntimeError, "确认现金范围"):
                run_classification(preflight.run_dir)
            inputs[0].write_bytes(inputs[0].read_bytes() + b"changed")
            with self.assertRaisesRegex(RuntimeError, "输入文件已被修改.*新运行目录"):
                confirm_cash_scope(preflight.run_dir, preflight.recommended_cash_decisions)

    def test_missing_balances_block_classify_until_supplemented(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            preflight = run_preflight(
                write_end_to_end_case(root, include_cash_balances=False),
                ("1000000", "750000", "50000"),
                root,
            )
            confirm_cash_scope(preflight.run_dir, preflight.recommended_cash_decisions)
            with self.assertRaisesRegex(RuntimeError, "补充期初、期末现金余额和汇率影响"):
                run_classification(preflight.run_dir)
            supplement_cash_balances(preflight.run_dir, "1000", "1060", "0", "客户盖章现金余额表")
            mark_dictionary_complete(preflight.run_dir)
            run_classification(preflight.run_dir)
            _complete_all_pending_ai(preflight.run_dir, root)
            final = finalize_run(preflight.run_dir)
            self.assertEqual("最终可使用", final.overall_status)

    def test_missing_balances_can_be_supplemented_without_new_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            preflight = run_preflight(
                write_end_to_end_case(root, include_cash_balances=False),
                ("1000000", "750000", "50000"),
                root,
            )
            confirm_cash_scope(preflight.run_dir, preflight.recommended_cash_decisions)
            with self.assertRaisesRegex(RuntimeError, "补充期初、期末现金余额和汇率影响"):
                run_classification(preflight.run_dir)
            supplement_cash_balances(
                preflight.run_dir, "1000", "1060", "0", "客户盖章现金余额表"
            )
            mark_dictionary_complete(preflight.run_dir)
            run_classification(preflight.run_dir)
            _complete_all_pending_ai(preflight.run_dir, root)
            final = finalize_run(preflight.run_dir)
            self.assertEqual("最终可使用", final.overall_status)

    def test_mapping_confirmation_is_applied_without_restarting_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "歧义明细.xlsx"
            write_ambiguous_money_fixture(source)
            preflight = run_preflight([source], ("1000000", "750000", "50000"), root)
            self.assertEqual(1, preflight.mapping_question_count)
            state_path = preflight.run_dir / "计算留痕数据" / "运行状态.json"
            state = json.loads(state_path.read_text(encoding="utf-8-sig"))
            question = state["mapping_questions"][0]
            with self.assertRaisesRegex(RuntimeError, "字段映射"):
                confirm_cash_scope(preflight.run_dir, {})
            confirm_mapping(
                preflight.run_dir,
                {f"{question['file_id']}:{question['role']}": question["recommended"]},
            )
            updated = json.loads(state_path.read_text(encoding="utf-8-sig"))
            self.assertEqual([], updated["mapping_questions"])
            self.assertEqual(1, len(updated["entries"]))

    def test_same_file_detail_and_statement_prompts_and_reconciles(self) -> None:
        # 同一文件含明细+正表：不带 statement-path → 明细不丢，且产生疑似正表提问；确认 use 后生成核对报告
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "明细加正表.xlsx"
            write_detail_plus_statement_fixture(source)
            preflight = run_preflight(
                [source], ("1000000", "750000", "50000"), output_parent=root
            )
            self.assertGreater(preflight.source_entry_count, 0)
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(
                    encoding="utf-8-sig"
                )
            )
            statement_questions = [
                question
                for question in state["mapping_questions"]
                if question.get("kind") == "statement"
            ]
            self.assertEqual(1, len(statement_questions))
            key = (
                f"{statement_questions[0]['file_id']}:statement:"
                f"{statement_questions[0]['sheet']}"
            )
            confirm_mapping(preflight.run_dir, {key: "use"})
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(encoding="utf-8-sig")
            )
            self.assertIn("opening_cent", state["cash_balances"])
            confirm_cash_scope(preflight.run_dir, state["recommended_cash_decisions"])
            mark_dictionary_complete(preflight.run_dir)
            run_classification(preflight.run_dir)
            _complete_all_pending_ai(preflight.run_dir, root)
            final = finalize_run(preflight.run_dir)
            workbook = load_workbook(final.workbook_path, data_only=False)
            try:
                self.assertIsNotNone(workbook["04 客户正表对比"]["A2"].value)
            finally:
                workbook.close()

    def test_same_file_with_statement_path_keeps_detail(self) -> None:
        # 同一文件带 --statement-path 指向自身 → 明细仍被读取，且正表路径已登记
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "明细加正表.xlsx"
            write_detail_plus_statement_fixture(source)
            preflight = run_preflight(
                [source],
                ("1000000", "750000", "50000"),
                output_parent=root,
                statement_path=source,
            )
            self.assertGreater(preflight.source_entry_count, 0)
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(
                    encoding="utf-8-sig"
                )
            )
            self.assertEqual(str(source), state["existing_statement_path"])

    def test_unconfirmed_statement_blocks_final_usable(self) -> None:
        # 疑似正表未纳入核对（确认 ignore）→ 不允许"最终可使用"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "明细加正表.xlsx"
            write_detail_plus_statement_fixture(source)
            preflight = run_preflight(
                [source], ("1000000", "750000", "50000"), output_parent=root
            )
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(
                    encoding="utf-8-sig"
                )
            )
            statement_question = next(
                question
                for question in state["mapping_questions"]
                if question.get("kind") == "statement"
            )
            key = (
                f"{statement_question['file_id']}:statement:"
                f"{statement_question['sheet']}"
            )
            confirm_mapping(preflight.run_dir, {key: "ignore"})
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(
                    encoding="utf-8-sig"
                )
            )
            confirm_cash_scope(preflight.run_dir, state["recommended_cash_decisions"])
            supplement_cash_balances(preflight.run_dir, "0", "60", "0", "匿名余额资料")
            mark_dictionary_complete(preflight.run_dir)
            run_classification(preflight.run_dir)
            _complete_all_pending_ai(preflight.run_dir, root)
            final = finalize_run(preflight.run_dir)
            self.assertNotEqual("最终可使用", final.overall_status)

    def test_structured_ai_cannot_invent_candidate_and_system_keeps_final_control(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = write_ai_end_to_end_case(root)
            preflight = run_preflight([source], ("1000000", "50000", "10000"), root)
            confirm_cash_scope(
                preflight.run_dir, preflight.recommended_cash_decisions
            )
            mark_dictionary_complete(preflight.run_dir)
            classified = run_classification(preflight.run_dir)
            self.assertEqual(2, classified.ai_tasks_missing)
            request_path = preflight.run_dir / "计算留痕数据" / "AI复核请求_第01批.jsonl"
            self.assertTrue(request_path.is_file())
            request_rows = tuple(
                json.loads(line)
                for line in request_path.read_text(encoding="utf-8-sig").splitlines()
            )
            self.assertTrue(request_rows)
            forbidden_fields = {
                "original_item",
                "system_item_id",
                "rule_evidence",
                "candidate_item_ids",
                "summary_candidate_item_ids",
                "account_path_candidate_item_ids",
            }
            self.assertTrue(
                all(not forbidden_fields.intersection(row) for row in request_rows)
            )
            state_path = preflight.run_dir / "计算留痕数据" / "运行状态.json"
            state = json.loads(state_path.read_text(encoding="utf-8-sig"))
            initial_decision = state["decisions"][0]
            self.assertEqual("", initial_decision["system_item_id"])
            self.assertEqual("no_candidate", initial_decision["candidate_status"])
            tasks = state["ai_tasks"]
            invented_result = root / "AI越界结果.jsonl"
            invented_result.write_text(
                json.dumps(
                    _structured_ai_payload(
                        tasks[0], candidate_item_id="CFO-04"
                    ),
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8-sig",
            )
            rejected = import_ai_results(preflight.run_dir, invented_result)
            self.assertEqual("AI 未完成", rejected.status)

            task_a = next(t for t in tasks if "；独立复核A：" in t["context"])
            task_b = next(t for t in tasks if "；独立复核B：" in t["context"])
            valid_result = root / "AI结构化结果.jsonl"
            row_a = _structured_ai_payload(task_a)
            valid_result.write_text(
                json.dumps(row_a, ensure_ascii=False) + "\n",
                encoding="utf-8-sig",
            )
            imported_a = run_with_proof(preflight.run_dir, valid_result, [row_a], work_dir=root)
            self.assertEqual("AI 未完成", imported_a.status)
            row_b = _structured_ai_payload(task_b)
            valid_result.write_text(
                json.dumps(row_b, ensure_ascii=False) + "\n",
                encoding="utf-8-sig",
            )
            completed = run_with_proof(preflight.run_dir, valid_result, [row_b], work_dir=root)
            self.assertEqual("AI 已完成", completed.status)
            repeated = import_ai_results(preflight.run_dir, valid_result)
            self.assertEqual("AI 已完成", repeated.status)
            self.assertEqual(0, repeated.missing_count)
            final = finalize_run(preflight.run_dir)
            self.assertEqual("最终可使用", final.overall_status)
            state = json.loads(state_path.read_text(encoding="utf-8-sig"))
            self.assertEqual("CFO-01", state["decisions"][0]["system_item_id"])
            # 词典无候选不再把真实原文证据限为10分；建议外同向有证项目亦可复核（上方反向 CFO-04 仍被拒）。
            self.assertEqual(90, state["decisions"][0]["evidence_score"])
            self.assertEqual(45, state["decisions"][0]["summary_quality"])
            self.assertEqual(45, state["decisions"][0]["account_path_quality"])
            self.assertEqual(
                state["decisions"][0]["summary_quality"]
                + state["decisions"][0]["account_path_quality"],
                state["decisions"][0]["evidence_score"],
            )
            workbook = load_workbook(final.workbook_path, data_only=False)
            try:
                self.assertNotIn("AI复核记录", workbook.sheetnames)
                trace_headers = [cell.value for cell in workbook["06 全量分类留痕"][1]]
                for header in (
                    "原现流项目",
                    "本行完整对方科目路径",
                    "系统候选项目",
                    "摘要来源质量",
                    "来源文件",
                    "来源工作表",
                    "来源单元格",
                ):
                    self.assertIn(header, trace_headers)
            finally:
                workbook.close()
            connection = sqlite3.connect(preflight.run_dir / "计算留痕数据" / "计算留痕.sqlite3")
            try:
                self.assertEqual(2, connection.execute("SELECT COUNT(*) FROM ai_result").fetchone()[0])
                final_payload = json.loads(
                    connection.execute(
                        "SELECT payload_json FROM classification_decision WHERE record_id = ?",
                        (state["decisions"][0]["component_id"],),
                    ).fetchone()[0]
                )
                self.assertEqual("CFO-01", final_payload["system_item_id"])
            finally:
                connection.close()

    def test_low_confidence_two_ai_consensus_fills_without_human_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            preflight = run_preflight(
                [write_ai_end_to_end_case(root)],
                ("1000000", "50000", "10000"),
                root,
            )
            confirm_cash_scope(
                preflight.run_dir, preflight.recommended_cash_decisions
            )
            mark_dictionary_complete(preflight.run_dir)
            run_classification(preflight.run_dir)
            state_path = preflight.run_dir / "计算留痕数据" / "运行状态.json"
            tasks = json.loads(state_path.read_text(encoding="utf-8-sig"))["ai_tasks"]
            self.assertEqual(2, len(tasks))
            result_path = root / "两份互盲结果.jsonl"
            imported = None
            for task in sorted(tasks, key=lambda t: "A" if "；独立复核A：" in t["context"] else "B"):
                row = _structured_ai_payload(
                    task,
                    summary_quality="weak",
                    account_quality="weak",
                )
                result_path.write_text(
                    json.dumps(row, ensure_ascii=False) + "\n",
                    encoding="utf-8-sig",
                )
                imported = run_with_proof(preflight.run_dir, result_path, [row], work_dir=root)
            self.assertEqual("AI 已完成", imported.status)
            self.assertEqual("AI 已完成", imported.status)
            state = json.loads(state_path.read_text(encoding="utf-8-sig"))
            self.assertTrue(state["decisions"][0]["resolved"])
            self.assertEqual("automatic_fill", state["decisions"][0]["decision_action"])
            final = finalize_run(preflight.run_dir)
            self.assertEqual("最终可使用", final.overall_status)
            workbook = load_workbook(final.workbook_path, data_only=False)
            try:
                review = workbook["02 重要待复核事项"]
                headers = [cell.value for cell in review[1]]
                self.assertEqual(
                    "本期无重大剩余不确定事项，无需人工复核。",
                    review.cell(2, 1).value,
                )
                main = workbook["03 现金流量表正表"]
                proposed_row = next(
                    row
                    for row in range(4, main.max_row + 1)
                    if main.cell(row, 2).value
                    == "销售商品、提供劳务收到的现金"
                )
                self.assertNotEqual(0, main.cell(proposed_row, 4).value)
                self.assertNotIn("来源文件", headers)
            finally:
                workbook.close()

    def test_classify_requires_balances_before_running(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            preflight = run_preflight(
                write_end_to_end_case(root, include_cash_balances=False),
                ("1000000", "750000", "50000"),
                root,
            )
            confirm_cash_scope(preflight.run_dir, preflight.recommended_cash_decisions)
            with self.assertRaisesRegex(RuntimeError, "补充期初、期末现金余额和汇率影响"):
                run_classification(preflight.run_dir)
            supplement_cash_balances(preflight.run_dir, "1000", "1060", "0", "客户盖章现金余额表")
            mark_dictionary_complete(preflight.run_dir)
            classified = run_classification(preflight.run_dir)
            self.assertEqual(0, classified.ai_tasks_missing)
            self.assertEqual("consistency_completed", classified.status)

    def test_rough_reconciliation_is_only_diagnostic_before_cash_row_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "单边明细.xlsx"
            workbook = Workbook()
            detail = workbook.active
            detail.title = "单边数据"
            detail.append(["日期", "凭证号", "摘要", "科目", "借方", "贷方", "流量金额", "现流项目"])
            detail.append(["2026-01-01", "记-1", "匿名付款", "应付账款", 100, None, 100, "购买商品、接受劳务支付的现金"])
            balance = workbook.create_sheet("现金余额资料")
            balance.append(["项目", "金额"])
            balance.append(["期初现金及现金等价物余额", 200])
            balance.append(["期末现金及现金等价物余额", 100])
            balance.append(["汇率变动对现金及现金等价物的影响", 0])
            workbook.save(source)
            preflight = run_preflight([source], ("1000000", "750000", "50000"), root)
            confirm_cash_scope(
                preflight.run_dir, preflight.recommended_cash_decisions
            )
            mark_dictionary_complete(preflight.run_dir)
            classified = run_classification(preflight.run_dir)
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(encoding="utf-8-sig")
            )
            self.assertEqual("待用户清洗现金分录", classified.status)
            self.assertEqual(0, classified.component_count)
            self.assertEqual("waiting_cash_row_cleanup", state["stage"])
            rough = state["rough_reconciliation"]
            self.assertTrue(rough["applicable"])
            self.assertEqual("相符", rough["status"])
            self.assertEqual(-10_000, rough["detail_sum_cent"])
            trace = preflight.run_dir / "计算留痕数据" / "粗勾稽留痕.jsonl"
            self.assertTrue(trace.is_file())
            self.assertIn("detail_sum_cent", trace.read_text(encoding="utf-8-sig"))

    def test_classify_blocked_until_dictionary_completed(self) -> None:
        # 含未知明细对方科目时，classify 必须先停在"待科目语义确认"；导入后放行（Task 5）
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "含明细科目.xlsx"
            workbook = Workbook()
            journal = workbook.active
            journal.title = "序时账"
            journal.append(["日期", "凭证字", "凭证号", "摘要", "科目编码", "科目", "借方", "贷方", "流量金额", "现流项目"])
            journal.append(["2026/1/1", "记", "1", "支付自用设备款", "1002", "银行存款", None, 100000, None, "购建固定资产支付的现金"])
            journal.append(["2026/1/1", "记", "1", "支付自用设备款", "2202", "应付账款_全新明细段XYZ", 100000, None, None, "购建固定资产支付的现金"])
            balances = workbook.create_sheet("现金余额资料")
            balances.append(["项目", "金额"])
            balances.append(["期初现金及现金等价物余额", 0])
            balances.append(["汇率变动对现金及现金等价物的影响", 0])
            balances.append(["期末现金及现金等价物余额", 100000])
            workbook.save(source)
            workbook.close()

            preflight = run_preflight([source], ("100000", "50000", "5000"), root)
            confirm_cash_scope(preflight.run_dir, dict(preflight.recommended_cash_decisions))
            result = run_classification(preflight.run_dir)
            self.assertEqual("待科目语义确认", result.status)
            self.assertGreater(result.ai_tasks_missing, 0)

            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(encoding="utf-8-sig")
            )
            tasks = state["account_dictionary"]["tasks"]
            self.assertTrue(
                all(
                    not {
                        "sample_contexts",
                        "summary",
                        "original_item",
                        "amount",
                        "cash_delta_cent",
                    }.intersection(task)
                    for task in tasks
                )
            )
            batch_files = list((preflight.run_dir / "计算留痕数据").glob("科目语义待判断_*.jsonl"))
            self.assertTrue(batch_files)
            result_path = root / "词典结果.jsonl"
            result_path.write_text(
                "".join(
                    json.dumps(
                        {
                            "task_id": task["task_id"],
                            "account": task["account"],
                            "node_concepts": [],
                            "relations": [],
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                    for task in tasks
                ),
                encoding="utf-8-sig",
            )
            import_result = import_dictionary_results(preflight.run_dir, result_path)
            self.assertEqual("科目语义已导入", import_result["status"])
            second = run_classification(preflight.run_dir)
            self.assertNotEqual("待摘要语义确认", second.status)
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(encoding="utf-8-sig")
            )
            self.assertEqual([], state["summary_semantics"]["tasks"])
            summary_result = state["summary_semantics"]["results"][0]
            self.assertEqual("rule_complete", summary_result["status"])
            self.assertEqual(["CFI-06"], summary_result["candidate_item_ids"])
            self.assertEqual(25, summary_result["quality"])
            self.assertEqual("科目语义词典说明.md", (preflight.run_dir / "科目语义词典说明.md").name)
            self.assertTrue((preflight.run_dir / "科目语义词典说明.md").is_file())
            dictionary_doc = (preflight.run_dir / "科目语义词典说明.md").read_text(
                encoding="utf-8-sig"
            )
            self.assertIn("## 规则覆盖情况", dictionary_doc)
            self.assertIn("业务组成笔数", dictionary_doc)
            self.assertIn("节点解释", dictionary_doc)
            self.assertIn("未识别节点", dictionary_doc)

    def test_company_notes_gate_and_injection(self) -> None:
        # 传入 --notes 后，未确认前停止；确认后只把与当前完整路径相关的说明带入任务。
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "含明细科目.xlsx"
            workbook = Workbook()
            journal = workbook.active
            journal.title = "序时账"
            journal.append(["日期", "凭证字", "凭证号", "摘要", "科目编码", "科目", "借方", "贷方", "流量金额", "现流项目"])
            journal.append(["2026/1/1", "记", "1", "支付设备款", "1002", "银行存款", None, 100000, None, "购建固定资产支付的现金"])
            journal.append(["2026/1/1", "记", "1", "支付设备款", "2202", "应付账款_全新明细段XYZ", 100000, None, None, "购建固定资产支付的现金"])
            balances = workbook.create_sheet("现金余额资料")
            balances.append(["项目", "金额"])
            balances.append(["期初现金及现金等价物余额", 0])
            balances.append(["汇率变动对现金及现金等价物的影响", 0])
            balances.append(["期末现金及现金等价物余额", 100000])
            workbook.save(source)
            workbook.close()

            notes_text = "该公司把应付设备款做到其他应付款"
            preflight = run_preflight(
                [source], ("100000", "50000", "5000"), root, notes=notes_text
            )
            confirm_cash_scope(preflight.run_dir, dict(preflight.recommended_cash_decisions))
            blocked = scan_accounts(preflight.run_dir)
            self.assertEqual("待确认公司特殊规则", blocked["status"])

            confirmed = confirm_company_notes(
                preflight.run_dir,
                [
                    {
                        "note_id": "NOTE-01",
                        "内容": "该公司把应付设备款做到其他应付款",
                        "涉及科目或词": ["其他应付款", "设备款"],
                        "建议处理": "其他应付款中的设备采购支出按购建固定资产判断",
                        "依据": "管理层核算习惯说明",
                    }
                ],
            )
            self.assertEqual("completed", confirmed.status)

            scan = scan_accounts(preflight.run_dir)
            self.assertEqual("待科目语义确认", scan["status"])
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(encoding="utf-8-sig")
            )
            task = state["account_dictionary"]["tasks"][0]
            self.assertNotIn("company_notes", task)

    def test_confirm_notes_without_raw_text(self) -> None:
        # 复核修复：无 --notes 文本时也可登记口述规则；缺省状态"采用"、自动生成 NOTE 编号
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = _write_ledger_case(root)
            preflight = run_preflight([source], ("100000", "50000", "5000"), root)

            confirmed = confirm_company_notes(
                preflight.run_dir,
                [
                    {
                        "内容": "电费押金走其他应收",
                        "涉及科目或词": ["押金"],
                        "适用完整路径": ["其他应收款_电费押金"],
                        "规则类型": "退款或反向冲减",
                    }
                ],
            )

            self.assertEqual("completed", confirmed.status)
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(encoding="utf-8-sig")
            )
            self.assertEqual("NOTE-01", state["company_notes"][0]["note_id"])
            self.assertEqual("采用", state["company_notes"][0]["状态"])
            self.assertEqual(
                ["其他应收款_电费押金"],
                state["company_notes"][0]["适用完整路径"],
            )
            self.assertEqual(
                "退款或反向冲减", state["company_notes"][0]["规则类型"]
            )
            note = state["company_notes"][0]
            self.assertEqual(1, note["规则版本"])
            self.assertEqual(str(state["run_id"]), note["运行编号"])
            self.assertIn("适用主体", note)
            self.assertIn("适用期间", note)
            self.assertIn("确认时间", note)
            self.assertTrue(
                (preflight.run_dir / "计算留痕数据" / "公司规则登记.json").is_file()
            )

    def test_company_note_ids_must_use_note_number_format_and_be_unique(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = _write_ledger_case(root)
            preflight = run_preflight([source], ("100000", "50000", "5000"), root)

            with self.assertRaisesRegex(ValueError, "NOTE-xx"):
                confirm_company_notes(
                    preflight.run_dir,
                    [{"note_id": "规则-01", "内容": "押金走其他应收"}],
                )
            with self.assertRaisesRegex(ValueError, "重复"):
                confirm_company_notes(
                    preflight.run_dir,
                    [
                        {"note_id": "NOTE-01", "内容": "押金走其他应收"},
                        {"note_id": "NOTE-01", "内容": "设备款走其他应付"},
                    ],
                )

    def test_disabling_a_company_note_invalidates_all_dependent_results(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = _write_ledger_case(root)
            preflight = run_preflight([source], ("100000", "50000", "5000"), root)
            confirm_company_notes(
                preflight.run_dir,
                [
                    {
                        "note_id": "NOTE-01",
                        "内容": "设备款实际为职工垫付报销",
                        "涉及科目或词": ["全新明细段XYZ"],
                    }
                ],
            )
            confirm_cash_scope(
                preflight.run_dir, dict(preflight.recommended_cash_decisions)
            )
            self.assertEqual("待科目语义确认", scan_accounts(preflight.run_dir)["status"])

            confirm_company_notes(
                preflight.run_dir,
                [
                    {
                        "note_id": "NOTE-01",
                        "内容": "设备款实际为职工垫付报销",
                        "涉及科目或词": ["全新明细段XYZ"],
                        "状态": "已停用",
                    }
                ],
            )
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(
                    encoding="utf-8-sig"
                )
            )
            self.assertNotIn("account_dictionary", state)
            self.assertFalse(state["account_dictionary_completed"])
            self.assertIn("NOTE-01", str(state["note_dependency_rebuild"]))
            self.assertEqual(2, state["company_notes"][0]["规则版本"])
            self.assertEqual("cash_scope_confirmed", state["stage"])
            self.assertEqual("待科目语义确认", scan_accounts(preflight.run_dir)["status"])
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(
                    encoding="utf-8-sig"
                )
            )
            self.assertNotIn("company_notes", state["account_dictionary"]["tasks"][0])

    def test_conflicted_notes_are_never_injected(self) -> None:
        # 复核修复："冲突未采用"规则不得进入科目语义任务上下文与 AI 任务上下文
        from cashflow_direct.ai_review import build_ai_task
        from cashflow_direct.models import CashflowComponent, ClassificationDecision

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = _write_ledger_case(root)
            preflight = run_preflight([source], ("100000", "50000", "5000"), root)
            confirm_company_notes(
                preflight.run_dir,
                [
                    {"note_id": "NOTE-01", "内容": "采用规则甲", "涉及科目或词": ["全新明细段XYZ"]},
                    {"note_id": "NOTE-02", "内容": "冲突规则乙", "涉及科目或词": ["全新明细段XYZ"], "状态": "冲突未采用"},
                ],
            )
            confirm_cash_scope(preflight.run_dir, dict(preflight.recommended_cash_decisions))
            scan = scan_accounts(preflight.run_dir)

            self.assertEqual("待科目语义确认", scan["status"])
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(encoding="utf-8-sig")
            )
            notes_in_tasks = str(
                [task.get("company_notes") for task in state["account_dictionary"]["tasks"]]
            )
            self.assertIn("采用规则甲", notes_in_tasks)
            self.assertNotIn("冲突规则乙", notes_in_tasks)

            component = CashflowComponent(
                component_id="C1", voucher_key="V1", summary="支付全新明细段XYZ款项",
                cash_delta_cent=-100, counterpart_accounts=("应付账款_全新明细段XYZ",),
            )
            decision = ClassificationDecision(
                component_id="C1", system_item_id="CFI-06",
                system_item_name="购建固定资产、无形资产和其他长期资产支付的现金",
                normal_direction="outflow", matched_rule_id="TEST",
                reason="测试", evidence_level="medium",
            )
            ai_task = build_ai_task(component, decision, state["company_notes"])
            self.assertNotIn("采用规则甲", ai_task.context)
            self.assertNotIn("冲突规则乙", ai_task.context)

    def test_dictionary_import_rejects_misaligned_account(self) -> None:
        # 复核修复：结果行 account 与任务 account 不一致 → 该行无效并列入 missing（防张冠李戴）
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = _write_ledger_case(root)
            preflight = run_preflight([source], ("100000", "50000", "5000"), root)
            confirm_cash_scope(preflight.run_dir, dict(preflight.recommended_cash_decisions))
            scan_accounts(preflight.run_dir)
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(encoding="utf-8-sig")
            )
            task = state["account_dictionary"]["tasks"][0]
            result_path = root / "词典结果.jsonl"
            result_path.write_text(
                json.dumps({
                    "task_id": task["task_id"],
                    "account": "张冠李戴段",
                    "node_concepts": [],
                    "relations": [],
                }, ensure_ascii=False) + "\n",
                encoding="utf-8-sig",
            )

            result = import_dictionary_results(preflight.run_dir, result_path)

            self.assertEqual("AI 未完成", result["status"])
            self.assertIn(task["task_id"], result["missing_ids"])

    def test_dictionary_agent_cannot_return_item_or_confidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = _write_ledger_case(root)
            preflight = run_preflight([source], ("100000", "50000", "5000"), root)
            confirm_cash_scope(preflight.run_dir, dict(preflight.recommended_cash_decisions))
            scan_accounts(preflight.run_dir)
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(
                    encoding="utf-8-sig"
                )
            )
            task = state["account_dictionary"]["tasks"][0]
            result_path = root / "词典结果.jsonl"
            payload = {
                "task_id": task["task_id"],
                "account": task["account"],
                "semantic": "设备采购对价",
                "item_id": "CFI-06",
                "confidence": "high",
                "basis": f"完整科目路径“{task['account']}”显示为设备采购款",
                "classification_facts": ["object:设备", "purpose:购建长期资产"],
            }
            result_path.write_text(
                json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8-sig"
            )

            with self.assertRaisesRegex(ValueError, "不得返回项目、质量或分数"):
                import_dictionary_results(preflight.run_dir, result_path)

    def test_dictionary_import_rejects_unknown_note_id(self) -> None:
        # 复核修复：结果行 note_id 不在已登记"采用"清单 → 无效并列入 missing
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = _write_ledger_case(root)
            preflight = run_preflight([source], ("100000", "50000", "5000"), root)
            confirm_cash_scope(preflight.run_dir, dict(preflight.recommended_cash_decisions))
            scan_accounts(preflight.run_dir)
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(encoding="utf-8-sig")
            )
            task = state["account_dictionary"]["tasks"][0]
            result_path = root / "词典结果.jsonl"
            result_path.write_text(
                json.dumps({
                    "task_id": task["task_id"], "account": task["account"],
                    "note_id": "NOTE-99",
                    "node_concepts": [],
                    "relations": [],
                }, ensure_ascii=False) + "\n",
                encoding="utf-8-sig",
            )

            result = import_dictionary_results(preflight.run_dir, result_path)

            self.assertEqual("AI 未完成", result["status"])
            self.assertIn(task["task_id"], result["missing_ids"])

    def test_company_note_does_not_authorize_agent_to_choose_a_path_item(self) -> None:
        # 公司说明不改变受限Agent边界，也不把已经完整解释的路径重新交给Agent选项目。
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = _write_ledger_case(root, account_name="其他应付款_设备款")
            preflight = run_preflight([source], ("100000", "50000", "5000"), root)
            confirm_cash_scope(preflight.run_dir, dict(preflight.recommended_cash_decisions))

            first = scan_accounts(preflight.run_dir)
            self.assertEqual("科目语义已齐备", first["status"])

            confirm_company_notes(
                preflight.run_dir,
                [{"note_id": "NOTE-01", "内容": "设备款实际为职工垫付报销", "涉及科目或词": ["设备款"]}],
            )
            second = scan_accounts(preflight.run_dir)

            self.assertEqual("科目语义已齐备", second["status"])
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(encoding="utf-8-sig")
            )
            self.assertEqual([], state["account_dictionary"]["tasks"])
            self.assertTrue(state.get("account_dictionary_completed", False))

    def test_company_note_context_cannot_bypass_restricted_agent_contract(self) -> None:
        # NOTE可作为节点关系判断的上下文，但Agent仍不得返回项目、分数或置信度。
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = _write_ledger_case(root)
            preflight = run_preflight([source], ("100000", "50000", "5000"), root)
            confirm_company_notes(
                preflight.run_dir,
                [{"note_id": "NOTE-01", "内容": "全新明细段XYZ是设备采购款", "涉及科目或词": ["全新明细段XYZ"]}],
            )
            confirm_cash_scope(preflight.run_dir, dict(preflight.recommended_cash_decisions))
            scan_accounts(preflight.run_dir)
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(encoding="utf-8-sig")
            )
            task = state["account_dictionary"]["tasks"][0]
            self.assertTrue(any("NOTE-01" in note for note in task.get("company_notes", ())))
            result_path = root / "词典结果.jsonl"
            result_path.write_text(
                json.dumps({
                    "task_id": task["task_id"], "account": task["account"],
                    "semantic": "设备采购对价", "item_id": "CFI-06",
                    "confidence": "high", "basis": "依据公司特殊规则：NOTE-01",
                    "standard_basis": (
                        "《企业会计准则第31号——现金流量表》第十三条："
                        "购建固定资产、无形资产和其他长期资产支付的现金（CFI-06）"
                    ),
                    "note_id": "NOTE-01",
                    "classification_facts": ["object:设备", "purpose:购建长期资产"],
                }, ensure_ascii=False) + "\n",
                encoding="utf-8-sig",
            )
            with self.assertRaisesRegex(ValueError, "不得返回项目、质量或分数"):
                import_dictionary_results(preflight.run_dir, result_path)

    def test_fixed_path_rules_keep_direction_specific_items(self) -> None:
        """同一完整路径的流入、流出项目必须由固定程序写入运行状态。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = _write_ledger_case(root, "其他应收款_日常往来")
            preflight = run_preflight([source], ("100000", "50000", "5000"), root)
            confirm_cash_scope(preflight.run_dir, dict(preflight.recommended_cash_decisions))
            scan = scan_accounts(preflight.run_dir)
            self.assertEqual("科目语义已齐备", scan["status"])
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(encoding="utf-8-sig")
            )
            entry = state["account_dictionary"]["valid_results"][0]
            self.assertEqual(["CFO-03"], entry["inflow_candidate_item_ids"])
            self.assertEqual(["CFO-07"], entry["outflow_candidate_item_ids"])
            self.assertNotIn("confidence", entry)

    def test_scan_accounts_does_not_treat_generic_fallback_as_full_path_judgment(self) -> None:
        """通用词典的泛化科目段不能替代完整路径语义确认。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = _write_ledger_case(root, "应交税费_应交增值税_进项税")
            preflight = run_preflight([source], ("100000", "50000", "5000"), root)
            confirm_cash_scope(preflight.run_dir, dict(preflight.recommended_cash_decisions))

            scan = scan_accounts(preflight.run_dir)

            self.assertEqual("科目语义已齐备", scan["status"])
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(encoding="utf-8-sig")
            )
            self.assertEqual([], state["account_dictionary"]["tasks"])
            result = state["account_dictionary"]["valid_results"][0]
            self.assertEqual("部分解释", result["status"])
            self.assertEqual([], result["candidate_item_ids"])

    def test_scan_accounts_ignores_a_separate_non_cash_voucher(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = _write_ledger_case(root, "应付账款_全新现金业务XYZ")
            workbook = load_workbook(source)
            try:
                journal = workbook["序时账"]
                journal.append(
                    [
                        "2026/1/2",
                        "记",
                        "2",
                        "计提折旧",
                        "5101",
                        "制造费用_全新非现金业务XYZ",
                        500,
                        None,
                        None,
                        "",
                    ]
                )
                journal.append(
                    [
                        "2026/1/2",
                        "记",
                        "2",
                        "计提折旧",
                        "1602",
                        "累计折旧_机器设备",
                        None,
                        500,
                        None,
                        "",
                    ]
                )
                workbook.save(source)
            finally:
                workbook.close()
            preflight = run_preflight(
                [source], ("100000", "50000", "5000"), root
            )
            confirm_cash_scope(
                preflight.run_dir, dict(preflight.recommended_cash_decisions)
            )

            scan = scan_accounts(preflight.run_dir)
            state = json.loads(
                (preflight.run_dir / "计算留痕数据" / "运行状态.json").read_text(
                    encoding="utf-8-sig"
                )
            )

            self.assertEqual("待科目语义确认", scan["status"])
            self.assertEqual(
                {"应付账款_全新现金业务XYZ"},
                {task["account"] for task in state["account_dictionary"]["tasks"]},
            )

    def test_scan_accounts_accepts_builtin_segment_with_decisive_item(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = _write_ledger_case(root, "应付账款_应付设备款_往来款")
            preflight = run_preflight([source], ("100000", "50000", "5000"), root)
            confirm_cash_scope(preflight.run_dir, dict(preflight.recommended_cash_decisions))

            scan = scan_accounts(preflight.run_dir)

            self.assertEqual("科目语义已齐备", scan["status"])
            self.assertEqual(0, scan["missing"])


def _write_ledger_case(root: Path, account_name: str = "应付账款_全新明细段XYZ") -> Path:
    """最小运行态夹具：一张序时账（含指定对方科目明细段）+ 现金余额资料。"""
    source = root / "最小夹具.xlsx"
    workbook = Workbook()
    journal = workbook.active
    journal.title = "序时账"
    journal.append(["日期", "凭证字", "凭证号", "摘要", "科目编码", "科目", "借方", "贷方", "流量金额", "现流项目"])
    journal.append(["2026/1/1", "记", "1", "支付设备款", "1002", "银行存款", None, 100000, None, "购建固定资产支付的现金"])
    journal.append(["2026/1/1", "记", "1", "支付设备款", "2202", account_name, 100000, None, None, "购建固定资产支付的现金"])
    balances = workbook.create_sheet("现金余额资料")
    balances.append(["项目", "金额"])
    balances.append(["期初现金及现金等价物余额", 0])
    balances.append(["汇率变动对现金及现金等价物的影响", 0])
    balances.append(["期末现金及现金等价物余额", 100000])
    workbook.save(source)
    workbook.close()
    return source


def test_preflight_accepts_explicit_paths(tmp_path, monkeypatch):
    """--paths 给定中文路径时不再弹窗（A1，Task 11）。"""
    from cashflow_direct.cli import main
    from tests.fixture_factory import write_end_to_end_case

    inputs = write_end_to_end_case(tmp_path)
    monkeypatch.setattr(
        "cashflow_direct.cli.choose_input_files",
        lambda: (_ for _ in ()).throw(AssertionError("不应弹窗")),
    )
    code = main(
        [
            "preflight",
            "--overall", "1000000", "--performance", "500000", "--trivial", "50000",
            "--paths", str(inputs[0]),
            "--output-parent", str(tmp_path / "输出"),
        ]
    )
    assert code == 0


def test_preflight_asks_statement_period_when_statement_has_no_date(tmp_path):
    """正表未列日期时预检停止，并同时给出序时账实际期间。"""
    import pytest
    from openpyxl import load_workbook
    from cashflow_direct.pipeline import run_preflight
    from tests.fixture_factory import write_end_to_end_case

    inputs = write_end_to_end_case(tmp_path, include_existing_statement=True)
    journal, statement = inputs
    workbook = load_workbook(statement)
    sheet = workbook.active
    for row in sheet.iter_rows():
        for cell in row:
            if cell.value == "2026-12-31":
                cell.value = None
    workbook.save(statement)

    with pytest.raises(ValueError, match="向用户确认现流表期间") as error:
        run_preflight(
            inputs,
            (1000000, 500000, 50000),
            tmp_path / "输出",
            statement_path=statement,
        )
    message = str(error.value)
    assert "序时账实际期间：2026-01-01 至 2026-01-02" in message

    result = run_preflight(
        inputs,
        (1000000, 500000, 50000),
        tmp_path / "输出2",
        statement_path=statement,
        statement_period_end="2026-11-30",
    )
    assert result.run_dir.exists()


def _write_blank_vat_and_base_case(root: Path) -> Path:
    path = root / "匿名低额税额与基础.xlsx"
    workbook = Workbook()
    detail = workbook.active
    detail.title = "序时账"
    detail.append(["日期", "凭证号", "摘要", "科目", "借方", "贷方", "流量金额", "现流项目"])
    detail.append(["2026-01-03", "记-3", "支付材料含税款", "1002 银行存款", None, 113, None, "购买商品、接受劳务支付的现金"])
    detail.append(["2026-01-03", "记-3", "支付材料款", "应付账款_材料供应商", 100, None, 100, "购买商品、接受劳务支付的现金"])
    detail.append(["2026-01-03", "记-3", "支付材料进项税", "应交税费_应交增值税_进项税额", 13, None, 13, "支付的各项税费"])
    balances = workbook.create_sheet("现金余额资料")
    balances.append(["项目", "金额"])
    balances.append(["期初现金及现金等价物余额", 113])
    balances.append(["期末现金及现金等价物余额", 0])
    balances.append(["汇率变动对现金及现金等价物的影响", 0])
    workbook.save(path)
    workbook.close()
    return path


def test_initial_low_fallback_settles_base_then_vat_follows_without_ai(tmp_path, monkeypatch) -> None:
    source = _write_blank_vat_and_base_case(tmp_path)
    preflight = run_preflight(
        [source], ("10000", "500", "200"), output_parent=tmp_path
    )
    confirm_cash_scope(preflight.run_dir, preflight.recommended_cash_decisions)
    mark_dictionary_complete(preflight.run_dir)

    def fake_classify(components, *_args, **_kwargs):
        result = []
        for comp in components:
            is_vat = any("进项税" in account for account in comp.counterpart_accounts)
            candidate = "CFO-06" if is_vat else "CFO-04"
            result.append(
                ClassificationDecision(
                    component_id=comp.component_id,
                    system_item_id=candidate,
                    system_item_name="支付的各项税费" if is_vat else "购买商品、接受劳务支付的现金",
                    normal_direction="outflow",
                    matched_rule_id="TEST",
                    reason="构造低额待兜底候选",
                    evidence_level="low",
                    resolved=False,
                    evidence_score=20,
                    candidate_item_ids=(candidate,),
                    summary_candidate_item_ids=(candidate,),
                    account_path_candidate_item_ids=(candidate,),
                    original_item_state="blank",
                    summary_quality=10,
                    account_path_quality=10,
                    candidate_status="available",
                )
            )
        return tuple(result)

    monkeypatch.setattr(pipeline_module, "classify_all", fake_classify)
    classified = run_classification(preflight.run_dir)

    state_path = preflight.run_dir / "计算留痕数据" / "运行状态.json"
    state = json.loads(state_path.read_text(encoding="utf-8-sig"))
    by_id = {item["component_id"]: item for item in state["decisions"]}
    vat = next(item for item in state["decisions"] if item["vat_relation_status"] == "unique")
    base = by_id[vat["vat_base_component_id"]]

    assert state["ai_tasks"] == []
    assert classified.status == "consistency_completed"
    assert base["resolved"] is True and base["decision_source"] == "system_low_amount_fallback"
    assert vat["resolved"] is True
    assert vat["decision_action"] == "vat_follow_base"
    assert vat["system_item_id"] == base["system_item_id"]


def test_last_m1_low_single_ai_without_valid_directional_vote_uses_fallback_and_finishes(
    tmp_path, monkeypatch
) -> None:
    source = tmp_path / "匿名单笔低额付款.xlsx"
    workbook = Workbook()
    detail = workbook.active
    detail.title = "序时账"
    detail.append(["日期", "凭证号", "摘要", "科目", "借方", "贷方"])
    detail.append(["2026-01-04", "记-4", "匿名杂项付款", "1002 银行存款", None, 20])
    detail.append(["2026-01-04", "记-4", "匿名杂项付款", "应付账款_供应商", 20, None])
    balances = workbook.create_sheet("现金余额资料")
    balances.append(["项目", "金额"])
    balances.append(["期初现金及现金等价物余额", 20])
    balances.append(["期末现金及现金等价物余额", 0])
    balances.append(["汇率变动对现金及现金等价物的影响", 0])
    workbook.save(source)
    workbook.close()
    preflight = run_preflight(
        [source], ("10000", "500", "10"), output_parent=tmp_path
    )
    confirm_cash_scope(preflight.run_dir, preflight.recommended_cash_decisions)
    mark_dictionary_complete(preflight.run_dir)

    def fake_classify(components, *_args, **_kwargs):
        return tuple(
            ClassificationDecision(
                component_id=comp.component_id,
                system_item_id="CFO-04",
                system_item_name="购买商品、接受劳务支付的现金",
                normal_direction="outflow",
                matched_rule_id="TEST",
                reason="构造M1低分空白原项目",
                evidence_level="low",
                resolved=False,
                evidence_score=20,
                candidate_item_ids=("CFO-04",),
                summary_candidate_item_ids=("CFO-04",),
                account_path_candidate_item_ids=("CFO-04",),
                original_item_state="blank",
                summary_quality=10,
                account_path_quality=10,
                candidate_status="available",
            )
            for comp in components
        )

    monkeypatch.setattr(pipeline_module, "classify_all", fake_classify)
    classified = run_classification(preflight.run_dir)
    state_path = preflight.run_dir / "计算留痕数据" / "运行状态.json"
    state = json.loads(state_path.read_text(encoding="utf-8-sig"))
    tasks = state["ai_tasks"]
    assert classified.status == "waiting_ai"
    assert len(tasks) == 1

    task = tasks[0]
    summary_text = task["context"].split("摘要原文：", 1)[1].split("；", 1)[0]
    path_text = task["context"].split("完整对方科目路径：", 1)[1].split("；", 1)[0]
    payload = {
        "task_id": task["task_id"],
        "component_id": task["component_id"],
        "summary": {
            "candidate_item_id": "CFO-04",
            "quality": "medium",
            "basis_text": summary_text,
            "classification_facts": ["action:payment"],
            "conflict": False,
        },
        "account_path": {
            "candidate_item_id": "CFO-04",
            "quality": "weak",
            "basis_text": path_text,
            "classification_facts": ["account:payable"],
            "conflict": False,
        },
        "sources_independent": True,
        "business_conflict": False,
        "direction_status": "incompatible",
        "reason": "AI仍认为收付方向不符",
        "alternative_item_ids": [],
        "note_ids": [],
        "review_round": "single",
        "reviewer_id": "anonymous-reviewer",
        "model_id": "anonymous-model",
        "reviewed_at": "2026-12-24T12:00:00+08:00",
        "prior_result_difference": "首轮复核",
    }
    result_path = tmp_path / "匿名AI低额复核结果.jsonl"
    result_path.write_text(
        json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8-sig"
    )

    imported = import_ai_results(preflight.run_dir, result_path)
    state = json.loads(state_path.read_text(encoding="utf-8-sig"))

    assert imported.status == "AI 已完成"
    assert imported.missing_count == 0
    assert state["stage"] == "consistency_completed"
    assert len(state["ai_tasks"]) == 1
    for decision in state["decisions"]:
        assert decision["resolved"] is True
        assert decision["decision_action"] == "automatic_fill"
        assert decision["decision_source"] == "system_low_amount_fallback"


if __name__ == "__main__":
    unittest.main()
