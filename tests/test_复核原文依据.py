from __future__ import annotations

from dataclasses import replace

import pytest

from cashflow_direct.ai_review import (
    _CONTROLLED_FACT_TAGS,
    _is_known_business_code,
    _substantive_facts,
    build_ai_review_instructions,
    recalculate_ai_evidence,
    validate_structured_ai_results,
)
from cashflow_direct.models import AITask
from cashflow_direct.rule_registry import DICTIONARY_MATCHING_ENV


def _equipment_task(open_sources: tuple[str, ...]) -> AITask:
    summary_ids = () if open_sources == ("summary", "account_path") else ("CFI-06",)
    return AITask(
        task_id=f"AI-EQ-{len(open_sources)}-{bool(summary_ids)}",
        component_id="CMP-EQ",
        context="摘要原文：支付本月设备采购定金；完整对方科目路径：在建工程_生产线_设备款",
        original_item="",
        system_item_id="CFI-06",
        rule_evidence="系统候选仅供复核",
        candidate_item_ids=("CFI-06",),
        summary_candidate_item_ids=summary_ids,
        account_path_candidate_item_ids=summary_ids,
        cash_direction="outflow",
        open_candidate_sources=open_sources,
    )


def _equipment_payload(task: AITask) -> dict[str, object]:
    return {
        "task_id": task.task_id,
        "component_id": task.component_id,
        "summary": {
            "candidate_item_id": "CFI-06",
            "candidate_item_ids": ["CFI-06"],
            "quality": "medium",
            "basis_text": "支付本月设备采购定金",
            "classification_facts": ["summary:采购设备定金"],
            "conflict": False,
        },
        "account_path": {
            "candidate_item_id": "CFI-06",
            "candidate_item_ids": ["CFI-06"],
            "quality": "strong",
            "basis_text": "在建工程_生产线_设备款",
            "classification_facts": ["account:生产线"],
            "conflict": False,
        },
        "sources_independent": True,
        "business_conflict": False,
        "direction_status": "compatible",
        "reason": "摘要与科目路径各自支持购建设备付款",
        "alternative_item_ids": [],
        "note_ids": [],
        "review_round": "single",
        "reviewer_id": "reviewer-origin",
        "model_id": "model-origin",
        "reviewed_at": "2026-12-26T10:00:00+08:00",
        "prior_result_difference": "首轮复核",
    }


def test_填写说明指定优先受控标签并禁止自造标签() -> None:
    task = _equipment_task(("summary", "account_path"))
    instructions = build_ai_review_instructions(task)
    text = "\n".join(instructions["返回填写约束"])
    assert "summary:原文支持的具体摘要事实" in text
    assert "account:原文支持的具体科目事实" in text
    assert "禁止自造标签" in text
    assert "已支持的其他标签" in text
    assert "维度:具体业务内容" not in text
    assert "采购标的" not in text and "资产类别" not in text
    assert {"summary", "account"}.issubset(_CONTROLLED_FACT_TAGS)


def test_开放来源多处重合事实不因候选开放而限分且两独立来源保持() -> None:
    non_open_task = _equipment_task(())
    open_task = _equipment_task(("summary", "account_path"))
    non_open_valid = validate_structured_ai_results(
        (non_open_task,), (_equipment_payload(non_open_task),), {"CFI-06"}
    )
    open_valid = validate_structured_ai_results(
        (open_task,), (_equipment_payload(open_task),), {"CFI-06"}
    )
    assert non_open_valid.valid_results, non_open_valid.invalid_ids
    assert open_valid.valid_results, open_valid.invalid_ids

    non_open_score = recalculate_ai_evidence(non_open_valid.valid_results[0])
    open_assessment = recalculate_ai_evidence(open_valid.valid_results[0])
    assert open_assessment.score == 70 == non_open_score.score
    assert open_assessment.candidate_item_id == "CFI-06"
    assert open_assessment.independent_source_count == 2
    assert open_assessment.sources_independent is True
    strict_open = recalculate_ai_evidence(open_valid.valid_results[0], strict_open=True)
    assert strict_open.score == 70 and strict_open.independent_source_count == 2

    assert _substantive_facts(
        ["summary:采购设备定金"], "支付本月设备采购定金", ("CFI-06",), open_source=True
    ) == _substantive_facts(
        ["summary:采购设备定金"], "支付本月设备采购定金", ("CFI-06",), open_source=False
    )


def test_单一虚构词重合在开放来源仍不取得强证据() -> None:
    assert _substantive_facts(
        ["action:虚构收款线索"], "虚构不明款项", ("CFI-06",), open_source=True
    ) == ()

    task = replace(
        _equipment_task(("summary", "account_path")),
        context="摘要原文：虚构不明款项；完整对方科目路径：2241_虚构其他往来",
        system_item_id="CFO-03",
        candidate_item_ids=("CFO-03",),
        summary_candidate_item_ids=(),
        account_path_candidate_item_ids=(),
        cash_direction="inflow",
    )
    payload = _equipment_payload(task)
    payload["summary"] = {
        "candidate_item_id": "CFO-03",
        "candidate_item_ids": ["CFO-03"],
        "quality": "strong",
        "basis_text": "虚构不明款项",
        "classification_facts": ["action:虚构收款线索"],
        "conflict": False,
    }
    payload["account_path"] = {
        "candidate_item_id": "CFO-03",
        "candidate_item_ids": ["CFO-03"],
        "quality": "strong",
        "basis_text": "2241_虚构其他往来",
        "classification_facts": ["account:虚构往来线索"],
        "conflict": False,
    }
    validation = validate_structured_ai_results((task,), (payload,), {"CFO-03"})
    assert validation.valid_results, validation.invalid_ids
    assessment = recalculate_ai_evidence(validation.valid_results[0])
    assert assessment.score is None or assessment.score < 70


def test_相同事实不冒充独立来源且不同事实按原算法相加() -> None:
    task = _equipment_task(("summary", "account_path"))
    valid = validate_structured_ai_results((task,), (_equipment_payload(task),), {"CFI-06"})
    result = valid.valid_results[0]
    same_facts = replace(
        result,
        sources_independent=False,
        account_path=replace(
            result.account_path,
            basis_text="支付本月设备采购定金",
            classification_facts=result.summary.classification_facts,
        ),
    )
    assessment = recalculate_ai_evidence(same_facts)
    assert assessment.independent_source_count == 1 and assessment.score == 45
    with pytest.raises(ValueError):
        recalculate_ai_evidence(replace(same_facts, sources_independent=True))


@pytest.mark.parametrize("switch_value", ["1", "0"])
def test_旧销售回款与合同负债英文码两模式兼容且未知码无效(
    monkeypatch: pytest.MonkeyPatch, switch_value: str
) -> None:
    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, switch_value)
    assert _is_known_business_code("sale_collection")
    assert _is_known_business_code("contract_liability")
    assert not _is_known_business_code("unheard_business_code")

    assert _substantive_facts(
        ["action:sale_collection"], "销售商品收到货款", ("CFO-01",)
    )
    assert _substantive_facts(
        ["account:contract_liability"], "合同负债", ("CFO-01",)
    )
    assert _substantive_facts(
        ["action:sale_collection"], "客户汇款到账", ("CFO-03",), open_source=True
    )
    assert _substantive_facts(
        ["account:contract_liability"], "预收客户设备款", ("CFO-03",)
    )
    assert _substantive_facts(
        ["action:unheard_business_code"], "销售商品收到货款", ("CFO-01",)
    ) == ()


@pytest.mark.parametrize("switch_value", ["1", "0"])
def test_两模式原有合法英文码双来源与相同真实转述正常(
    monkeypatch: pytest.MonkeyPatch, switch_value: str
) -> None:
    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, switch_value)
    task = AITask(
        task_id="AI-SALE-CODES",
        component_id="CMP-SALE-CODES",
        context="摘要原文：销售商品收到货款；完整对方科目路径：合同负债_销售",
        original_item="",
        system_item_id="CFO-01",
        rule_evidence="系统候选仅供复核",
        candidate_item_ids=("CFO-01",),
        summary_candidate_item_ids=("CFO-01",),
        account_path_candidate_item_ids=("CFO-01",),
        cash_direction="inflow",
    )
    payload = {
        "task_id": task.task_id,
        "component_id": task.component_id,
        "summary": {
            "candidate_item_id": "CFO-01",
            "candidate_item_ids": ["CFO-01"],
            "quality": "strong",
            "basis_text": "销售商品收到货款",
            "classification_facts": ["action:sale_collection"],
            "conflict": False,
        },
        "account_path": {
            "candidate_item_id": "CFO-01",
            "candidate_item_ids": ["CFO-01"],
            "quality": "strong",
            "basis_text": "合同负债_销售",
            "classification_facts": ["account:contract_liability"],
            "conflict": False,
        },
        "sources_independent": True,
        "business_conflict": False,
        "direction_status": "compatible",
        "reason": "摘要销售收款与路径合同负债分别支持",
        "alternative_item_ids": [],
        "note_ids": [],
        "review_round": "single",
        "reviewer_id": "reviewer-origin",
        "model_id": "model-origin",
        "reviewed_at": "2026-12-26T10:00:00+08:00",
        "prior_result_difference": "首轮复核",
    }
    validation = validate_structured_ai_results((task,), (payload,), {"CFO-01"})
    assert validation.valid_results, validation.invalid_ids
    evidence = recalculate_ai_evidence(validation.valid_results[0])
    assert evidence.score == 90 and evidence.independent_source_count == 2

    for paraphrase in ("summary:采购设备定金", "summary:设备采购定金"):
        assert _substantive_facts(
            [paraphrase], "支付本月设备采购定金", ("CFI-06",), open_source=True
        ) == _substantive_facts(
            [paraphrase], "支付本月设备采购定金", ("CFI-06",), open_source=False
        )


def test_旧码不读取fact_code_support键(monkeypatch: pytest.MonkeyPatch) -> None:
    from cashflow_direct.ai_review import _AI_RULES

    monkeypatch.delitem(_AI_RULES.summary_semantics, "fact_code_support", raising=False)
    assert _substantive_facts(
        ["action:sale_collection"], "销售商品收到货款", ("CFO-01",)
    )
    task = _equipment_task(("summary", "account_path"))
    validation = validate_structured_ai_results((task,), (_equipment_payload(task),), {"CFI-06"})
    assert validation.valid_results, validation.invalid_ids
    assert recalculate_ai_evidence(validation.valid_results[0]).score == 70


@pytest.mark.parametrize("switch_value", ["1", "0"])
def test_开放真实设备定金事实两种匹配开关下均为70分(
    monkeypatch: pytest.MonkeyPatch, switch_value: str
) -> None:
    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, switch_value)
    task = _equipment_task(("summary", "account_path"))
    validation = validate_structured_ai_results((task,), (_equipment_payload(task),), {"CFI-06"})
    assert validation.valid_results, validation.invalid_ids
    assert recalculate_ai_evidence(validation.valid_results[0]).score == 70
