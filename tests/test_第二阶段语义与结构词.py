from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from cashflow_direct.account_dictionary import AccountDictionary, analyze_account_path, load_account_semantic_rules
from cashflow_direct.classification import classify_component, load_rule_pack, route_classification_decisions
from cashflow_direct.components import (
    build_cashflow_components,
    confirm_cash_scope,
    discover_cash_scope,
    structure_term_policy,
)
from cashflow_direct.models import CashflowComponent, ClassificationDecision, MaterialityAmounts
from cashflow_direct.rule_registry import DICTIONARY_MATCHING_ENV, load_rule_registry
from cashflow_direct.summary_semantics import (
    analyze_summary,
    build_summary_agent_task,
    load_summary_rules,
    merge_summary_agent_slots,
)
from cashflow_direct.vat_companion import (
    apply_vat_companion_relations,
    build_vat_companion_relations,
    is_vat_account_path,
)
from cashflow_direct.components import ComponentSourceAllocation
from tests.fixture_factory import _component_entry


ROOT = Path(__file__).resolve().parents[1]


def _span_value(rule_entry_slot: str, term: str, rules: dict) -> str:
    section_by_slot = {
        "cash_action": "cash_actions",
        "business_object": "business_objects",
        "refund": "modifiers",
        "negation": "modifiers",
    }
    for entry in rules["lexicons"][section_by_slot[rule_entry_slot]]:
        if entry["slot"] == rule_entry_slot and term in entry.get("terms", ()):
            return entry["value"]
    raise AssertionError(f"未找到词表项：{rule_entry_slot}/{term}")


def _agent_span(summary: str, slot: str, value: str, text: str, occurrence: int = 0) -> dict:
    start = -1
    for _ in range(occurrence + 1):
        start = summary.index(text, start + 1)
    return {"slot": slot, "value": value, "text": text, "start": start, "end": start + len(text)}


# ---------- 1. 否定修饰作用域与二次搜索保护 ----------

def test_negation_only_negates_governed_fact_and_keeps_payment_unaffected() -> None:
    rules = load_summary_rules(ROOT)
    baseline = analyze_summary("已支付自用设备款", rules)

    mixed = analyze_summary("已支付自用设备款，尚未收到发票", rules)
    assert "CFI-06" in mixed.candidate_item_ids
    assert mixed.quality == baseline.quality
    neg_spans = [span for span in mixed.spans if span.slot == "negation"]
    assert neg_spans and all(mixed.summary[s.start : s.end] == s.text for s in neg_spans)

    for text in ("未收到税费返还", "没有收到税费返还", "尚未收到税费返还", "未曾收到税费返还"):
        result = analyze_summary(text, rules)
        assert "CFO-02" not in result.candidate_item_ids, (text, result)

    for text in ("未支付设备款", "尚未支付设备款", "没有支付设备款"):
        result = analyze_summary(text, rules)
        assert "CFI-06" not in result.candidate_item_ids, (text, result)


def test_negation_lexical_words_and_non_prefix_words_are_not_swallowed() -> None:
    rules = load_summary_rules(ROOT)
    for text in ("非流动资产相关说明", "购买不锈钢材料", "非银行金融机构手续费", "未分配利润", "购买无形资产"):
        result = analyze_summary(text, rules)
        assert not any(span.slot == "negation" for span in result.spans), (text, result.spans)
    normal_equip = analyze_summary("支付非标自用设备款", rules)
    assert "CFI-06" in normal_equip.candidate_item_ids
    assert not any(span.slot == "negation" for span in normal_equip.spans)


def test_negated_equipment_summary_and_path_do_not_combine_to_70_change() -> None:
    rules = load_rule_pack(ROOT)
    summary_rules = load_summary_rules(ROOT)
    account_rules = load_account_semantic_rules(ROOT)

    summary_res = analyze_summary("支付非设备款", summary_rules)
    assert "CFI-06" not in summary_res.candidate_item_ids

    path_res = analyze_account_path("应付账款_非设备款", account_rules)
    path_candidates = path_res.candidate_item_ids + path_res.outflow_candidate_item_ids
    assert "CFI-06" not in path_candidates

    component = CashflowComponent(
        component_id="CMP-NEG-EQ",
        voucher_key="V-NEG-EQ",
        summary="支付非设备款",
        cash_delta_cent=-200_000,
        counterpart_accounts=("应付账款_非设备款",),
        original_item_text="支付其他与经营活动有关的现金",
        account_mapping_status="confirmed",
    )
    from cashflow_direct.account_dictionary import AccountDictionary, merge_dictionaries, load_common_dictionary
    from cashflow_direct.account_dictionary import _entry_from_path_result

    dictionary = merge_dictionaries(
        load_common_dictionary(ROOT),
        AccountDictionary((_entry_from_path_result(path_res),)),
    )
    decision = classify_component(component, rules, dictionary, {"支付非设备款": summary_res})
    assert not (decision.evidence_score == 70 and decision.system_item_id == "CFI-06")
    assert decision.system_item_id != "CFI-06" or decision.evidence_score != 70


def test_secondary_searches_respect_entity_and_negation_protection() -> None:
    rules = load_summary_rules(ROOT)
    entity_asset = analyze_summary("支付北京设备贸易有限公司货款", rules)
    assert "CFI-06" not in entity_asset.candidate_item_ids
    assert not any(
        span.slot == "business_object" and "设备" in span.text and span.text != "货款"
        for span in entity_asset.spans
    )

    entity_wage = analyze_summary("支付上海工资专户企业管理有限公司服务费", rules)
    assert not any(
        span.slot == "attribute" and "工资专户" in span.text for span in entity_wage.spans
    )

    unreturned = analyze_summary("收到员工未退回借款", rules)
    returned = analyze_summary("收到员工退回借款", rules)
    assert "CFO-03" in returned.candidate_item_ids
    assert "CFO-03" not in unreturned.candidate_item_ids


# ---------- 主审第一阶段复核补充用例 ----------

def test_disabled_agent_can_supply_single_char_action_refund_and_negation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "0")
    rules = load_summary_rules(ROOT)

    single = analyze_summary("付 设备款", rules)
    merged_single = merge_summary_agent_slots(
        single,
        {
            "outcome": "resolved",
            "spans": [
                _agent_span("付 设备款", "cash_action", "outflow", "付"),
                _agent_span("付 设备款", "business_object", _span_value("business_object", "设备款", rules), "设备款"),
            ],
        },
        rules,
    )
    assert merged_single.status == "agent_complete"
    assert "CFI-06" in merged_single.candidate_item_ids

    refund_base = analyze_summary("收到退回货款", rules)
    refund_task = build_summary_agent_task(refund_base)
    assert refund_task is not None and "refund" in refund_task["allowed_slots"]
    merged_refund = merge_summary_agent_slots(
        refund_base,
        {
            "outcome": "resolved",
            "spans": [
                _agent_span("收到退回货款", "cash_action", "inflow", "收到"),
                _agent_span("收到退回货款", "refund", "completed", "退回"),
                _agent_span("收到退回货款", "business_object", "trade_goods", "货款"),
            ],
        },
        rules,
    )
    assert merged_refund.status == "agent_complete"

    neg_base = analyze_summary("未收到", rules)
    merged_neg = merge_summary_agent_slots(
        neg_base,
        {"outcome": "resolved", "spans": [_agent_span("未收到", "negation", "negative", "未收到")]},
        rules,
    )
    assert merged_neg.candidate_item_ids == () and merged_neg.quality.value <= 10

    insufficient = merge_summary_agent_slots(
        neg_base, {"outcome": "source_insufficient", "spans": []}, rules
    )
    assert insufficient.quality.value == 0 and insufficient.candidate_item_ids == ()


# ---------- 2. 现金范围确认与等价物事实 ----------


def _deposit_facts() -> dict[str, object]:
    return {
        "status": "include",
        "cash_basis": "withdrawable_deposit",
        "withdrawable_on_demand": True,
        "full_principal_withdrawal": True,
        "unrestricted": True,
        "available_for_payment": True,
        "short_term": False,
        "basis": "用户已确认可随时全额支取",
    }


def test_period_change_summary_does_not_veto_confirmed_include_but_real_limits_hold() -> None:
    for summary in ("收到客户质押金", "解除冻结", "解除质押"):
        proposal = discover_cash_scope((
            _component_entry(1, "V-CS", "1002 银行存款", debit_cent=10_000, summary=summary),
        ))
        key = proposal.candidates[0].account_key
        scope = confirm_cash_scope(proposal, {key: "include"})
        assert key in scope.included_keys

    # 非受限账户与手续费片段不得误拒随时支取
    for name in ("1002 银行存款_非受限定期存款", "1002 银行存款_未受限定期存款", "1002 银行存款_未冻结存款", "1002 银行存款_无质押存款", "1002 银行存款_理财业务手续费", "1002 银行存款_理财产品咨询费"):
        proposal = discover_cash_scope((
            _component_entry(1, "V-CS2", name, debit_cent=10_000, summary="银行存款变动"),
        ))
        key = proposal.candidates[0].account_key
        scope = confirm_cash_scope(proposal, {key: _deposit_facts()})
        assert key in scope.included_keys, name

    # 真实受限、真实理财产品与缺事实仍拒绝
    for name in ("1002 银行存款_质押定期存款", "1002 银行存款_理财", "1002 银行存款_受限存款"):
        proposal = discover_cash_scope((
            _component_entry(1, "V-CS3", name, debit_cent=10_000, summary="存款变动"),
        ))
        key = proposal.candidates[0].account_key
        with pytest.raises(ValueError):
            confirm_cash_scope(proposal, {key: _deposit_facts()})

    proposal_eq = discover_cash_scope((
        _component_entry(1, "V-CS4", "1002 银行存款_定期存款", debit_cent=10_000, summary="存入定期"),
    ))
    with pytest.raises(ValueError, match="四项条件"):
        confirm_cash_scope(proposal_eq, {proposal_eq.candidates[0].account_key: "include"})


# ---------- 3. VAT / 个税 / 公司规则 / 往来追查 ----------


def _simple_component(cid: str, summary: str, accounts: tuple[str, ...], delta: int, voucher: str = "V-VAT") -> CashflowComponent:
    return CashflowComponent(
        component_id=cid,
        voucher_key=voucher,
        summary=summary,
        cash_delta_cent=delta,
        counterpart_accounts=accounts,
        original_item_text="",
        account_mapping_status="confirmed",
    )


def test_vat_consulting_is_not_tax_and_real_rate_summaries_follow_base() -> None:
    for bad_path in ("管理费用_进项税咨询费", "管理费用_进项税培训费", "应交税费_进项税额咨询费"):
        assert not is_vat_account_path(bad_path), bad_path
    for good_path in ("应交税费_进项税额", "应交税费_进项税额13%", "应交税费-应交增值税（进项税额）"):
        assert is_vat_account_path(good_path), good_path

    def make_case(cid_suffix: str, summary: str, path: str):
        base = _simple_component("BASE", "支付材料采购货款", ("原材料_钢材",), -11_300)
        vat = _simple_component(f"VAT-{cid_suffix}", summary, (path,), -1_300)
        base_dec = ClassificationDecision(
            component_id="BASE", system_item_id="CFO-04", system_item_name="购买商品、接受劳务支付的现金",
            normal_direction="outflow", matched_rule_id="T", reason="t", evidence_level="high",
            resolved=True, evidence_score=90, decision_action="automatic_change",
        )
        vat_dec = ClassificationDecision(
            component_id=vat.component_id, system_item_id="CFO-06", system_item_name="支付的各项税费",
            normal_direction="outflow", matched_rule_id="T", reason="t", evidence_level="low",
            resolved=False, evidence_score=10, decision_action="human_decision",
        )
        local_alloc = (
            ComponentSourceAllocation("BASE", "E-CASH", -10_000),
            ComponentSourceAllocation(vat.component_id, "E-CASH", -1_300),
        )
        relations = build_vat_companion_relations((base, vat), local_alloc)
        applied = apply_vat_companion_relations((base_dec, vat_dec), relations) if relations else (base_dec, vat_dec)
        return relations, applied[1]

    for path in ("应交税费_进项税额13%", "13%进项税额", "应交税费-应交增值税（进项税额）"):
        relations, applied = make_case("pos", "采购材料税额", path)
        assert len(relations) == 1 and relations[0].status == "unique", (path, relations)
        assert applied.decision_action == "vat_follow_base" and applied.system_item_id == "CFO-04"

    for summary, path in (
        ("真实进项税额13%", "管理费用_培训费"),
        ("13%进项税额", "管理费用_进项税培训费"),
        ("支付设备款税率13%", "应付账款_设备款"),
        ("支付进项税咨询费", "管理费用_进项税咨询费"),
    ):
        relations, applied = make_case("neg", summary, path)
        assert relations == (), (summary, path, relations)
        assert applied.decision_action != "vat_follow_base"


def test_non_employee_individual_tax_keeps_service_object_doubt() -> None:
    rules = load_rule_pack(ROOT)
    comp = _simple_component("TAX-NEG", "代扣非员工个税", ("应交税费_个人所得税",), -50_000)
    decision = ClassificationDecision(
        component_id="TAX-NEG", system_item_id="", system_item_name="",
        normal_direction="net", matched_rule_id="T", reason="t", evidence_level="invalid",
        resolved=False, evidence_score=0, original_item_state="blank",
    )
    thresholds = MaterialityAmounts(overall_cent=1_000_000, performance_cent=500_000, trivial_cent=10_000)
    routed = route_classification_decisions((comp,), (decision,), thresholds)
    assert routed.decisions[0].individual_tax_fact_missing is True

    for extra in ("代扣并不是员工个税", "代扣并非本公司员工个税"):
        comp_extra = _simple_component("TAX-NEG2", extra, ("应交税费_个人所得税",), -50_000)
        routed_extra = route_classification_decisions((comp_extra,), (replace(decision, component_id="TAX-NEG2"),), thresholds)
        assert routed_extra.decisions[0].individual_tax_fact_missing is True, extra

    positive = _simple_component("TAX-POS", "代扣员工工资个税", ("应交税费_个人所得税",), -50_000)
    routed_pos = route_classification_decisions((positive,), (replace(decision, component_id="TAX-POS"),), thresholds)
    assert routed_pos.decisions[0].individual_tax_fact_missing is False


def test_inactive_and_out_of_scope_company_rules_do_not_revive_as_conflicts() -> None:
    comp = _simple_component("CO-NOTE", "支付设备押金", ("其他应付款_设备押金",), -5_000)
    decision = ClassificationDecision(
        component_id="CO-NOTE", system_item_id="CFO-07", system_item_name="支付其他与经营活动有关的现金",
        normal_direction="outflow", matched_rule_id="T", reason="t", evidence_level="strong",
        resolved=False, evidence_score=70, candidate_item_ids=("CFO-07",), original_item_state="blank",
    )
    thresholds = MaterialityAmounts(overall_cent=2_000_000, performance_cent=100_000, trivial_cent=1_000)
    baseline = route_classification_decisions((comp,), (decision,), thresholds).decisions[0]

    inactive = {"note_id": "NOTE-1", "涉及科目或词": ["设备押金"], "建议处理": "CFI-06", "状态": "已停用"}
    out_scope = {
        "note_id": "NOTE-2", "涉及科目或词": ["设备押金"], "适用标准一级科目": ["长期股权投资"],
        "建议处理": "CFI-06", "状态": "采用",
    }
    for note in (inactive, out_scope):
        routed = route_classification_decisions((comp,), (decision,), thresholds, company_notes=(note,)).decisions[0]
        assert routed.company_rule_conflict is False
        assert routed.decision_action == baseline.decision_action

    active_pair = (
        {"note_id": "NOTE-A", "涉及科目或词": ["设备押金"], "建议处理": "CFO-07", "状态": "采用"},
        {"note_id": "NOTE-B", "涉及科目或词": ["设备押金"], "建议处理": "CFI-06", "状态": "采用"},
    )
    conflict = route_classification_decisions((comp,), (decision,), thresholds, company_notes=active_pair).decisions[0]
    assert conflict.company_rule_conflict is True


# ---------- 4. 结构推断词归集与字样不单证关系 ----------


def test_structure_words_live_in_two_dictionaries_and_switch_controls_matching(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(DICTIONARY_MATCHING_ENV, raising=False)
    registry = load_rule_registry(ROOT)
    summary_words = registry.summary_semantics["summary_structure_terms"]
    account_words = registry.account_semantics["account_structure_terms"]
    relations = registry.special_policy["component_structure"]["relations"]
    for removed in ("internal_transfer_summary_terms", "accrual_terms", "payroll_terms", "on_behalf_pattern", "principal_accounts"):
        assert removed not in relations
    assert relations["payroll_accounts"] and relations["accrual_account_pairs"]
    assert "fact_code_support" not in registry.summary_semantics

    on_policy = structure_term_policy()
    assert on_policy["summary"]["internal_transfer_summary_terms"] == summary_words["internal_transfer_summary_terms"]
    assert on_policy["account"]["principal_account_terms"] == account_words["principal_account_terms"]

    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "0")
    off_policy = structure_term_policy()
    assert off_policy["summary"]["internal_transfer_summary_terms"] == []
    assert off_policy["summary"]["accrual_terms"] == []
    assert off_policy["account"]["principal_account_terms"] == account_words["principal_account_terms"]
    assert off_policy["summary"]["on_behalf_pattern"] == r"(?!)"
    assert load_rule_registry(ROOT).special_policy["cash_scope"]["cash_terms"] == ["库存现金", "银行存款", "其他货币资金", "现金等价物"]


def test_non_internal_transfer_not_excluded_and_principal_interest_need_distinct_facts() -> None:
    rows = [
        _component_entry(1, "V-TR", "1002A 银行存款A", credit_cent=50_000, retained_side="cash", summary="非内部转账", counterpart_name=""),
        _component_entry(2, "V-TR", "1002B 银行存款B", debit_cent=50_000, retained_side="cash", summary="非内部转账", counterpart_name=""),
        _component_entry(3, "V-TR", "1002C 银行存款C", credit_cent=50_000, retained_side="cash", summary="非内部转账", counterpart_name=""),
        _component_entry(4, "V-TR", "1002D 银行存款D", debit_cent=50_000, retained_side="cash", summary="非内部转账", counterpart_name=""),
    ]
    extra_noncash = (
        _component_entry(11, "V-TR", "其他应收款_往来甲", debit_cent=20_000, retained_side="counterpart", summary="独立往来调整"),
        _component_entry(12, "V-TR", "其他应付款_往来乙", credit_cent=20_000, retained_side="counterpart", summary="独立往来调整"),
    )
    all_entries = (*rows, *extra_noncash)
    prop = discover_cash_scope(all_entries)
    confirmed = confirm_cash_scope(prop, {c.account_key: "include" for c in prop.candidates})
    result = build_cashflow_components(all_entries, confirmed)
    assert result.excluded_internal_transfers == ()

    internal_rows = [replace(r, summary="内部转账") for r in all_entries]
    result_in = build_cashflow_components(tuple(internal_rows), confirmed)
    assert len(result_in.excluded_internal_transfers) >= 1

    from cashflow_direct.components import _has_principal_and_interest

    single_interest = _component_entry(3, "V-PI", "短期借款_借款利息", debit_cent=1_000, retained_side="counterpart")
    assert _has_principal_and_interest((single_interest,)) is False
    principal = _component_entry(4, "V-PI2", "短期借款", debit_cent=10_000, retained_side="counterpart")
    interest = _component_entry(5, "V-PI2", "应付利息", debit_cent=1_000, retained_side="counterpart")
    assert _has_principal_and_interest((principal, interest)) is True


def test_accrual_and_pay_real_cash_not_lost_by_bare_word() -> None:
    entry = _component_entry(
        1, "V-ONE", "应付职工薪酬_工资", debit_cent=100_000, flow_amount_cent=100_000,
        retained_side="counterpart", counterpart_name="1002 银行存款", summary="计提并支付工资",
    )
    proposal = discover_cash_scope((entry,))
    scope = confirm_cash_scope(proposal, {proposal.candidates[0].account_key: "include"})
    result = build_cashflow_components((entry,), scope)
    assert result.components
    assert all("non_cash" not in item.anomalies for item in result.components)



def _five_eq_facts() -> dict[str, object]:
    return {
        "status": "include",
        "short_term": True,
        "high_liquidity": True,
        "known_cash_amount": True,
        "low_value_change_risk": True,
        "available_for_payment": True,
    }


def test_cash_scope_formal_nodes_and_layered_hints(monkeypatch: pytest.MonkeyPatch) -> None:
    from cashflow_direct.components import structure_term_policy as term_policy

    monkeypatch.delenv(DICTIONARY_MATCHING_ENV, raising=False)
    registry = load_rule_registry(ROOT)
    cash_scope = registry.special_policy["cash_scope"]
    assert "restricted_terms" not in cash_scope
    assert "period_change_terms" not in cash_scope
    assert len(cash_scope["withdrawable_deposit"]["required_facts"]) == 4
    assert len(cash_scope["cash_equivalent_required_facts"]) == 5
    assert "period_change_terms" in registry.summary_semantics["summary_structure_terms"]
    assert "restricted_terms" in registry.account_semantics["account_structure_terms"]

    for name in ("1002 银行存款_理财产品咨询费", "1002 银行存款_理财业务手续费", "1002 银行存款_保证金业务手续费"):
        proposal = discover_cash_scope((_component_entry(1, "V-FEE", name, debit_cent=10_000),))
        candidate = proposal.candidates[0]
        assert candidate.cash_equivalent_terms == (), name
        assert confirm_cash_scope(proposal, {candidate.account_key: "include"}).included_keys == frozenset({candidate.account_key}), name
        assert confirm_cash_scope(proposal, {candidate.account_key: _deposit_facts()}).included_keys == frozenset({candidate.account_key}), name

    fee_hint = discover_cash_scope((_component_entry(1, "V-HINT", "1002 银行存款_保证金业务手续费", debit_cent=10_000),)).candidates[0]
    assert "保证金" in fee_hint.restricted_terms
    assert fee_hint.system_suggestion == "confirm"

    for name in ("1002 银行存款_冻结定期存款", "1002 银行存款_受限存款", "1002 银行存款_理财产品", "1002 银行存款_理财", "1002 银行存款_短期债券", "1002 银行存款_质押定期存款"):
        proposal = discover_cash_scope((_component_entry(1, "V-REAL", name, debit_cent=10_000),))
        with pytest.raises(ValueError):
            confirm_cash_scope(proposal, {proposal.candidates[0].account_key: _deposit_facts()})

    for name in ("1002 银行存款_理财产品", "1002 银行存款_理财", "1002 银行存款_短期债券", "1002 银行存款_半年定期存款"):
        proposal = discover_cash_scope((_component_entry(1, "V-EQ5", name, debit_cent=10_000),))
        with pytest.raises(ValueError, match="四项条件"):
            confirm_cash_scope(proposal, {proposal.candidates[0].account_key: "include"})

    for name in ("1002 银行存款_理财产品", "1002 银行存款_短期债券"):
        proposal = discover_cash_scope((_component_entry(1, "V-EQOK", name, debit_cent=10_000),))
        key = proposal.candidates[0].account_key
        assert confirm_cash_scope(proposal, {key: _five_eq_facts()}).included_keys == frozenset({key})

    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "0")
    off_layers = term_policy()
    assert off_layers["summary"]["period_change_terms"] == []
    assert off_layers["account"]["restricted_terms"] == registry.account_semantics["account_structure_terms"]["restricted_terms"]
    off_prop = discover_cash_scope((_component_entry(1, "V-OFF", "1002 银行存款_保证金业务手续费", debit_cent=10_000),))
    assert "保证金" in off_prop.candidates[0].restricted_terms
    assert off_prop.candidates[0].system_suggestion == "confirm"
    for name in ("1002 银行存款_冻结定期存款", "1002 银行存款_理财产品"):
        proposal = discover_cash_scope((_component_entry(1, "V-OFF2", name, debit_cent=10_000),))
        with pytest.raises(ValueError):
            confirm_cash_scope(proposal, {proposal.candidates[0].account_key: _deposit_facts()})

    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "1")
    assert term_policy()["account"]["restricted_terms"] != []


def test_individual_tax_words_per_source_and_dictionary_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    import inspect
    import cashflow_direct.classification as classification_mod

    assert "劳务报酬" not in inspect.getsource(classification_mod)
    monkeypatch.delenv(DICTIONARY_MATCHING_ENV, raising=False)
    thresholds = MaterialityAmounts(overall_cent=1_000_000, performance_cent=500_000, trivial_cent=10_000)

    def missing_for(cid: str, summary: str, accounts: tuple[str, ...]) -> bool:
        comp = _simple_component(cid, summary, accounts, -50_000)
        decision = ClassificationDecision(
            component_id=cid, system_item_id="CFO-06", system_item_name="支付的各项税费",
            normal_direction="outflow", matched_rule_id="T", reason="t", evidence_level="medium",
            resolved=False, evidence_score=45, original_item_state="blank",
        )
        return route_classification_decisions((comp,), (decision,), thresholds).decisions[0].individual_tax_fact_missing

    assert missing_for("IT-1", "代扣个人所得税", ("应交税费_个人所得税",)) is True
    assert missing_for("IT-2", "代扣员工工资个税", ("应交税费_个人所得税",)) is False

    custom_layers = {
        "summary": {"individual_tax_terms": ["个税"], "individual_tax_object_terms": ["薪金"]},
        "account": {"individual_tax_terms": ["个人所得税"], "individual_tax_object_terms": ["职工"]},
    }
    monkeypatch.setattr(classification_mod, "structure_word_layers", lambda: custom_layers, raising=False)
    assert missing_for("IT-3", "代扣个税", ("应交税费_薪金",)) is True
    assert missing_for("IT-4", "代扣税款", ("应交税费_非职工个人所得税",)) is True
    assert missing_for("IT-5", "代扣税款", ("应交税费_职工个人所得税",)) is False

    monkeypatch.undo()
    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "0")
    assert missing_for("IT-OFF", "代扣个人所得税", ("应交税费_个人所得税",)) is False
    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "1")
    assert missing_for("IT-ON", "代扣个人所得税", ("应交税费_个人所得税",)) is True


def test_no_rule_file_or_registry_reload_during_component_build(monkeypatch: pytest.MonkeyPatch) -> None:
    import cashflow_direct.rule_registry as registry_mod
    from cashflow_direct import component_structure

    monkeypatch.delenv(DICTIONARY_MATCHING_ENV, raising=False)
    on_layers = component_structure.structure_word_layers()
    assert component_structure.structure_word_layers() is on_layers
    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "0")
    off_layers = component_structure.structure_word_layers()
    assert off_layers is not on_layers
    assert off_layers["account"]["individual_tax_terms"] == on_layers["account"]["individual_tax_terms"]
    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "1")
    assert component_structure.structure_word_layers() is on_layers

    warmed = load_rule_registry(ROOT)
    monkeypatch.setattr(registry_mod, "_read_json", lambda *a, **k: (_ for _ in ()).throw(AssertionError("重新读取规则JSON")))
    monkeypatch.setattr(registry_mod, "load_rule_registry", lambda *a, **k: (_ for _ in ()).throw(AssertionError("重复加载规则中心")))
    monkeypatch.setattr(component_structure, "load_rule_registry", lambda *a, **k: (_ for _ in ()).throw(AssertionError("结构词层重新加载规则")))

    assert load_rule_registry(ROOT) is warmed
    assert load_rule_registry(ROOT).fingerprint == warmed.fingerprint

    entries = []
    for index in range(80):
        vk = f"V-PERF-{index}"
        entries.extend((
            _component_entry(2 * index + 1, vk, "1002 银行存款", credit_cent=10_000, summary="支付材料款"),
            _component_entry(2 * index + 2, vk, "2202 应付账款", debit_cent=10_000, retained_side="counterpart", counterpart_name="1002 银行存款", summary="支付材料款"),
        ))
    proposal = discover_cash_scope(tuple(entries))
    scope = confirm_cash_scope(proposal, {c.account_key: "include" for c in proposal.candidates})
    result = build_cashflow_components(tuple(entries), scope)
    assert result.components
    structure_term_policy()


def test_vat_parenthetical_fee_qualifiers_not_tax() -> None:
    for bad_path in ("管理费用_进项税额（培训费）", "管理费用_进项税（咨询费）", "应交税费_进项税额（咨询费）", "应交税费_进项税额（手续费）"):
        assert not is_vat_account_path(bad_path), bad_path
    for good_path in ("应交税费_进项税额（13%）", "应交税费_进项税额", "应交税费-应交增值税（进项税额）"):
        assert is_vat_account_path(good_path), good_path


def test_product_node_name_term_and_code_forms_preserved_over_fragments() -> None:
    for name in (
        "1002 银行存款_余额理财产品",
        "1002 银行存款_农行理财产品A",
        "1002 银行存款_某理财产品1号",
    ):
        proposal = discover_cash_scope((_component_entry(1, "V-PROD", name, debit_cent=10_000),))
        candidate = proposal.candidates[0]
        assert "理财" in candidate.cash_equivalent_terms, (name, candidate)
        with pytest.raises(ValueError, match="四项条件"):
            confirm_cash_scope(proposal, {candidate.account_key: "include"})
        with pytest.raises(ValueError):
            confirm_cash_scope(proposal, {candidate.account_key: _deposit_facts()})
        assert confirm_cash_scope(proposal, {candidate.account_key: _five_eq_facts()}).included_keys == frozenset({candidate.account_key})

    term_deposit = "1002 银行存款_ABC银行定期存款一年"
    proposal_td = discover_cash_scope((_component_entry(1, "V-TD", term_deposit, debit_cent=10_000),))
    key_td = proposal_td.candidates[0].account_key
    assert "定期存款" in proposal_td.candidates[0].cash_equivalent_terms
    with pytest.raises(ValueError, match="四项条件"):
        confirm_cash_scope(proposal_td, {key_td: "include"})
    assert confirm_cash_scope(proposal_td, {key_td: _five_eq_facts()}).included_keys == frozenset({key_td})

    for name in (
        "1002 银行存款_理财业务手续费",
        "1002 银行存款_理财产品咨询费",
        "1002 银行存款_ABC银行理财产品服务费",
        "1002 银行存款_理财产品培训费",
    ):
        proposal_fee = discover_cash_scope((_component_entry(1, "V-NOP", name, debit_cent=10_000),))
        candidate_fee = proposal_fee.candidates[0]
        assert candidate_fee.cash_equivalent_terms == (), (name, candidate_fee)
        assert confirm_cash_scope(proposal_fee, {candidate_fee.account_key: "include"}).included_keys == frozenset({candidate_fee.account_key}), name
        assert confirm_cash_scope(proposal_fee, {candidate_fee.account_key: _deposit_facts()}).included_keys == frozenset({candidate_fee.account_key}), name

    for name in ("1002 银行存款_未冻结定期存款", "1002 银行存款_无质押定期存款"):
        proposal_neg = discover_cash_scope((_component_entry(1, "V-NEG-D", name, debit_cent=10_000),))
        key_neg = proposal_neg.candidates[0].account_key
        assert confirm_cash_scope(proposal_neg, {key_neg: _deposit_facts()}).included_keys == frozenset({key_neg}), name


def test_individual_tax_semantic_facts_equivalent_across_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    from cashflow_direct import account_dictionary as ad, summary_semantics as ss
    from tests.fixture_factory import cashflow_component

    pack = load_rule_pack(ROOT)
    thresholds = MaterialityAmounts(overall_cent=1_000_000, performance_cent=500_000, trivial_cent=100_000)

    def run_tax(summary: str, path: str, *, off: bool, extra_spans: tuple[dict, ...] = (), extra_concepts: tuple[tuple[str, str], ...] = ()):
        if off:
            monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "0")
        else:
            monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "1")
        sr = ss.load_summary_rules(ROOT)
        ac = ad.load_account_semantic_rules(ROOT)
        se = ss.analyze_summary(summary, sr)
        a = ad.analyze_account_path(path, ac)
        if off:
            levels = tuple(path.split("_"))
            spans_payload = []
            for spec in extra_spans or ({"slot": "business_object", "value": "staff_individual_tax", "text": summary},):
                text = spec["text"]
                start = summary.index(text)
                spans_payload.append({"slot": spec["slot"], "value": spec["value"], "text": text, "start": start, "end": start + len(text)})
            se = ss.merge_summary_agent_slots(se, {"outcome": "resolved", "spans": spans_payload}, sr)
            concept_specs = extra_concepts or (("tax_parent", levels[0]), ("individual_tax", levels[1]))
            unresolved_levels = {slot.level_index for slot in a.unresolved_slots}
            nodes = []
            for concept, node_text in concept_specs:
                idx = levels.index(node_text)
                if idx in unresolved_levels:
                    nodes.append({"level_index": idx, "node_text": node_text, "source_text": node_text, "concept": concept})
            if nodes:
                a = ad.merge_account_agent_concepts(a, {"node_concepts": nodes}, ac)
        entries = [ad._entry_from_path_result(a)]
        accounts = [path]
        return se, ad.AccountDictionary(tuple(entries), ac), tuple(accounts)

    def classify_and_route(summary: str, path: str, org: str, *, off: bool, extra_spans: tuple[dict, ...] = ()):
        se, d, accounts = run_tax(summary, path, off=off, extra_spans=extra_spans)
        x = cashflow_component(summary, -2_000_000, accounts, org)
        j = classify_component(x, pack, d, {summary: se})
        k = route_classification_decisions((x,), (j,), thresholds).decisions[0]
        return j.individual_tax_fact_missing, k.individual_tax_fact_missing, k.decision_action, k.system_item_id, k.evidence_score

    for org in ("", "购买商品、接受劳务支付的现金"):
        on_res = classify_and_route("代扣个人所得税", "应交税费_个人所得税", org, off=False)
        off_res = classify_and_route("代扣个人所得税", "应交税费_个人所得税", org, off=True)
        assert on_res[0] is True and on_res[1] is True, (org, on_res)
        assert off_res == on_res, (org, on_res, off_res)
        if not org:
            assert off_res[2] == "human_decision", off_res

    # 摘要词关闭时纯摘要文字不靠文字触发；科目税概念仍由始终开启的科目词典识别
    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "0")
    sr_off = ss.load_summary_rules(ROOT)
    ac_off = ad.load_account_semantic_rules(ROOT)
    se_bare = ss.merge_summary_agent_slots(
        ss.analyze_summary("代扣个人所得税", sr_off),
        {"outcome": "source_insufficient", "spans": []},
        sr_off,
    )
    a_bare = ad.analyze_account_path("应交税费", ac_off)
    d_bare = ad.AccountDictionary((ad._entry_from_path_result(a_bare),), ac_off)
    bare_comp = cashflow_component("代扣个人所得税", -2_000_000, ("应交税费",), "")
    bare_j = classify_component(bare_comp, pack, d_bare, {"代扣个人所得税": se_bare})
    bare_k = route_classification_decisions((bare_comp,), (bare_j,), thresholds).decisions[0]
    assert bare_j.individual_tax_fact_missing is False
    assert bare_k.individual_tax_fact_missing is False
    a_auto_tax = ad.analyze_account_path("应交税费_个人所得税", ac_off)
    d_auto_tax = ad.AccountDictionary((ad._entry_from_path_result(a_auto_tax),), ac_off)
    auto_tax_comp = cashflow_component("代扣个人所得税", -2_000_000, ("应交税费_个人所得税",), "")
    assert classify_component(auto_tax_comp, pack, d_auto_tax, {"代扣个人所得税": se_bare}).individual_tax_fact_missing is True

    # 已明确员工/工资、股东对象（用语义值）开关两侧一致不触发
    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "1")
    sr_on = ss.load_summary_rules(ROOT)
    ac_on = ad.load_account_semantic_rules(ROOT)
    for summary, value in (("代扣员工工资个税", "employee_individual_tax"), ("支付分红个税", "shareholder_individual_tax")):
        path = "应交税费_个人所得税"
        a_on = ad.analyze_account_path(path, ac_on)
        d_on = ad.AccountDictionary((ad._entry_from_path_result(a_on),), ac_on)
        se_on = ss.analyze_summary(summary, sr_on)
        comp_on = cashflow_component(summary, -2_000_000, (path,), "")
        j_on = classify_component(comp_on, pack, d_on, {summary: se_on})
        k_on = route_classification_decisions((comp_on,), (j_on,), thresholds).decisions[0]
        assert j_on.individual_tax_fact_missing is False, (summary, se_on.spans)
        assert k_on.individual_tax_fact_missing is False

    for summary, span_slot, span_value, text in (
        ("代扣工资个税", "business_object", "staff_compensation", "工资"),
        ("代扣员工个税", "counterparty_role", "employee", "员工"),
        ("支付分红个税", "business_object", "shareholder_individual_tax", "分红个税"),
    ):
        se_off_res = run_tax(summary, "应交税费_个人所得税", off=True, extra_spans=({"slot": span_slot, "value": span_value, "text": text},))
        se_m, d_m, accs = se_off_res
        comp_m = cashflow_component(summary, -2_000_000, accs, "")
        j_m = classify_component(comp_m, pack, d_m, {summary: se_m})
        assert j_m.individual_tax_fact_missing is False, (span_value, se_m.spans)

    # 科目概念 staff_cost 明确工资服务对象，OFF 下也不触发服务对象不明
    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "0")
    sr0 = ss.load_summary_rules(ROOT)
    ac0 = ad.load_account_semantic_rules(ROOT)
    s_tax, p_tax = "代扣个税", "应交税费_个人所得税"
    se0 = ss.analyze_summary(s_tax, sr0)
    se0 = ss.merge_summary_agent_slots(se0, {"outcome": "resolved", "spans": [{"slot": "business_object", "value": "staff_individual_tax", "text": s_tax, "start": 0, "end": len(s_tax)}]}, sr0)
    a_tax = ad.analyze_account_path(p_tax, ac0)
    s_staff, p_staff = "代扣工资", "应付职工薪酬_工资"
    a_staff = ad.analyze_account_path(p_staff, ac0)
    d_both = ad.AccountDictionary((ad._entry_from_path_result(a_tax), ad._entry_from_path_result(a_staff)), ac0)
    comp_both = cashflow_component(s_tax, -2_000_000, (p_tax, p_staff), "")
    j_both = classify_component(comp_both, pack, d_both, {s_tax: se0})
    assert j_both.individual_tax_fact_missing is False


def _structure_scope(entries):
    proposal = discover_cash_scope(entries)
    return confirm_cash_scope(proposal, {c.account_key: "include" for c in proposal.candidates})


def test_structure_vat_uses_formal_tax_node_not_fragment_in_both_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.fixture_factory import component_entries

    for mode in ("1", "0"):
        monkeypatch.setenv(DICTIONARY_MATCHING_ENV, mode)
        rows = component_entries("purchase_with_input_vat")
        result = build_cashflow_components(rows, _structure_scope(rows))
        assert len(result.components) == 1, (mode, result.components)
        assert result.components[0].cash_delta_cent == -113_000
        assert set(result.components[0].counterpart_accounts) == {"原材料", "应交税费-应交增值税（进项税额）"}

        # 仅含进项税字样的咨询/培训费用节点不充当 VAT 附属触发，把不同费用并成一组
        for fee_account in ("管理费用_进项税咨询费", "管理费用_进项税培训费"):
            entries = (
                _component_entry(1, "V-FEE-NOT-TAX", "1002 银行存款", credit_cent=10_000, summary="支付服务款", retained_side="cash"),
                _component_entry(2, "V-FEE-NOT-TAX", fee_account, debit_cent=3_000, summary="支付服务款", retained_side="counterpart"),
                _component_entry(3, "V-FEE-NOT-TAX", "管理费用_办公费", debit_cent=7_000, summary="支付服务款", retained_side="counterpart"),
            )
            fee_result = build_cashflow_components(entries, _structure_scope(entries))
            assert all(
                not {fee_account, "管理费用_办公费"}.issubset(set(c.counterpart_accounts))
                for c in fee_result.components
            ), (mode, fee_account, fee_result.components)


def test_off_structure_uses_formal_accounts_summary_balance_without_inference_words(monkeypatch: pytest.MonkeyPatch) -> None:
    from cashflow_direct.rule_registry import dictionary_matching_enabled

    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "0")
    assert dictionary_matching_enabled() is False
    assert structure_term_policy()["summary"]["payroll_terms"] == []
    assert structure_term_policy()["summary"]["accrual_terms"] == []

    bank_rows = (
        _component_entry(1, "V-BANK-FEE", "财务费用_手续费", debit_cent=63_028, summary="银行扣手续费", retained_side="counterpart"),
        _component_entry(2, "V-BANK-FEE", "银行存款", credit_cent=8_446, summary="银行扣手续费", retained_side="cash"),
        _component_entry(3, "V-BANK-FEE", "应交税费_进项税", debit_cent=3_782, summary="银行扣手续费", retained_side="counterpart"),
        _component_entry(4, "V-BANK-FEE", "银行存款", credit_cent=9_300, summary="银行扣手续费", retained_side="cash"),
        _component_entry(5, "V-BANK-FEE", "银行存款", credit_cent=49_064, summary="银行扣手续费", retained_side="cash"),
    )
    bank_res = build_cashflow_components(bank_rows, _structure_scope(bank_rows))
    assert not bank_res.structure_requests
    assert [c.cash_delta_cent for c in bank_res.components] == [-66_810]

    bonus_rows = (
        _component_entry(1, "V-BONUS", "应付职工薪酬_奖金", debit_cent=100_000, summary="支付年终奖", retained_side="counterpart"),
        _component_entry(2, "V-BONUS", "银行存款", credit_cent=60_000, summary="支付年终奖", retained_side="cash"),
        _component_entry(3, "V-BONUS", "其他应收款_代扣个人所得税", credit_cent=10_000, summary="支付年终奖", retained_side="counterpart"),
        _component_entry(4, "V-BONUS", "银行存款", credit_cent=30_000, summary="支付年终奖", retained_side="cash"),
    )
    bonus_plan = {
        "business_groups": [{
            "main_entry_ids": ["E1"],
            "settlement_entry_ids": ["E3"],
            "cash_shares": [
                {"entry_id": "E2", "amount_cent": -60_000},
                {"entry_id": "E4", "amount_cent": -30_000},
            ],
        }],
        "noncash_groups": [],
    }
    bonus_res = build_cashflow_components(
        bonus_rows, _structure_scope(bonus_rows), structure_agent_plans={"V-BONUS": bonus_plan}
    )
    assert not bonus_res.structure_requests
    assert [c.cash_delta_cent for c in bonus_res.components] == [-90_000]

    ded_rows = (
        _component_entry(1, "V-DED", "应付职工薪酬_工资", debit_cent=10_000, summary="发放工资", retained_side="counterpart"),
        _component_entry(2, "V-DED", "银行存款", credit_cent=8_800, summary="发放工资", retained_side="cash"),
        _component_entry(3, "V-DED", "其他应收款_社保", credit_cent=1_400, summary="发放工资", retained_side="counterpart"),
        _component_entry(4, "V-DED", "其他应收款_社保", debit_cent=200, summary="发放工资（补扣社保）", retained_side="counterpart"),
    )
    ded_plan = {
        "business_groups": [{
            "main_entry_ids": ["E1"],
            "settlement_entry_ids": ["E3", "E4"],
            "cash_shares": [{"entry_id": "E2", "amount_cent": -8_800}],
        }],
        "noncash_groups": [],
    }
    ded_res = build_cashflow_components(
        ded_rows, _structure_scope(ded_rows), structure_agent_plans={"V-DED": ded_plan}
    )
    assert not ded_res.structure_requests
    assert [c.cash_delta_cent for c in ded_res.components] == [-8_800]

    adj_rows = (
        _component_entry(1, "V-ADJ", "银行存款", credit_cent=10_000, summary="付材料款", retained_side="cash"),
        _component_entry(2, "V-ADJ", "应付账款_材料款", debit_cent=10_000, summary="付材料款", retained_side="counterpart"),
        _component_entry(3, "V-ADJ", "应付账款_调整借方", debit_cent=3_000, summary="非现金调整", retained_side="counterpart"),
        _component_entry(4, "V-ADJ", "应付账款_调整贷方", credit_cent=3_000, summary="非现金调整", retained_side="counterpart"),
    )
    adj_res = build_cashflow_components(adj_rows, _structure_scope(adj_rows))
    assert [(c.cash_delta_cent, c.counterpart_accounts) for c in adj_res.components] == [(-10_000, ("应付账款_材料款",))]

    # 跨摘要且无正式科目对/互指依据的结构仍保留未决，不强行合并
    from cashflow_direct.component_structure import resolve_voucher_structure
    from cashflow_direct.rule_registry import default_rule_registry

    uncertain_rows = (
        _component_entry(1, "V-UNC", "预付账款_甲", debit_cent=10_000, summary="预付采购款", retained_side="counterpart"),
        _component_entry(2, "V-UNC", "银行存款", credit_cent=9_000, summary="预付采购款", retained_side="cash"),
        _component_entry(3, "V-UNC", "固定资产_乙", credit_cent=1_000, summary="设备内部调整", retained_side="counterpart"),
    )
    search = resolve_voucher_structure(
        uncertain_rows,
        ("E2",),
        default_rule_registry().special_policy["component_structure"]["relations"],
    )
    assert search.plan.unresolved_entry_ids == ("E1", "E3")
    assert search.plan.business_groups == ()
