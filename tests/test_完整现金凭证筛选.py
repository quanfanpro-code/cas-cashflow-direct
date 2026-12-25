"""现金相关完整凭证筛选：非现金凭证不进入业务构造后的分配与核验，且不漏对方指向现金的凭证。"""
from dataclasses import replace

import pytest

import cashflow_direct.components as components_module
from cashflow_direct.components import (
    NONCASH_SUMMARY_TERMS,
    build_cashflow_components,
    confirm_cash_scope,
    discover_cash_scope,
)
from tests.fixture_factory import _component_entry


def _sample_entries():
    rows = [
        # 完整现金凭证：1 行现金 + 2 行非现金对方，必须整组保留
        _component_entry(1, "V-CASH", "1002 银行存款_活期", debit_cent=11_300,
                         counterpart_name="应收账款", item="销售商品、提供劳务收到的现金",
                         retained_side="cash", summary="收销售货款"),
        _component_entry(2, "V-CASH", "主营业务收入_商品", credit_cent=10_000,
                         counterpart_name="银行存款", retained_side="counterpart",
                         summary="收销售货款"),
        _component_entry(3, "V-CASH", "应交税费_应交增值税_销项税额", credit_cent=1_300,
                         retained_side="counterpart", summary="收销售货款"),
        # 本凭证没有现金科目行，但对方科目指向纳入现金：不能漏掉
        _component_entry(4, "V-COUNTERPART-CASH", "1121 应收票据", credit_cent=5_000,
                         flow_amount_cent=5_000, item="销售商品、提供劳务收到的现金",
                         counterpart_name="1002 银行存款", retained_side="counterpart",
                         summary="票据到期收款"),
        # 纯内部划转：不产生业务组成，但现金行仍需一级核验状态
        _component_entry(5, "V-TRANSFER", "1002 银行存款甲", credit_cent=20_000,
                         counterpart_name="1002 银行存款乙", retained_side="cash",
                         summary="内部转款"),
        _component_entry(6, "V-TRANSFER", "1002 银行存款乙", debit_cent=20_000,
                         counterpart_name="1002 银行存款甲", retained_side="cash",
                         summary="内部转款"),
        # 已排除现金账户且带现金行标记：按既有规则跳过，不生成组件
        _component_entry(7, "V-EXCLUDED-CASH", "1012 其他货币资金_保证金", credit_cent=8_000,
                         flow_amount_cent=8_000, item="支付其他与经营活动有关的现金",
                         retained_side="cash", summary="保证金支出"),
        _component_entry(8, "V-EXCLUDED-CASH", "其他应付款_保证金", debit_cent=8_000,
                         flow_amount_cent=8_000, item="支付其他与经营活动有关的现金",
                         retained_side="counterpart", summary="保证金支出"),
        # 纯非现金凭证：带摘要标签、对方互指但均非现金，必须安全排除后续处理
        _component_entry(9, "V-NONCASH-1", "管理费用_办公费", debit_cent=3_000,
                         flow_amount_cent=3_000, item="购买商品、接受劳务支付的现金",
                         counterpart_name="应付账款", retained_side="counterpart",
                         summary=NONCASH_SUMMARY_TERMS[0]),
        _component_entry(10, "V-NONCASH-1", "应付账款_供应商", credit_cent=3_000,
                         counterpart_name="管理费用", retained_side="counterpart",
                         summary=NONCASH_SUMMARY_TERMS[0]),
        _component_entry(11, "V-NONCASH-2", "固定资产_设备", debit_cent=50_000,
                         counterpart_name="应付账款", retained_side="unknown",
                         summary="购置设备未付款"),
        _component_entry(12, "V-NONCASH-2", "应付账款_设备商", credit_cent=50_000,
                         counterpart_name="固定资产", retained_side="unknown",
                         summary="购置设备未付款"),
    ]
    single_sided = replace(
        _component_entry(13, "V-ONE-SIDED-FILE", "应收账款_客户", credit_cent=7_000,
                         flow_amount_cent=7_000, item="销售商品、提供劳务收到的现金",
                         counterpart_name="1002 银行存款_活期", retained_side="counterpart",
                         summary="单边现流明细"),
        source=replace(
            _component_entry(13, "V-ONE-SIDED-FILE", "应收账款_客户").source,
            file_id="ONE-SIDED-FILE",
        ),
    )
    rows.append(single_sided)
    return tuple(rows)


def _scope(entries):
    proposal = discover_cash_scope(entries)
    decisions = {
        candidate.account_key: "exclude" if candidate.account_key == "1012" else "include"
        for candidate in proposal.candidates
    }
    return confirm_cash_scope(proposal, decisions)


def _run(entries, scope):
    return build_cashflow_components(
        entries, scope, single_sided_file_ids=frozenset({"ONE-SIDED-FILE"})
    )


def test_纯非现金凭证省去后续处理且现金相关凭证整组保留(monkeypatch):
    entries = _sample_entries()
    scope = _scope(entries)
    seen = {}
    original_alloc = components_module._build_source_allocations
    original_check = components_module._check_counterpart_level1

    def spy_alloc(received_entries, *args, **kwargs):
        seen["alloc_ids"] = tuple(row.entry_id for row in received_entries)
        return original_alloc(received_entries, *args, **kwargs)

    def spy_check(received_entries, *args, **kwargs):
        seen["check_ids"] = tuple(row.entry_id for row in received_entries)
        return original_check(received_entries, *args, **kwargs)

    monkeypatch.setattr(components_module, "_build_source_allocations", spy_alloc)
    monkeypatch.setattr(components_module, "_check_counterpart_level1", spy_check)
    result = _run(entries, scope)

    expected_ids = {f"E{i}" for i in (1, 2, 3, 4, 5, 6, 13)}
    assert set(seen["alloc_ids"]) == expected_ids
    assert set(seen["check_ids"]) == expected_ids
    # 完整凭证不拆行：V-CASH 的非现金行也在后续来源核对范围内
    assert {"E1", "E2", "E3"} <= set(seen["check_ids"])

    # 对方科目指向现金的单边明细未被漏掉
    one_sided = [c for c in result.components if c.voucher_key == "V-COUNTERPART-CASH"]
    assert len(one_sided) == 1 and one_sided[0].cash_delta_cent == 5_000
    file_one_sided = [c for c in result.components if c.voucher_key == "V-ONE-SIDED-FILE"]
    assert len(file_one_sided) == 1 and file_one_sided[0].cash_delta_cent == 7_000
    # 内部划转与排除结果保持原样
    assert len(result.excluded_internal_transfers) == 2
    assert all(c.voucher_key not in {"V-NONCASH-1", "V-NONCASH-2", "V-EXCLUDED-CASH"}
               for c in result.components)
    # 内部划转现金行仍在一级核验里留痕
    assert {"E5", "E6"} <= {check.cash_entry_id for check in result.counterpart_level1_checks}


def test_筛选完整凭证与只传现金相关完整凭证结果完全一致():
    entries = _sample_entries()
    scope = _scope(entries)
    full_result = _run(entries, scope)
    cash_related_only = tuple(row for row in entries if int(row.entry_id[1:]) in {1, 2, 3, 4, 5, 6, 13})
    partial_result = _run(cash_related_only, scope)

    assert full_result.components == partial_result.components
    assert full_result.excluded_internal_transfers == partial_result.excluded_internal_transfers
    assert full_result.source_allocations == partial_result.source_allocations
    assert full_result.structure_requests == partial_result.structure_requests
    assert full_result.structure_plans == partial_result.structure_plans
    assert full_result.counterpart_level1_checks == partial_result.counterpart_level1_checks


def test_非现金凭证误传方案校验仍保持报错():
    entries = _sample_entries()
    scope = _scope(entries)
    with pytest.raises(ValueError, match="Agent 业务组成方案已过期"):
        build_cashflow_components(
            entries,
            scope,
            single_sided_file_ids=frozenset({"ONE-SIDED-FILE"}),
            structure_agent_plans={"V-NONCASH-2": {"groups": []}},
        )

def test_交错原始行在后续分配与核验中保持原顺序(monkeypatch):
    entries = (
        _component_entry(1, "V-A", "1002 银行存款", debit_cent=10_000, retained_side="cash"),
        _component_entry(2, "V-C", "应收账款", credit_cent=5_000, flow_amount_cent=5_000,
                         item="销售商品、提供劳务收到的现金", counterpart_name="1002 银行存款",
                         retained_side="counterpart"),
        _component_entry(3, "V-T", "1002 银行存款甲", credit_cent=2_000, retained_side="cash",
                         counterpart_name="1002 银行存款乙"),
        _component_entry(4, "V-B", "管理费用", debit_cent=1_000, retained_side="counterpart",
                         counterpart_name="应付账款"),
        _component_entry(5, "V-A", "主营业务收入", credit_cent=10_000, retained_side="counterpart"),
        _component_entry(6, "V-T", "1002 银行存款乙", debit_cent=2_000, retained_side="cash",
                         counterpart_name="1002 银行存款甲"),
        _component_entry(7, "V-B", "应付账款", credit_cent=1_000, retained_side="counterpart",
                         counterpart_name="管理费用"),
    )
    scope = confirm_cash_scope(
        discover_cash_scope(entries), {"1002": "include"}
    )
    seen = {}
    original_alloc = components_module._build_source_allocations
    original_check = components_module._check_counterpart_level1

    def spy_alloc(received_entries, *args, **kwargs):
        seen["alloc_ids"] = tuple(row.entry_id for row in received_entries)
        return original_alloc(received_entries, *args, **kwargs)

    def spy_check(received_entries, *args, **kwargs):
        seen["check_ids"] = tuple(row.entry_id for row in received_entries)
        return original_check(received_entries, *args, **kwargs)

    monkeypatch.setattr(components_module, "_build_source_allocations", spy_alloc)
    monkeypatch.setattr(components_module, "_check_counterpart_level1", spy_check)
    result = build_cashflow_components(entries, scope)

    expected_order = ("E1", "E2", "E3", "E5", "E6")
    assert seen["alloc_ids"] == expected_order
    assert seen["check_ids"] == expected_order
    assert len(result.excluded_internal_transfers) == 2
