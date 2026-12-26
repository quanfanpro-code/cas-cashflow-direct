"""历史借方追查与 generic_settlement 语义值入口用例。

开关关闭仅停摘要推断词，科目词典识别始终启用，历史追查直接通过已有科目识别完成；
不引入历史摘要后备，不放宽非唯一、其他借方用途、余额或方向约束。
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from pathlib import Path

from openpyxl import Workbook

from cashflow_direct.account_dictionary import load_common_dictionary
from cashflow_direct.evidence import split_account_levels
from cashflow_direct.models import (
    CashflowComponent,
    ClassificationDecision,
    NormalizedEntry,
    SourceLocator,
)
from cashflow_direct.payable_trace import (
    _is_trace_target,
    trace_payable_payments,
)
from cashflow_direct.pipeline import (
    _summary_result_from_dict,
    _summary_result_to_dict,
    confirm_cash_scope,
    import_dictionary_results,
    import_summary_results,
    run_classification,
    run_preflight,
)
from cashflow_direct.summary_semantics import SummarySemanticResult, SummarySpan
from tests.fixture_factory import mark_dictionary_complete

PROJECT_ROOT = Path(__file__).resolve().parents[1]
THRESHOLDS = ("100000", "50000", "5000")
PERFORMANCE_CENT = 5_000_000
HEADERS = [
    "日期", "凭证字", "凭证号", "摘要", "科目编码", "科目",
    "借方", "贷方", "流量金额", "现流项目",
]
ORIG_CFO07 = "支付其他与经营活动有关的现金"
PAYMENT_ACCOUNT = "应付账款_华兴公司"
HISTORY_DEBIT_ACCOUNT = "固定资产_机器设备"
PAYMENT_SUMMARY = "支付往来款，对应记5"


def _write_ledger(path: Path, rows) -> Path:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "序时账"
    sheet.append(HEADERS)
    for row in rows:
        sheet.append(list(row))
    balance_sheet = workbook.create_sheet("现金余额资料")
    balance_sheet.append(["项目", "金额"])
    balance_sheet.append(["期初现金及现金等价物余额", 100000])
    balance_sheet.append(["汇率变动对现金及现金等价物的影响", 0])
    balance_sheet.append(["期末现金及现金等价物余额", 50000])
    workbook.save(path)
    workbook.close()
    return path


def _ledger_rows(history_debit_account: str = HISTORY_DEBIT_ACCOUNT, history_summary: str = "") -> list:
    return [
        ["2026/1/2", "记", "5", history_summary, "1601", history_debit_account, 50000, None, None, ""],
        ["2026/1/2", "记", "5", history_summary, "2202", PAYMENT_ACCOUNT, None, 50000, None, ""],
        ["2026/1/3", "记", "7", "购入专利", "1701", "无形资产_专利", 60000, None, None, ""],
        ["2026/1/3", "记", "7", "购入专利", "2202", "应付账款_另一公司", None, 60000, None, ""],
        ["2026/1/6", "记", "9", PAYMENT_SUMMARY, "1002", "银行存款", None, 50000, 50000, ORIG_CFO07],
        ["2026/1/6", "记", "9", PAYMENT_SUMMARY, "2202", PAYMENT_ACCOUNT, 50000, None, None, ""],
    ]


def _load_state(run_dir: Path) -> dict:
    return json.loads(
        (run_dir / "计算留痕数据" / "运行状态.json").read_text(encoding="utf-8-sig")
    )


def _trace_rows(run_dir: Path) -> list:
    path = run_dir / "计算留痕数据" / "往来款账内追查留痕.jsonl"
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8-sig").splitlines()
        if line.strip()
    ]


def _submit_dictionary_tasks(run_dir: Path, tmp_path: Path, concepts_by_account: dict) -> dict:
    state = _load_state(run_dir)
    dictionary = state["account_dictionary"]
    missing = set(dictionary["missing_ids"])
    records = []
    for task in dictionary["tasks"]:
        if task["task_id"] not in missing:
            continue
        spec = concepts_by_account.get(task["account"], {})
        records.append(
            {
                "task_id": task["task_id"],
                "account": task["account"],
                "node_concepts": spec.get("node_concepts", []),
                "relations": spec.get("relations", []),
            }
        )
    payload = tmp_path / f"科目语义结果_{len(list(tmp_path.glob('科目语义结果_*.jsonl')))}.jsonl"
    payload.write_text(
        "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in records),
        encoding="utf-8",
    )
    result = import_dictionary_results(run_dir, payload)
    assert result["status"] == "科目语义已导入", result
    assert result["error_count"] == 0, result
    return result


def _submit_payment_summary(run_dir: Path, tmp_path: Path) -> dict:
    state = _load_state(run_dir)
    records = []
    for task in state["summary_semantics"]["tasks"]:
        summary = task["summary"]
        assert summary == PAYMENT_SUMMARY
        action_start = summary.index("支付")
        object_start = summary.index("往来款")
        records.append(
            {
                "task_id": task["task_id"],
                "summary": summary,
                "outcome": "resolved",
                "spans": [
                    {
                        "slot": "cash_action",
                        "value": "outflow",
                        "text": summary[action_start : action_start + 2],
                        "start": action_start,
                        "end": action_start + 2,
                    },
                    {
                        "slot": "business_object",
                        "value": "generic_settlement",
                        "text": summary[object_start : object_start + 3],
                        "start": object_start,
                        "end": object_start + 3,
                    },
                ],
            }
        )
    payload = tmp_path / "摘要语义结果.jsonl"
    payload.write_text(
        "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in records),
        encoding="utf-8",
    )
    result = import_summary_results(run_dir, payload)
    assert result["status"] == "摘要语义已导入", result
    assert result["error_count"] == 0, result
    return result


def test_off_mode_real_flow_recognizes_history_account_and_traces_cfi06(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CAS_CASHFLOW_DICTIONARY_MATCHING", "off")
    source = _write_ledger(tmp_path / "序时账.xlsx", _ledger_rows())
    preflight = run_preflight([source], THRESHOLDS, tmp_path)
    confirm_cash_scope(preflight.run_dir, dict(preflight.recommended_cash_decisions))
    run_dir = preflight.run_dir

    first = run_classification(run_dir)
    assert first.status == "待科目语义确认"
    state = _load_state(run_dir)
    missing_accounts = {
        task["account"]
        for task in state["account_dictionary"]["tasks"]
        if task["task_id"] in state["account_dictionary"]["missing_ids"]
    }
    assert missing_accounts == {PAYMENT_ACCOUNT}
    assert HISTORY_DEBIT_ACCOUNT not in missing_accounts
    _submit_dictionary_tasks(run_dir, tmp_path, {})

    summary_stage = run_classification(run_dir)
    assert summary_stage.status == "待摘要语义确认"
    _submit_payment_summary(run_dir, tmp_path)

    done = run_classification(run_dir)
    assert done.status != "待科目语义确认"

    state = _load_state(run_dir)
    trace_records = _trace_rows(run_dir)
    assert len(trace_records) == 1
    assert trace_records[0]["结论"] == "明确匹配"
    assert trace_records[0]["历史业务项目"] == "CFI-06"
    assert trace_records[0]["历史证据质量"] == 45
    assert trace_records[0]["历史科目"] == PAYMENT_ACCOUNT
    assert trace_records[0]["历史凭证摘要"] == ""
    decision = state["decisions"][0]
    assert decision["account_path_candidate_item_ids"] == ["CFI-06"]
    assert decision["account_path_quality"] == 45
    assert state["classification_summary"]["cash_delta_cent"] == -5_000_000

    saved_results = state["summary_semantics"]["results"]
    generic_spans = [
        span for result in saved_results for span in result["spans"]
        if span["slot"] == "business_object"
    ]
    assert [(span["value"], span["text"]) for span in generic_spans] == [
        ("generic_settlement", "往来款")
    ]


def test_history_trace_works_when_dictionary_state_absent(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CAS_CASHFLOW_DICTIONARY_MATCHING", "off")
    source = _write_ledger(tmp_path / "序时账.xlsx", _ledger_rows())
    preflight = run_preflight([source], THRESHOLDS, tmp_path)
    confirm_cash_scope(preflight.run_dir, dict(preflight.recommended_cash_decisions))
    run_dir = preflight.run_dir
    mark_dictionary_complete(run_dir)
    state_path = run_dir / "计算留痕数据" / "运行状态.json"
    state = _load_state(run_dir)
    state.pop("account_dictionary", None)
    state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8-sig")

    assert run_classification(run_dir).status == "待摘要语义确认"
    _submit_payment_summary(run_dir, tmp_path)
    done = run_classification(run_dir)
    assert done.status not in ("待科目语义确认", "待摘要语义确认")

    assert _trace_rows(run_dir)[0]["历史业务项目"] == "CFI-06"
    assert _load_state(run_dir)["decisions"][0]["account_path_candidate_item_ids"] == ["CFI-06"]


def test_online_auto_resolution_does_not_add_history_tasks(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CAS_CASHFLOW_DICTIONARY_MATCHING", "on")
    source = _write_ledger(
        tmp_path / "序时账.xlsx",
        _ledger_rows(history_summary="购入生产设备"),
    )
    preflight = run_preflight([source], THRESHOLDS, tmp_path)
    confirm_cash_scope(preflight.run_dir, dict(preflight.recommended_cash_decisions))
    mark_dictionary_complete(preflight.run_dir)
    run_classification(preflight.run_dir)

    assert _trace_rows(preflight.run_dir)[0]["结论"] == "明确匹配"
    assert _trace_rows(preflight.run_dir)[0]["历史业务项目"] == "CFI-06"
    dictionary = _load_state(preflight.run_dir).get("account_dictionary", {})
    assert HISTORY_DEBIT_ACCOUNT not in {
        task.get("account") for task in dictionary.get("tasks", ())
    }


def test_summary_span_value_restored_and_target_matches_semantic_value() -> None:
    semantic = SummarySemanticResult(
        summary="偿还货款往来款",
        status="agent_complete",
        spans=(
            SummarySpan("cash_action", "偿还", 0, 2, "agent", "outflow"),
            SummarySpan("business_object", "货款往来款", 2, 7, "agent", "generic_settlement"),
        ),
        candidate_item_ids=("CFO-04",),
        quality=SimpleNamespace(value=25),
        reason="测试",
    )
    restored = _summary_result_from_dict(_summary_result_to_dict(semantic))
    assert restored.spans == semantic.spans
    assert [span.value for span in restored.spans] == ["outflow", "generic_settlement"]

    component = SimpleNamespace(cash_delta_cent=-6_000_000, summary=semantic.summary)
    decision = SimpleNamespace(original_item_state="unchanged", source_conflict=False, business_conflict=False)
    summary_semantics = {semantic.summary: restored}
    assert _is_trace_target(component, decision, summary_semantics, PERFORMANCE_CENT) is True

    specific_value_same_text = SummarySemanticResult(
        summary=semantic.summary,
        status="agent_complete",
        spans=(SummarySpan("business_object", "往来款", 2, 5, "agent", "long_asset"),),
        candidate_item_ids=(),
        quality=SimpleNamespace(value=10),
        reason="测试",
    )
    assert _is_trace_target(
        SimpleNamespace(cash_delta_cent=-6_000_000, summary=semantic.summary),
        decision,
        {semantic.summary: specific_value_same_text},
        PERFORMANCE_CENT,
    ) is False

    mixed_objects = SummarySemanticResult(
        summary=semantic.summary,
        status="agent_complete",
        spans=(
            SummarySpan("business_object", "往来款", 2, 5, "agent", "generic_settlement"),
            SummarySpan("business_object", "货款", 5, 7, "agent", "trade_goods"),
        ),
        candidate_item_ids=(),
        quality=SimpleNamespace(value=10),
        reason="测试",
    )
    assert _is_trace_target(
        SimpleNamespace(cash_delta_cent=-6_000_000, summary=semantic.summary),
        decision,
        {semantic.summary: mixed_objects},
        PERFORMANCE_CENT,
    ) is False


def _unit_entry(
    entry_id: str,
    voucher_no: str,
    voucher_date: str,
    account: str,
    debit: int = 0,
    credit: int = 0,
) -> NormalizedEntry:
    voucher_key = f"F1|序时账|记|{voucher_no}|{voucher_date}"
    return NormalizedEntry(
        entry_id=entry_id,
        source=SourceLocator("F1", "序时账", int(entry_id[1:]), int(entry_id[1:]), "A1:J1"),
        voucher_key=voucher_key,
        voucher_date=voucher_date,
        voucher_no=voucher_no,
        summary="",
        account_name=account,
        counterpart_name="",
        debit_cent=debit,
        credit_cent=credit,
        flow_amount_cent=0,
        original_flow_item="",
    )


def _unit_trace_inputs(entries):
    component = CashflowComponent(
        component_id="C1",
        voucher_key="PAY_VOUCHER",
        summary=PAYMENT_SUMMARY,
        cash_delta_cent=-5_000_000,
        counterpart_accounts=(PAYMENT_ACCOUNT,),
        voucher_date="2026/1/6",
        voucher_no="9",
    )
    decision = ClassificationDecision(
        component_id="C1",
        system_item_id="CFO-07",
        system_item_name=ORIG_CFO07,
        normal_direction="outflow",
        matched_rule_id="",
        reason="",
        evidence_level="",
    )
    semantics = {
        PAYMENT_SUMMARY: SummarySemanticResult(
            summary=PAYMENT_SUMMARY,
            status="agent_complete",
            spans=(SummarySpan("business_object", "往来款", 2, 5, "agent", "generic_settlement"),),
            candidate_item_ids=("CFO-07",),
            quality=SimpleNamespace(value=25),
            reason="测试",
        )
    }
    payment_voucher_entries = [
        _unit_entry("E90", "9", "2026/1/6", "银行存款", credit=5_000_000),
        _unit_entry("E91", "9", "2026/1/6", PAYMENT_ACCOUNT, debit=5_000_000),
    ]
    for row in payment_voucher_entries:
        object.__setattr__(row, "voucher_key", "PAY_VOUCHER")
    return (
        [component],
        [decision],
        [*entries, *payment_voucher_entries],
        semantics,
        SimpleNamespace(performance_cent=PERFORMANCE_CENT),
    )


def test_history_trace_preserves_non_unique_and_balance_and_reference_guards(monkeypatch) -> None:
    monkeypatch.setenv("CAS_CASHFLOW_DICTIONARY_MATCHING", "off")
    dictionary = load_common_dictionary(PROJECT_ROOT)
    history_credit = _unit_entry("E20", "5", "2026/1/2", PAYMENT_ACCOUNT, credit=5_000_000)
    history_debit = _unit_entry("E21", "5", "2026/1/2", HISTORY_DEBIT_ACCOUNT, debit=5_000_000)

    args = _unit_trace_inputs([history_debit, history_credit])
    outcome = trace_payable_payments(*args, dictionary)
    assert [(m.item_id, m.quality) for m in outcome.matches] == [("CFI-06", 45)]

    reused_voucher = [
        history_debit,
        history_credit,
        _unit_entry("E30", "5", "2026/1/4", HISTORY_DEBIT_ACCOUNT, debit=1_000_000),
        _unit_entry("E31", "5", "2026/1/4", PAYMENT_ACCOUNT, credit=1_000_000),
    ]
    assert trace_payable_payments(*_unit_trace_inputs(reused_voucher), dictionary).matches == ()

    balance_occupied = [
        history_debit,
        history_credit,
        _unit_entry("E61", "8", "2026/1/4", PAYMENT_ACCOUNT, debit=1_000_000),
    ]
    assert trace_payable_payments(*_unit_trace_inputs(balance_occupied), dictionary).matches == ()

    mixed_debits = [
        _unit_entry("E40", "5", "2026/1/2", HISTORY_DEBIT_ACCOUNT, debit=3_000_000),
        _unit_entry("E41", "5", "2026/1/2", "原材料_钢材", debit=4_000_000),
        history_credit,
    ]
    assert trace_payable_payments(*_unit_trace_inputs(mixed_debits), dictionary).matches == ()

    two_credits = [
        history_debit,
        history_credit,
        _unit_entry("E51", "5", "2026/1/2", "应付账款_另一公司", credit=2_000_000),
    ]
    assert trace_payable_payments(*_unit_trace_inputs(two_credits), dictionary).matches == ()

    no_reference_entries = _unit_trace_inputs([history_debit, history_credit])
    no_reference_component = CashflowComponent(
        component_id="C1",
        voucher_key="PAY_VOUCHER",
        summary="支付往来款",
        cash_delta_cent=-5_000_000,
        counterpart_accounts=(PAYMENT_ACCOUNT,),
        voucher_date="2026/1/6",
        voucher_no="9",
    )
    no_ref_semantics = {
        "支付往来款": SummarySemanticResult(
            summary="支付往来款",
            status="agent_complete",
            spans=(SummarySpan("business_object", "往来款", 2, 5, "agent", "generic_settlement"),),
            candidate_item_ids=("CFO-07",),
            quality=SimpleNamespace(value=25),
            reason="测试",
        )
    }
    assert (
        trace_payable_payments(
            [no_reference_component],
            no_reference_entries[1],
            no_reference_entries[2],
            no_ref_semantics,
            no_reference_entries[4],
            dictionary,
        ).matches
        == ()
    )
    assert split_account_levels(HISTORY_DEBIT_ACCOUNT) == ("固定资产", "机器设备")
