from __future__ import annotations

import json
import re
import zipfile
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
    MappingQuestion,
    parse_existing_statement,
    statement_period_end,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]
RULES = load_rule_pack(PROJECT_ROOT)
_SECTIONS = ("经营活动", "投资活动", "筹资活动")


def _state(run_dir: Path) -> dict[str, object]:
    return json.loads(
        (run_dir / "计算留痕数据" / "运行状态.json").read_text(encoding="utf-8-sig")
    )


def _write_statement(
    path: Path,
    data_rows: list[list[object]],
    *,
    header_rows: list[list[object]] | None = None,
    merges: tuple[str, ...] = (),
    top_rows: list[list[object]] | None = None,
) -> Path:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "现流正表"
    for row in top_rows or []:
        sheet.append(row)
    for row in header_rows or [["项目", "行次", "本期金额", "上期金额"]]:
        sheet.append(row)
    for row in data_rows:
        sheet.append(row)
    for merged in merges:
        sheet.merge_cells(merged)
    workbook.save(path)
    workbook.close()
    return path


def _standard_data_rows(
    current_value=0.5,
    *,
    section_titles: bool = True,
    short_subtotals: bool = False,
    omit: set[str] | None = None,
) -> list[list[object]]:
    omit = omit or set()
    rows: list[list[object]] = []
    for sec_index, section in enumerate(_SECTIONS, 1):
        section_items = [item for item in RULES.statement_items if item.section == section]
        if section_titles:
            rows.append([f"{'一二三四'[sec_index - 1]}、{section}产生的现金流量：", None, None, None])
        for item in section_items:
            if item.item_id in omit:
                continue
            name = item.name
            if short_subtotals and name.endswith("现金流入小计"):
                name = "现金流入小计"
            elif short_subtotals and name.endswith("现金流出小计"):
                name = "现金流出小计"
            value = current_value(item) if callable(current_value) else current_value
            prior = 0.25
            rows.append([name, item.display_order, value, prior])
    for item in RULES.statement_items:
        if item.section not in _SECTIONS and item.item_id not in omit:
            value = current_value(item) if callable(current_value) else current_value
            rows.append([item.name, item.display_order, value, 0.25])
    return rows


def _row_for_item(rows: list[list[object]], name: str) -> int:
    for index, row in enumerate(rows, start=3):
        if row[0] == name:
            return index
    raise AssertionError(name)


def _patch_cached_value(source: Path, target: Path, coord: str, cached: float) -> Path:
    with zipfile.ZipFile(source) as zin:
        entries = {name: zin.read(name) for name in zin.namelist()}
    xml = entries["xl/worksheets/sheet1.xml"].decode("utf-8")
    pattern = re.compile(rf'(<c[^>]*r="{coord}"[^>]*>)(.*?)(</c>)', re.S)

    def _replace(match: re.Match[str]) -> str:
        inner = match.group(2)
        inner = re.sub(r"<v>.*?</v>|<v/>", "", inner)
        return match.group(1) + inner + f"<v>{cached}</v>" + match.group(3)

    xml, count = pattern.subn(_replace, xml, count=1)
    assert count == 1, coord
    entries["xl/worksheets/sheet1.xml"] = xml.encode("utf-8")
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zout:
        for name, payload in entries.items():
            zout.writestr(name, payload)
    return target


def test_多行合并表头万元行次与分区省略小计消歧(tmp_path: Path) -> None:
    amounts = {
        "CFO-IN": 40.0,
        "CFO-OUT": 30.0,
        "CFI-IN": 12.0,
        "CFI-OUT": 8.0,
        "CFF-IN": 25.0,
        "CFF-OUT": 15.0,
        "CFO-01": 0.0,
    }
    data = _standard_data_rows(lambda item: amounts.get(item.item_id, 0.5), short_subtotals=True)
    data = [row for row in data if not (row[0] == "CFO-02" or row[1] == 2)]
    # 保留标准名以便行次定位，再按项目改值；删除 CFO-02 改为下方单独构造
    data = _standard_data_rows(lambda item: amounts.get(item.item_id, 0.5), short_subtotals=True)
    path = _write_statement(
        tmp_path / "多行表头万元正表.xlsx",
        data,
        header_rows=[
            ["项目", "行次", "本期", "上期金额"],
            [None, None, "金额", None],
        ],
        merges=("A1:D1", "A3:A4", "B3:B4", "D3:D4"),
        top_rows=[["现金流量表"], ["金额单位：万元", None, "2026年12月31日", None]],
    )
    # 上面的表头实际在第3行，重写到第3行开始以保证合并坐标对应
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "现流正表"
    sheet.append(["现金流量表", None, None, None])
    sheet.append(["金额单位：万元", None, "2026年12月31日", None])
    sheet.append(["项目", "行次", "本期", "上期金额"])
    sheet.append([None, None, "金额", None])
    for row in data:
        if row[1] == 2:  # CFO-02 本期留空、上期有值，验证空白与0区分
            row = [row[0], row[1], None, row[3]]
        sheet.append(row)
    for merged in ("A1:D1", "A3:A4", "B3:B4", "D3:D4"):
        sheet.merge_cells(merged)
    workbook.save(path)
    workbook.close()

    result = parse_existing_statement(path, RULES)
    assert isinstance(result, ExistingStatementResult), getattr(result, "sample_values", None)
    assert result.unit_multiplier == 10_000
    for item_id, expected_wan in amounts.items():
        assert result.values[item_id] == int(round(expected_wan * 1_000_000))
    assert result.values["CFO-02"] is None
    assert result.values["CFO-01"] == 0
    assert statement_period_end(path) == "2026-12-31"


def test_无分区时省略活动名小计仍保留歧义提问(tmp_path: Path) -> None:
    data = _standard_data_rows(short_subtotals=True, section_titles=False)
    path = _write_statement(tmp_path / "无分区小计.xlsx", data)
    result = parse_existing_statement(path, RULES)
    assert isinstance(result, MappingQuestion)
    assert "标准项目" in str(result.sample_values[0])


def test_表头列日期识别期间且与金额列识别分离(tmp_path: Path) -> None:
    data = _standard_data_rows(1.0)
    path = _write_statement(
        tmp_path / "列头日期正表.xlsx",
        data,
        header_rows=[["项目", "行次", "2026-12-31", "上年金额"]],
        top_rows=[["现金流量表"]],
    )
    assert statement_period_end(path) == "2026-12-31"
    result = parse_existing_statement(path, RULES)
    assert isinstance(result, ExistingStatementResult)
    assert result.values["CFO-01"] == 100


def _journal_with_outside_rows(path: Path) -> Path:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "序时账"
    sheet.append(["日期", "凭证号", "摘要", "科目", "借方", "贷方"])
    rows = [
        ["2026-01-10", "记-1", "销售收款", "1002 银行存款", 100, None],
        ["2026-01-10", "记-1", "销售收款", "主营业务收入", None, 100],
        ["2025-12-31", "记-2", "上年收款", "1002 银行存款", 30, None],
        ["2025-12-31", "记-2", "上年收款", "应收账款", None, 30],
        ["2026-12-05", "记-3", "跨期付款", "应收账款", 20, None],
        ["2026-12-05", "记-3", "跨期付款", "1002 银行存款", None, 20],
    ]
    for row in rows:
        sheet.append(row)
    workbook.save(path)
    workbook.close()
    return path


def test_paths自动识别正表失败说明原因且普通项目列序时账不误报(tmp_path: Path) -> None:
    journal_path = tmp_path / "项目列序时账.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["日期", "凭证号", "摘要", "科目名称", "项目", "借方", "贷方"])
    sheet.append(["2026-01-05", "记-1", "收款", "银行存款_基本户", "销售商品、提供劳务收到的现金", 100, None])
    for index in range(8):
        sheet.append(["2026-01-06", f"记-{index + 2}", "其他往来", "应收账款_客户甲", f"普通往来说明{index}", 10, None])
    workbook.save(journal_path)
    workbook.close()

    preflight = run_preflight([journal_path], (100000, 50000, 1000), tmp_path / "普通账输出")
    state = _state(preflight.run_dir)
    assert not [q for q in state["mapping_questions"] if q.get("kind") == "statement"]

    bad_statement = _write_statement(
        tmp_path / "疑似正表缺行.xlsx",
        _standard_data_rows(1.0, omit={"CFI-07"}),
        top_rows=[["现金流量表"], ["2026年12月31日"]],
    )
    auto_bad = run_preflight(
        [journal_path, bad_statement], (100000, 50000, 1000), tmp_path / "疑似输出"
    )
    bad_state = _state(auto_bad.run_dir)
    statement_questions = [
        q for q in bad_state["mapping_questions"] if q.get("kind") == "statement"
    ]
    assert statement_questions
    assert any("CFI-07" in str(q.get("message")) for q in statement_questions)
    with pytest.raises(RuntimeError, match="CFI-07"):
        confirm_mapping(auto_bad.run_dir, {})

    good_statement = _write_statement(
        tmp_path / "paths合法正表.xlsx",
        _standard_data_rows(1.0),
        top_rows=[["现金流量表"], ["2026年12月31日"]],
    )
    auto_good = run_preflight(
        [good_statement], (100000, 50000, 1000), tmp_path / "paths正表输出"
    )
    good_state = _state(auto_good.run_dir)
    assert good_state["statement_candidates"]


def test_无缓存公式安全计算与已存缓存优先及异常位置提示(tmp_path: Path) -> None:
    def build(name: str, cell_edits: dict[str, object]) -> Path:
        rows = _standard_data_rows(1.0)
        open_row = _row_for_item(rows, "加：期初现金及现金等价物余额")
        close_row = _row_for_item(rows, "期末现金及现金等价物余额")
        net_row = _row_for_item(rows, "现金及现金等价物净增加额")
        fx_row = _row_for_item(rows, "汇率变动对现金及现金等价物的影响")
        edits = {
            f"C{open_row}": "=100+50",
            f"C{fx_row}": "=SUM(E60:E61)",
            f"C{net_row}": f"=C{fx_row}*2",
            f"C{close_row}": f"=C{open_row}+C{net_row}",
            **cell_edits,
        }
        path = _write_statement(
            tmp_path / f"{name}_raw.xlsx", rows, top_rows=[["现金流量表"]]
        )
        from openpyxl import load_workbook

        wb = load_workbook(path)
        ws = wb.active
        ws["E60"] = 20
        ws["E61"] = 30
        for coord, formula in edits.items():
            ws[coord] = formula
        wb.save(path)
        wb.close()
        return path

    rows = _standard_data_rows(1.0)
    cfo1_row = _row_for_item(rows, "销售商品、提供劳务收到的现金")
    base = build("基础公式", {f"C{cfo1_row}": "=1+1"})
    cached_path = _patch_cached_value(
        base, tmp_path / "公式缓存正表.xlsx", f"C{cfo1_row}", 888
    )
    # 缓存版仅改 CFO-01，其他公式仍无缓存可算
    result = parse_existing_statement(cached_path, RULES)
    assert isinstance(result, ExistingStatementResult), getattr(result, "sample_values", None)
    assert result.values["CFO-01"] == 88_800
    assert result.values["CASH-OPENING"] == 15_000
    assert result.values["FX"] == 5_000
    assert result.values["NET-CASH"] == 10_000
    assert result.values["CASH-CLOSING"] == 25_000

    good_preflight = run_preflight(
        [cached_path],
        (100000, 50000, 1000),
        tmp_path / "公式余额输出",
        statement_path=cached_path,
    )
    good_state = _state(good_preflight.run_dir)
    assert good_state["cash_balances"]["opening_cent"] == 15_000
    assert good_state["cash_balances"]["closing_cent"] == 25_000
    assert good_state["cash_balances"]["fx_cent"] == 5_000

    close_row = _row_for_item(rows, "期末现金及现金等价物余额")
    bad_cases = {
        "跨表": ("=其他表!A1+1", "跨表"),
        "循环": (f"=C{close_row}+1", "循环"),
        "错误引用": ("=#REF!+1", "引用"),
    }
    for label, (formula, keyword) in bad_cases.items():
        bad_path = build(label, {f"C{close_row}": formula})
        parsed = parse_existing_statement(bad_path, RULES)
        assert isinstance(parsed, MappingQuestion)
        message = str(parsed.sample_values[0])
        assert f"C{close_row}" in message
        assert keyword in message
        with pytest.raises(ValueError) as exc_info:
            run_preflight(
                [bad_path],
                (100000, 50000, 1000),
                tmp_path / f"输出_{label}",
                statement_path=bad_path,
            )
        assert f"C{close_row}" in str(exc_info.value)


def test_期间检查四要素现金影响与不纳入本期及改列后复用截止日(tmp_path: Path) -> None:
    journal = _journal_with_outside_rows(tmp_path / "跨期序时账.xlsx")
    statement = _write_statement(
        tmp_path / "期间正表.xlsx",
        _standard_data_rows(1.0),
        top_rows=[["现金流量表"], ["报表日期：2026-12-31"]],
    )
    preflight = run_preflight(
        [journal, statement],
        (100000, 50000, 1000),
        tmp_path / "期间输出",
        statement_path=statement,
        statement_period_end="2026-11-30",
    )
    state = _state(preflight.run_dir)
    check = state["period_check"]
    assert check["period_end"] == "2026-11-30"
    assert check["count"] == 4
    assert check["earliest"] == "2025-12-31"
    assert check["latest"] == "2026-12-05"
    assert check["voucher_count"] == 2
    assert check["cash_impact_cent"] is None
    assert len(state["entries"]) == 2
    assert len(state["out_of_period_entries"]) == 4

    before_scope = _state(preflight.run_dir)
    scope_decisions = {
        item["account_key"]: "include"
        for item in before_scope["cash_scope_proposal"]["candidates"]
    }
    confirm_cash_scope(preflight.run_dir, scope_decisions)
    after_scope = _state(preflight.run_dir)
    assert after_scope["period_check"]["cash_impact_cent"] == 1_000

    # 正表表头另有日期时，改列后仍优先使用显式截止日且不丢已剔除分录
    ambiguous_journal = tmp_path / "待改列序时账.xlsx"
    workbook = Workbook()
    ws = workbook.active
    ws.title = "序时账"
    ws.append(["日期", "凭证号", "摘要", "一级科目", "借方", "贷方", "科目名称"])
    ws.append(["2026-12-05", "记-9", "期末后收款", "银行存款", 50, None, "人民币"])
    ws.append(["2026-01-05", "记-10", "期初后收款", "银行存款", 60, None, "人民币"])
    workbook.save(ambiguous_journal)
    workbook.close()
    other = run_preflight(
        [ambiguous_journal, statement],
        (100000, 50000, 1000),
        tmp_path / "改列输出",
        statement_path=statement,
        statement_period_end="2026-11-30",
    )
    initial = _state(other.run_dir)
    file_id = initial["files"][0]["file_id"]
    full_key = f"{file_id}:序时账:account_name"
    confirm_mapping(other.run_dir, {full_key: "G"})
    remapped = _state(other.run_dir)
    assert remapped["period_check"]["period_end"] == "2026-11-30"
    assert remapped["period_check"]["count"] == 1
    assert len(remapped["out_of_period_entries"]) == 1
    assert all(item["voucher_date"].startswith("2026-01") for item in remapped["entries"])


def test_完整序时账确认现金范围粗勾稽差异留痕不调平(tmp_path: Path) -> None:
    source = tmp_path / "完整序时账.xlsx"
    workbook = Workbook()
    journal = workbook.active
    journal.title = "序时账"
    journal.append(["日期", "凭证号", "摘要", "科目", "借方", "贷方"])
    journal.append(["2026-01-10", "记-1", "收款", "1002 银行存款", 100, None])
    journal.append(["2026-01-10", "记-1", "收款", "主营业务收入", None, 100])
    journal.append(["2026-01-11", "记-2", "付款", "原材料", 40, None])
    journal.append(["2026-01-11", "记-2", "付款", "1002 银行存款", None, 40])
    balance = workbook.create_sheet("现金余额资料")
    balance.append(["项目", "金额"])
    balance.append(["期初现金及现金等价物余额", 1000])
    balance.append(["期末现金及现金等价物余额", 1080])
    balance.append(["汇率变动对现金及现金等价物的影响", 0])
    workbook.save(source)
    workbook.close()

    preflight = run_preflight([source], (100000, 50000, 1000), tmp_path / "粗勾输出")
    assert preflight.status == "waiting_cash_scope", preflight.status
    confirm_cash_scope(preflight.run_dir, preflight.recommended_cash_decisions)
    run_classification(preflight.run_dir)
    state = _state(preflight.run_dir)
    rough = state["rough_reconciliation"]
    assert rough["applicable"] is True
    assert rough["status"] == "存在差异"
    assert rough["detail_sum_cent"] == 6_000
    assert rough["expected_cent"] == 8_000
    assert rough["difference_cent"] == -2_000
    notices = [
        item for item in state["normalization_issues"]
        if "粗勾稽" in str(item.get("message")) and item.get("kind") == "提示"
    ]
    assert notices
    trace = (preflight.run_dir / "计算留痕数据" / "粗勾稽留痕.jsonl").read_text(encoding="utf-8-sig")
    assert "difference_cent" in trace
