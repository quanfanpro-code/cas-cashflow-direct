from __future__ import annotations

import json
from pathlib import Path

import pytest

import cashflow_direct.pipeline as pipeline
from cashflow_direct.models import ClassificationDecision
from cashflow_direct.pipeline import (
    confirm_cash_scope,
    finalize_run,
    run_classification,
    run_preflight,
)
from tests.fixture_factory import (
    mark_dictionary_complete,
    write_ai_end_to_end_case,
    write_end_to_end_case,
)
from tests.test_pipeline import _complete_all_pending_ai

THRESHOLDS = ("1000000", "750000", "50000")


def _run_to_final(tmp_path: Path):
    source = write_ai_end_to_end_case(tmp_path)
    preflight = run_preflight(
        [source], THRESHOLDS, output_parent=tmp_path, statement_period_end="2026-12-31"
    )
    confirm_cash_scope(preflight.run_dir, preflight.recommended_cash_decisions)
    mark_dictionary_complete(preflight.run_dir)
    run_classification(preflight.run_dir)
    _complete_all_pending_ai(preflight.run_dir, tmp_path)
    final = finalize_run(preflight.run_dir)
    assert final.workbook_path.is_file()
    return preflight.run_dir, final


def test_定稿复用旧成品前核对真实复核记录期间与版本(tmp_path: Path) -> None:
    run_dir, first = _run_to_final(tmp_path)
    assert first.workbook_path.is_file()
    reused = finalize_run(run_dir)
    assert reused.workbook_path == first.workbook_path
    assert reused.overall_status == first.overall_status

    state_path = run_dir / "计算留痕数据" / "运行状态.json"
    original_bytes = state_path.read_bytes()
    base_state = json.loads(original_bytes.decode("utf-8-sig"))

    def run_with(mutator, pattern: str) -> None:
        tampered = json.loads(json.dumps(base_state, ensure_ascii=False))
        mutator(tampered)
        state_path.write_text(json.dumps(tampered, ensure_ascii=False), encoding="utf-8-sig")
        try:
            with pytest.raises(RuntimeError, match=pattern):
                finalize_run(run_dir)
        finally:
            state_path.write_bytes(original_bytes)

    def drop_valid_result(state):
        valid = state["structured_ai_validation"]["valid_results"]
        assert valid
        state["structured_ai_validation"]["valid_results"] = valid[1:]

    def drop_receipt(state):
        receipts = state.get("ai_task_receipts") or {}
        assert receipts, "真实完成的复核应有程序收件回执"
        receipts.pop(next(iter(receipts)))

    def mix_period(state):
        assert state.get("period_check") and state["period_check"].get("period_end")
        period_end = str(state["period_check"]["period_end"])
        outside = dict(state["entries"][0])
        outside["entry_id"] = "ENTRY-OUTSIDE-PERIOD"
        outside["voucher_date"] = f"{int(period_end[:4]) - 1}-06-01"
        state["entries"].append(outside)

    def old_version(state):
        state["versions"]["scoring"] = "旧错误评分版本"

    run_with(drop_valid_result, "复核|AI")
    run_with(drop_receipt, "复核|回执|AI")
    run_with(mix_period, "期间")
    run_with(old_version, "版本|新建运行目录")


def test_诊断底稿与人工决定出口不被当成最终可用(tmp_path: Path, monkeypatch) -> None:
    source, = write_end_to_end_case(tmp_path)
    preflight = run_preflight([source], THRESHOLDS, output_parent=tmp_path)
    confirm_cash_scope(preflight.run_dir, preflight.recommended_cash_decisions)
    mark_dictionary_complete(preflight.run_dir)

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
                        matched_rule_id="TEST",
                        reason="虚构待人工事项",
                        evidence_level="low",
                        resolved=False,
                        evidence_score=0,
                        decision_action="human_decision",
                        original_item_state="conflicts",
                        original_standard_item_id="CFO-03",
                        direction_status="compatible",
                    )
                )
            else:
                result.append(
                    ClassificationDecision(
                        component_id=comp.component_id,
                        system_item_id="CFO-03",
                        system_item_name="收到其他与经营活动有关的现金",
                        normal_direction="inflow",
                        matched_rule_id="TEST",
                        reason="虚构自动确定事项",
                        evidence_level="high",
                        resolved=True,
                        evidence_score=90,
                        decision_action="automatic_fill",
                        direction_status="compatible",
                    )
                )
        return tuple(result)

    def fake_route(_components, decisions, *_args, **_kwargs):
        from cashflow_direct.classification import ClassificationRoutingResult

        return ClassificationRoutingResult(tuple(decisions), (), ())

    monkeypatch.setattr(pipeline, "classify_all", fake_classify_all)
    monkeypatch.setattr(pipeline, "route_classification_decisions", fake_route)
    run_classification(preflight.run_dir)

    diagnostic = finalize_run(preflight.run_dir, diagnostic_only=True)
    assert "诊断" in diagnostic.overall_status
    assert diagnostic.overall_status != "最终可使用"
    assert diagnostic.workbook_path.is_file()

    normal = finalize_run(preflight.run_dir)
    assert normal.overall_status == "待完成人工确认"
    assert normal.overall_status != "最终可使用"
    assert normal.workbook_path.is_file()
    reused = finalize_run(preflight.run_dir)
    assert reused.overall_status == "待完成人工确认"
