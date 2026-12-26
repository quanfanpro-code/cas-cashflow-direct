from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from cashflow_direct.account_dictionary import (
    contradictions_for_account,
    score_dictionary_hits,
)
from cashflow_direct.evidence import (
    SOURCE_ACCOUNT_PATH,
    SOURCE_SUMMARY,
    RuleScore,
    aggregate_evidence,
)
from cashflow_direct.decision_policy import (
    DEFAULT_AUTOMATIC_CHANGE_SCORE,
    DecisionAction,
    DecisionOperation,
    DecisionRoute,
    MaterialityLevel,
    OriginalItemState,
    route_decision,
)
from cashflow_direct.blank_original_fallback import apply_blank_original_fallback
from cashflow_direct.consistency import find_consistency_groups
from cashflow_direct.components import ComponentSourceAllocation
from cashflow_direct.component_structure import structure_word_layers
from cashflow_direct.materiality import (
    MaterialityAssessment,
    MaterialityRecord,
    assess_materiality_records,
)
from cashflow_direct.models import CashflowComponent, ClassificationDecision
from cashflow_direct.money import stable_id
from cashflow_direct.rule_registry import (
    default_rule_registry,
    dictionary_matching_enabled,
    load_rule_registry,
)
from cashflow_direct.summary_semantics import SummarySemanticResult
from cashflow_direct.vat_companion import (
    apply_vat_companion_relations,
    build_vat_companion_relations,
    is_vat_account_path,
)

# 来源中文名映射（用于 reason 展示，最终 xlsx 人类可读列一律中文）
_SOURCE_CN = {
    SOURCE_SUMMARY: "摘要",
    SOURCE_ACCOUNT_PATH: "完整对方科目路径",
}
_REG = default_rule_registry()
_AUTOMATIC_ACTIONS = frozenset(
    DecisionAction(value)
    for value in _REG.action_group("automatic")
)
_SYSTEM_LOW_POLICY = str(_REG.evidence_policy["fallback"]["system_low_policy"])
_NEGATION_EXPRESSIONS = tuple(
    str(value)
    for value in _REG.summary_semantics.get("negation_matching", {}).get("expressions", ())
    if value
)
_ACCOUNT_NEGATION_PREFIXES = tuple(
    str(value)
    for value in _REG.account_semantics.get("negation_matching", {}).get("prefixes", ())
    if value
)


@dataclass(frozen=True, slots=True)
class StatementItem:
    item_id: str
    name: str
    section: str
    display_order: int
    is_leaf: bool
    normal_direction: str
    formula_components: tuple[tuple[str, int], ...]


@dataclass(frozen=True, slots=True)
class RulePack:
    statement_items: tuple[StatementItem, ...]
    original_item_aliases: tuple[tuple[str, str], ...] = ()

    @property
    def item_by_id(self) -> dict[str, StatementItem]:
        return {item.item_id: item for item in self.statement_items}


@dataclass(frozen=True, slots=True)
class ClassificationRoutingResult:
    decisions: tuple[ClassificationDecision, ...]
    ai_tasks: tuple[object, ...]
    materiality_assessments: tuple[MaterialityAssessment, ...]


def _read_json(path: Path) -> dict[str, object]:
    with path.open("r", encoding="utf-8-sig") as source:
        return json.load(source)


def load_rule_pack(root: Path) -> RulePack:
    item_payload = load_rule_registry(Path(root)).statement_policy
    items = tuple(
        StatementItem(
            item_id=item["item_id"],
            name=item["name"],
            section=item["section"],
            display_order=int(item["display_order"]),
            is_leaf=bool(item["is_leaf"]),
            normal_direction=item["normal_direction"],
            formula_components=tuple((part[0], int(part[1])) for part in item["formula_components"]),
        )
        for item in item_payload["statement_items"]
    )
    if len(items) != 35 or len({item.item_id for item in items}) != 35:
        raise ValueError("一般企业正表项目必须恰好包含 35 个唯一行项目")
    aliases = tuple(
        (alias, item["item_id"])
        for item in item_payload["statement_items"]
        for alias in item.get("original_aliases", ())
    )
    if len({_normalize_item_name(alias) for alias, _ in aliases}) != len(aliases):
        raise ValueError("客户原项目别名不得重复")
    return RulePack(items, aliases)


def _score_summary_semantics(
    component: CashflowComponent,
    result: SummarySemanticResult,
    rules: RulePack,
) -> RuleScore | None:
    if result.summary != component.summary:
        raise ValueError("摘要语义结果与当前业务摘要不一致")
    if result.status == "needs_agent":
        raise RuntimeError("摘要语义尚未完成，不能进入现金流分类")
    if result.quality.value == 0 or not result.candidate_item_ids:
        return None
    unknown = set(result.candidate_item_ids).difference(rules.item_by_id)
    if unknown:
        raise ValueError(f"摘要语义引用了不存在的正表项目：{'、'.join(sorted(unknown))}")
    item_id = result.candidate_item_ids[0] if len(result.candidate_item_ids) == 1 else ""
    semantic_spans = tuple(
        span
        for span in result.spans
        if span.slot not in {"noise", "noise_date", "noise_amount", "noise_number"}
    )
    return RuleScore(
        rule_id=f"SUMMARY-SEMANTICS-{component.component_id}",
        item_id=item_id,
        priority=-100,
        source=SOURCE_SUMMARY,
        score=result.quality.value,
        summary_part=result.quality.value,
        account_part=0,
        direction_compatible=(
            True
            if not item_id
            else rules.item_by_id[item_id].normal_direction
            == ("inflow" if component.cash_delta_cent > 0 else "outflow")
        ),
        summary_hits=tuple(span.text for span in semantic_spans),
        account_hits=(),
        channels=(SOURCE_SUMMARY,),
        summary_facts=tuple(f"{span.slot}:{span.text}" for span in semantic_spans),
        business_object="、".join(
            dict.fromkeys(span.text for span in result.spans if span.slot == "business_object")
        ),
        purpose="、".join(
            dict.fromkeys(
                span.text for span in result.spans if span.slot in {"purpose", "attribute"}
            )
        ),
        candidate_item_ids=result.candidate_item_ids,
    )


def _normalize_item_name(value: str) -> str:
    value = re.sub(r"[（(]\d{1,2}[）)]\s*$", "", value.strip())
    return re.sub(r"[\s，。；：、,.!！?？（）()《》\[\]【】]+", "", value)


def standardize_flow_item(value: str, rules: RulePack) -> StatementItem | None:
    normalized = _normalize_item_name(value)
    exact = next(
        (
            item
            for item in rules.statement_items
            if item.is_leaf and normalized and _normalize_item_name(item.name) == normalized
        ),
        None,
    )
    if exact is not None:
        return exact
    alias_id = next(
        (item_id for alias, item_id in rules.original_item_aliases
         if normalized and _normalize_item_name(alias) == normalized),
        "",
    )
    return rules.item_by_id.get(alias_id)


def _classify_component_base(
    component: CashflowComponent,
    rules: RulePack,
    dictionary: object | None = None,
    summary_semantics: Mapping[str, SummarySemanticResult] | None = None,
    trace_scores: Mapping[str, Sequence[RuleScore]] | None = None,
) -> ClassificationDecision:
    if component.account_mapping_status != "confirmed":
        raise ValueError("一级科目映射未全部确认，不能进入现金流分类")
    if "structure_pending" in component.anomalies:
        return ClassificationDecision(
            component.component_id, "", "", "net", "STRUCTURE-PENDING",
            "业务组成未确认；真实现金保留在未决桥接，先完成结构确认", "pending",
            resolved=False, evidence_score=None, decision_action="human_decision",
            candidate_status="structure_pending", original_item_state="blank",
        )
    exact_item = standardize_flow_item(component.original_item_text, rules)
    if not component.original_item_text.strip():
        pending_original_state = "blank"
    elif exact_item is None:
        pending_original_state = "unstandardizable"
    else:
        pending_original_state = "pending_comparison"
    illegal_markers = {"summary_empty", "account_path_empty", "account_path_invalid"}
    if not component.summary.strip() or illegal_markers.intersection(component.anomalies):
        return ClassificationDecision(
            component_id=component.component_id,
            system_item_id="",
            system_item_name="",
            normal_direction="net",
            matched_rule_id="INVALID-INPUT",
            reason="摘要或完整对方科目路径非法，本行业务保留并隔离，补充资料或人工决定前不得进入最终表",
            evidence_level="invalid",
            decision_source="candidate",
            resolved=False,
            evidence_score=0,
            candidate_item_ids=(),
            original_item_state=pending_original_state,
            decision_action="isolate_invalid_input",
            candidate_status="invalid_input",
            original_standard_item_id="" if exact_item is None else exact_item.item_id,
        )
    if component.cash_delta_cent == 0 or any(
        marker in component.anomalies for marker in ("internal_transfer", "non_cash")
    ):
        exclusion_type = (
            "zero_amount"
            if component.cash_delta_cent == 0
            else "internal_transfer"
            if "internal_transfer" in component.anomalies
            else "non_cash"
        )
        return ClassificationDecision(
            component.component_id,
            "",
            "",
            "net",
            "EXCLUDED",
            "内部划转、非现金或零金额事项不进入正表",
            "high",
            excluded=True,
            evidence_score=None,
            decision_action="exclude",
            exclusion_type=exclusion_type,
        )

    evidence_component = component
    if summary_semantics is None or component.summary not in summary_semantics:
        raise RuntimeError("摘要语义尚未完成，不能进入现金流分类")
    summary_result = summary_semantics[component.summary]
    individual_tax_fact_missing = _semantic_individual_tax_fact_missing(component, summary_result, dictionary)
    path_scores = (
        list(score_dictionary_hits(evidence_component, dictionary))
        if dictionary is not None
        else []
    )
    # 同一笔欠款的历史用途补足路径侧证据。它与本行路径指向不同项目时，
    # 沿用既有的业务冲突分流，不能以追查结果覆盖本行证据。
    trace_extra = list(trace_scores.get(component.component_id, ())) if trace_scores else []
    dictionary_scores = path_scores + trace_extra
    non_vat_path_candidates = {
        candidate_id
        for score in dictionary_scores
        if not any(is_vat_account_path(account) for account in score.account_hits)
        for candidate_id in (score.candidate_item_ids or (score.item_id,))
        if candidate_id
    }
    path_business_conflict = len(non_vat_path_candidates) > 1
    summary_score = _score_summary_semantics(evidence_component, summary_result, rules)
    if not dictionary_scores and summary_score is None:
        return ClassificationDecision(
            component_id=component.component_id,
            system_item_id="",
            system_item_name="",
            normal_direction="net",
            matched_rule_id="NO-BUSINESS-CANDIDATE",
            reason="摘要和完整对方科目路径没有形成有效候选；原项目只用于比较，不作为分类证据",
            evidence_level="invalid",
            decision_source="candidate",
            resolved=False,
            evidence_score=0,
            candidate_item_ids=(),
            summary_candidate_item_ids=summary_result.candidate_item_ids,
            account_path_candidate_item_ids=(),
            original_item_state=pending_original_state,
            summary_quality=summary_result.quality.value,
            individual_tax_fact_missing=individual_tax_fact_missing,
            candidate_status="no_candidate",
            original_standard_item_id="" if exact_item is None else exact_item.item_id,
        )

    rule_scores = list(dictionary_scores)
    if summary_score is not None:
        rule_scores.append(summary_score)
    agg = aggregate_evidence(
        rule_scores,
        sources_independent=(
            False if "path_depends_on_summary" in component.anomalies else None
        ),
    )
    if agg is None:
        return ClassificationDecision(
            component_id=component.component_id,
            system_item_id="",
            system_item_name="",
            normal_direction="net",
            matched_rule_id="NO-BUSINESS-CANDIDATE",
            reason="摘要和完整对方科目路径没有形成有效候选；原项目只用于比较，不作为分类证据",
            evidence_level="invalid",
            decision_source="candidate",
            resolved=False,
            evidence_score=0,
            candidate_item_ids=(),
            summary_candidate_item_ids=(),
            account_path_candidate_item_ids=(),
            original_item_state=pending_original_state,
            individual_tax_fact_missing=individual_tax_fact_missing,
            candidate_status="no_candidate",
            original_standard_item_id="" if exact_item is None else exact_item.item_id,
        )

    if not agg.item_id and not agg.conflict and agg.candidate_item_ids:
        return ClassificationDecision(
            component_id=component.component_id,
            system_item_id="",
            system_item_name="",
            normal_direction="net",
            matched_rule_id="AMBIGUOUS-SOURCE-CANDIDATES",
            reason=(
                "现有来源只能形成多个合理候选，尚不能唯一判断；"
                "保留候选集合并按证据分数进入后续复核"
            ),
            evidence_level=agg.tier,
            decision_source="candidate",
            resolved=False,
            evidence_score=agg.score,
            evidence_sources=agg.sources,
            candidate_item_ids=agg.candidate_item_ids,
            summary_candidate_item_ids=agg.summary_candidate_item_ids,
            account_path_candidate_item_ids=agg.account_path_candidate_item_ids,
            original_item_state=pending_original_state,
            summary_quality=agg.summary_quality,
            account_path_quality=agg.account_path_quality,
            sources_independent=agg.sources_independent,
            source_conflict=False,
            business_conflict=path_business_conflict,
            individual_tax_fact_missing=individual_tax_fact_missing,
            candidate_status="ambiguous",
            original_standard_item_id="" if exact_item is None else exact_item.item_id,
        )

    best_score = min(
        (
            score
            for score in agg.rule_scores
            if score.item_id == agg.item_id
            or agg.item_id in score.candidate_item_ids
        ),
        key=lambda item: (-item.score, item.priority, item.rule_id),
    )
    semantic_scores = tuple(
        score
        for score in agg.rule_scores
        if (
            score.item_id == agg.item_id
            or agg.item_id in score.candidate_item_ids
        )
        and (score.business_object or score.purpose)
    )
    business_object = "、".join(
        sorted({score.business_object for score in semantic_scores if score.business_object})
    )
    purpose = "、".join(
        sorted({score.purpose for score in semantic_scores if score.purpose})
    )
    item = rules.item_by_id[agg.item_id]
    if best_score.summary_part:
        reason = (
            f"摘要固定语义形成“{item.name}”候选："
            f"{'、'.join(best_score.summary_hits)}"
        )
        path_hits = tuple(
            hit
            for score in agg.rule_scores
            if score.account_part
            and (score.item_id == agg.item_id or agg.item_id in score.candidate_item_ids)
            for hit in score.account_hits
        )
        if path_hits:
            reason += f"；完整对方科目路径同时支持：{'、'.join(path_hits)}"
    else:
        account_text = "、".join(best_score.account_hits) if best_score.account_hits else ""
        reason = (
            f"对方科目包含“{account_text}”，符合“{item.name}”的科目语义词典定义"
        )
        if best_score.note_id:
            # 复核修复：公司特殊规则命中必须留 NOTE 编号痕迹，保证理由可追查
            reason += f"；依据公司特殊规则：{best_score.note_id}"
    score_text = "无可用合计分" if agg.score is None else f"证据得分{agg.score}"
    reason += f"；{score_text}（{'/'.join(_SOURCE_CN[source] for source in agg.sources)}）"
    if path_business_conflict:
        reason += "；多个非增值税业务路径指向不同项目，不允许其中一个项目向其他分录传递"
    evidence_level = agg.tier
    excluded_conflict_rule_ids = tuple(
        score.rule_id for score in agg.rule_scores if score.item_id != agg.item_id
    )
    matched_rule_id = best_score.rule_id

    if agg.conflict:
        conflict_names = "、".join(
            f"“{rules.item_by_id[item_id].name}”" for item_id in agg.conflict_item_ids
        )
        reason += f"；其他证据同时指向{conflict_names}，存在冲突"
        return ClassificationDecision(
            component_id=component.component_id,
            system_item_id=agg.item_id,
            system_item_name=item.name,
            normal_direction=item.normal_direction,
            matched_rule_id="BUSINESS-RULE-CONFLICT",
            reason=reason,
            evidence_level=evidence_level,
            excluded_conflict_rule_ids=excluded_conflict_rule_ids,
            decision_source="candidate",
            resolved=False,
            evidence_score=None,
            evidence_sources=agg.sources,
            candidate_item_ids=agg.conflict_item_ids,
            summary_candidate_item_ids=agg.summary_candidate_item_ids,
            account_path_candidate_item_ids=agg.account_path_candidate_item_ids,
            original_item_state=pending_original_state,
            summary_quality=agg.summary_quality,
            account_path_quality=agg.account_path_quality,
            sources_independent=agg.sources_independent,
            source_conflict=True,
            business_conflict=path_business_conflict,
            business_object=business_object,
            purpose=purpose,
            individual_tax_fact_missing=individual_tax_fact_missing,
            candidate_status="source_conflict",
            original_standard_item_id="" if exact_item is None else exact_item.item_id,
        )

    if not component.original_item_text.strip():
        original_state = "blank"
    elif exact_item is None:
        original_state = "unstandardizable"
    elif exact_item.item_id == agg.item_id:
        original_state = "agrees"
        reason += "；原项目能够标准化并与候选一致"
    else:
        original_state = "conflicts"
        reason += f"；原项目“{exact_item.name}”与候选不一致，等待统一动作表决定"
    return ClassificationDecision(
        component_id=component.component_id,
        system_item_id=agg.item_id,
        system_item_name=item.name,
        normal_direction=item.normal_direction,
        matched_rule_id=matched_rule_id,
        reason=reason,
        evidence_level=evidence_level,
        excluded_conflict_rule_ids=excluded_conflict_rule_ids,
        decision_source="candidate",
        resolved=False,
        evidence_score=agg.score,
        evidence_sources=agg.sources,
        candidate_item_ids=(agg.item_id,),
        summary_candidate_item_ids=agg.summary_candidate_item_ids,
        account_path_candidate_item_ids=agg.account_path_candidate_item_ids,
        original_item_state=original_state,
        summary_quality=agg.summary_quality,
        account_path_quality=agg.account_path_quality,
        sources_independent=agg.sources_independent,
        business_conflict=path_business_conflict,
        business_object=business_object,
        purpose=purpose,
        individual_tax_fact_missing=individual_tax_fact_missing,
        candidate_status="available",
        original_standard_item_id="" if exact_item is None else exact_item.item_id,
    )


def classify_component(
    component: CashflowComponent,
    rules: RulePack,
    dictionary: object | None = None,
    summary_semantics: Mapping[str, SummarySemanticResult] | None = None,
    trace_scores: Mapping[str, Sequence[RuleScore]] | None = None,
) -> ClassificationDecision:
    decision = _classify_component_base(
        component, rules, dictionary, summary_semantics, trace_scores
    )
    if (
        dictionary is None
        or decision.excluded
        or decision.candidate_status in {"structure_pending", "invalid_input"}
        or not component.counterpart_accounts
    ):
        return decision
    notes: list[str] = []
    for account in component.counterpart_accounts:
        for text in contradictions_for_account(dictionary, account):
            if text and text not in notes:
                notes.append(text)
    return replace(decision, account_contradictions=tuple(notes)) if notes else decision


def classify_all(
    components: Sequence[CashflowComponent],
    rules: RulePack,
    dictionary: object | None = None,
    summary_semantics: Mapping[str, SummarySemanticResult] | None = None,
    trace_scores: Mapping[str, Sequence[RuleScore]] | None = None,
) -> tuple[ClassificationDecision, ...]:
    return tuple(
        classify_component(component, rules, dictionary, summary_semantics, trace_scores)
        for component in components
    )


def _contains_non_negated_word(text: str, term: str, expressions: Sequence[str] = _NEGATION_EXPRESSIONS) -> bool:
    start = text.find(term)
    while start != -1:
        clause_start = max(
            (text.rfind(token, 0, start) for token in ("，", ",", "。", "；", ";")),
            default=-1,
        ) + 1
        before = text[clause_start:start]
        negated = False
        for expr in expressions:
            pos = before.rfind(expr)
            if pos == -1:
                continue
            gap = len(before) - (pos + len(expr))
            limit = 0 if len(expr) == 1 else 3
            if gap <= limit:
                negated = True
                break
        if not negated:
            return True
        start = text.find(term, start + 1)
    return False


def _contains_account_term(text: str, term: str, prefixes: Sequence[str]) -> bool:
    normalized = text.replace(" ", "")
    start = normalized.find(term)
    while start != -1:
        window = normalized[max(0, start - 3) : start]
        if not any(p and window.endswith(p) for p in prefixes):
            return True
        start = normalized.find(term, start + 1)
    return False


_TAX_SUMMARY_OBJECT_VALUES = frozenset({"staff_individual_tax", "employee_individual_tax", "shareholder_individual_tax"})
_TAX_SERVICE_OBJECT_VALUES = frozenset({
    "employee_individual_tax", "staff_compensation", "shareholder_individual_tax",
    "employee_tax_service", "shareholder_tax_service", "employee", "shareholder",
})


def _semantic_individual_tax_fact_missing(
    component: CashflowComponent,
    summary_result: SummarySemanticResult,
    dictionary: object | None,
) -> bool:
    has_tax = any(
        span.slot == "business_object" and span.value in _TAX_SUMMARY_OBJECT_VALUES
        for span in summary_result.spans
    )
    has_object = any(
        span.slot in {"business_object", "attribute", "counterparty_role"}
        and span.value in _TAX_SERVICE_OBJECT_VALUES
        for span in summary_result.spans
    )
    concepts = {
        fact.removeprefix("account_concept:")
        for entry in getattr(dictionary, "entries", ())
        if entry.account in component.counterpart_accounts
        for fact in entry.classification_facts
        if fact.startswith("account_concept:")
    }
    has_tax = has_tax or "individual_tax" in concepts
    has_object = has_object or "staff_cost" in concepts
    if not dictionary_matching_enabled():
        layers = structure_word_layers()
        a_tax = tuple(layers["account"].get("individual_tax_terms", ()))
        a_obj = tuple(layers["account"].get("individual_tax_object_terms", ()))
        has_tax = has_tax or any(
            _contains_account_term(account, term, _ACCOUNT_NEGATION_PREFIXES)
            for account in component.counterpart_accounts
            for term in a_tax
        )
        has_object = has_object or any(
            _contains_account_term(account, term, _ACCOUNT_NEGATION_PREFIXES)
            for account in component.counterpart_accounts
            for term in a_obj
        )
    return has_tax and not has_object

def _is_unknown_service_individual_tax(component: CashflowComponent) -> bool:
    if not dictionary_matching_enabled():
        return False
    layers = structure_word_layers()
    s_tax = tuple(layers["summary"].get("individual_tax_terms", ()))
    s_obj = tuple(layers["summary"].get("individual_tax_object_terms", ()))
    a_tax = tuple(layers["account"].get("individual_tax_terms", ()))
    a_obj = tuple(layers["account"].get("individual_tax_object_terms", ()))
    if not (s_tax or s_obj or a_tax or a_obj):
        return False
    has_tax = any(
        _contains_non_negated_word(component.summary, term, _NEGATION_EXPRESSIONS) for term in s_tax
    ) or any(
        _contains_account_term(account, term, _ACCOUNT_NEGATION_PREFIXES)
        for account in component.counterpart_accounts
        for term in a_tax
    )
    if not has_tax:
        return False
    has_object = any(
        _contains_non_negated_word(component.summary, term, _NEGATION_EXPRESSIONS) for term in s_obj
    ) or any(
        _contains_account_term(account, term, _ACCOUNT_NEGATION_PREFIXES)
        for account in component.counterpart_accounts
        for term in a_obj
    )
    return not has_object


def route_classification_decisions(
    components: Sequence[CashflowComponent],
    decisions: Sequence[ClassificationDecision],
    materiality,
    company_notes: Sequence[dict[str, object]] = (),
    automatic_change_threshold: int = DEFAULT_AUTOMATIC_CHANGE_SCORE,
    source_allocations: Sequence[ComponentSourceAllocation] = (),
) -> ClassificationRoutingResult:
    from cashflow_direct.ai_review import (
        build_ai_task,
        company_note_applies,
        company_note_is_active,
    )

    if any(item.account_mapping_status != "confirmed" for item in components):
        raise ValueError("一级科目映射未全部确认，不能进入现金流分类")
    if {item.component_id for item in components} != {
        item.component_id for item in decisions
    }:
        raise ValueError("现金流业务组成与候选判断必须逐笔对应")
    conflict_component_ids = {
        component_id
        for group in find_consistency_groups(components, decisions, materiality)
        for component_id in group.component_ids
    }
    decisions = tuple(
        replace(item, business_conflict=True)
        if item.component_id in conflict_component_ids
        else item
        for item in decisions
    )
    decision_by_id = {item.component_id: item for item in decisions}
    rule_pack = load_rule_pack(Path(__file__).resolve().parents[2])
    records = [
        MaterialityRecord(component.component_id, component.cash_delta_cent)
        for component in components
    ]
    assessments = assess_materiality_records(tuple(records), materiality)
    assessment_by_id = {item.record_id: item for item in assessments}
    routed: list[ClassificationDecision] = []
    tasks = []
    automatic_actions = _AUTOMATIC_ACTIONS
    for component in components:
        decision = decision_by_id[component.component_id]
        if decision.excluded or decision.candidate_status == "structure_pending":
            routed.append(decision)
            continue
        assessment = assessment_by_id[component.component_id]
        original_state = OriginalItemState(decision.original_item_state)
        actual_direction = "inflow" if component.cash_delta_cent > 0 else "outflow"
        if decision.system_item_id and decision.normal_direction != actual_direction:
            direction_status = "incompatible"
        else:
            direction_status = "compatible"
        invalid_input = bool(
            not component.summary.strip()
            or decision.candidate_status == "invalid_input"
            or {"summary_empty", "account_path_empty", "account_path_invalid"}
            .intersection(component.anomalies)
        )
        individual_tax_fact_missing = bool(
            decision.individual_tax_fact_missing or _is_unknown_service_individual_tax(component)
        )
        has_vat_path = any(
            is_vat_account_path(account) for account in component.counterpart_accounts
        )
        has_non_vat_path = any(
            not is_vat_account_path(account) for account in component.counterpart_accounts
        )
        vat_base_missing = has_vat_path and not has_non_vat_path
        applicable_company_notes = tuple(
            note
            for note in company_notes
            if company_note_applies(
                note, component.summary, component.counterpart_accounts
            )
        )
        company_rule_outcomes = {
            str(note.get("建议处理", "")).strip()
            or str(note.get("内容", "")).strip()
            for note in applicable_company_notes
        }
        company_rule_conflict = len(company_rule_outcomes) > 1
        net_item_facts_missing = bool(
            decision.system_item_id in {"CFI-03", "CFI-04", "CFI-08"}
            and not any(
                company_note_is_active(note)
                and str(note.get("规则类型", "")) == "净额项目资料确认"
                and company_note_applies(
                    note, component.summary, component.counterpart_accounts
                )
                for note in company_notes
            )
        )
        business_conflict = bool(
            getattr(decision, "business_conflict", False)
        )
        routing_level = assessment.single_level
        if decision.account_contradictions:
            route = DecisionRoute(
                DecisionAction.HUMAN_DECISION,
                frozenset(),
                forced_check="account_nature_conflict",
                rule_id="POLICY-ACCOUNT-NATURE-CONTRADICTION",
            )
        else:
            route = route_decision(
                score=decision.evidence_score,
                original_state=original_state,
                materiality=MaterialityLevel(routing_level.value),
                invalid_input=invalid_input,
                company_rule_conflict=company_rule_conflict,
                vat_base_missing=vat_base_missing,
                net_item_facts_missing=net_item_facts_missing,
                individual_tax_fact_missing=individual_tax_fact_missing,
                source_conflict=decision.source_conflict,
                business_conflict=business_conflict,
                direction_status=direction_status,
                unique_candidate=bool(
                    decision.system_item_id
                    and len(set(decision.candidate_item_ids or (decision.system_item_id,))) == 1
                ),
                automatic_change_threshold=automatic_change_threshold,
                summary_quality=decision.summary_quality,
                account_path_quality=decision.account_path_quality,
            )
        is_automatic = route.action in automatic_actions
        low_blank_for_fallback = (
            original_state in {OriginalItemState.BLANK, OriginalItemState.UNSTANDARDIZABLE}
            and assessment.single_level in {MaterialityLevel.M0, MaterialityLevel.M1}
        )
        if decision.account_contradictions:
            route_reason = (
                f"{decision.reason}；重大异常（上下级科目业务性质矛盾）："
                + "；".join(decision.account_contradictions)
                + "。必须向用户说明完整路径及矛盾所在，由用户决定；不得自动填列、沿用或改列，也不得交模型代决"
            )
        elif company_rule_conflict:
            route_reason = (
                f"{decision.reason}；同一业务同时命中相互冲突的公司规则，"
                + (
                    "低于实际执行重要性按系统兜底处理"
                    if low_blank_for_fallback
                    else "必须人工决定"
                )
            )
        elif vat_base_missing:
            route_reason = (
                f"{decision.reason}；进项税或销项税缺少同一现金业务内已识别的基础交易，不能据此修改原项目"
            )
        elif individual_tax_fact_missing:
            route_reason = f"{decision.reason}；个税服务对象不明，不能据此自动修改原项目"
        elif net_item_facts_missing:
            route_reason = (
                f"{decision.reason}；净额资料尚未确认完整，"
                "不能据此自动修改原项目"
            )
        else:
            route_reason = decision.reason
        result_item_id = decision.system_item_id
        result_item_name = decision.system_item_name
        result_direction = decision.normal_direction
        if (
            route.action is DecisionAction.AUTOMATIC_KEEP
            and decision.original_standard_item_id
        ):
            original_item = rule_pack.item_by_id[decision.original_standard_item_id]
            result_item_id = original_item.item_id
            result_item_name = original_item.name
            result_direction = original_item.normal_direction
            if decision.system_item_id != result_item_id:
                route_reason += "；修改证据未达到门槛，保留原项目"
        current = replace(
            decision,
            system_item_id=result_item_id,
            system_item_name=result_item_name,
            normal_direction=result_direction,
            resolved=is_automatic or decision.excluded,
            decision_source=(
                "system_automatic" if is_automatic else decision.decision_source
            ),
            decision_action=route.action.value,
            decision_rule_id=route.rule_id,
            ai_review_policy=route.review_policy,
            materiality_level=routing_level.value,
            single_materiality_level=assessment.single_level.value,
            direction_status=direction_status,
            business_conflict=business_conflict,
            company_rule_conflict=company_rule_conflict,
            vat_base_missing=vat_base_missing,
            net_item_facts_missing=net_item_facts_missing,
            individual_tax_fact_missing=individual_tax_fact_missing,
            reason=route_reason,
        )
        routed.append(current)
        if route.action in {
            DecisionAction.AI_REVIEW,
            DecisionAction.DOUBLE_AI_REVIEW,
        }:
            summary_ids = tuple(current.summary_candidate_item_ids or ())
            path_ids = tuple(current.account_path_candidate_item_ids or ())
            summary_open = not summary_ids
            path_open = not path_ids
            open_sources = tuple(
                name
                for name, is_open in (("summary", summary_open), ("account_path", path_open))
                if is_open
            )
            compatible_ids: tuple[str, ...] = ()
            if open_sources or not current.candidate_item_ids:
                compatible_ids = tuple(
                    item.item_id
                    for item in rule_pack.statement_items
                    if item.is_leaf and item.normal_direction == actual_direction
                )
            pool_ids = tuple(
                dict.fromkeys((*current.candidate_item_ids, *summary_ids, *path_ids))
            ) or compatible_ids
            task_decision = replace(
                current,
                candidate_item_ids=pool_ids,
                summary_candidate_item_ids=(
                    compatible_ids if summary_open else summary_ids
                ),
                account_path_candidate_item_ids=(
                    compatible_ids if path_open else path_ids
                ),
            )
            if route.action is DecisionAction.AI_REVIEW:
                tasks.append(
                    replace(
                        build_ai_task(component, task_decision, company_notes),
                        open_candidate_sources=open_sources,
                    )
                )
            else:
                base = build_ai_task(component, task_decision, company_notes)
                for slot in ("A", "B"):
                    tasks.append(
                        replace(
                            base,
                            open_candidate_sources=open_sources,
                            task_id=stable_id(
                                "AI",
                                component.component_id,
                                decision.system_item_id,
                                "blind",
                                slot,
                            ),
                            context=f"{base.context}；独立复核{slot}：不得查看另一复核结果",
                        )
                    )
    fallback_leaf_ids = tuple(item.item_id for item in rule_pack.statement_items if item.is_leaf)
    fallback_directions = {
        item.item_id: item.normal_direction for item in rule_pack.statement_items if item.is_leaf
    }
    component_by_id = {item.component_id: item for item in components}
    routed = [
        apply_blank_original_fallback(
            component_by_id[item.component_id],
            replace(item, resolved=False),
            materiality,
            fallback_leaf_ids,
            fallback_directions,
            rule_pack=rule_pack,
        )
        if item.ai_review_policy == _SYSTEM_LOW_POLICY
        and item.decision_action == DecisionAction.AUTOMATIC_FILL.value
        else item
        for item in routed
    ]
    relations = build_vat_companion_relations(components, source_allocations)
    routed = list(apply_vat_companion_relations(routed, relations))
    dependent_vat_ids = {
        relation.vat_component_id
        for relation in relations
        if relation.status == "unique"
    }
    tasks = [
        task for task in tasks if task.component_id not in dependent_vat_ids
    ]
    return ClassificationRoutingResult(tuple(routed), tuple(tasks), assessments)
