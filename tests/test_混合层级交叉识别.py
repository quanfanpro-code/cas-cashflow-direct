from __future__ import annotations

from pathlib import Path

from openpyxl import Workbook

from cashflow_direct.normalization import normalize_dataset
from cashflow_direct.semantic_mapping import (
    ColumnMapping,
    DatasetMapping,
    _cross_proved_level_roles,
    infer_dataset_mapping,
)
from cashflow_direct.workbook_structure import HeaderBand, SheetSnapshot, scan_workbook


def _candidate(column: int, role: str) -> ColumnMapping:
    letter = chr(ord("A") + column - 1)
    return ColumnMapping(role, column, letter, (), f"{letter}1", 10)


def _candidates() -> dict[str, list[ColumnMapping]]:
    return {
        "account_level1_code": [_candidate(1, "account_level1_code")],
        "account_level1": [_candidate(2, "account_level1")],
        "account_code": [_candidate(3, "account_code")],
        "account_name": [_candidate(4, "account_name")],
    }


def _roles_for(rows: list[tuple[str, str, str, str]]):
    # 列序：一级编码、一级名称、明细编码、明细名称
    sheet_rows = (("一级编码", "一级名称", "科目编码", "科目名称"), *rows)
    snapshot = SheetSnapshot("合成账", sheet_rows, (), ())
    band = HeaderBand("合成账", 1, 1, 10)
    return _cross_proved_level_roles(snapshot, band, _candidates())


def test_直接用一级与明细行混合可交叉证明() -> None:
    rows = [
        ("1002", "银行存款", "1002.01", "基本户"),
        ("1002", "银行存款", "1002", "银行存款"),
        ("1122", "应收账款", "1122.09", "华东客户"),
        ("1122", "应收账款", "1122", "应收账款"),
    ]
    roles = _roles_for(rows)
    assert {key: value.column_index for key, value in roles.items()} == {
        "account_level1_code": 1,
        "account_code": 3,
        "account_level1": 2,
        "account_name": 4,
    }


def test_仅直接用一级无层级证据不交叉证明() -> None:
    rows = [
        ("1002", "银行存款", "1002", "银行存款"),
        ("1122", "应收账款", "1122", "应收账款"),
    ]
    assert _roles_for(rows) == {}


def test_超过前八行的后续冲突与同码不同名拒绝自动选列() -> None:
    base = [
        ("1002", "银行存款", f"1002.{index:02d}", f"账户{index}")
        for index in range(1, 10)
    ]
    later_parent_conflict = [*base, ("1003", "其他货币资金", "1002.01", "账户1")]
    assert _roles_for(later_parent_conflict) == {}

    later_name_conflict = [*base, ("1002", "银行存款", "1002.01", "另一个户名")]
    assert _roles_for(later_name_conflict) == {}

    later_prefix_conflict = [*base, ("1002", "银行存款", "6001.01", "非子级")]
    assert _roles_for(later_prefix_conflict) == {}


def test_同码不同名仍拒绝自动选列() -> None:
    rows = [
        ("1002", "银行存款", "1002.01", "基本户"),
        ("1002", "银行存款", "1002.01", "同名编码异名"),
        ("1002", "银行存款", "1002.02", "一般户"),
    ]
    assert _roles_for(rows) == {}


def test_混合账端到端自动分列与归一化(tmp_path: Path) -> None:
    source = tmp_path / "混合直接一级与明细.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "序时账"
    sheet.append(["摘要", "一级代码", "借方", "一级名称", "科目编码", "贷方", "科目名称", "日期", "凭证号"])
    sheet.append(["收货款甲", "A10", None, "银行存款", "A10.01", 100, "基本户", "2026-02-01", "记-1"])
    sheet.append(["直接一级收款", "A10", None, "银行存款", "A10", 50, "银行存款", "2026-02-02", "记-2"])
    sheet.append(["付货款乙", "B7", 200, "应收账款", "B7-09", None, "华东往来", "2026-02-03", "记-3"])
    sheet.append(["直接一级往来", "B7", 30, "应收账款", "B7", None, "应收账款", "2026-02-04", "记-4"])
    workbook.save(source)
    workbook.close()

    mapping = infer_dataset_mapping(scan_workbook(source))
    assert isinstance(mapping, DatasetMapping), mapping
    roles = mapping.role_to_column
    assert roles["account_level1"].column_index == 4
    assert roles["account_name"].column_index == 7
    assert roles["account_level1_code"].column_index == 2
    assert roles["account_code"].column_index == 5

    result = normalize_dataset(source, "F-MIXED", mapping)
    assert not result.errors
    assert [entry.account_name for entry in result.entries] == [
        "银行存款_基本户",
        "银行存款",
        "应收账款_华东往来",
        "应收账款",
    ]
    assert [entry.account_code for entry in result.entries] == ["A10.01", "A10", "B7-09", "B7"]
