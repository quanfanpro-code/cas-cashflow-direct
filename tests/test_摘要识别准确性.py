from __future__ import annotations

from pathlib import Path

import pytest

from cashflow_direct.decision_policy import EvidenceQuality
from cashflow_direct.rule_registry import DICTIONARY_MATCHING_ENV
from cashflow_direct.summary_semantics import (
    _allowed_values,
    analyze_summary,
    build_summary_agent_task,
    load_summary_rules,
    merge_summary_agent_slots,
    validate_summary_batch,
)


ROOT = Path(__file__).resolve().parents[1]

# (编号, 原误判例句, 对照例句, 对照预期候选, 原句需保留的词条文本)
CASES = (
    (1, "收到投资款", "收回投资本金", ("CFI-01",), "投资款"),
    (2, "收到股东投资款", "收到股东出资款", ("CFF-01",), "投资款"),
    (3, "退还股东投资款", "支付长期股权投资款", ("CFI-07",), "投资款"),
    (4, "收到项目资本金", "收到增资款", ("CFF-01",), "资本金"),
    (5, "收到退回增资款", "收到股东增资款", ("CFF-01",), "增资款"),
    (6, "收到借款本金", "收到银行借款", ("CFF-02",), "借款本金"),
    (7, "收到股东归还借款", "收到员工归还借款", ("CFO-03",), "借款"),
    (8, "收回贷款本金", "收到银行贷款本金", ("CFF-02",), "贷款本金"),
    (9, "支付还本", "偿还借款本金", ("CFF-04",), "还本"),
    (10, "支付银行利息", "收到银行存款利息", ("CFO-03",), "银行利息"),
    (11, "支付逾期付款利息", "支付银行借款利息", ("CFF-05",), "利息"),
    (12, "收到融资租赁租金", "支付融资租赁租金", ("CFF-06",), "融资租赁租金"),
    (13, "支付保证金", "支付融资保证金", ("CFF-06",), "保证金"),
    (14, "支付股权收购保证金", "支付投标保证金", ("CFO-07",), "保证金"),
    (15, "支付工资保证金", "支付银行承兑汇票保证金", (), "工资保证金"),
    (16, "支付备用金", "支付员工备用金", ("CFO-07",), "备用金"),
    (17, "收到应收票据到期收款", "销售票据到期款", ("CFO-01",), "票据到期收款"),
    (18, "收到资产处置款", "收到处置固定资产款", ("CFI-03",), "资产处置款"),
    (19, "支付设备款", "支付自有设备安装改造款", ("CFI-06",), "设备款"),
    (20, "支付采购软件款", "支付购买原材料", ("CFO-04",), "采购"),
    (21, "收到销售固定资产款", "收到销售货款", ("CFO-01",), "销售"),
    (22, "收到采购款", "收到退回采购款", ("CFO-04",), "采购款"),
    (23, "支付销售货款", "收到销售货款", ("CFO-01",), "销售货款"),
    (24, "收到供应商货款", "收到供应商退回货款", ("CFO-04",), "货款"),
    (25, "收到处置子公司设备款", "收到出售子公司款", ("CFI-04",), "子公司"),
    (26, "支付收购子公司少数股权款", "收到转让子公司部分股权款", (), "子公司"),
    (27, "收购原材料", "取得货款发票", (), "收购"),
    (28, "支付供应商增值税专用发票款", "缴纳增值税", ("CFO-06",), "增值税专用发票"),
    (29, "收到股利个税", "收到股利", ("CFI-02",), "股利个税"),
    (30, "收到分红个税", "支付代扣代缴工资个税", ("CFO-05",), "分红个税"),
    (31, "支付股票发行手续费", "支付开户手续费", ("CFO-07",), "手续费"),
    (32, "支付股权转让中介费", "支付承销佣金", (), "中介费"),
    (33, "支付并购审计费", "支付审计费", ("CFO-07",), "审计费"),
    (34, "支付固定资产清理费", "支付清理费", (), "清理费"),
    (35, "支付尽调服务费", "支付并购尽调费", ("CFI-07",), "尽调服务费"),
    (36, "支付客户项目工程设计费", "支付生产线建设工程设计费", ("CFI-06",), "工程设计费"),
    (37, "支付设备运维费", "支付维修保养费", (), "设备运维费"),
    (38, "收到日常维修费", "支付设备日常维修费", ("CFO-07",), "日常维修费"),
    (39, "收到外协加工费", "收到客户项目设备安装服务费", (), "外协加工费"),
    (40, "收到工程设计费", "收到融资顾问费", (), "工程设计费"),
    (41, "支付发行服务费", "支付承销服务费", (), "发行服务费"),
    (42, "支付客户奖金", "支付员工福利", ("CFO-05",), "奖金"),
    (43, "支付外包人员工资", "支付工资", ("CFO-05",), "工资"),
    (44, "支付代客户缴纳税费", "支付增值税款", ("CFO-06",), "税费"),
    (45, "支付待售厂房契税", "支付契税", (), "契税"),
    (46, "支付退税款", "缴回出口退税", ("CFO-06",), "退税款"),
    (47, "支付水电费", "支付生产用电费", ("CFO-04",), "水电费"),
    (48, "收到电价附加", "支付电价附加", ("CFO-04",), "电价附加"),
    (49, "收到代收物业费", "收到物业费", ("CFO-01",), "物业费"),
    (50, "收到客户培训费", "收到客户住宿费", (), "培训费"),
    (51, "收到代收水电费", "收到退回的手续费", ("CFO-03",), "水电费"),
    (52, "待支付货款", "预计支付设备款", (), "货款"),
    (53, "收到货款发票", "收到货款", ("CFO-01",), "发票"),
    (54, "收到代收服务款", "收到客户服务款", ("CFO-01",), "服务款"),
)


@pytest.fixture
def on_rules(monkeypatch: pytest.MonkeyPatch) -> dict:
    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "1")
    return load_summary_rules(ROOT)


@pytest.mark.parametrize(("no", "summary", "control", "control_expected", "word"), CASES, ids=[str(c[0]) for c in CASES])
def test_54_original_misreads_have_no_project_but_keep_facts(
    on_rules: dict, no: int, summary: str, control: str, control_expected: tuple[str, ...], word: str
) -> None:
    result = analyze_summary(summary, on_rules)
    assert result.summary == summary
    assert result.candidate_item_ids == ()
    assert result.status == "rule_complete"
    assert result.quality is EvidenceQuality.WEAK
    assert result.unexplained_spans == ()
    assert result.unresolved_slots == ()
    assert build_summary_agent_task(result) is None
    assert word in {span.text for span in result.spans}
    assert all(summary[span.start : span.end] == span.text for span in result.spans)
    validate_summary_batch((result,), (summary,))


@pytest.mark.parametrize(("no", "summary", "control", "control_expected", "word"), CASES, ids=[str(c[0]) for c in CASES])
def test_54_controls_follow_suggestions(
    on_rules: dict, no: int, summary: str, control: str, control_expected: tuple[str, ...], word: str
) -> None:
    result = analyze_summary(control, on_rules)
    assert result.candidate_item_ids == control_expected
    assert result.status == "rule_complete"
    assert result.unexplained_spans == ()


@pytest.mark.parametrize("summary", ("支付软件采购款", "支付采购设备款"))
def test_55_multi_candidate_mechanism_preserved(on_rules: dict, summary: str) -> None:
    result = analyze_summary(summary, on_rules)
    assert set(result.candidate_item_ids) == {"CFO-04", "CFI-06"}
    assert len(result.candidate_item_ids) == 2
    assert result.quality is EvidenceQuality.WEAK
    assert result.status == "rule_complete"
    assert result.unexplained_spans == ()


@pytest.mark.parametrize(
    ("summary", "expected", "quality"),
    (
        ("收回投资本金", ("CFI-01",), 45),
        ("收回投资款", ("CFI-01",), 25),
        ("收回投资款", ("CFI-01",), 25),
        ("收到股东增资款", ("CFF-01",), None),
        ("收到股东出资款", ("CFF-01",), None),
        ("支付工资", ("CFO-05",), 25),
        ("支付员工工资", ("CFO-05",), None),
        ("收到设备款", (), None),
        ("支付货款", ("CFO-04",), 25),
        ("收到货款", ("CFO-01",), 25),
        ("支付购买原材料", ("CFO-04",), 45),
        ("支付原材料采购款", ("CFO-04",), None),
        ("缴纳分红个税", ("CFF-05",), 45),
        ("缴纳工资个税", ("CFO-05",), 45),
        ("支付履约保证金", ("CFO-07",), None),
        ("支付投资活动保证金", ("CFI-09",), None),
        ("收到股利", ("CFI-02",), None),
        ("收到理财本金", ("CFI-01",), 45),
        ("收到理财产品本金", ("CFI-01",), 45),
        ("收到转让长期股权投资款", ("CFI-01",), 45),
        ("收到投资收益和理财本金", ("CFI-01", "CFI-02"), 10),
        ("支付日常经营水电费", ("CFO-07",), 45),
        ("支付日常经营手续费", ("CFO-07",), 45),
        ("支付销售佣金", ("CFO-07",), 45),
        ("支付建设自用厂房工程设计费", ("CFI-06",), 25),
        ("收到货款未开发票", ("CFO-01",), 25),
        ("支付员工工资，预计下月支付奖金", ("CFO-05",), None),
        ("收到货款，保证金待退", ("CFO-01",), None),
        ("支付外包有限公司员工工资", ("CFO-05",), 45),
        ("支付长期待摊费用装修款", ("CFI-06",), None),
        ("支付投资本金", ("CFI-07",), 45),
        ("收到借款", (), None),
        ("收到退回借款", (), None),
        ("收到股东退回借款", (), None),
        ("收到借款退回", (), None),
        ("收到银行借款", ("CFF-02",), 25),
        ("收到股东借款", ("CFF-02",), None),
        ("收到员工归还借款", ("CFO-03",), None),
        ("支付借款利息", ("CFF-05",), None),
        ("偿还借款本金", ("CFF-04",), None),
        ("支付采购款", (), None),
        ("支付商品采购款", ("CFO-04",), 25),
        ("支付原材料采购款", ("CFO-04",), 25),
        ("支付采购原材料款", ("CFO-04",), 25),
        ("支付采购货款", ("CFO-04",), 25),
        ("监理费", (), None),
        ("工程设计费", (), None),
        ("支付监理费", (), None),
        ("自建工程监理费", ("CFI-06",), None),
        ("支付收购子公司设备款", (), None),
        ("支付人员薪酬", (), None),
        ("支付人工薪酬", (), None),
        ("支付职工薪酬", ("CFO-05",), None),
        ("支付员工薪酬", ("CFO-05",), None),
        ("支付奖金", (), None),
        ("支付节日福利", (), None),
        ("支付承销服务费", (), None),
        ("支付债券承销服务费", ("CFF-06",), None),
        ("支付债券发行服务费", ("CFF-06",), None),
        ("支付银行存款利息", (), None),
        ("收到银行存款利息", ("CFO-03",), 45),
        ("支付审计费", ("CFO-07",), 25),
        ("审计费", ("CFO-07",), None),
        ("融资顾问费", ("CFF-06",), None),
        ("并购咨询费", ("CFI-07",), None),
        ("支付货款用于日常经营", ("CFO-04",), None),
    ),
)
def test_review_preserved_and_scoped_expectations(
    on_rules: dict, summary: str, expected: tuple[str, ...], quality: int | None
) -> None:
    result = analyze_summary(summary, on_rules)
    assert result.candidate_item_ids == expected
    if quality is not None:
        assert result.quality.value == quality
    if expected == ():
        assert result.status == "rule_complete"
        assert result.unexplained_spans == ()


@pytest.mark.parametrize(
    ("summary", "expected"),
    (
        ("收到股权投资款", ()),
        ("收到债权投资款", ()),
        ("收到投资人投资款", ()),
        ("退还投资款", ()),
        ("退回投资款", ()),
        ("收到个人借款本金", ()),
        ("支付归还本金", ()),
        ("收到银行利息", ()),
        ("收到押金", ()),
        ("支付合同押金", ()),
        ("支付票据保证金", ()),
        ("支付银行承兑汇票保证金", ()),
        ("支付生产线设备款", ()),
        ("支付自用设备款", ("CFI-06",)),
        ("收到采购货款", ()),
        ("收到供应商材料款", ()),
        ("支付材料款", ("CFO-04",)),
        ("收到商品款", ("CFO-01",)),
        ("支付转让营业单位设备款", ()),
        ("取得发票", ()),
        ("收到单据", ()),
        ("收到股利个人所得税", ()),
        ("收到分红个人所得税", ()),
        ("支付证券发行手续费", ()),
        ("支付中介费", ()),
        ("收到审计费", ()),
        ("支付债券承销佣金", ()),
        ("支付律师费", ("CFO-07",)),
        ("支付客户项目监理费", ()),
        ("支付矿山作业费", ()),
        ("支付生产用矿山作业费", ("CFO-04",)),
        ("收到维修保养费", ()),
        ("收到客户项目安装服务费", ()),
        ("支付客户项目安装服务费", ("CFO-04",)),
        ("支付出版发行服务费", ()),
        ("支付供应商奖金", ()),
        ("支付代发工资", ()),
        ("代供应商缴纳税费", ()),
        ("支付车辆购置税", ()),
        ("收到车辆购置税", ()),
        ("支付自用车辆购置税", ("CFI-06",)),
        ("支付耕地占用税", ()),
        ("转付退税款", ()),
        ("支付办公电费", ("CFO-07",)),
        ("收到水电费", ()),
        ("收到代转物业费", ()),
        ("收到会务费", ()),
        ("收到餐费", ()),
        ("收到退回的住宿费", ("CFO-03",)),
        ("拟支付货款", ()),
        ("可能支付货款", ()),
        ("预计支付原材料", ()),
        ("收到货款单据", ()),
        ("收到代收货款", ()),
        ("收到代收材料款", ()),
    ),
)
def test_generalized_object_action_patterns(on_rules: dict, summary: str, expected: tuple[str, ...]) -> None:
    result = analyze_summary(summary, on_rules)
    assert result.candidate_item_ids == expected
    assert result.status == "rule_complete"
    assert result.unexplained_spans == ()


def test_purchase_relation_not_orphaned_when_object_demoted(on_rules: dict) -> None:
    result = analyze_summary("支付采购货款，拟支付其他款", on_rules)
    assert analyze_summary("支付采购款", on_rules).candidate_item_ids == ()
    assert "CFO-04" not in analyze_summary("拟支付采购款", on_rules).candidate_item_ids
    assert "CFI-06" in analyze_summary("支付设备款用于固定资产建设", on_rules).candidate_item_ids
    assert result.candidate_item_ids == ("CFO-04",)


def test_unspecified_object_is_internal_and_model_enum_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "1")
    on_rules = load_summary_rules(ROOT)
    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "0")
    off_rules = load_summary_rules(ROOT)

    assert _allowed_values(on_rules) == _allowed_values(off_rules)
    assert "unspecified_object" not in _allowed_values(on_rules).get("business_object", set())
    for section in on_rules["lexicons"].values():
        for entry in section:
            assert entry["value"] != "unspecified_object"
    assert on_rules["candidate_rules"] == off_rules["candidate_rules"]
    assert on_rules["quality_rules"] == off_rules["quality_rules"]
    assert on_rules["schema_version"] == off_rules["schema_version"] == "1.6.0"

    for summary in [c[1] for c in CASES] + [c[2] for c in CASES] + [
        "支付投资本金", "收回投资本金", "支付长期待摊费用装修款",
        "收到借款", "收到退回借款", "收到股东退回借款", "收到借款退回", "支付采购款",
        "监理费", "工程设计费", "支付收购子公司设备款", "支付人员薪酬", "支付人工薪酬",
    ]:
        off_result = analyze_summary(summary, off_rules)
        assert off_result.candidate_item_ids == (), summary
        assert not any(
            span.source == "rule" and span.slot in {"cash_action", "business_object", "business_relation"}
            for span in off_result.spans
        ), summary

    bare = analyze_summary("收到投资款", off_rules)
    merged = merge_summary_agent_slots(
        bare,
        {
            "outcome": "resolved",
            "spans": [
                {"slot": "cash_action", "value": "inflow", "text": "收到", "start": 0, "end": 2},
                {
                    "slot": "business_object",
                    "value": "investment_principal",
                    "text": "投资款",
                    "start": 2,
                    "end": 5,
                },
            ],
        },
        off_rules,
    )
    assert merged.status == "agent_complete"
    assert merged.candidate_item_ids == ("CFI-01",)


def test_on_mode_agent_facts_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    from cashflow_direct.summary_semantics import _Fact, _analyze

    monkeypatch.setenv(DICTIONARY_MATCHING_ENV, "1")
    rules = load_summary_rules(ROOT)
    agent_facts = (
        _Fact("business_object", "investment_principal", "投资款", 2, 5, "agent"),
    )
    merged = _analyze("收到投资款", rules, agent_facts)
    assert "CFI-01" in merged.candidate_item_ids
