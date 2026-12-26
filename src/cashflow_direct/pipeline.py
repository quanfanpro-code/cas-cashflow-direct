from __future__ import annotations

import hashlib
import json
import sqlite3
import re
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from time import sleep

from openpyxl import load_workbook
from openpyxl.utils.cell import column_index_from_string

from cashflow_direct.account_mapping import (
    AccountMappingRecord,
    build_account_mappings,
    load_standard_accounts,
    resolve_account_mappings,
    standardize_entries,
)
from cashflow_direct.account_dictionary import (
    AccountDictionary,
    AccountNodeConcept,
    AccountPathContradiction,
    AccountPathRelation,
    AccountPathSemanticResult,
    AccountPathSlot,
    AccountSemanticEntry,
    analyze_account_path,
    build_account_agent_task,
    load_account_semantic_rules,
    load_common_dictionary,
    merge_account_agent_concepts,
    merge_dictionaries,
    split_account_levels,
)
from cashflow_direct.ai_review import (
    build_blind_ai_tasks,
    company_note_applies,
    company_note_is_active,
    chunk_ai_tasks,
    explain_structured_ai_failure,
    merge_structured_ai_results,
    resolve_structured_ai_results,
    review_text_pattern as _review_text_pattern,
    structured_ai_result_from_mapping,
    validate_basis_text,
    write_ai_tasks_jsonl,
)
from cashflow_direct.blank_original_fallback import apply_blank_original_fallback
from cashflow_direct.classification import (
    classify_all,
    load_rule_pack,
    route_classification_decisions,
)
from cashflow_direct.component_structure_ai import (
    StructureAIResult,
    StructureAITask,
    build_structure_ai_tasks,
    explain_structure_ai_failure,
    resolve_structure_ai_request,
    validate_structure_ai_results,
)
from cashflow_direct.components import (
    CashScope,
    ComponentSourceAllocation,
    InternalTransferLeg,
    account_key_for_entry,
    build_cashflow_components,
    compute_rough_reconciliation,
    confirm_cash_scope as make_cash_scope,
    discover_cash_scope,
    find_cash_row_cleanup_requests,
    flow_direction_source,
)
from cashflow_direct.consistency import (
    apply_consistency_forced_checks,
    find_consistency_groups,
)
from cashflow_direct.decision_policy import (
    DEFAULT_AUTOMATIC_CHANGE_SCORE,
    EvidenceQuality,
    materiality_level,
    validate_automatic_change_threshold,
)
from cashflow_direct.duplicates import assign_duplicate_items, find_suspected_duplicates
from cashflow_direct.documented_reversals import apply_documented_reversals
from cashflow_direct.differences import build_original_auto_differences
from cashflow_direct.excel_recalculation import recalculate_workbook_with_excel
from cashflow_direct.exclusion_policy import authorize_exclusion
from cashflow_direct.intake import register_inputs, validate_materiality
from cashflow_direct.models import (
    CashflowComponent,
    ClassificationDecision,
    AITask,
    MaterialityAmounts,
    NormalizedEntry,
    EvidenceProfile,
    SourceLocator,
    UnresolvedDecision,
)
from cashflow_direct.materiality import (
    build_low_amount_fallback_batches,
    partition_review_batches,
)
from cashflow_direct.money import stable_id, statement_amount_cent, yuan_to_cent
from cashflow_direct.rule_registry import default_rule_registry
from cashflow_direct.normalization import (
    infer_evidence_profile,
    normalize_dataset,
    subtotal_exclusion_warning,
)
from cashflow_direct.evidence import RuleScore
from cashflow_direct.payable_trace import trace_payable_payments
from cashflow_direct.semantic_mapping import (
    DatasetMapping,
    MappingQuestion,
    infer_dataset_mappings,
)
from cashflow_direct.statement import (
    ExistingStatementResult,
    aggregate_statement,
    build_statement_layers,
    compare_statement,
    detect_statement_sheets,
    internal_transfer_statement_adjustments,
    parse_existing_statement,
    read_non_statement_cash_balances,
    reconcile_cash,
    split_out_of_period,
    statement_period_end as extract_statement_period_end,
)
from cashflow_direct.state_integrity import (
    assert_ai_batch_manifest_consistent,
    assert_decision_store_consistent,
)
from cashflow_direct.versions import AI_REVIEW_ROUND_PROTOCOL_VERSION
from cashflow_direct.互盲执行证明 import verify_blind_execution
from cashflow_direct.summary_semantics import (
    SummarySemanticResult,
    SummarySpan,
    analyze_summary,
    build_summary_agent_task,
    load_summary_rules,
    merge_summary_agent_slots,
    validate_summary_batch,
)
from cashflow_direct.trace_output import build_trace_rows
from cashflow_direct.storage import RunStore
from cashflow_direct.validation import (
    validate_classification,
    validate_final_readiness,
    validate_final_output,
    validate_input_hashes,
    validate_statement,
)
from cashflow_direct.versions import assert_current_versions, current_versions
from cashflow_direct.vat_companion import (
    apply_vat_companion_relations,
    build_vat_companion_relations,
)


_PIPELINE_RULES = default_rule_registry()
_AI_PENDING_ACTIONS = _PIPELINE_RULES.action_group("ai_pending")
_BLIND_MULTI_REVIEW_ACTIONS = _PIPELINE_RULES.action_group("blind_multi_review")
from cashflow_direct.workbook_output import WorkbookModel, build_output_workbook
from cashflow_direct.workbook_structure import open_workbook_robust, scan_workbook


def _dictionary_display_result(
    confirmed: Mapping[str, Mapping[str, object]],
    standard_path: str,
    raw_path: str,
) -> Mapping[str, object]:
    """科目语义工作表按已确认的完整路径取值，不用末级短名串行。"""
    return confirmed.get(standard_path) or confirmed.get(raw_path) or {}


PROJECT_ROOT = Path(__file__).resolve().parents[2]
TRACE_DIR_NAME = "计算留痕数据"
STATE_FILE_NAME = "运行状态.json"
DB_FILE_NAME = "计算留痕.sqlite3"
# A4 输出中文化：人类可读列一律中文大白话（技术英文值只进隐藏技术列）
_EVIDENCE_TIER_TEXT = {"high": "高", "medium": "中", "low": "低"}
_ANOMALY_TEXT = {
    "internal_transfer": "内部划转",
    "non_cash": "非现金事项",
    "accrual_with_cash_leg": "权责发生制事项（含现金腿）",
    "netting_suspect": "疑似净额结算",
    "voucher_unbalanced": "凭证借贷不平衡",
    "unallocated_cash": "现金未分配",
    "cash_allocation_mismatch": "现金分配不符",
}
_DECISION_SOURCE_TEXT = {
    "system": "系统规则",
    "ai_agreement": "AI复核一致",
    "ai_adjudication": "AI裁决",
    "ai_conflict": "AI仍有分歧",
    "consistency_review": "一致性复核",
    "consistency_adjudication": "一致性裁决",
    "manual": "人工确认",
}
@dataclass(frozen=True, slots=True)
class PreflightResult:
    run_id: str
    run_dir: Path
    status: str
    recommended_cash_decisions: dict[str, str]
    mapping_question_count: int
    source_entry_count: int


@dataclass(frozen=True, slots=True)
class StageResult:
    run_id: str
    run_dir: Path
    stage: str
    status: str
    next_action: str


@dataclass(frozen=True, slots=True)
class ClassificationStageResult:
    run_id: str
    run_dir: Path
    component_count: int
    component_hash: str
    source_entry_count: int
    cash_delta_cent: int
    ai_tasks_missing: int
    status: str


@dataclass(frozen=True, slots=True)
class AIStageResult:
    run_id: str
    run_dir: Path
    valid_count: int
    missing_count: int
    status: str
    errors: tuple[dict[str, object], ...] = ()
    invalid_ids: tuple[str, ...] = ()
    active_batch_files: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class FinalizeResult:
    run_id: str
    run_dir: Path
    workbook_path: Path
    overall_status: str


def _trace_dir(run_dir: Path) -> Path:
    return Path(run_dir) / TRACE_DIR_NAME


def _state_path(run_dir: Path) -> Path:
    return _trace_dir(run_dir) / STATE_FILE_NAME


def _store(run_dir: Path) -> RunStore:
    return RunStore(_trace_dir(run_dir) / DB_FILE_NAME)


def _load_state(run_dir: Path) -> dict[str, object]:
    path = _state_path(run_dir)
    if not path.is_file():
        raise RuntimeError("未找到运行状态，请先执行资料预检")
    with path.open("r", encoding="utf-8-sig") as source:
        state = json.load(source)
    assert_current_versions(state.get("versions"), PROJECT_ROOT)
    _check_structure_store(run_dir, state)
    return state


_STRUCTURE_STATE_KEYS = ("component_structure_plans", "component_structure_requests",
                         "component_structure_plan_selections", "component_structure_agent_plans",
                         "component_structure_agent_basis")


def _check_structure_store(run_dir: Path, state: Mapping[str, object]) -> None:
    database = _store(run_dir).path
    if not database.is_file():
        return
    with closing(sqlite3.connect(database)) as connection:
        row = connection.execute("SELECT payload_json FROM structure_control WHERE record_id='current'").fetchone()
        plans = {str(key): json.loads(payload) for key, payload in connection.execute(
            "SELECT record_id, payload_json FROM component_structure")}
    if row is not None:
        expected = json.loads(row[0])
        actual = {key: state.get(key) for key in _STRUCTURE_STATE_KEYS}
        # 结构待办单独允许原请求核对恢复，其余结构方案与已确认记录仍须严格一致
        other_mismatch = any(
            expected.get(key) != actual.get(key)
            for key in _STRUCTURE_STATE_KEYS
            if key != "component_structure_requests"
        )
        if other_mismatch or plans != {p["voucher_key"]: p for p in state.get("component_structure_plans", ())}:
            raise RuntimeError("业务组成状态与计算留痕不一致，请恢复完整运行状态")


def _replace_with_windows_retry(source: Path, target: Path) -> Path:
    for attempt in range(10):
        try:
            return source.replace(target)
        except PermissionError:
            if attempt == 9:
                raise
            sleep(min(0.05 * (2**attempt), 2.0))
    raise AssertionError("文件替换重试次数计算错误")


def _save_state(run_dir: Path, state: Mapping[str, object]) -> None:
    target = _state_path(run_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(".json.tmp")
    with temporary.open("w", encoding="utf-8-sig", newline="\n") as output:
        output.write(json.dumps(state, ensure_ascii=False, separators=(",", ":")))
    if "component_structure_plans" in state:
        with _store(run_dir).stage("component_structure") as connection:
            connection.execute("DELETE FROM component_structure")
            connection.executemany("INSERT INTO component_structure VALUES (?, ?)", (
                (item["voucher_key"], json.dumps(item, ensure_ascii=False))
                for item in state["component_structure_plans"]
            ))
            connection.execute("INSERT OR REPLACE INTO structure_control VALUES ('current', ?)",
                (json.dumps({key: state.get(key) for key in _STRUCTURE_STATE_KEYS}, ensure_ascii=False),))
    _replace_with_windows_retry(temporary, target)


def _write_trace_jsonl(run_dir: Path, filename: str, records: Sequence[object]) -> None:
    target = _trace_dir(run_dir) / filename
    with target.open("w", encoding="utf-8-sig", newline="\n") as output:
        for record in records:
            payload = asdict(record) if hasattr(record, "__dataclass_fields__") else record
            output.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")


def _write_trace_json(run_dir: Path, filename: str, payload: object) -> None:
    target = _trace_dir(run_dir) / filename
    temporary = target.with_suffix(f"{target.suffix}.tmp")
    with temporary.open("w", encoding="utf-8-sig", newline="\n") as output:
        json.dump(payload, output, ensure_ascii=False, indent=2)
    _replace_with_windows_retry(temporary, target)


_STRUCTURE_TRACE_NAMES = ("业务组成待确认.jsonl", "业务组成Agent分析请求.jsonl")
_STRUCTURE_CRITICAL_FIELDS = ("candidate_plans", "candidate_entry_id_combinations", "source_entries", "materiality_level")
_CASH_BALANCE_ITEMS = (("opening_cent", "期初现金及现金等价物余额"), ("closing_cent", "期末现金及现金等价物余额"), ("fx_cent", "汇率影响"))


def _confirmed_structure_vouchers(state: Mapping[str, object]) -> set[str]:
    confirmed: set[str] = set()
    for key in ("component_structure_plan_selections", "component_structure_selections", "component_structure_agent_plans"):
        values = state.get(key)
        if isinstance(values, Mapping):
            for k, v in values.items():
                if v is None or (isinstance(v, str) and not v.strip()):
                    continue
                if isinstance(v, (Mapping, list, tuple)) and not v:
                    continue
                # Agent自拟方案须含非空业务组或已核验内部划转现金行，防止伪造空确认绕过门禁
                if key == "component_structure_agent_plans" and (
                    not isinstance(v, Mapping)
                    or not (
                        isinstance(v.get("business_groups"), (list, tuple)) and v["business_groups"]
                        or isinstance(v.get("internal_transfer_entry_ids"), (list, tuple))
                        and v["internal_transfer_entry_ids"]
                    )
                ):
                    continue
                confirmed.add(str(k))
    return confirmed


def _combo_keys(values: object) -> list[tuple[str, ...]]:
    if not isinstance(values, (list, tuple)):
        return []
    return [tuple(str(x) for x in item) for item in values if isinstance(item, (list, tuple))]


def _plan_id_list(values: object) -> list[str]:
    if not isinstance(values, (list, tuple)):
        return []
    return [str(p.get("plan_id", "")) for p in values if isinstance(p, Mapping)]


def _structure_sources(run_dir: Path | None, state: Mapping[str, object]) -> tuple[dict[str, dict[str, object]], set[str]]:
    original: dict[str, dict[str, object]] = {}
    if run_dir is not None:
        for name in _STRUCTURE_TRACE_NAMES:
            path = _trace_dir(run_dir) / name
            if not path.is_file():
                continue
            for _, rec in _read_jsonl_records(path)[0]:
                voucher = str(rec.get("voucher_key", "")).strip()
                if voucher:
                    original[voucher] = {**original.get(voucher, {}), **rec}
    plans = state.get("component_structure_plans")
    plan_vouchers = {
        str(p.get("voucher_key"))
        for p in (plans if isinstance(plans, (list, tuple)) else ())
        if isinstance(p, Mapping) and p.get("voucher_key") and (p.get("unresolved_entry_ids") or p.get("pending_cash_shares"))
    }
    return original, plan_vouchers


def _structure_request_audit(run_dir: Path | None, state: Mapping[str, object]) -> dict[str, object]:
    original, plan_vouchers = _structure_sources(run_dir, state)
    confirmed_keys = _confirmed_structure_vouchers(state)
    raw_requests = state.get("component_structure_requests")
    actual_list = list(raw_requests) if isinstance(raw_requests, (list, tuple)) else []
    actual_by_voucher: dict[str, dict[str, object]] = {}
    malformed = 0
    for item in actual_list:
        if isinstance(item, Mapping) and str(item.get("voucher_key", "")).strip():
            actual_by_voucher[str(item["voucher_key"])] = dict(item)
        else:
            malformed += 1
    expected = (set(original) | plan_vouchers) - confirmed_keys
    if not original:
        # 无结构原始留痕时以未确认待办为准，避免旧运行待办被当作计划外项丢弃
        expected |= set(actual_by_voucher) - confirmed_keys
    missing = sorted(expected - set(actual_by_voucher))
    unrecoverable = sorted(v for v in missing if v not in original)
    incomplete: list[str] = []
    for voucher, item in actual_by_voucher.items():
        orig = original.get(voucher)
        if orig is None:
            continue
        missing_fields = any(k not in item for k in orig)
        emptied = any(orig.get(k) and not item.get(k) for k in _STRUCTURE_CRITICAL_FIELDS)
        changed = any(orig.get(k) and item.get(k) != orig.get(k) for k in ("source_entries", "materiality_level"))
        plan_mismatch = bool(orig.get("candidate_plans")) and _plan_id_list(item.get("candidate_plans")) != _plan_id_list(orig["candidate_plans"])
        combo_mismatch = bool(orig.get("candidate_entry_id_combinations")) and _combo_keys(item.get("candidate_entry_id_combinations")) != _combo_keys(orig["candidate_entry_id_combinations"])
        if missing_fields or emptied or changed or plan_mismatch or combo_mismatch:
            incomplete.append(voucher)
    unexpected = sorted(set(actual_by_voucher) - expected) if original else []
    confirmed_left = sorted(set(actual_by_voucher) & confirmed_keys)
    todo_vouchers = sorted(expected | (set(actual_by_voucher) - confirmed_keys))
    tampered = bool(missing or incomplete or unexpected or confirmed_left or malformed)
    return {
        "tampered": tampered,
        "original": original,
        "expected": expected,
        "actual_by_voucher": actual_by_voucher,
        "todo_vouchers": todo_vouchers,
        "missing": missing,
        "unrecoverable": unrecoverable,
        "incomplete": sorted(incomplete),
        "unexpected": unexpected,
        "confirmed_left": confirmed_left,
        "malformed": malformed,
    }


def _structure_recovery_hint() -> str:
    return (
        "恢复来源：计算留痕数据/业务组成待确认.jsonl 与 计算留痕数据/业务组成Agent分析请求.jsonl（必要时核对原 SQLite structure_control 快照）。"
        "恢复办法：执行 confirm-components 确认前程序会按原请求补齐未确认项缺失字段且保留合法已确认结果，或从上述原留痕恢复完整待办后再确认；禁止清空或少补待办后直接出表"
    )


def _structure_tamper_message(audit: Mapping[str, object]) -> str:
    parts: list[str] = []
    if audit["missing"]:
        parts.append(f"待办被清空或少补，缺少凭证：{'、'.join(str(v) for v in audit['missing'][:10])}（共{len(audit['missing'])}项）")
    if audit["incomplete"]:
        parts.append(f"待办字段残缺或候选被改，凭证：{'、'.join(str(v) for v in audit['incomplete'][:10])}（共{len(audit['incomplete'])}项）")
    if audit["unexpected"] or audit["confirmed_left"]:
        extra = sorted({*(str(v) for v in audit["unexpected"]), *(str(v) for v in audit["confirmed_left"])})
        parts.append(f"混入已确认或未知待办凭证：{'、'.join(extra[:10])}")
    if audit["malformed"]:
        parts.append(f"存在{audit['malformed']}条格式异常待办")
    detail = "；".join(parts) or "结构待办与原始请求不一致"
    if audit["unrecoverable"]:
        return f"业务组成结构待办异常且部分原请求留痕缺失：{detail}；无法自动恢复的凭证为 {'、'.join(str(v) for v in audit['unrecoverable'][:10])}。{_structure_recovery_hint()}，或从运行备份恢复完整 运行状态.json 后重试"
    return f"业务组成结构待办被改动或不完整：{detail}。{_structure_recovery_hint()}"


def _reconcile_structure_requests(run_dir: Path, state: Mapping[str, object]) -> list[dict[str, object]]:
    audit = _structure_request_audit(run_dir, state)
    original = audit["original"]
    actual_by_voucher = audit["actual_by_voucher"]
    expected = audit["expected"]
    ordered: list[str] = []
    for voucher in [*actual_by_voucher, *original, *sorted(expected)]:
        if voucher in expected and voucher not in ordered:
            ordered.append(voucher)
    reconciled: list[dict[str, object]] = []
    raw_entries = state.get("entries")
    entries = raw_entries if isinstance(raw_entries, list) else []
    for voucher in ordered:
        orig = original.get(voucher)
        actual = actual_by_voucher.get(voucher)
        if orig is None and actual is None:
            continue
        merged = dict(actual or {})
        for key, value in (orig or {}).items():
            if key not in merged or (key in _STRUCTURE_CRITICAL_FIELDS and value and not merged.get(key)):
                merged[key] = value
        if orig and orig.get("candidate_plans") and _plan_id_list(merged.get("candidate_plans")) != _plan_id_list(orig["candidate_plans"]):
            merged["candidate_plans"] = orig["candidate_plans"]
        if orig and orig.get("candidate_entry_id_combinations") and _combo_keys(merged.get("candidate_entry_id_combinations")) != _combo_keys(orig["candidate_entry_id_combinations"]):
            merged["candidate_entry_id_combinations"] = orig["candidate_entry_id_combinations"]
        for key in ("source_entries", "materiality_level"):
            if orig and orig.get(key) and merged.get(key) != orig[key]:
                merged[key] = orig[key]
        if "materiality_level" not in merged and "materiality" in state:
            exposure = merged.get("exposure_cent") or merged.get("cash_delta_cent") or 0
            merged["materiality_level"] = materiality_level(int(exposure), _materiality_from_state(state)).value
        if "source_entries" not in merged and entries:
            merged["source_entries"] = [dict(e) for e in entries if isinstance(e, Mapping) and e.get("voucher_key") == voucher]
        merged["voucher_key"] = voucher
        reconciled.append(merged)
    return reconciled


def _task_round_from_context(context: str) -> str:
    for slot in ("A", "B", "C"):
        if f"；独立复核{slot}：" in context:
            return slot
    return "single"


def _missing_cash_labels(state: Mapping[str, object]) -> list[str]:
    raw_balances = state.get("cash_balances")
    balances = raw_balances if isinstance(raw_balances, Mapping) else {}
    return [label for key, label in _CASH_BALANCE_ITEMS if balances.get(key) is None]


def _mapping_short_info(state: Mapping[str, object]) -> tuple[list[dict[str, str]], dict[str, str]]:
    statement_keys = {
        f"{c.get('file_id')}:statement:{c.get('sheet')}"
        for c in (state.get("statement_candidates") or ())
        if isinstance(c, Mapping)
    }
    items: list[dict[str, str]] = []
    example: dict[str, str] = {}
    for q in state.get("mapping_questions", ()) or ():
        if not isinstance(q, Mapping):
            continue
        kind = str(q.get("kind", "") or "")
        fid = str(q.get("file_id", ""))
        sheet = str(q.get("sheet", ""))
        if kind == "dataset":
            key, value_hint, example_val = f"{fid}:dataset:{sheet}", "use 或 ignore", "use"
        elif kind == "statement" or str(q.get("role", "")) == "statement_sheet":
            key = f"{fid}:statement:{sheet}"
            if key not in statement_keys:
                continue
            value_hint, example_val = "use 或 ignore", "use"
        else:
            key, value_hint, example_val = f"{fid}:{sheet}:{q.get('role', '')}", "列字母如 E", str(q.get("recommended", "") or "")
        items.append({"decision_key": key, "file": str(q.get("file", "")), "sheet": sheet, "value": value_hint})
        if example_val:
            example[key] = example_val
    return items, example


def _voucher_full_cash_net_cent(
    entries: Sequence[NormalizedEntry],
    scope: CashScope | None,
    voucher_key: str,
) -> int:
    if scope is None:
        return 0
    return sum(
        e.debit_cent - e.credit_cent
        for e in entries
        if e.voucher_key == voucher_key and e.account_name and account_key_for_entry(e) in scope.included_keys
    )


def build_short_progress(state: Mapping[str, object], run_dir: Path | None = None) -> dict[str, object]:
    """短状态与导入、出表回执共用的真实进度和下一步汇总。"""
    summary: dict[str, object] = {}
    classification = state.get("classification_summary")
    if isinstance(classification, Mapping):
        summary["classification_status"] = classification.get("status", "")
        summary["ai_tasks_missing"] = classification.get("ai_tasks_missing", 0)
    validation = state.get("structured_ai_validation")
    validation_map = validation if isinstance(validation, Mapping) else {}
    if validation_map.get("status"):
        summary["ai_status"] = validation_map.get("status")
    manifest = state.get("ai_batch_manifest")
    manifest_map = manifest if isinstance(manifest, Mapping) else {}
    if manifest_map:
        summary["active_batch_files"] = list(manifest_map.get("active_files", ()))
        summary["active_batch_id"] = manifest_map.get("batch_id", "")
        summary["active_review_rounds"] = sorted({
            str(item.get("round", "")) for item in manifest_map.get("batches", ())
            if isinstance(item, Mapping)
        })
        summary["deferred_task_count"] = len(manifest_map.get("deferred_task_ids", ()))
    if run_dir is not None:
        try:
            assert_ai_batch_manifest_consistent(Path(run_dir), state)
        except RuntimeError as exc:
            summary["ai_batch_error"] = str(exc)

    raw_decisions = state.get("decisions")
    decisions = [d for d in raw_decisions if isinstance(d, Mapping)] if isinstance(raw_decisions, (list, tuple)) else []
    business_auto = business_manual = business_pending_ai = business_pending_human = 0
    for item in decisions:
        if str(item.get("candidate_status", "")) == "structure_pending":
            continue
        resolved = bool(item.get("resolved")) or bool(item.get("excluded"))
        if resolved:
            if str(item.get("decision_source", "")) == "manual":
                business_manual += 1
            else:
                business_auto += 1
        elif str(item.get("decision_action", "")) in _AI_PENDING_ACTIONS:
            business_pending_ai += 1
        else:
            business_pending_human += 1
    summary.update({
        "business_count": len(decisions),
        "business_auto": business_auto,
        "business_manual": business_manual,
        "business_pending_ai": business_pending_ai,
        "business_pending_human": business_pending_human,
    })

    raw_tasks = state.get("ai_tasks")
    tasks = [t for t in raw_tasks if isinstance(t, Mapping)] if isinstance(raw_tasks, (list, tuple)) else []
    task_order: list[str] = []
    task_context: dict[str, str] = {}
    for item in tasks:
        tid = str(item.get("task_id", "")).strip()
        if tid and tid not in task_context:
            task_order.append(tid)
            task_context[tid] = str(item.get("context", ""))
    known_ids = set(task_order)
    valid_ids = {str(v.get("task_id")) for v in validation_map.get("valid_results", ()) if isinstance(v, Mapping) and v.get("task_id")}
    terminal_ids = {str(v) for v in state.get("ai_terminal_failure_ids", ())} | {str(v) for v in validation_map.get("terminal_failure_ids", ())}
    unverified_ids = {str(v) for v in state.get("ai_unverified_task_ids", ())} | {str(v) for v in validation_map.get("unverified_ids", ())}
    pending_unverified_ids = {str(v) for v in state.get("ai_unverified_pending_task_ids", ())} - valid_ids - terminal_ids
    if known_ids:
        valid_count = len(valid_ids & known_ids)
        terminal_count = len((terminal_ids - valid_ids) & known_ids)
        unverified_count = len((unverified_ids - valid_ids - terminal_ids) & known_ids) + len(pending_unverified_ids & known_ids)
    else:
        valid_count = len(valid_ids)
        terminal_count = len(terminal_ids - valid_ids)
        unverified_count = len(unverified_ids - valid_ids - terminal_ids) + len(pending_unverified_ids)
    closed_ids = valid_ids | terminal_ids | unverified_ids
    if "task_ids" in manifest_map:
        active_ids = {str(v) for v in manifest_map.get("task_ids", ())}
        pool = [tid for tid in task_order if tid in active_ids] if task_order else sorted(active_ids)
    else:
        pending_ids = [tid for tid in task_order if tid not in closed_ids]
        blind_labels = {_task_round_from_context(task_context[tid]) for tid in pending_ids} & {"A", "B", "C"}
        active_blind = min(blind_labels, key={"A": 1, "B": 2, "C": 3}.__getitem__) if blind_labels else ""
        pool = [tid for tid in pending_ids if _task_round_from_context(task_context[tid]) not in {"A", "B", "C"} or _task_round_from_context(task_context[tid]) == active_blind]
    ai_todo_ids = [tid for tid in pool if tid not in closed_ids]
    all_todo_ids = [tid for tid in task_order if tid not in closed_ids] if task_order else ai_todo_ids
    summary.update({
        "ai_task_count": len(task_order),
        "ai_valid_count": valid_count,
        "ai_terminal_failure_count": terminal_count,
        "ai_unverified_count": unverified_count,
        "ai_todo_count": len(all_todo_ids),
        "ai_active_todo_count": len(ai_todo_ids),
    })

    stage = str(state.get("stage", ""))
    if stage == "waiting_dictionary" and isinstance(state.get("account_dictionary"), Mapping):
        pending_task_ids = [str(v) for v in state["account_dictionary"].get("missing_ids", ())]
    elif stage in {"waiting_summary_semantics", "summary_semantics_completed"} and isinstance(state.get("summary_semantics"), Mapping):
        pending_task_ids = [str(v) for v in state["summary_semantics"].get("missing_ids", ())]
    elif stage == "waiting_component_structure_ai" and isinstance(state.get("component_structure_ai_validation"), Mapping):
        pending_task_ids = [str(v) for v in state["component_structure_ai_validation"].get("missing_ids", ())]
    elif task_order or "task_ids" in manifest_map:
        pending_task_ids = ai_todo_ids
    else:
        pending_task_ids = [str(v) for v in validation_map.get("missing_ids", ()) if str(v) not in closed_ids]
    summary["pending_task_ids"] = pending_task_ids
    if state.get("context_mode"):
        summary["context_mode"] = state["context_mode"]

    audit = _structure_request_audit(run_dir, state)
    summary["structure_todo_count"] = len(audit["todo_vouchers"])
    summary["structure_missing_count"] = len(audit["missing"])
    if audit["tampered"]:
        summary["structure_tampered"] = True
        summary["structure_integrity"] = _structure_tamper_message(audit)
        summary["structure_recovery_source"] = "计算留痕数据/业务组成待确认.jsonl；计算留痕数据/业务组成Agent分析请求.jsonl"

    structure_todos: list[dict[str, object]] = []
    if audit["todo_vouchers"]:
        scope_obj = _scope_from_dict(state["cash_scope"]) if isinstance(state.get("cash_scope"), Mapping) else None
        raw_entries = state.get("entries") if isinstance(state.get("entries"), (list, tuple)) else ()
        net_by_voucher: dict[str, int] = {}
        todo_slice = audit["todo_vouchers"][:20]
        target_vs = {str(vk) for vk in todo_slice}
        if scope_obj is not None and raw_entries:
            for item in raw_entries:
                if not isinstance(item, Mapping) or str(item.get("voucher_key", "")) not in target_vs:
                    continue
                e = _entry_from_dict(item)
                if account_key_for_entry(e) in scope_obj.included_keys:
                    net_by_voucher[e.voucher_key] = net_by_voucher.get(e.voucher_key, 0) + (e.debit_cent - e.credit_cent)
        plan_by_v = {
            str(pl.get("voucher_key")): pl
            for pl in (state.get("component_structure_plans") or ())
            if isinstance(pl, Mapping)
        }
        actual_by_v = audit["actual_by_voucher"]
        for vk in todo_slice:
            pl = plan_by_v.get(str(vk), {})
            group_sums = [
                sum(int(s.get("amount_cent", 0)) for s in g.get("cash_shares", ()) if isinstance(s, Mapping))
                for g in pl.get("business_groups", ())
                if isinstance(g, Mapping)
            ]
            pending_amt = (
                sum(int(s.get("amount_cent", 0)) for s in pl.get("pending_cash_shares", ()) if isinstance(s, Mapping))
                if pl
                else int((actual_by_v.get(vk) or {}).get("cash_delta_cent", 0))
            )
            structure_todos.append({
                "voucher_key": str(vk),
                "voucher_cash_net_cent": net_by_voucher.get(str(vk), 0),
                "allocated_cash_cent": sum(group_sums),
                "pending_allocation_cent": pending_amt,
            })
        summary["structure_todos"] = structure_todos
        if len(audit["todo_vouchers"]) > 20:
            summary["structure_todos_truncated"] = True

    mapping_items, mapping_example = _mapping_short_info(state)
    if mapping_items:
        summary["mapping_questions"] = mapping_items[:20]
        summary["mapping_decisions_example"] = mapping_example
        if len(mapping_items) > 20:
            summary["mapping_questions_truncated"] = True

    raw_records = state.get("account_mapping_records")
    mapping_pending = [
        item for item in (raw_records if isinstance(raw_records, (list, tuple)) else ())
        if isinstance(item, Mapping) and (item.get("status") != "confirmed" or not item.get("standard_level1"))
    ]
    account_mapping_pending = [
        {
            "original_level1": str(item.get("original_level1", "")),
            "suggestions": list(item.get("candidate_standard_names") or ()),
            "basis": str(item.get("basis", "")),
        }
        for item in mapping_pending
    ]
    if account_mapping_pending:
        summary["account_mapping_pending"] = account_mapping_pending
    missing_cash = _missing_cash_labels(state)
    missing_cash_note = (
        "现金基础资料缺少：" + "、".join(missing_cash) + "，需用 supplement-cash 补充（数值 0 不是缺失）"
        if missing_cash else ""
    )
    notes_pending = bool(state.get("company_notes_raw") and not state.get("company_notes") and not state.get("company_notes_confirmed"))

    mapping_hint = ""
    if mapping_items or stage == "waiting_mapping":
        file_sheet_desc = "；".join(
            dict.fromkeys(f"{i['file']}／{i['sheet']}（键 {i['decision_key']}，取值{i['value']}）" for i in mapping_items[:10])
        )
        decisions_json = json.dumps(mapping_example, ensure_ascii=False)
        mapping_hint = (
            f"执行 confirm-mapping --decisions '{decisions_json}' 确认映射（取值请按实际核对修改，禁止猜测字段）"
            + (f"；正表/待确认文件、表与可用键：{file_sheet_desc}" if file_sheet_desc else "，完成全部字段映射确认")
        )

    structure_hint = ""
    if audit["todo_vouchers"]:
        structure_hint = (
            f"业务组成结构待办 {len(audit['todo_vouchers'])} 项尚未确认（不视为已决业务）：先执行 confirm-components 确认"
            "（--decisions 支持内联或文件路径 JSON 对象）"
        )
        if len(audit["todo_vouchers"]) == 1 and structure_todos:
            structure_hint += (
                f"，该凭证整张现金净额 {structure_todos[0]['voucher_cash_net_cent'] / 100:.2f} 元"
                f"、待分配金额 {structure_todos[0]['pending_allocation_cent'] / 100:.2f} 元"
            )
        structure_hint += "；完成后执行 status 查看下一步"

    priority_hints: list[str] = []
    if summary.get("ai_batch_error"):
        priority_hints.append(f"先核对并修复当前有效批次归属，再导入或派发（{summary['ai_batch_error']}）")
    if stage == "waiting_ai" and state.get("ai_unverified_pending_task_ids"):
        priority_hints.append("互盲执行核验未通过，已停在原任务包不加派：请按错误提示在新的独立窗口与会话分开执行并核对派发登记后重交")
    elif stage == "waiting_ai" and int(state.get("ai_no_progress_imports", 0) or 0) >= 1:
        priority_hints.append("已检测到无进展重复提交：停止重复提交空包或旧结果；按当前有效批次和未完成编号在新执行窗口生成新结果后再 import-ai")
    if audit["tampered"]:
        priority_hints.append(_structure_tamper_message(audit) + f"（当前阶段：{stage or '未知'}）")

    is_128k = state.get("context_mode") == "128K"
    scheduler_active: Mapping[str, object] | None = None
    active_packet_name = ""
    active_pids: list[str] = []
    active_remaining = 0
    if is_128k and run_dir is not None:
        sched_path = _trace_dir(run_dir) / "上下文调度状态.json"
        if sched_path.is_file():
            try:
                sched_data = json.loads(sched_path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                sched_data = {}
            raw_active = sched_data.get("active_dispatch") if isinstance(sched_data, Mapping) else None
            if isinstance(raw_active, Mapping):
                scheduler_active = raw_active
    if scheduler_active is not None:
        active_packet_name = Path(str(scheduler_active.get("packet_path") or "")).name
        raw_pids = scheduler_active.get("packet_task_ids")
        active_pids = [str(v) for v in raw_pids] if isinstance(raw_pids, (list, tuple)) else []
        if active_packet_name.startswith("科目语义待判断_") and isinstance(state.get("account_dictionary"), Mapping):
            acc_ids = {str(v.get("task_id")) for v in state["account_dictionary"].get("valid_results", ()) if isinstance(v, Mapping)}
            active_remaining = sum(1 for v in active_pids if v not in acc_ids)
        elif active_packet_name.startswith("摘要语义待判断_") and isinstance(state.get("summary_semantics"), Mapping):
            sum_sec = state["summary_semantics"]
            done_summaries = {str(r.get("summary")) for r in sum_sec.get("results", ()) if isinstance(r, Mapping) and r.get("status") in ("agent_complete", "agent_insufficient")}
            acc_ids = {str(t.get("task_id")) for t in sum_sec.get("tasks", ()) if isinstance(t, Mapping) and str(t.get("summary", "")) in done_summaries}
            active_remaining = sum(1 for v in active_pids if v not in acc_ids)
        else:
            active_remaining = sum(1 for v in active_pids if v not in closed_ids)
        summary["active_packet_name"] = active_packet_name
    elif summary.get("active_batch_files"):
        summary["active_packet_name"] = str(summary["active_batch_files"][0])

    if stage in {"waiting_mapping", "preflight"} and (mapping_items or stage == "waiting_mapping"):
        stage_hint = mapping_hint
    elif stage == "waiting_account_mapping":
        desc = "；".join(
            f"{i['original_level1']}（建议：{'、'.join(i['suggestions']) or '无相近候选'}；依据：{i['basis']}）"
            for i in account_mapping_pending
        )
        stage_hint = f"执行 confirm-account-mapping 确认待定一级科目（默认模型来源 --source model，用户确认传 --source user）：{desc}"
    elif stage == "waiting_cash_scope":
        stage_hint = "执行 confirm-cash 确认现金范围" + ("；" + missing_cash_note + "后执行 classify" if missing_cash_note else "，随后执行 classify 分类")
    elif "classification_summary" not in state and stage in {"cash_scope_confirmed", "component_structure_confirmed", "dictionary_completed", "summary_semantics_completed"}:
        if notes_pending:
            stage_hint = "公司特殊规则待确认：执行 confirm-notes 后继续"
        elif missing_cash_note and stage != "summary_semantics_completed":
            stage_hint = missing_cash_note + "，补齐后执行 classify"
        else:
            stage_hint = "执行 classify 进行自动分类"
    elif stage in {"waiting_dictionary", "waiting_summary_semantics"}:
        is_dict = stage == "waiting_dictionary"
        sec_key = "account_dictionary" if is_dict else "summary_semantics"
        label = "科目" if is_dict else "摘要"
        import_cmd = "import-dictionary" if is_dict else "import-summary"
        sec = state.get(sec_key) if isinstance(state.get(sec_key), Mapping) else {}
        missing_count = len(sec.get("missing_ids", ()))
        if not is_128k:
            stage_hint = (
                f"科目语义待办 {missing_count} 项：完成后执行 import-dictionary，再执行 classify 继续分类"
                if is_dict else "摘要语义待办：完成后执行 import-summary，再执行 classify 继续分类"
            )
        else:
            total_sem = len(sec.get("tasks", ()))
            received_sem = max(0, total_sem - missing_count)
            progress_text = f"{label}语义共 {total_sem} 项、已收 {received_sem} 项、尚缺 {missing_count} 项"
            if scheduler_active is not None:
                if not active_pids or active_remaining > 0:
                    stage_hint = f"{progress_text}；当前活动包 {active_packet_name} 未收齐，只补当前包缺项并经 {import_cmd} 提交接收，勿重开新包"
                else:
                    stage_hint = f"{progress_text}；当前活动包 {active_packet_name} 已收齐，可执行调度“完成”登记或用调度“开始”进入下一包"
            elif missing_count:
                stage_hint = f"{progress_text}：用串行上下文调度.py 开始（不传 --task-id 和 --packet 自动选取当前未完成包）处理原包，写新结果文件后执行 {import_cmd}，全部完成后 classify"
            else:
                stage_hint = f"{label}语义已全部接收：执行 classify 继续分类"
    elif stage == "summary_semantics_completed":
        stage_hint = "执行 classify 继续分类（若仍有未决摘要先补齐并 import-summary）"
    elif stage == "waiting_component_structure_ai":
        stage_hint = "处理业务组成AI请求并执行 import-component-ai"
    elif stage == "waiting_component_structure_confirmation":
        stage_hint = "执行 confirm-components 确认业务组成结构待办（JSON 对象）"
    elif stage == "waiting_ai" and is_128k:
        if scheduler_active is not None:
            if not active_pids or active_remaining > 0:
                stage_hint = f"当前活动包 {active_packet_name} 尚有 {active_remaining} 项未接收：只补当前包缺项并执行 import-ai，接收后再登记完成或开始下一包，不要重开新包"
            else:
                stage_hint = f"当前活动包 {active_packet_name} 已收齐：可执行调度“完成”登记，或用调度“开始”进入下一包"
        elif ai_todo_ids:
            stage_hint = "当前放行AI包有未完成任务：用串行上下文调度.py 开始（不传 --task-id 和 --packet 自动选取当前未完成包）执行，写新结果文件后执行 import-ai"
        else:
            stage_hint = f"按当前有效批次 {summary.get('active_batch_id', '')} 剩余项执行 import-ai，或执行 status 核对是否可进入下一步"
    elif stage == "waiting_ai":
        stage_hint = (
            f"仅派发当前放行批次 {summary.get('active_batch_id', '')} 并提交结果后执行 import-ai"
            if summary.get("active_batch_files")
            else "按未完成清单执行当前AI任务并执行 import-ai"
        )
    elif stage == "waiting_human":
        stage_hint = "执行 finalize 输出含人工待办事项的底稿（正常流程无需先执行 confirm-manual，如需修改个别决定再执行 confirm-manual）"
    elif stage == "finalized":
        stage_hint = "运行已定稿，按需查看交付文件与复核说明"
    elif stage in {"classification_completed", "consistency_completed", "manual_decisions_completed"} or state.get("overall_status"):
        stage_hint = "执行 finalize 生成最终工作簿（人工待办事项可在最终工作簿内直接处理）"
    else:
        stage_hint = f"按阶段 {stage or '当前进度'} 继续下一程序步骤"

    if priority_hints:
        next_step = "；".join(priority_hints)
    elif structure_hint:
        next_step = structure_hint
    else:
        next_step = stage_hint
    unresolved_contradictions = [
        item
        for item in decisions
        if not item.get("resolved") and not item.get("excluded")
        and tuple(item.get("account_contradictions") or ())
    ]
    if unresolved_contradictions:
        detail_texts = list(
            dict.fromkeys(
                str(reason)
                for item in unresolved_contradictions
                for reason in (item.get("account_contradictions") or ())
                if reason
            )
        )
        shown = detail_texts[:10]
        more = (
            f"等{len(detail_texts)}处矛盾" if len(detail_texts) > len(shown) else ""
        )
        summary["account_nature_contradictions"] = [
            {
                "component_id": item.get("component_id", ""),
                "contradictions": list(item.get("account_contradictions") or ()),
                "reason": item.get("reason", ""),
            }
            for item in unresolved_contradictions
        ]
        contradiction_action = (
            "当前阶段为 waiting_human，建议在 finalize 前执行 confirm-manual 记录人工决定，也可在底稿中确认"
            if stage == "waiting_human"
            else "请用户先作出决定（可在底稿中确认，或在支持的阶段执行 confirm-manual）"
        )
        contradiction_notice = (
            f"重大异常提醒：{len(unresolved_contradictions)}笔业务存在上下级科目业务性质矛盾，"
            "不能自动填列、沿用、改列或交模型代决，请先展示完整路径及原因并由用户决定："
            + "；".join(shown)
            + more
            + "。"
            + contradiction_action
        )
        next_step = f"{contradiction_notice}；其他并行提示：{next_step}" if next_step else contradiction_notice
    summary["next_step"] = next_step
    return summary


def _entry_from_dict(payload: Mapping[str, object]) -> NormalizedEntry:
    data = dict(payload)
    data["source"] = SourceLocator(**data["source"])
    return NormalizedEntry(**data)


def _component_from_dict(payload: Mapping[str, object]) -> CashflowComponent:
    data = dict(payload)
    for key in (
        "counterpart_accounts",
        "source_keys",
        "anomalies",
        "source_file_ids",
        "original_counterpart_accounts",
    ):
        data[key] = tuple(data.get(key, ()))
    return CashflowComponent(**data)


def _decision_from_dict(payload: Mapping[str, object]) -> ClassificationDecision:
    data = dict(payload)
    data["excluded_conflict_rule_ids"] = tuple(data.get("excluded_conflict_rule_ids", ()))
    raw_score = data.get("evidence_score", 0)
    data["evidence_score"] = None if raw_score is None else int(raw_score)
    data["evidence_sources"] = tuple(data.get("evidence_sources", ()))
    data["account_contradictions"] = tuple(
        str(value) for value in (data.get("account_contradictions") or ())
    )
    for key in (
        "candidate_item_ids",
        "summary_candidate_item_ids",
        "account_path_candidate_item_ids",
    ):
        if data.get(key) is not None:
            data[key] = tuple(data.get(key, ()))
    return ClassificationDecision(**data)


def _refresh_vat_companion_decisions(
    state: Mapping[str, object],
    decisions: Sequence[ClassificationDecision],
) -> tuple[ClassificationDecision, ...]:
    components = tuple(
        _component_from_dict(item) for item in state.get("components", ())
    )
    allocations = tuple(
        ComponentSourceAllocation(**item)
        for item in state.get("source_allocations", ())
    )
    relations = build_vat_companion_relations(components, allocations)
    return apply_vat_companion_relations(decisions, relations)


def _evidence_assessment_payload(
    decision: ClassificationDecision,
) -> dict[str, object]:
    """保存评分结论及所有会改变路由的强制检查事实。"""
    return {
        "component_id": decision.component_id,
        "candidate_item_ids": decision.candidate_item_ids,
        "summary_quality": decision.summary_quality,
        "account_path_quality": decision.account_path_quality,
        "sources_independent": decision.sources_independent,
        "source_conflict": decision.source_conflict,
        "business_conflict": decision.business_conflict,
        "company_rule_conflict": decision.company_rule_conflict,
        "vat_base_missing": decision.vat_base_missing,
        "vat_base_component_id": decision.vat_base_component_id,
        "vat_relation_status": decision.vat_relation_status,
        "net_item_facts_missing": decision.net_item_facts_missing,
        "direction_status": decision.direction_status,
        "evidence_score": decision.evidence_score,
    }


def _ai_records_from_state(
    state: Mapping[str, object],
) -> tuple[dict[str, object], ...]:
    """汇总有效结果和技术失败终态，供最终工作簿完整留痕。"""
    groups = (
        (
            "分类AI有效结果",
            state.get("structured_ai_validation", {}).get("valid_results", ()),
        ),
        ("分类AI技术失败", state.get("ai_technical_failure_log", ())),
        (
            "业务组成结构AI有效结果",
            state.get("component_structure_ai_results", ()),
        ),
        (
            "业务组成结构AI技术失败",
            state.get("component_structure_ai_technical_failure_log", ()),
        ),
    )
    return tuple(
        {"阶段": stage_name, **dict(item)}
        for stage_name, records in groups
        for item in records
    )


def _ai_task_from_dict(payload: Mapping[str, object]) -> AITask:
    data = dict(payload)
    data["candidate_item_ids"] = tuple(data.get("candidate_item_ids", ()))
    for key in ("summary_candidate_item_ids", "account_path_candidate_item_ids"):
        if data.get(key) is not None:
            data[key] = tuple(data[key])
    data["open_candidate_sources"] = tuple(data.get("open_candidate_sources", ()))
    return AITask(**data)


def _scope_from_dict(payload: Mapping[str, object]) -> CashScope:
    return CashScope(
        frozenset(payload["included_keys"]),
        frozenset(payload["excluded_keys"]),
        tuple((item[0], tuple(item[1])) for item in payload["account_names_by_key"]),
        str(payload["scope_hash"]),
    )


def _materiality_from_state(state: Mapping[str, object]) -> MaterialityAmounts:
    return MaterialityAmounts(**state["materiality"])


def _prepare_account_mapping_state(
    state: dict[str, object], entries: Sequence[NormalizedEntry]
) -> tuple[AccountMappingRecord, ...]:
    paths = tuple(
        path
        for entry in entries
        for path in (entry.account_name, entry.counterpart_name)
        if path.strip()
    )
    records = build_account_mappings(paths, load_standard_accounts(PROJECT_ROOT))
    state["account_mapping_records"] = [asdict(item) for item in records]
    state["account_mapping_questions"] = [
        {
            "original_level1": item.original_level1,
            "candidate_standard_names": list(item.candidate_standard_names),
            "basis": item.basis,
        }
        for item in records
        if item.status != "confirmed"
    ]
    return records


def _account_mapping_records_from_state(
    state: Mapping[str, object],
) -> tuple[AccountMappingRecord, ...]:
    records = tuple(
        AccountMappingRecord(**item)
        for item in state.get("account_mapping_records", ())
    )
    if not records or any(item.status != "confirmed" for item in records):
        raise RuntimeError("一级科目映射未全部确认，请先完成一级科目确认")
    return records


def _standardized_entries_from_state(
    state: Mapping[str, object],
) -> tuple[NormalizedEntry, ...]:
    raw_entries = tuple(_entry_from_dict(item) for item in state["entries"])
    records = _account_mapping_records_from_state(state)
    return standardize_entries(
        raw_entries,
        {item.original_level1: item for item in records},
    )


def _prepare_cash_scope_state(state: dict[str, object]) -> dict[str, str]:
    proposal = discover_cash_scope(_standardized_entries_from_state(state))
    recommended = {
        candidate.account_key: candidate.system_suggestion
        for candidate in proposal.candidates
        if candidate.system_suggestion in {"include", "exclude"}
    }
    state["cash_scope_proposal"] = asdict(proposal)
    state["recommended_cash_decisions"] = recommended
    return recommended


def _persist_ai_results(
    run_dir: Path,
    stage_name: str,
    results: Sequence[object],
) -> None:
    with _store(run_dir).stage(f"ai_result_{stage_name}") as connection:
        connection.executemany(
            "INSERT OR REPLACE INTO ai_result(record_id, payload_json) VALUES (?, ?)",
            (
                (
                    f"{stage_name}:{item.task_id}",
                    json.dumps({"阶段": stage_name, **asdict(item)}, ensure_ascii=False),
                )
                for item in results
            ),
        )


def _assert_inputs_unchanged(state: Mapping[str, object]) -> None:
    result = validate_input_hashes(state["files"])
    if not result.valid:
        raise RuntimeError("输入文件已被修改，请建立新运行目录后重新处理")


def _assert_period_consistent(state: Mapping[str, object]) -> None:
    period_check = state.get("period_check")
    if not isinstance(period_check, Mapping) or not period_check.get("period_end"):
        return
    period_end = str(period_check["period_end"])
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", period_end):
        raise RuntimeError("运行期间截止日格式异常，不能复用旧结果或交付")
    from cashflow_direct.statement import parse_business_date

    cutoff = parse_business_date(period_end)
    if cutoff is None:
        raise RuntimeError("运行期间截止日格式异常，不能复用旧结果或交付")
    for entry in state.get("entries", ()):
        date_text = str(entry.get("voucher_date", "") or "") if isinstance(entry, Mapping) else ""
        if not date_text:
            continue
        parsed = parse_business_date(date_text)
        if parsed is None:
            raise RuntimeError(f"分录日期无法识别，不能复用旧结果或交付：{date_text}")
        if parsed.year != cutoff.year or parsed > cutoff:
            raise RuntimeError("期间外分录混入本期，不能复用旧结果或交付")


def _assert_ai_evidence_consistent(
    state: Mapping[str, object],
    *,
    require_all_tasks: bool = False,
) -> None:
    raw_tasks = state.get("ai_tasks", ())
    if not isinstance(raw_tasks, (list, tuple)):
        raise RuntimeError("AI复核任务记录异常，不能复用旧结果")
    if raw_tasks and int(state.get("ai_schema_version", 0)) < 3:
        raise RuntimeError("旧版AI任务状态不可沿用，请新建运行目录后重新处理")
    task_ids_by_component: dict[str, set[str]] = {}
    for item in raw_tasks:
        if isinstance(item, Mapping) and item.get("task_id"):
            task_ids_by_component.setdefault(str(item.get("component_id", "")), set()).add(
                str(item["task_id"])
            )
    validation = state.get("structured_ai_validation")
    validation = validation if isinstance(validation, Mapping) else {}
    valid_ids = {
        str(item.get("task_id", ""))
        for item in validation.get("valid_results", ())
        if isinstance(item, Mapping)
    }
    receipts = state.get("ai_task_receipts")
    receipt_ids = {str(key) for key in receipts} if isinstance(receipts, Mapping) else set()
    terminal_ids = {str(value) for value in state.get("ai_terminal_failure_ids", ())}
    terminal_ids.update(str(value) for value in validation.get("terminal_failure_ids", ()))
    unverified_ids = {str(value) for value in state.get("ai_unverified_task_ids", ())}
    open_task_ids = {
        task_id for task_ids in task_ids_by_component.values() for task_id in task_ids
    } - terminal_ids - unverified_ids
    check_ids: set[str] = set()
    if require_all_tasks:
        check_ids = open_task_ids
    else:
        for decision in state.get("decisions", ()):
            if (
                isinstance(decision, Mapping)
                and decision.get("resolved")
                and str(decision.get("decision_source", "")).startswith("ai_")
            ):
                component_tasks = task_ids_by_component.get(
                    str(decision.get("component_id", "")), set()
                )
                check_ids.update(component_tasks - terminal_ids)
    missing = check_ids - valid_ids
    if missing:
        raise RuntimeError(
            "已完成AI复核结果记录缺失，不能复用或交付：" + "、".join(sorted(missing)[:3])
        )
    no_receipt = check_ids - receipt_ids
    if no_receipt:
        raise RuntimeError(
            "程序复核收件回执缺失，不能以模型自报时间或旧文件代替复核："
            + "、".join(sorted(no_receipt)[:3])
        )
    proofs = state.get("ai_execution_proofs")
    proofs = proofs if isinstance(proofs, Mapping) else {}
    run_id = str(state.get("run_id", ""))
    seen_business_session: dict[tuple[str, str], str] = {}
    seen_window_round: dict[str, str] = {}
    for item in validation.get("valid_results", ()):
        if not isinstance(item, Mapping) or str(item.get("review_round", "")) not in {"A", "B", "C"}:
            continue
        task_id = str(item.get("task_id", ""))
        if task_id in terminal_ids or task_id in unverified_ids:
            continue
        proof = proofs.get(task_id)
        session_id = str(proof.get("session_id", "")) if isinstance(proof, Mapping) else ""
        window_id = str(proof.get("window_id", "")) if isinstance(proof, Mapping) else ""
        round_label = str(item.get("review_round", ""))
        component_id = str(item.get("component_id", ""))
        packet_path = Path(str(proof.get("packet_path", ""))) if isinstance(proof, Mapping) else Path("")
        packet_ok = (
            isinstance(proof, Mapping)
            and bool(str(proof.get("packet_sha256", "")))
            and packet_path.is_file()
            and hashlib.sha256(packet_path.read_bytes()).hexdigest() == str(proof.get("packet_sha256"))
        )
        if (
            not isinstance(proof, Mapping)
            or proof.get("verified") is not True
            or not session_id
            or not window_id
            or str(proof.get("run_id", "")) != run_id
            or str(proof.get("review_round", "")) != round_label
            or not packet_ok
        ):
            raise RuntimeError(f"互盲复核执行证明或凭据缺失、过期或被篡改，不能交付或恢复：{task_id}")
        business_key = (component_id, session_id)
        if business_key in seen_business_session and seen_business_session[business_key] != round_label:
            raise RuntimeError(f"同一业务跨互盲轮次共用执行会话，凭据不可信：{task_id}")
        if window_id in seen_window_round and seen_window_round[window_id] != round_label:
            raise RuntimeError(f"执行窗口混发不同互盲轮次，凭据不可信：{task_id}")
        seen_business_session[business_key] = round_label
        seen_window_round[window_id] = round_label


def _profile_to_dict(profile: EvidenceProfile) -> dict[str, object]:
    return {
        "full_voucher": profile.full_voucher,
        "matched_counterparty": profile.matched_counterparty,
        "has_flow_item": profile.has_flow_item,
        "label_sides": sorted(profile.label_sides),
        "retained_side_values": sorted(profile.retained_side_values),
        "has_flow_amount": profile.has_flow_amount,
        "summary_only": profile.summary_only,
        "split_duplication_risk": profile.split_duplication_risk,
    }


def _profile_from_dict(payload: Mapping[str, object]) -> EvidenceProfile:
    return EvidenceProfile(
        full_voucher=bool(payload["full_voucher"]),
        matched_counterparty=bool(payload["matched_counterparty"]),
        has_flow_item=bool(payload["has_flow_item"]),
        label_sides=frozenset(str(item) for item in payload["label_sides"]),
        retained_side_values=frozenset(str(item) for item in payload["retained_side_values"]),
        has_flow_amount=bool(payload["has_flow_amount"]),
        summary_only=bool(payload["summary_only"]),
        split_duplication_risk=bool(payload["split_duplication_risk"]),
    )


def _balances_from_existing(result: ExistingStatementResult) -> dict[str, int | None]:
    return {
        "opening_cent": result.values.get("CASH-OPENING"),
        "closing_cent": result.values.get("CASH-CLOSING"),
        "fx_cent": result.values.get("FX"),
        "net_cash_cent": result.values.get("NET-CASH"),
    }


def _read_cash_balances(
    path: Path,
    rules,
    exclude_sheets: frozenset[str] = frozenset(),
) -> dict[str, tuple[int, int]]:
    return read_non_statement_cash_balances(path, rules, exclude_sheets)


def _apply_period_check(
    entries: list[NormalizedEntry],
    cutoff: str | None,
    issues: list[dict[str, object]],
    included_cash_keys: frozenset[str] | set[str] | None = None,
) -> tuple[list[NormalizedEntry], dict[str, object] | None, list[dict[str, object]], list[NormalizedEntry]]:
    cleaned = [item for item in issues if item.get("code") != "OUT_OF_PERIOD"]
    if not cutoff:
        return entries, None, cleaned, []
    kept, outside, summary = split_out_of_period(entries, cutoff, included_cash_keys)
    if outside:
        cash_text = (
            "未确认现金范围暂不估算"
            if summary["cash_impact_cent"] is None
            else f"{int(summary['cash_impact_cent']) / 100:.2f} 元"
        )
        cleaned.append(
            {
                "file_id": "",
                "file": "",
                "sheet": "",
                "cell": "",
                "kind": "提示",
                "code": "OUT_OF_PERIOD",
                "message": (
                    f"序时账期间检查：截止日 {cutoff}，期间外分录 {summary['count']} 条，"
                    f"日期范围 {summary['earliest']} 至 {summary['latest']}，"
                    f"涉及凭证 {summary['voucher_count']} 张；现金影响 {cash_text}"
                    f"（{summary['cash_impact_note']}）。期间外分录不纳入本期，已单独留痕。"
                ),
            }
        )
    return kept, summary, cleaned, outside


def _result_from_classification(state: Mapping[str, object], run_dir: Path) -> ClassificationStageResult:
    data = state["classification_summary"]
    return ClassificationStageResult(
        str(state["run_id"]),
        Path(run_dir),
        int(data["component_count"]),
        str(data["component_hash"]),
        int(data["source_entry_count"]),
        int(data["cash_delta_cent"]),
        int(data["ai_tasks_missing"]),
        str(data["status"]),
    )


def run_preflight(
    inputs: Sequence[Path],
    materiality: tuple[object, object, object],
    output_parent: Path | None = None,
    statement_path: Path | None = None,
    notes: str | None = None,
    automatic_change_threshold: int = DEFAULT_AUTOMATIC_CHANGE_SCORE,
    statement_period_end: str | None = None,
    context_mode: str = "1M",
) -> PreflightResult:
    if context_mode not in ("1M", "128K"):
        raise ValueError(f"不支持的上下文模式：{context_mode}（仅支持 1M 或 128K）")
    if statement_period_end is not None:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", statement_period_end):
            raise ValueError("--statement-period-end 必须是 YYYY-MM-DD")
        try:
            from datetime import date as _date
            statement_period_end = _date.fromisoformat(statement_period_end).isoformat()
        except ValueError as error:
            raise ValueError("--statement-period-end 不是有效日期") from error
    automatic_change_threshold = validate_automatic_change_threshold(
        automatic_change_threshold
    )
    amounts = validate_materiality(*materiality)
    summary_only_sheets: list[str] = []
    has_journal_columns = False
    for path in inputs:
        for mapping in infer_dataset_mappings(scan_workbook(path)):
            if not isinstance(mapping, DatasetMapping):
                continue
            roles = mapping.role_to_column
            if {"voucher_no", "account_name", "debit", "credit"} <= roles.keys():
                has_journal_columns = True
            elif not ({"account_name", "counterpart_name"} & roles.keys()) and {
                "voucher_no", "summary", "flow_item", "direction", "flow_amount"
            } <= roles.keys():
                summary_only_sheets.append(f"{path.name}／{mapping.sheet_name}")
    if summary_only_sheets and not has_journal_columns:
        raise ValueError(
            "现流明细只有摘要、方向、金额和原项目，缺少账户及对方科目："
            + "、".join(summary_only_sheets)
            + "。请客户补充可按凭证号对应的本期完整序时账，包含相关凭证的科目编码与完整名称、"
              "借贷金额和现金账户分录；取得资料并核对关联前，不能继续正式分类。"
        )
    intake = register_inputs(inputs, output_parent=output_parent)
    run_dir = intake.run_dir
    trace_dir = _trace_dir(run_dir)
    trace_dir.mkdir(parents=True, exist_ok=True)
    store = _store(run_dir)
    store.initialize()
    rules = load_rule_pack(PROJECT_ROOT)

    entries: list[NormalizedEntry] = []
    mappings: list[dict[str, object]] = []
    questions: list[dict[str, object]] = []
    normalization_issues: list[dict[str, object]] = []
    sheet_structures: list[dict[str, object]] = []
    existing_statement_path: str | None = None
    existing_statement_sheet: str | None = None
    profiles: dict[str, dict[str, object]] = {}
    designated_target = statement_path.resolve() if statement_path is not None else None
    designated_hit = False
    balance_candidates: dict[str, tuple[int, int]] = {}
    statement_candidates: list[dict[str, object]] = []
    dataset_candidates: list[dict[str, object]] = []
    deferred_reference_years: set[int] = set()
    mapped_dataset_sheets_by_file: dict[str, frozenset[str]] = {}
    for registered in intake.active_files:
        for key, candidate in _read_cash_balances(registered.path, rules).items():
            if key not in balance_candidates or candidate[0] > balance_candidates[key][0]:
                balance_candidates[key] = candidate
        is_designated = designated_target is not None and registered.path.resolve() == designated_target
        # 第一遍：只收集余额、工作表结构、字段映射与明细归一化（疑似正表识别放第二遍，需明细日期年份）
        snapshot = scan_workbook(registered.path)
        sheet_structures.extend(
            {
                "file_id": registered.file_id,
                "sheet": sheet.name,
                "sample_rows": len(sheet.rows),
                "merged_ranges": sheet.merged_ranges,
                "hidden_columns": sheet.hidden_columns,
            }
            for sheet in snapshot.sheets
        )
        exclude_sheets = frozenset()
        if is_designated:
            # designated 文件归一化时需排除正表工作表；仅需工作表名，无需年份列选择，先用无年份识别取表名
            exclude_sheets = frozenset(
                name
                for name, result in detect_statement_sheets(registered.path, rules).items()
                if isinstance(result, ExistingStatementResult)
            )
        detected = infer_dataset_mappings(snapshot, exclude_sheets=exclude_sheets)
        dataset_hits = [mapping for mapping in detected if isinstance(mapping, DatasetMapping)]
        mapped_dataset_sheets_by_file[registered.file_id] = frozenset(
            mapping.sheet_name for mapping in dataset_hits
        )
        # 同一文件出现多张疑似数据工作表（完整映射或带字段疑问）时，可能是同一内容的
        # 多份副本，也可能是按月或按账户分表；程序不得代用户取舍，逐张登记候选并暂缓
        # 归一化，由用户在 confirm-mapping 阶段逐张选择 use 或 ignore 后再入库。
        field_question_sheets = {
            str(mapping.sheet_name)
            for mapping in detected
            if isinstance(mapping, MappingQuestion)
        }
        candidate_sheets: set[str] = set()
        if len(dataset_hits) + len(field_question_sheets) >= 2:
            candidate_sheets = (
                {mapping.sheet_name for mapping in dataset_hits} | field_question_sheets
            )
            for sheet_name in sorted(candidate_sheets):
                dataset_candidates.append(
                    {
                        "file_id": registered.file_id,
                        "file": registered.path.name,
                        "sheet": sheet_name,
                    }
                )
                questions.append(
                    {
                        "file_id": registered.file_id,
                        "file": registered.path.name,
                        "sheet": sheet_name,
                        "role": "dataset_sheet",
                        "kind": "dataset",
                        "recommended": "use",
                    }
                )
        for mapping in detected:
            if isinstance(mapping, DatasetMapping):
                if mapping.sheet_name in candidate_sheets:
                    # 暂缓归一化时轻量扫描日期列年份，供正表多年度列选列使用
                    date_column = mapping.role_to_column.get("voucher_date")
                    sheet_rows = next(
                        (sheet.rows for sheet in snapshot.sheets if sheet.name == mapping.sheet_name),
                        (),
                    )
                    if date_column is not None:
                        for row in sheet_rows[mapping.header_row_start:]:
                            if date_column.column_index <= len(row) and (
                                year := re.match(r"(\d{4})", str(row[date_column.column_index - 1] or ""))
                            ):
                                deferred_reference_years.add(int(year.group(1)))
                    continue  # 等待用户确认用哪张工作表后再归一化
                normalized = normalize_dataset(registered.path, registered.file_id, mapping)
                entries.extend(normalized.entries)
                profiles[str(registered.file_id)] = _profile_to_dict(normalized.profile)
                mappings.append(
                    {
                        "file_id": registered.file_id,
                        "file": registered.path.name,
                        "sheet": mapping.sheet_name,
                        "header_rows": f"{mapping.header_row_start}:{mapping.header_row_end}",
                        "roles": {role: column.column_letter for role, column in mapping.role_to_column.items()},
                    }
                )
                normalization_issues.extend(
                    {
                        "file_id": registered.file_id,
                        "file": registered.path.name,
                        "sheet": issue.source.sheet_name,
                        "cell": issue.source.cell_range,
                        "kind": "错误" if hasattr(issue, "message") else "排除",
                        "message": getattr(issue, "message", getattr(issue, "discard_reason", "")),
                    }
                    for issue in (*normalized.errors, *normalized.exclusions)
                )
                normalization_issues.extend(
                    {
                        "file_id": registered.file_id,
                        "file": registered.path.name,
                        "sheet": issue.source.sheet_name,
                        "cell": issue.source.cell_range,
                        "kind": "警告",
                        "message": issue.message,
                    }
                    for issue in normalized.warnings
                )
                warning = subtotal_exclusion_warning(normalized)
                if warning is not None:
                    normalization_issues.append(
                        {
                            "file_id": registered.file_id,
                            "file": registered.path.name,
                            "sheet": mapping.sheet_name,
                            "cell": "",
                            **warning,
                        }
                    )
            else:
                if str(mapping.sheet_name) in candidate_sheets:
                    continue  # 该表的字段疑问随工作表确认一并处理
                questions.append(
                    {
                        "file_id": registered.file_id,
                        "file": registered.path.name,
                        "sheet": mapping.sheet_name,
                        "role": mapping.role,
                        "recommended": mapping.recommended.column_letter,
                    }
                )

    # 第二遍：entries 收齐后，由明细日期区间推断本期年份，再逐文件识别正表（A3 多时间列选列）
    reference_years = frozenset(
        int(year.group(1))
        for entry in entries
        if (year := re.match(r"(\d{4})", entry.voucher_date))
    ) | frozenset(deferred_reference_years)
    statement_cutoff: str | None = statement_period_end
    has_ambiguous_statement = False
    for registered in intake.active_files:
        is_designated = designated_target is not None and registered.path.resolve() == designated_target
        statement_by_sheet = detect_statement_sheets(registered.path, rules, reference_years)
        statement_hits = {
            name: result
            for name, result in statement_by_sheet.items()
            if isinstance(result, ExistingStatementResult)
        }
        mapped_names = mapped_dataset_sheets_by_file.get(registered.file_id, frozenset())
        if is_designated:
            designated_hit = True
            if not statement_hits:
                question = next(
                    (item for item in statement_by_sheet.values() if isinstance(item, MappingQuestion)),
                    None,
                )
                raise ValueError(
                    f"指定的正表文件识别失败：{registered.path.name}（{question.sample_values[0] if question is not None else '未找到项目列或可用金额列'}）"
                )
            if len(statement_hits) > 1:
                raise ValueError(
                    f"指定的正表文件识别到多个现金流量表工作表：{registered.path.name}"
                )
            existing_statement_path = str(registered.path)
            hit = next(iter(statement_hits.values()))
            existing_statement_sheet = hit.sheet_name
            statement_cutoff = statement_cutoff or extract_statement_period_end(
                registered.path, sheet_name=hit.sheet_name
            )
            for key, value in _balances_from_existing(hit).items():
                if value is not None:
                    balance_candidates[key] = (3, value)
        else:
            auto_hits = {
                name: result
                for name, result in statement_hits.items()
                if name not in mapped_names
            }
            for sheet_name, item in statement_by_sheet.items():
                if sheet_name in mapped_names or not isinstance(item, MappingQuestion):
                    continue
                reason = str(item.sample_values[0]) if item.sample_values else "未识别"
                if "匹配率" in reason and "现金流量表" not in sheet_name:
                    continue
                has_ambiguous_statement = True
                if statement_cutoff is None:
                    sheet_end = extract_statement_period_end(registered.path, sheet_name=sheet_name)
                    statement_cutoff = statement_cutoff or sheet_end
                questions.append(
                    {
                        "file_id": registered.file_id,
                        "file": registered.path.name,
                        "sheet": sheet_name,
                        "role": "statement_sheet",
                        "recommended": "",
                        "message": f"疑似正表工作表《{sheet_name}》识别失败：{reason}",
                        "kind": "statement",
                    }
                )
            if len(auto_hits) == 1:
                hit = next(iter(auto_hits.values()))
                statement_cutoff = statement_cutoff or extract_statement_period_end(
                    registered.path, sheet_name=hit.sheet_name
                )
                for key, value in _balances_from_existing(hit).items():
                    if value is not None:
                        balance_candidates[key] = (3, value)
                questions.append(
                    {
                        "file_id": registered.file_id,
                        "file": registered.path.name,
                        "sheet": hit.sheet_name,
                        "role": "statement_sheet",
                        "recommended": hit.sheet_name,
                        "message": f"检测到疑似正表工作表《{hit.sheet_name}》，请确认是否作为客户现有正表核对",
                        "kind": "statement",
                    }
                )
                statement_candidates.append(
                    {
                        "file_id": registered.file_id,
                        "file": registered.path.name,
                        "sheet": hit.sheet_name,
                    }
                )
            elif len(auto_hits) > 1:
                questions.append(
                    {
                        "file_id": registered.file_id,
                        "file": registered.path.name,
                        "sheet": "",
                        "role": "statement_sheet",
                        "recommended": "",
                        "message": f"识别到多个现金流量表工作表：{'、'.join(auto_hits)}",
                        "kind": "statement",
                    }
                )
    if designated_target is not None and not designated_hit:
        raise ValueError(f"指定的正表文件不在已选输入中：{statement_path}")
    if not statement_cutoff and entries and (
        existing_statement_path or statement_candidates or has_ambiguous_statement
    ):
        dates = sorted(entry.voucher_date[:10] for entry in entries if entry.voucher_date)
        if dates:
            raise ValueError(
                "客户正表现流表没有列明报表日期：请向用户确认现流表期间（截止日）。"
                f"序时账实际期间：{dates[0]} 至 {dates[-1]}（共 {len(entries)} 条）。"
                "确认后请带 --statement-period-end YYYY-MM-DD 重新预检。"
            )
    entries, period_check, normalization_issues, outside_entries = _apply_period_check(
        entries, statement_cutoff, normalization_issues, None
    )

    recommended: dict[str, str] = {}
    run_id = stable_id("RUN", run_dir.name, *(item.sha256 for item in intake.files))
    versions = current_versions(PROJECT_ROOT)
    state: dict[str, object] = {
        "schema_version": versions["schema"],
        "versions": versions,
        "run_id": run_id,
        "context_mode": context_mode,
        "stage": "preflight",
        "files": [
            {
                "file_id": item.file_id,
                "path": str(item.path),
                "sha256": item.sha256,
                "duplicate_of": item.duplicate_of,
                "is_macro_workbook": item.is_macro_workbook,
            }
            for item in intake.files
        ],
        "materiality": asdict(amounts),
        "automatic_change_threshold": automatic_change_threshold,
        "entries": [asdict(entry) for entry in entries],
        "mappings": mappings,
        "mapping_questions": questions,
        "existing_statement_path": existing_statement_path,
        "existing_statement_sheet": existing_statement_sheet,
        "statement_candidates": statement_candidates,
        "statement_confirmations": {},
        "dataset_candidates": dataset_candidates,
        "dataset_confirmations": {},
        "cash_balances": {key: value for key, (_, value) in balance_candidates.items()},
        "evidence_profiles": profiles,
        "normalization_issues": normalization_issues,
        "statement_period_end": statement_period_end,
        "period_check": period_check,
        "out_of_period_entries": [asdict(item) for item in outside_entries],
    }
    if notes:
        state["company_notes_raw"] = notes
    account_mapping_records = (
        _prepare_account_mapping_state(state, entries) if not questions else ()
    )
    _assert_inputs_unchanged(state)
    with store.stage("preflight") as connection:
        connection.execute(
            "INSERT INTO run_manifest(record_id, payload_json) VALUES (?, ?)",
            (
                run_id,
                json.dumps(
                    {
                        "materiality": asdict(amounts),
                        "automatic_change_threshold": automatic_change_threshold,
                        "versions": versions,
                    },
                    ensure_ascii=False,
                ),
            ),
        )
        connection.executemany(
            "INSERT INTO run_version(record_id, payload_json) VALUES (?, ?)",
            (
                (name, json.dumps({"value": value}, ensure_ascii=False))
                for name, value in versions.items()
            ),
        )
        connection.executemany(
            "INSERT INTO source_entry(record_id, payload_json) VALUES (?, ?)",
            ((entry.entry_id, json.dumps(asdict(entry), ensure_ascii=False)) for entry in entries),
        )
        connection.executemany(
            "INSERT INTO source_file(record_id, payload_json) VALUES (?, ?)",
            (
                (item.file_id, json.dumps(asdict(item), ensure_ascii=False, default=str))
                for item in intake.files
            ),
        )
        connection.executemany(
            "INSERT INTO sheet_structure(record_id, payload_json) VALUES (?, ?)",
            (
                (
                    stable_id("SHT", item["file_id"], item["sheet"]),
                    json.dumps(item, ensure_ascii=False),
                )
                for item in sheet_structures
            ),
        )
        connection.executemany(
            "INSERT INTO field_mapping(record_id, payload_json) VALUES (?, ?)",
            (
                (
                    stable_id("MAP", item["file_id"], item["sheet"]),
                    json.dumps(item, ensure_ascii=False),
                )
                for item in mappings
            ),
        )
    if questions:
        state["stage"] = "waiting_mapping"
        status = "waiting_mapping"
    elif any(item.status != "confirmed" for item in account_mapping_records):
        state["stage"] = "waiting_account_mapping"
        status = "waiting_account_mapping"
    else:
        recommended = _prepare_cash_scope_state(state) if entries else {}
        state["stage"] = "waiting_cash_scope"
        status = "waiting_cash_scope"
    _save_state(run_dir, state)
    return PreflightResult(run_id, run_dir, status, recommended, len(questions), len(entries))


def confirm_mapping(run_dir: Path, decisions: Mapping[str, str]) -> StageResult:
    state = _load_state(run_dir)
    _assert_inputs_unchanged(state)
    old_confirmations = dict(state.get("mapping_confirmations", {}))
    old_dataset_confirmations = dict(state.get("dataset_confirmations", {}))
    confirmations = dict(old_confirmations)
    confirmations.update(decisions)
    files_by_id = {str(item["file_id"]): Path(str(item["path"])) for item in state["files"]}

    # ---- 疑似正表确认（取值 use / ignore）----
    statement_candidates = list(state.get("statement_candidates", ()))
    statement_confirmations = dict(state.get("statement_confirmations", {}))
    for candidate in statement_candidates:
        key = f"{candidate['file_id']}:statement:{candidate['sheet']}"
        choice = confirmations.get(key)
        if choice not in {"use", "ignore"}:
            raise RuntimeError(f"等待疑似正表确认：{key}（取值 use 或 ignore）")
        statement_confirmations[key] = choice
    candidate_keys = {
        f"{c['file_id']}:statement:{c['sheet']}" for c in statement_candidates
    }
    ambiguous_statements = [
        question for question in state.get("mapping_questions", ())
        if question.get("kind") == "statement"
        and f"{question['file_id']}:statement:{question.get('sheet', '')}" not in candidate_keys
    ]
    if ambiguous_statements:
        messages = "；".join(
            str(question.get("message") or "存在多个现金流量表工作表")
            for question in ambiguous_statements
        )
        raise RuntimeError(f"{messages}；请合并工作表或明确目标正表后重新预检")

    # ---- 疑似数据工作表确认（取值 use / ignore）----
    dataset_candidates = list(state.get("dataset_candidates", ()))
    dataset_confirmations = dict(state.get("dataset_confirmations", {}))
    for candidate in dataset_candidates:
        key = f"{candidate['file_id']}:dataset:{candidate['sheet']}"
        choice = confirmations.get(key)
        if choice not in {"use", "ignore"}:
            raise RuntimeError(f"等待疑似数据工作表确认：{key}（取值 use 或 ignore）")
        dataset_confirmations[key] = choice
    ignored_dataset_sheets_by_file: dict[str, set[str]] = {}
    for candidate in dataset_candidates:
        key = f"{candidate['file_id']}:dataset:{candidate['sheet']}"
        if dataset_confirmations[key] == "ignore":
            ignored_dataset_sheets_by_file.setdefault(str(candidate["file_id"]), set()).add(
                str(candidate["sheet"])
            )

    # ---- 字段映射确认 ----
    pending_questions = [
        question for question in state.get("mapping_questions", ())
        if question.get("kind") not in ("statement", "dataset")
        and str(question.get("sheet", "")) not in ignored_dataset_sheets_by_file.get(
            str(question.get("file_id", "")), frozenset()
        )
    ]
    for question in pending_questions:
        full_key = f"{question['file_id']}:{question.get('sheet', '')}:{question['role']}"
        legacy_key = f"{question['file_id']}:{question['role']}"
        if not (confirmations.get(full_key) or confirmations.get(legacy_key)):
            raise ValueError(f"等待字段确认：缺少 {full_key}")

    def _overrides_for(file_id: str) -> dict[str, dict[str, int]]:
        result: dict[str, dict[str, int]] = {}
        prefix = f"{file_id}:"
        target_sheets = {
            str(item["sheet"])
            for item in (*state.get("mappings", ()), *dataset_candidates)
            if str(item["file_id"]) == file_id
        } | {
            str(item.get("sheet", ""))
            for item in pending_questions
            if str(item["file_id"]) == file_id and item.get("sheet")
        }
        for record_key, record_choice in confirmations.items():
            record_key = str(record_key)
            if not record_key.startswith(prefix):
                continue
            remainder = record_key[len(prefix):]
            try:
                col = column_index_from_string(str(record_choice).strip().upper())
            except ValueError:
                continue
            if ":" in remainder:
                sheet_part, _, role_part = remainder.partition(":")
                if not sheet_part or not role_part or sheet_part in ("statement", "dataset"):
                    continue
                result.setdefault(sheet_part, {})[role_part] = col
            elif remainder not in ("statement", "dataset", "statement_sheet", "dataset_sheet"):
                for sheet_name in target_sheets:
                    result.setdefault(sheet_name, {})[remainder] = col
        return result

    overrides_by_file = {file_id: _overrides_for(file_id) for file_id in files_by_id}
    current_roles_by_sheet = {
        (str(item["file_id"]), str(item["sheet"])): item.get("roles", {})
        for item in state.get("mappings", ())
    }
    pending_files = {str(item["file_id"]) for item in pending_questions}
    files_to_refresh: set[str] = set()
    for file_id, overrides in overrides_by_file.items():
        dataset_changed = any(
            old_dataset_confirmations.get(f"{file_id}:dataset:{c['sheet']}")
            != dataset_confirmations[f"{file_id}:dataset:{c['sheet']}"]
            for c in dataset_candidates
            if str(c["file_id"]) == file_id
        )
        field_changed = False
        for sheet, roles_map in overrides.items():
            if (file_id, sheet) not in current_roles_by_sheet:
                field_changed = True
                break
            current_roles = current_roles_by_sheet[(file_id, sheet)]
            for role, col in roles_map.items():
                current_letter = current_roles.get(role)
                if current_letter is None or column_index_from_string(str(current_letter).upper()) != col:
                    field_changed = True
                    break
            if field_changed:
                break
        if file_id in pending_files or dataset_changed or field_changed:
            files_to_refresh.add(file_id)

    downstream_started = (
        any(
            key in state
            for key in ("cash_scope", "account_dictionary", "classification_summary", "decisions")
        )
        or bool(state.get("account_mapping_confirmations"))
        or str(state.get("stage", "")) not in {
            "preflight",
            "waiting_mapping",
            "waiting_account_mapping",
            "waiting_cash_scope",
        }
    )
    if files_to_refresh and downstream_started:
        raise RuntimeError(
            "字段映射已被后续确认或处理使用，无法安全保留旧运行；请新建运行目录重新预检"
        )

    if not files_to_refresh and downstream_started:
        return StageResult(
            str(state["run_id"]), Path(run_dir), "mapping", "completed", "字段映射未变化"
        )

    new_questions: list[dict[str, object]] = []
    new_entries: list[NormalizedEntry] = []
    profiles: dict[str, dict[str, object]] = {
        str(file_id): dict(payload)
        for file_id, payload in state.get("evidence_profiles", {}).items()
    }
    new_mappings: list[dict[str, object]] = []
    new_issues: list[dict[str, object]] = []
    for file_id in sorted(files_to_refresh):
        path = files_by_id[file_id]
        overrides_by_sheet = dict(overrides_by_file[file_id])
        for question in pending_questions:
            if str(question["file_id"]) != file_id:
                continue
            role = str(question["role"])
            sheet_name = str(question.get("sheet", ""))
            full_key = f"{file_id}:{sheet_name}:{role}"
            legacy_key = f"{file_id}:{role}"
            choice = confirmations.get(full_key) or confirmations.get(legacy_key)
            try:
                overrides_by_sheet.setdefault(sheet_name, {})[role] = column_index_from_string(
                    str(choice).strip().upper()
                )
            except ValueError as error:
                raise ValueError(f"字段 {full_key} 的确认值必须是 Excel 列字母") from error
        excluded_here = frozenset(ignored_dataset_sheets_by_file.get(file_id, ()))
        for mapping in infer_dataset_mappings(
            scan_workbook(path), overrides_by_sheet, exclude_sheets=excluded_here
        ):
            if isinstance(mapping, MappingQuestion):
                new_questions.append(
                    {
                        "file_id": file_id,
                        "file": path.name,
                        "sheet": mapping.sheet_name,
                        "role": mapping.role,
                        "recommended": mapping.recommended.column_letter,
                    }
                )
                continue
            normalized = normalize_dataset(path, file_id, mapping)
            new_entries.extend(normalized.entries)
            profiles[file_id] = _profile_to_dict(normalized.profile)
            new_mappings.append(
                {
                    "file_id": file_id,
                    "file": path.name,
                    "sheet": mapping.sheet_name,
                    "header_rows": f"{mapping.header_row_start}:{mapping.header_row_end}",
                    "roles": {role: column.column_letter for role, column in mapping.role_to_column.items()},
                }
            )
            new_issues.extend(
                {
                    "file_id": file_id,
                    "file": path.name,
                    "sheet": issue.source.sheet_name,
                    "cell": issue.source.cell_range,
                    "kind": "错误" if hasattr(issue, "message") else "排除",
                    "message": getattr(issue, "message", getattr(issue, "discard_reason", "")),
                }
                for issue in (*normalized.errors, *normalized.exclusions)
            )
            new_issues.extend(
                {
                    "file_id": file_id,
                    "file": path.name,
                    "sheet": issue.source.sheet_name,
                    "cell": issue.source.cell_range,
                    "kind": "警告",
                    "message": issue.message,
                }
                for issue in normalized.warnings
            )
            warning = subtotal_exclusion_warning(normalized)
            if warning is not None:
                new_issues.append({"file_id": file_id, "file": path.name, "sheet": mapping.sheet_name, "cell": "", **warning})

    entries = [
        _entry_from_dict(item)
        for item in (
            *state.get("entries", ()),
            *state.get("out_of_period_entries", ()),
        )
        if str(item["source"]["file_id"]) not in files_to_refresh
    ] + new_entries
    state["entries"] = [asdict(item) for item in entries]
    state["mappings"] = [
        item for item in state.get("mappings", ()) if str(item["file_id"]) not in files_to_refresh
    ] + new_mappings
    state["normalization_issues"] = [
        item for item in state.get("normalization_issues", ()) if str(item.get("file_id")) not in files_to_refresh
    ] + new_issues
    state["mapping_questions"] = new_questions
    state["mapping_confirmations"] = confirmations
    state["statement_confirmations"] = statement_confirmations
    state["dataset_confirmations"] = dataset_confirmations
    state["evidence_profiles"] = profiles
    use_candidates = [
        candidate
        for candidate in statement_candidates
        if statement_confirmations.get(f"{candidate['file_id']}:statement:{candidate['sheet']}") == "use"
    ]
    use_paths = {
        str(files_by_id[str(candidate["file_id"])]) for candidate in use_candidates
    }
    if len(use_paths) > 1:
        raise RuntimeError("多个文件被确认为客户现有正表，请只保留一个")
    if use_paths:
        state["existing_statement_path"] = next(iter(use_paths))
        state["existing_statement_sheet"] = next(
            (
                str(candidate["sheet"])
                for candidate in use_candidates
                if str(files_by_id[str(candidate["file_id"])]) == state["existing_statement_path"]
            ),
            None,
        )
    elif statement_candidates:
        # 存在待确认的疑似正表但均未确认纳入核对时，清空正表登记
        state["existing_statement_path"] = None
        state["existing_statement_sheet"] = None
    reference_years = frozenset(
        int(match.group(1))
        for entry in entries
        if (match := re.match(r"(\d{4})", entry.voucher_date))
    )
    rules = load_rule_pack(PROJECT_ROOT)
    base_balances: dict[str, tuple[int, int]] = {}
    for file_id, file_path in files_by_id.items():
        excluded_statement_sheets = frozenset(
            str(candidate["sheet"])
            for candidate in statement_candidates
            if str(candidate["file_id"]) == file_id
        ) | frozenset(ignored_dataset_sheets_by_file.get(file_id, ()))
        for key, candidate_value in _read_cash_balances(
            file_path, rules, excluded_statement_sheets
        ).items():
            if key not in base_balances or candidate_value[0] > base_balances[key][0]:
                base_balances[key] = candidate_value
    balances: dict[str, int | None] = {
        key: value for key, (_, value) in base_balances.items()
    }
    # 无待确认疑似正表时，保留 preflight 通过 --statement-path 指定的正表
    if state["existing_statement_path"] is not None:
        parsed = parse_existing_statement(
            Path(str(state["existing_statement_path"])),
            rules,
            reference_years,
        )
        if isinstance(parsed, ExistingStatementResult):
            balances.update(
                {
                    key: value
                    for key, value in _balances_from_existing(parsed).items()
                    if value is not None
                }
            )
    state["cash_balances"] = balances
    existing_sheet = state.get("existing_statement_sheet")
    cutoff = state.get("statement_period_end") or (
        extract_statement_period_end(
            Path(str(state["existing_statement_path"])),
            sheet_name=str(existing_sheet) if existing_sheet else None,
        )
        if state.get("existing_statement_path")
        else None
    )
    cash_keys = (
        frozenset(str(key) for key in state["cash_scope"]["included_keys"])
        if state.get("cash_scope")
        else None
    )
    entries, period_check, updated_issues, outside_entries = _apply_period_check(
        entries,
        str(cutoff) if cutoff else None,
        list(state["normalization_issues"]),
        cash_keys,
    )
    state["entries"] = [asdict(item) for item in entries]
    state["normalization_issues"] = updated_issues
    state["period_check"] = period_check
    state["out_of_period_entries"] = [asdict(item) for item in outside_entries]
    account_records = () if new_questions else _prepare_account_mapping_state(state, entries)
    waiting_account = bool(account_records) and any(
        item.status != "confirmed" for item in account_records
    )
    if not new_questions and not waiting_account:
        _prepare_cash_scope_state(state)
    state["stage"] = (
        "waiting_mapping"
        if new_questions
        else "waiting_account_mapping"
        if waiting_account
        else "waiting_cash_scope"
    )
    with _store(run_dir).stage("mapping") as connection:
        connection.execute("DELETE FROM source_entry")
        connection.executemany(
            "INSERT INTO source_entry(record_id, payload_json) VALUES (?, ?)",
            ((item["entry_id"], json.dumps(item, ensure_ascii=False)) for item in state["entries"]),
        )
        connection.execute("DELETE FROM field_mapping")
        connection.executemany(
            "INSERT INTO field_mapping(record_id, payload_json) VALUES (?, ?)",
            (
                (
                    stable_id("MAP", item["file_id"], item["sheet"]),
                    json.dumps(item, ensure_ascii=False),
                )
                for item in state["mappings"]
            ),
        )
    _save_state(run_dir, state)
    return StageResult(
        str(state["run_id"]),
        Path(run_dir),
        "mapping",
        "waiting"
        if new_questions or state["stage"] == "waiting_account_mapping"
        else "completed",
        "继续确认剩余字段"
        if new_questions
        else "确认客户一级科目"
        if state["stage"] == "waiting_account_mapping"
        else "确认现金范围",
    )


def confirm_account_mapping(
    run_dir: Path,
    decisions: Mapping[str, str],
    *,
    source: str = "model",
) -> StageResult:
    state = _load_state(run_dir)
    _assert_inputs_unchanged(state)
    if state.get("mapping_questions"):
        raise RuntimeError("字段映射仍有待确认项，请先完成字段确认")
    raw_records = state.get("account_mapping_records")
    records = (
        tuple(AccountMappingRecord(**item) for item in raw_records)
        if isinstance(raw_records, list)
        else _prepare_account_mapping_state(
            state, tuple(_entry_from_dict(item) for item in state["entries"])
        )
    )
    resolved = resolve_account_mappings(
        records, decisions, load_standard_accounts(PROJECT_ROOT), source=source
    )
    before = {
        item.original_level1: (item.standard_level1, item.status)
        for item in records
    }
    after = {
        item.original_level1: (item.standard_level1, item.status)
        for item in resolved
    }
    changed = before != after
    downstream_started = any(
        key in state
        for key in ("cash_scope", "account_dictionary", "classification_summary")
    )
    if downstream_started and changed:
        raise RuntimeError(
            "一级科目映射已被现金范围或分类使用；映射变化后必须新建运行目录，旧运行不得继续复用"
        )
    if downstream_started:
        return StageResult(
            str(state["run_id"]),
            Path(run_dir),
            "account_mapping",
            "completed",
            "映射未变化，无需重复确认",
        )
    state["account_mapping_records"] = [asdict(item) for item in resolved]
    state["account_mapping_questions"] = []
    state["account_mapping_confirmations"] = dict(decisions)
    _prepare_cash_scope_state(state)
    state["stage"] = "waiting_cash_scope"
    _save_state(run_dir, state)
    _write_trace_jsonl(run_dir, "一级科目映射留痕.jsonl", resolved)
    return StageResult(
        str(state["run_id"]),
        Path(run_dir),
        "account_mapping",
        "completed",
        "确认现金范围",
    )


def confirm_cash_scope(
    run_dir: Path,
    decisions: Mapping[str, object],
) -> StageResult:
    state = _load_state(run_dir)
    _assert_inputs_unchanged(state)
    if state.get("mapping_questions"):
        raise RuntimeError("字段映射仍有待确认项，请先完成字段确认")
    if state.get("account_mapping_questions"):
        raise RuntimeError("客户一级科目映射仍有待确认项，请先完成一级科目确认")
    entries = _standardized_entries_from_state(state)
    proposal = discover_cash_scope(entries)
    scope = make_cash_scope(proposal, decisions)
    state["cash_scope_proposal"] = asdict(proposal)
    state["recommended_cash_decisions"] = {
        candidate.account_key: candidate.system_suggestion
        for candidate in proposal.candidates
        if candidate.system_suggestion in {"include", "exclude"}
    }
    state["cash_scope"] = {
        "included_keys": sorted(scope.included_keys),
        "excluded_keys": sorted(scope.excluded_keys),
        "account_names_by_key": scope.account_names_by_key,
        "scope_hash": scope.scope_hash,
        "confirmation_details": dict(decisions),
    }
    store = _store(run_dir)
    with store.stage("cash_scope") as connection:
        connection.execute(
            "INSERT OR REPLACE INTO cash_scope(record_id, payload_json) VALUES (?, ?)",
            (scope.scope_hash, json.dumps(state["cash_scope"], ensure_ascii=False, default=list)),
        )
    if state.get("period_check") and state.get("out_of_period_entries"):
        state["period_check"] = split_out_of_period(
            [_entry_from_dict(item) for item in state["out_of_period_entries"]],
            str(state["period_check"]["period_end"]),
            scope.included_keys,
        )[2]
    state["stage"] = "cash_scope_confirmed"
    _save_state(run_dir, state)
    return StageResult(
        str(state["run_id"]), Path(run_dir), "cash_scope", "completed",
        str(build_short_progress(state, run_dir)["next_step"]),
    )


def supplement_cash_balances(
    run_dir: Path,
    opening: object,
    closing: object,
    fx: object,
    source_note: str,
) -> StageResult:
    """补充缺失的现金余额和汇率影响，保留来源说明且不做倒挤。"""
    state = _load_state(run_dir)
    _assert_inputs_unchanged(state)
    if not source_note.strip():
        raise ValueError("补充现金余额时必须填写资料来源说明")
    state["cash_balances"] = {
        "opening_cent": yuan_to_cent(opening),
        "closing_cent": yuan_to_cent(closing),
        "fx_cent": yuan_to_cent(fx),
    }
    state["cash_balance_source"] = source_note.strip()
    state.pop("overall_status", None)
    state.pop("workbook_path", None)
    _save_state(run_dir, state)
    return StageResult(
        str(state["run_id"]), Path(run_dir), "cash_balances", "completed",
        str(build_short_progress(state, run_dir)["next_step"]),
    )


def _store_consistency_resolution(
    state: dict[str, object],
    resolution: object,
) -> None:
    decisions = _refresh_vat_companion_decisions(state, resolution.decisions)
    state["decisions"] = [asdict(item) for item in decisions]
    state["consistency_resolution"] = {
        "statuses": [
            {
                "group_id": group_id,
                "status": status,
                "reason": reason,
                "tier": tier,
            }
            for group_id, status, reason, tier in resolution.statuses
        ],
        "unresolved": [asdict(item) for item in resolution.unresolved],
    }


def _prepare_consistency_stage(
    state: dict[str, object],
    run_dir: Path,
) -> tuple[str, int]:
    if "consistency_groups" in state:
        missing = int(state["classification_summary"].get("ai_tasks_missing", 0))
        return (
            "待完成人工决定"
            if state.get("stage") == "waiting_human"
            else "AI 已完成",
            missing,
        )
    components = tuple(_component_from_dict(item) for item in state["components"])
    decisions = tuple(_decision_from_dict(item) for item in state["decisions"])
    groups = find_consistency_groups(
        components, decisions, _materiality_from_state(state)
    )
    state["consistency_schema_version"] = 1
    state["consistency_groups"] = [asdict(item) for item in groups]
    rule_pack = load_rule_pack(PROJECT_ROOT)
    resolution = apply_consistency_forced_checks(
        groups,
        decisions,
        {item.item_id: item.name for item in rule_pack.statement_items},
        {item.item_id: item.normal_direction for item in rule_pack.statement_items},
    )
    _store_consistency_resolution(state, resolution)
    state["classification_summary"]["ai_tasks_missing"] = 0
    if resolution.unresolved:
        state["classification_summary"]["status"] = "waiting_human"
        state["stage"] = "waiting_human"
        return "待完成人工决定", 0
    state["classification_summary"]["status"] = "consistency_completed"
    state["stage"] = "consistency_completed"
    return "AI 已完成", 0


def _account_path_result_to_dict(
    result: AccountPathSemanticResult,
) -> dict[str, object]:
    return {
        "account": result.account,
        "status": result.status,
        "concepts": [asdict(item) for item in result.concepts],
        "candidate_item_ids": list(result.candidate_item_ids),
        "inflow_candidate_item_ids": list(result.inflow_candidate_item_ids),
        "outflow_candidate_item_ids": list(result.outflow_candidate_item_ids),
        "quality_score": result.quality.value,
        "semantic": result.semantic,
        "basis": result.basis,
        "unresolved_slots": [asdict(item) for item in result.unresolved_slots],
        "matched_rule_ids": list(result.matched_rule_ids),
        "relations": [asdict(item) for item in result.relations],
        "contradictions": [asdict(item) for item in result.contradictions],
    }


def _account_path_result_from_dict(
    payload: Mapping[str, object],
) -> AccountPathSemanticResult:
    return AccountPathSemanticResult(
        account=str(payload["account"]),
        status=str(payload.get("status", "未识别")),
        concepts=tuple(
            AccountNodeConcept(
                int(item["level_index"]),
                str(item["node_text"]),
                str(item["concept"]),
                str(item["source_text"]),
                str(item.get("source", "direct")),
            )
            for item in payload.get("concepts", ())
        ),
        candidate_item_ids=tuple(str(value) for value in payload.get("candidate_item_ids", ())),
        inflow_candidate_item_ids=tuple(
            str(value) for value in payload.get("inflow_candidate_item_ids", ())
        ),
        outflow_candidate_item_ids=tuple(
            str(value) for value in payload.get("outflow_candidate_item_ids", ())
        ),
        quality=EvidenceQuality(int(payload.get("quality_score", 0))),
        semantic=str(payload.get("semantic", "")),
        basis=str(payload.get("basis", "")),
        unresolved_slots=tuple(
            AccountPathSlot(
                int(item["level_index"]),
                str(item["node_text"]),
                tuple(str(value) for value in item.get("allowed_concepts", ())),
                tuple(str(value) for value in item.get("allowed_relations", ())),
            )
            for item in payload.get("unresolved_slots", ())
        ),
        matched_rule_ids=tuple(str(value) for value in payload.get("matched_rule_ids", ())),
        relations=tuple(
            AccountPathRelation(
                int(item["parent_level_index"]),
                int(item["child_level_index"]),
                str(item["relation"]),
                str(item.get("source", "agent")),
            )
            for item in payload.get("relations", ())
        ),
        contradictions=tuple(
            AccountPathContradiction(
                str(item.get("rule_id", "")),
                int(item.get("parent_level_index", 0)),
                int(item.get("child_level_index", 0)),
                str(item.get("parent_node_text", "")),
                str(item.get("child_node_text", "")),
                str(item.get("parent_concept", "")),
                str(item.get("child_concept", "")),
                str(item.get("description", "")),
                str(item.get("explanation", "")),
            )
            for item in payload.get("contradictions", ())
        ),
    )


def _dictionary_from_state(state: Mapping[str, object]) -> AccountDictionary:
    """由运行状态中的企业专属自定义条目 + 内置通用词典，合并出本次分类所用的语义词典。"""
    common = load_common_dictionary(PROJECT_ROOT)
    dictionary_state = state.get("account_dictionary", {})
    if dictionary_state and dictionary_state.get("schema_version") != "2.0.0":
        raise RuntimeError("旧版科目路径语义结果不能用于当前规则，请重新执行科目扫描")
    valid = dictionary_state.get("valid_results", ())
    custom_entries = tuple(
        AccountSemanticEntry(
            account=str(item["account"]),
            semantic=str(item.get("semantic", "")),
            item_id=(
                str(item.get("candidate_item_ids", ())[0])
                if len(item.get("candidate_item_ids", ())) == 1
                else ""
            ),
            basis=str(item.get("basis", "")),
            confidence="",
            layer="runtime",
            note_id=str(item.get("note_id", "")),
            inflow_item_id=(
                str(item.get("inflow_candidate_item_ids", ())[0])
                if len(item.get("inflow_candidate_item_ids", ())) == 1
                else ""
            ),
            outflow_item_id=(
                str(item.get("outflow_candidate_item_ids", ())[0])
                if len(item.get("outflow_candidate_item_ids", ())) == 1
                else ""
            ),
            classification_facts=tuple(
                str(value) for value in item.get("classification_facts", ())
            ),
            candidate_item_ids=tuple(
                str(value) for value in item.get("candidate_item_ids", ())
            ),
            inflow_candidate_item_ids=tuple(
                str(value) for value in item.get("inflow_candidate_item_ids", ())
            ),
            outflow_candidate_item_ids=tuple(
                str(value) for value in item.get("outflow_candidate_item_ids", ())
            ),
            quality_score=int(item.get("quality_score", 0)),
            contradictions=tuple(
                str(
                    value.get("explanation", "")
                    if isinstance(value, Mapping)
                    else value
                )
                for value in item.get("contradictions", ())
            ),
        )
        for item in valid
    )
    return merge_dictionaries(common, AccountDictionary(custom_entries))


def _summary_result_to_dict(result: SummarySemanticResult) -> dict[str, object]:
    return {
        "summary": result.summary,
        "status": result.status,
        "spans": [asdict(span) for span in result.spans],
        "candidate_item_ids": list(result.candidate_item_ids),
        "quality": result.quality.value,
        "reason": result.reason,
        "unresolved_slots": list(result.unresolved_slots),
        "unexplained_spans": [asdict(span) for span in result.unexplained_spans],
    }


def _summary_result_from_dict(payload: Mapping[str, object]) -> SummarySemanticResult:
    return SummarySemanticResult(
        summary=str(payload["summary"]),
        status=str(payload["status"]),
        spans=tuple(
            SummarySpan(
                slot=str(span["slot"]),
                text=str(span["text"]),
                start=int(span["start"]),
                end=int(span["end"]),
                source=str(span.get("source", "rule")),
                value=str(span.get("value", "")),
            )
            for span in payload.get("spans", ())
        ),
        candidate_item_ids=tuple(
            str(value) for value in payload.get("candidate_item_ids", ())
        ),
        quality=EvidenceQuality(int(payload.get("quality", 0))),
        reason=str(payload.get("reason", "")),
        unresolved_slots=tuple(
            str(value) for value in payload.get("unresolved_slots", ())
        ),
        unexplained_spans=tuple(
            SummarySpan(
                slot=str(span.get("slot", "unexplained")),
                text=str(span["text"]),
                start=int(span["start"]),
                end=int(span["end"]),
                source=str(span.get("source", "rule")),
                value=str(span.get("value", "")),
            )
            for span in payload.get("unexplained_spans", ())
        ),
    )


def _summary_semantics_from_state(
    state: Mapping[str, object],
) -> dict[str, SummarySemanticResult]:
    payload = state.get("summary_semantics", {})
    return {
        result.summary: result
        for result in (
            _summary_result_from_dict(item) for item in payload.get("results", ())
        )
    }


def _write_dictionary_batches(run_dir: Path, tasks: Sequence[dict[str, object]]) -> dict[str, str]:
    digests: dict[str, str] = {}
    for index in range(0, len(tasks), 25):
        name = f"科目语义待判断_第{index // 25 + 1:02d}批.jsonl"
        _write_trace_jsonl(run_dir, name, tasks[index : index + 25])
        digests[name] = hashlib.sha256((_trace_dir(run_dir) / name).read_bytes()).hexdigest()
    return digests


def confirm_company_notes(
    run_dir: Path,
    entries: Sequence[Mapping[str, object]],
) -> StageResult:
    """登记经用户确认的公司特殊规则清单（B9）。

    无 --notes 文本时也可直接口述登记。只有采用中的规则生效；
    规则停用、替代或变更时，已依赖它的词典和分类结果立即失效。
    """
    state = _load_state(run_dir)
    _assert_inputs_unchanged(state)
    previous_active = {
        str(note.get("note_id", "")): dict(note)
        for note in state.get("company_notes", ())
    }
    validated: list[dict[str, object]] = []
    seen_note_ids: set[str] = set()
    for index, item in enumerate(entries):
        text = str(item.get("内容", "")).strip()
        if not text:
            raise ValueError(f"公司特殊规则第 {index + 1} 条缺少内容")
        note_id = str(item.get("note_id") or f"NOTE-{index + 1:02d}").strip()
        if re.fullmatch(r"NOTE-\d{2}", note_id) is None:
            raise ValueError(f"公司特殊规则编号必须使用唯一的 NOTE-xx 格式：{note_id}")
        if note_id in seen_note_ids:
            raise ValueError(f"公司特殊规则编号重复：{note_id}")
        seen_note_ids.add(note_id)
        previous = previous_active.get(note_id, {})
        status = str(item.get("状态", "") or previous.get("状态", "采用"))
        if status not in {
            "采用",
            "长期采用",
            "仅本次采用",
            "冲突未采用",
            "已停用",
            "已被替代",
        }:
            raise ValueError(
                f"公司特殊规则第 {index + 1} 条状态非法：{status}"
            )
        def value_or_previous(key: str, default: object) -> object:
            return item[key] if key in item else previous.get(key, default)

        terms = (
            item.get("涉及科目或词")
            if "涉及科目或词" in item
            else item.get("涉及科目")
            if "涉及科目" in item
            else previous.get("涉及科目或词", ())
        )

        def list_value(value: object) -> list[object]:
            if value in (None, ""):
                return []
            return list(value) if isinstance(value, (list, tuple)) else [value]

        record = {
            "note_id": note_id,
            "内容": text,
            "涉及科目或词": list(terms)
            if isinstance(terms, (list, tuple))
            else [str(terms)],
            "建议处理": str(value_or_previous("建议处理", "")),
            "依据": str(value_or_previous("依据", "")),
            "规则类型": str(value_or_previous("规则类型", "")),
            "状态": status,
            "规则版本": int(value_or_previous("规则版本", 1)),
            "运行编号": str(value_or_previous("运行编号", state["run_id"])),
            "适用主体": str(value_or_previous("适用主体", "本次运行主体")),
            "适用期间": str(value_or_previous("适用期间", "本次运行期间")),
            "原始证据示例": str(value_or_previous("原始证据示例", "")),
            "判断理由": str(
                value_or_previous("判断理由", item.get("依据", ""))
            ),
            "确认人": str(value_or_previous("确认人", "用户确认")),
            "确认时间": str(
                value_or_previous(
                    "确认时间", datetime.now(timezone.utc).isoformat()
                )
            ),
            "替代规则编号": str(value_or_previous("替代规则编号", "")),
            "影响业务组成": list_value(
                value_or_previous("影响业务组成", ())
            ),
            "影响金额分": int(value_or_previous("影响金额分", 0)),
        }
        for key in (
            "适用完整路径",
            "适用标准一级科目",
            "适用中间层级",
            "适用末级明细",
            "适用摘要词",
            "适用公司别名",
        ):
            values = value_or_previous(key, ())
            record[key] = [str(value) for value in list_value(values)]
        if previous and "规则版本" not in item:
            ignored_for_version = {"规则版本", "确认人", "确认时间"}
            changed = any(
                record.get(key) != previous.get(key)
                for key in set(record) | set(previous)
                if key not in ignored_for_version
            )
            record["规则版本"] = int(previous.get("规则版本", 1)) + int(changed)
            if changed:
                record["确认人"] = str(item.get("确认人", "用户确认"))
                record["确认时间"] = str(
                    item.get("确认时间", datetime.now(timezone.utc).isoformat())
                )
        validated.append(record)
    current_active = {
        str(note.get("note_id", "")): note
        for note in validated
    }
    changed_note_ids = sorted(
        note_id
        for note_id in set(previous_active) | set(current_active)
        if previous_active.get(note_id) != current_active.get(note_id)
    )
    dependency_keys = (
        "account_dictionary",
        "classification_summary",
        "components",
        "decisions",
        "source_allocations",
        "materiality_assessments",
        "ai_tasks",
        "structured_ai_validation",
        "human_decisions",
        "consistency_groups",
        "consistency_resolution",
        "reconciliation",
        "rough_reconciliation",
        "internal_transfers",
        "final_readiness",
        "overall_status",
        "workbook_path",
        "standardized_evidence_profiles",
        "semantic_account_paths",
    )
    invalidated = [key for key in dependency_keys if key in state]
    if changed_note_ids and invalidated:
        for key in invalidated:
            state.pop(key, None)
        state["account_dictionary_completed"] = False
        state["note_dependency_rebuild"] = {
            "changed_note_ids": changed_note_ids,
            "invalidated_results": invalidated,
            "reason": "公司特殊规则变更，依赖结果已失效，必须重建科目语义和分类",
        }
        state["stage"] = (
            "cash_scope_confirmed" if "cash_scope" in state else "waiting_cash_scope"
        )
    state["company_notes"] = validated
    state["company_notes_confirmed"] = True
    _save_state(run_dir, state)
    _write_trace_json(run_dir, "公司规则登记.json", validated)
    return StageResult(
        str(state["run_id"]), Path(run_dir), "company_notes", "completed", "执行科目语义确认"
    )


def _write_summary_batches(run_dir: Path, tasks: Sequence[dict[str, object]]) -> dict[str, str]:
    digests: dict[str, str] = {}
    for index in range(0, len(tasks), 25):
        name = f"摘要语义待判断_第{index // 25 + 1:02d}批.jsonl"
        _write_trace_jsonl(run_dir, name, tasks[index : index + 25])
        digests[name] = hashlib.sha256((_trace_dir(run_dir) / name).read_bytes()).hexdigest()
    return digests


def _standard_basis_matches_items(
    text: str,
    item_ids: Sequence[str],
    item_by_id: Mapping[str, object],
) -> bool:
    """准则依据必须可追查，并且逐项对应本次选择的正表项目。"""
    basis = (text or "").strip()
    selected = tuple(dict.fromkeys(item_id for item_id in item_ids if item_id))
    if not selected or validate_basis_text(basis) is not None:
        return not selected
    if "准则" not in basis and "应用指南" not in basis:
        return False
    for item_id in selected:
        item = item_by_id.get(item_id)
        item_name = str(getattr(item, "name", ""))
        if item_id not in basis and (not item_name or item_name not in basis):
            return False
        if "应用指南" in basis:
            continue
        expected_clause = {
            "CFO": "第十条",
            "CFI": "第十三条",
            "CFF": "第十五条",
        }.get(item_id.split("-", 1)[0], "")
        lease_clause = (
            item_id == "CFF-06"
            and "企业会计准则第21号" in basis
            and "第五十三条" in basis
        )
        if expected_clause not in basis and not lease_clause:
            return False
    return True


def _write_dictionary_doc(
    run_dir: Path,
    valid: Sequence[dict[str, object]],
    company_notes: Sequence[Mapping[str, object]] = (),
    coverage: Mapping[str, object] | None = None,
) -> None:
    lines = [
        "# 科目语义词典说明",
        "",
        "本文件按完整父路径展示本次运行的固定语义结果；覆盖统计只用于完善规则，不参与分类、评分、重要性或人工门禁。",
        "",
    ]
    if coverage:
        path_counts = dict(coverage.get("path_counts", {}))
        component_counts = dict(coverage.get("component_counts", {}))
        component_amounts = dict(coverage.get("component_absolute_amount_cent", {}))
        lines.extend(
            [
                "## 规则覆盖情况",
                "",
                f"- 完整路径总数：{coverage.get('path_total', 0)}",
                f"- 业务组成总数：{coverage.get('component_total', 0)}",
                "",
                "| 状态 | 路径数 | 业务组成笔数 | 绝对金额（元） |",
                "|---|---:|---:|---:|",
            ]
        )
        for status in ("固定规则完整解释", "Agent补充", "部分解释", "冲突", "未识别"):
            lines.append(
                f"| {status} | {path_counts.get(status, 0)} | "
                f"{component_counts.get(status, 0)} | "
                f"{int(component_amounts.get(status, 0)) / 100:,.2f} |"
            )
        pending_paths = tuple(coverage.get("pending_paths", ()))
        if pending_paths:
            lines.extend(
                [
                    "",
                    "### 高频或高金额待补路径",
                    "",
                    "| 完整路径 | 状态 | 业务组成笔数 | 绝对金额（元） |",
                    "|---|---|---:|---:|",
                ]
            )
            for item in pending_paths:
                lines.append(
                    f"| {item.get('account', '')} | {item.get('status', '')} | "
                    f"{item.get('component_count', 0)} | "
                    f"{int(item.get('absolute_amount_cent', 0)) / 100:,.2f} |"
                )
        lines.extend(["", "## 完整路径明细", ""])
    lines.append(
        "| 客户原完整路径 | 客户一级科目 | 标准一级科目 | 中间层级 | 末级明细 | "
        "规范化路径 | 科目语义 | 疑似现金流项目 | 固定质量 | 节点解释 | 未识别节点 | "
        "事实依据 | 适用NOTE | 解释状态 |"
    )
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    source_names = {
        "direct": "直接识别",
        "parent_inheritance": "继承父属性",
        "neutral": "中性限定",
        "agent": "Agent补充",
    }
    for item in valid:
        levels = split_account_levels(str(item["account"]))
        originals = item.get("original_paths", ()) or (item["account"],)
        node_explanations = "；".join(
            f"第{int(concept.get('level_index', 0)) + 1}层“{concept.get('node_text', '')}”="
            f"{concept.get('concept', '')}（{source_names.get(str(concept.get('source', '')), concept.get('source', ''))}）"
            for concept in item.get("concepts", ())
        ) or "无直接、继承或中性解释"
        unresolved_nodes = "；".join(
            f"第{int(slot.get('level_index', 0)) + 1}层“{slot.get('node_text', '')}”"
            for slot in item.get("unresolved_slots", ())
        ) or "无"
        if item.get("candidate_item_ids"):
            item_display = "候选：" + "、".join(item["candidate_item_ids"])
        elif any(
            item.get(key)
            for key in (
                "inflow_candidate_item_ids",
                "outflow_candidate_item_ids",
            )
        ):
            inflow = "、".join(item.get("inflow_candidate_item_ids", ()))
            outflow = "、".join(item.get("outflow_candidate_item_ids", ()))
            item_display = f"流入：{inflow}；流出：{outflow}"
        else:
            item_display = "已识别但不指向特定项目"
        lines.append(
            f"| {'、'.join(str(value) for value in originals)} | "
            f"{item.get('customer_level1', levels[0] if levels else '')} | "
            f"{item.get('standard_level1', levels[0] if levels else '')} | "
            f"{' / '.join(levels[1:-1])} | {levels[-1] if levels else ''} | {item['account']} | "
            f"{item.get('semantic', '')} | "
            f"{item_display} | "
            f"{item.get('quality_score', 0)} | {node_explanations} | {unresolved_nodes} | "
            f"{item.get('basis', '')} | "
            f"{item.get('note_id', '')} | {item.get('status', '')} |"
        )
    if company_notes:
        # 复核修复：公司特殊规则分"已采用"与"冲突未采用（仅说明，不生效）"两节列示
        adopted = [note for note in company_notes if company_note_is_active(note)]
        declined = [note for note in company_notes if not company_note_is_active(note)]
        lines.append("")
        lines.append("## 公司特殊规则")
        for heading, notes in (("### 已采用", adopted), ("### 冲突未采用（仅说明，不生效）", declined)):
            if notes:
                lines.append(heading)
                for note in notes:
                    lines.append(
                        f"- {note.get('note_id', '')}：{note.get('内容', '')}（涉及科目或词："
                        f"{'、'.join(note.get('涉及科目或词', ()) or ())}；建议处理：{note.get('建议处理', '')}）"
                    )
    (Path(run_dir) / "科目语义词典说明.md").write_text(
        "\n".join(lines) + "\n", encoding="utf-8-sig"
    )


def _semantic_components_after_component_build(
    state: Mapping[str, object],
    entries: Sequence[NormalizedEntry],
) -> tuple[CashflowComponent, ...]:
    """独立扫描入口按正式现金范围和结构选择重建业务组成。"""
    scope = _scope_from_dict(state["cash_scope"])
    if find_cash_row_cleanup_requests(entries, scope):
        raise RuntimeError("现金分录仍无法可靠识别，请先执行分类并完成清洗门禁")
    entries_by_file: dict[str, list[NormalizedEntry]] = {}
    for entry in entries:
        entries_by_file.setdefault(entry.source.file_id, []).append(entry)
    single_sided_file_ids = frozenset(
        file_id
        for file_id, file_entries in entries_by_file.items()
        if (
            (profile := infer_evidence_profile(file_entries)).has_flow_amount
            and profile.has_flow_item
        )
    )
    build = build_cashflow_components(
        entries,
        scope,
        single_sided_file_ids=single_sided_file_ids,
        structure_selections={
            str(voucher_key): tuple(str(value) for value in selected)
            for voucher_key, selected in dict(
                state.get("component_structure_selections", {})
            ).items()
        },
        structure_selection_basis={
            str(voucher_key): str(value)
            for voucher_key, value in dict(
                state.get("component_structure_selection_basis", {})
            ).items()
        },
        structure_plan_selections=state.get("component_structure_plan_selections", {}),
        structure_agent_plans=state.get("component_structure_agent_plans", {}),
    )
    return tuple(c for c in build.components if "structure_pending" not in c.anomalies)


def _semantic_account_paths_after_component_build(
    state: Mapping[str, object],
    entries: Sequence[NormalizedEntry],
) -> tuple[str, ...]:
    components = _semantic_components_after_component_build(state, entries)
    return tuple(
        sorted(
            {
                path
                for component in components
                for path in component.counterpart_accounts
                if path.strip()
            }
        )
    )


def _account_dictionary_coverage(
    components: Sequence[CashflowComponent],
    results: Sequence[AccountPathSemanticResult],
) -> dict[str, object]:
    """覆盖统计只用于补规则，不参与分类、评分、重要性或门禁。"""
    result_by_path = {item.account: item for item in results}
    statuses = (
        "固定规则完整解释",
        "Agent补充",
        "部分解释",
        "冲突",
        "未识别",
    )
    path_counts = {
        status: sum(item.status == status for item in results) for status in statuses
    }
    rank = {status: index for index, status in enumerate(statuses)}
    component_counts = {status: 0 for status in statuses}
    component_amounts = {status: 0 for status in statuses}
    path_usage: dict[str, list[int]] = {}
    for component in components:
        component_statuses = [
            result_by_path[path].status
            for path in component.counterpart_accounts
            if path in result_by_path
        ]
        status = (
            max(component_statuses, key=lambda value: rank.get(value, len(rank)))
            if component_statuses
            else "未识别"
        )
        component_counts[status] += 1
        component_amounts[status] += abs(component.cash_delta_cent)
        for path in dict.fromkeys(component.counterpart_accounts):
            usage = path_usage.setdefault(path, [0, 0])
            usage[0] += 1
            usage[1] += abs(component.cash_delta_cent)
    pending = [
        {
            "account": path,
            "status": result_by_path[path].status,
            "component_count": values[0],
            "absolute_amount_cent": values[1],
        }
        for path, values in path_usage.items()
        if path in result_by_path
        and result_by_path[path].status not in {"固定规则完整解释", "Agent补充"}
    ]
    pending.sort(
        key=lambda item: (-int(item["absolute_amount_cent"]), -int(item["component_count"]), str(item["account"]))
    )
    return {
        "path_total": len(results),
        "path_counts": path_counts,
        "component_total": len(components),
        "component_counts": component_counts,
        "component_absolute_amount_cent": component_amounts,
        "pending_paths": pending[:20],
    }


def _same_side_originals_by_standard(
    entries: Sequence[NormalizedEntry],
    standard_paths: set[str],
) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for entry in entries:
        for name, original in (
            (entry.account_name, entry.original_account_name),
            (entry.counterpart_name, entry.original_counterpart_name),
        ):
            if name not in standard_paths:
                continue
            raw = original or name
            if not raw:
                continue
            bucket = result.setdefault(name, [])
            if raw not in bucket:
                bucket.append(raw)
    return result


def _component_path_pairs(
    component: CashflowComponent,
    voucher_entries: Sequence[NormalizedEntry],
) -> tuple[tuple[str, str], ...]:
    originals = _same_side_originals_by_standard(voucher_entries, set(component.counterpart_accounts))
    return tuple(
        (raw, standard)
        for standard in component.counterpart_accounts
        for raw in (originals.get(standard) or [standard])
    )


def scan_accounts(run_dir: Path) -> dict[str, object]:
    """扫描本次运行全部完整对方科目路径，生成一般及企业专属语义任务。"""
    state = _load_state(run_dir)
    _assert_inputs_unchanged(state)
    if "cash_scope" not in state:
        raise RuntimeError("请确认现金范围后继续")
    if (state.get("company_notes_raw") and not state.get("company_notes")
            and not state.get("company_notes_confirmed")):
        return {"status": "待确认公司特殊规则", "missing": 0}
    entries = _standardized_entries_from_state(state)
    components = _semantic_components_after_component_build(state, entries)
    all_paths = tuple(
        sorted(
            {
                path
                for component in components
                for path in component.counterpart_accounts
                if path.strip()
            }
        )
    )
    state["semantic_account_paths"] = list(all_paths)
    originals_by_standard = _same_side_originals_by_standard(entries, set(all_paths))
    rules = load_account_semantic_rules(PROJECT_ROOT)
    analyses = tuple(analyze_account_path(path, rules) for path in all_paths)
    valid: list[dict[str, object]] = []
    tasks: list[dict[str, object]] = []
    base_results: list[dict[str, object]] = []
    adopted_notes = [
        note for note in state.get("company_notes", ()) if company_note_is_active(note)
    ]
    for result in analyses:
        account_path = result.account
        levels = split_account_levels(account_path)
        original_paths = tuple(originals_by_standard.get(account_path, ())) or (account_path,)
        metadata = {
            "original_path": account_path,
            "standard_level1": levels[0] if levels else "",
            "original_paths": list(original_paths),
            "customer_level1": (
                split_account_levels(original_paths[0])[0]
                if original_paths and split_account_levels(original_paths[0])
                else (levels[0] if levels else "")
            ),
        }
        record = {**_account_path_result_to_dict(result), **metadata}
        base_results.append(record)
        if not result.unresolved_slots:
            valid.append(record)
            continue
        task = {
            "task_id": stable_id("ACC", account_path),
            **build_account_agent_task(result),
            **metadata,
        }
        if adopted_notes:
            relevant = [
                f"{note.get('note_id', '')}：{note.get('内容', '')}"
                for note in adopted_notes
                if company_note_applies(note, "", (account_path,))
            ]
            if relevant:
                task["company_notes"] = relevant
        tasks.append(task)
    prior_dictionary = state.get("account_dictionary")
    prior_dictionary = prior_dictionary if isinstance(prior_dictionary, Mapping) else {}
    task_ids_now = {task["task_id"] for task in tasks}
    prior_task_results = {
        str(item["task_id"]): item
        for item in prior_dictionary.get("valid_results", ())
        if isinstance(item, Mapping)
        and item.get("task_id")
        and str(item["task_id"]) in task_ids_now
    }
    pending_tasks = [
        task for task in tasks if task["task_id"] not in prior_task_results
    ]
    all_valid = [*valid, *prior_task_results.values()]
    prior_locations = prior_dictionary.get("import_locations", {})
    kept_locations = (
        {str(k): v for k, v in prior_locations.items() if str(k) in task_ids_now}
        if isinstance(prior_locations, Mapping) else {}
    )
    state["account_dictionary"] = {
        "schema_version": "2.0.0",
        "tasks": tasks,
        "base_results": base_results,
        "valid_results": all_valid,
        "missing_ids": [task["task_id"] for task in pending_tasks],
        "import_locations": kept_locations,
        "coverage": _account_dictionary_coverage(components, analyses),
    }
    state["account_dictionary_completed"] = not pending_tasks
    if pending_tasks:
        state["account_dictionary"]["batch_sha256"] = _write_dictionary_batches(run_dir, pending_tasks)
        state["stage"] = "waiting_dictionary"
    else:
        state["stage"] = "dictionary_completed"
        _write_dictionary_doc(
            run_dir,
            all_valid,
            state.get("company_notes", ()),
            state["account_dictionary"]["coverage"],
        )
    _save_state(run_dir, state)
    return {
        "status": "待科目语义确认" if pending_tasks else "科目语义已齐备",
        "missing": len(pending_tasks),
    }


def _import_dictionary_results_legacy(run_dir: Path, result_path: Path) -> dict[str, object]:
    """校验并导入完整路径科目语义结果；全部有效后标记齐备并生成人读说明文档。"""
    state = _load_state(run_dir)
    _assert_inputs_unchanged(state)
    pending = state.get("account_dictionary")
    if not pending or not pending.get("tasks"):
        raise RuntimeError("尚未生成科目语义待判断任务，请先执行 scan-accounts")
    expected_by_id = {task["task_id"]: task for task in pending["tasks"]}
    # 复核修复：NOTE 编号必须指向已登记且"采用"的公司特殊规则
    adopted_note_ids = {
        str(note.get("note_id", ""))
        for note in state.get("company_notes", ())
        if company_note_is_active(note)
    }
    statement_items = tuple(
        item for item in load_rule_pack(PROJECT_ROOT).statement_items if item.is_leaf
    )
    leaf_ids = {item.item_id for item in statement_items}
    item_by_id = {item.item_id: item for item in statement_items}
    valid: list[dict[str, object]] = []
    missing: list[str] = []
    seen: set[str] = set()
    with Path(result_path).open("r", encoding="utf-8-sig") as source:
        for raw in source:
            line = raw.strip()
            if not line:
                continue
            record = json.loads(line)
            task_id = str(record.get("task_id", ""))
            account = str(record.get("account", ""))
            item_id = str(record.get("item_id", ""))
            candidate_item_ids = tuple(
                dict.fromkeys(
                    str(value) for value in record.get("candidate_item_ids", ())
                )
            )
            inflow_candidate_item_ids = tuple(
                dict.fromkeys(
                    str(value)
                    for value in record.get("inflow_candidate_item_ids", ())
                )
            )
            outflow_candidate_item_ids = tuple(
                dict.fromkeys(
                    str(value)
                    for value in record.get("outflow_candidate_item_ids", ())
                )
            )
            inflow_item_id = str(record.get("inflow_item_id", ""))
            outflow_item_id = str(record.get("outflow_item_id", ""))
            confidence = str(record.get("confidence", ""))
            basis = str(record.get("basis", ""))
            standard_basis = str(record.get("standard_basis", ""))
            semantic = str(record.get("semantic", ""))
            note_id = str(record.get("note_id", ""))
            facts = tuple(str(value) for value in record.get("classification_facts", ()))
            if task_id not in expected_by_id or task_id in seen:
                if task_id:
                    missing.append(task_id)
                continue
            # 复核修复：科目段必须与任务一致，防止结果错行、张冠李戴
            if account != expected_by_id[task_id]["account"]:
                missing.append(task_id)
                continue
            if any(
                value and value not in leaf_ids
                for value in (
                    item_id,
                    inflow_item_id,
                    outflow_item_id,
                    *candidate_item_ids,
                    *inflow_candidate_item_ids,
                    *outflow_candidate_item_ids,
                )
            ):
                missing.append(task_id)
                continue
            if (
                confidence not in {"high", "medium", "low"}
                or (
                    (
                        item_id
                        or inflow_item_id
                        or outflow_item_id
                        or candidate_item_ids
                        or inflow_candidate_item_ids
                        or outflow_candidate_item_ids
                    )
                    and not facts
                )
                or (
                    max(
                        len(candidate_item_ids),
                        len(inflow_candidate_item_ids),
                        len(outflow_candidate_item_ids),
                    )
                    > 1
                    and confidence != "low"
                )
                or (
                    candidate_item_ids
                    and (
                        item_id
                        or inflow_item_id
                        or outflow_item_id
                        or inflow_candidate_item_ids
                        or outflow_candidate_item_ids
                    )
                )
                or (inflow_item_id and inflow_candidate_item_ids)
                or (outflow_item_id and outflow_candidate_item_ids)
                or not _standard_basis_matches_items(
                    standard_basis,
                    (
                        item_id,
                        inflow_item_id,
                        outflow_item_id,
                        *candidate_item_ids,
                        *inflow_candidate_item_ids,
                        *outflow_candidate_item_ids,
                    ),
                    item_by_id,
                )
                or (
                    validate_basis_text(basis) is not None
                    and not path_basis_is_traceable(account, basis)
                )
                or refuses_general_semantic_judgment(
                    semantic,
                    basis,
                    item_id
                    or inflow_item_id
                    or outflow_item_id
                    or next(
                        iter(
                            candidate_item_ids
                            or inflow_candidate_item_ids
                            or outflow_candidate_item_ids
                        ),
                        "",
                    ),
                )
            ):
                missing.append(task_id)
                continue
            if note_id and note_id not in adopted_note_ids:
                missing.append(task_id)
                continue
            seen.add(task_id)
            valid.append(
                {
                    "task_id": task_id,
                    "account": account,
                    "semantic": semantic,
                    "item_id": item_id,
                    "inflow_item_id": inflow_item_id,
                    "outflow_item_id": outflow_item_id,
                    "candidate_item_ids": list(candidate_item_ids),
                    "inflow_candidate_item_ids": list(inflow_candidate_item_ids),
                    "outflow_candidate_item_ids": list(outflow_candidate_item_ids),
                    "confidence": confidence,
                    "basis": basis.strip(),
                    "standard_basis": standard_basis.strip(),
                    "note_id": note_id,
                    "classification_facts": list(facts),
                    "original_paths": list(expected_by_id[task_id].get("original_paths", ())),
                    "customer_level1": str(expected_by_id[task_id].get("customer_level1", "")),
                    "standard_level1": str(expected_by_id[task_id].get("standard_level1", "")),
                }
            )
    missing.extend(task_id for task_id in expected_by_id if task_id not in seen)
    if missing:
        return {"status": "AI 未完成", "missing_ids": sorted(set(missing))}
    pending["valid_results"] = valid
    pending["missing_ids"] = []
    state["account_dictionary"] = pending
    state["account_dictionary_completed"] = True
    state["stage"] = "dictionary_completed"
    _write_dictionary_doc(run_dir, valid, state.get("company_notes", ()))
    _save_state(run_dir, state)
    return {"status": "科目语义已导入", "count": len(valid)}


def _load_128k_semantic_packet(
    run_dir: Path,
    state: Mapping[str, object],
    *,
    packet_prefix: str,
    expected_ids: set[str],
    unfinished_ids: set[str],
    expected_batch_sha256: Mapping[str, object] | None = None,
) -> tuple[Path, set[str]]:
    """核对128K活动调度包确为当前原始待判断批次原件且未被改动；允许同包分次导入剩余项。"""
    scheduler_state = _load_128k_business_scheduler(run_dir, state)
    active = scheduler_state.get("active_dispatch")
    if not isinstance(active, Mapping):
        raise RuntimeError(
            "128K当前无活动调度，禁止无调度或跨包批量导入语义结果；"
            "请先执行 scripts/串行上下文调度.py 开始对应当前待判断任务包后再导入"
        )
    raw_packet = Path(str(active.get("packet_path", "") or ""))
    packet_name = raw_packet.name
    resolved_packet = raw_packet.resolve()
    expected_path = (_trace_dir(run_dir) / packet_name).resolve()
    name_ok = re.fullmatch(rf"{re.escape(packet_prefix)}第\d+批\.jsonl", packet_name) is not None
    if not name_ok or resolved_packet != expected_path or not resolved_packet.is_file():
        raise RuntimeError(
            f"活动调度任务包不是留痕目录下对应的{packet_prefix}原始任务包文件（禁止同名异目录、伪造或跨类型导入）；"
            "请恢复或重新开始对应当前待判断任务包"
        )
    actual_sha = hashlib.sha256(resolved_packet.read_bytes()).hexdigest()
    if not actual_sha or actual_sha != str(active.get("packet_sha256", "") or ""):
        raise RuntimeError("活动调度原始任务包哈希与开始时记录不一致，文件可能已被改动；请核对原包并恢复调度后导入")
    if expected_batch_sha256 and (
        packet_name not in expected_batch_sha256 or actual_sha != str(expected_batch_sha256[packet_name])
    ):
        raise RuntimeError("活动调度任务包文件名不属于本次派发的原始批次或原文件内容已改动；请核对原包并恢复调度后导入")
    packet_rows = _read_jsonl_records(resolved_packet)[0]
    packet_ids = {str(rec.get("task_id")) for _, rec in packet_rows if rec.get("task_id")}
    if not packet_ids or not packet_ids.issubset(expected_ids) or not (packet_ids & unfinished_ids):
        raise RuntimeError("活动调度原始任务包内编号不属于当前语义待办或已全部完成；请核对并重新开始对应当前待判断任务包")
    dispatch_tid = str(active.get("task_id", "") or "")
    if dispatch_tid and dispatch_tid not in packet_ids:
        raise RuntimeError("活动调度任务编号不在对应原始任务包内，禁止导入")
    return resolved_packet, packet_ids


def _semantic_batch_reminders(batch_records: Sequence[Mapping[str, object]]) -> list[str]:
    """只对批量敷衍模式给简短提醒，不改动任何结果或拒收。"""
    reminders: list[str] = []
    summaries = {str(r.get("summary", "")) for r in batch_records if str(r.get("summary", ""))}
    if (
        len(summaries) >= 3
        and len(batch_records) >= 3
        and all(str(r.get("outcome")) == "source_insufficient" for r in batch_records)
    ):
        reminders.append("提醒：本次多条不同摘要全部填写为原文依据不足，请确认已逐条核对原文；真实依据不足可正常提交，结果不受影响")
    groups: dict[tuple[object, ...], set[str]] = {}
    for row in batch_records:
        groups.setdefault((str(row.get("outcome", "")), row.get("slot_key", ())), set()).add(
            str(row.get("summary", ""))
        )
    if any(len(group_summaries) >= 3 and key[1] for key, group_summaries in groups.items()):
        reminders.append("提醒：多条不同摘要提交了完全相同的槽位结论，疑似模板化同答，请核对是否逐条依据原文判断；本次结果不变")
    return reminders


def _semantic_row_fingerprint(packet_sha: str, record: Mapping[str, object]) -> str:
    raw = json.dumps({"packet": packet_sha, "row": record}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def import_dictionary_results(
    run_dir: Path,
    result_path: Path,
    *,
    execution_windows: Sequence[Mapping[str, object]] | None = None,
    session_id: str | None = None,
) -> dict[str, object]:
    """导入受限节点概念；候选和质量始终由固定程序重新计算。"""
    state = _load_state(run_dir)
    _assert_inputs_unchanged(state)
    pending = state.get("account_dictionary")
    if not pending or pending.get("schema_version") != "2.0.0":
        raise RuntimeError("旧版科目路径语义答案不兼容，请重新执行 scan-accounts")
    tasks = tuple(pending.get("tasks", ()))
    if not tasks:
        raise RuntimeError("尚未生成科目路径待判断任务，请先执行 scan-accounts")
    expected_by_id = {str(task["task_id"]): task for task in tasks}
    base_by_account = {
        str(item["account"]): item for item in pending.get("base_results", ())
    }
    rules = load_account_semantic_rules(PROJECT_ROOT)
    prior_valid = list(pending.get("valid_results", ()))
    base_valid = [item for item in prior_valid if not item.get("task_id")]
    task_valid = {str(item["task_id"]): item for item in prior_valid if item.get("task_id")}
    locations = dict(pending.get("import_locations", {}))
    semantic_packet_path: Path | None = None
    semantic_packet_ids: set[str] = set()
    if state.get("context_mode") == "128K" and not state.get("account_dictionary_completed"):
        unfinished_dict_tasks = [t for t in tasks if str(t["task_id"]) not in task_valid]
        semantic_packet_path, semantic_packet_ids = _load_128k_semantic_packet(
            run_dir, state,
            packet_prefix="科目语义待判断_",
            expected_ids=set(expected_by_id),
            unfinished_ids={str(t["task_id"]) for t in unfinished_dict_tasks},
            expected_batch_sha256=pending.get("batch_sha256"),
        )
    packet_sha = hashlib.sha256(semantic_packet_path.read_bytes()).hexdigest() if semantic_packet_path is not None else ""
    prev_error_fps = {str(k): str(v) for k, v in dict(pending.get("error_row_fps", {}) if isinstance(pending.get("error_row_fps"), Mapping) else {}).items()}
    first_row_by_task: dict[str, dict[str, object]] = {}
    rows, errors = _read_jsonl_records(result_path)
    seen: set[str] = set()
    allowed_fields = {"task_id", "account", "node_concepts", "relations"}
    for line_no, record in rows:
        task_id = str(record.get("task_id", ""))
        task = expected_by_id.get(task_id)
        if task is None:
            errors.append(_row_error(line_no, task_id, f"任务编号不属于当前科目语义待办：{task_id or '空'}", "只提交当前scan-accounts任务清单中的task_id"))
            continue
        if semantic_packet_path is not None and task_id not in semantic_packet_ids:
            errors.append(_row_error(line_no, task_id, "任务不属于128K活动调度原始任务包，禁止跨包导入", "仅提交当前活动调度任务包内编号，其他批次先开始对应调度后分别导入"))
            continue
        if task_id in seen:
            errors.append(_row_error(line_no, task_id, "同一导入文件重复提交该科目任务", f"同一task_id仅保留一条有效记录，可定位任务：{task_id}"))
            continue
        seen.add(task_id)
        first_row_by_task.setdefault(task_id, record)
        extra = set(record).difference(allowed_fields)
        if extra:
            if extra.intersection({"item_id", "candidate_item_ids", "inflow_item_id", "outflow_item_id", "confidence", "quality", "score", "materiality", "action"}):
                raise ValueError("科目路径Agent不得返回项目、质量或分数")
            errors.append(_row_error(line_no, task_id, f"包含未允许字段：{'、'.join(sorted(extra))}", "仅保留task_id、account、node_concepts、relations"))
            continue
        if task_id in task_valid:
            errors.append(_row_error(line_no, task_id, f"科目任务已有已接受结果，不属于当前待办补交范围：{task_id}", "仅提交当前missing_ids中的待办科目任务"))
            continue
        if prev_error_fps.get(task_id) == _semantic_row_fingerprint(packet_sha, record):
            errors.append(_row_error(line_no, task_id, "同一任务在原任务包未变情况下重复提交相同错误结果，已停止重复处理并保留已接收结果", "停止原样重复提交；请核对原文与任务要求修正后仅提交修正内容"))
            continue
        account = str(record.get("account", ""))
        if account != str(task["account"]) or account not in base_by_account:
            errors.append(_row_error(line_no, task_id, f"account与任务科目不一致：{account}（应为{task['account']}）", "按该task_id对应的完整科目路径填写account"))
            continue
        try:
            base = _account_path_result_from_dict(base_by_account[account])
            merged = merge_account_agent_concepts(base, record, rules)
        except ValueError as exc:
            if "不得返回项目、质量或分数" in str(exc):
                raise
            errors.append(_row_error(line_no, task_id, str(exc), "只补未识别层级；节点文字与原文片段须回指原科目，概念和关系须在允许集合内"))
            continue
        except (TypeError, KeyError) as exc:
            errors.append(_row_error(line_no, task_id, f"节点概念或关系格式错误：{exc}", "node_concepts与relations使用字段完整的对象数组"))
            continue
        metadata = {
            key: value
            for key, value in base_by_account[account].items()
            if key in {"original_path", "original_paths", "customer_level1", "standard_level1"}
        }
        entry = {"task_id": task_id, **_account_path_result_to_dict(merged), **metadata}
        if task_id in task_valid and task_valid[task_id] != entry:
            errors.append(_row_error(line_no, task_id, "与已导入的科目语义结果冲突，拒绝重写", "保留首次有效结果；不要对已完成任务提交不同结论"))
            continue
        task_valid[task_id] = entry
        locations[task_id] = {"line": line_no, "file": Path(result_path).name}

    valid = [*base_valid, *task_valid.values()]
    missing = sorted(task_id for task_id in expected_by_id if task_id not in task_valid)
    pending["valid_results"] = valid
    pending["missing_ids"] = missing
    pending["import_locations"] = locations
    pending["error_row_fps"] = {
        tid: _semantic_row_fingerprint(packet_sha, first_row_by_task[tid])
        for tid in {str(e.get("task_id", "")) for e in errors if str(e.get("task_id", ""))}
        if tid in first_row_by_task
    }
    state["account_dictionary"] = pending
    if missing:
        _save_state(run_dir, state)
        return {"status": "AI 未完成", "missing_ids": missing, "errors": errors, "error_count": len(errors)}
    entries = _standardized_entries_from_state(state)
    components = _semantic_components_after_component_build(state, entries)
    final_results = tuple(_account_path_result_from_dict(item) for item in valid)
    coverage = _account_dictionary_coverage(components, final_results)
    pending["coverage"] = coverage
    pending["missing_ids"] = []
    state["account_dictionary_completed"] = True
    state["stage"] = "dictionary_completed"
    _write_dictionary_doc(run_dir, valid, state.get("company_notes", ()), coverage)
    _save_state(run_dir, state)
    return {"status": "科目语义已导入", "count": len(valid), "missing_ids": [], "errors": errors, "error_count": len(errors)}


def import_summary_results(
    run_dir: Path,
    result_path: Path,
    *,
    execution_windows: Sequence[Mapping[str, object]] | None = None,
    session_id: str | None = None,
) -> dict[str, object]:
    """导入受限Agent补充的原文槽位，候选和质量始终由固定程序重算。"""
    state = _load_state(run_dir)
    _assert_inputs_unchanged(state)
    pending = state.get("summary_semantics")
    if not pending or not pending.get("tasks"):
        raise RuntimeError("尚未生成摘要语义待判断任务，请先执行 classify")
    expected = {task["task_id"]: task for task in pending["tasks"]}
    rules = load_summary_rules(PROJECT_ROOT)
    results = {
        result.summary: result
        for result in (
            _summary_result_from_dict(item) for item in pending.get("results", ())
        )
    }
    prior_done_task_ids = {
        task_id
        for task_id, task in expected.items()
        if results.get(str(task["summary"])) is not None
        and results[str(task["summary"])].status in {"agent_complete", "agent_insufficient"}
    }
    semantic_packet_path: Path | None = None
    semantic_packet_ids: set[str] = set()
    if state.get("context_mode") == "128K" and not state.get("summary_semantics_completed"):
        unfinished_summary_tasks = [t for t in pending["tasks"] if str(t["task_id"]) not in prior_done_task_ids]
        semantic_packet_path, semantic_packet_ids = _load_128k_semantic_packet(
            run_dir, state,
            packet_prefix="摘要语义待判断_",
            expected_ids=set(expected),
            unfinished_ids={str(t["task_id"]) for t in unfinished_summary_tasks},
            expected_batch_sha256=pending.get("batch_sha256"),
        )
    batch_reminder_rows: list[dict[str, object]] = []
    seen: set[str] = set()
    packet_sha = hashlib.sha256(semantic_packet_path.read_bytes()).hexdigest() if semantic_packet_path is not None else ""
    prev_error_fps = {str(k): str(v) for k, v in dict(pending.get("error_row_fps", {}) if isinstance(pending.get("error_row_fps"), Mapping) else {}).items()}
    first_row_by_task: dict[str, dict[str, object]] = {}
    locations = dict(pending.get("import_locations", {}))
    rows, errors = _read_jsonl_records(result_path)
    for line_no, record in rows:
        task_id = str(record.get("task_id", ""))
        task = expected.get(task_id)
        if task is None:
            errors.append(_row_error(line_no, task_id, f"Agent结果任务编号不属于当前运行：{task_id or '空'}", "仅提交当前摘要待判断清单中的task_id"))
            continue
        if semantic_packet_path is not None and task_id not in semantic_packet_ids:
            errors.append(_row_error(line_no, task_id, "任务不属于128K活动调度原始任务包，禁止跨包导入", "仅提交当前活动调度任务包内编号，其他批次先开始对应调度后分别导入"))
            continue
        if task_id in prior_done_task_ids:
            if task_id not in seen:
                seen.add(task_id)
                errors.append(_row_error(line_no, task_id, f"摘要任务已有已接受结果，不属于当前待办补交范围：{task_id}", "仅提交当前missing_ids中的待办摘要任务"))
            continue
        if task_id in seen:
            errors.append(_row_error(line_no, task_id, f"同一导入文件包含重复摘要任务：{task_id}", "每个task_id仅提交一条结果，重复或冲突行不会覆盖已接受结果"))
            continue
        seen.add(task_id)
        first_row_by_task.setdefault(task_id, record)
        if prev_error_fps.get(task_id) == _semantic_row_fingerprint(packet_sha, record):
            errors.append(_row_error(line_no, task_id, "同一任务在原任务包未变情况下重复提交相同错误结果，已停止重复处理并保留已接收结果", "停止原样重复提交；请核对原文与未决槽位修正后仅提交修正内容"))
            continue
        try:
            base = analyze_summary(str(task["summary"]), rules)
            merged = merge_summary_agent_slots(base, record, rules)
        except ValueError as exc:
            if "不得返回" in str(exc):
                raise
            errors.append(_row_error(line_no, task_id, str(exc), "按该任务未决槽位与原文半开区间修正；确实无法解释时返回outcome=source_insufficient且spans=[]"))
            continue
        except (TypeError, KeyError) as exc:
            errors.append(_row_error(line_no, task_id, f"槽位字段格式错误：{exc}", "spans中每项提供合法的slot、value、text、start、end"))
            continue
        previous = results.get(merged.summary)
        if previous is not None and previous.status in {"agent_complete", "agent_insufficient"} and previous != merged:
            errors.append(_row_error(line_no, task_id, f"摘要任务存在相互冲突的重复结果，拒绝重写：{task_id}", "保留已接受的摘要结果；如需更正请先核对未决任务范围"))
            continue
        results[merged.summary] = merged
        locations[task_id] = {"line": line_no, "file": Path(result_path).name}
        batch_reminder_rows.append({
            "summary": merged.summary,
            "outcome": "source_insufficient" if record.get("outcome") == "source_insufficient" else "resolved",
            "slot_key": tuple(
                sorted(
                    (str(s.get("slot")), str(s.get("value", "")))
                    for s in (record.get("spans") or ()) if isinstance(s, Mapping)
                )
            ),
        })

    reminders = _semantic_batch_reminders(batch_reminder_rows)
    missing = sorted(
        task_id
        for task_id, task in expected.items()
        if results.get(str(task["summary"]), SummarySemanticResult(
            str(task["summary"]), "needs_agent", (), (), EvidenceQuality.INVALID, ""
        )).status
        not in {"agent_complete", "agent_insufficient"}
    )
    pending["results"] = [
        _summary_result_to_dict(result)
        for result in sorted(results.values(), key=lambda item: item.summary)
    ]
    pending["missing_ids"] = missing
    pending["import_locations"] = locations
    pending["error_row_fps"] = {
        tid: _semantic_row_fingerprint(packet_sha, first_row_by_task[tid])
        for tid in {str(e.get("task_id", "")) for e in errors if str(e.get("task_id", ""))}
        if tid in first_row_by_task
    }
    state["summary_semantics"] = pending
    if missing:
        _save_state(run_dir, state)
        return {"status": "AI 未完成", "missing_ids": missing, "errors": errors, "error_count": len(errors), "reminders": reminders}

    ordered = tuple(sorted(results.values(), key=lambda item: item.summary))
    validate_summary_batch(
        ordered,
        tuple(result.summary for result in ordered),
    )
    state["summary_semantics_completed"] = True
    state["summary_semantics_version"] = str(rules["schema_version"])
    state["stage"] = "summary_semantics_completed"
    _save_state(run_dir, state)
    return {"status": "摘要语义已导入", "count": len(ordered), "missing_ids": [], "errors": errors, "error_count": len(errors), "reminders": reminders}


def _structure_ai_task_from_dict(payload: Mapping[str, object]) -> StructureAITask:
    return StructureAITask(
        task_id=str(payload["task_id"]),
        voucher_key=str(payload["voucher_key"]),
        review_round=str(payload["review_round"]),
        candidate_entry_id_combinations=tuple(
            tuple(str(value) for value in combination)
            for combination in payload["candidate_entry_id_combinations"]
        ),
        context=str(payload["context"]),
        candidate_plan_ids=tuple(str(value) for value in payload.get("candidate_plan_ids", ())),
    )


def import_component_structure_ai_results(
    run_dir: Path,
    result_path: Path,
) -> dict[str, object]:
    state = _load_state(run_dir)
    _assert_inputs_unchanged(state)
    tasks = tuple(
        _structure_ai_task_from_dict(item)
        for item in state.get("component_structure_ai_tasks", ())
    )
    if not tasks:
        raise RuntimeError("当前没有待完成的业务组成AI任务")
    active_task_ids = {task.task_id for task in tasks}
    task_by_id = {task.task_id: task for task in tasks}
    prior_payloads = [item for item in state.get("component_structure_ai_results", ())
                      if item["task_id"] in active_task_ids]
    prior_by_id = {str(item["task_id"]): item for item in prior_payloads}
    rows, errors = _read_jsonl_records(result_path)
    seen: set[str] = set()
    new_payloads: list[dict[str, object]] = []
    lines_by_task: dict[str, list[tuple[int, dict[str, object]]]] = {}
    for line_no, record in rows:
        task_id = str(record.get("task_id", ""))
        if task_id not in active_task_ids:
            errors.append(_row_error(line_no, task_id, f"结构任务编号不属于当前待办：{task_id or '空'}", "仅提交当前业务组成AI任务的task_id"))
            continue
        if task_id in seen:
            errors.append(_row_error(line_no, task_id, "同一导入文件重复提交结构任务", "同一task_id仅保留一条有效结果，重复行已忽略"))
            continue
        seen.add(task_id)
        if task_id in prior_by_id:
            if _structure_business_key(record) == _structure_business_key(prior_by_id[task_id]):
                continue
            errors.append(_row_error(line_no, task_id, "与已导入的结构AI结果冲突，拒绝覆盖", "保留首次有效结果，不要重写已接受任务"))
            continue
        new_payloads.append(record)
        lines_by_task.setdefault(task_id, []).append((line_no, record))
    validation = validate_structure_ai_results(
        tasks,
        (*prior_payloads, *new_payloads),
    )
    now_iso = datetime.now(timezone.utc).isoformat()
    terminal = _register_ai_technical_attempts(
        state,
        new_payloads,
        validation.invalid_ids,
        (),
        (),
        state_prefix="component_structure_ai",
        allowed_ids=active_task_ids,
        received_at=now_iso,
        task_rounds={task.task_id: task.review_round for task in tasks},
    )
    for task_id in validation.invalid_ids:
        for line_no, record in lines_by_task.get(task_id, ()):
            reason, action = explain_structure_ai_failure(task_by_id[task_id], record)
            errors.append(_row_error(line_no, task_id, reason, action))
    pending = tuple(
        task_id for task_id in validation.missing_ids if task_id not in terminal
    )
    blocking_invalid = tuple(
        task_id for task_id in validation.invalid_ids if task_id not in terminal
    )
    blocking_duplicates = tuple(
        task_id for task_id in validation.duplicate_ids if task_id not in terminal
    )
    state["component_structure_ai_results"] = [
        asdict(item) for item in validation.valid_results
    ]
    state["component_structure_ai_validation"] = {
        "missing_ids": pending,
        "invalid_ids": blocking_invalid,
        "duplicate_ids": blocking_duplicates,
        "terminal_failure_ids": tuple(sorted(terminal)),
        "errors": errors,
    }
    if pending or blocking_invalid or blocking_duplicates:
        state["stage"] = "waiting_component_structure_ai"
        _save_state(run_dir, state)
        return {
            "status": "AI 未完成",
            "missing_ids": pending,
            "invalid_ids": blocking_invalid,
            "terminal_failure_ids": tuple(sorted(terminal)),
            "errors": errors,
            "error_count": len(errors),
        }

    tasks_by_voucher: dict[str, list[StructureAITask]] = {}
    results_by_voucher: dict[str, list[StructureAIResult]] = {}
    for task in tasks:
        tasks_by_voucher.setdefault(task.voucher_key, []).append(task)
    for result in validation.valid_results:
        results_by_voucher.setdefault(result.voucher_key, []).append(result)
    selected = {
        str(key): list(value)
        for key, value in dict(
            state.get("component_structure_selections", {})
        ).items()
    }
    basis = {
        str(key): str(value)
        for key, value in dict(
            state.get("component_structure_selection_basis", {})
        ).items()
    }
    followups: list[StructureAITask] = []
    user_requests: list[dict[str, object]] = []
    plan_selections = dict(state.get("component_structure_plan_selections", {}))
    for request in _reconcile_structure_requests(run_dir, state):
        voucher_key = str(request["voucher_key"])
        level = str(request["materiality_level"])
        voucher_tasks = tuple(tasks_by_voucher.get(voucher_key, ()))
        voucher_results = tuple(results_by_voucher.get(voucher_key, ()))
        if not voucher_tasks:
            user_requests.append(dict(request))
            continue
        resolution = resolve_structure_ai_request(
            request,
            level,
            voucher_tasks,
            voucher_results,
            terminal,
        )
        if resolution.status == "selected":
            if resolution.selected_plan_id:
                trial = {**plan_selections, voucher_key: resolution.selected_plan_id}
                build_cashflow_components(_standardized_entries_from_state(state), _scope_from_dict(state["cash_scope"]),
                                          structure_plan_selections=trial)
                plan_selections[voucher_key] = resolution.selected_plan_id
            else:
                selected[voucher_key] = list(resolution.selected_entry_ids)
            basis[voucher_key] = resolution.basis_type
        elif resolution.status in {"needs_second", "needs_c"}:
            review_round = "second" if resolution.status == "needs_second" else "C"
            new_task = build_structure_ai_tasks(
                request, level, (review_round,)
            )[0]
            if review_round == "C":
                history = [
                    {
                        "轮次": result.review_round,
                        "所选组合": result.selected_entry_ids,
                        "所选方案": result.selected_plan_id,
                        "把握": result.confidence,
                        "理由": result.reason,
                    }
                    for result in voucher_results
                    if result.review_round in {"A", "B"}
                ]
                new_task = replace(
                    new_task,
                    context=(
                        new_task.context
                        + "；既有互盲意见："
                        + json.dumps(history, ensure_ascii=False, separators=(",", ":"))
                        + "；只许整理和比较上述既有候选及理由，不得增加事实。"
                    ),
                )
            followups.append(new_task)
        else:
            enriched = dict(request)
            enriched["ai_review_history"] = [
                asdict(result) for result in voucher_results
            ]
            user_requests.append(enriched)
    if followups:
        all_tasks = (*tasks, *followups)
        state["component_structure_ai_tasks"] = [
            asdict(task) for task in all_tasks
        ]
        state["component_structure_selections"] = selected
        state["component_structure_selection_basis"] = basis
        state["component_structure_plan_selections"] = plan_selections
        _invalidate_structure_dependents(state)
        state["stage"] = "waiting_component_structure_ai"
        for batch_number in range(0, len(followups), 25):
            _write_trace_jsonl(
                run_dir,
                f"业务组成AI后续请求_第{batch_number // 25 + 1:02d}批.jsonl",
                followups[batch_number : batch_number + 25],
            )
        _save_state(run_dir, state)
        return {
            "status": "待AI继续判断业务组成",
            "missing": len(followups),
        }
    state["component_structure_selections"] = selected
    state["component_structure_selection_basis"] = basis
    state["component_structure_plan_selections"] = plan_selections
    _invalidate_structure_dependents(state)
    state["component_structure_requests"] = user_requests
    _retire_structure_tasks(state)
    state["stage"] = (
        "waiting_component_structure_confirmation"
        if user_requests
        else "component_structure_confirmed"
    )
    _save_state(run_dir, state)
    return {
        "status": "待确认业务组成" if user_requests else "业务组成AI判断已完成",
        "pending_user_count": len(user_requests),
    }


def confirm_component_structure(
    run_dir: Path,
    selections: Mapping[str, object],
) -> StageResult:
    """确认金额均可闭合时的业务组成组合；只能从系统列出的组合中选择。"""
    state = _load_state(run_dir)
    _assert_inputs_unchanged(state)
    audit = _structure_request_audit(run_dir, state)
    requests = tuple(_reconcile_structure_requests(run_dir, state))
    if not requests:
        if audit["missing"] or audit["unrecoverable"]:
            raise RuntimeError(_structure_tamper_message(audit))
        raise RuntimeError("当前没有待确认的业务组成")
    request_by_voucher = {
        str(item["voucher_key"]): item for item in requests
    }
    if not selections or not set(selections).issubset(request_by_voucher):
        if audit["missing"] or audit["unrecoverable"]:
            raise RuntimeError(_structure_tamper_message(audit))
        raise ValueError("必须选择既有待定业务组成，不能增加凭证")
    state["component_structure_requests"] = [dict(r) for r in requests]
    confirmed: dict[str, list[str]] = {}
    basis_by_voucher: dict[str, str] = {}
    agent_sys_notes: dict[str, str] = {}
    confirmed_plans = dict(state.get("component_structure_plan_selections", {}))
    agent_plans = dict(state.get("component_structure_agent_plans", {}))
    agent_basis = dict(state.get("component_structure_agent_basis", {}))
    for voucher_key, selection_payload in selections.items():
        request = request_by_voucher[voucher_key]
        if isinstance(selection_payload, Mapping) and "agent_plan" in selection_payload:
            if request.get("candidate_plans") or request.get("candidate_entry_id_combinations"):
                raise ValueError("已有完整候选时须先选择既有方案：" + voucher_key)
            reason = str(selection_payload.get("reason", "")).strip()
            if not reason:
                raise ValueError("Agent 业务组成须说明原始账内依据：" + voucher_key)
            proposal = selection_payload["agent_plan"]
            trial = {**agent_plans, voucher_key: proposal}
            std_entries = _standardized_entries_from_state(state)
            scope_obj = _scope_from_dict(state["cash_scope"])
            trial_build = build_cashflow_components(
                std_entries, scope_obj,
                structure_plan_selections=confirmed_plans, structure_agent_plans=trial,
            )
            if any(item.voucher_key == voucher_key for item in trial_build.structure_requests):
                raise ValueError("Agent 内部划转或业务组成方案未使本凭证结构闭合：" + voucher_key)
            validated_plan = next((pl for pl in trial_build.structure_plans if pl.voucher_key == voucher_key), None)
            full_net = _voucher_full_cash_net_cent(std_entries, scope_obj, voucher_key)
            group_sums = [sum(s.amount_cent for s in g.cash_shares) for g in validated_plan.business_groups] if validated_plan is not None else []
            pending_amt = sum(s.amount_cent for s in validated_plan.pending_cash_shares) if validated_plan is not None else 0
            groups_text = "、".join(f"{amt / 100:.2f}元" for amt in group_sums)
            sys_note = (
                f"系统金额核对：整张现金净额={full_net / 100:.2f}元，各业务组分配现金=[{groups_text}]，"
                f"已分配现金合计={sum(group_sums) / 100:.2f}元，待配金额={pending_amt / 100:.2f}元"
            )
            agent_sys_notes[voucher_key] = sys_note
            agent_plans[voucher_key] = proposal
            agent_basis[voucher_key] = f"{sys_note}；业务原因原文（仅记录，不参与金额计算）：{reason}"
            continue
        if request.get("candidate_plans"):
            plan_id = str(selection_payload.get("plan_id", "")) if isinstance(selection_payload, Mapping) else ""
            if plan_id not in {p["plan_id"] for p in request["candidate_plans"]}:
                raise ValueError("业务组成方案不属于既有完整候选：" + voucher_key)
            # The builder recomputes every candidate from unchanged original entries.
            trial = {**confirmed_plans, voucher_key: plan_id}
            build_cashflow_components(_standardized_entries_from_state(state), _scope_from_dict(state["cash_scope"]),
                                      structure_plan_selections=trial)
            confirmed_plans[voucher_key] = plan_id
            continue
        if isinstance(selection_payload, Mapping):
            selected_values = selection_payload.get("entry_ids", ())
            basis_type = str(
                selection_payload.get("basis_type", "existing_evidence")
            )
        else:
            selected_values = selection_payload
            basis_type = "existing_evidence"
        if basis_type not in {"existing_evidence", "independent_external"}:
            raise ValueError(f"业务组成确认依据类型非法：{voucher_key}")
        if not isinstance(selected_values, (list, tuple)):
            raise ValueError(f"业务组成确认必须提供来源行编号数组：{voucher_key}")
        selected = tuple(str(value) for value in selected_values)
        candidates = {
            tuple(str(value) for value in combination)
            for combination in request_by_voucher[voucher_key][
                "candidate_entry_id_combinations"
            ]
        }
        if selected not in candidates:
            raise ValueError(f"业务组成确认不属于既有候选组合：{voucher_key}")
        confirmed[voucher_key] = list(selected)
        basis_by_voucher[voucher_key] = basis_type
    existing_confirmed = dict(state.get("component_structure_selections", {}))
    existing_confirmed.update(confirmed)
    existing_basis = dict(state.get("component_structure_selection_basis", {}))
    existing_basis.update(basis_by_voucher)
    state["component_structure_selections"] = existing_confirmed
    state["component_structure_selection_basis"] = existing_basis
    state["component_structure_plan_selections"] = confirmed_plans
    state["component_structure_agent_plans"] = agent_plans
    state["component_structure_agent_basis"] = agent_basis
    state["component_structure_requests"] = [r for r in requests if r["voucher_key"] not in selections]
    _retire_structure_tasks(state)
    if not state["component_structure_requests"]:
        state.pop("component_structure_requests")
    _invalidate_structure_dependents(state)
    state["stage"] = "component_structure_confirmed"
    _save_state(run_dir, state)
    next_action = (
        "；".join(agent_sys_notes.values()) + "；继续构造业务组成和结构化语义"
        if agent_sys_notes
        else "继续构造业务组成和结构化语义"
    )
    return StageResult(
        str(state["run_id"]),
        Path(run_dir),
        "component_structure",
        "completed",
        next_action,
    )


def _retire_structure_tasks(state: dict[str, object]) -> None:
    pending = {r["voucher_key"] for r in state.get("component_structure_requests", ())}
    active = []
    history = {t["task_id"]: t for t in state.get("component_structure_ai_task_history", ())}
    for task in state.get("component_structure_ai_tasks", ()):
        if task["voucher_key"] in pending:
            active.append(task)
        else:
            history[task["task_id"]] = task
    state["component_structure_ai_tasks"] = active
    state["component_structure_ai_task_history"] = list(history.values())
    result_history = {r["task_id"]: r for r in state.get("component_structure_ai_result_history", ())}
    remaining_results = []
    for result in state.get("component_structure_ai_results", ()):
        if result["task_id"] in history:
            result_history[result["task_id"]] = result
        else:
            remaining_results.append(result)
    state["component_structure_ai_results"] = remaining_results
    state["component_structure_ai_result_history"] = list(result_history.values())


def _invalidate_structure_dependents(state: dict[str, object]) -> None:
    state.pop("classification_summary", None)
    state.pop("workbook_path", None)
    state.pop("overall_status", None)
    state["summary_semantics_completed"] = False
    # Existing path and summary answers are retained and reused by their identities.
    state["account_dictionary_completed"] = False


def run_classification(run_dir: Path) -> ClassificationStageResult:
    state = _load_state(run_dir)
    _assert_inputs_unchanged(state)
    entries = _standardized_entries_from_state(state)
    if "classification_summary" in state:
        structure_audit = _structure_request_audit(run_dir, state)
        if structure_audit["tampered"]:
            raise RuntimeError(_structure_tamper_message(structure_audit))
        assert_decision_store_consistent(run_dir, state, allow_finalized_recovery=True)
        _assert_period_consistent(state)
        _assert_ai_evidence_consistent(state)
        return _result_from_classification(state, run_dir)
    if "cash_scope" not in state:
        raise RuntimeError("请确认现金范围后继续")
    balances = state.get("cash_balances", {})
    missing_labels = [
        label
        for key, label in (
            ("opening_cent", "期初现金及现金等价物余额"),
            ("closing_cent", "期末现金及现金等价物余额"),
            ("fx_cent", "汇率影响"),
        )
        if balances.get(key) is None
    ]
    if missing_labels:
        raise RuntimeError(
            f"现金基础资料缺少{'、'.join(missing_labels)}，请补充缺失项后再分类"
            "（补充期初、期末现金余额和汇率影响）"
        )
    net_cash = balances.get("net_cash_cent")
    opening_cent = int(balances["opening_cent"])
    closing_cent = int(balances["closing_cent"])
    scope = _scope_from_dict(state["cash_scope"])
    entries_by_file: dict[str, list[NormalizedEntry]] = {}
    for entry in entries:
        entries_by_file.setdefault(entry.source.file_id, []).append(entry)
    profiles = {
        file_id: infer_evidence_profile(file_entries)
        for file_id, file_entries in entries_by_file.items()
    }
    state["standardized_evidence_profiles"] = {
        file_id: _profile_to_dict(profile) for file_id, profile in profiles.items()
    }
    single_sided_file_ids = frozenset(
        file_id
        for file_id, profile in profiles.items()
        if profile.has_flow_amount and profile.has_flow_item
    )
    rough = compute_rough_reconciliation(
        entries,
        profiles,
        opening_cent,
        closing_cent,
        int(balances["fx_cent"]),
        cash_scope_keys=scope.included_keys,
    )
    state["rough_reconciliation"] = asdict(rough)
    state["single_sided_file_ids"] = sorted(single_sided_file_ids)
    rough_issues = [
        item
        for item in state.get("normalization_issues", ())
        if item.get("code") not in ("ROUGH_RECONCILIATION", "NET_CASH_CHECK")
    ]
    if net_cash is not None:
        net_difference = int(net_cash) - (closing_cent - opening_cent)
        state["net_cash_check"] = {
            "net_cash_cent": int(net_cash),
            "closing_minus_opening_cent": closing_cent - opening_cent,
            "difference_cent": net_difference,
        }
        if net_difference:
            rough_issues.append(
                {
                    "file_id": "",
                    "file": "",
                    "sheet": "",
                    "cell": "",
                    "kind": "提示",
                    "code": "NET_CASH_CHECK",
                    "message": (
                        f"现金净增加额（{int(net_cash) / 100:.2f} 元）与期末减期初"
                        f"（{(closing_cent - opening_cent) / 100:.2f} 元）相差 "
                        f"{net_difference / 100:.2f} 元；保留原值与差异来源提示、不倒挤。"
                    ),
                }
            )
    else:
        state.pop("net_cash_check", None)
    if rough.applicable and rough.difference_cent:
        rough_issues.append(
            {
                "file_id": "",
                "file": "",
                "sheet": "",
                "cell": "",
                "kind": "提示",
                "code": "ROUGH_RECONCILIATION",
                "message": (
                    f"粗勾稽差异提示（{rough.check_basis}）：实际现金净变动 "
                    f"{rough.detail_sum_cent / 100:.2f} 元，期末-期初-汇率影响 "
                    f"{rough.expected_cent / 100:.2f} 元，差异 {rough.difference_cent / 100:.2f} 元。"
                    "仅留痕提示、不强行调平，未自动摊入任何项目；请先核对现金范围、现金行清理、"
                    "期间外分录及期初期末余额基础资料后再采信分类结果。"
                ),
            }
        )
    state["normalization_issues"] = rough_issues
    _write_trace_jsonl(run_dir, "粗勾稽留痕.jsonl", (asdict(rough),))
    cleanup_requests = find_cash_row_cleanup_requests(entries, scope)
    if cleanup_requests:
        entry_by_id = {entry.entry_id: entry for entry in entries}
        file_name_by_id = {
            str(item["file_id"]): Path(str(item["path"])).name
            for item in state["files"]
        }
        visible_requests: list[dict[str, object]] = []
        for request in cleanup_requests:
            for entry_id in request.entry_ids:
                entry = entry_by_id[entry_id]
                visible_requests.append(
                    {
                        "文件": file_name_by_id.get(entry.source.file_id, entry.source.file_id),
                        "工作表": entry.source.sheet_name,
                        "凭证": entry.voucher_key,
                        "来源行": entry.source.row_start,
                        "来源单元格": entry.source.cell_range,
                        "摘要": entry.summary,
                        "科目": entry.original_account_name or entry.account_name,
                        "原因": request.reason,
                    }
                )
        state["cash_row_cleanup_requests"] = visible_requests
        state["stage"] = "waiting_cash_row_cleanup"
        _save_state(run_dir, state)
        request_path = Path(run_dir) / "现金分录清洗请求.md"
        lines = [
            "# 现金分录清洗请求",
            "",
            "以下位置无法可靠区分现金分录和非现金分录。请清洗输入或明确现金行后重新开始本次运行。",
            "",
        ]
        for index, item in enumerate(visible_requests, start=1):
            lines.append(
                f"{index}. {item['文件']}｜{item['工作表']}｜第{item['来源行']}行｜"
                f"凭证{item['凭证']}｜科目：{item['科目']}｜原因：{item['原因']}"
            )
        request_path.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
        return ClassificationStageResult(
            str(state["run_id"]),
            Path(run_dir),
            0,
            "",
            len(entries),
            0,
            0,
            "待用户清洗现金分录",
        )
    _save_state(run_dir, state)
    build = build_cashflow_components(
        entries,
        scope,
        single_sided_file_ids=single_sided_file_ids,
        structure_selections={
            str(voucher_key): tuple(str(value) for value in selected)
            for voucher_key, selected in dict(
                state.get("component_structure_selections", {})
            ).items()
        },
        structure_selection_basis={
            str(voucher_key): str(value)
            for voucher_key, value in dict(
                state.get("component_structure_selection_basis", {})
            ).items()
        },
        structure_plan_selections=state.get("component_structure_plan_selections", {}),
        structure_agent_plans=state.get("component_structure_agent_plans", {}),
    )
    state["counterpart_level1_checks"] = [asdict(check) for check in build.counterpart_level1_checks]
    _write_trace_jsonl(run_dir, "对方科目一级核验.jsonl", build.counterpart_level1_checks)
    state["component_structure_plans"] = [asdict(plan) for plan in build.structure_plans]
    _write_trace_jsonl(run_dir, "业务关系与现金分配.jsonl", build.structure_plans)
    if build.structure_requests:
        entry_by_id = {entry.entry_id: entry for entry in entries}
        structure_entries_by_voucher: dict[str, list[NormalizedEntry]] = {}
        for entry in entries:
            structure_entries_by_voucher.setdefault(entry.voucher_key, []).append(entry)
        thresholds = _materiality_from_state(state)
        requests = []
        structure_tasks: list[StructureAITask] = []
        for item in build.structure_requests:
            request = asdict(item)
            level = materiality_level(item.exposure_cent or item.cash_delta_cent, thresholds).value
            request["materiality_level"] = level
            request["source_entries"] = [asdict(entry) for entry in structure_entries_by_voucher[item.voucher_key]]
            if not item.candidate_plans and not item.candidate_entry_id_combinations:
                from cashflow_direct.对方科目拆分参考 import analyze_counterpart_splits
                try:
                    request["对方科目拆分参考"] = analyze_counterpart_splits(request["source_entries"])
                except Exception as exc:
                    request["对方科目拆分参考"] = {"状态": "参考生成失败", "原因": str(exc)}
            request["candidate_details"] = [
                [
                    {
                        "entry_id": entry_id,
                        "摘要": entry_by_id[entry_id].summary,
                        "科目": entry_by_id[entry_id].account_name,
                        "借方金额分": entry_by_id[entry_id].debit_cent,
                        "贷方金额分": entry_by_id[entry_id].credit_cent,
                        "流量金额分": entry_by_id[entry_id].flow_amount_cent,
                        "原现流项目": entry_by_id[entry_id].original_flow_item,
                    }
                    for entry_id in combination
                ]
                for combination in item.candidate_entry_id_combinations
            ]
            requests.append(request)
            rounds = (
                ("single",)
                if level in {"M0", "M1"}
                else ("A", "B")
                if level == "M2"
                else ()
            )
            structure_tasks.extend(build_structure_ai_tasks(request, level, rounds))
        state["component_structure_requests"] = requests
        previous_tasks = {task["task_id"]: task for task in state.get("component_structure_ai_tasks", ())}
        previous_tasks.update({task.task_id: asdict(task) for task in structure_tasks})
        state["component_structure_ai_tasks"] = list(previous_tasks.values())
        state.setdefault("component_structure_ai_results", [])
        state["stage"] = (
            "waiting_component_structure_ai"
            if structure_tasks
            else "waiting_component_structure_confirmation"
        )
        _write_trace_jsonl(run_dir, "业务组成待确认.jsonl", build.structure_requests)
        _write_trace_jsonl(run_dir, "业务组成Agent分析请求.jsonl", [
            request for request in requests
            if not request["candidate_plans"] and not request["candidate_entry_id_combinations"]
        ])
        accepted_structure_ids = {
            str(item["task_id"])
            for item in state.get("component_structure_ai_results", ())
            if isinstance(item, Mapping) and item.get("task_id")
        }
        pending_structure_tasks = [
            task for task in structure_tasks if task.task_id not in accepted_structure_ids
        ]
        for batch_number in range(0, len(pending_structure_tasks), 25):
            _write_trace_jsonl(
                run_dir,
                f"业务组成AI请求_第{batch_number // 25 + 1:02d}批.jsonl",
                pending_structure_tasks[batch_number : batch_number + 25],
            )
        _save_state(run_dir, state)
    else:
        state.pop("component_structure_requests", None)
    state["semantic_account_paths"] = sorted(
        {
            path
            for component in build.components
            for path in component.counterpart_accounts
            if path.strip()
        }
    )
    _save_state(run_dir, state)
    if not state.get("account_dictionary_completed"):
        scan = scan_accounts(run_dir)
        state = _load_state(run_dir)
        if scan.get("status") == "待确认公司特殊规则":
            return ClassificationStageResult(
                str(state["run_id"]), Path(run_dir), 0, "", 0, 0, int(scan.get("missing", 0)),
                "待确认公司特殊规则",
            )
        if not state.get("account_dictionary_completed"):
            return ClassificationStageResult(
                str(state["run_id"]),
                Path(run_dir),
                0,
                "",
                len(entries),
                0,
                int(scan["missing"]),
                "待科目语义确认",
            )
    entry_by_id = {entry.entry_id: entry for entry in entries}
    raw_components = tuple(
        replace(
            component,
            voucher_date=next((entry_by_id[key].voucher_date for key in component.source_keys if key in entry_by_id), ""),
            voucher_no=next((entry_by_id[key].voucher_no for key in component.source_keys if key in entry_by_id), ""),
            source_file_ids=tuple(
                sorted({entry_by_id[key].source.file_id for key in component.source_keys if key in entry_by_id})
            ),
        )
        for component in build.components
    )
    entries_by_voucher: dict[str, list[NormalizedEntry]] = {}
    for entry in entries:
        entries_by_voucher.setdefault(entry.voucher_key, []).append(entry)
    components = tuple(
        replace(
            component,
            original_counterpart_accounts=tuple(
                dict.fromkeys(
                    raw
                    for raw, _ in _component_path_pairs(
                        component, entries_by_voucher.get(component.voucher_key, ())
                    )
                )
            ),
            account_mapping_status="confirmed",
        )
        for component in raw_components
    )
    current_semantics = _summary_semantics_from_state(state)
    if (not state.get("summary_semantics_completed") or any(
        component.summary.strip() and "structure_pending" not in component.anomalies
        and component.summary not in current_semantics for component in components
    )):
        summary_rules = load_summary_rules(PROJECT_ROOT)
        semantic_results = tuple(
            analyze_summary(summary, summary_rules)
            for summary in sorted(
                {
                    component.summary.strip()
                    for component in components
                    if component.summary.strip() and "structure_pending" not in component.anomalies
                }
            )
        )
        prior_semantics = {result.summary: result for result in _summary_semantics_from_state(state).values()}
        semantic_results = tuple(prior_semantics.get(result.summary, result) for result in semantic_results)
        done_summaries = {
            summary for summary, result in prior_semantics.items()
            if result.status in {"agent_complete", "agent_insufficient"}
        }
        all_tasks = tuple(
            task
            for task in (build_summary_agent_task(result, summary_rules) for result in semantic_results)
            if task is not None
        )
        tasks = tuple(task for task in all_tasks if str(task["summary"]) not in done_summaries)
        prior_summary_semantics = state.get("summary_semantics", {})
        prior_locations = (
            prior_summary_semantics.get("import_locations", {})
            if isinstance(prior_summary_semantics, Mapping) else {}
        )
        known_tasks = prior_summary_semantics.get("tasks") if isinstance(prior_summary_semantics, Mapping) else None
        state["summary_semantics"] = {
            "tasks": list(known_tasks) if known_tasks else list(all_tasks),
            "results": [_summary_result_to_dict(result) for result in semantic_results],
            "missing_ids": [task["task_id"] for task in tasks],
            "import_locations": (
                {str(k): v for k, v in prior_locations.items()}
                if isinstance(prior_locations, Mapping) else {}
            ),
        }
        state["summary_semantics_version"] = str(summary_rules["schema_version"])
        state["summary_semantics_completed"] = not tasks
        if tasks:
            state["summary_semantics"]["batch_sha256"] = _write_summary_batches(run_dir, tasks)
            state["stage"] = "waiting_summary_semantics"
            _save_state(run_dir, state)
            return ClassificationStageResult(
                str(state["run_id"]),
                Path(run_dir),
                len(components),
                "",
                len(entries),
                sum(item.cash_delta_cent for item in components),
                len(tasks),
                "待摘要语义确认",
            )
        validate_summary_batch(
            semantic_results,
            tuple(result.summary for result in semantic_results),
        )
    rules = load_rule_pack(PROJECT_ROOT)
    dictionary = _dictionary_from_state(state)
    summaries = _summary_semantics_from_state(state)
    materiality = _materiality_from_state(state)
    candidate_decisions = classify_all(components, rules, dictionary, summaries)
    # 只对触发条件的普通往来付款追查本次输入账内的历史欠款；确认关联才补足
    # 对方科目路径侧证据，其余保留线索。决定仍走统一评分与行动表。
    trace_outcome = trace_payable_payments(
        components,
        candidate_decisions,
        entries,
        summaries,
        materiality,
        dictionary,
        item_names={key: item.name for key, item in rules.item_by_id.items()},
    )
    trace_scores = {
        item.component_id: (item.rule_score,) for item in trace_outcome.matches
    }
    if trace_scores:
        candidate_decisions = classify_all(
            components,
            rules,
            dictionary,
            summaries,
            trace_scores=trace_scores,
        )
    trace_filename = "往来款账内追查留痕.jsonl"
    if trace_outcome.records or (_trace_dir(run_dir) / trace_filename).is_file():
        file_name_by_id = {
            str(item["file_id"]): Path(str(item["path"])).name
            for item in state["files"]
        }
        enriched_records = []
        for record in trace_outcome.records:
            file_key = str(record.get("历史来源文件") or "")
            enriched_records.append(
                {**record, "历史来源文件": file_name_by_id.get(file_key, file_key)}
            )
        _write_trace_jsonl(run_dir, trace_filename, enriched_records)
    match_record_by_id = {
        str(record["付款业务"]): record
        for record in trace_outcome.records
        if record["结论"] == "明确匹配"
    }
    if match_record_by_id:
        candidate_decisions = tuple(
            replace(
                decision,
                reason=(
                    f"{decision.reason}；账内追查：已对应本次序时账内历史欠款凭证"
                    f"（凭证号{match_record_by_id[decision.component_id]['历史凭证号']}，"
                    f"{match_record_by_id[decision.component_id]['历史凭证日期']}），"
                    "历史用途补足对方科目路径证据"
                ),
            )
            if decision.component_id in match_record_by_id
            else decision
            for decision in candidate_decisions
        )
    state["payable_trace"] = {
        "matches": [asdict(item) for item in trace_outcome.matches],
        "clues": [asdict(item) for item in trace_outcome.clues],
    }
    routing = route_classification_decisions(
        components,
        candidate_decisions,
        _materiality_from_state(state),
        company_notes=state.get("company_notes", ()),
        automatic_change_threshold=int(state["automatic_change_threshold"]),
        source_allocations=build.source_allocations,
    )
    if state.get("decisions"):
        # An explicit structure rebuild may be in a semantic stage; validate the
        # cached records against SQLite before reusing any completed decision.
        cached_stage = "waiting_ai" if any(
            d["decision_action"] in _AI_PENDING_ACTIONS and not d["resolved"]
            for d in state["decisions"]
        ) else "waiting_human"
        assert_decision_store_consistent(run_dir, {**state, "stage": cached_stage})
    _assert_ai_evidence_consistent(state)
    routing_by_id = {item.component_id: item for item in routing.decisions}
    old_components = {item["component_id"]: _component_from_dict(item) for item in state.get("components", ())}
    old_decisions = {item["component_id"]: _decision_from_dict(item) for item in state.get("decisions", ())}
    reused = {item.component_id for item in components
              if old_components.get(item.component_id) == item
              and item.component_id in old_decisions
              and "structure_pending" not in item.anomalies
              and (
                  old_decisions[item.component_id].decision_source == "manual"
                  or (
                      old_decisions[item.component_id].decision_action
                      == routing_by_id[item.component_id].decision_action
                      and old_decisions[item.component_id].decision_rule_id
                      == routing_by_id[item.component_id].decision_rule_id
                  )
              )}
    decisions = tuple(old_decisions[item.component_id] if item.component_id in reused else item
                      for item in routing.decisions)
    decisions, reversal_links = apply_documented_reversals(
        components,
        decisions,
        entries,
        overall_cent=_materiality_from_state(state).overall_cent,
        policy=_PIPELINE_RULES.special_policy["documented_reversal"],
    )
    fallback_materiality = _materiality_from_state(state)
    fallback_leaf_ids = tuple(item.item_id for item in rules.statement_items if item.is_leaf)
    fallback_directions = {
        item.item_id: item.normal_direction for item in rules.statement_items if item.is_leaf
    }
    fallback_components_by_id = {item.component_id: item for item in components}
    decisions = tuple(
        apply_blank_original_fallback(
            fallback_components_by_id[item.component_id],
            item,
            fallback_materiality,
            fallback_leaf_ids,
            fallback_directions,
            rule_pack=rules,
        )
        if item.decision_action == "human_decision"
        and item.candidate_status != "invalid_input"
        else item
        for item in decisions
    )
    decisions = tuple(
        apply_vat_companion_relations(
            decisions,
            build_vat_companion_relations(components, build.source_allocations),
        )
    )
    state["documented_reversal_links"] = list(reversal_links)
    _write_trace_jsonl(run_dir, "明确冲销配对留痕.jsonl", reversal_links)
    checked = validate_classification(components, decisions)
    if not checked.valid:
        raise RuntimeError("自动分类不变量失败：" + "；".join(checked.errors))
    old_tasks = tuple(
        replace(
            task,
            cash_direction=(
                task.cash_direction
                or ("inflow" if task.component_id in fallback_components_by_id
                    and fallback_components_by_id[task.component_id].cash_delta_cent > 0 else "outflow")
            ),
        )
        for task in (
            _ai_task_from_dict(item) for item in state.get("ai_tasks", ())
        )
        if task.component_id in reused and int(state.get("ai_schema_version", 0)) >= 3
    )
    tasks = (*old_tasks, *(item for item in routing.ai_tasks if item.component_id not in reused))
    reversed_ids = {str(link["reversal_component_id"]) for link in reversal_links}
    tasks = tuple(task for task in tasks if task.component_id not in reversed_ids)
    serialized_components = [asdict(item) for item in components]
    serialized_decisions = [asdict(item) for item in decisions]
    digest_source = json.dumps(serialized_components, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    component_hash = hashlib.sha256(digest_source.encode("utf-8")).hexdigest()
    has_pending_human = any(
        not item.resolved
        and not item.excluded
        and item.decision_action not in _AI_PENDING_ACTIONS
        for item in decisions
    )
    has_pending_ai = any(item.decision_action in _AI_PENDING_ACTIONS and not item.resolved for item in decisions)
    classification_status = (
        "waiting_ai"
        if has_pending_ai
        else "waiting_human"
        if has_pending_human
        else "classification_completed"
    )
    summary = {
        "component_count": len(components),
        "component_hash": component_hash,
        "source_entry_count": len(entries),
        "cash_delta_cent": sum(item.cash_delta_cent for item in components),
        "ai_tasks_missing": len(tasks),
        "status": classification_status,
    }
    store = _store(run_dir)
    with store.stage("classification") as connection:
        for table in ("cashflow_component", "classification_decision", "source_allocation", "evidence_assessment",
                      "materiality_assessment", "decision_route", "ai_task", "internal_transfer"):
            connection.execute(f'DELETE FROM "{table}"')
        vouchers: dict[str, list[str]] = {}
        for entry in entries:
            vouchers.setdefault(entry.voucher_key, []).append(entry.entry_id)
        connection.executemany(
            "INSERT OR REPLACE INTO voucher(record_id, payload_json) VALUES (?, ?)",
            (
                (
                    voucher_key,
                    json.dumps({"entry_ids": entry_ids}, ensure_ascii=False),
                )
                for voucher_key, entry_ids in vouchers.items()
            ),
        )
        connection.executemany(
            "INSERT INTO cashflow_component(record_id, payload_json) VALUES (?, ?)",
            ((item.component_id, json.dumps(asdict(item), ensure_ascii=False)) for item in components),
        )
        connection.executemany(
            "INSERT INTO classification_decision(record_id, payload_json) VALUES (?, ?)",
            ((item.component_id, json.dumps(asdict(item), ensure_ascii=False)) for item in decisions),
        )
        connection.executemany(
            "INSERT INTO source_allocation(record_id, payload_json) VALUES (?, ?)",
            (
                (
                    stable_id("ALLOC", item.component_id, item.entry_id),
                    json.dumps(asdict(item), ensure_ascii=False),
                )
                for item in build.source_allocations
            ),
        )
        connection.executemany(
            "INSERT INTO evidence_assessment(record_id, payload_json) VALUES (?, ?)",
            (
                (
                    item.component_id,
                    json.dumps(
                        _evidence_assessment_payload(item),
                        ensure_ascii=False,
                    ),
                )
                for item in decisions
            ),
        )
        connection.executemany(
            "INSERT INTO materiality_assessment(record_id, payload_json) VALUES (?, ?)",
            (
                (item.record_id, json.dumps(asdict(item), ensure_ascii=False))
                for item in routing.materiality_assessments
            ),
        )
        connection.executemany(
            "INSERT INTO decision_route(record_id, payload_json) VALUES (?, ?)",
            (
                (
                    item.component_id,
                    json.dumps(
                        {
                            "component_id": item.component_id,
                            "action": item.decision_action,
                            "materiality_level": item.materiality_level,
                            "resolved": item.resolved,
                            "decision_source": item.decision_source,
                        },
                        ensure_ascii=False,
                    ),
                )
                for item in decisions
            ),
        )
        connection.executemany(
            "INSERT INTO ai_task(record_id, payload_json) VALUES (?, ?)",
            ((item.task_id, json.dumps(asdict(item), ensure_ascii=False)) for item in tasks),
        )
        # 同一凭证、同一现金腿、同一冲抵金额可能对应多条对等内部划转腿，
        # 其 stable_id 会撞车。这里在基础编号后追加出现序号，保证每行 record_id 唯一，
        # 既保留全量内部划转留痕，又避免 UNIQUE 约束导致整单失败。
        transfer_tuples = [
            (item.voucher_key, item.entry_id, item.matched_cent)
            for item in build.excluded_internal_transfers
        ]
        transfer_ids: list[str] = []
        seen_transfer_ids: dict[str, int] = {}
        for item, tup in zip(build.excluded_internal_transfers, transfer_tuples):
            base = stable_id("ITR", *tup)
            occurrence = seen_transfer_ids.get(base, 0)
            seen_transfer_ids[base] = occurrence + 1
            transfer_ids.append(base if occurrence == 0 else f"{base}_{occurrence+1:02d}")
        connection.executemany(
            "INSERT INTO internal_transfer(record_id, payload_json) VALUES (?, ?)",
            (
                (
                    transfer_id,
                    json.dumps(asdict(item), ensure_ascii=False),
                )
                for transfer_id, item in zip(transfer_ids, build.excluded_internal_transfers)
            ),
        )
    state["components"] = serialized_components
    state["decisions"] = serialized_decisions
    state["ai_tasks"] = [asdict(item) for item in tasks]
    state["ai_schema_version"] = 3
    state["materiality_assessments"] = [
        asdict(item) for item in routing.materiality_assessments
    ]
    state["source_allocations"] = [
        asdict(item) for item in build.source_allocations
    ]
    state["internal_transfers"] = [asdict(item) for item in build.excluded_internal_transfers]
    state["classification_summary"] = summary
    state["stage"] = summary["status"]
    _write_active_ai_batches(
        run_dir,
        state,
        tasks,
        reason="初始分类AI任务批次",
        stem="AI复核请求",
        initial=True,
    )
    _write_trace_jsonl(run_dir, "内部划转排除.jsonl", build.excluded_internal_transfers)
    if not has_pending_ai and not has_pending_human and not state.get("component_structure_requests"):
        _prepare_consistency_stage(state, run_dir)
    _save_state(run_dir, state)
    return _result_from_classification(state, run_dir)


def _build_pending_ai_followups(
    decisions: Sequence[ClassificationDecision],
    components: Sequence[CashflowComponent],
    existing_tasks: Sequence[AITask],
    company_notes: Sequence[Mapping[str, object]],
) -> tuple[AITask, ...]:
    """根据尚未完成的动作生成下一轮任务，且不把既有AI意见传给互盲复核。"""
    component_by_id = {item.component_id: item for item in components}
    tasks_by_component: dict[str, list[AITask]] = {}
    for task in existing_tasks:
        tasks_by_component.setdefault(task.component_id, []).append(task)
    followups: list[AITask] = []
    for decision in decisions:
        component = component_by_id.get(decision.component_id)
        if component is None:
            raise RuntimeError(f"AI后续复核缺少业务组成：{decision.component_id}")
        current_tasks = tasks_by_component.get(decision.component_id, ())
        if decision.decision_action in _BLIND_MULTI_REVIEW_ACTIONS:
            existing_slots = {
                slot
                for slot in ("A", "B")
                if any(f"；独立复核{slot}：" in task.context for task in current_tasks)
            }
            missing_slots = tuple(slot for slot in ("A", "B") if slot not in existing_slots)
            if missing_slots:
                task_decision = decision
                if "A" in existing_slots and "B" in missing_slots:
                    original_task = next(
                        (t for t in current_tasks if "；独立复核A：" in t.context),
                        None,
                    )
                    if original_task is not None:
                        task_decision = replace(
                            decision,
                            system_item_id=original_task.system_item_id,
                            candidate_item_ids=original_task.candidate_item_ids,
                            summary_candidate_item_ids=original_task.summary_candidate_item_ids,
                            account_path_candidate_item_ids=original_task.account_path_candidate_item_ids,
                        )
                followups.extend(
                    build_blind_ai_tasks(
                        component,
                        task_decision,
                        missing_slots,
                        company_notes,
                    )
                )
        elif decision.decision_action == "ai_third_review" and not any(
            "；独立复核C：" in task.context for task in current_tasks
        ):
            original_task = next(
                (
                    task
                    for task in current_tasks
                    if "；独立复核A：" in task.context
                    or "；独立复核B：" in task.context
                ),
                None,
            )
            task_decision = (
                replace(
                    decision,
                    system_item_id=original_task.system_item_id,
                    candidate_item_ids=original_task.candidate_item_ids,
                    summary_candidate_item_ids=original_task.summary_candidate_item_ids,
                    account_path_candidate_item_ids=(
                        original_task.account_path_candidate_item_ids
                    ),
                )
                if original_task is not None
                else decision
            )
            followups.extend(
                build_blind_ai_tasks(
                    component,
                    task_decision,
                    ("C",),
                    company_notes,
                )
            )
    open_by_component: dict[str, tuple[str, ...]] = {}
    for task in existing_tasks:
        if task.open_candidate_sources and task.component_id not in open_by_component:
            open_by_component[task.component_id] = task.open_candidate_sources
    return tuple(
        task
        if task.open_candidate_sources
        else replace(
            task,
            open_candidate_sources=open_by_component.get(task.component_id, ()),
        )
        for task in followups
    )


def _row_error(
    line_no: int,
    task_id: str,
    reason: str,
    action: str,
) -> dict[str, object]:
    return {"line": line_no, "task_id": task_id, "reason": reason, "action": action}


def _read_jsonl_records(result_path: Path) -> tuple[list[tuple[int, dict[str, object]]], list[dict[str, object]]]:
    rows: list[tuple[int, dict[str, object]]] = []
    errors: list[dict[str, object]] = []
    with Path(result_path).open("r", encoding="utf-8-sig") as source:
        for line_no, raw in enumerate(source, 1):
            if not raw.strip():
                continue
            try:
                record = json.loads(raw)
            except json.JSONDecodeError as exc:
                errors.append(_row_error(line_no, "", f"JSON解析失败：{exc.msg}", "修正该行为单个合法JSON对象，或移除后单独重发其余行"))
                continue
            if not isinstance(record, dict):
                errors.append(_row_error(line_no, "", "该行不是JSON对象", "每行改为一个包含task_id的JSON对象"))
                continue
            rows.append((line_no, record))
    return rows, errors


def _structure_business_key(payload: Mapping[str, object]) -> tuple[object, ...]:
    raw_selected = payload.get("selected_entry_ids")
    selected = tuple(str(v) for v in raw_selected) if isinstance(raw_selected, (list, tuple)) else ()
    return (
        str(payload.get("task_id", "")), str(payload.get("voucher_key", "")),
        str(payload.get("review_round", "")), selected,
        str(payload.get("selected_plan_id", "")), str(payload.get("confidence", "")),
        str(payload.get("reason", "")).strip(),
    )


def _record_ai_batch_manifest(
    run_dir: Path,
    state: dict[str, object],
    active_files: Sequence[str],
    task_ids: Sequence[str],
    *,
    reason: str,
    generation: int | None = None,
    batches: Sequence[Mapping[str, object]] = (),
    task_batch_ids: Mapping[str, str] | None = None,
    deferred_task_ids: Sequence[str] = (),
    signature: str = "",
    file_sha256: Mapping[str, str] | None = None,
) -> dict[str, object]:
    prev = state.get("ai_batch_manifest")
    prev = prev if isinstance(prev, Mapping) else {}
    old_active = [str(v) for v in prev.get("active_files", ())]
    active_set = set(str(v) for v in active_files)
    superseded = [
        name
        for name in dict.fromkeys([
            *(str(v) for v in prev.get("superseded_files", ())),
            *old_active,
        ])
        if name not in active_set
    ]
    gen = int(prev.get("generation", 0)) + 1 if generation is None else generation
    manifest = {
        "run_id": str(state.get("run_id", "")),
        "generation": gen,
        "batch_id": f"{state.get('run_id', 'RUN')}-B{gen:03d}",
        "reason": reason,
        "active_files": list(active_files),
        "task_ids": list(task_ids),
        "superseded_files": superseded,
        "batches": [dict(item) for item in batches],
        "task_batch_ids": dict(task_batch_ids or {}),
        "deferred_task_ids": list(deferred_task_ids),
        "signature": signature,
        "file_sha256": dict(file_sha256 or {}),
        "protocol_version": AI_REVIEW_ROUND_PROTOCOL_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    state["ai_batch_manifest"] = manifest
    _trace_dir(run_dir).mkdir(parents=True, exist_ok=True)
    _write_trace_json(run_dir, "AI当前有效批次.json", manifest)
    return manifest


def _ai_round_label(task: AITask) -> str:
    for slot in ("A", "B", "C"):
        if f"；独立复核{slot}：" in task.context:
            return slot
    return "single"


def _select_releasable_ai_tasks(pending_tasks: Sequence[AITask]) -> tuple[AITask, ...]:
    priorities = {"A": 1, "B": 2, "C": 3}
    blind_labels = {_ai_round_label(task) for task in pending_tasks} & set(priorities)
    active_blind = min(blind_labels, key=priorities.get) if blind_labels else ""
    return tuple(
        task
        for task in pending_tasks
        if _ai_round_label(task) not in priorities or _ai_round_label(task) == active_blind
    )


def _write_active_ai_batches(
    run_dir: Path,
    state: dict[str, object],
    pending_tasks: Sequence[AITask],
    *,
    reason: str,
    stem: str = "AI重发请求",
    initial: bool = False,
) -> tuple[str, ...]:
    releasable = _select_releasable_ai_tasks(pending_tasks)
    releasable_ids = {task.task_id for task in releasable}
    deferred_ids = [task.task_id for task in pending_tasks if task.task_id not in releasable_ids]
    grouped: dict[str, list[AITask]] = {}
    for task in releasable:
        grouped.setdefault(_ai_round_label(task), []).append(task)
    planned: list[tuple[str, tuple[AITask, ...]]] = []
    for label, group in grouped.items():
        for chunk in chunk_ai_tasks(group):
            planned.append((label, tuple(chunk)))
    is_128k = state.get("context_mode") == "128K"
    active_planned = planned[:1] if is_128k else planned
    if is_128k:
        deferred_ids = [*deferred_ids, *[task.task_id for _, chunk in planned[1:] for task in chunk]]
    active_ids_flat = [task.task_id for _, chunk in active_planned for task in chunk]
    signature = hashlib.sha256(
        json.dumps(
            {
                "chunks": [[label, [t.task_id for t in chunk]] for label, chunk in active_planned],
                "deferred": deferred_ids,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    prev = state.get("ai_batch_manifest")
    prev = prev if isinstance(prev, Mapping) else {}
    if (
        not initial
        and prev.get("signature") == signature
        and list(prev.get("task_ids", ())) == active_ids_flat
        and list(prev.get("deferred_task_ids", ())) == deferred_ids
        and all((_trace_dir(run_dir) / str(name)).is_file() for name in prev.get("active_files", ()))
    ):
        return tuple(str(v) for v in prev.get("active_files", ()))
    generation = 1 if initial else int(prev.get("generation", 0)) + 1 if prev else 1
    run_id = str(state.get("run_id", ""))
    active_files: list[str] = []
    batches: list[dict[str, object]] = []
    task_batch_ids: dict[str, str] = {}
    for file_number, (label, chunk) in enumerate(active_planned, 1):
        filename = (
            f"{stem}_第{file_number:02d}批.jsonl"
            if stem == "AI复核请求"
            else f"{stem}_第{generation:03d}轮_第{file_number:02d}批.jsonl"
        )
        file_batch_id = f"{run_id}-B{generation:03d}-{file_number:02d}"
        write_ai_tasks_jsonl(
            _trace_dir(run_dir) / filename,
            chunk,
            run_id=run_id,
            batch_id=file_batch_id,
        )
        active_files.append(filename)
        ids = [task.task_id for task in chunk]
        batches.append({"batch_id": file_batch_id, "round": label, "file": filename, "task_ids": ids})
        for task_id in ids:
            task_batch_ids[task_id] = file_batch_id
    _record_ai_batch_manifest(
        run_dir,
        state,
        active_files,
        active_ids_flat,
        reason=reason,
        generation=generation,
        batches=batches,
        task_batch_ids=task_batch_ids,
        deferred_task_ids=deferred_ids,
        signature=signature,
        file_sha256={
            name: hashlib.sha256((_trace_dir(run_dir) / name).read_bytes()).hexdigest()
            for name in active_files
        },
    )
    return tuple(active_files)


def _load_128k_business_scheduler(run_dir: Path, state: Mapping[str, object]) -> dict:
    run_dir = Path(run_dir)
    business_run_id = str(state.get("run_id", "") or "")
    scheduler_path = _trace_dir(run_dir) / "上下文调度状态.json"
    if not scheduler_path.is_file():
        raise RuntimeError(
            f"当前运行为128K模式但尚未初始化上下文调度，已拦住；请先执行初始化："
            f"scripts/串行上下文调度.py 初始化 --run-dir \"{run_dir}\" --mode 128K "
            f"--run-id {business_run_id} --backup-root <BackUp目录>"
        )
    scheduler_state = json.loads(scheduler_path.read_text(encoding="utf-8-sig"))
    if scheduler_state.get("context_mode") != "128K":
        raise RuntimeError("上下文调度状态不是128K模式，已拦住；请核对运行目录或重新初始化128K调度")
    bound_run = str(scheduler_state.get("run_id", "") or "")
    if not bound_run or bound_run != business_run_id:
        raise RuntimeError(
            f"128K调度run_id（{bound_run or '未绑定'}）与当前运行run_id（{business_run_id}）不对应，禁止跨运行使用；"
            f"请核对运行目录并重新执行初始化绑定当前run_id"
        )
    return scheduler_state


def record_ai_dispatch(
    run_dir: Path,
    *,
    window_id: str,
    task_ids: Sequence[str],
    batch_id: str | None = None,
    session_id: str | None = None,
    packet_path: str | Path | None = None,
    run_id: str | None = None,
) -> dict[str, object]:
    """记录一次实际派发窗口、批次与任务对应关系，供后续核对执行来源。"""
    state = _load_state(run_dir)
    _assert_inputs_unchanged(state)
    if state.get("context_mode") == "128K":
        _load_128k_business_scheduler(run_dir, state)
    if run_id and str(run_id) != str(state.get("run_id", "")):
        raise ValueError("派发run_id与当前运行不一致")
    if not str(window_id).strip():
        raise ValueError("执行窗口标识不能为空")
    manifest = state.get("ai_batch_manifest")
    manifest = manifest if isinstance(manifest, Mapping) else {}
    task_batch_ids_map = {str(k): str(v) for k, v in dict(manifest.get("task_batch_ids", {})).items()}
    active_ids = {str(v) for v in manifest.get("task_ids", ())} or set(task_batch_ids_map)
    selected = [str(task_id) for task_id in task_ids]
    if not selected or not set(selected).issubset(active_ids):
        raise ValueError("派发任务编号不属于当前放行批次任务（尚未放行的轮次不得提前登记冒领）")
    active_batch_ids = {str(item.get("batch_id")) for item in manifest.get("batches", ()) if isinstance(item, Mapping)}
    if batch_id and batch_id != manifest.get("batch_id") and batch_id not in active_batch_ids:
        raise RuntimeError("派发batch_id不是当前有效批次，禁止登记")
    if batch_id:
        for tid in selected:
            t_bid = task_batch_ids_map.get(tid, "")
            if t_bid and batch_id not in {t_bid, str(manifest.get("batch_id", ""))}:
                raise ValueError("派发batch_id与任务所属有效批次不一致")
    resolved_packet = str(packet_path or "")
    if not resolved_packet and batch_id:
        for item in manifest.get("batches", ()):
            if isinstance(item, Mapping) and item.get("batch_id") == batch_id:
                resolved_packet = str(_trace_dir(run_dir) / str(item.get("file", "")))
                break
    review_rounds = sorted({_ai_round_label(task) for task in (_ai_task_from_dict(item) for item in state.get("ai_tasks", ()) if item.get("task_id") in set(selected))})
    if len(review_rounds) > 1:
        raise ValueError("互盲不同轮次必须分开派发，禁止同一窗口或会话混派多轮")
    existing = list(state.get("ai_dispatches", ()))
    record = {
        "dispatch_id": f"{state.get('run_id', 'RUN')}-D{len(existing) + 1:04d}",
        "run_id": str(state.get("run_id", "")),
        "batch_id": str(batch_id or manifest.get("batch_id", "")),
        "window_id": str(window_id).strip(),
        "session_id": str(session_id or "").strip(),
        "task_ids": selected,
        "review_rounds": review_rounds,
        "packet_path": resolved_packet,
        "dispatched_at": datetime.now(timezone.utc).isoformat(),
    }
    state["ai_dispatches"] = (*existing, record)[-1000:]
    _save_state(run_dir, state)
    return record


def _register_ai_technical_attempts(
    state: dict[str, object],
    payloads: Sequence[Mapping[str, object]],
    invalid_ids: Sequence[str],
    duplicate_ids: Sequence[str],
    missing_ids: Sequence[str] = (),
    *,
    state_prefix: str = "ai",
    allowed_ids: set[str] | None = None,
    exclude_ids: Sequence[str] = (),
    received_at: str = "",
    task_rounds: Mapping[str, str] | None = None,
    dedup_fingerprints: Mapping[str, str] | None = None,
) -> set[str]:
    """记录明确提交但校验失败的任务；第三次失败后形成终态。"""
    attempts = {
        str(task_id): int(count)
        for task_id, count in dict(
            state.get(f"{state_prefix}_task_attempts", {})
        ).items()
    }
    terminal = {
        str(task_id)
        for task_id in state.get(f"{state_prefix}_terminal_failure_ids", ())
    }
    excluded = set(exclude_ids)
    submitted = {
        str(payload.get("task_id", "")) for payload in payloads
        if payload.get("task_id") and str(payload.get("task_id")) not in excluded
    }
    if allowed_ids is not None:
        submitted.intersection_update(allowed_ids)
    failed = submitted.intersection({*invalid_ids, *duplicate_ids, *missing_ids})
    failure_log = list(state.get(f"{state_prefix}_technical_failure_log", ()))
    now_iso = received_at or datetime.now(timezone.utc).isoformat()
    last_fps = dict(state.get(f"{state_prefix}_last_failure_fps", {})) if dedup_fingerprints is not None else {}
    for task_id in sorted(failed):
        if task_id in terminal:
            continue
        fp = str((dedup_fingerprints or {}).get(task_id, "") or "")
        if fp and last_fps.get(task_id) == fp:
            continue
        attempts[task_id] = attempts.get(task_id, 0) + 1
        if fp:
            last_fps[task_id] = fp
        is_terminal = attempts[task_id] >= 3
        if is_terminal:
            terminal.add(task_id)
        failure_log.append(
            {
                "task_id": task_id,
                "attempt": attempts[task_id],
                "status": "无有效结果" if is_terminal else "技术失败，可重试",
                "received_at": now_iso,
                "review_round": (task_rounds or {}).get(task_id, ""),
            }
        )
    if dedup_fingerprints is not None:
        state[f"{state_prefix}_last_failure_fps"] = last_fps
    state[f"{state_prefix}_task_attempts"] = attempts
    state[f"{state_prefix}_terminal_failure_ids"] = sorted(terminal)
    state[f"{state_prefix}_technical_failure_log"] = failure_log
    return terminal


def import_ai_results(
    run_dir: Path,
    result_path: Path,
    *,
    run_id: str | None = None,
    batch_id: str | None = None,
    execution_windows: Sequence[Mapping[str, object]] | None = None,
    strict_rounds: bool | None = None,
) -> AIStageResult:
    state = _load_state(run_dir)
    _assert_inputs_unchanged(state)
    assert_decision_store_consistent(run_dir, state)
    scheduler_path = _trace_dir(run_dir) / "上下文调度状态.json"
    if scheduler_path.is_file():
        scheduler_state = json.loads(scheduler_path.read_text(encoding="utf-8-sig"))
        bound_run = str(scheduler_state.get("run_id", "") or "")
        if scheduler_state.get("context_mode") == "128K" and bound_run and bound_run != str(state.get("run_id", "")):
            raise RuntimeError("128K上下文调度run_id与当前运行run_id不匹配，禁止导入混用")
    leaf_ids = {
        item.item_id for item in load_rule_pack(PROJECT_ROOT).statement_items if item.is_leaf
    }
    if int(state.get("ai_schema_version", 0)) < 2:
        raise RuntimeError("旧版AI结果格式不可复用，请新建运行目录")
    if int(state.get("ai_schema_version", 0)) >= 2:
        tasks = tuple(
            _ai_task_from_dict(item) for item in state.get("ai_tasks", ())
        )
        task_by_id = {task.task_id: task for task in tasks}
        verified_manifest = assert_ai_batch_manifest_consistent(run_dir, state)
        manifest = verified_manifest or (
            state.get("ai_batch_manifest")
            if isinstance(state.get("ai_batch_manifest"), Mapping) else {}
        )
        state_run_id = str(state.get("run_id", ""))
        batches = [b for b in manifest.get("batches", ()) if isinstance(b, Mapping)]
        batch_members = {str(b.get("batch_id")): {str(v) for v in b.get("task_ids", ())} for b in batches}
        top_batch_id = str(manifest.get("batch_id", ""))
        active_task_ids = {str(v) for v in manifest.get("task_ids", ())}
        task_batch_ids = {str(k): str(v) for k, v in dict(manifest.get("task_batch_ids", {})).items()}
        prior_results = tuple(
            structured_ai_result_from_mapping(item)
            for item in state.get("structured_ai_validation", {}).get(
                "valid_results", ()
            )
        )
        prior_valid_ids = {item.task_id for item in prior_results}
        is_128k = state.get("context_mode") == "128K"
        prior_validation_map = state.get("structured_ai_validation", {})
        prior_validation_map = prior_validation_map if isinstance(prior_validation_map, Mapping) else {}
        closed_todo_ids = (
            set(prior_valid_ids)
            | {str(v) for v in state.get("ai_terminal_failure_ids", ())}
            | {str(v) for v in state.get("ai_unverified_task_ids", ())}
            | {str(v) for v in prior_validation_map.get("terminal_failure_ids", ())}
            | {str(v) for v in prior_validation_map.get("unverified_ids", ())}
        )
        total_todo_count = sum(1 for task in tasks if task.task_id not in closed_todo_ids)

        def _reject_import(message: str) -> AIStageResult:
            prev_active = tuple(str(v) for v in manifest.get("active_files", ())) if isinstance(manifest, Mapping) else ()
            return AIStageResult(
                str(state["run_id"]),
                Path(run_dir),
                len(state.get("structured_ai_validation", {}).get("valid_results", ())),
                total_todo_count,
                "AI 未完成",
                ({"line": 0, "task_id": "", "reason": message, "action": "核对当前run_id与AI当前有效批次.json后重发"},),
                (),
                prev_active,
            )

        if run_id and str(run_id) != state_run_id:
            return _reject_import(f"传入run_id与当前运行不一致：{run_id}")
        if batch_id and batch_id != top_batch_id and batch_id not in batch_members:
            return _reject_import(f"传入batch_id不是当前有效批次：{batch_id}")
        active_packet_task_ids: set[str] | None = None
        if state.get("context_mode") == "128K" and active_task_ids:
            scheduler_128k = _load_128k_business_scheduler(run_dir, state)
            active_128k = scheduler_128k.get("active_dispatch")
            if not isinstance(active_128k, Mapping):
                raise RuntimeError(
                    "128K当前存在分类AI任务，导入前须先通过调度脚本开始任务并建立活动调度（当前无活动调度）；"
                    "如为异常残留请先执行恢复，再开始对应任务后导入"
                )
            active_files_128k = {str(v) for v in manifest.get("active_files", ())}
            raw_packet_128k = Path(str(active_128k.get("packet_path", "") or ""))
            packet_name_128k = raw_packet_128k.name
            resolved_packet_128k = raw_packet_128k.resolve()
            expected_packet_128k = (_trace_dir(run_dir) / packet_name_128k).resolve()
            file_sha_map = manifest.get("file_sha256")
            manifest_sha = str(file_sha_map.get(packet_name_128k, "") or "") if isinstance(file_sha_map, Mapping) else ""
            actual_sha = hashlib.sha256(resolved_packet_128k.read_bytes()).hexdigest() if resolved_packet_128k.is_file() else ""
            packet_rows = _read_jsonl_records(resolved_packet_128k)[0] if resolved_packet_128k.is_file() else []
            packet_line_ids = {str(rec.get("task_id", "") or "") for _, rec in packet_rows}
            batch_ids_128k: set[str] = set()
            for batch_item in batches:
                if str(batch_item.get("file", "")) == packet_name_128k:
                    batch_ids_128k.update(str(v) for v in batch_item.get("task_ids", ()))
            packet_ids_128k = (packet_line_ids & batch_ids_128k) if batch_ids_128k else packet_line_ids
            active_packet_task_ids = packet_ids_128k & active_task_ids
            dispatch_tid = str(active_128k.get("task_id", "") or "")
            if (
                packet_name_128k not in active_files_128k
                or resolved_packet_128k != expected_packet_128k
                or not actual_sha
                or actual_sha != str(active_128k.get("packet_sha256", "") or "")
                or (manifest_sha and actual_sha != manifest_sha)
                or not active_packet_task_ids
                or (dispatch_tid in task_by_id and dispatch_tid not in packet_ids_128k)
            ):
                raise RuntimeError(
                    "活动调度与当前有效任务包不对应，禁止导入旧包或非当前放行任务结果；"
                    "请先恢复当前活动调度，再按 AI当前有效批次.json 重新派发"
                )

        rows, errors = _read_jsonl_records(result_path)
        payloads: list[dict[str, object]] = []
        rows_by_task: dict[str, list[tuple[int, dict[str, object]]]] = {}
        for line_no, record in rows:
            task_id = str(record.get("task_id", ""))
            if task_id not in task_by_id:
                errors.append(_row_error(line_no, task_id, f"AI任务编号不属于当前运行：{task_id or '空'}", "仅提交当前分类AI待办任务，旧批次任务不要重复混入"))
                continue
            if active_packet_task_ids is not None and task_id not in active_packet_task_ids:
                errors.append(_row_error(line_no, task_id, "任务不属于128K活动调度的本次任务包，禁止混入其他任务结果", "仅提交当前活动调度任务包内的任务结果，其他批次须分别开始调度后导入"))
                continue
            record_run = str(record.get("run_id", "") or "")
            if record_run and record_run != state_run_id:
                errors.append(_row_error(line_no, task_id, f"结果run_id与当前运行归属不符：{record_run}", "仅提交当前运行的AI结果，旧运行结果不得混入"))
                continue
            record_batch = str(record.get("batch_id", "") or "")
            if record_batch:
                batch_ok = (record_batch in batch_members and task_id in batch_members[record_batch]) or (
                    record_batch == top_batch_id and task_id in active_task_ids
                )
                if not batch_ok:
                    errors.append(_row_error(line_no, task_id, "结果batch_id不属于该任务当前有效批次或批次已过期", "从AI当前有效批次.json核对最新batch_id后单独重发"))
                    continue
            if batch_id:
                param_batch_ok = task_id in batch_members.get(str(batch_id), set()) or (
                    str(batch_id) == top_batch_id and task_id in active_task_ids
                )
                if not param_batch_ok:
                    errors.append(_row_error(line_no, task_id, "任务不属于本次指定导入批次", "仅提交指定batch_id内且属于该批次的任务"))
                    continue
            if task_id not in active_task_ids and task_id not in prior_valid_ids:
                errors.append(_row_error(line_no, task_id, "该任务所属互盲轮次尚未放行或不属于当前有效批次", "先导入前一轮已放行任务，待程序放行当前批次后再提交"))
                continue
            payloads.append(record)
            rows_by_task.setdefault(task_id, []).append((line_no, record))
        from cashflow_direct.ai_review import _ai_business_key, validate_structured_ai_results

        prior_by_task = {item.task_id: item for item in prior_results}
        conflict_task_ids = {
            item.task_id
            for item in validate_structured_ai_results(tasks, payloads, leaf_ids).valid_results
            if item.task_id in prior_by_task
            and _ai_business_key(prior_by_task[item.task_id]) != _ai_business_key(item)
        }
        non_conflict_payloads = [
            record for record in payloads
            if str(record.get("task_id", "")) not in conflict_task_ids
        ]
        if conflict_task_ids and non_conflict_payloads:
            for task_id in sorted(conflict_task_ids):
                for line_no, _record in rows_by_task.get(task_id, ()):
                    errors.append(_row_error(
                        line_no,
                        task_id,
                        f"与已接受结果冲突，该行已隔离且保留原已通过记录：AI任务 {task_id}",
                        "已通过任务无需重交；只提交当前仍未完成任务的正确结果",
                    ))
                rows_by_task.pop(task_id, None)
            payloads = non_conflict_payloads
        validation = merge_structured_ai_results(
            tasks,
            prior_results,
            payloads,
            leaf_ids,
        )
        now_iso = datetime.now(timezone.utc).isoformat()
        prior_proofs = state.get("ai_execution_proofs", {})
        proofs = dict(prior_proofs) if isinstance(prior_proofs, Mapping) else {}
        unverified_now: set[str] = set()
        unverified_errors: list[dict[str, object]] = []
        incoming_blind = [
            item for item in validation.valid_results
            if item.review_round in {"A", "B", "C"}
            and item.task_id not in prior_valid_ids
            and item.task_id in rows_by_task
        ]
        if incoming_blind:
            if execution_windows is not None:
                effective_windows = [dict(w) for w in execution_windows if isinstance(w, Mapping)]
            else:
                dispatch_windows: list[dict[str, object]] = []
                seen_dispatch_keys: set[tuple[str, str, tuple[str, ...]]] = set()
                for record in state.get("ai_dispatches", ()):
                    if not isinstance(record, Mapping):
                        continue
                    if record.get("run_id") and str(record.get("run_id")) != state_run_id:
                        continue
                    ids = tuple(sorted(str(v) for v in record.get("task_ids", ())))
                    key = (str(record.get("window_id", "")), str(record.get("session_id", "")), ids)
                    if key in seen_dispatch_keys:
                        continue
                    seen_dispatch_keys.add(key)
                    dispatch_windows.append({
                        "window_id": str(record.get("window_id", "")),
                        "session_id": str(record.get("session_id", "")),
                        "task_ids": list(ids),
                        "batch_id": str(record.get("batch_id", "")),
                        "run_id": state_run_id,
                    })
                effective_windows = dispatch_windows
            active_files = [str(v) for v in manifest.get("active_files", ())]
            packet_map: dict[str, Path] = {}
            for item in incoming_blind:
                found_packet: Path | None = None
                for batch_item in batches:
                    if item.task_id in {str(v) for v in batch_item.get("task_ids", ())}:
                        found_packet = _trace_dir(run_dir) / str(batch_item.get("file"))
                        break
                if found_packet is None:
                    for name in active_files:
                        candidate = _trace_dir(run_dir) / name
                        if candidate.is_file() and item.task_id in candidate.read_text(encoding="utf-8-sig"):
                            found_packet = candidate
                            break
                packet_map[item.task_id] = found_packet or (_trace_dir(run_dir) / active_files[0] if active_files else Path(run_dir))
            result_rows_map = {
                item.task_id: rows_by_task[item.task_id][0][1] for item in incoming_blind
            }
            checked = verify_blind_execution(
                task_packets=packet_map,
                result_rows=result_rows_map,
                result_path=result_path,
                windows=effective_windows,
                batch_by_task=task_batch_ids,
                dispatches=state.get("ai_dispatches", ()),
                top_batch_id=top_batch_id,
                run_id=state_run_id,
            )
            prior_business_sessions: dict[tuple[str, str], str] = {}
            prior_window_rounds: dict[str, set[str]] = {}
            for tid, p in proofs.items():
                if tid in task_by_id and isinstance(p, Mapping) and p.get("verified"):
                    sid = str(p.get("session_id", ""))
                    wid = str(p.get("window_id", ""))
                    rnd = str(p.get("review_round", ""))
                    if sid:
                        prior_business_sessions[(task_by_id[tid].component_id, sid)] = rnd
                    if wid:
                        prior_window_rounds.setdefault(wid, set()).add(rnd)
            for item in incoming_blind:
                proof = dict(checked.get(item.task_id, {}))
                reason = str(proof.get("reason", "未通过执行证明核验"))
                verified = bool(proof.get("verified"))
                sid = str(proof.get("session_id", ""))
                wid = str(proof.get("window_id", ""))
                if verified:
                    if (item.component_id, sid) in prior_business_sessions and prior_business_sessions[(item.component_id, sid)] != item.review_round:
                        verified = False
                        reason = "同一业务跨互盲轮次使用同一执行会话，不能冒充独立双人"
                    elif wid in prior_window_rounds and item.review_round not in prior_window_rounds[wid]:
                        verified = False
                        reason = "执行窗口已用于其他互盲轮次，前后轮结果不得混用"
                packet_file = packet_map[item.task_id]
                line_no = rows_by_task[item.task_id][0][0]
                if verified and packet_file.is_file():
                    proofs[item.task_id] = {
                        "verified": True,
                        "session_id": sid,
                        "window_id": wid,
                        "review_round": item.review_round,
                        "component_id": item.component_id,
                        "run_id": state_run_id,
                        "batch_id": task_batch_ids.get(item.task_id, ""),
                        "packet_path": str(packet_file),
                        "packet_sha256": hashlib.sha256(packet_file.read_bytes()).hexdigest(),
                    }
                    prior_business_sessions[(item.component_id, sid)] = item.review_round
                    prior_window_rounds.setdefault(wid, set()).add(item.review_round)
                else:
                    unverified_now.add(item.task_id)
                    if is_128k:
                        unverified_errors.append(_row_error(
                            line_no,
                            item.task_id,
                            f"{reason if not verified else '任务包文件缺失'}；128K互盲核验未通过，已在原任务包停止，不计入票数、不转人工也不加派",
                            "解决办法：在新的独立执行窗口与会话分开执行当前放行原任务包，用record-ai-dispatch事前登记真实窗口会话或用--execution-windows提交一致对应关系后重交；不要换包或混入其他轮次",
                        ))
                    else:
                        unverified_errors.append(_row_error(
                            line_no,
                            item.task_id,
                            f"{reason if not verified else '任务包文件缺失'}；已按无有效复核分级出口处理，不计入互盲票数",
                            "如需计入票数请在新的独立执行窗口与会话分开执行当前放行批次，并用record-ai-dispatch或--execution-windows提交一致对应关系；否则沿用系统既定无有效结果出口",
                        ))
        state["ai_execution_proofs"] = proofs
        unverified_history = set(str(v) for v in state.get("ai_unverified_task_ids", ()))
        unverified_all = unverified_history if is_128k else (unverified_history | unverified_now)
        state["ai_unverified_task_ids"] = sorted(unverified_all)
        state["ai_unverified_pending_task_ids"] = sorted(unverified_now) if is_128k else []
        valid_results_list = tuple(
            item for item in validation.valid_results if item.task_id not in unverified_now
        )
        valid_by_task = {item.task_id: item for item in valid_results_list}
        effective_missing = tuple(task.task_id for task in tasks if task.task_id not in valid_by_task)
        task_rounds = {
            task_id: str(items[0][1].get("review_round", ""))
            for task_id, items in rows_by_task.items()
        }
        failure_fps = (
            {
                tid: hashlib.sha256(
                    json.dumps(rows_by_task[tid][0][1], ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
                ).hexdigest()
                for tid in rows_by_task
            }
            if is_128k else None
        )
        terminal_failure_ids = _register_ai_technical_attempts(
            state,
            payloads,
            validation.invalid_ids,
            validation.duplicate_ids,
            tuple(tid for tid in effective_missing if tid not in unverified_all and tid not in unverified_now),
            allowed_ids=set(task_by_id),
            exclude_ids=(*valid_by_task, *validation.duplicate_ids, *unverified_now),
            received_at=now_iso,
            task_rounds=task_rounds,
            dedup_fingerprints=failure_fps,
        )
        pending_ids = tuple(
            task_id
            for task_id in effective_missing
            if task_id not in terminal_failure_ids and task_id not in unverified_all
        )
        blocking_invalid_ids = tuple(
            task_id
            for task_id in validation.invalid_ids
            if task_id not in terminal_failure_ids
        )
        blocking_duplicate_ids = tuple(
            task_id
            for task_id in validation.duplicate_ids
            if task_id not in terminal_failure_ids
        )
        ai_round_complete = not (
            pending_ids or blocking_invalid_ids or blocking_duplicate_ids
        )
        invalid_set = set(validation.invalid_ids)
        duplicate_set = set(validation.duplicate_ids)
        for task_id in sorted(invalid_set | duplicate_set):
            entries = rows_by_task.get(task_id, ())
            for line_no, record in entries:
                if task_id in invalid_set:
                    for issue in explain_structured_ai_failure(task_by_id[task_id], record, leaf_ids):
                        errors.append({**issue, "line": line_no, "task_id": task_id})
                if task_id in duplicate_set:
                    errors.append(_row_error(
                        line_no, task_id,
                        "同一批次重复提交同一分类任务，重复项不合并",
                        "同一task_id仅提交一条有效结果；如已有有效结果则直接跳过",
                    ))
        errors.extend(unverified_errors)

        receipts = dict(state.get("ai_task_receipts", {}))
        attempts_now = dict(state.get("ai_task_attempts", {}))
        for task_id, result in valid_by_task.items():
            if task_id in prior_valid_ids and receipts.get(task_id) is not None:
                continue
            attempt_no = int(attempts_now.get(task_id, 0)) + 1 if task_id not in prior_valid_ids else max(1, int(attempts_now.get(task_id, 0)))
            receipt = {
                "run_id": str(state.get("run_id", "")),
                "task_id": task_id,
                "received_at": now_iso,
                "attempt": attempt_no,
                "review_round": result.review_round,
                "reviewer_id": result.reviewer_id,
                "model_id": result.model_id,
                "batch_id": task_batch_ids.get(task_id, ""),
                "result_path": str(result_path),
            }
            if task_id in proofs and isinstance(proofs[task_id], Mapping) and proofs[task_id].get("verified"):
                receipt["session_id"] = str(proofs[task_id].get("session_id", ""))
                receipt["window_id"] = str(proofs[task_id].get("window_id", ""))
            receipts[task_id] = receipt
        state["ai_task_receipts"] = receipts
        prior_validation = state.get("structured_ai_validation", {})
        old_renames = prior_validation.get("rejected_rename_ids", ()) if isinstance(prior_validation, Mapping) else ()
        rejected_renames = tuple(sorted({*(str(v) for v in old_renames), *validation.renamed_ids}))
        valid_dicts = [asdict(item) for item in valid_results_list]
        state["structured_ai_validation"] = {
            "valid_results": valid_dicts,
            "missing_ids": pending_ids,
            "duplicate_ids": validation.duplicate_ids,
            "invalid_ids": validation.invalid_ids,
            "terminal_failure_ids": tuple(sorted(terminal_failure_ids)),
            "unverified_ids": tuple(sorted(unverified_all)),
            "status": "AI 已完成" if ai_round_complete else "AI 未完成",
            "errors": errors,
            "rejected_rename_ids": rejected_renames,
        }
        if valid_dicts != list(prior_validation.get("valid_results", ()) if isinstance(prior_validation, Mapping) else ()) or not (_trace_dir(run_dir) / "AI结构化复核结果.jsonl").is_file():
            _persist_ai_results(run_dir, "结构化复核", valid_results_list)
            _write_trace_jsonl(run_dir, "AI结构化复核结果.jsonl", valid_results_list)
        state["classification_summary"]["ai_tasks_missing"] = len(pending_ids)
        prev_manifest = state.get("ai_batch_manifest")
        active_batch_files: tuple[str, ...] = (
            tuple(str(v) for v in prev_manifest.get("active_files", ()))
            if isinstance(prev_manifest, Mapping) else ()
        )
        if ai_round_complete:
            rules = load_rule_pack(PROJECT_ROOT)
            item_by_id = rules.item_by_id
            decisions = tuple(
                _decision_from_dict(item) for item in state["decisions"]
            )
            resolved = resolve_structured_ai_results(
                decisions,
                tasks,
                valid_results_list,
                {key: item.name for key, item in item_by_id.items()},
                {
                    key: item.normal_direction
                    for key, item in item_by_id.items()
                },
                failed_task_ids=set(terminal_failure_ids) | set(unverified_all),
                automatic_change_threshold=int(
                    state["automatic_change_threshold"]
                ),
                verified_account_paths={
                    match["component_id"]: RuleScore(**match["rule_score"])
                    for match in state.get("payable_trace", {}).get("matches", ())
                },
            )
            components = tuple(
                _component_from_dict(payload)
                for payload in state.get("components", ())
            )
            component_by_id = {
                component.component_id: component for component in components
            }
            ordered_leaf_item_ids = tuple(
                item.item_id for item in rules.statement_items if item.is_leaf
            )
            item_directions = {
                item.item_id: item.normal_direction
                for item in rules.statement_items
                if item.is_leaf
            }
            materiality = _materiality_from_state(state)
            resolved = tuple(
                apply_blank_original_fallback(
                    component_by_id[item.component_id],
                    item,
                    materiality,
                    ordered_leaf_item_ids,
                    item_directions,
                    rule_pack=rules,
                )
                for item in resolved
            )
            resolved = _refresh_vat_companion_decisions(state, resolved)
            state["decisions"] = [asdict(item) for item in resolved]
            with _store(run_dir).stage("structured_ai_resolution") as connection:
                connection.executemany(
                    "INSERT OR REPLACE INTO classification_decision(record_id, payload_json) VALUES (?, ?)",
                    (
                        (
                            item.component_id,
                            json.dumps(asdict(item), ensure_ascii=False),
                        )
                        for item in resolved
                    ),
                )
                connection.executemany(
                    "INSERT OR REPLACE INTO evidence_assessment(record_id, payload_json) VALUES (?, ?)",
                    (
                        (
                            item.component_id,
                            json.dumps(
                                _evidence_assessment_payload(item),
                                ensure_ascii=False,
                            ),
                        )
                        for item in resolved
                    ),
                )
                connection.executemany(
                    "INSERT OR REPLACE INTO decision_route(record_id, payload_json) VALUES (?, ?)",
                    (
                        (
                            item.component_id,
                            json.dumps(
                                {
                                    "component_id": item.component_id,
                                    "action": item.decision_action,
                                    "materiality_level": item.materiality_level,
                                    "resolved": item.resolved,
                                    "decision_source": item.decision_source,
                                },
                                ensure_ascii=False,
                            ),
                        )
                        for item in resolved
                    ),
                )
            followups = _build_pending_ai_followups(
                resolved,
                tuple(
                    _component_from_dict(payload)
                    for payload in state.get("components", ())
                ),
                tasks,
                state.get("company_notes", ()),
            )
            if followups:
                state["ai_tasks"] = [*state.get("ai_tasks", ()), *[asdict(item) for item in followups]]
                state["classification_summary"]["ai_tasks_missing"] = len(followups)
                state["classification_summary"]["status"] = "waiting_ai"
                state["stage"] = "waiting_ai"
                active_batch_files = _write_active_ai_batches(
                    run_dir, state, followups,
                    reason="前序轮次已接受，发放当前后续独立复核任务",
                    stem="AI后续复核请求",
                )
                status = "待AI后续复核"
                missing_count = len(followups)
            elif all(item.resolved or item.excluded for item in resolved):
                active_batch_files = _write_active_ai_batches(
                    run_dir, state, (), reason="本轮分类AI任务已全部处理完毕"
                )
                status, missing_count = _prepare_consistency_stage(state, run_dir)
            else:
                active_batch_files = _write_active_ai_batches(
                    run_dir, state, (), reason="本轮分类AI任务已全部处理完毕"
                )
                state["classification_summary"]["ai_tasks_missing"] = 0
                state["classification_summary"]["status"] = "waiting_human"
                state["stage"] = "waiting_human"
                status = "待完成人工决定"
                missing_count = 0
        else:
            state["classification_summary"]["status"] = "waiting_ai"
            state["stage"] = "waiting_ai"
            if is_128k and unverified_now:
                state["ai_no_progress_imports"] = 0
                active_batch_files = (
                    tuple(str(v) for v in prev_manifest.get("active_files", ()))
                    if isinstance(prev_manifest, Mapping) else ()
                )
            else:
                if set(valid_by_task) - prior_valid_ids:
                    state["ai_no_progress_imports"] = 0
                else:
                    state["ai_no_progress_imports"] = int(state.get("ai_no_progress_imports", 0) or 0) + 1
                    if state.get("context_mode", "1M") != "128K":
                        errors.append(_row_error(
                            0,
                            "",
                            f"第 {state['ai_no_progress_imports']} 次无进展导入：空结果、旧结果重复提交或未通过校验，已停止换批，当前有效批次保持不变，不生成新批号也不重新生成后续任务",
                            "恢复方法：请停止重复提交空包或旧结果；核对 AI当前有效批次.json 与未完成编号，在新的独立执行窗口按当前放行任务生成新结果后再导入，已达三次技术失败的任务按无有效结果出口处理",
                        ))
                unfinished_tasks = tuple(task for task in tasks if task.task_id in pending_ids)
                active_batch_files = _write_active_ai_batches(
                    run_dir, state, unfinished_tasks,
                    reason="部分结果未通过或未提交，仅重发当前未完成项；旧批次文件仅留档勿用",
                )
            status = "AI 未完成"
            missing_count = len(pending_ids)
        _save_state(run_dir, state)
        return AIStageResult(
            str(state["run_id"]),
            Path(run_dir),
            len(valid_results_list),
            missing_count,
            status,
            tuple(errors),
            tuple(sorted(invalid_set | duplicate_set | unverified_now)),
            active_batch_files,
        )


def _requires_overall_manual_override(decision: ClassificationDecision) -> bool:
    """整体重要性通常转人工；仅保留已确认的空白项目90分AI补列例外。"""
    blank_score_90_ai_fill = bool(
        decision.original_item_state in {"blank", "unstandardizable"}
        and decision.evidence_score == 90
        and decision.decision_action == "automatic_fill"
        and decision.decision_source.startswith("ai_")
    )
    return decision.decision_source != "manual" and not blank_score_90_ai_fill


def _needs_overall_manual_listing(
    decision: ClassificationDecision,
    amount_cent: int,
    overall_cent: int,
) -> bool:
    return (
        abs(amount_cent) >= overall_cent
        and _requires_overall_manual_override(decision)
    )


def confirm_manual_decisions(
    run_dir: Path,
    entries: Sequence[Mapping[str, object]],
) -> StageResult:
    state = _load_state(run_dir)
    _assert_inputs_unchanged(state)
    assert_decision_store_consistent(run_dir, state)
    if "classification_summary" not in state:
        raise RuntimeError("请先完成分类并形成待人工决定事项")
    rules = load_rule_pack(PROJECT_ROOT)
    leaf_items = {
        item.item_id: item for item in rules.statement_items if item.is_leaf
    }
    decisions = tuple(
        _decision_from_dict(item) for item in state.get("decisions", ())
    )
    decision_by_id = {item.component_id: item for item in decisions}
    component_by_id = {
        item.component_id: item
        for item in (
            _component_from_dict(payload) for payload in state.get("components", ())
        )
    }
    seen: set[str] = set()
    replacements: dict[str, ClassificationDecision] = {}
    records: list[dict[str, object]] = []
    decided_at = datetime.now(timezone.utc).isoformat()
    for index, entry in enumerate(entries, 1):
        component_id = str(entry.get("component_id", "")).strip()
        if component_id not in decision_by_id:
            raise ValueError(f"第 {index} 条人工决定找不到对应业务：{component_id}")
        if component_id in seen:
            raise ValueError(f"人工决定重复：{component_id}")
        seen.add(component_id)
        original = decision_by_id[component_id]
        if original.resolved or original.excluded:
            raise ValueError(f"业务已经取得决定，不能重复覆盖：{component_id}")
        basis = str(entry.get("basis", "")).strip()
        operator = str(entry.get("operator", "")).strip()
        excluded = bool(entry.get("exclude", False))
        item_id = str(entry.get("item_id", "")).strip()
        if excluded == bool(item_id):
            raise ValueError("人工决定必须且只能选择一个正表项目或明确排除")
        if item_id and item_id not in leaf_items:
            raise ValueError(f"人工选择的正表项目无效：{item_id}")
        if excluded:
            exclusion_type = str(entry.get("exclusion_type", "")).strip()
            authorization = authorize_exclusion(
                component_by_id[component_id],
                original,
                exclusion_type,
                {**state, "requested_exclusion": dict(entry)},
            )
            current = replace(
                original,
                system_item_id="",
                system_item_name="",
                normal_direction="net",
                reason=(
                    f"{original.reason}；人工明确排除"
                    + (f"：{basis}" if basis else "")
                ),
                resolved=True,
                excluded=True,
                decision_source="manual",
                decision_action="manual_exclude",
                exclusion_type=authorization.exclusion_type,
                confirmed_adjustment_cent=authorization.confirmed_adjustment_cent,
            )
        else:
            item = leaf_items[item_id]
            current = replace(
                original,
                system_item_id=item_id,
                system_item_name=item.name,
                normal_direction=item.normal_direction,
                reason=(
                    f"{original.reason}；人工确认"
                    + (f"：{basis}" if basis else "")
                ),
                resolved=True,
                excluded=False,
                decision_source="manual",
                decision_action="manual_decision",
            )
        replacements[component_id] = current
        records.append(
            {
                "component_id": component_id,
                "item_id": item_id,
                "excluded": excluded,
                "exclusion_type": current.exclusion_type,
                "confirmed_adjustment_cent": current.confirmed_adjustment_cent,
                "adjustment_type": str(entry.get("adjustment_type", "")).strip(),
                "basis": basis,
                "external_source": str(entry.get("external_source", "")).strip(),
                "operator": operator,
                "decided_at": str(entry.get("decided_at", "")).strip() or decided_at,
                "original_evidence_score": original.evidence_score,
                "amount_impact_cent": next(
                    int(item["cash_delta_cent"])
                    for item in state.get("components", ())
                    if item["component_id"] == component_id
                ),
                "suggest_new_rule": bool(entry.get("suggest_new_rule", False)),
            }
        )
    updated = tuple(
        replacements.get(item.component_id, item) for item in decisions
    )
    updated = _refresh_vat_companion_decisions(state, updated)
    state["decisions"] = [asdict(item) for item in updated]
    state["human_decisions"] = [*state.get("human_decisions", ()), *records]
    pending = [
        item.component_id for item in updated if not item.resolved and not item.excluded
    ]
    state["classification_summary"]["ai_tasks_missing"] = 0
    state["classification_summary"]["status"] = (
        "waiting_human" if pending else "manual_decisions_completed"
    )
    state["stage"] = state["classification_summary"]["status"]
    for key in (
        "overall_status",
        "workbook_path",
        "final_readiness",
        "consistency_groups",
        "consistency_resolution",
    ):
        state.pop(key, None)
    if not pending:
        _prepare_consistency_stage(state, run_dir)
    with _store(run_dir).stage("manual_decision") as connection:
        connection.executemany(
            "INSERT OR REPLACE INTO human_decision(record_id, payload_json) VALUES (?, ?)",
            (
                (
                    record["component_id"],
                    json.dumps(record, ensure_ascii=False),
                )
                for record in records
            ),
        )
        connection.executemany(
            "INSERT OR REPLACE INTO classification_decision(record_id, payload_json) VALUES (?, ?)",
            (
                (item.component_id, json.dumps(asdict(item), ensure_ascii=False))
                for item in updated
            ),
        )
        connection.executemany(
            "INSERT OR REPLACE INTO decision_route(record_id, payload_json) VALUES (?, ?)",
            (
                (
                    item.component_id,
                    json.dumps(
                        {
                            "component_id": item.component_id,
                            "action": item.decision_action,
                            "materiality_level": item.materiality_level,
                            "resolved": item.resolved,
                            "decision_source": item.decision_source,
                        },
                        ensure_ascii=False,
                    ),
                )
                for item in updated
            ),
        )
    _write_trace_jsonl(run_dir, "人工决定记录.jsonl", records)
    _save_state(run_dir, state)
    return StageResult(
        str(state["run_id"]),
        Path(run_dir),
        "manual_decision",
        "人工决定已记录",
        (
            "仍有待人工决定事项"
            if state.get("stage") == "waiting_human"
            else "可生成最终工作簿"
        ),
    )


def _assert_agent_gates_closed(state: Mapping[str, object], run_dir: Path | None = None) -> None:
    audit = _structure_request_audit(run_dir, state)
    if audit["tampered"]:
        raise RuntimeError(_structure_tamper_message(audit))
    if state.get("component_structure_requests"):
        raise RuntimeError("业务组成结构仍待Agent或用户确认，不能生成最终工作簿")


def export_diagnostic_run(run_dir: Path) -> FinalizeResult:
    """导出明确不可定稿的诊断底稿，保留结构待办与正式完成门禁。"""
    return finalize_run(run_dir, diagnostic_only=True)


def finalize_run(run_dir: Path, *, diagnostic_only: bool = False) -> FinalizeResult:
    state = _load_state(run_dir)
    _assert_inputs_unchanged(state)
    assert_decision_store_consistent(
        run_dir,
        state,
        allow_finalized_recovery=True,
    )
    if not diagnostic_only:
        _assert_agent_gates_closed(state, run_dir)
    else:
        pending_structure_ids = {
            str(request["voucher_key"])
            for request in state.get("component_structure_requests", ())
        }
        if any(
            str(task["voucher_key"]) in pending_structure_ids
            for task in state.get("component_structure_ai_tasks", ())
        ):
            raise RuntimeError("业务组成AI尚未完成，不能导出诊断底稿")
        if any(
            component.get("voucher_key") in pending_structure_ids
            and "structure_pending" in component.get("anomalies", ())
            and any(
                decision.get("component_id") == component.get("component_id")
                and decision.get("resolved")
                for decision in state.get("decisions", ())
            )
            for component in state.get("components", ())
        ):
            raise RuntimeError("未确定业务结构的现金被错误列入已决定项目")
    if "classification_summary" not in state:
        raise RuntimeError("请先完成自动分类")
    if int(state["classification_summary"]["ai_tasks_missing"]) > 0:
        raise RuntimeError("AI 复核尚未逐编号完成，不能生成最终结果")
    _assert_period_consistent(state)
    _assert_ai_evidence_consistent(state, require_all_tasks=True)
    assert_ai_batch_manifest_consistent(run_dir, state)
    if (
        not diagnostic_only
        and state.get("overall_status")
        and state.get("workbook_path")
        and not state.get("mapping_questions")
        and not state.get("account_mapping_questions")
    ):
        existing_output = Path(str(state["workbook_path"]))
        if existing_output.is_file():
            try:
                workbook = load_workbook(existing_output, read_only=True, data_only=False)
                workbook.close()
                recalculation = state.get("excel_recalculation", {})
                existing_hash = hashlib.sha256(existing_output.read_bytes()).hexdigest()
                final_recalculation_valid = (
                    state.get("overall_status") != "最终可使用"
                    or (
                        isinstance(recalculation, Mapping)
                        and recalculation.get("status") == "completed"
                        and recalculation.get("workbook_sha256") == existing_hash
                    )
                )
                if final_recalculation_valid:
                    return FinalizeResult(
                        str(state["run_id"]),
                        Path(run_dir),
                        existing_output,
                        str(state["overall_status"]),
                    )
                state["recovery_note"] = (
                    "原最终工作簿缺少有效的Excel完整重算记录，已改为重建"
                )
            except Exception as error:
                state["recovery_note"] = f"原结果文件无法打开，已改为重建：{error}"

    components = tuple(_component_from_dict(item) for item in state["components"])
    decisions = tuple(_decision_from_dict(item) for item in state["decisions"])
    component_by_id = {item.component_id: item for item in components}
    overall_cent = _materiality_from_state(state).overall_cent
    decisions = tuple(
        replace(
            decision,
            resolved=False,
            decision_action="human_decision",
        )
        if (
            decision.resolved
            and not decision.excluded
            and _needs_overall_manual_listing(
                decision,
                component_by_id[decision.component_id].cash_delta_cent,
                overall_cent,
            )
        )
        else decision
        for decision in decisions
    )
    decisions = _refresh_vat_companion_decisions(state, decisions)
    state["decisions"] = [asdict(item) for item in decisions]
    with _store(run_dir).stage("finalize_decision_routes") as connection:
        connection.executemany(
            "INSERT OR REPLACE INTO classification_decision(record_id, payload_json) VALUES (?, ?)",
            (
                (item.component_id, json.dumps(asdict(item), ensure_ascii=False))
                for item in decisions
            ),
        )
        connection.executemany(
            "INSERT OR REPLACE INTO decision_route(record_id, payload_json) VALUES (?, ?)",
            (
                (
                    item.component_id,
                    json.dumps(
                        {
                            "component_id": item.component_id,
                            "action": item.decision_action,
                            "materiality_level": item.materiality_level,
                            "resolved": item.resolved,
                            "decision_source": item.decision_source,
                        },
                        ensure_ascii=False,
                    ),
                )
                for item in decisions
            ),
        )
    _save_state(run_dir, state)
    unfinished_ai = tuple(
        decision.component_id
        for decision in decisions
        if not decision.resolved
        and not decision.excluded
        and decision.decision_action in _AI_PENDING_ACTIONS
    )
    if unfinished_ai:
        raise RuntimeError(
            "AI复核流程尚未完成，不能生成最终工作簿："
            + "、".join(unfinished_ai)
        )
    source_allocations = tuple(
        ComponentSourceAllocation(**item)
        for item in state.get("source_allocations", ())
    )
    readiness = validate_final_readiness(
        components,
        decisions,
        source_allocations,
        ai_tasks_missing=int(state["classification_summary"]["ai_tasks_missing"]),
        mapping_complete=(
            not state.get("mapping_questions")
            and not state.get("account_mapping_questions")
            and bool(state.get("account_mapping_records"))
            and all(
                item.get("status") == "confirmed"
                for item in state.get("account_mapping_records", ())
            )
        ),
        versions_consistent=True,
    )
    state["final_readiness"] = asdict(readiness)
    _save_state(run_dir, state)
    entries = tuple(_entry_from_dict(item) for item in state["entries"])
    entry_by_id = {entry.entry_id: entry for entry in entries}
    rules = load_rule_pack(PROJECT_ROOT)
    leaf_item_ids = tuple(
        item.item_id for item in rules.statement_items if item.is_leaf
    )

    def original_statement_amount(
        decision: ClassificationDecision,
        component: CashflowComponent,
    ) -> int:
        item = rules.item_by_id.get(decision.original_standard_item_id)
        if item is None:
            return 0
        return statement_amount_cent(
            component.cash_delta_cent,
            item.normal_direction,
        )
    comparison = None
    existing = None
    existing_path = state.get("existing_statement_path")
    if existing_path:
        reference_years = frozenset(
            int(year.group(1))
            for entry in entries
            if (year := re.match(r"(\d{4})", entry.voucher_date))
        )
        existing = parse_existing_statement(Path(str(existing_path)), rules, reference_years)
        if isinstance(existing, MappingQuestion):
            raise RuntimeError("客户现有正表仍有无法映射的项目，请先确认")

    balances = state.get("cash_balances", {})
    layers = build_statement_layers(
        components,
        decisions,
        rules,
        existing=existing,
        opening_cent=balances.get("opening_cent"),
        fx_cent=balances.get("fx_cent"),
        additional_system_adjustments=internal_transfer_statement_adjustments(
            entries,
            tuple(
                InternalTransferLeg(**item)
                for item in state.get("internal_transfers", ())
            ),
            rules,
        ),
    )
    statement = layers.automatic_baseline
    statement_check = validate_statement(statement)
    if not statement_check.valid:
        raise RuntimeError("正表金额勾稽失败：" + "；".join(statement_check.errors))
    if existing is not None:
        comparison = compare_statement(
            existing,
            statement,
            system_adjustments=layers.system_adjustments,
            manual_adjustments=layers.manual_adjustments,
            detail_reconstruction=layers.detail_reconstruction,
        )
    reconciliation = reconcile_cash(
        layers.final_statement,
        balances.get("opening_cent"),
        balances.get("closing_cent"),
        balances.get("fx_cent"),
        components=components,
        decisions=decisions,
        confirmed_adjustment_cent=sum(
            decision.confirmed_adjustment_cent for decision in decisions
        ),
    )
    duplicate_groups = assign_duplicate_items(
        find_suspected_duplicates(
            components, _materiality_from_state(state).performance_cent
        ),
        decisions,
    )
    component_by_id = {item.component_id: item for item in components}
    file_name_by_id = {
        str(item["file_id"]): Path(str(item["path"])).name for item in state["files"]
    }

    def evidence_status(decision: ClassificationDecision) -> str:
        return "|".join(
            (
                f"总分:{decision.evidence_score}",
                f"路径:{decision.account_path_quality}",
                f"摘要:{decision.summary_quality}",
                f"来源冲突:{decision.source_conflict}",
                f"业务冲突:{decision.business_conflict}",
            )
        )

    def forced_check_reason(decision: ClassificationDecision) -> str:
        return "|".join(
            name
            for name, active in (
                ("科目上下级业务性质矛盾", bool(decision.account_contradictions)),
                ("公司规则冲突", decision.company_rule_conflict),
                ("增值税基础业务缺失", decision.vat_base_missing),
                ("净额资料缺失", decision.net_item_facts_missing),
                ("个税对象不明", decision.individual_tax_fact_missing),
                ("方向不相容", decision.direction_status == "incompatible"),
            )
            if active
        )
    consistency_unresolved = tuple(
        state.get("consistency_resolution", {}).get("unresolved", ())
    )
    consistency_unresolved_component_ids = {
        str(component_id)
        for payload in consistency_unresolved
        for component_id in payload.get("component_ids", ())
    }
    unresolved_list = [
        UnresolvedDecision(
            component_id=decision.component_id,
            cash_delta_cent=component_by_id[decision.component_id].cash_delta_cent,
            cash_direction=(
                "inflow" if component_by_id[decision.component_id].cash_delta_cent > 0 else "outflow"
            ),
            original_item=component_by_id[decision.component_id].original_item_text,
            system_item_id=(
                decision.system_item_id or decision.original_standard_item_id
            ),
            review_status=(
                "上下级科目业务性质矛盾，待用户核实决定"
                if decision.account_contradictions
                else "统一动作表要求人工决定"
            ),
            counterpart_group=_review_text_pattern(
                "、".join(component_by_id[decision.component_id].counterpart_accounts)
            ),
            summary_pattern=_review_text_pattern(
                component_by_id[decision.component_id].summary
            ),
            alternative_item_ids=tuple(
                dict.fromkeys(
                    item
                    for item in decision.candidate_item_ids
                    if item
                    and item
                    != (decision.system_item_id or decision.original_standard_item_id)
                )
            ) or tuple(
                item_id
                for item_id in leaf_item_ids
                if item_id
                != (decision.system_item_id or decision.original_standard_item_id)
            ),
            reason=decision.reason,
            system_statement_amount_cent=original_statement_amount(
                decision, component_by_id[decision.component_id]
            ),
            source_locations=tuple(
                dict.fromkeys(
                    f"{file_name_by_id.get(entry_by_id[key].source.file_id, entry_by_id[key].source.file_id)}|{entry_by_id[key].source.sheet_name}|{entry_by_id[key].source.cell_range}"
                    for key in component_by_id[decision.component_id].source_keys
                    if key in entry_by_id
                )
            ),
            mandatory=(
                abs(component_by_id[decision.component_id].cash_delta_cent)
                >= _materiality_from_state(state).overall_cent
            ),
            baseline_item_code=decision.original_standard_item_id,
            follows_component_id=(
                decision.vat_base_component_id
                if decision.decision_action == "vat_follow_base"
                else ""
            ),
            decision_action=decision.decision_action,
            system_candidate_signature="|".join(decision.candidate_item_ids),
            account_path_signature="|".join(
                component_by_id[decision.component_id].counterpart_accounts
            ),
            summary_business_signature=(
                "|".join(filter(None, (decision.business_object, decision.purpose)))
                or _review_text_pattern(component_by_id[decision.component_id].summary)
            ),
            evidence_status=evidence_status(decision),
            forced_check_reason=forced_check_reason(decision),
        )
        for decision in decisions
        if (
            not decision.resolved
            and not decision.excluded
            and decision.component_id not in consistency_unresolved_component_ids
        )
    ]
    for payload in consistency_unresolved:
        candidate_by_component = {
            str(item[0]): tuple(str(value) for value in item[1])
            for item in payload.get("candidate_item_ids", ())
        }
        for component_id in payload.get("component_ids", ()):
            component_id = str(component_id)
            component = component_by_id[component_id]
            decision = next(
                item for item in decisions if item.component_id == component_id
            )
            unresolved_list.append(
                UnresolvedDecision(
                    component_id=component_id,
                    cash_delta_cent=component.cash_delta_cent,
                    cash_direction=(
                        "inflow" if component.cash_delta_cent > 0 else "outflow"
                    ),
                    original_item=component.original_item_text,
                    system_item_id=(
                        decision.system_item_id or decision.original_standard_item_id
                    ),
                    review_status=(
                        "同一业务组仍待人工决定："
                        + str(payload["group_id"])
                    ),
                    counterpart_group=_review_text_pattern(
                        "、".join(component.counterpart_accounts)
                    ),
                    summary_pattern=_review_text_pattern(component.summary),
                    alternative_item_ids=tuple(
                        item_id
                        for item_id in candidate_by_component.get(component_id, ())
                        if item_id
                        != (decision.system_item_id or decision.original_standard_item_id)
                    ),
                    reason=str(payload["reason"]),
                    system_statement_amount_cent=original_statement_amount(
                        decision, component
                    ),
                    source_locations=tuple(
                        dict.fromkeys(
                            f"{file_name_by_id.get(entry_by_id[key].source.file_id, entry_by_id[key].source.file_id)}|{entry_by_id[key].source.sheet_name}|{entry_by_id[key].source.cell_range}"
                            for key in component.source_keys
                            if key in entry_by_id
                        )
                    ),
                    group_impact_cent=int(payload["gross_cent"]),
                    mandatory=abs(component.cash_delta_cent) >= _materiality_from_state(state).overall_cent,
                    baseline_item_code=decision.original_standard_item_id,
                    follows_component_id=(
                        decision.vat_base_component_id
                        if decision.decision_action == "vat_follow_base"
                        else ""
                    ),
                    decision_action=decision.decision_action,
                    system_candidate_signature="|".join(decision.candidate_item_ids),
                    account_path_signature="|".join(component.counterpart_accounts),
                    summary_business_signature=(
                        "|".join(filter(None, (decision.business_object, decision.purpose)))
                        or _review_text_pattern(component.summary)
                    ),
                    evidence_status=evidence_status(decision),
                    forced_check_reason=(
                        forced_check_reason(decision) or str(payload["reason"])
                    ),
                )
            )
    unresolved = tuple(unresolved_list)
    # 大额自动判断即使已确定也须进入人工表；已经由人工决定的事项不得重复确认。
    listed_ids = {item.component_id for item in unresolved_list}
    for decision in decisions:
        if (
            decision.excluded
            or decision.decision_source == "manual"
            or decision.component_id in listed_ids
        ):
            continue
        component = component_by_id[decision.component_id]
        if not _needs_overall_manual_listing(
            decision,
            component.cash_delta_cent,
            _materiality_from_state(state).overall_cent,
        ):
            continue
        unresolved_list.append(
            UnresolvedDecision(
                component_id=component.component_id,
                cash_delta_cent=component.cash_delta_cent,
                cash_direction=(
                    "inflow" if component.cash_delta_cent > 0 else "outflow"
                ),
                original_item=component.original_item_text,
                system_item_id=decision.system_item_id,
                review_status="达到财务报表整体重要性，强制人工复核",
                counterpart_group=_review_text_pattern(
                    "、".join(component.counterpart_accounts)
                ),
                summary_pattern=_review_text_pattern(component.summary),
                alternative_item_ids=(),
                reason=decision.reason,
                system_statement_amount_cent=original_statement_amount(
                    decision, component
                ),
                source_locations=tuple(
                    dict.fromkeys(
                        f"{file_name_by_id.get(entry_by_id[key].source.file_id, entry_by_id[key].source.file_id)}|{entry_by_id[key].source.sheet_name}|{entry_by_id[key].source.cell_range}"
                        for key in component.source_keys
                        if key in entry_by_id
                    )
                ),
                mandatory=True,
                baseline_item_code=decision.original_standard_item_id,
                follows_component_id=(
                    decision.vat_base_component_id
                    if decision.decision_action == "vat_follow_base"
                    else ""
                ),
                decision_action="human_decision",
                system_candidate_signature="|".join(decision.candidate_item_ids),
                account_path_signature="|".join(component.counterpart_accounts),
                summary_business_signature=(
                    "|".join(filter(None, (decision.business_object, decision.purpose)))
                    or _review_text_pattern(component.summary)
                ),
                evidence_status=evidence_status(decision),
                forced_check_reason="达到财务报表整体重要性，强制人工复核",
            )
        )
    unresolved = tuple(unresolved_list)
    review_batches, _obsolete_low_amount_batches = partition_review_batches(
        unresolved,
        _materiality_from_state(state).performance_cent,
        all_leaf_item_ids=leaf_item_ids,
    )
    state["review_batches"] = [asdict(item) for item in review_batches]
    state["important_review_batches"] = [asdict(item) for item in review_batches]
    low_amount_fallback_batches = build_low_amount_fallback_batches(
        components,
        decisions,
    )
    state["low_amount_fallback_batches"] = [
        asdict(item) for item in low_amount_fallback_batches
    ]
    state.pop("low_amount_review_batches", None)
    consistency_group_by_component: dict[str, Mapping[str, object]] = {}
    for group in state.get("consistency_groups", ()):
        for component_id in group.get("component_ids", ()):
            consistency_group_by_component[str(component_id)] = group
    consistency_status_by_group = {
        str(item["group_id"]): item
        for item in state.get("consistency_resolution", {}).get("statuses", ())
    }
    tier_names = dict(_PIPELINE_RULES.output_policy["materiality_labels"])
    trace_rows_list: list[dict[str, object]] = []
    for component, decision in zip(components, decisions, strict=True):
        source_entries = tuple(
            entry_by_id[key] for key in component.source_keys if key in entry_by_id
        )
        consistency_group = consistency_group_by_component.get(
            component.component_id, {}
        )
        consistency_status = consistency_status_by_group.get(
            str(consistency_group.get("group_id", "")), {}
        )
        trace_rows_list.append(
            {
                "记录类型": "现金流业务组成",
                "摘要": component.summary,
                "现金变化": component.cash_delta_cent / 100,
                "原现流项目": component.original_item_text,
                "对方科目": "、".join(component.counterpart_accounts),
                "自动判定现流项目": decision.system_item_name or "不进入正表",
                "判断理由": decision.reason,
                "证据强度": _EVIDENCE_TIER_TEXT.get(decision.evidence_level, decision.evidence_level),
                "证据得分": decision.evidence_score,
                "异常": "、".join(_ANOMALY_TEXT.get(anomaly, anomaly) for anomaly in component.anomalies),
                "决策来源": _DECISION_SOURCE_TEXT.get(decision.decision_source, decision.decision_source),
                "方向依据": "、".join(
                    dict.fromkeys(flow_direction_source(entry) for entry in source_entries)
                ),
                "来源文件": "、".join(
                    dict.fromkeys(
                        file_name_by_id.get(entry.source.file_id, entry.source.file_id)
                        for entry in source_entries
                    )
                ),
                "来源工作表": "、".join(
                    dict.fromkeys(entry.source.sheet_name for entry in source_entries)
                ),
                "来源单元格": "、".join(
                    dict.fromkeys(entry.source.cell_range for entry in source_entries)
                ),
                "一致性复核状态": consistency_status.get("status", ""),
                "一致性复核理由": consistency_status.get("reason", ""),
                "一致性重要性层级": tier_names.get(
                    str(consistency_group.get("tier", "")), ""
                ),
                "决策来源(技术)": decision.decision_source,
                "命中规则(技术)": decision.matched_rule_id,
                "业务组成编号(技术)": component.component_id,
                "来源占用键(技术)": "、".join(component.source_keys),
                "业务组编号(技术)": consistency_group.get("group_id", ""),
            }
        )
    for transfer in state.get("internal_transfers", ()):
        entry = entry_by_id.get(str(transfer["entry_id"]))
        trace_rows_list.append(
            {
                "记录类型": "内部划转排除",
                "摘要": "" if entry is None else entry.summary,
                "现金变化": int(transfer["matched_cent"]) / 100,
                "原现流项目": "" if entry is None else entry.original_flow_item,
                "对方科目": "" if entry is None else entry.counterpart_name,
                "自动判定现流项目": "不进入正表",
                "判断理由": "现金及现金等价物内部划转",
                "证据强度": "高",
                "异常": "内部划转已排除",
                "方向依据": "内部划转",
                "来源文件": "" if entry is None else file_name_by_id.get(entry.source.file_id, entry.source.file_id),
                "来源工作表": "" if entry is None else entry.source.sheet_name,
                "来源单元格": "" if entry is None else entry.source.cell_range,
                "一致性复核状态": "",
                "一致性复核理由": "",
                "一致性重要性层级": "",
                "决策来源(技术)": "system",
                "命中规则(技术)": "INTERNAL-TRANSFER",
                "业务组成编号(技术)": transfer["entry_id"],
                "来源占用键(技术)": transfer["entry_id"],
                "业务组编号(技术)": "",
            }
        )
    trace_rows = tuple(trace_rows_list)
    trace_rows = build_trace_rows(
        entries,
        components,
        decisions,
        source_allocations,
        state.get("materiality_assessments", ()),
        rules,
        state,
        file_name_by_id,
    )
    difference_rows = build_original_auto_differences(
        entries,
        components,
        decisions,
        frozenset(
            str(item["entry_id"])
            for item in state.get("internal_transfers", ())
        ),
        rules,
        file_name_by_id,
    )
    mapping_rows = tuple(
        {
            "文件": item["file"],
            "工作表": item["sheet"],
            "表头行": item["header_rows"],
            "字段映射": json.dumps(item["roles"], ensure_ascii=False),
        }
        for item in state.get("mappings", ())
    ) + tuple(
        {
            "文件": item["file"],
            "工作表": item["sheet"],
            "表头行": item["cell"],
            "字段映射": f"{item['kind']}：{item['message']}",
        }
        for item in state.get("normalization_issues", ())
    )
    statement_unconfirmed = any(
        state.get("statement_confirmations", {}).get(
            f"{item['file_id']}:statement:{item['sheet']}"
        ) != "use"
        for item in state.get("statement_candidates", ())
    )
    blocking_readiness_errors = tuple(
        error
        for error in readiness.errors
        if not error.startswith("仍待人工决定：")
    )
    isolated_invalid_input = any(
        decision.decision_action == "isolate_invalid_input"
        for decision in decisions
    )
    normalization_errors = tuple(
        item
        for item in state.get("normalization_issues", ())
        if item.get("kind") == "错误"
    )
    isolated_input_errors = bool(
        isolated_invalid_input
        and normalization_errors
        and all(
            "摘要为空" in str(item.get("message", ""))
            or "对方科目" in str(item.get("message", ""))
            for item in normalization_errors
        )
    )
    if diagnostic_only:
        status = "诊断材料，不可作为最终表；业务结构及人工事项仍须核实"
    elif blocking_readiness_errors:
        status = "诊断材料，不可作为最终表"
    elif statement_unconfirmed:
        status = "草稿：存在未核对的疑似正表"
    elif (
        normalization_errors
        and not isolated_input_errors
    ):
        status = "诊断材料，不可作为最终表"
    elif (
        review_batches
        or any(group.blocks_manual_completion for group in duplicate_groups)
    ):
        status = "待完成人工确认"
    elif reconciliation.status != "最终现金流量表勾稽成功":
        status = "草稿：现金流量表与货币资金变动的勾稽核对未完成或存在差异"
    else:
        status = "最终可使用"
    dictionary_valid = {
        str(item.get("account", "")): item
        for item in state.get("account_dictionary", {}).get("valid_results", ())
    }
    level1_mapping_by_original = {
        str(item.get("original_level1", "")): item
        for item in state.get("account_mapping_records", ())
    }
    standardized_by_voucher: dict[str, list[NormalizedEntry]] = {}
    for entry in _standardized_entries_from_state(state):
        standardized_by_voucher.setdefault(entry.voucher_key, []).append(entry)
    counterpart_paths = tuple(
        sorted(
            {
                (raw, standardized, component.account_mapping_status)
                for component in components
                for raw, standardized in _component_path_pairs(
                    component, standardized_by_voucher.get(component.voucher_key, ())
                )
                if raw.strip()
            }
        )
    )
    dictionary_rows = tuple(
        {
            "客户原路径": raw_path,
            "客户一级科目": raw_levels[0] if raw_levels else "未识别",
            "标准一级科目": standard_levels[0] if mapping_status == "confirmed" and standard_levels else "待确认",
            "中间层级": "_".join(standard_levels[1:-1]) if len(standard_levels) > 2 else "",
            "末级明细": standard_levels[-1] if standard_levels else "",
            "规范化路径": "_".join(standard_levels) if mapping_status == "confirmed" and standard_levels else raw_path,
            "科目语义": str(
                _dictionary_display_result(dictionary_valid, standard_path, raw_path).get(
                    "semantic", "未记录"
                )
            ),
            "疑似项目": str(
                _dictionary_display_result(dictionary_valid, standard_path, raw_path).get(
                    "item_id", "未记录"
                )
            ),
            "证据状况": "已形成完整路径",
            "依据": str(
                _dictionary_display_result(dictionary_valid, standard_path, raw_path).get(
                    "basis", "内置规则或本行业务来源"
                )
            ),
            "适用NOTE": str(
                _dictionary_display_result(dictionary_valid, standard_path, raw_path).get(
                    "note_id", ""
                )
            ),
            "映射状态": "已确认" if mapping_status == "confirmed" else "待确认（流程已停止）",
            "一级科目映射候选": "、".join(
                str(item)
                for item in level1_mapping_by_original.get(
                    raw_levels[0] if raw_levels else "", {}
                ).get("candidate_standard_names", ())
            ) or "无自动候选",
            "一级科目映射依据": str(
                level1_mapping_by_original.get(
                    raw_levels[0] if raw_levels else "", {}
                ).get("basis", "未记录")
            ),
        }
        for raw_path, standard_path, mapping_status, raw_levels, standard_levels in (
            (
                raw_path,
                standard_path,
                mapping_status,
                split_account_levels(raw_path),
                split_account_levels(standard_path),
            )
            for raw_path, standard_path, mapping_status in counterpart_paths
        )
    )
    consistency_status = {
        str(item.get("group_id", "")): item
        for item in state.get("consistency_resolution", {}).get("statuses", ())
    }
    consistency_rows = tuple(
        {
            "同一凭证内不同分类的处理结果": str(
                consistency_status.get(str(group.get("group_id", "")), {}).get(
                    "status", "等待人工复核"
                )
            ),
            "为什么需要整组检查以及检查依据": str(
                consistency_status.get(str(group.get("group_id", "")), {}).get(
                    "reason", "相同原始来源形成不同项目"
                )
            ),
            "该组金额与采用的复核要求": (
                f"{int(group.get('gross_cent', 0)) / 100:,.2f}元；"
                f"有效重要性为{tier_names.get(str(group.get('materiality_level', '')), str(group.get('materiality_level', '')))}"
            ),
            "业务组成编号": "、".join(group.get("component_ids", ())),
        }
        for group in state.get("consistency_groups", ())
    )
    cash_account_names = {
        str(key): tuple(str(name) for name in names)
        for key, names in state["cash_scope"].get("account_names_by_key", ())
    }

    def cash_account_display_name(key: str) -> str:
        names = cash_account_names.get(key, ())
        return "、".join(names) if names else key

    model = WorkbookModel(
        statement=statement,
        rules=rules,
        comparison=comparison,
        review_batches=review_batches,
        low_amount_fallback_batches=low_amount_fallback_batches,
        duplicate_groups=duplicate_groups,
        ai_records=_ai_records_from_state(state),
        cash_scope_rows=(
            tuple(
                {"科目": cash_account_display_name(str(key)), "决定": "纳入"}
                for key in state["cash_scope"]["included_keys"]
            )
            + tuple(
                {"科目": cash_account_display_name(str(key)), "决定": "不纳入"}
                for key in state["cash_scope"]["excluded_keys"]
            )
        ),
        reconciliation=reconciliation,
        trace_rows=trace_rows,
        difference_rows=difference_rows,
        mapping_rows=mapping_rows,
        overall_status=status,
        automatic_change_threshold=int(state["automatic_change_threshold"]),
        unconfirmed_statement=statement_unconfirmed,
        dictionary_rows=dictionary_rows,
        consistency_rows=consistency_rows,
        manual_adjustments=layers.manual_adjustments,
    )
    sequence = 1
    while True:
        suffix = "" if sequence == 1 else f"_重建{sequence}"
        prefix = "现金流量表诊断稿及复核底稿" if diagnostic_only else "现金流量表正表及复核底稿"
        workbook_path = Path(run_dir) / f"{prefix}{suffix}.xlsx"
        temporary_path = workbook_path.with_name(f"{workbook_path.stem}_生成中.xlsx")
        if not workbook_path.exists() and not temporary_path.exists():
            break
        sequence += 1
    build_output_workbook(model, temporary_path)
    if status == "最终可使用":
        recalculate_workbook_with_excel(temporary_path)
    output_check = validate_final_output(temporary_path, model)
    if not output_check.valid:
        raise RuntimeError("输出工作簿验收失败：" + "；".join(output_check.errors))
    _replace_with_windows_retry(temporary_path, workbook_path)
    store = _store(run_dir)
    with store.stage("finalize") as connection:
        connection.executemany(
            "INSERT OR REPLACE INTO classification_decision(record_id, payload_json) VALUES (?, ?)",
            ((item.component_id, json.dumps(asdict(item), ensure_ascii=False)) for item in decisions),
        )
        connection.executemany(
            "INSERT OR REPLACE INTO statement_value(record_id, payload_json) VALUES (?, ?)",
            (
                (item_id, json.dumps({"amount_cent": amount}, ensure_ascii=False))
                for item_id, amount in statement.values.items()
            ),
        )
        connection.executemany(
            "INSERT OR REPLACE INTO review_batch(record_id, payload_json) VALUES (?, ?)",
            (
                (item.batch_id, json.dumps(asdict(item), ensure_ascii=False))
                for item in review_batches
            ),
        )
        connection.executemany(
            "INSERT OR REPLACE INTO duplicate_group(record_id, payload_json) VALUES (?, ?)",
            ((item.group_id, json.dumps(asdict(item), ensure_ascii=False)) for item in duplicate_groups),
        )
        if comparison is not None:
            connection.executemany(
                "INSERT OR REPLACE INTO statement_comparison(record_id, payload_json) VALUES (?, ?)",
                ((item.item_id, json.dumps(asdict(item), ensure_ascii=False)) for item in comparison.rows),
            )
        connection.execute(
            "INSERT OR REPLACE INTO reconciliation(record_id, payload_json) VALUES (?, ?)",
            ("cash_reconciliation", json.dumps(asdict(reconciliation), ensure_ascii=False)),
        )
    state["reconciliation"] = asdict(reconciliation)
    if diagnostic_only:
        state["diagnostic_workbook_path"] = str(workbook_path)
        state["diagnostic_status"] = status
    else:
        state["workbook_path"] = str(workbook_path)
        state["overall_status"] = status
        state["stage"] = "finalized"
    if status == "最终可使用":
        state["excel_recalculation"] = {
            "status": "completed",
            "recalculated_at": datetime.now(timezone.utc).isoformat(),
            "workbook_sha256": hashlib.sha256(workbook_path.read_bytes()).hexdigest(),
        }
    elif not diagnostic_only:
        state.pop("excel_recalculation", None)
    _save_state(run_dir, state)
    return FinalizeResult(str(state["run_id"]), Path(run_dir), workbook_path, status)
