# -*- coding: utf-8 -*-
"""上下级科目业务性质矛盾与科目词典整改回归测试。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook

from cashflow_direct.account_dictionary import (
    AccountPathRelation,
    analyze_account_path,
    contradictions_for_account,
    load_account_semantic_rules,
    load_common_dictionary,
    merge_account_agent_concepts,
)
from cashflow_direct.blank_original_fallback import apply_blank_original_fallback
from cashflow_direct.classification import (
    classify_component,
    load_rule_pack,
    route_classification_decisions,
)
from cashflow_direct.models import CashflowComponent, MaterialityAmounts
from cashflow_direct.pipeline import (
    _account_path_result_from_dict,
    _account_path_result_to_dict,
    _dictionary_from_state,
    build_short_progress,
    confirm_cash_scope,
    confirm_manual_decisions,
    finalize_run,
    import_dictionary_results,
    import_summary_results,
    run_classification,
    run_preflight,
)
from cashflow_direct.summary_semantics import (
    SummarySemanticResult,
    analyze_summary,
    load_summary_rules,
    merge_summary_agent_slots,
)

ROOT = Path(__file__).resolve().parents[1]
THRESHOLDS = MaterialityAmounts(
    overall_cent=100_000_000,
    performance_cent=50_000_000,
    trivial_cent=500_000,
)
SELF_USE_ASSET_CONTRA = "库存商品_购入明确供本企业自用的固定资产"
REAL_CONTRADICTIONS = (SELF_USE_ASSET_CONTRA, "其他应付款_经营往来_借款利息")


def _summary_answer_payload(summary: str) -> dict[str, object]:
    literal = {
        "付款": [("cash_action", "outflow", "付款")],
        "收款": [("cash_action", "inflow", "收款")],
        "支付货款": [("cash_action", "outflow", "支付"), ("business_object", "trade_goods", "货款")],
        "支付设备款": [("cash_action", "outflow", "支付"), ("business_object", "long_asset_acquisition", "设备款")],
        "支付借款利息": [("cash_action", "outflow", "支付"), ("business_object", "dividend_interest", "借款利息")],
    }[summary]
    spans = []
    for slot, value, text in literal:
        start = summary.index(text)
        spans.append({"slot": slot, "value": value, "text": text, "start": start, "end": start + len(text)})
    return {"outcome": "resolved", "spans": spans}


def _summary_semantic(summary: str) -> SummarySemanticResult:
    rules = load_summary_rules(ROOT)
    result = analyze_summary(summary, rules)
    if result.status != "needs_agent":
        return result
    merged = merge_summary_agent_slots(result, _summary_answer_payload(summary), rules)
    assert merged.status == "agent_complete"
    return merged


def _classify_with_summary_import(run_dir: Path, tmp_path: Path, tag: str):
    result = run_classification(run_dir)
    state = _state(run_dir)
    tasks = tuple(state.get("summary_semantics", {}).get("tasks", ()))
    if tasks:
        rows = [
            {
                "task_id": task["task_id"],
                "summary": task["summary"],
                **_summary_answer_payload(str(task["summary"])),
            }
            for task in tasks
        ]
        answer_path = tmp_path / f"{tag}-摘要补充.jsonl"
        answer_path.write_text(
            "\n".join(json.dumps(row, ensure_ascii=False) for row in rows), encoding="utf-8"
        )
        imported = import_summary_results(run_dir, answer_path)
        assert imported["status"] == "摘要语义已导入", imported
        result = run_classification(run_dir)
    return result


def _component(path: str, *, summary: str = "付款", delta: int = -200_000, original: str = ""):
    return CashflowComponent(
        component_id="CMP-CONTRA",
        voucher_key="V-CONTRA",
        summary=summary,
        cash_delta_cent=delta,
        counterpart_accounts=(path,),
        original_item_text=original,
        account_mapping_status="confirmed",
    )


def test_仅词典声明的明确实质矛盾被识别并说明完整路径与位置() -> None:
    rules = load_account_semantic_rules(ROOT)
    asset = analyze_account_path(SELF_USE_ASSET_CONTRA, rules)
    current = analyze_account_path("其他应付款/经营往来/借款利息", rules)

    assert len(asset.contradictions) == 1
    assert len(current.contradictions) == 1
    for path, result, left, right in (
        (SELF_USE_ASSET_CONTRA, asset, "库存商品", "自用"),
        ("其他应付款/经营往来/借款利息", current, "经营往来", "借款利息"),
    ):
        text = result.contradictions[0].explanation
        assert path in text and left in text and right in text and "矛盾" in text
    assert asset.contradictions[0].rule_id != current.contradictions[0].rule_id


@pytest.mark.parametrize(
    ("path", "forbid_candidate"),
    (
        ("库存商品_待售设备", "CFI-06"),
        ("应付账款_设备款", "CFI-06"),
        ("应付账款_固定资产_采购款", "CFO-04"),
        ("长期借款_保证金", None),
        ("在建工程_履约保证金", None),
        ("其他应收款_个人往来", None),
        ("在建工程_工资", None),
        ("其他应收款_个人往来_借款本金", None),
        ("固定资产_待售设备贸易有限公司", "CFO-05"),
        ("其他应付款_经营往来_借款利息有限公司", "CFO-05"),
        ("固定资产_设备维修工具", "CFO-05"),
        ("其他应付款_日常往来_设备款", None),
        ("固定资产_待售设备", None),
        ("固定资产清理_待售设备", None),
        ("固定资产_非待售设备", None),
        ("固定资产_待售设备有限公司", None),
        ("库存商品_固定资产", None),
        ("库存商品_设备", None),
    ),
)
def test_多候选单词线索名称或层级可解释冲突均不升级为实质矛盾(
    path: str, forbid_candidate: str | None
) -> None:
    rules = load_account_semantic_rules(ROOT)
    result = analyze_account_path(path, rules)
    assert result.contradictions == ()

    dictionary = load_common_dictionary(ROOT)
    pack = load_rule_pack(ROOT)
    sr = _summary_semantic("付款")
    component = _component(path)
    decision = classify_component(component, pack, dictionary, {"付款": sr})
    assert decision.account_contradictions == ()
    routed = route_classification_decisions((component,), (decision,), THRESHOLDS)
    assert routed.decisions[0].decision_rule_id != "POLICY-ACCOUNT-NATURE-CONTRADICTION"
    if forbid_candidate:
        assert forbid_candidate not in (
            result.candidate_item_ids + result.outflow_candidate_item_ids
        )


def test_仅摘要与科目来源冲突不升级为上下级实质矛盾() -> None:
    pack = load_rule_pack(ROOT)
    dictionary = load_common_dictionary(ROOT)
    sr = _summary_semantic("支付货款")
    assert sr.status in {"rule_complete", "agent_complete"}
    assert sr.candidate_item_ids == ("CFO-04",)
    component = _component(
        "固定资产_设备", summary="支付货款", original="购买商品、接受劳务支付的现金"
    )
    decision = classify_component(component, pack, dictionary, {"支付货款": sr})
    assert decision.account_contradictions == ()
    assert decision.source_conflict or decision.business_conflict
    routed = route_classification_decisions((component,), (decision,), THRESHOLDS)
    assert routed.decisions[0].decision_rule_id != "POLICY-ACCOUNT-NATURE-CONTRADICTION"


@pytest.mark.parametrize("path", REAL_CONTRADICTIONS)
@pytest.mark.parametrize(
    ("original", "summary", "delta"),
    (
        ("", "付款", -200_000),
        ("", "支付设备款", -200_000),
        ("购买商品、接受劳务支付的现金", "支付设备款", -200_000),
        ("支付其他与经营活动有关的现金", "付款", -200_000),
        ("购买商品、接受劳务支付的现金", "付款", 200_000),
    ),
)
def test_实质矛盾在大小额有无原项目及摘要冲突下均强制人工且无模型任务(
    path: str, original: str, summary: str, delta: int
) -> None:
    pack = load_rule_pack(ROOT)
    dictionary = load_common_dictionary(ROOT)
    sr = _summary_semantic(summary)
    assert sr.status in {"rule_complete", "agent_complete"}
    semantics = {summary: sr}
    component = _component(path, summary=summary, delta=delta, original=original)
    decision = classify_component(component, pack, dictionary, semantics)
    assert decision.account_contradictions

    for threshold in (45, 50, 55, 70, 90):
        result = route_classification_decisions(
            (component,), (decision,), THRESHOLDS, automatic_change_threshold=threshold
        )
        item = result.decisions[0]
        assert item.decision_action == "human_decision"
        assert item.resolved is False
        assert item.decision_source != "system_low_amount_fallback"
        assert path in item.reason and "矛盾" in item.reason
        assert result.ai_tasks == ()
        leaf_ids = tuple(i.item_id for i in pack.statement_items if i.is_leaf)
        dirs = {i.item_id: i.normal_direction for i in pack.statement_items if i.is_leaf}
        after_fallback = apply_blank_original_fallback(
            component, item, THRESHOLDS, leaf_ids, dirs, rule_pack=pack
        )
        assert after_fallback == item


def test_上下级继承词义与否定范围按完整词及节点处理() -> None:
    rules = load_account_semantic_rules(ROOT)
    assert analyze_account_path("应付职工薪酬_社会保险费_养老", rules).unresolved_slots == ()
    medical = analyze_account_path("应付职工薪酬_医疗器械", rules)
    assert [slot.node_text for slot in medical.unresolved_slots] == ["医疗器械"]
    assert medical.quality.value != 45

    gas = analyze_account_path("制造费用_燃料动力费_燃气", rules)
    assert gas.outflow_candidate_item_ids == ("CFO-04",)
    assert not gas.unresolved_slots
    for bad in ("制造费用_燃料动力费_电商平台", "制造费用_燃料动力费_矿泉水", "生产成本_燃料动力费_非电"):
        r = analyze_account_path(bad, rules)
        assert len(r.unresolved_slots) == 1, bad
    assert not analyze_account_path("生产成本_燃料动力费_非电", rules).concepts or all(
        c.level_index != 2 for c in analyze_account_path("生产成本_燃料动力费_非电", rules).concepts
    )


@pytest.mark.parametrize(
    ("path", "inflow_expected", "outflow_expected"),
    (
        ("应付账款_材料款_已入库", ("CFO-04",), ("CFO-04",)),
        ("原材料_钢材入库", (), ("CFO-04",)),
        ("库存商品_完工结转", (), ()),
        ("应收票据_银行承兑汇票_销售设备款", ("CFO-01",), ()),
        ("应付票据_银行承兑汇票_库存商品_设备款", (), ("CFO-04",)),
        ("应收票据_商业承兑汇票_销售商品款", ("CFO-01",), ()),
        ("应付票据_银行承兑汇票_固定资产_采购款", (), ("CFI-06",)),
        ("应收票据_银行承兑汇票", (), ()),
        ("管理费用_人工智能咨询费", ("CFO-03",), ("CFO-07",)),
        ("原材料_人工合成材料", (), ("CFO-04",)),
        ("销售费用_福利院广告费", ("CFO-03",), ("CFO-07",)),
        ("应付职工薪酬_在建工程人员工资", (), ("CFI-06",)),
        ("应付职工薪酬_生产人员工资", (), ("CFO-05",)),
        ("生产成本_外部检测费_人工智能有限公司", (), ("CFO-04",)),
        ("制造费用_生产用电费", (), ("CFO-04",)),
        ("制造费用_电费", (), ("CFO-04",)),
        ("管理费用_外部检测费", ("CFO-03",), ("CFO-07",)),
        ("销售费用_外包服务费", ("CFO-03",), ("CFO-07",)),
        ("研发支出_资本化支出_检测费", (), ()),
        ("研发支出_费用化支出", ("CFO-03",), ("CFO-07",)),
        ("生产成本_直接材料_设备配件", (), ("CFO-04",)),
        ("主营业务成本_设备款", (), ()),
        ("无形资产_维修管理软件", ("CFI-03",), ("CFI-06",)),
        ("在建工程_维修车间", ("CFI-03",), ("CFI-06",)),
        ("库存商品_设备款", (), ("CFO-04",)),
        ("工程施工_工程款", (), ()),
        ("工程结算_工程款", (), ()),
        ("材料采购_设备配件", (), ("CFO-04",)),
        ("原材料_设备配件", (), ("CFO-04",)),
        ("材料采购", (), ("CFO-04",)),
        ("在途物资_工程机械零件", (), ("CFO-04",)),
        ("委托加工物资_机器零件加工费", (), ("CFO-04",)),
        ("周转材料_建筑模板", (), ("CFO-04",)),
        ("包装物_电梯包装箱", (), ("CFO-04",)),
        ("低值易耗品_设备工具", (), ("CFO-04",)),
        ("原材料", (), ("CFO-04",)),
        ("存货跌价准备_商品款", (), ()),
        ("材料成本差异_材料款", (), ()),
        ("商品进销差价_商品款", (), ()),
        ("库存商品_外购商品", (), ("CFO-04",)),
        ("主营业务收入_设备款", ("CFO-01",), ("CFO-01",)),
        ("合同负债_工程款", ("CFO-01",), ("CFO-01",)),
        ("应收账款_处置固定资产款", ("CFI-03",), ()),
        ("应付账款_固定资产_采购款", ("CFI-03",), ("CFI-06",)),
        ("预付账款_固定资产_购置款", ("CFI-03",), ("CFI-06",)),
        ("应付账款_原材料_设备配件", ("CFO-04",), ("CFO-04",)),
        ("应付账款_外协加工费_机器零件", ("CFO-04",), ("CFO-04",)),
        ("应交税费_土地增值税", ("CFO-02",), ("CFO-06",)),
        ("应交税费_印花税_股本", ("CFO-02",), ("CFO-06",)),
        ("应交税费_教育费附加_增值税附征", ("CFO-02",), ("CFO-06",)),
        ("其他应收款_对外借款本金", (), ()),
        ("长期借款_应计利息", (), ("CFF-05",)),
        ("短期借款_借款利息", (), ("CFF-05",)),
        ("其他应收款_借款利息收入", ("CFI-02",), ()),
        ("投资收益_理财产品利息收入", ("CFI-02",), ()),
        ("债权投资_利息收入", ("CFI-02",), ()),
        ("财务费用_存款利息收入", ("CFO-03",), ()),
        ("实收资本_股东投资款", ("CFF-01",), ("CFF-06",)),
        ("长期股权投资_增资款", ("CFI-01",), ("CFI-07",)),
        ("长期股权投资_分红收入", ("CFI-02",), ()),
        ("应收股利_长期股权投资", ("CFI-02",), ()),
        ("其他应收款_股本投资有限公司", (), ()),
        ("其他应付款_股份回购_投资款", (), ("CFF-06",)),
        ("其他应收款_个人往来", (), ()),
        ("其他应收款_员工借支", ("CFO-03",), ("CFO-07",)),
        ("其他应收款_日常往来_人工智能有限公司", ("CFO-03",), ("CFO-07",)),
        ("长期借款_保证金", (), ()),
        ("在建工程_履约保证金", (), ()),
    ),
)
def test_独审28条及继承代表路径按完整路径纠偏(
    path: str, inflow_expected: tuple[str, ...], outflow_expected: tuple[str, ...]
) -> None:
    result = analyze_account_path(path, load_account_semantic_rules(ROOT))
    assert result.inflow_candidate_item_ids == inflow_expected, result.basis
    assert result.outflow_candidate_item_ids == outflow_expected, result.basis
    assert result.contradictions == ()


def test_科目结果序列化往返保留矛盾且旧字典无字段可兼容() -> None:
    rules = load_account_semantic_rules(ROOT)
    result = analyze_account_path(SELF_USE_ASSET_CONTRA, rules)
    assert result.contradictions
    payload = json.loads(json.dumps(_account_path_result_to_dict(result), ensure_ascii=False))
    restored = _account_path_result_from_dict(payload)
    assert restored == result
    legacy = dict(payload)
    legacy.pop("contradictions")
    assert _account_path_result_from_dict(legacy).contradictions == ()


def _write_case(root: Path, account: str, summary: str, original: str) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = "序时账"
    ws.append(["日期", "凭证字", "凭证号", "摘要", "科目编码", "科目", "借方", "贷方", "流量金额", "现流项目"])
    ws.append(["2026/1/1", "记", "1", summary, "1002", "银行存款", None, 2000, None, original])
    ws.append(["2026/1/1", "记", "1", summary, "2203", account, 2000, None, None, original])
    bal = wb.create_sheet("现金余额资料")
    bal.append(["项目", "金额"])
    bal.append(["期初现金及现金等价物余额", 0])
    bal.append(["汇率变动对现金及现金等价物的影响", 0])
    bal.append(["期末现金及现金等价物余额", -2000])
    path = root / "序时账.xlsx"
    wb.save(path)
    wb.close()
    return path


def _state(run_dir: Path) -> dict:
    return json.loads(
        (run_dir / "计算留痕数据" / "运行状态.json").read_text(encoding="utf-8-sig")
    )


@pytest.mark.parametrize(
    ("account", "original"),
    (
        (SELF_USE_ASSET_CONTRA, "购买商品、接受劳务支付的现金"),
        (SELF_USE_ASSET_CONTRA, ""),
        ("其他应付款_经营往来_借款利息", "支付其他与经营活动有关的现金"),
        ("其他应付款_经营往来_借款利息", ""),
    ),
)
def test_真实生产链路小额有无原项目均强制人工并在决定后出表与消除提醒(
    tmp_path: Path, account: str, original: str
) -> None:
    summary = "支付借款利息" if "利息" in account else "支付设备款"
    source = _write_case(tmp_path, account, summary, original)
    preflight = run_preflight([source], ("1000000", "500000", "5000"), tmp_path)
    confirm_cash_scope(preflight.run_dir, preflight.recommended_cash_decisions)
    classified = _classify_with_summary_import(preflight.run_dir, tmp_path, "生产链路")
    assert classified.status == "waiting_human"

    state = _state(preflight.run_dir)
    assert len(state["decisions"]) == 1
    item = state["decisions"][0]
    assert item["decision_action"] == "human_decision"
    assert item["resolved"] is False
    assert item["decision_source"] not in {"system_low_amount_fallback", "system_automatic"}
    assert item["account_contradictions"]
    assert state["ai_tasks"] == []
    valid = state["account_dictionary"]["valid_results"]
    assert any(entry.get("contradictions") for entry in valid)
    rebuilt = _dictionary_from_state(state)
    assert contradictions_for_account(rebuilt, account)

    progress = build_short_progress(state, preflight.run_dir)
    assert len(progress["account_nature_contradictions"]) == 1
    assert account in progress["next_step"] and "重大异常" in progress["next_step"]
    assert progress["next_step"].startswith("重大异常提醒")
    assert progress["next_step"].index("confirm-manual") < progress["next_step"].index("执行 finalize")
    assert "底稿" in progress["next_step"] and "其他并行提示" in progress["next_step"]

    chosen = "CFO-04"
    decided = confirm_manual_decisions(
        preflight.run_dir,
        [
            {
                "component_id": item["component_id"],
                "item_id": chosen,
                "basis": "用户核实款项性质后指定项目",
                "operator": "用户",
            }
        ],
    )
    assert decided.status == "人工决定已记录"
    after = _state(preflight.run_dir)
    manual = after["decisions"][0]
    assert manual["system_item_id"] == chosen
    assert manual["decision_source"] == "manual"
    assert manual["resolved"] is True
    progress_after = build_short_progress(after, preflight.run_dir)
    assert "account_nature_contradictions" not in progress_after

    final = finalize_run(preflight.run_dir)
    assert final.overall_status == "最终可使用"
    final_state = _state(preflight.run_dir)
    assert final_state["decisions"][0]["system_item_id"] == chosen


@pytest.mark.parametrize("account", REAL_CONTRADICTIONS)
def test_重大矛盾未决定时出底稿含完整路径与矛盾说明且状态非最终可用(
    tmp_path: Path, account: str
) -> None:
    summary = "支付借款利息" if "利息" in account else "支付设备款"
    source = _write_case(tmp_path, account, summary, "购买商品、接受劳务支付的现金")
    preflight = run_preflight([source], ("1000000", "500000", "5000"), tmp_path)
    confirm_cash_scope(preflight.run_dir, preflight.recommended_cash_decisions)
    _classify_with_summary_import(preflight.run_dir, tmp_path, "底稿")

    draft = finalize_run(preflight.run_dir)
    assert draft.overall_status == "待完成人工确认"
    wb = load_workbook(draft.workbook_path)
    try:
        ws = wb["02 重要待复核事项"]
        headers = [c.value for c in ws[1]]
        path_col = headers.index("本行完整对方科目路径")
        reason_col = headers.index("判断理由")
        matched = [
            row for row in ws.iter_rows(min_row=2, values_only=True)
            if row[path_col] == account and row[reason_col]
        ]
        assert matched
        assert "矛盾" in str(matched[0][reason_col])
        assert account in str(matched[0][reason_col])
    finally:
        wb.close()


def test_模型补充只补节点后由固定程序重算矛盾且不可自报矛盾(tmp_path: Path) -> None:
    rules = load_account_semantic_rules(ROOT)
    base = analyze_account_path(f"{SELF_USE_ASSET_CONTRA}_陌生尾款XYZ", rules)
    assert base.contradictions and base.unresolved_slots

    with pytest.raises(ValueError, match="不得自行认定或排除"):
        merge_account_agent_concepts(
            base, {"contradictions": [{"rule_id": "FAKE"}]}, rules
        )

    slot = base.unresolved_slots[0]
    merged = merge_account_agent_concepts(
        base,
        {
            "node_concepts": [
                {
                    "level_index": slot.level_index,
                    "node_text": slot.node_text,
                    "source_text": slot.node_text,
                    "concept": "settlement_marker",
                }
            ],
            "relations": [],
        },
        rules,
    )
    assert len(merged.contradictions) == 1
    assert merged.status in {"Agent补充", "部分解释"}

    account = "其他应付款_经营往来_借款利息_陌生尾款XYZ"
    source = _write_case(tmp_path, account, "支付借款利息", "支付其他与经营活动有关的现金")
    preflight = run_preflight([source], ("1000000", "500000", "5000"), tmp_path)
    confirm_cash_scope(preflight.run_dir, preflight.recommended_cash_decisions)
    first = run_classification(preflight.run_dir)
    assert first.status == "待科目语义确认"
    state = _state(preflight.run_dir)
    answers = []
    for task in state["account_dictionary"]["tasks"]:
        nodes = [
            {
                "level_index": s["level_index"],
                "node_text": s["node_text"],
                "source_text": s["node_text"],
                "concept": "settlement_marker",
            }
            for s in task["unresolved_slots"]
        ]
        answers.append({"task_id": task["task_id"], "account": task["account"], "node_concepts": nodes, "relations": []})
    answer_file = tmp_path / "科目补充答案.jsonl"
    answer_file.write_text(
        "\n".join(json.dumps(a, ensure_ascii=False) for a in answers), encoding="utf-8"
    )
    imported = import_dictionary_results(preflight.run_dir, answer_file)
    assert imported["status"] == "科目语义已导入", imported
    after_import = _state(preflight.run_dir)
    record = next(
        r for r in after_import["account_dictionary"]["valid_results"] if r["account"] == account
    )
    assert record["contradictions"]
    rebuilt = _account_path_result_from_dict(record)
    assert rebuilt.contradictions[0].explanation == record["contradictions"][0]["explanation"]

    classified = _classify_with_summary_import(preflight.run_dir, tmp_path, "模型补充")
    assert classified.status == "waiting_human"
    final_state = _state(preflight.run_dir)
    item = next(d for d in final_state["decisions"] if d["account_contradictions"])
    assert item["decision_action"] == "human_decision" and not item["resolved"]
    assert all(t.get("component_id") != item["component_id"] for t in final_state["ai_tasks"])


def test_固定资产待售已删除规则及独占词条且收付款均不按矛盾拦截() -> None:
    raw = (ROOT / "references" / "科目语义词典.json").read_text(encoding="utf-8-sig")
    assert "CONTRA-SELF-ASSET-FOR-RESALE" not in raw
    assert "held_for_sale" not in raw
    assert "self_use_asset_parent" not in raw

    rules = load_account_semantic_rules(ROOT)
    path_result = analyze_account_path("固定资产_待售设备", rules)
    assert path_result.contradictions == ()
    assert path_result.inflow_candidate_item_ids == ("CFI-03",)
    assert path_result.outflow_candidate_item_ids == ("CFI-06",)


@pytest.mark.parametrize("delta", (200_000, -200_000))
@pytest.mark.parametrize("original", ("", "购买商品、接受劳务支付的现金", "购建固定资产、无形资产和其他长期资产支付的现金"))
@pytest.mark.parametrize("summary", ("收款", "支付设备款", "付款"))
def test_固定资产待售设备小额有无原项目收付款均不报矛盾且候选性质正确(
    summary: str, original: str, delta: int
) -> None:
    pack = load_rule_pack(ROOT)
    dictionary = load_common_dictionary(ROOT)
    sr = _summary_semantic(summary)
    component = _component("固定资产_待售设备", summary=summary, delta=delta, original=original)
    decision = classify_component(component, pack, dictionary, {summary: sr})
    assert decision.account_contradictions == ()
    if delta > 0:
        assert "CFI-03" in tuple(decision.account_path_candidate_item_ids or decision.candidate_item_ids)
    else:
        assert "CFO-04" not in tuple(decision.account_path_candidate_item_ids or ())

    routed = route_classification_decisions((component,), (decision,), THRESHOLDS)
    item = routed.decisions[0]
    assert item.decision_rule_id != "POLICY-ACCOUNT-NATURE-CONTRADICTION"
    assert "上下级科目业务性质矛盾" not in item.reason


@pytest.mark.parametrize(
    ("path", "inflow_expected", "outflow_expected"),
    (
        ("库存商品_待售设备", (), ("CFO-04",)),
        ("库存商品_待售设备款", (), ("CFO-04",)),
        ("库存商品_设备款", (), ("CFO-04",)),
        ("库存商品_外购商品", (), ("CFO-04",)),
        ("库存商品_完工结转", (), ()),
        ("库存商品_领用", (), ()),
        ("库存商品", (), ()),
        ("应付账款_库存商品_设备款", ("CFO-04",), ("CFO-04",)),
        ("预付账款_库存商品_设备款", ("CFO-04",), ("CFO-04",)),
        ("应付账款_原材料_设备款", ("CFO-04",), ("CFO-04",)),
        ("预付账款_原材料_设备采购款", ("CFO-04",), ("CFO-04",)),
        ("应付账款_库存商品_设备采购款", ("CFO-04",), ("CFO-04",)),
        ("应付票据_银行承兑汇票_库存商品_设备款", (), ("CFO-04",)),
        ("应付票据_商业承兑汇票_原材料_设备款", (), ("CFO-04",)),
        ("应付票据_银行承兑汇票_固定资产_采购款", (), ("CFI-06",)),
        ("应收票据_银行承兑汇票_销售设备款", ("CFO-01",), ()),
        ("应收票据_银行承兑汇票_主营业务收入_设备款", ("CFO-01",), ()),
        ("应收票据_银行承兑汇票_处置固定资产款", ("CFI-03",), ()),
        ("应收票据_银行承兑汇票_设备款", (), ()),
        ("应付账款_固定资产_货款", ("CFI-03",), ("CFI-06",)),
        ("应付账款_固定资产_机器设备", ("CFI-03",), ("CFI-06",)),
        ("预付账款_固定资产_货款", ("CFI-03",), ("CFI-06",)),
        ("应付账款_华东机械有限公司_固定资产_货款", ("CFI-03",), ("CFI-06",)),
    ),
)
def test_库存商品与票据及往来资产对象优先口径(
    path: str, inflow_expected: tuple[str, ...], outflow_expected: tuple[str, ...]
) -> None:
    result = analyze_account_path(path, load_account_semantic_rules(ROOT))
    assert result.inflow_candidate_item_ids == inflow_expected, result.basis
    assert result.outflow_candidate_item_ids == outflow_expected, result.basis
    assert result.contradictions == (), result.basis


def test_单独库存商品不得给45分且差异准备不形成采购() -> None:
    rules = load_account_semantic_rules(ROOT)
    single = analyze_account_path("库存商品", rules)
    assert single.quality.value != 45
    assert not single.outflow_candidate_item_ids and not single.inflow_candidate_item_ids
    for path in (
        "材料成本差异_材料款",
        "应付账款_材料成本差异_材料款",
        "商品进销差价_商品款",
        "存货跌价准备_商品款",
        "原材料_材料成本差异",
    ):
        r = analyze_account_path(path, rules)
        assert "CFO-04" not in r.outflow_candidate_item_ids and "CFO-04" not in r.inflow_candidate_item_ids, path


@pytest.mark.parametrize(
    "path",
    ("债权投资_应计利息", "应收利息_借款利息"),
)
def test_债权投资应计利息与应收利息借款利息不取筹资付息(path: str) -> None:
    result = analyze_account_path(path, load_account_semantic_rules(ROOT))
    assert "CFF-05" not in result.outflow_candidate_item_ids
    assert "CFF-05" not in result.inflow_candidate_item_ids
    assert result.contradictions == ()


def test_本金泛化与计提及历史已计提和长期资产人工限定() -> None:
    rules = load_account_semantic_rules(ROOT)
    bare_principal = analyze_account_path("其他应收款_本金", rules)
    assert all(c.concept != "borrowing_principal" for c in bare_principal.concepts)

    accrual = analyze_account_path("应付职工薪酬_计提工资", rules)
    assert "PATH-NONCASH" in accrual.matched_rule_ids
    assert not accrual.outflow_candidate_item_ids and not accrual.inflow_candidate_item_ids
    assert accrual.quality.value != 45
    historical = analyze_account_path("应付职工薪酬_已计提工资", rules)
    assert "PATH-NONCASH" not in historical.matched_rule_ids

    in_progress_wages = analyze_account_path("在建工程_工资", rules)
    assert in_progress_wages.outflow_candidate_item_ids == ("CFI-06",)
    assert "CFO-05" not in in_progress_wages.outflow_candidate_item_ids
    assert in_progress_wages.contradictions == ()
    generic_asset_labor = analyze_account_path("固定资产_人工", rules)
    assert not generic_asset_labor.outflow_candidate_item_ids
    assert not generic_asset_labor.inflow_candidate_item_ids
    assert analyze_account_path("应付职工薪酬_在建工程人员工资", rules).outflow_candidate_item_ids == ("CFI-06",)


def test_父子关系限定对象但不推翻实质证据与单位名称证据() -> None:
    rules = load_account_semantic_rules(ROOT)
    path = "应付账款_设备_购置款"
    base = analyze_account_path(path, rules)
    assert base.outflow_candidate_item_ids == ("CFI-06",)
    for relation in ("对象", "核算对象"):
        scoped = analyze_account_path(path, rules, (), (AccountPathRelation(0, 1, relation),))
        assert scoped.outflow_candidate_item_ids == ()
        assert scoped.relations[0].relation == relation
    assert analyze_account_path(path, rules, (), (AccountPathRelation(0, 1, "用途"),)).outflow_candidate_item_ids == ("CFI-06",)

    substantive = analyze_account_path("应付账款_固定资产_设备", rules, (), (AccountPathRelation(0, 2, "对象"),))
    assert substantive.outflow_candidate_item_ids == ("CFI-06",)

    entity_named = analyze_account_path(
        "其他应付款_经营往来_借款利息有限公司",
        rules,
        (),
        (AccountPathRelation(1, 2, "用途"),),
    )
    assert entity_named.contradictions == ()

    merged = merge_account_agent_concepts(
        analyze_account_path("应付账款_客户特殊款", rules),
        {
            "node_concepts": [
                {
                    "level_index": 1,
                    "node_text": "客户特殊款",
                    "source_text": "客户",
                    "concept": "sales_business",
                }
            ],
            "relations": [
                {"parent_level_index": 0, "child_level_index": 1, "relation": "核算对象"}
            ],
        },
        rules,
    )
    assert merged.relations[0].relation == "核算对象"
    assert "核算对象" in merged.basis


@pytest.mark.parametrize(
    "path",
    (
        "库存商品_客户自用固定资产",
        "库存商品_非本企业自用固定资产",
        "库存商品_非本公司自用固定资产",
        "库存商品_供应商自用固定资产",
        "库存商品_第三方自用固定资产",
        "库存商品_自用固定资产",
        "库存商品_本企业自用固定资产有限公司",
    ),
)
def test_非明确本企业自用或受否定第三方限定的库存商品不报矛盾且保留货物候选(path: str) -> None:
    result = analyze_account_path(path, load_account_semantic_rules(ROOT))
    assert result.contradictions == ()
    assert result.outflow_candidate_item_ids == ("CFO-04",)
    assert result.inflow_candidate_item_ids == ()
    assert "CFI-06" not in result.candidate_item_ids + result.outflow_candidate_item_ids

    pack = load_rule_pack(ROOT)
    dictionary = load_common_dictionary(ROOT)
    sr = _summary_semantic("付款")
    component = _component(path)
    decision = classify_component(component, pack, dictionary, {"付款": sr})
    assert decision.account_contradictions == ()
    routed = route_classification_decisions((component,), (decision,), THRESHOLDS)
    assert routed.decisions[0].decision_rule_id != "POLICY-ACCOUNT-NATURE-CONTRADICTION"


@pytest.mark.parametrize("path", ("长期借款_利息", "短期借款_利息"))
def test_明确借款父级下的利息明细识别为付息而非本金(path: str) -> None:
    result = analyze_account_path(path, load_account_semantic_rules(ROOT))
    assert result.outflow_candidate_item_ids == ("CFF-05",)
    assert result.inflow_candidate_item_ids == ()
    assert result.contradictions == ()


@pytest.mark.parametrize("path", ("其他应付款_利息", "长期借款_利息收入", "短期借款_存款利息", "债权投资_应计利息"))
def test_非借款父级或非借款利息文本不一律识别为付息(path: str) -> None:
    result = analyze_account_path(path, load_account_semantic_rules(ROOT))
    assert "CFF-05" not in result.outflow_candidate_item_ids
    assert "CFF-05" not in result.inflow_candidate_item_ids


def test_单层直接外购材料入口给采购候选且库存商品与非现金限制保留() -> None:
    rules = load_account_semantic_rules(ROOT)
    for path in ("材料采购", "原材料"):
        result = analyze_account_path(path, rules)
        assert result.outflow_candidate_item_ids == ("CFO-04",)
        assert result.inflow_candidate_item_ids == ()
        assert result.contradictions == ()
    for path in ("库存商品", "原材料_结转", "材料采购_折旧"):
        result = analyze_account_path(path, rules)
        assert "CFO-04" not in result.outflow_candidate_item_ids
        assert "CFO-04" not in result.inflow_candidate_item_ids


def test_重大异常提示先给原因与决定且不遮盖并行其他提示() -> None:
    state = {
        "stage": "waiting_ai",
        "ai_unverified_pending_task_ids": ["T-1"],
        "decisions": [
            {
                "component_id": "C-1",
                "account_contradictions": ["完整路径“库存商品_购入明确供本企业自用的固定资产”存在矛盾"],
                "reason": "测试原因",
            }
        ],
    }
    progress = build_short_progress(state)
    assert progress["next_step"].startswith("重大异常提醒")
    assert "完整路径“库存商品_购入明确供本企业自用的固定资产”存在矛盾" in progress["next_step"]
    assert "互盲执行核验未通过" in progress["next_step"]
