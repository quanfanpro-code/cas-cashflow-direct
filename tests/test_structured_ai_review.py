from __future__ import annotations

import importlib
from dataclasses import replace

from cashflow_direct.models import AITask, CashflowComponent, ClassificationDecision


def _review():
    return importlib.import_module("cashflow_direct.ai_review")


def test_blind_reviewer_can_review_distinct_components_and_resubmit_results() -> None:
    review = _review()
    tasks = tuple(
        replace(
            _task(),
            task_id=f"AI-A-{number}",
            component_id=f"CMP-{number}",
            context=_task().context + "；独立复核A：不得查看另一复核结果",
        )
        for number in (1, 2)
    )
    payloads = tuple(
        {
            **_payload(),
            "task_id": task.task_id,
            "component_id": task.component_id,
            "review_round": "A",
            "reviewer_id": "same-independent-reviewer-a",
        }
        for task in tasks
    )
    valid_items = {"CFO-01", "CFO-03"}
    first = review.validate_structured_ai_results(tasks, payloads[:1], valid_items)

    merged = review.merge_structured_ai_results(
        tasks, first.valid_results, payloads[1:], valid_items
    )
    assert merged.status == "AI 已完成"
    assert merged.invalid_ids == ()
    assert merged.missing_ids == ()

    repeated = review.merge_structured_ai_results(
        tasks, merged.valid_results, payloads, valid_items
    )
    assert repeated.status == "AI 已完成"
    assert repeated.valid_results == merged.valid_results


def _task() -> AITask:
    return AITask(
        task_id="AI-1",
        component_id="CMP-1",
        context=(
            "摘要：销售商品收到货款；完整对方科目路径：合同负债_销售；"
            "现金方向：inflow；公司特殊规则：NOTE-01"
        ),
        original_item="销售商品、提供劳务收到的现金",
        system_item_id="CFO-01",
        rule_evidence="系统候选仅供复核",
        candidate_item_ids=("CFO-01", "CFO-03"),
    )


def _payload() -> dict[str, object]:
    return {
        "task_id": "AI-1",
        "component_id": "CMP-1",
        "summary": {
            "candidate_item_id": "CFO-01",
            "quality": "strong",
            "basis_text": "销售商品收到货款",
            "classification_facts": ["action:sale_collection"],
            "conflict": False,
        },
        "account_path": {
            "candidate_item_id": "CFO-01",
            "quality": "medium",
            "basis_text": "合同负债_销售",
            "classification_facts": ["account:contract_liability"],
            "conflict": False,
        },
        "sources_independent": True,
        "business_conflict": False,
        "direction_status": "compatible",
        "reason": "摘要说明收款动作，路径说明销售往来对象",
        "alternative_item_ids": [],
        "note_ids": ["NOTE-01"],
        "review_round": "single",
        "reviewer_id": "reviewer-single",
        "model_id": "test-model",
        "reviewed_at": "2026-08-21T00:00:00+08:00",
        "prior_result_difference": "首轮复核，无前序结果",
    }


def test_complete_structured_result_is_accepted_without_ai_score() -> None:
    review = _review()

    validation = review.validate_structured_ai_results(
        (_task(),), (_payload(),), {"CFO-01", "CFO-03"}
    )

    assert validation.status == "AI 已完成"
    assert validation.invalid_ids == ()
    result = validation.valid_results[0]
    assert result.summary.quality.value == 45
    assert result.account_path.quality.value == 25
    assert not hasattr(result, "score")
    assert not hasattr(result, "action")

    evidence = review.recalculate_ai_evidence(result)
    assert evidence.score == 70
    assert evidence.independent_source_count == 2


def test_ai_cannot_invent_a_third_direction_status() -> None:
    review = _review()
    payload = _payload()
    payload["direction_status"] = "已经批准反向"

    validation = review.validate_structured_ai_results(
        (_task(),), (payload,), {"CFO-01", "CFO-03"}
    )

    assert validation.valid_results == ()
    assert validation.invalid_ids == ("AI-1",)


def test_ai_may_report_direction_mismatch_only_as_a_clue() -> None:
    review = _review()
    payload = _payload()
    payload["direction_status"] = "incompatible"

    validation = review.validate_structured_ai_results(
        (_task(),), (payload,), {"CFO-01", "CFO-03"}
    )

    assert validation.status == "AI 已完成"
    assert validation.invalid_ids == ()


def test_ai_review_can_keep_multiple_weak_candidates_until_path_narrows_them() -> None:
    review = _review()
    payload = _payload()
    payload["summary"] = {
        "candidate_item_id": "",
        "candidate_item_ids": ["CFO-01", "CFO-03"],
        "quality": "weak",
        "basis_text": "销售商品收到货款",
        "classification_facts": ["action:collection"],
        "conflict": False,
    }
    payload["account_path"]["quality"] = "strong"

    validation = review.validate_structured_ai_results(
        (_task(),), (payload,), {"CFO-01", "CFO-03"}
    )

    assert validation.status == "AI 已完成"
    result = validation.valid_results[0]
    assert result.summary.candidate_item_ids == ("CFO-01", "CFO-03")
    evidence = review.recalculate_ai_evidence(result)
    assert evidence.candidate_item_id == "CFO-01"
    assert evidence.score == 55


def test_ai_review_cannot_rate_multiple_candidates_above_weak() -> None:
    review = _review()
    payload = _payload()
    payload["summary"] = {
        "candidate_item_id": "",
        "candidate_item_ids": ["CFO-01", "CFO-03"],
        "quality": "medium",
        "basis_text": "销售商品收到货款",
        "classification_facts": ["action:collection"],
        "conflict": False,
    }

    validation = review.validate_structured_ai_results(
        (_task(),), (payload,), {"CFO-01", "CFO-03"}
    )

    assert validation.valid_results == ()
    assert validation.invalid_ids == ("AI-1",)


def test_numeric_four_level_quality_from_existing_review_is_accepted() -> None:
    review = _review()
    payload = _payload()
    payload["summary"]["quality"] = 45
    payload["account_path"]["quality"] = 25

    validation = review.validate_structured_ai_results(
        (_task(),), (payload,), {"CFO-01", "CFO-03"}
    )

    assert validation.status == "AI 已完成"
    assert validation.invalid_ids == ()


def test_summary_with_an_extra_business_fact_is_independent_from_the_path_fact() -> None:
    review = _review()
    payload = _payload()
    payload["summary"] = {
        **payload["summary"],
        "classification_facts": ["business:sale", "party:customer"],
    }
    payload["account_path"] = {
        **payload["account_path"],
        "classification_facts": ["party:customer"],
    }

    validation = review.validate_structured_ai_results(
        (_task(),), (payload,), {"CFO-01", "CFO-03"}
    )

    assert len(validation.valid_results) == 1
    assert validation.invalid_ids == ()


def test_same_fact_repeated_by_summary_and_path_is_not_independent() -> None:
    review = _review()
    payload = _payload()
    payload["summary"] = {
        **payload["summary"],
        "classification_facts": ["party:customer"],
    }
    payload["account_path"] = {
        **payload["account_path"],
        "classification_facts": ["party:customer"],
    }

    validation = review.validate_structured_ai_results(
        (_task(),), (payload,), {"CFO-01", "CFO-03"}
    )

    assert validation.valid_results == ()
    assert validation.invalid_ids == ("AI-1",)


def test_ai_self_reported_score_amount_or_action_invalidates_the_whole_result() -> None:
    review = _review()
    forbidden_values = {
        "score": 70,
        "amount_cent": 100,
        "action": "automatic_change",
    }

    for field, value in forbidden_values.items():
        payload = _payload()
        payload[field] = value
        validation = review.validate_structured_ai_results(
            (_task(),), (payload,), {"CFO-01", "CFO-03"}
        )
        assert validation.valid_results == (), field
        assert validation.invalid_ids == ("AI-1",), field


def test_missing_field_or_nonexistent_quote_invalidates_the_whole_result() -> None:
    review = _review()
    missing = _payload()
    missing.pop("sources_independent")
    invented = _payload()
    invented["summary"] = {
        **invented["summary"],
        "basis_text": "原始摘要中不存在的文字",
    }

    for payload in (missing, invented):
        validation = review.validate_structured_ai_results(
            (_task(),), (payload,), {"CFO-01", "CFO-03"}
        )
        assert validation.valid_results == ()
        assert validation.invalid_ids == ("AI-1",)


def test_missing_ai_audit_metadata_invalidates_the_whole_result() -> None:
    review = _review()

    for field in (
        "review_round",
        "reviewer_id",
        "model_id",
        "reviewed_at",
        "prior_result_difference",
    ):
        payload = _payload()
        payload.pop(field)

        validation = review.validate_structured_ai_results(
            (_task(),), (payload,), {"CFO-01", "CFO-03"}
        )

        assert validation.valid_results == (), field
        assert validation.invalid_ids == ("AI-1",), field


def test_blind_a_and_b_cannot_use_the_same_reviewer_instance() -> None:
    review = _review()
    task_a = replace(
        _task(),
        task_id="AI-A",
        context=_task().context + "；独立复核A：不得查看另一复核结果",
    )
    task_b = replace(
        _task(),
        task_id="AI-B",
        context=_task().context + "；独立复核B：不得查看另一复核结果",
    )
    payload_a = {
        **_payload(),
        "task_id": "AI-A",
        "review_round": "A",
        "reviewer_id": "same-reviewer",
        "prior_result_difference": "互盲复核，未查看另一结果",
    }
    payload_b = {
        **_payload(),
        "task_id": "AI-B",
        "review_round": "B",
        "reviewer_id": "same-reviewer",
        "reviewed_at": "2026-08-21T00:01:00+08:00",
        "prior_result_difference": "互盲复核，未查看另一结果",
    }

    validation = review.validate_structured_ai_results(
        (task_a, task_b),
        (payload_a, payload_b),
        {"CFO-01", "CFO-03"},
    )

    assert validation.valid_results == ()
    assert validation.invalid_ids == ("AI-A", "AI-B")


def test_invented_or_inapplicable_note_is_rejected() -> None:
    review = _review()
    payload = _payload()
    payload["note_ids"] = ["NOTE-99"]

    validation = review.validate_structured_ai_results(
        (_task(),), (payload,), {"CFO-01", "CFO-03"}
    )

    assert validation.valid_results == ()
    assert validation.invalid_ids == ("AI-1",)


def test_ai_suggestions_allow_supported_outside_items_but_reject_illegal_or_wrong_direction() -> None:
    review = _review()
    task = replace(_task(), summary_candidate_item_ids=("CFO-01",))
    payload = _payload()
    payload["summary"] = {
        **payload["summary"],
        "candidate_item_id": "CFO-03",
    }
    payload["account_path"] = {
        **payload["account_path"],
        "candidate_item_id": "CFO-03",
    }

    allowed = review.validate_structured_ai_results(
        (task,), (payload,), {"CFO-01", "CFO-03", "CFO-04"}
    )
    assert allowed.valid_results, allowed.invalid_ids

    out_of_leaf_set = review.validate_structured_ai_results(
        (task,), (payload,), {"CFO-01", "CFI-05"}
    )
    assert out_of_leaf_set.valid_results == ()
    assert out_of_leaf_set.invalid_ids == ("AI-1",)

    wrong_direction_payload = _payload()
    wrong_direction_payload["summary"] = {
        **wrong_direction_payload["summary"],
        "candidate_item_id": "CFO-04",
    }
    wrong_direction_payload["account_path"] = {
        **wrong_direction_payload["account_path"],
        "candidate_item_id": "CFO-04",
    }
    wrong_direction = review.validate_structured_ai_results(
        (task,), (wrong_direction_payload,), {"CFO-01", "CFO-03", "CFO-04"}
    )
    assert wrong_direction.valid_results == ()
    assert wrong_direction.invalid_ids == ("AI-1",)


def test_invalid_source_cannot_carry_candidate_or_facts() -> None:
    review = _review()
    payload = _payload()
    payload["summary"] = {
        "candidate_item_id": "CFO-01",
        "quality": "invalid",
        "basis_text": "",
        "classification_facts": ["action:sale_collection"],
        "conflict": False,
    }

    validation = review.validate_structured_ai_results(
        (_task(),), (payload,), {"CFO-01", "CFO-03"}
    )

    assert validation.valid_results == ()
    assert validation.invalid_ids == ("AI-1",)


def test_each_ai_source_suggestions_are_not_hard_limits() -> None:
    review = _review()
    task = replace(
        _task(),
        summary_candidate_item_ids=("CFO-01",),
        account_path_candidate_item_ids=("CFO-03",),
    )
    payload = _payload()
    payload["summary"] = {**payload["summary"], "candidate_item_id": "CFO-03"}
    payload["account_path"] = {
        **payload["account_path"],
        "candidate_item_id": "CFO-03",
    }

    allowed = review.validate_structured_ai_results(
        (task,), (payload,), {"CFO-01", "CFO-03"}
    )
    assert allowed.valid_results
    assert allowed.valid_results[0].summary.candidate_item_id == "CFO-03"

    out_of_scope_direction = _payload()
    out_of_scope_direction["summary"] = {
        **out_of_scope_direction["summary"],
        "candidate_item_id": "CFO-05",
    }
    rejected = review.validate_structured_ai_results(
        (task,), (out_of_scope_direction,), {"CFO-01", "CFO-03", "CFO-05"}
    )
    assert rejected.valid_results == ()
    assert rejected.invalid_ids == ("AI-1",)


def test_ai_source_with_no_candidate_uses_own_text_and_still_cannot_borrow_text() -> None:
    review = _review()
    task = replace(
        _task(),
        summary_candidate_item_ids=(),
        account_path_candidate_item_ids=("CFO-01",),
        open_candidate_sources=("summary",),
    )

    own_text = review.validate_structured_ai_results(
        (task,), (_payload(),), {"CFO-01", "CFO-03"}
    )
    assert own_text.valid_results, own_text.invalid_ids
    result = own_text.valid_results[0]
    assert result.summary.quality.value == 45
    from cashflow_direct.ai_review import AISourceReview
    from cashflow_direct.decision_policy import EvidenceQuality

    summary_only = replace(
        result,
        account_path=AISourceReview("", EvidenceQuality.INVALID, "", (), False, ()),
        sources_independent=False,
    )
    assert review.recalculate_ai_evidence(summary_only).score == 45

    borrowed = _payload()
    borrowed["summary"] = {
        **borrowed["summary"],
        "basis_text": "合同负债_销售",
    }
    rejected = review.validate_structured_ai_results(
        (task,), (borrowed,), {"CFO-01", "CFO-03"}
    )
    assert rejected.valid_results == ()
    assert rejected.invalid_ids == ("AI-1",)


def test_legacy_serial_second_round_is_not_accepted_as_classification_ai() -> None:
    review = _review()
    task = replace(_task(), context=_task().context + "；串行第二次复核")
    payload = _payload()
    payload["review_round"] = "second"
    payload["prior_result_difference"] = "提供了新的说明"

    validation = review.validate_structured_ai_results(
        (task,), (payload,), {"CFO-01", "CFO-03"}
    )

    assert validation.valid_results == ()
    assert validation.invalid_ids == ("AI-1",)


def test_two_source_disagreement_is_preserved_for_system_routing() -> None:
    review = _review()
    payload = _payload()
    payload["account_path"] = {
        **payload["account_path"],
        "candidate_item_id": "CFO-03",
        "conflict": True,
    }

    validation = review.validate_structured_ai_results(
        (_task(),), (payload,), {"CFO-01", "CFO-03"}
    )

    assert validation.status == "AI 已完成"
    result = validation.valid_results[0]
    assert result.summary.candidate_item_id == "CFO-01"
    assert result.account_path.candidate_item_id == "CFO-03"
    assert result.account_path.conflict is True
    assert review.recalculate_ai_evidence(result).score is None


def test_ordinary_ai_task_contains_only_the_two_original_business_sources() -> None:
    review = _review()
    component = CashflowComponent(
        component_id="CMP-2",
        voucher_key="V-2",
        summary="销售商品收到货款",
        cash_delta_cent=123_456,
        counterpart_accounts=("2202_合同负债_销售",),
        original_item_text="客户原项目名称",
        anomalies=("test_anomaly",),
    )
    decision = ClassificationDecision(
        component_id="CMP-2",
        system_item_id="CFO-01",
        system_item_name="销售商品、提供劳务收到的现金",
        normal_direction="inflow",
        matched_rule_id="TEST",
        reason="系统内部判断理由",
        evidence_level="strong",
        candidate_item_ids=("CFO-01", "CFO-03"),
    )

    task = review.build_ai_task(
        component,
        decision,
        (
            {
                "note_id": "NOTE-01",
                "内容": "销售合同收款规则",
                "涉及科目或词": ["合同负债"],
                "状态": "采用",
            },
            {
                "note_id": "NOTE-02",
                "内容": "不相关规则",
                "涉及科目或词": ["借款"],
                "状态": "采用",
            },
        ),
    )

    assert "摘要原文：销售商品收到货款" in task.context
    assert "完整对方科目路径：2202_合同负债_销售" in task.context
    assert "现金方向" not in task.context
    assert "候选项目" not in task.context
    assert "NOTE-01" not in task.context
    assert "NOTE-02" not in task.context
    assert "客户原项目名称" not in task.context
    assert "123456" not in task.context
    assert "系统内部判断理由" not in task.context
    assert task.original_item == ""


def test_direction_clue_is_never_exposed_to_classification_ai() -> None:
    review = _review()
    component = CashflowComponent(
        component_id="CMP-DIRECTION",
        voucher_key="V-DIRECTION",
        summary="退款",
        cash_delta_cent=100_000,
        counterpart_accounts=("应付账款_供应商退款",),
    )
    decision = ClassificationDecision(
        component_id=component.component_id,
        system_item_id="CFO-04",
        system_item_name="购买商品、接受劳务支付的现金",
        normal_direction="outflow",
        matched_rule_id="TEST",
        reason="方向不相容",
        evidence_level="medium",
        candidate_item_ids=("CFO-04",),
        direction_status="incompatible",
    )

    task = review.build_ai_task(component, decision)

    assert "现金方向" not in task.context


def test_ai_task_does_not_expose_a_refund_approval_route() -> None:
    review = _review()
    task = _task()
    payload = _payload()
    payload["direction_status"] = "incompatible"

    validation = review.validate_structured_ai_results(
        (task,), (payload,), {"CFO-01", "CFO-03"}
    )

    assert validation.status == "AI 已完成"
    assert "退款审批" not in task.context


def test_blind_followup_tasks_are_built_only_from_original_sources() -> None:
    review = _review()
    component = CashflowComponent(
        component_id="CMP-3",
        voucher_key="V-3",
        summary="支付设备尾款",
        cash_delta_cent=-100_000,
        counterpart_accounts=("应付账款_应付设备款",),
        original_item_text="购买商品、接受劳务支付的现金",
    )
    decision = ClassificationDecision(
        component_id="CMP-3",
        system_item_id="CFI-06",
        system_item_name="购建固定资产、无形资产和其他长期资产支付的现金",
        normal_direction="outflow",
        matched_rule_id="TEST",
        reason="已有首轮意见不得传给互盲复核",
        evidence_level="medium",
        candidate_item_ids=("CFI-06", "CFO-04"),
    )

    tasks = review.build_blind_ai_tasks(component, decision, ("A", "B"))

    assert len(tasks) == 2
    assert len({task.task_id for task in tasks}) == 2
    assert "独立复核A" in tasks[0].context
    assert "独立复核B" in tasks[1].context
    assert all("已有首轮意见不得传给互盲复核" not in task.context for task in tasks)
    assert all("支付设备尾款" in task.context for task in tasks)
    assert all("应付账款_应付设备款" in task.context for task in tasks)


def test_third_blind_review_uses_round_c_and_passes_validation() -> None:
    review = _review()
    component = CashflowComponent(
        component_id="CMP-1",
        voucher_key="V-1",
        summary="销售商品收到货款",
        cash_delta_cent=100_000,
        counterpart_accounts=("合同负债_销售",),
    )
    decision = ClassificationDecision(
        component_id="CMP-1",
        system_item_id="CFO-01",
        system_item_name="销售商品、提供劳务收到的现金",
        normal_direction="inflow",
        matched_rule_id="TEST",
        reason="系统理由",
        evidence_level="weak",
        candidate_item_ids=("CFO-01", "CFO-03"),
    )
    task = review.build_blind_ai_tasks(component, decision, ("C",))[0]
    payload = _payload()
    payload.update(
        {
            "task_id": task.task_id,
            "review_round": "C",
            "reviewer_id": "reviewer-c",
            "note_ids": [],
            "prior_result_difference": "独立第三次复核，未查看前两份结果",
        }
    )

    validation = review.validate_structured_ai_results(
        (task,), (payload,), {"CFO-01", "CFO-03"}
    )

    assert validation.status == "AI 已完成"
    assert validation.valid_results[0].review_round == "C"


def test_round_c_cannot_reuse_a_reviewer_imported_in_an_earlier_batch() -> None:
    review = _review()
    base = _task()
    tasks = tuple(
        replace(
            base,
            task_id=f"AI-{slot}",
            context=base.context + f"；独立复核{slot}：不得查看其他复核结果",
        )
        for slot in ("A", "B", "C")
    )

    def payload(slot: str, reviewer_id: str) -> dict[str, object]:
        item = _payload()
        item.update(
            {
                "task_id": f"AI-{slot}",
                "review_round": slot,
                "reviewer_id": reviewer_id,
                "prior_result_difference": "互盲复核，未查看其他结果",
            }
        )
        return item

    first_batch = review.validate_structured_ai_results(
        tasks,
        (payload("A", "reviewer-a"), payload("B", "reviewer-b")),
        {"CFO-01", "CFO-03"},
    )

    merged = review.merge_structured_ai_results(
        tasks,
        first_batch.valid_results,
        (payload("C", "reviewer-a"),),
        {"CFO-01", "CFO-03"},
    )

    assert merged.status == "AI 未完成"
    assert "AI-C" in merged.invalid_ids


def test_company_note_is_not_exposed_as_ordinary_ai_business_evidence() -> None:
    review = _review()
    decision = ClassificationDecision(
        component_id="CMP-SCOPE",
        system_item_id="CFO-05",
        system_item_name="支付其他与经营活动有关的现金",
        normal_direction="outflow",
        matched_rule_id="TEST",
        reason="测试候选",
        evidence_level="medium",
        candidate_item_ids=("CFO-05",),
    )
    note = {
        "note_id": "NOTE-01",
        "内容": "管理费用下的差旅费按管理活动处理",
        "适用完整路径": ["管理费用_差旅费"],
        "状态": "长期采用",
    }
    matching = CashflowComponent(
        "CMP-SCOPE",
        "V1",
        "支付差旅费",
        -10_000,
        ("管理费用_差旅费",),
    )
    other_parent = replace(
        matching,
        component_id="CMP-OTHER",
        counterpart_accounts=("合同履约成本_差旅费",),
    )

    assert "NOTE-01" not in review.build_ai_task(matching, decision, (note,)).context
    assert "NOTE-01" not in review.build_ai_task(
        other_parent, replace(decision, component_id="CMP-OTHER"), (note,)
    ).context


def test_disjoint_candidates_allow_business_conflict_reporting_and_diagnosis() -> None:
    review = _review()
    payload = _payload()
    payload["summary"] = {**payload["summary"], "conflict": False}
    payload["account_path"] = {
        **payload["account_path"],
        "candidate_item_id": "CFO-03",
        "conflict": False,
    }
    payload["sources_independent"] = False
    payload["business_conflict"] = True

    validation = review.validate_structured_ai_results(
        (_task(),), (payload,), {"CFO-01", "CFO-03"}
    )

    assert validation.status == "AI 已完成"
    assert validation.invalid_ids == ()
    assert len(validation.valid_results) == 1
    issues = review.explain_structured_ai_failure(
        _task(), payload, {"CFO-01", "CFO-03"}
    )
    assert not any(issue["field"] == "business_conflict" for issue in issues)

    # 业务冲突如实报告后仍不是有效票。
    decision = ClassificationDecision(
        component_id="CMP-1",
        system_item_id="CFO-01",
        system_item_name="销售商品、提供劳务收到的现金",
        normal_direction="inflow",
        matched_rule_id="TEST",
        reason="原空白低额",
        evidence_level="weak",
        original_item_state="blank",
        decision_action="ai_review",
        materiality_level="M1",
        ai_review_policy="blank_low_single",
        candidate_item_ids=("CFO-01", "CFO-03"),
    )
    resolved = review.resolve_structured_ai_results(
        (decision,), (_task(),), validation.valid_results,
        {"CFO-01": "销售商品、提供劳务收到的现金", "CFO-03": "收到其他与经营活动有关的现金"},
        {"CFO-01": "inflow", "CFO-03": "inflow"},
    )[0]
    assert resolved.decision_action != "automatic_fill"

    # 未标记任何冲突时，校验拒绝且诊断指出 business_conflict。
    bad = {**payload, "business_conflict": False}
    rejected = review.validate_structured_ai_results(
        (_task(),), (bad,), {"CFO-01", "CFO-03"}
    )
    assert rejected.invalid_ids == ("AI-1",)
    bad_issues = review.explain_structured_ai_failure(
        _task(), bad, {"CFO-01", "CFO-03"}
    )
    assert any(issue["field"] == "business_conflict" for issue in bad_issues)


def test_prior_result_difference_allows_empty_for_first_and_blind_rounds() -> None:
    review = _review()
    single = {**_payload(), "prior_result_difference": ""}
    first = review.validate_structured_ai_results(
        (_task(),), (single,), {"CFO-01", "CFO-03"}
    )
    assert first.status == "AI 已完成", first.invalid_ids

    tasks = tuple(
        replace(
            _task(),
            task_id=f"AI-{slot}",
            context=_task().context + f"；独立复核{slot}：不得查看另一复核结果",
        )
        for slot in ("A", "B")
    )
    blind_payloads = tuple(
        {
            **_payload(),
            "task_id": task.task_id,
            "review_round": slot,
            "reviewer_id": f"reviewer-{slot}",
            "prior_result_difference": "",
        }
        for task, slot in zip(tasks, ("A", "B"))
    )
    blind = review.validate_structured_ai_results(
        tasks, blind_payloads, {"CFO-01", "CFO-03"}
    )
    assert blind.status == "AI 已完成", blind.invalid_ids

    # 字段本身仍必填且必须为字符串。
    non_string = {**_payload(), "prior_result_difference": None}
    assert review.validate_structured_ai_results(
        (_task(),), (non_string,), {"CFO-01", "CFO-03"}
    ).invalid_ids == ("AI-1",)
