from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from openpyxl import Workbook

from cashflow_direct.account_mapping import (
    build_account_mappings,
    load_standard_accounts,
    standardize_entries,
)
from cashflow_direct.normalization import normalize_dataset
from cashflow_direct.pipeline import confirm_cash_scope, confirm_mapping, run_preflight
from cashflow_direct.semantic_mapping import DatasetMapping, infer_dataset_mapping
from cashflow_direct.workbook_structure import scan_workbook


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _write_book(path: Path, headers: list[str], rows: list[list[object]]) -> None:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "序时账"
    sheet.append(headers)
    for row in rows:
        sheet.append(row)
    workbook.save(path)
    workbook.close()


def _load_state(run_dir: Path) -> dict[str, object]:
    return json.loads(
        (run_dir / "计算留痕数据" / "运行状态.json").read_text(encoding="utf-8-sig")
    )


def _db_rows(run_dir: Path, table: str) -> dict[str, str]:
    with sqlite3.connect(run_dir / "计算留痕数据" / "计算留痕.sqlite3") as connection:
        return dict(connection.execute(f'SELECT record_id, payload_json FROM "{table}"').fetchall())


def test_一级名称与明细及编码按语义分别保留(tmp_path: Path) -> None:
    source = tmp_path / "混合层级.xlsx"
    _write_book(
        source,
        ["对方科目编码", "科目名称", "日期", "凭证号", "摘要", "一级科目", "借方", "科目编码", "贷方", "对方科目名称", "一级科目编码"],
        [
            ["6001.01", "专用账户", "2026-01-05", "记-1", "收货款一", "银行存款", 100, "1002.01", None, "应收账款_客户甲", "1002"],
            ["6001.02", "专用账户", "2026-01-06", "记-2", "收货款二", "其他货币资金", 200, "1012.01", None, "应收账款_客户乙", "1012"],
        ],
    )
    mapping = infer_dataset_mapping(scan_workbook(source), overrides={"account_name": 2})
    assert isinstance(mapping, DatasetMapping)
    roles = mapping.role_to_column
    assert roles["account_name"].column_index == 2
    assert roles["account_level1"].column_index == 6
    assert roles["account_code"].column_index == 8
    assert roles["account_level1_code"].column_index == 11
    assert roles["counterpart_name"].column_index == 10

    result = normalize_dataset(source, "F1", mapping)
    assert not result.errors
    assert [entry.account_name for entry in result.entries] == [
        "银行存款_专用账户",
        "其他货币资金_专用账户",
    ]
    assert [entry.account_level1 for entry in result.entries] == ["银行存款", "其他货币资金"]
    assert [entry.account_code for entry in result.entries] == ["1002.01", "1012.01"]
    assert [entry.account_level1_code for entry in result.entries] == ["1002", "1012"]
    assert [entry.counterpart_name for entry in result.entries] == ["应收账款_客户甲", "应收账款_客户乙"]

    records = build_account_mappings(
        [path for entry in result.entries for path in (entry.account_name, entry.counterpart_name)],
        load_standard_accounts(PROJECT_ROOT),
    )
    assert {record.original_level1 for record in records} == {
        "银行存款",
        "其他货币资金",
        "应收账款",
    }
    assert all(record.status == "confirmed" for record in records)
    standardized = standardize_entries(
        result.entries, {item.original_level1: item for item in records}
    )
    assert [entry.account_name for entry in standardized] == [
        "银行存款_专用账户",
        "其他货币资金_专用账户",
    ]


def test_已有完整路径不重复且兼容单列旧格式(tmp_path: Path) -> None:
    full_path_book = tmp_path / "完整路径.xlsx"
    _write_book(
        full_path_book,
        ["一级科目", "科目编码", "科目名称", "摘要", "借方", "贷方", "日期", "凭证号"],
        [
            ["银行存款", "1002", "银行存款_基本户", "结息", 10, None, "2026-01-01", "记-1"],
            ["应收账款", "1122", "应收账款_客户甲", "回款", 20, None, "2026-01-02", "记-2"],
        ],
    )
    mapping = infer_dataset_mapping(scan_workbook(full_path_book))
    assert isinstance(mapping, DatasetMapping)
    result = normalize_dataset(full_path_book, "F2", mapping)
    assert [entry.account_name for entry in result.entries] == ["银行存款_基本户", "应收账款_客户甲"]

    single_book = tmp_path / "单列旧格式.xlsx"
    _write_book(
        single_book,
        ["日期", "凭证号", "摘要", "科目", "借方", "贷方"],
        [["2026-01-01", "记-1", "结息", "银行存款_基本户", 10, None]],
    )
    single_mapping = infer_dataset_mapping(scan_workbook(single_book))
    assert isinstance(single_mapping, DatasetMapping)
    single_result = normalize_dataset(single_book, "F3", single_mapping)
    assert single_result.entries[0].account_name == "银行存款_基本户"


def test_对方科目名称编码不被当成主科目(tmp_path: Path) -> None:
    source = tmp_path / "仅对方科目.xlsx"
    _write_book(
        source,
        ["日期", "凭证号", "摘要", "对方科目编码", "对方科目名称", "借方", "贷方"],
        [["2026-01-01", "记-1", "付款", "1122.01", "应收账款_客户甲", 50, None]],
    )
    mapping = infer_dataset_mapping(scan_workbook(source))
    assert isinstance(mapping, DatasetMapping)
    roles = mapping.role_to_column
    assert roles["counterpart_name"].column_index == 5
    for main_role in ("account_name", "account_code", "account_level1", "account_level1_code"):
        assert main_role not in roles


def test_明确一级与完整路径矛盾报来源(tmp_path: Path) -> None:
    source = tmp_path / "层级矛盾.xlsx"
    _write_book(
        source,
        ["日期", "凭证号", "科目名称", "摘要", "一级科目", "借方", "贷方"],
        [["2026-01-01", "记-1", "应收账款_客户甲", "收款", "银行存款", 100, None]],
    )
    mapping = infer_dataset_mapping(scan_workbook(source))
    assert isinstance(mapping, DatasetMapping)
    result = normalize_dataset(source, "F-CONFLICT", mapping)
    assert result.errors
    error = result.errors[0]
    assert error.source.sheet_name == "序时账"
    assert error.source.row_start == 2
    assert error.source.cell_range == "C2"
    assert "银行存款" in error.message and "应收账款" in error.message
    assert "C2" in error.message

    preflight = run_preflight([source], (2_200_000, 1_100_000, 55_000), tmp_path / "输出矛盾")
    state = _load_state(preflight.run_dir)
    traced = [item for item in state["normalization_issues"] if item["kind"] == "错误"]
    assert traced and traced[0]["cell"] == "C2"


def test_编码对应关系冲突报来源且不限编码长度(tmp_path: Path) -> None:
    source = tmp_path / "编码冲突.xlsx"
    _write_book(
        source,
        ["一级科目", "科目名称", "借方", "贷方", "摘要", "日期", "凭证号", "科目编码"],
        [
            ["银行存款", "银行存款_基本户", 100, None, "收款", "2026-01-01", "记-1", "C77.9001"],
            ["应收账款", "应收账款_客户甲", None, 100, "冲销", "2026-01-02", "记-2", "C77.9001"],
        ],
    )
    mapping = infer_dataset_mapping(scan_workbook(source))
    assert isinstance(mapping, DatasetMapping)
    assert mapping.role_to_column["account_code"].column_index == 8
    result = normalize_dataset(source, "F-CODE", mapping)
    assert result.errors
    error = result.errors[0]
    assert error.source.cell_range == "H3"
    assert error.source.row_start == 3
    assert "H2" in error.message and "C77.9001" in error.message


def test_confirm_mapping改选重新归一化并刷新数据库与后续映射(tmp_path: Path) -> None:
    source = tmp_path / "改选账.xlsx"
    _write_book(
        source,
        ["日期", "凭证号", "摘要", "一级科目", "借方", "贷方", "科目名称"],
        [
            ["2026-01-01", "记-1", "收货款", "应收账款", None, 100, "客户甲"],
            ["2026-01-01", "记-1", "收货款", "银行存款", 100, None, "人民币"],
        ],
    )
    preflight = run_preflight([source], (2_200_000, 1_100_000, 55_000), tmp_path / "输出")
    assert preflight.status == "waiting_mapping"
    run_dir = preflight.run_dir
    state = _load_state(run_dir)
    file_id = str(state["files"][0]["file_id"])
    question = next(item for item in state["mapping_questions"] if item["role"] == "account_name")
    assert question["recommended"] == "G"
    full_key = f"{file_id}:序时账:account_name"

    first = confirm_mapping(run_dir, {full_key: "D"})
    assert first.status == "completed"
    state = _load_state(run_dir)
    assert {item["account_name"] for item in state["entries"]} == {"应收账款", "银行存款"}

    reselected = confirm_mapping(run_dir, {full_key: "G"})
    assert reselected.status == "completed"
    state = _load_state(run_dir)
    assert {item["account_name"] for item in state["entries"]} == {
        "应收账款_客户甲",
        "银行存款_人民币",
    }
    assert {item["original_level1"] for item in state["account_mapping_records"]} == {
        "应收账款",
        "银行存款",
    }
    assert state["mappings"][0]["roles"]["account_name"] == "G"
    db_entries = _db_rows(run_dir, "source_entry")
    assert len(db_entries) == len(state["entries"])
    assert {json.loads(v)["account_name"] for v in db_entries.values()} == {
        "应收账款_客户甲",
        "银行存款_人民币",
    }
    db_mappings = _db_rows(run_dir, "field_mapping")
    assert len(db_mappings) == len(state["mappings"])

    confirm_cash_scope(run_dir, state["recommended_cash_decisions"])
    scoped = _load_state(run_dir)
    assert "cash_scope" in scoped and scoped["stage"] == "cash_scope_confirmed"

    repeat = confirm_mapping(run_dir, {full_key: "G"})
    assert repeat.status == "completed"
    after_repeat = _load_state(run_dir)
    assert after_repeat["stage"] == "cash_scope_confirmed"
    assert after_repeat["cash_scope"] == scoped["cash_scope"]
    assert after_repeat["entries"] == scoped["entries"]

    with pytest.raises(RuntimeError, match="新建运行目录|重新预检"):
        confirm_mapping(run_dir, {full_key: "D"})
    after_refuse = _load_state(run_dir)
    assert after_refuse == after_repeat
    assert _db_rows(run_dir, "source_entry") == db_entries


def test_一级编码同义词与父子编码交叉证明自动分开识别(tmp_path: Path) -> None:
    source = tmp_path / "同义编码合成账.xlsx"
    _write_book(
        source,
        ["摘要", "一级代码", "借方", "一级名称", "科目编码", "贷方", "科目名称", "日期", "凭证号"],
        [
            ["收货款甲", "A10", None, "银行存款", "A10.01", 100, "基本户", "2026-02-01", "记-1"],
            ["付货款乙", "B7", 200, "应收账款", "B7-09", None, "华东往来", "2026-02-02", "记-2"],
            ["收货款丙", "A10", None, "银行存款", "A10.02", 50, "一般户", "2026-02-03", "记-3"],
        ],
    )
    mapping = infer_dataset_mapping(scan_workbook(source))
    assert isinstance(mapping, DatasetMapping)
    roles = mapping.role_to_column
    assert roles["account_level1"].column_index == 4
    assert roles["account_name"].column_index == 7
    assert roles["account_level1_code"].column_index == 2
    assert roles["account_code"].column_index == 5

    result = normalize_dataset(source, "F-XPROOF", mapping)
    assert not result.errors
    assert [entry.account_name for entry in result.entries] == [
        "银行存款_基本户",
        "应收账款_华东往来",
        "银行存款_一般户",
    ]
    assert [entry.account_level1 for entry in result.entries] == ["银行存款", "应收账款", "银行存款"]
    assert [entry.account_code for entry in result.entries] == ["A10.01", "B7-09", "A10.02"]
    assert [entry.account_level1_code for entry in result.entries] == ["A10", "B7", "A10"]


def test_一级名称与一级代码同义表头自动识别(tmp_path: Path) -> None:
    source = tmp_path / "一级编码名称表头.xlsx"
    _write_book(
        source,
        ["日期", "凭证号", "摘要", "一级编码", "一级名称", "科目编码", "科目名称", "借方", "贷方"],
        [
            ["2026-03-01", "记-1", "收款一", "C77", "其他货币资金", "C77.9001", "保证金户", 10, None],
            ["2026-03-02", "记-2", "收款二", "K3", "短期借款", "K3002", "信用借款户", None, 20],
            ["2026-03-03", "记-3", "付款三", "C77", "其他货币资金", "C77.9002", "冻结户", 5, None],
        ],
    )
    mapping = infer_dataset_mapping(scan_workbook(source))
    assert isinstance(mapping, DatasetMapping)
    roles = mapping.role_to_column
    assert roles["account_level1_code"].column_index == 4
    assert roles["account_level1"].column_index == 5
    assert roles["account_code"].column_index == 6
    assert roles["account_name"].column_index == 7
