from __future__ import annotations

import copy
import json
from dataclasses import replace
from pathlib import Path

import pytest
from openpyxl import Workbook

from cashflow_direct.account_dictionary import (
    AccountDictionary,
    analyze_account_path,
    load_account_semantic_rules,
    merge_account_agent_concepts,
)
from cashflow_direct.ai_review import (
    recalculate_ai_evidence,
    validate_structured_ai_results,
)
from cashflow_direct.classification import classify_component, load_rule_pack
from cashflow_direct.models import CashflowComponent
from cashflow_direct.pipeline import (
    confirm_cash_scope,
    import_dictionary_results,
    import_summary_results,
    run_classification,
    run_preflight,
)
from cashflow_direct.rule_registry import (
    DICTIONARY_MATCHING_ENV,
    dictionary_matching_enabled,
    load_rule_registry,
)
from cashflow_direct.summary_semantics import (
    analyze_summary,
    build_summary_agent_task,
    load_summary_rules,
    merge_summary_agent_slots,
)
from cashflow_direct.versions import current_versions


ROOT = Path(__file__).resolve().parents[1]
INFLOW = ("CFO-01", "销售商品收到货款", ("主营业务收入_销售商品",))
OUTFLOW = ("CFO-04", "支付原料采购货款", ("应付账款_材料款",))


def _strip_keyword_lists_from_summary_rules(rules: dict[str, object]) -> dict[str, object]:
    stripped = copy.deepcopy(rules)
    for entries in stripped["lexicons"].values():
        for entry in entries:
            entry.pop("terms", None)
    stripped["anchored_cash_actions"] = []
    stripped["action_conditioned_object_overrides"] = []
    stripped["unexplained_business_patterns"] = []
    stripped["agent_trigger_patterns"] = []
    return stripped


def _strip_keyword_lists_from_account_rules(rules):
    concepts = tuple(
        {key: value for key, value in item.items() if key != "terms"}
        for item in rules.concepts
    )
    inheritance = tuple(
        {key: value for key, value in item.items() if key != "terms"}
        for item in rules.inheritance_rules
    )
    return replace(rules, concepts=concepts, inheritance_rules=inheritance)


def _summary_answer(summary: str, slot_values: list[tuple[str, str, str]]) -> dict[str, object]:
    spans = []
    for slot, value, text in slot_values:
        start = summary.index(text)
        spans.append(
            {
                "slot": slot,
                "value": value,
                "text": text,
                "start": start,
                "end": start + len(text),
            }
        )
    return {"outcome": "resolved", "spans": spans}


def test_switch_defaults_to_enabled_and_explicit_values_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(DICTIONARY_MATCHING_ENV, raising=False)
    assert dictionary_matching_enabled() is True
    for raw in ("0", "off", "false", "OFF", " disabled "):
        monkeypatch.setenv(DICTIONARY_MATCHING_ENV, raw)
        assert dictionary_matching_enabled() is False
    for raw in ("1", "on", "true", ""):
        monkeypatch.setenv(DICTIONARY_MATCHING_ENV, raw)
        assert dictionary_matching_enabled() is True
    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "maybe")
    with pytest.raises(ValueError, match=DICTIONARY_MATCHING_ENV):
        dictionary_matching_enabled()


def test_two_rule_files_separate_matching_layer_from_concepts_and_combinations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(DICTIONARY_MATCHING_ENV, raising=False)
    summary_on = load_summary_rules(ROOT)
    account_on = load_account_semantic_rules(ROOT)
    registry_on = load_rule_registry(ROOT)
    versions_on = current_versions(ROOT)

    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "off")
    summary_off = load_summary_rules(ROOT)
    account_off = load_account_semantic_rules(ROOT)
    registry_off = load_rule_registry(ROOT)
    versions_off = current_versions(ROOT)

    assert summary_off["keyword_matching_enabled"] is False
    assert summary_off["candidate_rules"] == summary_on["candidate_rules"]
    assert summary_off["quality_rules"] == summary_on["quality_rules"]
    for section, entries in summary_on["lexicons"].items():
        assert [
            (item["slot"], item["value"]) for item in summary_off["lexicons"][section]
        ] == [(item["slot"], item["value"]) for item in entries]
        assert summary_off["lexicons"][section][0].get("terms") == entries[0].get("terms")

    assert account_off.keyword_matching is True
    assert account_off.allowed_concepts == account_on.allowed_concepts
    assert account_off.path_rules == account_on.path_rules
    assert [item.get("terms") for item in account_off.concepts] == [
        item.get("terms") for item in account_on.concepts
    ]

    assert registry_off.statement_policy == registry_on.statement_policy
    assert registry_off.field_semantics == registry_on.field_semantics
    assert registry_off.evidence_policy == registry_on.evidence_policy
    assert registry_off.special_policy == registry_on.special_policy
    assert registry_on.fingerprint != registry_off.fingerprint
    assert versions_on["rule_center"] == registry_on.fingerprint
    assert versions_off["rule_center"] == registry_off.fingerprint
    assert versions_on != versions_off
    assert versions_off["dictionary_matching"] != versions_on["dictionary_matching"]


def test_optional_keyword_lists_missing_from_rules_still_runs_in_both_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    references_copy = tmp_path / "skill" / "references"
    shutil.copytree(ROOT / "references", references_copy)
    for filename, sections in (
        ("摘要语义规则.json", "lexicons"),
        ("科目语义词典.json", "concepts"),
    ):
        path = references_copy / filename
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        if sections == "lexicons":
            for entries in payload["lexicons"].values():
                for entry in entries:
                    entry.pop("terms", None)
        else:
            for entry in payload["concepts"]:
                entry.pop("terms", None)
            for entry in payload.get("inheritance_rules", ()):
                entry.pop("terms", None)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    monkeypatch.delenv(DICTIONARY_MATCHING_ENV, raising=False)
    assert load_summary_rules(tmp_path / "skill")
    assert load_account_semantic_rules(tmp_path / "skill")

    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "0")
    summary_rules = load_summary_rules(tmp_path / "skill")
    account_rules = load_account_semantic_rules(tmp_path / "skill")
    result = analyze_summary("支付货款", summary_rules)
    task = build_summary_agent_task(result)
    assert task is not None
    assert task["summary"] == "支付货款"
    merged = merge_summary_agent_slots(
        result,
        _summary_answer(
            "支付货款",
            [("cash_action", "outflow", "支付"), ("business_object", "trade_goods", "货款")],
        ),
        summary_rules,
    )
    assert merged.status == "agent_complete"
    assert "CFO-04" in merged.candidate_item_ids
    assert merged.quality.value > 0

    path = analyze_account_path("原材料_钢材", account_rules)
    assert path.unresolved_slots
    account_task = merge_account_agent_concepts(
        path,
        {
            "node_concepts": [
                {
                    "level_index": 0,
                    "node_text": "原材料",
                    "source_text": "原材料",
                    "concept": "inventory_acquisition_parent",
                },
                {
                    "level_index": 1,
                    "node_text": "钢材",
                    "source_text": "钢材",
                    "concept": "purchase_inventory",
                },
            ],
            "relations": [],
        },
        account_rules,
    )
    assert "CFO-04" in (
        account_task.candidate_item_ids + account_task.outflow_candidate_item_ids
    )


def test_disabled_summary_agent_merge_uses_combination_rules_not_keywords(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(DICTIONARY_MATCHING_ENV, raising=False)
    enabled = analyze_summary("支付货款", load_summary_rules(ROOT))
    assert enabled.candidate_item_ids == ("CFO-04",)

    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "0")
    rules_off = load_summary_rules(ROOT)
    bare = analyze_summary("支付货款", rules_off)
    assert bare.status == "needs_agent"
    assert bare.candidate_item_ids == ()
    assert bare.quality.value == 0
    task = build_summary_agent_task(bare)
    assert task is not None
    assert task["summary"] == "支付货款"
    assert "cash_action" in task["allowed_slots"]
    assert "trade_goods" in task["instruction"]
    assert "outflow" in task["instruction"]

    no_keyword_rules = _strip_keyword_lists_from_summary_rules(rules_off)
    merged = merge_summary_agent_slots(
        bare,
        _summary_answer(
            "支付货款",
            [("cash_action", "outflow", "支付"), ("business_object", "trade_goods", "货款")],
        ),
        no_keyword_rules,
    )
    assert merged.status == "agent_complete"
    assert merged.candidate_item_ids == enabled.candidate_item_ids == ("CFO-04",)
    assert merged.quality == enabled.quality
    assert all(span.source == "agent" for span in merged.spans if span.slot in {"cash_action", "business_object"})

    with pytest.raises(ValueError, match="枚举值"):
        merge_summary_agent_slots(
            bare,
            _summary_answer("支付货款", [("business_object", "not_a_concept", "货款")]),
            no_keyword_rules,
        )
    with pytest.raises(ValueError, match="不得返回"):
        merge_summary_agent_slots(
            bare,
            {
                **_summary_answer("支付货款", [("business_object", "trade_goods", "货款")]),
                "item_id": "CFO-04",
            },
            no_keyword_rules,
        )
    insufficient = merge_summary_agent_slots(
        bare,
        {"outcome": "source_insufficient", "spans": []},
        no_keyword_rules,
    )
    assert insufficient.status == "agent_insufficient"
    assert insufficient.candidate_item_ids == ()
    assert insufficient.quality.value == 0


def test_disabled_account_agent_concepts_form_candidates_without_terms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(DICTIONARY_MATCHING_ENV, raising=False)
    enabled_rules = load_account_semantic_rules(ROOT)
    enabled = analyze_account_path("原材料_钢材", enabled_rules)
    assert enabled.outflow_candidate_item_ids == ("CFO-04",)

    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "0")
    loaded = load_account_semantic_rules(ROOT)
    assert loaded.keyword_matching is True
    auto = analyze_account_path("原材料_钢材", loaded)
    assert auto.outflow_candidate_item_ids == enabled.outflow_candidate_item_ids == ("CFO-04",)

    bare_no_terms = _strip_keyword_lists_from_account_rules(loaded)
    bare = analyze_account_path("原材料_钢材", bare_no_terms)
    assert not bare.concepts
    assert bare.candidate_item_ids == () and bare.outflow_candidate_item_ids == ()
    assert {slot.level_index for slot in bare.unresolved_slots} == {0, 1}
    assert bare.unresolved_slots[0].allowed_concepts == loaded.allowed_concepts
    merged = merge_account_agent_concepts(
        bare,
        {
            "node_concepts": [
                {
                    "level_index": item.level_index,
                    "node_text": item.node_text,
                    "source_text": item.source_text,
                    "concept": item.concept,
                }
                for item in enabled.concepts
            ],
            "relations": [],
        },
        bare_no_terms,
    )
    assert merged.outflow_candidate_item_ids == enabled.outflow_candidate_item_ids == ("CFO-04",)
    assert merged.quality == enabled.quality


def test_versions_block_cross_mode_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(DICTIONARY_MATCHING_ENV, raising=False)
    source = tmp_path / "resume.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "序时账"
    ws.append(["日期", "凭证号", "摘要", "科目", "借方", "贷方"])
    ws.append(["2026-01-01", "记-1", "支付货款", "1002 银行存款", None, 80])
    ws.append(["2026-01-01", "记-1", "支付货款", "原材料_钢材", 80, None])
    bal = wb.create_sheet("现金余额资料")
    bal.append(["项目", "金额"])
    bal.append(["期初现金及现金等价物余额", 1000])
    bal.append(["期末现金及现金等价物余额", 920])
    bal.append(["汇率变动对现金及现金等价物的影响", 0])
    wb.save(source)
    wb.close()

    preflight = run_preflight([source], ("10000", "500", "50"), tmp_path)
    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "0")
    with pytest.raises(RuntimeError, match="新建运行目录"):
        confirm_cash_scope(preflight.run_dir, preflight.recommended_cash_decisions)


def _write_payment_workbook(root: Path, summary: str) -> Path:
    path = root / f"{summary}-input.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "序时账"
    ws.append(["日期", "凭证号", "摘要", "科目", "借方", "贷方"])
    ws.append(["2026-01-01", "记-1", summary, "1002 银行存款", None, 80])
    ws.append(["2026-01-01", "记-1", summary, "库存商品_钒钛合金", 80, None])
    bal = wb.create_sheet("现金余额资料")
    bal.append(["项目", "金额"])
    bal.append(["期初现金及现金等价物余额", 1000])
    bal.append(["期末现金及现金等价物余额", 920])
    bal.append(["汇率变动对现金及现金等价物的影响", 0])
    wb.save(path)
    wb.close()
    return path


def test_disabled_real_pipeline_agent_supplements_and_source_insufficient_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "0")
    source = _write_payment_workbook(tmp_path, "支付货款")
    preflight = run_preflight([source], ("10000", "500", "50"), tmp_path)
    confirm_cash_scope(preflight.run_dir, preflight.recommended_cash_decisions)

    first = run_classification(preflight.run_dir)
    assert first.status == "待科目语义确认"
    state_path = preflight.run_dir / "计算留痕数据" / "运行状态.json"
    state = json.loads(state_path.read_text(encoding="utf-8-sig"))
    assert "classification_summary" not in state
    account_tasks = state["account_dictionary"]["tasks"]
    assert account_tasks
    acc_answers = [
        {
            "task_id": task["task_id"],
            "account": task["account"],
            "node_concepts": [
                {
                    "level_index": slot["level_index"],
                    "node_text": slot["node_text"],
                    "source_text": slot["node_text"],
                    "concept": "purchase_inventory",
                }
                for slot in task["unresolved_slots"]
            ],
            "relations": [],
        }
        for task in account_tasks
    ]
    acc_path = tmp_path / "acc-answers.jsonl"
    acc_path.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in acc_answers),
        encoding="utf-8",
    )
    imported_acc = import_dictionary_results(preflight.run_dir, acc_path)
    assert imported_acc["status"] == "科目语义已导入", imported_acc

    second = run_classification(preflight.run_dir)
    assert second.status == "待摘要语义确认", second
    state = json.loads(state_path.read_text(encoding="utf-8-sig"))
    assert "classification_summary" not in state
    summary_tasks = state["summary_semantics"]["tasks"]
    assert any(task["summary"] == "支付货款" for task in summary_tasks)
    assert not any(
        item.get("decision_source") == "system_low_amount_fallback"
        for item in state.get("decisions", ())
    )

    sum_answers = []
    for task in summary_tasks:
        row = {"task_id": task["task_id"], "summary": task["summary"]}
        if task["summary"] == "支付货款":
            row.update(
                _summary_answer(
                    "支付货款",
                    [
                        ("cash_action", "outflow", "支付"),
                        ("business_object", "trade_goods", "货款"),
                    ],
                )
            )
        else:
            row.update({"outcome": "source_insufficient", "spans": []})
        sum_answers.append(row)
    sum_path = tmp_path / "sum-answers.jsonl"
    sum_path.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in sum_answers),
        encoding="utf-8",
    )
    imported_sum = import_summary_results(preflight.run_dir, sum_path)
    assert imported_sum["status"] == "摘要语义已导入", imported_sum

    completed = run_classification(preflight.run_dir)
    assert completed.status != "待摘要语义确认"
    state = json.loads(state_path.read_text(encoding="utf-8-sig"))
    paid = next(
        item for item in state["decisions"]
        if "支付货款" in item.get("reason", "") or item["candidate_status"] == "available"
    )
    assert paid["candidate_status"] == "available"
    assert "CFO-04" in (paid["candidate_item_ids"] or [paid["system_item_id"]])
    assert paid["summary_quality"] > 0
    assert paid["decision_source"] != "system_low_amount_fallback"
    summary_records = {
        item["summary"]: item for item in state["summary_semantics"]["results"]
    }
    assert summary_records["支付货款"]["status"] == "agent_complete"

    # 第二条独立运行：模型对摘要明确返回原文信息不足，必须形成合法终态且不在下一轮重派死循环。
    source2_dir = tmp_path / "second"
    source2_dir.mkdir()
    source2 = _write_payment_workbook(source2_dir, "无法解释的另一笔暗号款项")
    pre2 = run_preflight([source2], ("10000", "500", "50"), source2_dir)
    confirm_cash_scope(pre2.run_dir, pre2.recommended_cash_decisions)
    assert run_classification(pre2.run_dir).status == "待科目语义确认"
    state2_path = pre2.run_dir / "计算留痕数据" / "运行状态.json"
    state2 = json.loads(state2_path.read_text(encoding="utf-8-sig"))
    acc2 = [
        {
            "task_id": task["task_id"],
            "account": task["account"],
            "node_concepts": [
                {
                    "level_index": slot["level_index"],
                    "node_text": slot["node_text"],
                    "source_text": slot["node_text"],
                    "concept": "purchase_inventory",
                }
                for slot in task["unresolved_slots"]
            ],
            "relations": [],
        }
        for task in state2["account_dictionary"]["tasks"]
    ]
    acc2_path = source2_dir / "acc2.jsonl"
    acc2_path.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in acc2),
        encoding="utf-8",
    )
    assert import_dictionary_results(pre2.run_dir, acc2_path)["status"] == "科目语义已导入"
    assert run_classification(pre2.run_dir).status == "待摘要语义确认"
    state2 = json.loads(state2_path.read_text(encoding="utf-8-sig"))
    sum2_path = source2_dir / "sum2.jsonl"
    sum2_path.write_text(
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
            for task in state2["summary_semantics"]["tasks"]
        ),
        encoding="utf-8",
    )
    assert import_summary_results(pre2.run_dir, sum2_path)["status"] == "摘要语义已导入"
    next2 = run_classification(pre2.run_dir)
    assert next2.status != "待摘要语义确认"
    state2 = json.loads(state2_path.read_text(encoding="utf-8-sig"))
    rec = next(
        item for item in state2["summary_semantics"]["results"]
        if item["summary"] == "无法解释的另一笔暗号款项"
    )
    assert rec["status"] == "agent_insufficient"
    assert rec["candidate_item_ids"] == [] and rec["quality"] == 0
    for item in state2["decisions"]:
        assert item["summary_candidate_item_ids"] == []
        assert item["summary_quality"] == 0


def test_summary_agent_never_invents_account_evidence_and_missing_raw_data_still_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "0")
    rules = load_rule_pack(ROOT)
    summary_rules = load_summary_rules(ROOT)
    bare = analyze_summary("支付货款", summary_rules)
    summary_result = merge_summary_agent_slots(
        bare,
        _summary_answer(
            "支付货款",
            [("cash_action", "outflow", "支付"), ("business_object", "trade_goods", "货款")],
        ),
        summary_rules,
    )
    component = CashflowComponent(
        component_id="CMP-NO-SUMMARY-DICT",
        voucher_key="V-1",
        summary="支付货款",
        cash_delta_cent=-10000,
        counterpart_accounts=("陌生路径XYZ",),
        account_mapping_status="confirmed",
    )
    decision = classify_component(
        component,
        rules,
        AccountDictionary(()),
        {"支付货款": summary_result},
    )
    assert decision.account_path_candidate_item_ids == ()
    assert decision.account_path_quality == 0
    assert decision.summary_candidate_item_ids == ("CFO-04",)

    missing_raw = CashflowComponent(
        component_id="CMP-MISSING-PATH",
        voucher_key="V-2",
        summary="支付货款",
        cash_delta_cent=-10000,
        counterpart_accounts=(),
        anomalies=("account_path_empty",),
        account_mapping_status="confirmed",
    )
    isolated = classify_component(
        missing_raw,
        rules,
        AccountDictionary(()),
        {"支付货款": summary_result},
    )
    assert isolated.candidate_status == "invalid_input"
    assert isolated.decision_action == "isolate_invalid_input"

    with pytest.raises(RuntimeError, match="摘要语义尚未完成"):
        classify_component(
            component,
            rules,
            AccountDictionary(()),
            {"支付货款": replace(summary_result, status="needs_agent")},
        )


def _review_task(
    *,
    summary_candidates: tuple[str, ...] = (),
    account_candidates: tuple[str, ...] = (),
    open_sources: tuple[str, ...] = ("summary",),
    cash_direction: str = "outflow",
) -> object:
    from cashflow_direct.models import AITask

    direction = "outflow" if cash_direction == "outflow" else "inflow"
    summary_text, account_text = (
        ("支付原料采购货款", "应付账款_材料款")
        if direction == "outflow"
        else ("销售商品收到货款", "合同负债_销售商品")
    )
    return AITask(
        task_id="AI-DUAL-1",
        component_id="CMP-DUAL-1",
        context=f"摘要原文：{summary_text}；完整对方科目路径：{account_text}",
        original_item="",
        system_item_id="",
        rule_evidence="系统候选仅供复核",
        candidate_item_ids=tuple(dict.fromkeys((*summary_candidates, *account_candidates))),
        summary_candidate_item_ids=summary_candidates,
        account_path_candidate_item_ids=account_candidates,
        cash_direction=direction,
        open_candidate_sources=open_sources,
    )


def _review_payload(
    task,
    *,
    summary_item: str = "CFO-04",
    summary_quality: str = "medium",
    account_item: str = "CFO-04",
    account_quality: str = "strong",
    independent: bool = True,
) -> dict[str, object]:
    context = task.context
    summary_text = context.split("摘要原文：", 1)[1].split("；", 1)[0]
    account_text = context.split("完整对方科目路径：", 1)[1]

    def side(item: str, quality: str, basis: str, fact: str) -> dict[str, object]:
        if quality == "invalid":
            return {
                "candidate_item_id": "",
                "candidate_item_ids": [],
                "quality": "invalid",
                "basis_text": "",
                "classification_facts": [],
                "conflict": False,
            }
        return {
            "candidate_item_id": item,
            "candidate_item_ids": [item],
            "quality": quality,
            "basis_text": basis,
            "classification_facts": [fact],
            "conflict": False,
        }

    return {
        "task_id": task.task_id,
        "component_id": task.component_id,
        "summary": side(summary_item, summary_quality, summary_text, "business_object:trade_goods"),
        "account_path": side(
            account_item, account_quality, account_text, "account_fact:purchase_inventory"
        ),
        "sources_independent": independent,
        "business_conflict": False,
        "direction_status": "compatible",
        "reason": "按原文独立复核",
        "alternative_item_ids": [],
        "note_ids": [],
        "review_round": "single",
        "reviewer_id": "reviewer-dual",
        "model_id": "model-dual",
        "reviewed_at": "2026-12-26T10:00:00+08:00",
        "prior_result_difference": "首轮复核",
    }


@pytest.mark.parametrize(
    ("task_kwargs", "payload_overrides", "expected_score", "expected_s_q", "expected_a_q"),
    [
        (
            dict(summary_candidates=(), account_candidates=(), open_sources=("summary", "account_path")),
            {},
            70,
            25,
            45,
        ),
        (
            dict(summary_candidates=(), account_candidates=("CFO-04",), open_sources=("summary",)),
            {},
            70,
            25,
            45,
        ),
        (
            dict(summary_candidates=("CFO-04",), account_candidates=(), open_sources=("account_path",)),
            {},
            70,
            25,
            45,
        ),
        (
            dict(summary_candidates=("CFO-07",), account_candidates=("CFO-07",), open_sources=()),
            {"summary_item": "CFO-04", "account_item": "CFO-04"},
            70,
            25,
            45,
        ),
        (
            dict(summary_candidates=(), account_candidates=(), open_sources=("summary", "account_path")),
            {"account_item": "", "account_quality": "invalid", "independent": False, "summary_quality": "medium"},
            25,
            25,
            0,
        ),
        (
            dict(summary_candidates=(), account_candidates=(), open_sources=("summary", "account_path")),
            {"summary_item": "", "summary_quality": "invalid", "independent": False, "account_quality": "strong"},
            45,
            0,
            45,
        ),
    ],
)
def test_review_dictionary_candidates_are_suggestions_and_no_10_point_cap(
    task_kwargs, payload_overrides, expected_score, expected_s_q, expected_a_q
) -> None:
    task = _review_task(**task_kwargs)
    payload = _review_payload(task, **payload_overrides)
    valid_ids = {"CFO-01", "CFO-03", "CFO-04", "CFO-07", "CFI-06"}
    validation = validate_structured_ai_results((task,), (payload,), valid_ids)
    assert validation.valid_results, (validation.invalid_ids, payload)
    result = validation.valid_results[0]
    evidence = recalculate_ai_evidence(result)
    assert evidence.score == expected_score
    assert result.summary.quality.value == expected_s_q
    assert result.account_path.quality.value == expected_a_q


def test_review_real_weak_basis_and_multi_candidate_stay_weak() -> None:
    from cashflow_direct.decision_policy import EvidenceQuality

    task = _review_task(summary_candidates=(), open_sources=("summary",))
    payload = _review_payload(task)
    task = replace(
        task,
        context="摘要原文：支付业务款项；完整对方科目路径：其他应付款_业务款项",
    )
    payload = _review_payload(
        task, account_item="", account_quality="invalid", independent=False
    )
    payload["summary"]["basis_text"] = "款项"
    payload["summary"]["quality"] = "strong"
    validation = validate_structured_ai_results((task,), (payload,), {"CFO-04"})
    assert validation.valid_results
    capped = recalculate_ai_evidence(validation.valid_results[0])
    assert capped.score == 10 and capped.independent_source_count == 1

    multi = _review_payload(task, account_item="", account_quality="invalid", independent=False)
    multi["summary"]["candidate_item_ids"] = ["CFO-04", "CFO-07"]
    multi["summary"]["quality"] = "medium"
    assert validate_structured_ai_results((task,), (multi,), {"CFO-04", "CFO-07"}).valid_results == ()
    multi["summary"]["quality"] = "weak"
    weak_ok = validate_structured_ai_results((task,), (multi,), {"CFO-04", "CFO-07"})
    assert weak_ok.valid_results
    weak_assessment = recalculate_ai_evidence(weak_ok.valid_results[0])
    assert weak_assessment.score == 10 and weak_assessment.candidate_item_id == ""


def test_review_candidate_suggestions_still_enforce_legality_direction_and_grounding() -> None:
    from cashflow_direct.ai_review import _substantive_facts

    task = _review_task(
        summary_candidates=("CFO-07",), account_candidates=("CFO-04",), open_sources=("account_path",)
    )
    valid_ids = {"CFO-04", "CFO-07", "CFI-06", "CFO-01"}
    outside = _review_payload(task, summary_item="CFO-04")
    accepted = validate_structured_ai_results((task,), (outside,), valid_ids)
    assert accepted.valid_results, accepted.invalid_ids
    assert recalculate_ai_evidence(accepted.valid_results[0]).score == 70

    wrong_direction = _review_payload(task, summary_item="CFO-01")
    assert validate_structured_ai_results((task,), (wrong_direction,), valid_ids).valid_results == ()
    unknown_item = _review_payload(task, summary_item="CFO-99")
    assert validate_structured_ai_results((task,), (unknown_item,), valid_ids).valid_results == ()

    wrong_source_basis = _review_payload(task)
    wrong_source_basis["summary"]["basis_text"] = "应付账款_材料款"
    assert validate_structured_ai_results((task,), (wrong_source_basis,), valid_ids).valid_results == ()

    assert _substantive_facts(
        ["item:CFO-04", "cash_direction:outflow"], "支付原料采购货款", ("CFO-04",)
    ) == ()
    code_only = _review_payload(task)
    code_only["summary"]["classification_facts"] = ["item:CFO-04", "cash_direction:outflow"]
    code_only_validation = validate_structured_ai_results((task,), (code_only,), valid_ids)
    for result in code_only_validation.valid_results:
        recalculated = recalculate_ai_evidence(result)
        assert recalculated.independent_source_count == 1 and recalculated.score == 45


def test_open_source_non_overlapping_tag_cannot_testify() -> None:
    from cashflow_direct.ai_review import _substantive_facts

    assert _substantive_facts(
        ["unrelated_tag:completely_unrelated_fact"],
        "支付原料采购货款",
        ("CFO-04",),
        open_source=True,
    ) == ()
    assert _substantive_facts(
        ["object:trade_goods"],
        "支付原料采购货款",
        ("CFO-04",),
        open_source=True,
    ) != ()

    task = _review_task(
        summary_candidates=(), account_candidates=(), open_sources=("summary", "account_path")
    )
    payload = _review_payload(task)
    payload["summary"]["classification_facts"] = ["unrelated_tag:completely_unrelated_fact"]
    validation = validate_structured_ai_results((task,), (payload,), {"CFO-04"})
    assert validation.valid_results, validation.invalid_ids
    evidence = recalculate_ai_evidence(validation.valid_results[0])
    assert evidence.independent_source_count == 1 and evidence.score == 45
