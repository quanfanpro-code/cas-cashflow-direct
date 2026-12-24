from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

import cashflow_direct.pipeline as pipeline
from cashflow_direct.ai_review import (
    build_ai_task,
    recalculate_ai_evidence,
    resolve_structured_ai_results,
    validate_structured_ai_results,
    write_ai_tasks_jsonl,
)
from cashflow_direct.blank_original_fallback import apply_blank_original_fallback
from cashflow_direct.classification import route_classification_decisions
from cashflow_direct.models import (
    AITask,
    CashflowComponent,
    ClassificationDecision,
    MaterialityAmounts,
)
from cashflow_direct.pipeline import (
    confirm_cash_scope,
    finalize_run,
    run_classification,
    run_preflight,
)
from tests.fixture_factory import mark_dictionary_complete, write_end_to_end_case

THRESHOLDS = ("1000000", "750000", "50000")


def _task() -> AITask:
    return AITask(
        task_id="AI-TEST-1",
        component_id="CMP-TEST-1",
        context="摘要原文：虚构销售回款摘要；完整对方科目路径：虚构应收账款_客户甲",
        original_item="",
        system_item_id="CFO-01",
        rule_evidence="系统候选仅供复核",
        candidate_item_ids=("CFO-01", "CFO-03"),
        summary_candidate_item_ids=("CFO-01",),
        account_path_candidate_item_ids=("CFO-01", "CFO-03"),
    )


def _invalid_source() -> dict[str, object]:
    return {
        "candidate_item_id": "",
        "candidate_item_ids": [],
        "quality": "invalid",
        "basis_text": "",
        "classification_facts": [],
        "conflict": False,
    }


def _payload() -> dict[str, object]:
    return {
        "task_id": "AI-TEST-1",
        "component_id": "CMP-TEST-1",
        "summary": {
            "candidate_item_id": "CFO-01",
            "candidate_item_ids": ["CFO-01"],
            "quality": "strong",
            "basis_text": "虚构销售回款",
            "classification_facts": ["action:sale_collection"],
            "conflict": False,
        },
        "account_path": {
            "candidate_item_id": "CFO-01",
            "candidate_item_ids": ["CFO-01"],
            "quality": "strong",
            "basis_text": "虚构应收账款",
            "classification_facts": ["account:receivable"],
            "conflict": False,
        },
        "sources_independent": True,
        "business_conflict": False,
        "direction_status": "compatible",
        "reason": "核对两来源原文后判断",
        "alternative_item_ids": [],
        "note_ids": [],
        "review_round": "single",
        "reviewer_id": "虚构复核员",
        "model_id": "虚构模型",
        "reviewed_at": "2026-12-24T10:00:00+08:00",
        "prior_result_difference": "首轮复核",
    }


def test_写出任务附独立填写说明且上下文只含两来源(tmp_path: Path) -> None:
    component = CashflowComponent(
        component_id="CMP-W",
        voucher_key="V-W",
        summary="虚构设备采购付款",
        cash_delta_cent=-25000,
        counterpart_accounts=("2202_虚构应付设备款",),
        original_item_text="客户原项目绝密名称",
    )
    decision = ClassificationDecision(
        component_id="CMP-W",
        system_item_id="CFO-04",
        system_item_name="购买商品、接受劳务支付的现金",
        normal_direction="outflow",
        matched_rule_id="TEST",
        reason="系统偏好理由不得泄露",
        evidence_level="medium",
        evidence_score=45,
        candidate_item_ids=("CFO-07",),
        summary_candidate_item_ids=("CFO-07",),
        account_path_candidate_item_ids=("CFO-04", "CFO-07"),
    )
    task = build_ai_task(component, decision)
    path = tmp_path / "任务.jsonl"
    write_ai_tasks_jsonl(path, (task,))

    row = json.loads(path.read_text(encoding="utf-8-sig").strip())
    for key in (
        "original_item",
        "system_item_id",
        "rule_evidence",
        "candidate_item_ids",
        "summary_candidate_item_ids",
        "account_path_candidate_item_ids",
    ):
        assert key not in row
    assert row["context"] == task.context
    assert "现金方向" not in row["context"]
    assert "候选项目" not in row["context"]
    assert "客户原项目绝密名称" not in row["context"]

    guide = row.get("填写说明") or row.get("review_instructions")
    assert guide, "任务写出必须附独立填写说明"
    raw = json.dumps(guide, ensure_ascii=False)
    assert "流出" in raw or "outflow" in raw
    assert "缺证" in raw
    assert "客户原项目绝密名称" not in raw
    assert "系统偏好理由不得泄露" not in raw
    assert "25000" not in raw
    assert "system_item_id" not in raw
    assert "rule_evidence" not in raw

    summary_range = guide.get("摘要可用项目范围")
    path_range = guide.get("科目路径可用项目范围")
    assert summary_range is not None and path_range is not None
    summary_ids = [
        item if isinstance(item, str) else item["item_id"] for item in summary_range
    ]
    path_ids = [
        item if isinstance(item, str) else item["item_id"] for item in path_range
    ]
    assert summary_ids == ["CFO-07"]
    assert sorted(path_ids) == ["CFO-04", "CFO-07"]
    assert path_ids == sorted(path_ids)


def test_双无候选不放宽成同方向全体且双方缺证有合法出口() -> None:
    component = CashflowComponent(
        component_id="CMP-EMPTY",
        voucher_key="V-E",
        summary="虚构不明款项",
        cash_delta_cent=200_000,
        counterpart_accounts=("2241_虚构其他往来",),
    )
    decision = ClassificationDecision(
        component_id="CMP-EMPTY",
        system_item_id="",
        system_item_name="",
        normal_direction="net",
        matched_rule_id="NO-BUSINESS-CANDIDATE",
        reason="两来源均未识别",
        evidence_level="invalid",
        resolved=False,
        evidence_score=0,
        candidate_item_ids=(),
        summary_candidate_item_ids=(),
        account_path_candidate_item_ids=(),
        original_item_state="blank",
        summary_quality=0,
        account_path_quality=0,
        candidate_status="no_candidate",
    )
    materiality = MaterialityAmounts(
        overall_cent=1_000_000, performance_cent=500_000, trivial_cent=50_000
    )
    routing = route_classification_decisions(
        (component,), (decision,), materiality
    )
    assert len(routing.ai_tasks) == 1
    task = routing.ai_tasks[0]
    assert tuple(task.open_candidate_sources) == ("summary", "account_path")
    assert task.summary_candidate_item_ids and task.account_path_candidate_item_ids

    candidate = task.summary_candidate_item_ids[0]
    valid_ids = set(task.candidate_item_ids)
    summary_text = task.context.split("摘要原文：", 1)[1].split("；", 1)[0]
    path_text = task.context.split("完整对方科目路径：", 1)[1].split("；", 1)[0]
    strong_claim = {
        **_payload(),
        "task_id": task.task_id,
        "component_id": task.component_id,
        "summary": {
            "candidate_item_id": candidate,
            "candidate_item_ids": [candidate],
            "quality": "strong",
            "basis_text": summary_text,
            "classification_facts": ["action:虚构收款线索"],
            "conflict": False,
        },
        "account_path": {
            "candidate_item_id": candidate,
            "candidate_item_ids": [candidate],
            "quality": "strong",
            "basis_text": path_text,
            "classification_facts": ["account:虚构往来线索"],
            "conflict": False,
        },
        "sources_independent": True,
        "note_ids": [],
    }
    strong_validation = validate_structured_ai_results(
        (task,), (strong_claim,), valid_ids
    )
    assert strong_validation.valid_results, strong_validation.invalid_ids
    capped = recalculate_ai_evidence(strong_validation.valid_results[0])
    assert capped.score < 70

    payload = {
        **_payload(),
        "task_id": task.task_id,
        "component_id": task.component_id,
        "summary": _invalid_source(),
        "account_path": _invalid_source(),
        "sources_independent": False,
        "note_ids": [],
    }
    validation = validate_structured_ai_results((task,), (payload,), valid_ids)
    assert validation.valid_results, validation.invalid_ids
    assessment = recalculate_ai_evidence(validation.valid_results[0])
    assert assessment.score == 0
    assert assessment.independent_source_count == 0

    resolved = resolve_structured_ai_results(
        routing.decisions,
        (task,),
        validation.valid_results,
        {"CFO-01": "销售商品、提供劳务收到的现金", "CFO-03": "收到其他与经营活动有关的现金"},
        {"CFO-01": "inflow", "CFO-03": "inflow"},
    )
    assert resolved[0].evidence_score in {0, None}
    assert resolved[0].decision_action != "automatic_fill"


def test_路径不能借用摘要原文作依据且单方真实证据可用() -> None:
    payload = _payload()
    payload["account_path"] = {
        **payload["account_path"],
        "basis_text": "虚构销售回款",
    }
    borrowed = validate_structured_ai_results(
        (_task(),), (payload,), {"CFO-01", "CFO-03"}
    )
    assert borrowed.valid_results == ()
    assert borrowed.invalid_ids == ("AI-TEST-1",)

    single = _payload()
    single["account_path"] = _invalid_source()
    single["sources_independent"] = False
    validation = validate_structured_ai_results(
        (_task(),), (single,), {"CFO-01", "CFO-03"}
    )
    assert validation.valid_results, validation.invalid_ids
    assessment = recalculate_ai_evidence(validation.valid_results[0])
    assert assessment.independent_source_count == 1
    assert assessment.score == 45


def test_套话依据与通用事实不能取得双强分() -> None:
    labels = _payload()
    labels["summary"] = {
        **labels["summary"],
        "basis_text": "摘要原文",
        "classification_facts": ["cash_direction:inflow"],
    }
    labels["account_path"] = {
        **labels["account_path"],
        "basis_text": "完整对方科目路径",
        "classification_facts": ["符合规定"],
    }
    assert not validate_structured_ai_results(
        (_task(),), (labels,), {"CFO-01", "CFO-03"}
    ).valid_results

    generic_only = _payload()
    generic_only["summary"] = {
        **generic_only["summary"],
        "classification_facts": ["cash_direction:inflow"],
    }
    generic_only["account_path"] = {
        **generic_only["account_path"],
        "classification_facts": ["符合规定"],
    }
    result = validate_structured_ai_results(
        (_task(),), (generic_only,), {"CFO-01", "CFO-03"}
    )
    if result.valid_results:
        assert recalculate_ai_evidence(result.valid_results[0]).score not in {70, 90}
    else:
        assert result.invalid_ids == ("AI-TEST-1",)

    disguised = _payload()
    disguised["summary"] = {
        **disguised["summary"],
        "classification_facts": ["party:虚构客户", "cash_direction:inflow"],
    }
    disguised["account_path"] = {
        **disguised["account_path"],
        "classification_facts": ["party:虚构客户"],
    }
    result = validate_structured_ai_results(
        (_task(),), (disguised,), {"CFO-01", "CFO-03"}
    )
    if result.valid_results:
        assert recalculate_ai_evidence(result.valid_results[0]).score < 70
    else:
        assert result.invalid_ids == ("AI-TEST-1",)


def test_空泛原文依据的程序限分低于双强门槛() -> None:
    task = _task()
    task = replace(
        task,
        context="摘要原文：往来；完整对方科目路径：虚构应收账款",
    )
    payload = _payload()
    payload["summary"] = {
        **payload["summary"],
        "basis_text": "往来",
        "classification_facts": ["party:虚构客户"],
        "quality": "strong",
    }
    payload["account_path"] = {
        **payload["account_path"],
        "basis_text": "虚构应收账款",
        "classification_facts": ["account:receivable"],
        "quality": "strong",
    }
    validation = validate_structured_ai_results(
        (task,), (payload,), {"CFO-01", "CFO-03"}
    )
    assert validation.valid_results, validation.invalid_ids
    result = validation.valid_results[0]
    assert recalculate_ai_evidence(result).score < 70


def test_小额兜底保护税费附属与有效原项目且保留真实未识别出口() -> None:
    materiality = MaterialityAmounts(
        overall_cent=200_000, performance_cent=100_000, trivial_cent=10_000
    )
    ordered = ("CFO-03", "CFO-07")
    directions = {"CFO-03": "inflow", "CFO-07": "outflow"}
    base = ClassificationDecision(
        component_id="C-FB",
        system_item_id="",
        system_item_name="",
        normal_direction="net",
        matched_rule_id="NO-BUSINESS-CANDIDATE",
        reason="虚构低金额未识别",
        evidence_level="low",
        resolved=False,
        evidence_score=0,
        decision_action="human_decision",
        original_item_state="blank",
        candidate_status="no_candidate",
        direction_status="compatible",
    )
    comp = CashflowComponent("C-FB", "V-FB", "虚构杂项", -5000, ("2241_虚构往来",))

    protected = (
        replace(base, original_item_state="conflicts", original_standard_item_id="CFO-07"),
        replace(base, decision_action="confirm_cash_scope"),
    )
    for item in protected:
        assert apply_blank_original_fallback(
            comp, item, materiality, ordered, directions
        ) == item
    invalid_fb = apply_blank_original_fallback(
        comp,
        replace(base, decision_action="isolate_invalid_input", candidate_status="invalid_input"),
        materiality,
        ordered,
        directions,
    )
    assert invalid_fb.resolved is True
    assert invalid_fb.candidate_status == "invalid_input"

    restored = (
        replace(base, vat_base_missing=True),
        replace(base, company_rule_conflict=True),
        replace(base, net_item_facts_missing=True),
        replace(base, individual_tax_fact_missing=True),
    )
    for item in restored:
        result = apply_blank_original_fallback(comp, item, materiality, ordered, directions)
        assert result.resolved is True
        assert result.decision_source == "system_low_amount_fallback"

    resolved = apply_blank_original_fallback(
        comp, base, materiality, ordered, directions
    )
    assert resolved.resolved is True
    assert resolved.system_item_id == "CFO-07"
    assert resolved.decision_source == "system_low_amount_fallback"


def test_低额空白公司规则冲突兜底保留警告且不含必须人工决定() -> None:
    from cashflow_direct.classification import route_classification_decisions

    comp = CashflowComponent(
        "C-NOTE", "V-NOTE", "支付设备押金", -5_000, ("其他应付款_设备押金",)
    )
    decision = ClassificationDecision(
        component_id="C-NOTE",
        system_item_id="CFO-07",
        system_item_name="支付其他与经营活动有关的现金",
        normal_direction="outflow",
        matched_rule_id="TEST",
        reason="构造押金候选",
        evidence_level="strong",
        resolved=False,
        evidence_score=70,
        candidate_item_ids=("CFO-07",),
        original_item_state="blank",
        summary_quality=25,
        account_path_quality=45,
        candidate_status="available",
    )
    materiality = MaterialityAmounts(
        overall_cent=2_000_000, performance_cent=100_000, trivial_cent=1_000
    )
    notes = (
        {"note_id": "NOTE-A", "内容": "押金经营", "涉及科目或词": ["设备押金"], "建议处理": "CFO-07", "状态": "采用"},
        {"note_id": "NOTE-B", "内容": "押金投资", "涉及科目或词": ["设备押金"], "建议处理": "CFI-06", "状态": "采用"},
    )
    routed = route_classification_decisions((comp,), (decision,), materiality, company_notes=notes)
    result = apply_blank_original_fallback(
        comp, routed.decisions[0], materiality, ("CFO-03", "CFO-07"), {"CFO-03": "inflow", "CFO-07": "outflow"}
    )

    assert result.resolved is True
    assert result.company_rule_conflict is True
    assert "公司规则" in result.reason
    assert "必须人工决定" not in result.reason


def test_无AI任务时run_classification仍执行小额兜底(tmp_path: Path, monkeypatch) -> None:
    source, = write_end_to_end_case(tmp_path)
    preflight = run_preflight([source], THRESHOLDS, output_parent=tmp_path)
    confirm_cash_scope(preflight.run_dir, preflight.recommended_cash_decisions)
    mark_dictionary_complete(preflight.run_dir)

    state_path = preflight.run_dir / "计算留痕数据" / "运行状态.json"
    state = json.loads(state_path.read_text(encoding="utf-8-sig"))
    state["summary_semantics_completed"] = True
    state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8-sig")

    def fake_classify_all(components, *_args, **_kwargs):
        result = []
        for index, comp in enumerate(components):
            if index == 0:
                result.append(
                    ClassificationDecision(
                        component_id=comp.component_id,
                        system_item_id="CFO-03",
                        system_item_name="收到其他与经营活动有关的现金",
                        normal_direction="inflow",
                        matched_rule_id="NO-BUSINESS-CANDIDATE",
                        reason="虚构低金额未识别",
                        evidence_level="low",
                        resolved=False,
                        evidence_score=0,
                        decision_action="human_decision",
                        original_item_state="blank",
                        candidate_status="no_candidate",
                        summary_candidate_item_ids=("CFO-03",),
                        account_path_candidate_item_ids=(),
                    )
                )
            else:
                result.append(
                    ClassificationDecision(
                        component_id=comp.component_id,
                        system_item_id="CFO-07",
                        system_item_name="支付其他与经营活动有关的现金",
                        normal_direction="outflow",
                        matched_rule_id="TEST",
                        reason="虚构低金额有效原项目未决",
                        evidence_level="low",
                        resolved=False,
                        evidence_score=0,
                        decision_action="human_decision",
                        original_item_state="conflicts",
                        original_standard_item_id="CFO-07",
                        direction_status="compatible",
                    )
                )
        return tuple(result)

    def fake_route(_components, decisions, *_args, **_kwargs):
        from cashflow_direct.classification import ClassificationRoutingResult

        return ClassificationRoutingResult(tuple(decisions), (), ())

    monkeypatch.setattr(pipeline, "classify_all", fake_classify_all)
    monkeypatch.setattr(pipeline, "route_classification_decisions", fake_route)

    result = run_classification(preflight.run_dir)
    updated = json.loads(state_path.read_text(encoding="utf-8-sig"))
    by_action = {item["original_item_state"]: item for item in updated["decisions"]}
    assert by_action["blank"]["resolved"] is True
    assert by_action["blank"]["decision_source"] == "system_low_amount_fallback"
    assert by_action["conflicts"]["resolved"] is False
    assert result.status == "waiting_human"

    final = finalize_run(preflight.run_dir)
    assert final.overall_status == "待完成人工确认"
    human_final = finalize_run(preflight.run_dir)
    assert human_final.overall_status == "待完成人工确认"


def test_无实质业务事实不能取得双高分且真实证据仍可用() -> None:
    base = _payload()
    ok = validate_structured_ai_results((_task(),), (base,), {"CFO-01", "CFO-03"})
    assert ok.valid_results
    assert recalculate_ai_evidence(ok.valid_results[0]).score == 90

    variants = []
    two_sentences = _payload()
    two_sentences["summary"] = {**two_sentences["summary"], "classification_facts": ["窗外忽然传来一阵声响"]}
    two_sentences["account_path"] = {**two_sentences["account_path"], "classification_facts": ["今天阳光明媚适合外出"]}
    variants.append(two_sentences)

    relabelled = _payload()
    relabelled["summary"] = {**relabelled["summary"], "classification_facts": ["action:虚构客户甲"]}
    relabelled["account_path"] = {**relabelled["account_path"], "classification_facts": ["account:虚构客户甲"]}
    variants.append(relabelled)

    item_only = _payload()
    item_only["summary"] = {**item_only["summary"], "classification_facts": ["item:CFO-01"]}
    item_only["account_path"] = {**item_only["account_path"], "classification_facts": ["CFO-01"]}
    variants.append(item_only)

    score_only = _payload()
    score_only["summary"] = {**score_only["summary"], "classification_facts": ["score:90"]}
    score_only["account_path"] = {**score_only["account_path"], "classification_facts": ["复核分数90"]}
    variants.append(score_only)

    echo_basis = _payload()
    echo_basis["summary"] = {**echo_basis["summary"], "classification_facts": ["虚构销售回款"]}
    echo_basis["account_path"] = {**echo_basis["account_path"], "classification_facts": ["虚构应收账款"]}
    variants.append(echo_basis)

    for payload in variants:
        result = validate_structured_ai_results((_task(),), (payload,), {"CFO-01", "CFO-03"})
        assert (
            not result.valid_results
            or recalculate_ai_evidence(result.valid_results[0]).score < 70
        ), payload

    non_indep = _payload()
    non_indep["sources_independent"] = False
    non_indep["summary"] = {**non_indep["summary"], "classification_facts": ["action:虚构客户甲"]}
    non_indep["account_path"] = {**non_indep["account_path"], "classification_facts": ["account:虚构客户甲"]}
    merged = validate_structured_ai_results((_task(),), (non_indep,), {"CFO-01", "CFO-03"})
    assert merged.valid_results
    assessment = recalculate_ai_evidence(merged.valid_results[0])
    assert assessment.independent_source_count == 1
    assert assessment.score < 70


def test_标签不能放行无关句照抄原文或随机代号() -> None:
    variants = []
    tagged_talk = _payload()
    tagged_talk["summary"] = {**tagged_talk["summary"], "classification_facts": ["action:窗外忽然传来一阵声响"]}
    tagged_talk["account_path"] = {**tagged_talk["account_path"], "classification_facts": ["account:今天阳光明媚适合外出"]}
    variants.append(tagged_talk)

    random_tags = _payload()
    random_tags["summary"] = {**random_tags["summary"], "classification_facts": ["madeup_tag:虚构销售回款"]}
    random_tags["account_path"] = {**random_tags["account_path"], "classification_facts": ["random_label:虚构应收账款"]}
    variants.append(random_tags)

    tagged_echo = _payload()
    tagged_echo["summary"] = {**tagged_echo["summary"], "classification_facts": ["action:虚构销售回款"]}
    tagged_echo["account_path"] = {**tagged_echo["account_path"], "classification_facts": ["account:虚构应收账款"]}
    variants.append(tagged_echo)

    random_codes = _payload()
    random_codes["summary"] = {**random_codes["summary"], "classification_facts": ["action:zzq_nonexistent_code"]}
    random_codes["account_path"] = {**random_codes["account_path"], "classification_facts": ["account:random_xyz_123"]}
    variants.append(random_codes)

    for payload in variants:
        result = validate_structured_ai_results((_task(),), (payload,), {"CFO-01", "CFO-03"})
        assert (
            not result.valid_results
            or recalculate_ai_evidence(result.valid_results[0]).score < 70
        ), payload


def test_留痕来源质量与重算结果一致() -> None:
    from dataclasses import replace as dc_replace

    from cashflow_direct.ai_review import _apply_ai_outcome
    from cashflow_direct.decision_policy import DecisionAction, EvidenceQuality

    base = validate_structured_ai_results((_task(),), (_payload(),), {"CFO-01", "CFO-03"})
    assert base.valid_results
    result = base.valid_results[0]
    partial = dc_replace(
        result,
        summary=dc_replace(result.summary, classification_facts=("符合规定",)),
        sources_independent=False,
    )
    assessment = recalculate_ai_evidence(partial)
    decision = ClassificationDecision(
        component_id="CMP-TEST-1",
        system_item_id="CFO-01",
        system_item_name="销售商品、提供劳务收到的现金",
        normal_direction="inflow",
        matched_rule_id="TEST",
        reason="虚构测试",
        evidence_level="medium",
        evidence_score=45,
        original_standard_item_id="CFO-01",
        original_item_state="blank",
    )
    applied = _apply_ai_outcome(
        decision,
        action=DecisionAction.AUTOMATIC_KEEP,
        candidate_id="CFO-01",
        score=assessment.score,
        selected_result=partial,
        selected_assessment=assessment,
        item_names={"CFO-01": "销售商品、提供劳务收到的现金"},
        item_directions={"CFO-01": "inflow"},
        decision_source="ai_review",
        review_policy="test",
    )
    assert assessment.score == 45
    assert applied.evidence_score == assessment.score
    assert applied.summary_quality == EvidenceQuality.INVALID.value
    assert applied.account_path_quality == 45
    assert "summary" not in applied.evidence_sources
