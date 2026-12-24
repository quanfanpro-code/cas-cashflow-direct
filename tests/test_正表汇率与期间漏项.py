from __future__ import annotations

import json
from pathlib import Path

import pytest
from openpyxl import Workbook

from cashflow_direct.classification import load_rule_pack
from cashflow_direct.pipeline import (
    confirm_cash_scope,
    confirm_mapping,
    run_classification,
    run_preflight,
)
from cashflow_direct.statement import (
    ExistingStatementResult,
    _resolved_sheet_rows as pipe_resolve_rows,
    detect_statement_sheets,
    parse_existing_statement,
    statement_period_end,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
RULES = load_rule_pack(PROJECT_ROOT)
_SECTIONS = ("经营活动", "投资活动", "筹资活动")


def _state(run_dir: Path) -> dict[str, object]:
    return json.loads((run_dir / "计算留痕数据" / "运行状态.json").read_text(encoding="utf-8-sig"))


def _standard_rows(omit: set[str] | None = None, rename: dict[str, str] | None = None) -> list[list[object]]:
    omit = omit or set()
    rename = rename or {}
    rows: list[list[object]] = []
    for sec in _SECTIONS:
        rows.append([f"{sec}产生的现金流量：", None, None, None])
        for item in RULES.statement_items:
            if item.section == sec and item.item_id not in omit:
                rows.append([rename.get(item.item_id, item.name), item.display_order, 1.0, 0.25])
    for item in RULES.statement_items:
        if item.section not in _SECTIONS and item.item_id not in omit:
            rows.append([rename.get(item.item_id, item.name), item.display_order, 1.0, 0.25])
    return rows


def _write_book(path: Path, sheets: dict[str, list[list[object]]]) -> Path:
    workbook = Workbook()
    first = True
    for title, rows in sheets.items():
        sheet = workbook.active if first else workbook.create_sheet()
        first = False
        sheet.title = title
        for row in rows:
            sheet.append(row)
    workbook.save(path)
    workbook.close()
    return path


def _statement_file(path: Path, rows: list[list[object]] | None = None, date_text: str = "2026-12-31") -> Path:
    return _write_book(
        path,
        {"现流正表": [["现金流量表"], [f"日期：{date_text}"], ["项目", "行次", "本期金额", "上期金额"], *(rows or _standard_rows())]},
    )


def _journal_rows(extra: bool = True) -> list[list[object]]:
    rows = [
        ["2026-01-10", "记-1", "收款", "1002 银行存款", 100, None],
        ["2026-01-10", "记-1", "收款", "主营业务收入", None, 100],
        ["2026-01-11", "记-2", "付款", "原材料", 40, None],
        ["2026-01-11", "记-2", "付款", "1002 银行存款", None, 40],
    ]
    if extra:
        rows += [
            ["2027-01-05", "记-3", "跨年收款", "1002 银行存款", 30, None],
            ["2027-01-05", "记-3", "跨年收款", "主营业务收入", None, 30],
        ]
    return rows


@pytest.mark.parametrize("alias", ["汇率变动对现金的影响", "汇率变动对现金及等价物的影响", "四、汇率变动对现金的影响"])
def test_汇率旧称简写与序号别名识别且空白零区分(tmp_path: Path, alias: str) -> None:
    for value, expected in ((0.0, 0), (None, None), (2.5, 250)):
        rows = _standard_rows(rename={"FX": alias})
        for row in rows:
            if row[0] == alias:
                row[2] = value
        path = _statement_file(tmp_path / f"{expected}_{len(alias)}.xlsx", rows)
        result = parse_existing_statement(path, RULES)
        assert isinstance(result, ExistingStatementResult), getattr(result, "sample_values", None)
        assert result.values["FX"] == expected


def test_日期只取选中工作表且普通账与空表不逐格解析公式(tmp_path: Path, monkeypatch) -> None:
    path = _write_book(
        tmp_path / "多表日期.xlsx",
        {
            "现流正表": [["现金流量表"], ["2026年11月30日"], ["项目", "行次", "本期金额", "上期金额"], *_standard_rows()],
            "无关日期表": [["补充说明", "2027年12月31日"], ["项目", "金额"], ["备注", 1]],
            "空白表": [],
        },
    )
    assert statement_period_end(path, sheet_name="现流正表") == "2026-11-30"

    journal_path = _write_book(
        tmp_path / "带公式普通账.xlsx",
        {
            "序时账": [
                ["日期", "凭证号", "摘要", "项目", "科目", "借方", "贷方"],
                ["2026-01-01", "记-1", "收款", "普通说明", "银行存款", "=其他表!A1+1", 10],
            ],
            "空白表": [],
        },
    )
    called: list[str] = []
    original = pipe_resolve_rows

    def _spy(worksheet, formula_worksheet):
        called.append(worksheet.title)
        return original(worksheet, formula_worksheet)

    monkeypatch.setattr("cashflow_direct.statement._resolved_sheet_rows", _spy)
    detected = detect_statement_sheets(journal_path, RULES)
    assert detected["序时账"] is None and detected["空白表"] is None
    assert "序时账" not in called and "空白表" not in called


def test_有歧义疑似正表仍独立做期间检查且不猜现金影响(tmp_path: Path) -> None:
    journal = _write_book(tmp_path / "序时账.xlsx", {"序时账": [["日期", "凭证号", "摘要", "科目", "借方", "贷方"], *_journal_rows()]})
    ambiguous = _statement_file(tmp_path / "缺项疑似正表.xlsx", _standard_rows(omit={"CFI-07"}))
    preflight = run_preflight([journal, ambiguous], (100000, 50000, 1000), tmp_path / "输出歧义")
    state = _state(preflight.run_dir)
    assert state["period_check"] is not None
    assert state["period_check"]["period_end"] == "2026-12-31"
    assert state["period_check"]["count"] == 2
    assert state["period_check"]["cash_impact_cent"] is None
    assert len(state["out_of_period_entries"]) == 2
    assert all(item["voucher_date"][:4] == "2026" for item in state["entries"])


def _preflight_with_candidate_and_balance(tmp_path: Path, opening_current=99.0):
    rows = _standard_rows()
    for row in rows:
        if row[0] == "加：期初现金及现金等价物余额":
            row[2] = opening_current
    statement = _statement_file(tmp_path / "候选正表.xlsx", rows)
    journal = _write_book(
        tmp_path / "带余额账.xlsx",
        {
            "序时账": [["日期", "凭证号", "摘要", "科目", "借方", "贷方"], *_journal_rows()],
            "现金余额资料": [
                ["项目", "金额"],
                ["期初现金及现金等价物余额", 1000],
                ["期末现金及现金等价物余额", 1080],
                ["汇率变动对现金及现金等价物的影响", 5],
            ],
        },
    )
    preflight = run_preflight([journal, statement], (100000, 50000, 1000), tmp_path / "预检输出")
    return preflight


def test_候选正表确认ignore后丢弃其余额和截止日并保留非正表余额(tmp_path: Path) -> None:
    preflight = _preflight_with_candidate_and_balance(tmp_path)
    assert preflight.status == "waiting_mapping"
    state = _state(preflight.run_dir)
    candidate = state["statement_candidates"][0]
    key = f"{candidate['file_id']}:statement:{candidate['sheet']}"
    confirm_mapping(preflight.run_dir, {key: "ignore"})
    after = _state(preflight.run_dir)
    assert after["existing_statement_path"] is None
    # 非正表余额资料（单位元转分）：期初1000元、期末1080元、汇率5元；不得残留候选正表的99元期初
    assert after["cash_balances"]["opening_cent"] == 100_000
    assert after["cash_balances"]["closing_cent"] == 108_000
    assert after["cash_balances"]["fx_cent"] == 500
    assert after["period_check"] is None
    assert after["out_of_period_entries"] == []
    assert len(after["entries"]) == 6


def test_候选正表确认use不用行次或上期填本期空白且支持非正表余额(tmp_path: Path) -> None:
    rows = _standard_rows()
    data_rows = [["项目", "No.", "本期金额", "上期金额"]]
    for row in rows:
        if row[0] == "加：期初现金及现金等价物余额":
            data_rows.append([row[0], row[1], None, 777.0])
        elif row[0] == "汇率变动对现金及现金等价物的影响":
            data_rows.append([row[0], row[1], None, row[3]])
        else:
            data_rows.append(row)
    statement = _write_book(
        tmp_path / "候选正表_期初空白.xlsx",
        {"现流正表": [["现金流量表"], ["2026-12-31"], *data_rows]},
    )
    journal = _write_book(
        tmp_path / "仅汇率余额账.xlsx",
        {
            "序时账": [["日期", "凭证号", "摘要", "科目", "借方", "贷方"], *_journal_rows(extra=False)],
            "汇率资料": [["项目", "金额"], ["汇率变动对现金的影响", 3]],
        },
    )
    preflight = run_preflight([journal, statement], (100000, 50000, 1000), tmp_path / "预检use")
    state = _state(preflight.run_dir)
    candidate = next(c for c in state["statement_candidates"] if Path(str(c["file"])).name == statement.name)
    key = f"{candidate['file_id']}:statement:{candidate['sheet']}"
    confirm_mapping(preflight.run_dir, {key: "use"})
    after = _state(preflight.run_dir)
    assert after["cash_balances"].get("opening_cent") is None
    assert after["cash_balances"]["fx_cent"] == 300
    assert after["period_check"]["period_end"] == "2026-12-31"


def test_分类前只提示实际缺失项并核对净增加与期末减期初(tmp_path: Path) -> None:
    def _run_with_balances(name: str, balance_rows: list[list[object]]) -> tuple[Path, object]:
        source = _write_book(
            tmp_path / f"{name}.xlsx",
            {
                "序时账": [["日期", "凭证号", "摘要", "科目", "借方", "贷方"], *_journal_rows(extra=False)],
                "现金余额资料": [["项目", "金额"], *balance_rows],
            },
        )
        preflight = run_preflight([source], (100000, 50000, 1000), tmp_path / f"{name}_out")
        confirm_cash_scope(preflight.run_dir, preflight.recommended_cash_decisions)
        return preflight.run_dir, preflight

    run_dir, _ = _run_with_balances(
        "只缺汇率",
        [["期初现金及现金等价物余额", 1000], ["期末现金及现金等价物余额", 1060]],
    )
    with pytest.raises(RuntimeError) as exc_info:
        run_classification(run_dir)
    msg = str(exc_info.value)
    assert "缺少" in msg and "汇率" in msg
    assert "缺少期初" not in msg and "缺少期末" not in msg

    bad_net_dir, _ = _run_with_balances(
        "净增加不符",
        [
            ["期初现金及现金等价物余额", 1000],
            ["期末现金及现金等价物余额", 1080],
            ["汇率变动对现金的影响", 0],
            ["现金及现金等价物净增加额", 120],
        ],
    )
    run_classification(bad_net_dir)
    bad_state = _state(bad_net_dir)
    assert bad_state["net_cash_check"] == {
        "net_cash_cent": 12_000,
        "closing_minus_opening_cent": 8_000,
        "difference_cent": 4_000,
    }
    assert any(item.get("code") == "NET_CASH_CHECK" for item in bad_state["normalization_issues"])
    assert bad_state["cash_balances"]["net_cash_cent"] == 12_000

    good_net_dir, _ = _run_with_balances(
        "净增加相符",
        [
            ["期初现金及现金等价物余额", 1000],
            ["期末现金及现金等价物余额", 1080],
            ["汇率变动对现金的影响", 0],
            ["现金及现金等价物净增加额", 80],
        ],
    )
    run_classification(good_net_dir)
    assert _state(good_net_dir)["net_cash_check"]["difference_cent"] == 0


def test_核对使用现金范围清理及期间清理后的现金行(tmp_path: Path) -> None:
    journal_rows = [
        *_journal_rows(extra=False),
        ["2026-01-12", "记-3", "保证金存入", "1012 其他货币资金", 500, None],
        ["2026-01-12", "记-3", "保证金存入", "应收账款", None, 500],
    ]
    source = _write_book(
        tmp_path / "含排除现金行账.xlsx",
        {
            "序时账": [["日期", "凭证号", "摘要", "科目", "借方", "贷方"], *journal_rows],
            "现金余额资料": [
                ["项目", "金额"],
                ["期初现金及现金等价物余额", 1000],
                ["期末现金及现金等价物余额", 1060],
                ["汇率变动对现金的影响", 0],
            ],
        },
    )
    preflight = run_preflight(
        [source], (100000, 50000, 1000), tmp_path / "清理out",
        statement_period_end="2026-12-31",
    )
    decisions = dict(preflight.recommended_cash_decisions)
    other_key = next(
        item["account_key"]
        for item in _state(preflight.run_dir)["cash_scope_proposal"]["candidates"]
        if "其他货币资金" in str(item["account_names"])
    )
    decisions[other_key] = "exclude"
    confirm_cash_scope(preflight.run_dir, decisions)
    run_classification(preflight.run_dir)
    state = _state(preflight.run_dir)
    # 只汇总纳入范围内的 1002 现金行净变动 60 元（剔除 1012 排除现金和期间外行），不倒挤
    assert state["rough_reconciliation"]["detail_sum_cent"] == 6_000
    assert state["rough_reconciliation"]["status"] == "相符"


def test_万元单位先精确换算再舍入到分及正表余额资料取数(tmp_path: Path) -> None:
    from cashflow_direct.money import yuan_to_cent
    from cashflow_direct.statement import _amount_to_cent, read_non_statement_cash_balances

    assert yuan_to_cent(1.234567, 10000) == 1_234_567
    assert _amount_to_cent(1.234567, 10000) == 1_234_567
    assert yuan_to_cent(-1.234567, 10000) == -1_234_567
    assert _amount_to_cent(-0.0000005, 10000) == -1
    assert _amount_to_cent(0.0000005, 10000) == 1
    assert _amount_to_cent(0, 10000) == 0
    assert _amount_to_cent(None, 10000) is None
    assert yuan_to_cent(1.234567) == 123
    assert yuan_to_cent("1,234.565") == 123_457

    rows = _standard_rows()
    for row in rows:
        if row[0] == "汇率变动对现金及现金等价物的影响":
            row[2], row[3] = 1.234567, -0.0000005
        elif row[0] == "销售商品、提供劳务收到的现金":
            row[2], row[3] = 0, 0
    statement = _write_book(
        tmp_path / "万元正表.xlsx",
        {"现流正表": [["现金流量表", "单位：万元"], ["2026-12-31"], ["项目", "行次", "本期金额", "上期金额"], *rows]},
    )
    result = parse_existing_statement(statement, RULES)
    assert isinstance(result, ExistingStatementResult)
    assert result.values["FX"] == 1_234_567
    assert result.prior_values["FX"] == -1
    sale_id = next(i.item_id for i in RULES.statement_items if i.name.startswith("销售商品"))
    assert result.values[sale_id] == 0
    assert result.prior_values[sale_id] == 0

    balance = _write_book(
        tmp_path / "万元余额.xlsx",
        {
            "现金余额资料": [
                ["单位：万元"],
                ["项目", "金额"],
                ["期初现金及现金等价物余额", 1.234567],
                ["期末现金及现金等价物余额", -0.0000005],
                ["汇率变动对现金的影响", 0],
            ]
        },
    )
    balances = read_non_statement_cash_balances(balance, RULES)
    assert balances["opening_cent"] == (2, 1_234_567)
    assert balances["closing_cent"] == (2, -1)
    assert balances["fx_cent"] == (2, 0)


def test_期间文本终点与多格式分录日期按日期比较(tmp_path: Path) -> None:
    from datetime import date, datetime
    from types import SimpleNamespace

    from openpyxl.utils.datetime import to_excel

    from cashflow_direct.pipeline import _assert_period_consistent
    from cashflow_direct.statement import (
        _period_text_end,
        journal_out_of_period,
        split_out_of_period,
    )

    cases = {
        "2026年1-6月": date(2026, 6, 30),
        "2025年10月~2026年3月": date(2026, 3, 31),
        "2025年10月-2026年2月": date(2026, 2, 28),
        "2024年2月": date(2024, 2, 29),
        "2026年1月1日至2026年6月30日": date(2026, 6, 30),
        "2026/1/1-2026/6/30": date(2026, 6, 30),
        "2026年6月15日": date(2026, 6, 15),
        "2026-6-15": date(2026, 6, 15),
        "2026.6.15 14:30:00": date(2026, 6, 15),
        "2025年度": date(2025, 12, 31),
        to_excel(datetime(2026, 2, 27)): date(2026, 2, 27),
        "2026年2月30日": None,
    }
    for text, expected in cases.items():
        assert _period_text_end(text) == expected, text

    book = tmp_path / "月份区间正表.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "现流表"
    ws.append(["现金流量表"])
    ws.append(["单位：元", None, "2026年1-6月"])
    ws.append(["项目", "行次", "本期金额"])
    wb.save(book)
    wb.close()
    assert statement_period_end(book, sheet_name="现流表") == "2026-06-30"

    raw_dates = [
        "2026/2/7",
        "2026年2月27日",
        "2026.07.01 09:30:00",
        "2025/12/31",
        to_excel(datetime(2026, 7, 2)),
        "",
    ]
    entries = [SimpleNamespace(entry_id=f"E{i}", voucher_date=v, voucher_key=f"V{i}") for i, v in enumerate(raw_dates)]
    kept, outside, summary = split_out_of_period(entries, "2026-06-30")
    assert {e.entry_id for e in kept} == {"E0", "E1", "E5"}
    assert summary["count"] == 3
    assert (summary["earliest"], summary["latest"]) == ("2025-12-31", "2026-07-02")
    assert journal_out_of_period(entries, "2026-06-30") == (3, "2025-12-31", "2026-07-02")

    state_ok = {"period_check": {"period_end": "2026-06-30"}, "entries": [{"voucher_date": "2026/2/7"}]}
    _assert_period_consistent(state_ok)
    state_bad = {"period_check": {"period_end": "2026-06-30"}, "entries": [{"voucher_date": "2026/7/2"}]}
    with pytest.raises(RuntimeError, match="期间外"):
        _assert_period_consistent(state_bad)

    bad_entries = [SimpleNamespace(entry_id="B1", voucher_date="2026-02-30", voucher_key="VB")]
    with pytest.raises(ValueError, match="日期"):
        split_out_of_period(bad_entries, "2026-06-30")
    with pytest.raises(RuntimeError, match="日期"):
        _assert_period_consistent({"period_check": {"period_end": "2026-06-30"}, "entries": [{"voucher_date": "2026-02-30"}]})


from datetime import date


@pytest.mark.parametrize(
    "value, expected",
    [
        (0, None),
        (1, None),
        (2026, None),
        (-1, None),
        (19999, None),
        (80001, None),
        (45658, date(2025, 1, 1)),
        (True, None),
        (None, None),
        ("0", None),
        ("1", None),
        ("2026", None),
        ("2026年3月1日－6月30日", date(2026, 6, 30)),
        ("2026年3月1日—6月30日", date(2026, 6, 30)),
        ("2026年3月1日～6月30日", date(2026, 6, 30)),
        ("2026年3月1日至6月30日", date(2026, 6, 30)),
        ("2026年3月1日到6月30日", date(2026, 6, 30)),
        ("2026年3月1日-6月30日", date(2026, 6, 30)),
        ("2026年3月1日 － 6月30日 ", date(2026, 6, 30)),
        ("2026/3/1－6/30", date(2026, 6, 30)),
        ("2026-3-1—6-30", date(2026, 6, 30)),
        ("2026.3.1～6.30", date(2026, 6, 30)),
        ("2025年12月1日至2026年1月31日", date(2026, 1, 31)),
        ("2026年3月1日－2月30日", None),
        ("2026年3月1日－13月1日", None),
        ("2026年2月29日－3月1日", None),
        ("2024年2月28日－3月1日", date(2024, 3, 1)),
        ("2026年1-6月", date(2026, 6, 30)),
        ("2026年1月—6月", date(2026, 6, 30)),
        ("2026年3月", date(2026, 3, 31)),
    ],
)
def test_期间终点拒绝普通数字并支持省略年份日期区间(value, expected) -> None:
    from datetime import date

    from cashflow_direct.statement import _period_text_end

    assert _period_text_end(value) == expected
