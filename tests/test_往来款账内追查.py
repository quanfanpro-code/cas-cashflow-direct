"""往来款账内追查行为用例。

覆盖计划要求的场景：达到实际执行重要性、低一分、有明确矛盾、
同供应商两笔同额不同用途、明确引用历史凭证且唯一、来源范围不同、
两个付款尝试匹配同一笔欠款，以及从正常归类入口续作后结果与留痕一致。
只使用模拟序时账，不读取任何真实客户资料。
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

from openpyxl import Workbook, load_workbook

from cashflow_direct.pipeline import (
    confirm_cash_scope,
    run_classification,
    run_preflight,
)
from tests.fixture_factory import mark_dictionary_complete

# 实际执行重要性 50000 元，与 run_preflight 传入的阈值保持一致。
THRESHOLDS = ("100000", "50000", "5000")
HEADERS = [
    "日期", "凭证字", "凭证号", "摘要", "科目编码", "科目",
    "借方", "贷方", "流量金额", "现流项目",
]
ORIG_CFO07 = "支付其他与经营活动有关的现金"


def _history_equipment_rows(voucher_no: str, date: str, account: str, code: str, amount) -> list:
    # 历史欠款凭证：借方购建设备，贷方形成往来欠款。
    return [
        [date, "记", voucher_no, "购入生产设备", "1604", "在建工程_生产线设备", amount, None, None, ""],
        [date, "记", voucher_no, "购入生产设备", code, account, None, amount, None, ""],
    ]


def _payment_rows(voucher_no: str, date: str, account: str, code: str, amount, summary: str) -> list:
    # 付款凭证：贷方银行存款（现金流出），借方清偿同一往来明细。
    return [
        [date, "记", voucher_no, summary, "1002", "银行存款", None, amount, amount, ORIG_CFO07],
        [date, "记", voucher_no, summary, code, account, amount, None, None, ""],
    ]


def _write_ledger(path: Path, rows, *, sheet_name: str = "序时账", balances=None) -> Path:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = sheet_name
    sheet.append(HEADERS)
    for row in rows:
        sheet.append(list(row))
    if balances is not None:
        balance_sheet = workbook.create_sheet("现金余额资料")
        balance_sheet.append(["项目", "金额"])
        balance_sheet.append(["期初现金及现金等价物余额", balances[0]])
        balance_sheet.append(["汇率变动对现金及现金等价物的影响", 0])
        balance_sheet.append(["期末现金及现金等价物余额", balances[1]])
    workbook.save(path)
    workbook.close()
    return path


def _run_pipeline(tmp_path: Path, files, balances) -> Path:
    """按正常归类入口跑完 preflight、现金范围、科目语义和分类。"""
    preflight = run_preflight(files, THRESHOLDS, tmp_path)
    confirm_cash_scope(preflight.run_dir, dict(preflight.recommended_cash_decisions))
    mark_dictionary_complete(preflight.run_dir)
    run_classification(preflight.run_dir)
    return preflight.run_dir


def _load_state(run_dir: Path) -> dict:
    return json.loads(
        (run_dir / "计算留痕数据" / "运行状态.json").read_text(encoding="utf-8-sig")
    )


def _trace_rows(run_dir: Path) -> list | None:
    """读取往来款账内追查留痕；文件不存在返回 None，表示完全未触发追查。"""
    path = run_dir / "计算留痕数据" / "往来款账内追查留痕.jsonl"
    if not path.is_file():
        return None
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8-sig").splitlines()
        if line.strip()
    ]


def test_threshold_payment_with_unique_voucher_reference_binds_history(tmp_path: Path) -> None:
    # 付款恰好达到实际执行重要性，摘要明确引用账内凭证记5且唯一：绑定历史欠款，
    # 历史业务性质补足对方科目路径侧证据，改列仍按统一行动表进入AI复核。
    rows = [
        *_history_equipment_rows("5", "2026/1/2", "其他应付款_华兴公司", "2241", 50000),
        *_payment_rows("9", "2026/1/5", "其他应付款_华兴公司", "2241", 50000, "付往来款，对应记5"),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        source = _write_ledger(root / "往来账.xlsx", rows, balances=(100000, 50000))
        run_dir = _run_pipeline(root, [source], THRESHOLDS)

        state = _load_state(run_dir)
        decision = state["decisions"][0]
        assert decision["account_path_candidate_item_ids"] == ["CFI-06"]
        assert decision["account_path_quality"] == 45
        assert decision["evidence_score"] == 45
        assert decision["system_item_id"] == "CFI-06"
        assert decision["original_item_state"] == "conflicts"
        # 默认自动修改门槛70：单来源45分不自动改列，走既有AI复核。
        assert decision["decision_action"] == "ai_review"
        assert decision["resolved"] is False
        assert decision["matched_rule_id"].startswith("PAYABLE-TRACE")

        rows_out = _trace_rows(run_dir)
        assert rows_out and len(rows_out) == 1
        record = rows_out[0]
        assert record["结论"] == "明确匹配"
        assert record["付款金额分"] == 5_000_000
        assert record["历史凭证号"] == "5"
        assert record["历史业务项目"] == "CFI-06"
        assert record["历史证据质量"] == 45

        # 追查不制造现金金额：现金合计仍等于付款本身。
        assert state["classification_summary"]["cash_delta_cent"] == -5_000_000
        assert len(state["components"]) == 1


def test_payment_one_cent_below_performance_keeps_original_without_trace(tmp_path: Path) -> None:
    # 低一分且无明确矛盾：保留原项目，完全不触发历史追查。
    amount = 49999.99
    rows = [
        *_history_equipment_rows("5", "2026/1/2", "其他应付款_华兴公司", "2241", amount),
        *_payment_rows("9", "2026/1/5", "其他应付款_华兴公司", "2241", amount, "付往来款，对应记5"),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        source = _write_ledger(root / "往来账.xlsx", rows, balances=(100000, 50000.01))
        run_dir = _run_pipeline(root, [source], THRESHOLDS)

        assert _trace_rows(run_dir) is None
        state = _load_state(run_dir)
        decision = state["decisions"][0]
        assert decision["candidate_status"] == "no_candidate"
        assert decision["evidence_score"] == 0
        assert decision["decision_action"] == "automatic_keep"
        assert decision["resolved"] is True
        assert decision["system_item_id"] == "CFO-07"


def test_conflicting_payment_below_threshold_traces_and_confirms_history(tmp_path: Path) -> None:
    # 低于门槛但存在明确矛盾（原表其他经营 vs 路径设备款）：触发追查并对应历史凭证；
    # 证据45分低于默认门槛，M1档按行动表自动保留原项目，不自动改列。
    rows = [
        *_history_equipment_rows("5", "2026/1/2", "应付账款_应付设备款", "2202", 30000),
        *_payment_rows("9", "2026/1/5", "应付账款_应付设备款", "2202", 30000, "付往来款，对应记5"),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        source = _write_ledger(root / "往来账.xlsx", rows, balances=(100000, 70000))
        run_dir = _run_pipeline(root, [source], THRESHOLDS)

        rows_out = _trace_rows(run_dir)
        assert rows_out and len(rows_out) == 1
        assert rows_out[0]["结论"] == "明确匹配"
        assert rows_out[0]["历史凭证号"] == "5"

        state = _load_state(run_dir)
        decision = state["decisions"][0]
        assert decision["account_path_candidate_item_ids"] == ["CFI-06"]
        assert decision["account_path_quality"] == 45
        assert decision["original_item_state"] == "conflicts"
        assert decision["decision_action"] == "automatic_keep"
        assert decision["resolved"] is True
        assert decision["system_item_id"] == "CFO-07"


def test_two_equal_payables_with_different_natures_are_never_paired_by_amount(tmp_path: Path) -> None:
    # 同一供应商两笔同额欠款（材料、设备），付款摘要未引用凭证：
    # 等额与日期相近只能缩小范围，不得猜配，也不产生改列证据。
    rows = [
        ["2026/1/2", "记", "2", "购入原材料", "1403", "原材料_钢材", 80000, None, None, ""],
        ["2026/1/2", "记", "2", "购入原材料", "2202", "应付账款_华兴公司", None, 80000, None, ""],
        *_history_equipment_rows("3", "2026/1/3", "应付账款_华兴公司", "2202", 80000),
        *_payment_rows("9", "2026/1/9", "应付账款_华兴公司", "2202", 80000, "付往来款"),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        source = _write_ledger(root / "往来账.xlsx", rows, balances=(200000, 120000))
        run_dir = _run_pipeline(root, [source], THRESHOLDS)

        rows_out = _trace_rows(run_dir)
        assert rows_out and len(rows_out) == 1
        assert rows_out[0]["结论"] == "保留线索"
        assert "未引用" in rows_out[0]["未定原因"]
        assert len(rows_out[0]["候选欠款行"]) == 2

        state = _load_state(run_dir)
        decision = state["decisions"][0]
        assert decision["account_path_candidate_item_ids"] in (None, [])
        assert decision["account_path_quality"] == 0
        assert "CFI-06" not in (decision["candidate_item_ids"] or [])


def test_reference_resolved_in_another_source_file_stays_a_clue(tmp_path: Path) -> None:
    # 付款引用的凭证只存在于另一来源文件：来源范围不同，不能确认同一序时账范围，
    # 只保留线索，不改列。
    payment_rows = _payment_rows(
        "9", "2026/1/5", "其他应付款_华兴公司", "2241", 50000, "付往来款，对应记5"
    )
    history_rows = _history_equipment_rows("5", "2026/1/2", "其他应付款_华兴公司", "2241", 50000)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        file_a = _write_ledger(
            root / "付款账.xlsx", payment_rows, balances=(100000, 50000)
        )
        file_b = _write_ledger(root / "历史账.xlsx", history_rows)
        run_dir = _run_pipeline(root, [file_a, file_b], THRESHOLDS)

        rows_out = _trace_rows(run_dir)
        assert rows_out and len(rows_out) == 1
        assert rows_out[0]["结论"] == "保留线索"
        assert "来源范围" in rows_out[0]["未定原因"]

        state = _load_state(run_dir)
        decision = state["decisions"][0]
        assert decision["account_path_quality"] == 0
        assert decision["account_path_candidate_item_ids"] in (None, [])


def test_second_payment_cannot_reuse_the_same_payable(tmp_path: Path) -> None:
    # 两笔付款都引用同一凭证记5：余额守恒只允许第一笔绑定，第二笔保留线索。
    rows = [
        *_history_equipment_rows("5", "2026/1/2", "其他应付款_华兴公司", "2241", 80000),
        *_payment_rows("9", "2026/1/6", "其他应付款_华兴公司", "2241", 80000, "付往来款，对应记5"),
        *_payment_rows("10", "2026/1/7", "其他应付款_华兴公司", "2241", 80000, "付往来款，对应记5"),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        source = _write_ledger(root / "往来账.xlsx", rows, balances=(200000, 40000))
        run_dir = _run_pipeline(root, [source], THRESHOLDS)

        rows_out = _trace_rows(run_dir)
        assert rows_out and len(rows_out) == 2
        matched = [row for row in rows_out if row["结论"] == "明确匹配"]
        clues = [row for row in rows_out if row["结论"] == "保留线索"]
        assert len(matched) == 1 and matched[0]["付款凭证号"] == "9"
        assert len(clues) == 1 and clues[0]["付款凭证号"] == "10"
        assert "占用" in clues[0]["未定原因"]

        state = _load_state(run_dir)
        decisions = {item["component_id"]: item for item in state["decisions"]}
        by_voucher = {}
        for component in state["components"]:
            by_voucher[component["voucher_no"]] = component["component_id"]
        first = decisions[by_voucher["9"]]
        second = decisions[by_voucher["10"]]
        assert first["account_path_quality"] == 45
        assert first["account_path_candidate_item_ids"] == ["CFI-06"]
        assert second["account_path_quality"] == 0
        assert second["account_path_candidate_item_ids"] in (None, [])


def test_rerun_from_cached_classification_keeps_results_and_trace(tmp_path: Path) -> None:
    # 正常归类入口续作：重复进入分类阶段走缓存，决定与追查留痕保持一致。
    rows = [
        *_history_equipment_rows("5", "2026/1/2", "其他应付款_华兴公司", "2241", 50000),
        *_payment_rows("9", "2026/1/5", "其他应付款_华兴公司", "2241", 50000, "付往来款，对应记5"),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        source = _write_ledger(root / "往来账.xlsx", rows, balances=(100000, 50000))
        preflight = run_preflight([source], THRESHOLDS, root)
        confirm_cash_scope(preflight.run_dir, dict(preflight.recommended_cash_decisions))
        mark_dictionary_complete(preflight.run_dir)
        run_classification(preflight.run_dir)

        state_before = _load_state(preflight.run_dir)
        trace_path = preflight.run_dir / "计算留痕数据" / "往来款账内追查留痕.jsonl"
        trace_before = trace_path.read_bytes()

        rerun = run_classification(preflight.run_dir)
        assert rerun.component_count == 1

        state_after = _load_state(preflight.run_dir)
        assert state_after["decisions"] == state_before["decisions"]
        assert trace_path.read_bytes() == trace_before
        assert state_after["payable_trace"]["matches"]


def test_voucher_reference_does_not_shorten_a_month_or_pick_one_of_two():
    from cashflow_direct.payable_trace import _referenced_voucher_no

    assert _referenced_voucher_no("付往来款，备注记12月") == ""
    assert _referenced_voucher_no("付往来款，对应记5及记6") == ""
    assert _referenced_voucher_no("付往来款，对应记-0005号凭证") == "0005"


def test_small_earlier_payment_still_reduces_the_confirmable_balance(tmp_path):
    account = "其他应付款_华兴公司"
    rows = [
        *_history_equipment_rows("5", "2026/1/2", account, "2241", 50000),
        *_payment_rows("8", "2026/1/5", account, "2241", 30000, "付往来款，对应记5"),
        *_payment_rows("9", "2026/1/6", account, "2241", 50000, "付往来款，对应记5"),
    ]
    source = _write_ledger(tmp_path / "序时账.xlsx", rows, balances=(200000, 120000))
    trace = _trace_rows(_run_pipeline(tmp_path, [source], THRESHOLDS))
    assert [(row["付款凭证号"], row["结论"]) for row in trace] == [("9", "保留线索")]


def test_mixed_historical_voucher_does_not_assign_an_unrelated_debit(tmp_path):
    account = "其他应付款_华兴公司"
    rows = [
        ["2026/1/2", "记", "5", "合并入账", "1604", "在建工程_生产线设备", 50000, None, None, ""],
        ["2026/1/2", "记", "5", "合并入账", "1221", "其他应收款_不明细", 50000, None, None, ""],
        ["2026/1/2", "记", "5", "合并入账", "2241", account, None, 50000, None, ""],
        ["2026/1/2", "记", "5", "合并入账", "2241", "其他应付款_另一公司", None, 50000, None, ""],
        *_payment_rows("9", "2026/1/6", account, "2241", 50000, "付往来款，对应记5"),
    ]
    source = _write_ledger(tmp_path / "序时账.xlsx", rows, balances=(200000, 150000))
    trace = _trace_rows(_run_pipeline(tmp_path, [source], THRESHOLDS))
    assert trace[0]["结论"] == "保留线索"


def test_reused_voucher_number_stays_ambiguous_even_if_only_one_amount_fits(tmp_path):
    account = "其他应付款_华兴公司"
    rows = [
        *_history_equipment_rows("5", "2026/1/2", account, "2241", 50000),
        *_history_equipment_rows("5", "2026/2/2", account, "2241", 10000),
        *_payment_rows("9", "2026/3/6", account, "2241", 50000, "付往来款，对应记5"),
    ]
    source = _write_ledger(tmp_path / "序时账.xlsx", rows, balances=(200000, 150000))
    trace = _trace_rows(_run_pipeline(tmp_path, [source], THRESHOLDS))
    assert trace[0]["结论"] == "保留线索"


def test_confirmed_history_survives_ai_review_of_a_generic_payment(tmp_path):
    from cashflow_direct.pipeline import import_ai_results

    account = "其他应付款_华兴公司"
    rows = [
        *_history_equipment_rows("5", "2026/1/2", account, "2241", 50000),
        *_payment_rows("9", "2026/1/6", account, "2241", 50000, "付往来款，对应记5"),
    ]
    source = _write_ledger(tmp_path / "序时账.xlsx", rows, balances=(200000, 150000))
    run_dir = _run_pipeline(tmp_path, [source], THRESHOLDS)
    state = _load_state(run_dir)
    assert state["decisions"][0]["evidence_score"] == 45
    task = state["ai_tasks"][0]
    unknown = {
        "candidate_item_id": "", "quality": "invalid", "basis_text": "",
        "classification_facts": [], "conflict": False,
    }
    path_review = {
        "candidate_item_id": "CFI-06", "quality": "weak", "basis_text": "其他应付款",
        "classification_facts": ["路径反映应付款结算"], "conflict": False,
    }
    result = {
        "task_id": task["task_id"], "component_id": task["component_id"],
        "summary": unknown, "account_path": path_review, "sources_independent": False,
        "business_conflict": False, "direction_status": "compatible",
        "reason": "付款凭证只显示普通往来结算", "alternative_item_ids": [], "note_ids": [],
        "review_round": "single", "reviewer_id": "审查人", "model_id": "测试",
        "reviewed_at": "2026-12-09T12:00:00+08:00", "prior_result_difference": "首轮复核",
    }
    payload = tmp_path / "模拟复核.jsonl"
    payload.write_text(json.dumps(result, ensure_ascii=False) + "\n", encoding="utf-8")
    import_ai_results(run_dir, payload)
    state = _load_state(run_dir)
    assert state["structured_ai_validation"]["valid_results"]
    decision = state["decisions"][0]
    assert decision["account_path_candidate_item_ids"] == ["CFI-06"]
    assert decision["evidence_score"] == 45
    assert decision["decision_action"] == "ai_double_followup_review"
    followups = [pending for pending in state["ai_tasks"] if pending["task_id"] != task["task_id"]]
    assert len(followups) == 2
    reviews = [
        {**result, "account_path": unknown, "task_id": followup["task_id"],
         "review_round": round_name, "reviewer_id": f"独立复核{round_name}"}
        for followup, round_name in zip(followups, ("A", "B"), strict=True)
    ]
    from tests.互盲合成辅助 import run_with_proof
    ordered_reviews = sorted(reviews, key=lambda item: item["review_round"])
    for item in ordered_reviews:
        single_path = tmp_path / f"模拟互盲复核_{item['review_round']}.jsonl"
        payload = Path(single_path)
        payload.write_text(json.dumps(item, ensure_ascii=False) + "\n", encoding="utf-8")
        run_with_proof(run_dir, payload, [item], work_dir=tmp_path)
    decision = _load_state(run_dir)["decisions"][0]
    assert decision["account_path_quality"] == 45
    assert decision["account_path_candidate_item_ids"] == ["CFI-06"]
    assert decision["decision_action"] == "automatic_keep"
    assert decision["system_item_id"] == "CFO-07"
