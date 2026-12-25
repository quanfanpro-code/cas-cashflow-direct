from __future__ import annotations

import pytest

from cashflow_direct.ai_review import (
    AISourceReview,
    StructuredAIResult,
    resolve_structured_ai_results,
)
from cashflow_direct.decision_policy import EvidenceQuality
from cashflow_direct.models import AITask, ClassificationDecision


ITEM_NAMES = {
    "CFO-01": "销售商品、提供劳务收到的现金",
    "CFO-03": "收到其他与经营活动有关的现金",
    "CFO-05": "收到的税费返还",
}
ITEM_DIRECTIONS = {"CFO-01": "inflow", "CFO-03": "inflow", "CFO-05": "inflow"}


def _decision(
    *,
    original_state: str,
    materiality: str,
    action: str,
    candidate: str = "CFO-01",
    source_conflict: bool = False,
    original_standard_item_id: str = "",
    review_policy: str = "",
) -> ClassificationDecision:
    return ClassificationDecision(
        component_id="CMP-1",
        system_item_id=candidate,
        system_item_name=ITEM_NAMES[candidate],
        normal_direction="inflow",
        matched_rule_id="TEST",
        reason="复核前候选",
        evidence_level="medium",
        resolved=False,
        evidence_score=None if source_conflict else 35,
        candidate_item_ids=("CFO-01", "CFO-03", "CFO-05"),
        original_item_state=original_state,
        source_conflict=source_conflict,
        decision_action=action,
        materiality_level=materiality,
        candidate_status="source_conflict" if source_conflict else "available",
        original_standard_item_id=original_standard_item_id,
        ai_review_policy=review_policy,
    )


def _task(task_id: str) -> AITask:
    return AITask(
        task_id=task_id,
        component_id="CMP-1",
        context="摘要原文：销售回款；完整对方科目路径：合同负债",
        original_item="",
        system_item_id="CFO-01",
        rule_evidence="系统候选仅供复核",
        candidate_item_ids=("CFO-01", "CFO-03"),
    )


def _result(
    task_id: str,
    *,
    candidate: str = "CFO-01",
    summary_quality: EvidenceQuality = EvidenceQuality.STRONG,
    account_quality: EvidenceQuality = EvidenceQuality.MEDIUM,
    conflict: bool = False,
    business_conflict: bool = False,
    direction_status: str = "compatible",
    sources_independent: bool = True,
) -> StructuredAIResult:
    return StructuredAIResult(
        task_id=task_id,
        component_id="CMP-1",
        summary=AISourceReview(
            candidate,
            summary_quality,
            "销售回款",
            ("action:sale_collection",),
            conflict,
        ),
        account_path=AISourceReview(
            "CFO-03" if conflict else candidate,
            account_quality,
            "合同负债",
            ("account:contract_liability",),
            conflict,
        ),
        sources_independent=sources_independent,
        business_conflict=business_conflict,
        direction_status=direction_status,
        reason="仅重新解释两个原始来源",
        alternative_item_ids=(),
        note_ids=(),
    )


def test_single_ai_can_change_only_when_recalculated_score_reaches_70() -> None:
    decision = _decision(
        original_state="conflicts",
        materiality="M1",
        action="ai_review",
        original_standard_item_id="CFO-03",
    )

    resolved = resolve_structured_ai_results(
        (decision,),
        (_task("AI-1"),),
        (_result("AI-1"),),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]

    assert resolved.resolved is True
    assert resolved.decision_action == "automatic_change"
    assert resolved.evidence_score == 70
    assert resolved.decision_source == "ai_reviewed_system_decision"


def test_ai_resolution_keeps_each_source_candidates_and_preferred_item() -> None:
    current = _decision(
        original_state="blank",
        materiality="M0",
        action="ai_review",
    )

    resolved = resolve_structured_ai_results(
        (current,),
        (_task("AI-1"),),
        (_result("AI-1"),),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]

    assert resolved.summary_candidate_item_ids == ("CFO-01",)
    assert resolved.account_path_candidate_item_ids == ("CFO-01",)
    assert resolved.summary_preferred_item_id == "CFO-01"
    assert resolved.account_path_preferred_item_id == "CFO-01"


def test_single_ai_score_70_keeps_original_when_customer_selected_90() -> None:
    decision = _decision(
        original_state="conflicts",
        materiality="M1",
        action="ai_review",
        original_standard_item_id="CFO-03",
    )

    resolved = resolve_structured_ai_results(
        (decision,),
        (_task("AI-1"),),
        (_result("AI-1"),),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
        automatic_change_threshold=90,
    )[0]

    assert resolved.resolved is True
    assert resolved.decision_action == "automatic_keep"
    assert resolved.system_item_id == "CFO-03"


def test_ai_resolution_rejects_invalid_customer_threshold_before_routing() -> None:
    decision = _decision(
        original_state="agrees",
        materiality="M0",
        action="automatic_keep",
        original_standard_item_id="CFO-01",
    )

    with pytest.raises(ValueError, match="只允许45、50、55、70、90"):
        resolve_structured_ai_results(
            (decision,),
            (),
            (),
            ITEM_NAMES,
            ITEM_DIRECTIONS,
            automatic_change_threshold=60,
        )


def test_single_ai_45_threshold_accepts_one_strong_source() -> None:
    decision = _decision(
        original_state="conflicts",
        materiality="M1",
        action="ai_review",
        original_standard_item_id="CFO-03",
    )
    result = StructuredAIResult(
        task_id="AI-1",
        component_id="CMP-1",
        summary=AISourceReview(
            "CFO-01",
            EvidenceQuality.STRONG,
            "销售回款",
            ("action:sale_collection",),
            False,
        ),
        account_path=AISourceReview(
            "",
            EvidenceQuality.INVALID,
            "完整路径不足以形成候选",
            (),
            False,
        ),
        sources_independent=False,
        business_conflict=False,
        direction_status="compatible",
        reason="摘要形成单一强证据，路径未形成相反证据",
        alternative_item_ids=(),
        note_ids=(),
    )

    resolved = resolve_structured_ai_results(
        (decision,),
        (_task("AI-1"),),
        (result,),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
        automatic_change_threshold=45,
    )[0]

    assert resolved.evidence_score == 45
    assert resolved.decision_action == "automatic_change"
    assert resolved.system_item_id == "CFO-01"


def test_single_ai_45_threshold_accepts_pure_50() -> None:
    decision = _decision(
        original_state="conflicts",
        materiality="M1",
        action="ai_review",
        original_standard_item_id="CFO-03",
    )

    resolved = resolve_structured_ai_results(
        (decision,),
        (_task("AI-1"),),
        (
            _result(
                "AI-1",
                summary_quality=EvidenceQuality.MEDIUM,
                account_quality=EvidenceQuality.MEDIUM,
            ),
        ),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
        automatic_change_threshold=45,
    )[0]

    assert resolved.evidence_score == 50
    assert resolved.decision_action == "automatic_change"
    assert resolved.system_item_id == "CFO-01"


def test_single_ai_below_change_threshold_restores_valid_original() -> None:
    decision = _decision(
        original_state="conflicts",
        materiality="M1",
        action="ai_review",
        original_standard_item_id="CFO-03",
    )

    unresolved = resolve_structured_ai_results(
        (decision,),
        (_task("AI-1"),),
        (
            _result(
                "AI-1",
                summary_quality=EvidenceQuality.MEDIUM,
                account_quality=EvidenceQuality.WEAK,
            ),
        ),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]

    assert unresolved.resolved is True
    assert unresolved.decision_action == "automatic_keep"
    assert unresolved.evidence_score == 35
    assert unresolved.system_item_id == "CFO-03"


def test_single_ai_changed_candidate_does_not_prove_change_and_keeps_original() -> None:
    decision = _decision(
        original_state="conflicts",
        materiality="M1",
        action="ai_review",
        candidate="CFO-01",
        original_standard_item_id="CFO-05",
    )

    unresolved = resolve_structured_ai_results(
        (decision,),
        (_task("AI-1"),),
        (_result("AI-1", candidate="CFO-03"),),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]

    assert unresolved.resolved is True
    assert unresolved.decision_action == "automatic_keep"
    assert unresolved.system_item_id == "CFO-05"
    assert unresolved.evidence_score == 70


def test_valid_original_ai_can_confirm_no_modification_without_naming_a_candidate() -> None:
    decision = _decision(
        original_state="agrees",
        materiality="M2",
        action="ai_review",
        original_standard_item_id="CFO-01",
    )
    result = StructuredAIResult(
        task_id="AI-1",
        component_id="CMP-1",
        summary=AISourceReview(
            "", EvidenceQuality.INVALID, "摘要不足以证明需要修改", (), False
        ),
        account_path=AISourceReview(
            "", EvidenceQuality.INVALID, "路径不足以证明需要修改", (), False
        ),
        sources_independent=False,
        business_conflict=False,
        direction_status="compatible",
        reason="未取得足以修改原项目的证据",
        alternative_item_ids=(),
        note_ids=(),
    )

    resolved = resolve_structured_ai_results(
        (decision,),
        (_task("AI-1"),),
        (result,),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]

    assert resolved.resolved is True
    assert resolved.decision_action == "automatic_keep"
    assert resolved.system_item_id == "CFO-01"


def test_single_ai_technical_failure_uses_the_current_table_failure_exit() -> None:
    valid_original = _decision(
        original_state="conflicts",
        materiality="M1",
        action="ai_review",
        original_standard_item_id="CFO-03",
        review_policy="valid_original_change",
    )
    blank_high = _decision(
        original_state="blank",
        materiality="M1",
        action="ai_review",
        review_policy="blank_90_single",
    )

    kept = resolve_structured_ai_results(
        (valid_original,),
        (_task("AI-1"),),
        (),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
        failed_task_ids={"AI-1"},
    )[0]
    escalated = resolve_structured_ai_results(
        (blank_high,),
        (_task("AI-1"),),
        (),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
        failed_task_ids={"AI-1"},
    )[0]

    assert kept.decision_action == "automatic_keep"
    assert kept.resolved is True
    assert kept.system_item_id == "CFO-03"
    assert escalated.decision_action == "double_ai_review"
    assert escalated.resolved is False


def test_two_blind_ai_reviews_must_agree_and_are_not_added_together() -> None:
    decision = _decision(
        original_state="blank", materiality="M2", action="double_ai_review"
    )

    resolved = resolve_structured_ai_results(
        (decision,),
        (_task("AI-A"), _task("AI-B")),
        (_result("AI-A"), _result("AI-B")),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]

    assert resolved.resolved is True
    assert resolved.decision_action == "automatic_fill"
    assert resolved.evidence_score == 70


def test_two_blind_ai_reviews_disagree_then_request_third_review() -> None:
    decision = _decision(
        original_state="blank", materiality="M2", action="double_ai_review"
    )

    unresolved = resolve_structured_ai_results(
        (decision,),
        (_task("AI-A"), _task("AI-B")),
        (_result("AI-A"), _result("AI-B", candidate="CFO-03")),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]

    assert unresolved.resolved is False
    assert unresolved.decision_action == "ai_third_review"
    assert unresolved.evidence_score is None


def test_individual_tax_service_blind_reviews_reenter_normal_table() -> None:
    blank = _decision(
        original_state="blank",
        materiality="M2",
        action="double_ai_review",
        review_policy="individual_tax_service",
    )
    valid_original = _decision(
        original_state="conflicts",
        materiality="M2",
        action="double_ai_review",
        candidate="CFO-03",
        original_standard_item_id="CFO-01",
        review_policy="individual_tax_service",
    )

    blank_result = resolve_structured_ai_results(
        (blank,),
        (_task("AI-A"), _task("AI-B")),
        (_result("AI-A"), _result("AI-B")),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]
    changed_result = resolve_structured_ai_results(
        (valid_original,),
        (_task("AI-A"), _task("AI-B")),
        (
            _result("AI-A", candidate="CFO-03"),
            _result(
                "AI-B",
                candidate="CFO-03",
                account_quality=EvidenceQuality.STRONG,
            ),
        ),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]

    assert blank_result.decision_action == "automatic_fill"
    assert blank_result.system_item_id == "CFO-01"
    assert changed_result.decision_action == "automatic_change"
    assert changed_result.system_item_id == "CFO-03"


def test_individual_tax_service_blind_reviews_without_one_answer_go_to_human() -> None:
    decision = _decision(
        original_state="blank",
        materiality="M2",
        action="double_ai_review",
        review_policy="individual_tax_service",
    )

    resolved = resolve_structured_ai_results(
        (decision,),
        (_task("AI-A"), _task("AI-B")),
        (_result("AI-A"), _result("AI-B", candidate="CFO-03")),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]

    assert resolved.decision_action == "human_decision"
    assert resolved.resolved is False


def test_two_blind_ai_reviews_same_candidate_can_confirm_even_if_quality_differs() -> None:
    decision = _decision(
        original_state="blank", materiality="M2", action="double_ai_review"
    )

    unresolved = resolve_structured_ai_results(
        (decision,),
        (_task("AI-A"), _task("AI-B")),
        (
            _result("AI-A"),
            _result("AI-B", account_quality=EvidenceQuality.STRONG),
        ),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]

    assert unresolved.resolved is True
    assert unresolved.decision_action == "automatic_fill"
    assert unresolved.evidence_score == 70


def test_two_blind_ai_reviews_with_different_independence_go_to_human() -> None:
    decision = _decision(
        original_state="agrees",
        materiality="M2",
        action="double_ai_review",
        original_standard_item_id="CFO-01",
    )

    unresolved = resolve_structured_ai_results(
        (decision,),
        (_task("AI-A"), _task("AI-B")),
        (
            _result("AI-A"),
            _result("AI-B", sources_independent=False),
        ),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]

    assert unresolved.resolved is True
    assert unresolved.decision_action == "automatic_keep"
    assert unresolved.evidence_score is None
    assert unresolved.system_item_id == "CFO-01"


def test_source_conflict_remaining_after_review_restores_valid_original() -> None:
    decision = _decision(
        original_state="conflicts",
        materiality="M0",
        action="ai_review",
        source_conflict=True,
        original_standard_item_id="CFO-03",
    )

    unresolved = resolve_structured_ai_results(
        (decision,),
        (_task("AI-1"),),
        (_result("AI-1", conflict=True),),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]

    assert unresolved.resolved is True
    assert unresolved.decision_action == "automatic_keep"
    assert unresolved.evidence_score is None
    assert unresolved.system_item_id == "CFO-03"


def test_blank_low_score_single_ai_can_fill_without_score_uplift() -> None:
    decision = _decision(
        original_state="blank", materiality="M0", action="ai_review"
    )

    resolved = resolve_structured_ai_results(
        (decision,),
        (_task("AI-1"),),
        (
            _result(
                "AI-1",
                summary_quality=EvidenceQuality.MEDIUM,
                account_quality=EvidenceQuality.WEAK,
            ),
        ),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]

    assert resolved.resolved is True
    assert resolved.decision_action == "automatic_fill"
    assert resolved.system_item_id == "CFO-01"
    assert resolved.evidence_score == 35


def test_blank_low_score_two_ai_agreement_can_fill_without_score_uplift() -> None:
    decision = _decision(
        original_state="blank", materiality="M1", action="double_ai_review"
    )
    results = tuple(
        _result(
            task_id,
            summary_quality=EvidenceQuality.MEDIUM,
            account_quality=EvidenceQuality.WEAK,
        )
        for task_id in ("AI-A", "AI-B")
    )

    resolved = resolve_structured_ai_results(
        (decision,),
        (_task("AI-A"), _task("AI-B")),
        results,
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]

    assert resolved.resolved is True
    assert resolved.decision_action == "automatic_fill"
    assert resolved.evidence_score == 35


def test_blank_low_score_two_ai_disagreement_requests_third_independent_review() -> None:
    decision = _decision(
        original_state="blank", materiality="M1", action="double_ai_review"
    )

    unresolved = resolve_structured_ai_results(
        (decision,),
        (_task("AI-A"), _task("AI-B")),
        (
            _result(
                "AI-A",
                candidate="CFO-01",
                summary_quality=EvidenceQuality.MEDIUM,
                account_quality=EvidenceQuality.WEAK,
            ),
            _result(
                "AI-B",
                candidate="CFO-03",
                summary_quality=EvidenceQuality.MEDIUM,
                account_quality=EvidenceQuality.WEAK,
            ),
        ),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]

    assert unresolved.resolved is False
    assert unresolved.decision_action == "ai_third_review"


def test_blank_low_score_one_failed_blind_review_still_requests_third_review() -> None:
    decision = _decision(
        original_state="blank", materiality="M1", action="double_ai_review"
    )

    unresolved = resolve_structured_ai_results(
        (decision,),
        (_task("AI-A"), _task("AI-B")),
        (_result("AI-A"),),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
        failed_task_ids={"AI-B"},
    )[0]

    assert unresolved.decision_action == "ai_third_review"
    assert unresolved.resolved is False


def test_blank_low_score_three_ai_majority_fills_without_score_uplift() -> None:
    decision = _decision(
        original_state="blank", materiality="M1", action="ai_third_review"
    )

    resolved = resolve_structured_ai_results(
        (decision,),
        (_task("AI-A"), _task("AI-B"), _task("AI-C")),
        (
            _result(
                "AI-A",
                candidate="CFO-01",
                summary_quality=EvidenceQuality.MEDIUM,
                account_quality=EvidenceQuality.WEAK,
            ),
            _result(
                "AI-B",
                candidate="CFO-03",
                summary_quality=EvidenceQuality.MEDIUM,
                account_quality=EvidenceQuality.WEAK,
            ),
            _result(
                "AI-C",
                candidate="CFO-01",
                summary_quality=EvidenceQuality.MEDIUM,
                account_quality=EvidenceQuality.WEAK,
            ),
        ),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]

    assert resolved.resolved is True
    assert resolved.decision_action == "automatic_fill"
    assert resolved.system_item_id == "CFO-01"
    assert resolved.evidence_score == 35


def test_blank_low_score_three_distinct_ai_candidates_go_to_human() -> None:
    decision = _decision(
        original_state="blank", materiality="M1", action="ai_third_review"
    )

    unresolved = resolve_structured_ai_results(
        (decision,),
        (_task("AI-A"), _task("AI-B"), _task("AI-C")),
        (
            _result("AI-A", candidate="CFO-01"),
            _result("AI-B", candidate="CFO-03"),
            _result("AI-C", candidate="CFO-05"),
        ),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]

    assert unresolved.resolved is False
    assert unresolved.decision_action == "human_decision"


def test_third_ai_technical_failure_is_not_a_vote() -> None:
    decision = _decision(
        original_state="blank", materiality="M1", action="ai_third_review"
    )

    unresolved = resolve_structured_ai_results(
        (decision,),
        (_task("AI-A"), _task("AI-B"), _task("AI-C")),
        (
            _result("AI-A", candidate="CFO-01"),
            _result("AI-B", candidate="CFO-03"),
        ),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
        failed_task_ids={"AI-C"},
    )[0]

    assert unresolved.decision_action == "human_decision"
    assert unresolved.resolved is False


def test_direction_check_technical_failure_uses_amount_specific_exit() -> None:
    low = _decision(
        original_state="blank",
        materiality="M0",
        action="ai_review",
        review_policy="direction_compatibility",
    )
    middle = _decision(
        original_state="blank",
        materiality="M1",
        action="ai_review",
        review_policy="direction_compatibility",
    )

    low_result = resolve_structured_ai_results(
        (low,),
        (_task("AI-1"),),
        (),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
        failed_task_ids={"AI-1"},
    )[0]
    middle_result = resolve_structured_ai_results(
        (middle,),
        (_task("AI-1"),),
        (),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
        failed_task_ids={"AI-1"},
    )[0]

    assert low_result.decision_action == "human_decision"
    assert middle_result.decision_action == "human_decision"


def test_direction_check_valid_blind_consensus_can_fill_a_blank_project() -> None:
    decision = _decision(
        original_state="blank",
        materiality="M2",
        action="double_ai_review",
        review_policy="direction_compatibility",
    )

    resolved = resolve_structured_ai_results(
        (decision,),
        (_task("AI-A"), _task("AI-B")),
        (_result("AI-A"), _result("AI-B")),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]

    assert resolved.decision_action == "automatic_fill"
    assert resolved.system_item_id == "CFO-01"


def test_valid_original_low_score_ai_change_claim_requests_blind_double_followup() -> None:
    decision = _decision(
        original_state="agrees",
        materiality="M2",
        action="ai_review",
        candidate="CFO-01",
        original_standard_item_id="CFO-01",
    )

    unresolved = resolve_structured_ai_results(
        (decision,),
        (_task("AI-1"),),
        (
            _result(
                "AI-1",
                candidate="CFO-03",
                summary_quality=EvidenceQuality.MEDIUM,
                account_quality=EvidenceQuality.WEAK,
            ),
        ),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]

    assert unresolved.resolved is False
    assert unresolved.decision_action == "ai_double_followup_review"


def test_valid_original_blind_double_followup_uses_selected_threshold() -> None:
    decision = _decision(
        original_state="agrees",
        materiality="M2",
        action="ai_double_followup_review",
        candidate="CFO-03",
        original_standard_item_id="CFO-01",
    )

    resolved = resolve_structured_ai_results(
        (decision,),
        (_task("AI-A"), _task("AI-B")),
        (
            _result(
                "AI-A",
                candidate="CFO-03",
                summary_quality=EvidenceQuality.MEDIUM,
                account_quality=EvidenceQuality.MEDIUM,
            ),
            _result(
                "AI-B",
                candidate="CFO-03",
                summary_quality=EvidenceQuality.MEDIUM,
                account_quality=EvidenceQuality.MEDIUM,
            ),
        ),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
        automatic_change_threshold=50,
    )[0]

    assert resolved.resolved is True
    assert resolved.decision_action == "automatic_change"
    assert resolved.system_item_id == "CFO-03"
    assert resolved.evidence_score == 50


def test_valid_original_blind_double_followup_accepts_same_candidate_at_70_and_90() -> None:
    decision = _decision(
        original_state="conflicts",
        materiality="M2",
        action="ai_double_followup_review",
        candidate="CFO-03",
        original_standard_item_id="CFO-01",
    )

    resolved = resolve_structured_ai_results(
        (decision,),
        (_task("AI-A"), _task("AI-B")),
        (
            _result("AI-A", candidate="CFO-03"),
            _result(
                "AI-B",
                candidate="CFO-03",
                account_quality=EvidenceQuality.STRONG,
            ),
        ),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]

    assert resolved.resolved is True
    assert resolved.decision_action == "automatic_change"
    assert resolved.system_item_id == "CFO-03"
    assert resolved.evidence_score == 70


def test_valid_original_m2_change_reviews_accept_same_candidate_at_70_and_90() -> None:
    decision = _decision(
        original_state="conflicts",
        materiality="M2",
        action="double_ai_review",
        candidate="CFO-03",
        original_standard_item_id="CFO-01",
        review_policy="valid_original_change",
    )

    resolved = resolve_structured_ai_results(
        (decision,),
        (_task("AI-A"), _task("AI-B")),
        (
            _result("AI-A", candidate="CFO-03"),
            _result(
                "AI-B",
                candidate="CFO-03",
                account_quality=EvidenceQuality.STRONG,
            ),
        ),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]

    assert resolved.resolved is True
    assert resolved.decision_action == "automatic_change"
    assert resolved.system_item_id == "CFO-03"
    assert resolved.evidence_score == 70


def test_valid_original_blind_double_followup_disagreement_keeps_original() -> None:
    decision = _decision(
        original_state="conflicts",
        materiality="M2",
        action="ai_double_followup_review",
        candidate="CFO-03",
        original_standard_item_id="CFO-01",
    )

    resolved = resolve_structured_ai_results(
        (decision,),
        (_task("AI-A"), _task("AI-B")),
        (_result("AI-A", candidate="CFO-03"), _result("AI-B", candidate="CFO-05")),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]

    assert resolved.resolved is True
    assert resolved.decision_action == "automatic_keep"
    assert resolved.system_item_id == "CFO-01"


def test_blank_m2_55_single_review_fills_only_at_recalculated_55() -> None:
    decision = _decision(
        original_state="blank",
        materiality="M2",
        action="ai_review",
        review_policy="blank_55_single",
    )
    filled = resolve_structured_ai_results(
        (decision,),
        (_task("AI-1"),),
        (_result("AI-1", summary_quality=EvidenceQuality.STRONG, account_quality=EvidenceQuality.WEAK),),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]
    missed = resolve_structured_ai_results(
        (decision,),
        (_task("AI-1"),),
        (_result("AI-1", summary_quality=EvidenceQuality.MEDIUM, account_quality=EvidenceQuality.MEDIUM),),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]

    assert filled.resolved is True
    assert filled.decision_action == "automatic_fill"
    assert filled.evidence_score == 55
    assert missed.resolved is False
    assert missed.decision_action == "human_decision"


def test_blank_m2_55_single_review_technical_failure_does_not_add_blind_review() -> None:
    decision = _decision(
        original_state="blank",
        materiality="M2",
        action="ai_review",
        review_policy="blank_55_single",
    )
    result = resolve_structured_ai_results(
        (decision,),
        (_task("AI-1"),),
        (),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
        failed_task_ids={"AI-1"},
    )[0]

    assert result.resolved is False
    assert result.decision_action == "human_decision"


@pytest.mark.parametrize(
    "bad_result",
    [
        {"direction_status": "incompatible"},
        {"business_conflict": True},
        {"conflict": True},
    ],
)
def test_blank_m1_low_single_review_fills_valid_directional_vote_else_exits_without_more_ai(
    bad_result: dict,
) -> None:
    good_decision = _decision(
        original_state="blank",
        materiality="M1",
        action="ai_review",
        review_policy="blank_low_single",
    )
    filled = resolve_structured_ai_results(
        (good_decision,),
        (_task("AI-1"),),
        (_result("AI-1", summary_quality=EvidenceQuality.MEDIUM, account_quality=EvidenceQuality.WEAK),),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]
    assert filled.resolved is True
    assert filled.decision_action == "automatic_fill"
    assert filled.evidence_score == 35

    unresolved = resolve_structured_ai_results(
        (good_decision,),
        (_task("AI-1"),),
        (_result("AI-1", summary_quality=EvidenceQuality.MEDIUM, account_quality=EvidenceQuality.WEAK, **bad_result),),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]
    assert unresolved.decision_action == "human_decision"
    assert unresolved.decision_action not in {"ai_third_review", "double_ai_review"}


def test_blank_m1_low_single_review_technical_failure_does_not_escalate() -> None:
    decision = _decision(
        original_state="blank",
        materiality="M1",
        action="ai_review",
        review_policy="blank_low_single",
    )
    result = resolve_structured_ai_results(
        (decision,),
        (_task("AI-1"),),
        (),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
        failed_task_ids={"AI-1"},
    )[0]
    assert result.decision_action == "human_decision"
    assert result.resolved is False


def test_double_review_without_any_valid_vote_does_not_add_third_review() -> None:
    decision = _decision(
        original_state="blank",
        materiality="M2",
        action="double_ai_review",
        review_policy="blank_low_majority",
    )
    unresolved = resolve_structured_ai_results(
        (decision,),
        (_task("AI-A"), _task("AI-B")),
        (
            _result("AI-A", conflict=True),
            _result("AI-B", direction_status="incompatible"),
        ),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]

    assert unresolved.decision_action == "human_decision"
    assert unresolved.resolved is False


def test_double_review_with_only_one_valid_vote_can_still_request_third_review() -> None:
    decision = _decision(
        original_state="blank",
        materiality="M2",
        action="double_ai_review",
        review_policy="blank_low_majority",
    )
    unresolved = resolve_structured_ai_results(
        (decision,),
        (_task("AI-A"), _task("AI-B")),
        (
            _result("AI-A", candidate="CFO-01"),
            _result("AI-B", direction_status="incompatible"),
        ),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]

    assert unresolved.decision_action == "ai_third_review"
    assert unresolved.resolved is False


def test_uplifted_blank_m2_first_a_review_fills_on_threshold_else_waits_for_blind_b() -> None:
    decision = _decision(
        original_state="blank",
        materiality="M2",
        action="ai_review",
        review_policy="blank_70_first_a",
    )
    filled = resolve_structured_ai_results(
        (decision,),
        (_task("AI-A"),),
        (_result("AI-A"),),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]
    missed_low = resolve_structured_ai_results(
        (decision,),
        (_task("AI-A"),),
        (_result("AI-A", summary_quality=EvidenceQuality.MEDIUM, account_quality=EvidenceQuality.WEAK),),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]
    missed_direction = resolve_structured_ai_results(
        (decision,),
        (_task("AI-A"),),
        (_result("AI-A", direction_status="incompatible"),),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]

    assert filled.resolved is True
    assert filled.decision_action == "automatic_fill"
    assert filled.evidence_score == 70
    for missed in (missed_low, missed_direction):
        assert missed.resolved is False
        assert missed.decision_action == "double_ai_review"
        assert missed.ai_review_policy == "blank_low_majority"


def test_resolved_source_conflict_recompares_the_original_item() -> None:
    decision = _decision(
        original_state="pending_comparison",
        materiality="M1",
        action="ai_review",
        source_conflict=True,
        original_standard_item_id="CFO-01",
    )

    resolved = resolve_structured_ai_results(
        (decision,),
        (_task("AI-1"),),
        (
            _result(
                "AI-1",
                summary_quality=EvidenceQuality.MEDIUM,
                account_quality=EvidenceQuality.MEDIUM,
            ),
        ),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]

    assert resolved.original_item_state == "agrees"
    assert resolved.evidence_score == 50
    assert resolved.resolved is True
    assert resolved.decision_action == "automatic_keep"


def _tagged_task(task_id: str, slot: str) -> AITask:
    from dataclasses import replace as dc_replace

    task = _task(task_id)
    return dc_replace(task, context=f"{task.context}；独立复核{slot}：不得查看另一复核结果")


def test_double_review_tagged_round_only_uses_current_task_id_results() -> None:
    decision = _decision(
        original_state="blank", materiality="M1", action="double_ai_review",
        review_policy="blank_low_majority",
    )
    task_a1 = _tagged_task("AI-A1", "A")
    task_b1 = _tagged_task("AI-B1", "B")
    task_a2 = _tagged_task("AI-A2", "A")
    task_b2 = _tagged_task("AI-B2", "B")
    from dataclasses import replace as dc_replace

    r_a1 = dc_replace(_result("AI-A1", candidate="CFO-03"), review_round="A")
    r_b1 = dc_replace(_result("AI-B1", candidate="CFO-03"), review_round="B")
    r_a2 = dc_replace(_result("AI-A2", candidate="CFO-01"), review_round="A")
    r_b2 = dc_replace(_result("AI-B2", candidate="CFO-01"), review_round="B")

    resolved = resolve_structured_ai_results(
        (decision,),
        (task_a1, task_b1, task_a2, task_b2),
        (r_a1, r_b1, r_a2, r_b2),
        ITEM_NAMES,
        ITEM_DIRECTIONS,
    )[0]

    assert resolved.decision_action == "automatic_fill"
    assert resolved.system_item_id == "CFO-01"


def test_tagged_round_never_borrows_single_answer_or_mixes_unrelated_results() -> None:
    decision = _decision(
        original_state="blank", materiality="M1", action="ai_double_followup_review",
        review_policy="blank_low_majority",
    )
    task_single = _task("AI-single")
    task_a = _tagged_task("AI-cur-A", "A")
    task_b = _tagged_task("AI-cur-B", "B")
    r_single = _result("AI-single", candidate="CFO-01")
    r_legacy = _result("AI-legacy", candidate="CFO-03")

    # A 已失败但无有效结果、B 无结果时，首轮 single 答案不得补位成 2 份。
    with pytest.raises(ValueError, match="结果不完整"):
        resolve_structured_ai_results(
            (decision,),
            (task_single, task_a, task_b),
            (r_single,),
            ITEM_NAMES,
            ITEM_DIRECTIONS,
            failed_task_ids={task_a.task_id},
        )

    # 本轮 A、B 均无有效票，其他无标签答案不得触发 [-2:] 回退充数。
    with pytest.raises(ValueError, match="结果不完整"):
        resolve_structured_ai_results(
            (decision,),
            (task_single, task_a, task_b),
            (r_single, r_legacy),
            ITEM_NAMES,
            ITEM_DIRECTIONS,
        )


def test_third_review_all_tagged_failed_does_not_borrow_first_round_result() -> None:
    decision = _decision(
        original_state="blank", materiality="M1", action="ai_third_review",
        review_policy="blank_low_majority",
    )
    tasks = [_task("F")] + [_tagged_task("R" + slot, slot) for slot in "ABC"]
    baseline = resolve_structured_ai_results(
        [decision], tasks, [], ITEM_NAMES, ITEM_DIRECTIONS,
        failed_task_ids={"RA", "RB", "RC"},
    )[0]

    resolved = resolve_structured_ai_results(
        [decision], tasks, [_result("F", candidate="CFO-01")],
        ITEM_NAMES, ITEM_DIRECTIONS,
        failed_task_ids={"RA", "RB", "RC"},
    )[0]

    assert resolved.decision_action == baseline.decision_action
    assert resolved.resolved == baseline.resolved


def test_blank_low_single_open_source_pseudo_facts_treated_as_missing_evidence() -> None:
    from cashflow_direct.ai_review import (
        recalculate_ai_evidence,
        validate_structured_ai_results,
    )
    from dataclasses import replace as dc_replace

    task = AITask(
        task_id="AI-open",
        component_id="CMP-1",
        context="摘要原文：收到货款；完整对方科目路径：合同负债_销售",
        original_item="",
        system_item_id="CFO-01",
        rule_evidence="系统候选仅供复核",
        candidate_item_ids=("CFO-01", "CFO-03", "CFO-05"),
        summary_candidate_item_ids=("CFO-01", "CFO-03", "CFO-05"),
        account_path_candidate_item_ids=("CFO-01", "CFO-03", "CFO-05"),
        open_candidate_sources=("summary", "account_path"),
    )
    payload = {
        "task_id": "AI-open",
        "component_id": "CMP-1",
        "summary": {
            "candidate_item_id": "CFO-01",
            "quality": "strong",
            "basis_text": "收到货款",
            "classification_facts": ["action:货款"],
            "conflict": False,
        },
        "account_path": {
            "candidate_item_id": "CFO-01",
            "quality": "medium",
            "basis_text": "合同负债_销售",
            "classification_facts": ["account:销售"],
            "conflict": False,
        },
        "sources_independent": False,
        "business_conflict": False,
        "direction_status": "compatible",
        "reason": "开放范围线索复核",
        "alternative_item_ids": [],
        "note_ids": [],
        "review_round": "single",
        "reviewer_id": "reviewer-open",
        "model_id": "test-model",
        "reviewed_at": "2026-12-25T10:00:00+08:00",
        "prior_result_difference": "首轮复核",
    }
    validation = validate_structured_ai_results(
        (task,), (payload,), {"CFO-01", "CFO-03", "CFO-05"}
    )
    # 伪事实不在导入阶段拒收，避免技术返工；但 blank_low_single 按两侧缺证处理。
    assert validation.valid_results, validation.invalid_ids
    result = validation.valid_results[0]
    assert recalculate_ai_evidence(result, strict_open=True).candidate_item_id == ""

    decision = _decision(
        original_state="blank", materiality="M1", action="ai_review",
        review_policy="blank_low_single",
    )
    unresolved = resolve_structured_ai_results(
        (decision,), (task,), (result,), ITEM_NAMES, ITEM_DIRECTIONS
    )[0]
    assert unresolved.resolved is False
    assert unresolved.decision_action not in {"automatic_fill", "double_ai_review", "ai_third_review"}

    # 真正提供不同业务事实的开放候选仍可使用。
    real_payload = {**payload}
    real_payload["summary"] = {
        **payload["summary"],
        "candidate_item_id": "CFO-03",
        "quality": "weak",
        "classification_facts": ["action:sale_collection"],
    }
    real_payload["account_path"] = {
        "candidate_item_id": "",
        "candidate_item_ids": [],
        "quality": "invalid",
        "basis_text": "",
        "classification_facts": [],
        "conflict": False,
    }
    real_validation = validate_structured_ai_results(
        (task,), (real_payload,), {"CFO-01", "CFO-03", "CFO-05"}
    )
    assert real_validation.valid_results, real_validation.invalid_ids
    filled = resolve_structured_ai_results(
        (decision,), (task,), real_validation.valid_results, ITEM_NAMES, ITEM_DIRECTIONS
    )[0]
    assert filled.decision_action == "automatic_fill"
    assert filled.system_item_id == "CFO-03"
    assert filled.summary_candidate_item_ids == ("CFO-03",)
    assert filled.account_path_candidate_item_ids == ()


def test_non_low_open_source_pseudo_facts_keep_original_review_policy() -> None:
    from dataclasses import replace as dc_replace
    from cashflow_direct.ai_review import validate_structured_ai_results

    decision = _decision(
        original_state="blank", materiality="M1", action="double_ai_review",
        review_policy="blank_low_majority",
    )
    task_a = _task("AI-A")
    task_b = _task("AI-B")
    task_open = dc_replace(
        task_a,
        open_candidate_sources=("summary",),
        summary_candidate_item_ids=("CFO-01", "CFO-03", "CFO-05"),
    )
    task_open_b = dc_replace(
        task_b,
        open_candidate_sources=("summary",),
        summary_candidate_item_ids=("CFO-01", "CFO-03", "CFO-05"),
    )
    payload = {
        "task_id": "AI-A",
        "component_id": "CMP-1",
        "summary": {
            "candidate_item_id": "CFO-01",
            "quality": "weak",
            "basis_text": "销售回款",
            "classification_facts": ["action:货款"],
            "conflict": False,
        },
        "account_path": {
            "candidate_item_id": "CFO-01",
            "quality": "medium",
            "basis_text": "合同负债",
            "classification_facts": ["account:contract_liability"],
            "conflict": False,
        },
        "sources_independent": False,
        "business_conflict": False,
        "direction_status": "compatible",
        "reason": "开放来源弱线索与非低额双复核",
        "alternative_item_ids": [],
        "note_ids": [],
        "review_round": "single",
        "reviewer_id": "reviewer-a",
        "model_id": "test-model",
        "reviewed_at": "2026-12-25T10:00:00+08:00",
        "prior_result_difference": "首轮",
    }
    p_a = dict(payload)
    p_b = {**payload, "task_id": "AI-B", "reviewer_id": "reviewer-b"}
    validation = validate_structured_ai_results(
        (task_open, task_open_b), (p_a, p_b), {"CFO-01", "CFO-03", "CFO-05"}
    )
    assert len(validation.valid_results) == 2

    resolved = resolve_structured_ai_results(
        (decision,), (task_open, task_open_b), validation.valid_results,
        ITEM_NAMES, ITEM_DIRECTIONS,
    )[0]
    assert resolved.decision_action == "automatic_fill"
    assert resolved.system_item_id == "CFO-01"


def test_blank_low_single_open_source_truncated_prefix_copy_uses_low_fallback() -> None:
    from dataclasses import replace as dc_replace

    from cashflow_direct.ai_review import (
        _substantive_facts,
        recalculate_ai_evidence,
        validate_structured_ai_results,
    )
    from cashflow_direct.blank_original_fallback import apply_blank_original_fallback
    from cashflow_direct.models import CashflowComponent, MaterialityAmounts

    basis = "收到宁波云岫精密仪器有限公司年度传感器备件采购预付款"
    task = AITask(
        task_id="AI-open-truncated",
        component_id="CMP-1",
        context=f"摘要原文：{basis}；完整对方科目路径：合同负债_销售",
        original_item="",
        system_item_id="CFO-01",
        rule_evidence="系统候选仅供复核",
        candidate_item_ids=("CFO-01", "CFO-03", "CFO-05"),
        summary_candidate_item_ids=("CFO-01", "CFO-03", "CFO-05"),
        account_path_candidate_item_ids=("CFO-01", "CFO-03", "CFO-05"),
        open_candidate_sources=("summary", "account_path"),
    )
    # 去收付前缀后从原文开头机械截一段（或连前缀一起截），都仍是照抄。
    for truncated in ("宁波云岫精密仪器有限公司年度", "收到宁波云岫精密仪器"):
        assert not _substantive_facts(
            [f"business:{truncated}"], basis, ("CFO-01",), open_source=True, strict_open=True
        )

    payload = {
        "task_id": "AI-open-truncated",
        "component_id": "CMP-1",
        "summary": {
            "candidate_item_id": "CFO-01",
            "quality": "strong",
            "basis_text": basis,
            "classification_facts": ["business:宁波云岫精密仪器有限公司年度"],
            "conflict": False,
        },
        "account_path": {
            "candidate_item_id": "CFO-01",
            "quality": "medium",
            "basis_text": "合同负债_销售",
            "classification_facts": ["account:销售"],
            "conflict": False,
        },
        "sources_independent": False,
        "business_conflict": False,
        "direction_status": "compatible",
        "reason": "开放范围线索复核",
        "alternative_item_ids": [],
        "note_ids": [],
        "review_round": "single",
        "reviewer_id": "reviewer-open",
        "model_id": "test-model",
        "reviewed_at": "2026-12-25T10:00:00+08:00",
        "prior_result_difference": "首轮复核",
    }
    validation = validate_structured_ai_results(
        (task,), (payload,), {"CFO-01", "CFO-03", "CFO-05"}
    )
    assert validation.valid_results, validation.invalid_ids
    result = validation.valid_results[0]
    assert recalculate_ai_evidence(result, strict_open=True).candidate_item_id == ""

    decision = _decision(
        original_state="blank", materiality="M1", action="ai_review",
        review_policy="blank_low_single",
    )
    unresolved = resolve_structured_ai_results(
        (decision,), (task,), (result,), ITEM_NAMES, ITEM_DIRECTIONS
    )[0]
    assert unresolved.resolved is False
    fallback = apply_blank_original_fallback(
        CashflowComponent(
            component_id="CMP-1", voucher_key="V-OPEN", summary="备件预付款", cash_delta_cent=50000
        ),
        unresolved,
        MaterialityAmounts(overall_cent=200000, performance_cent=100000, trivial_cent=10000),
        tuple(ITEM_NAMES),
        ITEM_DIRECTIONS,
    )
    assert fallback.decision_source == "system_low_amount_fallback"
    assert fallback.resolved is True

    # 独立业务说明与有效受控事实仍保留。
    assert _substantive_facts(
        ["business:客户备件订金结算安排"], basis, ("CFO-03",), open_source=True, strict_open=True
    )
    kept = recalculate_ai_evidence(
        dc_replace(
            result,
            summary=dc_replace(
                result.summary, quality=EvidenceQuality.WEAK,
                candidate_item_id="CFO-03",
                candidate_item_ids=("CFO-03",), classification_facts=("action:sale_collection",),
            ),
        ),
        strict_open=True,
    )
    assert kept.candidate_item_id == "CFO-03"
