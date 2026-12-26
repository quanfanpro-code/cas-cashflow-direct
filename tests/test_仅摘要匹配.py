from __future__ import annotations

import copy
import inspect
import json
from pathlib import Path

import pytest
from openpyxl import Workbook

import cashflow_direct.components as components_mod
import cashflow_direct.component_structure as structure_mod
from cashflow_direct.account_dictionary import (
    AccountDictionary,
    AccountSemanticEntry,
    _entry_from_path_result,
    analyze_account_path,
    load_account_semantic_rules,
    load_common_dictionary,
)
from cashflow_direct.classification import (
    _is_unknown_service_individual_tax,
    classify_component,
    load_rule_pack,
    route_classification_decisions,
)
from cashflow_direct.component_structure import (
    plan_from_agent_proposal,
    structure_word_layers,
)
from cashflow_direct.components import (
    build_cashflow_components,
    confirm_cash_scope,
    discover_cash_scope,
)
from cashflow_direct.models import MaterialityAmounts
from cashflow_direct.rule_registry import (
    DICTIONARY_MATCHING_ENV,
    load_rule_registry,
)
from cashflow_direct.summary_semantics import (
    analyze_summary,
    build_summary_agent_task,
    load_summary_rules,
    merge_summary_agent_slots,
)
from cashflow_direct.versions import current_versions
from tests.fixture_factory import _component_entry, cashflow_component


ROOT = Path(__file__).resolve().parents[1]
TAX_SUMMARY = "支付员工个税"
TAX_ACCOUNT = "应交税费_个人所得税"
THRESHOLDS = MaterialityAmounts(
    overall_cent=100_000_000,
    performance_cent=50_000_000,
    trivial_cent=10_000_000,
)


def _entry(n: int, account: str, amount: int, summary: str, voucher: str = "V-STRUCT"):
    return _component_entry(
        n,
        voucher,
        account,
        debit_cent=max(amount, 0),
        credit_cent=max(-amount, 0),
        summary=summary,
    )


def _scope_for(rows):
    proposal = discover_cash_scope(rows)
    return confirm_cash_scope(proposal, {c.account_key: "include" for c in proposal.candidates})


def _span(summary: str, slot: str, value: str, text: str) -> dict[str, object]:
    start = summary.index(text)
    return {
        "slot": slot,
        "value": value,
        "text": text,
        "start": start,
        "end": start + len(text),
    }


def _summary_facts(
    summary: str,
    specs: list[tuple[str, str, str]],
    rules_off,
):
    bare = analyze_summary(summary, rules_off)
    assert bare.status == "needs_agent"
    assert bare.candidate_item_ids == ()
    payload = {
        "outcome": "resolved",
        "spans": [_span(summary, slot, value, text) for slot, value, text in specs],
    }
    return bare, merge_summary_agent_slots(bare, payload, rules_off)


def test_开关仅关摘要匹配含否定与摘要九组_科目恒开且版本区分(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(DICTIONARY_MATCHING_ENV, raising=False)
    on_summary_rules = load_summary_rules(ROOT)
    on_account_rules = load_account_semantic_rules(ROOT)
    on_layers = structure_word_layers()
    on_policy = structure_mod.resolved_structure_policy(
        load_rule_registry(ROOT).special_policy["component_structure"]["relations"]
    )
    on_registry = load_rule_registry(ROOT)
    on_versions = current_versions(ROOT)

    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "off")
    off_summary_rules = load_summary_rules(ROOT)
    off_account_rules = load_account_semantic_rules(ROOT)
    off_layers = structure_word_layers()
    off_policy = structure_mod.resolved_structure_policy(
        load_rule_registry(ROOT).special_policy["component_structure"]["relations"]
    )
    off_registry = load_rule_registry(ROOT)
    off_versions = current_versions(ROOT)

    assert on_summary_rules["keyword_matching_enabled"] is True
    assert off_summary_rules["keyword_matching_enabled"] is False
    assert on_account_rules.keyword_matching is True
    assert off_account_rules.keyword_matching is True

    summary_list_keys = (
        "internal_transfer_summary_terms",
        "noncash_summary_terms",
        "accrual_terms",
        "payroll_terms",
        "period_change_terms",
        "individual_tax_terms",
        "individual_tax_object_terms",
    )
    for key in summary_list_keys:
        assert on_layers["summary"][key]
        assert off_layers["summary"][key] == []
        assert off_policy[key] == []
    for key in ("on_behalf_pattern", "deduction_object_pattern"):
        assert on_layers["summary"][key] != structure_mod._NON_MATCHING_PATTERN
        assert off_layers["summary"][key] == structure_mod._NON_MATCHING_PATTERN
        assert off_policy[key] == structure_mod._NON_MATCHING_PATTERN

    for key in (
        "principal_account_terms",
        "interest_account_terms",
        "vat_account_terms",
        "restricted_terms",
        "individual_tax_terms",
        "individual_tax_object_terms",
    ):
        assert on_layers["account"][key]
        assert off_layers["account"][key] == on_layers["account"][key]
    assert off_policy["principal_accounts"] == on_policy["principal_accounts"]
    assert off_policy["interest_accounts"] == on_policy["interest_accounts"]
    assert off_policy["vat_accounts"] == on_policy["vat_accounts"]

    on_neg = analyze_summary("未支付设备款", on_summary_rules)
    off_neg = analyze_summary("未支付设备款", off_summary_rules)
    assert any("negated" in s.slot or s.slot == "negation" for s in on_neg.spans)
    assert off_neg.status == "needs_agent"
    assert off_neg.candidate_item_ids == ()
    assert not any("negated" in s.slot or s.slot == "negation" for s in off_neg.spans)

    on_path = analyze_account_path("原材料_钢材", on_account_rules)
    off_path = analyze_account_path("原材料_钢材", off_account_rules)
    assert off_path.outflow_candidate_item_ids == on_path.outflow_candidate_item_ids == ("CFO-04",)
    assert off_path.concepts == on_path.concepts
    assert off_path.quality == on_path.quality

    assert on_registry.fingerprint != off_registry.fingerprint
    assert on_versions["rule_center"] != off_versions["rule_center"]
    assert on_versions["dictionary_matching"] != off_versions["dictionary_matching"]


def test_科目提示企业规则原凭证引用在关模式保留(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "off")
    proposal = discover_cash_scope(
        (_entry(1, "1002 银行存款_保证金业务手续费", 10_000, "保证金划转"),)
    )
    assert "保证金" in proposal.candidates[0].restricted_terms
    assert proposal.candidates[0].system_suggestion == "confirm"
    period_prop = discover_cash_scope(
        (_entry(2, "1002 银行存款", 10_000, "解除质押"),)
    )
    assert period_prop.candidates[0].period_change_terms == ()

    custom = AccountSemanticEntry(
        account="应付账款_专款",
        semantic="企业确认专款",
        item_id="",
        basis="企业已确认规则",
        confidence="high",
        layer="custom",
        note_id="NOTE-1",
        outflow_item_id="CFO-04",
        candidate_item_ids=("CFO-04",),
        outflow_candidate_item_ids=("CFO-04",),
        quality_score=45,
    )
    comp = cashflow_component("支付专款", -10_000, ("应付账款_专款",), "")
    summary_result = _summary_facts(
        "支付专款",
        [("cash_action", "outflow", "支付"), ("business_object", "generic_settlement", "专款")],
        load_summary_rules(ROOT),
    )[1]
    dec = classify_component(
        comp,
        load_rule_pack(ROOT),
        AccountDictionary((custom,)),
        {comp.summary: summary_result},
    )
    assert dec.account_path_candidate_item_ids == ("CFO-04",)
    assert dec.account_path_quality == 45

    cross_voucher = (
        _entry(1, "管理费用_维修费", 100, "付维修", voucher="V-1"),
        _entry(2, "银行存款", -100, "付维修", voucher="V-2"),
    )
    with pytest.raises(ValueError, match="同一凭证"):
        plan_from_agent_proposal(
            cross_voucher,
            ("E2",),
            {
                "business_groups": [
                    {
                        "main_entry_ids": ["E1"],
                        "settlement_entry_ids": [],
                        "cash_shares": [{"entry_id": "E2", "amount_cent": -100}],
                    }
                ],
                "noncash_groups": [],
            },
        )


def test_关摘要语义补充精确比较不搜词且不足不放行(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "off")
    rules_off = load_summary_rules(ROOT)
    s = "支付货款"
    bare, merged = _summary_facts(
        s,
        [("cash_action", "outflow", "支付"), ("business_object", "trade_goods", "货款")],
        rules_off,
    )
    assert [sp for sp in bare.spans if sp.slot in {"cash_action", "business_object"}] == []
    assert merged.status == "agent_complete"
    assert merged.candidate_item_ids == ("CFO-04",)
    on_result = analyze_summary(s, {**rules_off, "keyword_matching_enabled": True})
    assert merged.candidate_item_ids == on_result.candidate_item_ids
    assert merged.quality == on_result.quality

    bad_slice = {
        "outcome": "resolved",
        "spans": [
            {"slot": "cash_action", "value": "outflow", "text": "收款", "start": 0, "end": 2},
            _span(s, "business_object", "trade_goods", "货款"),
        ],
    }
    with pytest.raises(ValueError, match="不一致"):
        merge_summary_agent_slots(bare, bad_slice, rules_off)

    outside = {
        "outcome": "resolved",
        "spans": [
            _span(s, "cash_action", "outflow", "支付"),
            {"slot": "business_object", "value": "trade_goods", "text": "款", "start": 1, "end": 3},
        ],
    }
    # start/end 与 text 长度不符先被拒绝
    with pytest.raises(ValueError, match="区间"):
        merge_summary_agent_slots(bare, outside, rules_off)

    with pytest.raises(ValueError, match="不得返回"):
        merge_summary_agent_slots(
            bare,
            {
                "outcome": "resolved",
                "item_id": "CFO-04",
                "spans": [_span(s, "cash_action", "outflow", "支付")],
            },
            rules_off,
        )
    with pytest.raises(ValueError, match="枚举值"):
        merge_summary_agent_slots(
            bare,
            {"outcome": "resolved", "spans": [_span(s, "business_object", "invented", "货款")]},
            rules_off,
        )

    insufficient = merge_summary_agent_slots(
        bare, {"outcome": "source_insufficient", "spans": []}, rules_off
    )
    assert insufficient.status == "agent_insufficient"
    assert insufficient.candidate_item_ids == ()
    assert insufficient.quality.value == 0
    unknown_comp = cashflow_component(s, -10_000, ("陌生路径XYZ",), "")
    dec = classify_component(
        unknown_comp,
        load_rule_pack(ROOT),
        AccountDictionary(()),
        {s: insufficient},
    )
    assert dec.candidate_status == "no_candidate"
    assert dec.evidence_score == 0
    assert dec.system_item_id == ""


def test_取消工资计提特殊改写_恢复开模式原条件() -> None:
    assert "dictionary_matching_enabled" not in inspect.getsource(structure_mod._business_groups)
    assert (
        "dictionary_matching_enabled"
        not in inspect.getsource(structure_mod._resolve_voucher_structure_base)
    )
    assert '_has(r.summary, policy["payroll_terms"])' in inspect.getsource(
        structure_mod._business_groups
    )
    assert '_has(row.summary, policy["accrual_terms"])' in inspect.getsource(
        structure_mod._resolve_voucher_structure_base
    )


def _run_employee_tax(off: bool, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "off" if off else "on")
    sr_rules = load_summary_rules(ROOT)
    ac_rules = load_account_semantic_rules(ROOT)
    if off:
        _, sr = _summary_facts(
            TAX_SUMMARY,
            [
                ("cash_action", "outflow", "支付"),
                ("counterparty_role", "employee", "员工"),
                ("business_object", "staff_individual_tax", "个税"),
            ],
            sr_rules,
        )
    else:
        sr = analyze_summary(TAX_SUMMARY, sr_rules)
        assert sr.status == "rule_complete"
    path = analyze_account_path(TAX_ACCOUNT, ac_rules)
    dictionary = AccountDictionary((_entry_from_path_result(path),), ac_rules)
    pack = load_rule_pack(ROOT)
    results = []
    for original in ("", "支付给职工以及为职工支付的现金"):
        comp = cashflow_component(TAX_SUMMARY, -2_000_000, (TAX_ACCOUNT,), original)
        dec = classify_component(comp, pack, dictionary, {TAX_SUMMARY: sr})
        routed = route_classification_decisions((comp,), (dec,), THRESHOLDS).decisions[0]
        results.append((dec, routed))
    return sr, results


def test_支付员工个税补事实两模式自动45分_股东对象不被覆盖(monkeypatch: pytest.MonkeyPatch) -> None:
    sr_on, on_res = _run_employee_tax(False, monkeypatch)
    sr_off, off_res = _run_employee_tax(True, monkeypatch)
    assert sr_off.candidate_item_ids == sr_on.candidate_item_ids == ("CFO-05",)
    assert sr_off.quality == sr_on.quality

    for (dec_on, k_on), (dec_off, k_off), expected_action in zip(
        on_res, off_res, ("automatic_fill", "automatic_keep")
    ):
        assert dec_on.system_item_id == dec_off.system_item_id == "CFO-05"
        assert dec_on.evidence_score == dec_off.evidence_score == 45
        assert dec_off.individual_tax_fact_missing is False
        assert k_on.individual_tax_fact_missing is False
        assert k_off.individual_tax_fact_missing is False
        assert k_off.decision_action == k_on.decision_action == expected_action
        assert k_off.evidence_score == 45 and k_off.system_item_id == "CFO-05"

    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "off")
    sr_rules = load_summary_rules(ROOT)
    ac_rules = load_account_semantic_rules(ROOT)
    _, sr = _summary_facts(
        "支付股东个税",
        [
            ("cash_action", "outflow", "支付"),
            ("counterparty_role", "shareholder", "股东"),
            ("business_object", "staff_individual_tax", "个税"),
        ],
        sr_rules,
    )
    a = analyze_account_path(TAX_ACCOUNT, ac_rules)
    comp = cashflow_component("支付股东个税", -2_000_000, (TAX_ACCOUNT,), "")
    dec = classify_component(comp, load_rule_pack(ROOT), AccountDictionary((_entry_from_path_result(a),)), {"支付股东个税": sr})
    routed = route_classification_decisions((comp,), (dec,), THRESHOLDS).decisions[0]
    assert dec.individual_tax_fact_missing is False
    assert routed.individual_tax_fact_missing is False


def test_无对象仍按原复核与否定保护(monkeypatch: pytest.MonkeyPatch) -> None:
    for mode in ("on", "off"):
        monkeypatch.setenv(DICTIONARY_MATCHING_ENV, mode)
        sr_rules = load_summary_rules(ROOT)
        ac_rules = load_account_semantic_rules(ROOT)
        if mode == "off":
            _, sr = _summary_facts(
                "支付个税",
                [("cash_action", "outflow", "支付"), ("business_object", "staff_individual_tax", "个税")],
                sr_rules,
            )
        else:
            sr = analyze_summary("支付个税", sr_rules)
        a = analyze_account_path(TAX_ACCOUNT, ac_rules)
        comp = cashflow_component("支付个税", -2_000_000, (TAX_ACCOUNT,), "")
        dec = classify_component(comp, load_rule_pack(ROOT), AccountDictionary((_entry_from_path_result(a),)), {"支付个税": sr})
        routed = route_classification_decisions((comp,), (dec,), THRESHOLDS).decisions[0]
        assert dec.individual_tax_fact_missing is True
        assert routed.individual_tax_fact_missing is True
        assert routed.decision_action not in {"automatic_fill", "automatic_keep", "automatic_change"}

    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "off")
    sr_off = load_summary_rules(ROOT)
    _, non_emp = _summary_facts(
        "支付非员工个税",
        [("cash_action", "outflow", "支付"), ("business_object", "staff_individual_tax", "个税")],
        sr_off,
    )
    comp_non_emp = cashflow_component("支付非员工个税", -2_000_000, (TAX_ACCOUNT,), "")
    dec_non_emp = classify_component(comp_non_emp, load_rule_pack(ROOT), AccountDictionary(()), {comp_non_emp.summary: non_emp})
    assert dec_non_emp.individual_tax_fact_missing is True

    _, neg_receipt = _summary_facts(
        "未收到个税",
        [("negation", "negative", "未"), ("business_object", "staff_individual_tax", "个税")],
        sr_off,
    )
    assert neg_receipt.candidate_item_ids == ()
    assert all(span.value != "inflow" for span in neg_receipt.spans)

    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "on")
    neg_summary = "支付非员工个税"
    assert _is_unknown_service_individual_tax(
        cashflow_component(neg_summary, -100, (TAX_ACCOUNT,))
    ) is True
    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "off")
    assert _is_unknown_service_individual_tax(
        cashflow_component(neg_summary, -100, (TAX_ACCOUNT,))
    ) is False


def test_复杂业务方案复用原接口_金额差1分拒绝(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = (
        _entry(1, "银行存款", -1000, "支付维修费"),
        _entry(2, "管理费用_维修费", 1000, "支付维修费"),
        _entry(3, "预付账款", 200, "另项内部结算"),
        _entry(4, "其他应收款", -200, "另项内部结算"),
        _entry(5, "应付账款_材料款", 300, "支付材料款"),
        _entry(6, "其他应收款_保证金", -100, "支付材料款"),
        _entry(7, "银行存款", -200, "支付材料款"),
    )
    proposal = {
        "business_groups": [
            {
                "main_entry_ids": ["E2"],
                "settlement_entry_ids": [],
                "cash_shares": [{"entry_id": "E1", "amount_cent": -1000}],
            },
            {
                "main_entry_ids": ["E5"],
                "settlement_entry_ids": ["E6"],
                "cash_shares": [{"entry_id": "E7", "amount_cent": -200}],
            },
        ],
        "noncash_groups": [{"entry_ids": ["E3", "E4"]}],
    }
    scope = _scope_for(rows)
    plan_from_agent_proposal(rows, ("E1", "E7"), proposal)
    for mode in ("on", "off"):
        monkeypatch.setenv(DICTIONARY_MATCHING_ENV, mode)
        result = build_cashflow_components(rows, scope, structure_agent_plans={"V-STRUCT": proposal})
        assert not result.structure_requests
        assert sorted(c.cash_delta_cent for c in result.components) == [-1000, -200]

    forged = copy.deepcopy(proposal)
    forged["business_groups"][1]["cash_shares"][0]["amount_cent"] = -201
    with pytest.raises(ValueError):
        plan_from_agent_proposal(rows, ("E1", "E7"), forged)
    with pytest.raises(ValueError):
        build_cashflow_components(rows, scope, structure_agent_plans={"V-STRUCT": forged})


def _interest_rows():
    return (
        _entry(1, "财务费用_利息收入", -40, "银行结息"),
        _entry(2, "银行存款_本币", 40, "银行结息"),
        _entry(3, "银行存款_本币", -713121, "销户转款至总部账户"),
        _entry(4, "银行存款_本币", 713121, "销户转款至总部账户"),
    )


def test_关模式销户转款混结息_无候选时模型指明内部划转(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = _interest_rows()
    scope = _scope_for(rows)

    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "off")
    off_default = build_cashflow_components(rows, scope)
    assert off_default.excluded_internal_transfers == ()
    assert len(off_default.structure_requests) == 1
    assert off_default.structure_requests[0].candidate_plans == ()
    assert off_default.structure_requests[0].candidate_entry_id_combinations == ()

    proposal = {
        "business_groups": [],
        "noncash_groups": [],
        "internal_transfer_entry_ids": ["E3", "E4"],
    }
    off_filled = build_cashflow_components(
        rows, scope, structure_agent_plans={"V-STRUCT": proposal}
    )
    assert off_filled.structure_requests == ()
    assert {leg.entry_id for leg in off_filled.excluded_internal_transfers} == {"E3", "E4"}
    assert all(leg.matched_cent == 713121 for leg in off_filled.excluded_internal_transfers)
    assert [c.cash_delta_cent for c in off_filled.components] == [40]
    assert off_filled.components[0].counterpart_accounts == ("财务费用_利息收入",)
    reversed_filled = build_cashflow_components(
        tuple(reversed(rows)), scope, structure_agent_plans={"V-STRUCT": proposal}
    )
    assert off_filled.components == reversed_filled.components
    assert {leg.entry_id for leg in off_filled.excluded_internal_transfers} == {
        leg.entry_id for leg in reversed_filled.excluded_internal_transfers
    }

    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "on")
    on_default = build_cashflow_components(rows, scope)
    assert off_filled == on_default


def test_内部划转现金行可与剩余业务组方案同时回填(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "off")
    rows = (
        _entry(1, "银行存款", -1000, "支付维修费"),
        _entry(2, "管理费用_维修费", 1000, "支付维修费"),
        _entry(3, "预付账款", 200, "另项内部结算"),
        _entry(4, "其他应收款", -200, "另项内部结算"),
        _entry(5, "银行存款", -713121, "销户转款"),
        _entry(6, "银行存款", 713121, "销户转款"),
    )
    scope = _scope_for(rows)
    proposal = {
        "internal_transfer_entry_ids": ["E5", "E6"],
        "business_groups": [
            {
                "main_entry_ids": ["E2"],
                "settlement_entry_ids": [],
                "cash_shares": [{"entry_id": "E1", "amount_cent": -1000}],
            }
        ],
        "noncash_groups": [{"entry_ids": ["E3", "E4"]}],
    }
    result = build_cashflow_components(rows, scope, structure_agent_plans={"V-STRUCT": proposal})
    assert {leg.entry_id for leg in result.excluded_internal_transfers} == {"E5", "E6"}
    assert [c.cash_delta_cent for c in result.components] == [-1000]
    assert not result.structure_requests


def test_内部划转回填防伪造与有候选绕过(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "off")
    rows = _interest_rows()
    scope = _scope_for(rows)

    for bad_ids in (
        ["E3"],
        ["E3", "E3"],
        ["E3", "E99"],
        ["E1", "E2"],
        [],
        ["E1"],
        [123, 456],
    ):
        with pytest.raises(ValueError):
            build_cashflow_components(
                rows,
                scope,
                structure_agent_plans={
                    "V-STRUCT": {"internal_transfer_entry_ids": bad_ids}
                },
            )

    with pytest.raises(ValueError, match="不属于本凭证"):
        build_cashflow_components(
            rows + (_entry(9, "银行存款_本币", -50, "其他凭证转款", voucher="V-OTHER"),),
            scope,
            structure_agent_plans={"V-STRUCT": {"internal_transfer_entry_ids": ["E9"]}},
        )

    not_zero_rows = rows + (_entry(5, "银行存款_本币", 10, "销户转款至总部账户"),)
    with pytest.raises(ValueError, match="正负净零"):
        build_cashflow_components(
            not_zero_rows,
            _scope_for(not_zero_rows),
            structure_agent_plans={"V-STRUCT": {"internal_transfer_entry_ids": ["E3", "E4", "E5"]}},
        )

    mixed_noncash_rows = rows + (_entry(5, "其他应付款_往来", 10, "销户转款至总部账户"), _entry(6, "管理费用_其他", -10, "销户转款至总部账户"))
    with pytest.raises(ValueError):
        build_cashflow_components(
            mixed_noncash_rows,
            _scope_for(mixed_noncash_rows),
            structure_agent_plans={"V-STRUCT": {"internal_transfer_entry_ids": ["E3", "E4"]}},
        )

    for bad_proposal in (
        {},
        {"item_id": "CFI-06", "internal_transfer_entry_ids": ["E3", "E4"]},
        {"business_groups": []},
    ):
        with pytest.raises(ValueError):
            build_cashflow_components(
                rows, scope, structure_agent_plans={"V-STRUCT": bad_proposal}
            )

    # 不凭零和直接排除：未提供模型指明时，即使正负净零也不进入内部划转
    assert build_cashflow_components(rows, scope).excluded_internal_transfers == ()

    # 有完整候选时拒绝绕过结构搜索与模型自拟方案
    candidate_plan = components_mod.resolve_voucher_structure(
        rows[:2], ("E2",), components_mod._relation_policy()
    ).plan
    from cashflow_direct.component_structure import StructureSearchResult

    fake_search = StructureSearchResult(candidate_plan, (candidate_plan,), True, "已有候选")
    with monkeypatch.context() as m:
        m.setattr(components_mod, "resolve_voucher_structure", lambda *a, **k: fake_search)
        with pytest.raises(ValueError, match="已有确定结果或完整结构候选"):
            components_mod._agent_internal_transfer_rows(
                list(rows), [rows[1], rows[2], rows[3]], ["E3", "E4"], {}
            )


def test_有结构候选时禁止Agent自拟方案(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "off")
    rows = (
        _entry(1, "管理费用_办公费", 100, "付办公费"),
        _entry(2, "应付账款_甲", 200, "付货款"),
        _entry(3, "银行存款", -100, "付办公费"),
        _entry(4, "银行存款", -200, "付货款"),
    )
    from dataclasses import replace

    rows = tuple(
        replace(row, counterpart_name="银行存款" if row.account_name != "银行存款" else "应付账款")
        for row in rows
    )
    scope = _scope_for(rows)
    search = components_mod.resolve_voucher_structure(
        rows, ("E3", "E4"), components_mod._relation_policy()
    )
    assert search.candidates
    proposal = {
        "business_groups": [
            {
                "main_entry_ids": ["E1"],
                "settlement_entry_ids": [],
                "cash_shares": [{"entry_id": "E3", "amount_cent": -100}],
            },
            {
                "main_entry_ids": ["E2"],
                "settlement_entry_ids": [],
                "cash_shares": [{"entry_id": "E4", "amount_cent": -200}],
            },
        ],
        "noncash_groups": [],
    }
    with pytest.raises(ValueError, match="已有完整候选"):
        build_cashflow_components(rows, scope, structure_agent_plans={"V-STRUCT": proposal})


def _write_interest_workbook(root: Path) -> Path:
    path = root / "ledger.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "序时账"
    ws.append(["日期", "凭证号", "摘要", "科目", "借方", "贷方"])
    for s, acc, d, c in (
        ("银行结息", "财务费用_利息收入", None, 0.4),
        ("银行结息", "1002 银行存款_本币", 0.4, None),
        ("销户转款至总部账户", "1002 银行存款_本币", None, 7131.21),
        ("销户转款至总部账户", "1002 银行存款_本币", 7131.21, None),
    ):
        ws.append(["2026-01-01", "记-1", s, acc, d, c])
    bal = wb.create_sheet("现金余额资料")
    bal.append(["项目", "金额"])
    bal.append(["期初现金及现金等价物余额", 10000])
    bal.append(["期末现金及现金等价物余额", 10000.4])
    bal.append(["汇率变动对现金及现金等价物的影响", 0])
    wb.save(path)
    wb.close()
    return path


def test_管道确认内部划转回填_防伪门禁与留痕闭环(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import cashflow_direct.pipeline as pipeline

    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "off")
    source = _write_interest_workbook(tmp_path)
    pre = pipeline.run_preflight([source], ("10000", "500", "50"), tmp_path)
    pipeline.confirm_cash_scope(pre.run_dir, pre.recommended_cash_decisions)
    first = pipeline.run_classification(pre.run_dir)
    assert first.status == "待摘要语义确认"

    state = pipeline._load_state(first.run_dir)
    requests = state["component_structure_requests"]
    assert len(requests) == 1
    request = requests[0]
    assert request["candidate_plans"] == []
    assert request["candidate_entry_id_combinations"] == []
    vk = request["voucher_key"]
    it_ids = [
        row["entry_id"]
        for row in request["source_entries"]
        if row["summary"] == "销户转款至总部账户"
    ]
    assert len(it_ids) == 2

    with pytest.raises(ValueError):
        pipeline.confirm_component_structure(
            first.run_dir,
            {vk: {"agent_plan": {"internal_transfer_entry_ids": it_ids[:1]}, "reason": "只给一行"}},
        )
    with pytest.raises(ValueError, match="依据"):
        pipeline.confirm_component_structure(
            first.run_dir,
            {vk: {"agent_plan": {"internal_transfer_entry_ids": it_ids}, "reason": "  "}},
        )

    agent_plan = {
        "business_groups": [],
        "noncash_groups": [],
        "internal_transfer_entry_ids": it_ids,
    }
    done = pipeline.confirm_component_structure(
        first.run_dir, {vk: {"agent_plan": agent_plan, "reason": "同一完整摘要销户转款整组净零"}}
    )
    assert done.status == "completed"
    state2 = pipeline._load_state(first.run_dir)
    assert not state2.get("component_structure_requests")
    assert pipeline._structure_request_audit(first.run_dir, state2)["tampered"] is False
    pipeline._assert_agent_gates_closed(state2, first.run_dir)

    fake_only_it_empty = {
        "component_structure_agent_plans": {
            "X": {"business_groups": [], "internal_transfer_entry_ids": []}
        }
    }
    assert "X" not in pipeline._confirmed_structure_vouchers(fake_only_it_empty)
    assert vk in pipeline._confirmed_structure_vouchers(state2)

    second = pipeline.run_classification(first.run_dir)
    assert second.status == "待摘要语义确认"
    state3 = pipeline._load_state(first.run_dir)
    assert not state3.get("component_structure_requests")
    answer_path = tmp_path / "summary-insufficient.jsonl"
    answer_path.write_text(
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
            for task in state3["summary_semantics"]["tasks"]
        ),
        encoding="utf-8",
    )
    assert pipeline.import_summary_results(first.run_dir, answer_path)["status"] == "摘要语义已导入"
    third = pipeline.run_classification(first.run_dir)
    assert third.status == "consistency_completed"
    final_state = pipeline._load_state(first.run_dir)
    transfers = final_state["internal_transfers"]
    assert {item["entry_id"] for item in transfers} == set(it_ids)
    assert pipeline._structure_request_audit(first.run_dir, final_state)["tampered"] is False


def test_内部划转回填_未消费附加分组一律拒绝(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "off")
    rows = _interest_rows()
    scope = _scope_for(rows)

    for bad_groups in (
        {"business_groups": [{"错误行": "E25"}], "noncash_groups": []},
        {"business_groups": [], "noncash_groups": [{"entry_ids": ["E25"]}]},
    ):
        with pytest.raises(ValueError):
            build_cashflow_components(
                rows,
                scope,
                structure_agent_plans={
                    "V-STRUCT": {**bad_groups, "internal_transfer_entry_ids": ["E3", "E4"]}
                },
            )

    # 剩余行仍进入关系搜索时，错误行或被划转行引用也必须被原校验器拒绝
    extended = rows + (
        _entry(5, "管理费用_其他", 30, "另项费用"),
        _entry(6, "其他应收款_其他", -30, "另项费用"),
    )
    ext_scope = _scope_for(extended)
    for bad_main in ("E25", "E4"):
        with pytest.raises(ValueError):
            build_cashflow_components(
                extended,
                ext_scope,
                structure_agent_plans={
                    "V-STRUCT": {
                        "internal_transfer_entry_ids": ["E3", "E4"],
                        "business_groups": [
                            {
                                "main_entry_ids": [bad_main],
                                "settlement_entry_ids": [],
                                "cash_shares": [{"entry_id": "E2", "amount_cent": 40}],
                            }
                        ],
                        "noncash_groups": [{"entry_ids": ["E5", "E6"]}],
                    }
                },
            )

    # 仅提交内部划转（不带业务分组键）且其余自动处理成功时正常计为已使用
    it_only = build_cashflow_components(
        rows,
        scope,
        structure_agent_plans={"V-STRUCT": {"internal_transfer_entry_ids": ["E3", "E4"]}},
    )
    assert not it_only.structure_requests
    assert {leg.entry_id for leg in it_only.excluded_internal_transfers} == {"E3", "E4"}

    # 管道确认入口同样拒绝未消费的附加分组，且不污染原待办状态
    import cashflow_direct.pipeline as pipeline

    source = _write_interest_workbook(tmp_path)
    pre = pipeline.run_preflight([source], ("10000", "500", "50"), tmp_path)
    pipeline.confirm_cash_scope(pre.run_dir, pre.recommended_cash_decisions)
    pipeline.run_classification(pre.run_dir)
    st = pipeline._load_state(pre.run_dir)
    req = st["component_structure_requests"][0]
    vk = req["voucher_key"]
    it_ids = [
        row["entry_id"]
        for row in req["source_entries"]
        if row["summary"] == "销户转款至总部账户"
    ]
    with pytest.raises(ValueError):
        pipeline.confirm_component_structure(
            pre.run_dir,
            {
                vk: {
                    "agent_plan": {
                        "business_groups": [{"错误行": "E25"}],
                        "noncash_groups": [],
                        "internal_transfer_entry_ids": it_ids,
                    },
                    "reason": "附加伪造分组不应被忽略",
                }
            },
        )
    st_after = pipeline._load_state(pre.run_dir)
    assert len(st_after["component_structure_requests"]) == 1
    assert not st_after.get("component_structure_agent_plans")


def test_内部划转回填_禁止排光现金和遗漏孤立非现金(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "off")
    base_transfer = (
        _entry(3, "银行存款_本币", -713121, "销户转款至总部账户"),
        _entry(4, "银行存款_本币", 713121, "销户转款至总部账户"),
    )
    for nc_amount in (12, -12):
        rows = base_transfer + (_entry(5, "应付账款", nc_amount, "应付挂账"),)
        scope = _scope_for(rows)
        default_build = build_cashflow_components(rows, scope)
        assert default_build.excluded_internal_transfers == ()
        covered_ids = {key for c in default_build.components for key in c.source_keys}
        assert "E5" in covered_ids
        with pytest.raises(ValueError, match="混合凭证|现金行"):
            build_cashflow_components(
                rows,
                scope,
                structure_agent_plans={"V-STRUCT": {"internal_transfer_entry_ids": ["E3", "E4"]}},
            )

    # 排光本组后仍剩现金但非现金孤立未闭合时，也不能仅凭自动兜底标记已使用
    unclosed = (
        _interest_rows()[1],
        base_transfer[0],
        base_transfer[1],
        _entry(5, "应付账款", 12, "应付挂账"),
        _entry(6, "银行存款_本币", 12, "其他收款"),
    )
    unclosed_scope = _scope_for(unclosed)
    with pytest.raises(ValueError, match="未自动闭合"):
        build_cashflow_components(
            unclosed,
            unclosed_scope,
            structure_agent_plans={"V-STRUCT": {"internal_transfer_entry_ids": ["E3", "E4"]}},
        )

    # 正常自动识别不受模型回填入口限制：开模式原样排除、关模式未给方案时不自动排除
    on_rows = _interest_rows()
    on_scope = _scope_for(on_rows)
    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "on")
    on_auto = build_cashflow_components(on_rows, on_scope)
    assert {leg.entry_id for leg in on_auto.excluded_internal_transfers} == {"E3", "E4"}
    assert [c.cash_delta_cent for c in on_auto.components] == [40]


def _insufficient_summary_result(summary: str, rules):
    bare = analyze_summary(summary, rules)
    return merge_summary_agent_slots(bare, {"outcome": "source_insufficient", "spans": []}, rules)


def test_关模式个税兼看科目词层_主审样例双模式一致(monkeypatch: pytest.MonkeyPatch) -> None:
    pack = load_rule_pack(ROOT)
    th = MaterialityAmounts(overall_cent=1_000_000, performance_cent=500_000, trivial_cent=10_000)
    outcomes = {}
    for mode in ("on", "off"):
        monkeypatch.setenv(DICTIONARY_MATCHING_ENV, mode)
        dictionary = load_common_dictionary(ROOT)
        sr_rules = load_summary_rules(ROOT)
        if mode == "off":
            sr = _insufficient_summary_result("支付款项", sr_rules)
        else:
            sr = analyze_summary("支付款项", sr_rules)
        comp = cashflow_component("支付款项", -50_000, ("应交税费_个人所得税",), "")
        dec = classify_component(comp, pack, dictionary, {"支付款项": sr})
        routed = route_classification_decisions((comp,), (dec,), th).decisions[0]
        outcomes[mode] = (routed.individual_tax_fact_missing, routed.decision_action)
    assert outcomes["on"] == (True, "human_decision")
    assert outcomes["off"] == outcomes["on"]

    # 明示员工事实在关模式不被科目词层覆盖，仍自动45分；裸 decision 的 IT-OFF 路由保持不覆盖
    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "off")
    sr_rules = load_summary_rules(ROOT)
    ac_rules = load_account_semantic_rules(ROOT)
    _, emp_sr = _summary_facts(
        TAX_SUMMARY,
        [
            ("cash_action", "outflow", "支付"),
            ("counterparty_role", "employee", "员工"),
            ("business_object", "staff_individual_tax", "个税"),
        ],
        sr_rules,
    )
    dictionary = load_common_dictionary(ROOT)
    emp_comp = cashflow_component(TAX_SUMMARY, -2_000_000, (TAX_ACCOUNT,), "")
    emp_dec = classify_component(emp_comp, pack, dictionary, {TAX_SUMMARY: emp_sr})
    emp_routed = route_classification_decisions((emp_comp,), (emp_dec,), THRESHOLDS).decisions[0]
    assert emp_dec.individual_tax_fact_missing is False
    assert emp_routed.individual_tax_fact_missing is False
    assert emp_routed.decision_action == "automatic_fill" and emp_routed.evidence_score == 45

    from cashflow_direct.models import ClassificationDecision

    bare_dec = ClassificationDecision(
        component_id="IT-OFF-CHECK",
        system_item_id="CFO-06",
        system_item_name="支付的各项税费",
        normal_direction="outflow",
        matched_rule_id="T",
        reason="t",
        evidence_level="medium",
        resolved=False,
        evidence_score=45,
        original_item_state="blank",
    )
    bare_comp = cashflow_component("代扣个人所得税", -50_000, (TAX_ACCOUNT,), "", component_id="IT-OFF-CHECK")
    bare_routed = route_classification_decisions((bare_comp,), (bare_dec,), THRESHOLDS).decisions[0]
    assert bare_routed.individual_tax_fact_missing is False


def test_关模式个税科目词层_否定前缀保留(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "off")
    pack = load_rule_pack(ROOT)
    dictionary = load_common_dictionary(ROOT)
    sr_rules = load_summary_rules(ROOT)
    sr = _insufficient_summary_result("支付款项", sr_rules)

    def missing_for_account(account: str) -> bool:
        comp = cashflow_component("支付款项", -50_000, (account,), "")
        dec = classify_component(comp, pack, dictionary, {"支付款项": sr})
        return dec.individual_tax_fact_missing

    assert missing_for_account("应交税费_非个人所得税") is False
    assert missing_for_account("应交税费_非职工个人所得税") is True
    assert missing_for_account("应交税费_职工个人所得税") is False
