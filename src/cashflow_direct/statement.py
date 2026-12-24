from __future__ import annotations

import calendar
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from openpyxl.utils.cell import column_index_from_string, range_boundaries

from cashflow_direct.classification import RulePack, standardize_flow_item
from cashflow_direct.components import (
    InternalTransferLeg,
    account_key_for_entry,
    entry_cash_delta_cent,
)
from cashflow_direct.models import CashflowComponent, ClassificationDecision, NormalizedEntry
from cashflow_direct.money import statement_amount_cent, yuan_to_cent
from cashflow_direct.rule_registry import default_rule_registry
from cashflow_direct.semantic_mapping import ColumnMapping, MappingQuestion
from cashflow_direct.workbook_structure import open_workbook_robust


_RECONCILIATION_POLICY = default_rule_registry().special_policy["reconciliation"]
_RECONCILIATION_STATUS = _RECONCILIATION_POLICY["status_labels"]


@dataclass(frozen=True, slots=True)
class StatementResult:
    values: dict[str, int]
    prior_values: dict[str, int | None]
    support_component_ids: dict[str, tuple[str, ...]]


@dataclass(frozen=True, slots=True)
class StatementLayers:
    automatic_baseline: StatementResult
    final_statement: StatementResult
    detail_reconstruction: StatementResult
    system_adjustments: dict[str, int]
    manual_adjustments: dict[str, int]


@dataclass(frozen=True, slots=True)
class StatementAdjustment:
    item_id: str
    amount_cent: int
    source_id: str


@dataclass(frozen=True, slots=True)
class ExistingCustomRow:
    name: str
    parent_item_id: str
    current_cent: int | None
    prior_cent: int | None
    source_cell: str


@dataclass(frozen=True, slots=True)
class ExistingStatementResult:
    values: dict[str, int | None]
    prior_values: dict[str, int | None]
    standardized_values: dict[str, int | None]
    custom_rows: tuple[ExistingCustomRow, ...]
    unit_multiplier: int
    sheet_name: str = ""


_CN_DATE_RE = re.compile(r"(?<!\d)(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日?(?!\d)")
_NUM_DATE_RE = re.compile(r"(?<!\d)(20\d{2})\s*[-/.]\s*(\d{1,2})\s*[-/.]\s*(\d{1,2})(?!\d)")


def _dates_in_text(text: str) -> list[date]:
    found: list[tuple[int, date]] = []
    for pattern in (_CN_DATE_RE, _NUM_DATE_RE):
        for match in pattern.finditer(text):
            try:
                parsed = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
            except ValueError:
                continue
            found.append((match.start(), parsed))
    found.sort(key=lambda item: item[0])
    return [item[1] for item in found]


def parse_business_date(value: object) -> date | None:
    """把日期、日期时间、Excel序列号或常见年月日文本规范为日期对象。"""
    from openpyxl.utils.datetime import from_excel

    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            converted = from_excel(value)
            return converted.date() if isinstance(converted, datetime) else converted
        except (TypeError, ValueError, OverflowError):
            return None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if re.fullmatch(r"\d{5}(?:\.0+)?", text) and 20000 <= float(text) <= 80000:
        try:
            converted = from_excel(float(text))
            return converted.date() if isinstance(converted, datetime) else converted
        except (TypeError, ValueError, OverflowError):
            return None
    dates = _dates_in_text(text)
    return dates[0] if dates else None


def _statement_date(value: object) -> date | None:
    return parse_business_date(value)


_DATE_RANGE_TAIL_RE = re.compile(
    r"\s*[-－—–~～至到]{1,3}\s*(?:(20\d{2})\s*(?:年\s*|[-/.]\s*))?(\d{1,2})\s*(?:月|[-/.])\s*(\d{1,2})\s*日?(?![\d月])"
)


def _period_text_end(value: object) -> date | None:
    if isinstance(value, UnresolvedFormula):
        return None
    if not isinstance(value, str):
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return parse_business_date(value) if 20000 <= value <= 80000 else None
        return parse_business_date(value)
    text = value.strip()
    first_full = min(
        (m for pattern in (_CN_DATE_RE, _NUM_DATE_RE) if (m := pattern.search(text)) is not None),
        key=lambda m: m.start(),
        default=None,
    )
    if first_full is not None and (tail := _DATE_RANGE_TAIL_RE.match(text, first_full.end())) is not None:
        try:
            date(int(first_full.group(1)), int(first_full.group(2)), int(first_full.group(3)))
            return date(int(tail.group(1) or first_full.group(1)), int(tail.group(2)), int(tail.group(3)))
        except ValueError:
            return None
    full_dates = _dates_in_text(text)
    if full_dates:
        return max(full_dates)
    if re.search(r"20\d{2}\s*年\s*\d{1,2}\s*月\s*\d|20\d{2}\s*[-/.]\s*\d{1,2}\s*[-/.]\s*\d", text):
        return None
    month_range = re.search(
        r"(20\d{2})\s*年\s*(\d{1,2})\s*月?\s*[-~—至到]\s*(?:(20\d{2})\s*年?\s*)?(\d{1,2})\s*月",
        text,
    )
    if month_range:
        start_month = int(month_range.group(2))
        end_year = int(month_range.group(3) or month_range.group(1))
        end_month = int(month_range.group(4))
        if 1 <= start_month <= 12 and 1 <= end_month <= 12:
            return date(end_year, end_month, calendar.monthrange(end_year, end_month)[1])
        return None
    month_match = re.search(r"(20\d{2})\s*年\s*(\d{1,2})\s*月", text) or re.search(
        r"(?<!\d)(20\d{2})[-.](\d{1,2})(?![-.\d])", text
    )
    if month_match:
        year, month = int(month_match.group(1)), int(month_match.group(2))
        if 1 <= month <= 12:
            return date(year, month, calendar.monthrange(year, month)[1])
        return None
    year_range = re.search(r"(20\d{2})\s*年?\s*[-~—至]\s*(20\d{2})\s*年?\s*年度?", text)
    if year_range:
        return date(int(year_range.group(2)), 12, 31)
    year_match = re.search(r"^\s*(20\d{2})\s*年?\s*年度?\s*$", text)
    if year_match:
        return date(int(year_match.group(1)), 12, 31)
    return None


class UnresolvedFormula:
    """无法安全计算的正表公式占位，携带位置与原因。"""

    def __init__(self, message: str) -> None:
        self.message = message


class StatementFormulaError(ValueError):
    """正表公式不满足安全计算条件。"""


_REF_RE = re.compile(r"^\$?([A-Za-z]{1,3})\$?(\d+)$")
_TOKEN_RE = re.compile(
    r"\s*(?:(?P<num>\d+(?:\.\d+)?)|(?P<ref>\$?[A-Za-z]{1,3}\$?\d+)(?![A-Za-z0-9_])"
    r"|(?P<name>[A-Za-z_][A-Za-z0-9_.]*)|(?P<op>[+\-*/(),:]))"
)


class _SheetFormulaResolver:
    """只读本表：优先已保存缓存值，无缓存时仅计算本表加减乘除和 SUM。"""

    def __init__(self, sheet_name: str, values: list[list], formulas: list[list]) -> None:
        self.sheet_name = sheet_name
        width = max(
            [len(row) for row in values] + [len(row) for row in formulas] + [1]
        )
        self.values = [row + [None] * (width - len(row)) for row in values]
        self.formulas = [row + [None] * (width - len(row)) for row in formulas]
        self.cache: dict[tuple[int, int], object] = {}
        self.visiting: set[tuple[int, int]] = set()

    def is_formula(self, row: int, col: int) -> bool:
        if 1 <= row <= len(self.formulas) and 1 <= col <= len(self.formulas[row - 1]):
            value = self.formulas[row - 1][col - 1]
            return isinstance(value, str) and value.startswith("=")
        return False

    def cell(self, row: int, col: int) -> object:
        key = (row, col)
        if key in self.cache:
            return self.cache[key]
        coord = f"{self.sheet_name}!{get_column_letter(col)}{row}"
        if row < 1 or col < 1 or row > len(self.values) or col > len(self.values[row - 1]):
            raise StatementFormulaError(f"引用位置超出本表范围：{coord}")
        if not self.is_formula(row, col):
            value = self.values[row - 1][col - 1]
            self.cache[key] = value
            return value
        if key in self.visiting:
            raise StatementFormulaError(f"循环引用：{coord}")
        cached = self.values[row - 1][col - 1]
        if cached is not None:
            if isinstance(cached, str) and cached.startswith("#"):
                raise StatementFormulaError(f"公式缓存错误值 {cached}：{coord}")
            self.cache[key] = cached
            return cached
        self.visiting.add(key)
        try:
            result = self._evaluate(str(self.formulas[row - 1][col - 1]), coord)
        finally:
            self.visiting.discard(key)
        self.cache[key] = result
        return result

    def _evaluate(self, formula: str, coord: str) -> float | int:
        body = formula[1:]
        upper = body.upper()
        if "#REF!" in upper:
            raise StatementFormulaError(f"缺失引用 #REF!：{coord}")
        if "!" in body or "[" in body or "]" in body:
            raise StatementFormulaError(f"不支持跨表或外部链接引用：{coord}")

        tokens: list[tuple[str, str]] = []
        pos_text = 0
        while pos_text < len(body):
            if body[pos_text:].strip() == "":
                break
            match = _TOKEN_RE.match(body, pos_text)
            if match is None:
                raise StatementFormulaError(f"不支持的公式写法：{coord}（{formula}）")
            kind = match.lastgroup or ""
            tokens.append((kind, match.group(kind)))
            pos_text = match.end()

        def ref_coords(text: str) -> tuple[int, int]:
            match = _REF_RE.match(text)
            if match is None:
                raise StatementFormulaError(f"无法识别单元格引用 {text}：{coord}")
            return int(match.group(2)), column_index_from_string(match.group(1).upper())

        def as_number(value: object, ref_text: str) -> float | int:
            if value is None:
                raise StatementFormulaError(f"引用空白单元格 {ref_text}：{coord}")
            if isinstance(value, bool):
                raise StatementFormulaError(f"引用非数值单元格 {ref_text}：{coord}")
            if isinstance(value, (int, float)):
                return value
            try:
                return float(str(value).replace(",", ""))
            except ValueError as error:
                raise StatementFormulaError(f"引用非数值单元格 {ref_text}：{coord}") from error

        def range_sum(start: str, end: str) -> float | int:
            r1, c1 = ref_coords(start)
            r2, c2 = ref_coords(end)
            min_r, max_r = min(r1, r2), max(r1, r2)
            min_c, max_c = min(c1, c2), max(c1, c2)
            if (max_r - min_r + 1) * (max_c - min_c + 1) > 50_000:
                raise StatementFormulaError(f"SUM 区间过大：{coord}")
            total: float | int = 0
            for rr in range(min_r, max_r + 1):
                for cc in range(min_c, max_c + 1):
                    value = self.cell(rr, cc)
                    if value is None or isinstance(value, bool):
                        continue
                    if isinstance(value, (int, float)):
                        total += value
            return total

        index = [0]

        def peek(offset: int = 0) -> tuple[str, str] | None:
            position = index[0] + offset
            return tokens[position] if position < len(tokens) else None

        def expect_op(symbol: str) -> None:
            token = peek()
            if token is None or token != ("op", symbol):
                raise StatementFormulaError(f"公式缺少 {symbol}：{coord}")
            index[0] += 1

        def primary() -> float | int:
            token = peek()
            if token is None:
                raise StatementFormulaError(f"公式不完整：{coord}")
            kind, text = token
            if kind == "num":
                index[0] += 1
                return float(text)
            if kind == "ref":
                index[0] += 1
                if peek() == ("op", ":"):
                    raise StatementFormulaError(f"区间引用仅支持 SUM：{coord}")
                row, col = ref_coords(text)
                return as_number(self.cell(row, col), text)
            if kind == "name" and text.upper() == "SUM" and peek(1) == ("op", "("):
                index[0] += 2
                total: float | int = 0
                while True:
                    first = peek()
                    second = peek(1)
                    third = peek(2)
                    if (
                        first is not None
                        and first[0] == "ref"
                        and second == ("op", ":")
                        and third is not None
                        and third[0] == "ref"
                    ):
                        index[0] += 3
                        total += range_sum(first[1], third[1])
                    else:
                        total += primary_expr()
                    if peek() == ("op", ","):
                        index[0] += 1
                        continue
                    expect_op(")")
                    break
                return total
            if token == ("op", "("):
                index[0] += 1
                value = primary_expr()
                expect_op(")")
                return value
            raise StatementFormulaError(f"不支持的公式内容 {text}：{coord}")

        def unary() -> float | int:
            if peek() == ("op", "+"):
                index[0] += 1
                return unary()
            if peek() == ("op", "-"):
                index[0] += 1
                return -unary()
            return primary()

        def primary_term() -> float | int:
            value = unary()
            while peek() in (("op", "*"), ("op", "/")):
                _, op = peek()
                index[0] += 1
                right = unary()
                if op == "/" and right == 0:
                    raise StatementFormulaError(f"公式除以零：{coord}")
                value = value * right if op == "*" else value / right
            return value

        def primary_expr() -> float | int:
            value = primary_term()
            while peek() in (("op", "+"), ("op", "-")):
                _, op = peek()
                index[0] += 1
                right = primary_term()
                value = value + right if op == "+" else value - right
            return value

        result = primary_expr()
        if index[0] != len(tokens):
            raise StatementFormulaError(f"不支持的公式结构：{coord}（{formula}）")
        return int(result) if isinstance(result, float) and result.is_integer() else result


def _resolved_sheet_rows(worksheet, formula_worksheet) -> list[tuple[object, ...]]:
    resolver = _SheetFormulaResolver(
        worksheet.title,
        [list(row) for row in worksheet.iter_rows(values_only=True)],
        [list(row) for row in formula_worksheet.iter_rows(values_only=True)],
    )
    width = max(len(row) for row in resolver.values)
    resolved: list[tuple[object, ...]] = []
    for row_index in range(1, len(resolver.values) + 1):
        row_values: list[object] = []
        for col_index in range(1, width + 1):
            try:
                row_values.append(resolver.cell(row_index, col_index))
            except StatementFormulaError as error:
                row_values.append(UnresolvedFormula(str(error)))
        resolved.append(tuple(row_values))
    return resolved


def _merged_value_map_from_ranges(
    rows: Sequence[Sequence[object]], merges: Sequence[str]
) -> dict[tuple[int, int], object]:
    merged_map: dict[tuple[int, int], object] = {}
    for merged in merges:
        min_col, min_row, max_col, max_row = range_boundaries(str(merged))
        if (max_row - min_row + 1) * (max_col - min_col + 1) > 10_000:
            continue
        anchor_row = rows[min_row - 1] if 1 <= min_row <= len(rows) else ()
        anchor = anchor_row[min_col - 1] if min_col <= len(anchor_row) else None
        for rr in range(min_row, max_row + 1):
            for cc in range(min_col, max_col + 1):
                merged_map[(rr, cc)] = anchor
    return merged_map


def _statement_header_block(
    rows: list[tuple[object, ...]],
    merged_map: dict[tuple[int, int], object],
) -> tuple[int, int, int] | None:
    found = next(
        (
            (row_index + 1, col_index)
            for row_index, row in enumerate(rows)
            for col_index, value in enumerate(row)
            if value is not None
            and not isinstance(value, UnresolvedFormula)
            and _normalize_item_name(str(value)) == "项目"
        ),
        None,
    )
    if found is None:
        return None
    header_row, project_col = found
    header_last_row = header_row
    while header_last_row < len(rows) and header_last_row - header_row < 3:
        next_row = header_last_row + 1
        row_values = rows[next_row - 1]
        raw = merged_map.get(
            (next_row, project_col + 1),
            row_values[project_col] if project_col < len(row_values) else None,
        )
        normalized = (
            _normalize_item_name(str(raw))
            if raw not in (None, "") and not isinstance(raw, UnresolvedFormula)
            else ""
        )
        if normalized in ("项目", ""):
            header_last_row = next_row
        else:
            break
    return header_row, header_last_row, project_col


def statement_period_end(path: Path, sheet_name: str | None = None) -> str | None:
    """读取选中正表表头上方或本期列表头日期，返回报表截止日 YYYY-MM-DD。"""
    from cashflow_direct.workbook_structure import _xml_sheet_metadata

    merges_by_sheet = {
        name: merges for name, (merges, _) in _xml_sheet_metadata(path).items()
    }
    workbook = open_workbook_robust(path)
    try:
        above_ends: list[date] = []
        header_ends: list[date] = []
        for worksheet in workbook.worksheets:
            if sheet_name is not None and worksheet.title != sheet_name:
                continue
            rows = [tuple(row) for row in worksheet.iter_rows(max_row=80, values_only=True)]
            merged_map = _merged_value_map_from_ranges(
                rows, merges_by_sheet.get(worksheet.title, ())
            )
            block = _statement_header_block(rows, merged_map)
            if block is None:
                continue
            header_row, header_last_row, _ = block
            for row in rows[: header_row - 1]:
                above_ends.extend(
                    parsed for value in row if (parsed := _period_text_end(value)) is not None
                )
            for row_number in range(header_row, header_last_row + 1):
                row_values = rows[row_number - 1]
                for col_index, value in enumerate(row_values, 1):
                    label = merged_map.get((row_number, col_index), value)
                    label_text = "" if label is None else _normalize_item_name(str(label))
                    if "上期" in label_text or "上年" in label_text or "行次" in label_text:
                        continue
                    parsed = _period_text_end(label)
                    if parsed is not None:
                        header_ends.append(parsed)
        if header_ends:
            return max(header_ends).isoformat()
        return max(above_ends).isoformat() if above_ends else None
    finally:
        workbook.close()


def split_out_of_period(
    entries: Sequence[NormalizedEntry],
    period_end: str,
    included_cash_keys: frozenset[str] | set[str] | None = None,
) -> tuple[list[NormalizedEntry], list[NormalizedEntry], dict[str, object]]:
    """拆出期间外分录，并汇总条数、范围、凭证数和已确认现金影响。"""
    cutoff = parse_business_date(period_end)
    if cutoff is None:
        raise ValueError(f"正表截止日无法识别：{period_end}")
    outside: list[NormalizedEntry] = []
    outside_dates: list[date] = []
    for entry in entries:
        if not entry.voucher_date:
            continue
        parsed = parse_business_date(entry.voucher_date)
        if parsed is None:
            raise ValueError(f"分录日期无法识别，不能判断期间归属：{entry.voucher_date}")
        if parsed.year != cutoff.year or parsed > cutoff:
            outside.append(entry)
            outside_dates.append(parsed)
    outside_ids = {entry.entry_id for entry in outside}
    kept = [entry for entry in entries if entry.entry_id not in outside_ids]
    dates = sorted(item.isoformat() for item in outside_dates)
    cash_impact: int | None = None
    if included_cash_keys is not None:
        allowed = set(included_cash_keys)

        def _is_cash_row(entry: NormalizedEntry) -> bool:
            if not entry.account_name:
                return False
            bare = re.sub(r"^\d+\s*", "", entry.account_name).strip()
            keys = {account_key_for_entry(entry), entry.account_name.strip(), bare}
            return bool(keys & allowed)

        cash_impact = sum(
            entry.debit_cent - entry.credit_cent for entry in outside if _is_cash_row(entry)
        )
    summary: dict[str, object] = {
        "period_end": period_end,
        "count": len(outside),
        "earliest": dates[0] if dates else "",
        "latest": dates[-1] if dates else "",
        "voucher_count": len({entry.voucher_key for entry in outside}),
        "cash_impact_cent": cash_impact,
        "cash_impact_note": (
            "按已确认现金范围内现金行借贷差额汇总"
            if cash_impact is not None
            else "现金范围尚未确认，暂不估算期间外现金影响"
        ),
    }
    return kept, outside, summary


def journal_out_of_period(
    entries: Sequence[NormalizedEntry], period_end: str
) -> tuple[int, str, str]:
    """返回不在正表当年且不晚于截止日的分录条数及最早、最晚日期。"""
    cutoff = parse_business_date(period_end)
    if cutoff is None:
        raise ValueError(f"正表截止日无法识别：{period_end}")
    outside: list[date] = []
    for entry in entries:
        if not entry.voucher_date:
            continue
        parsed = parse_business_date(entry.voucher_date)
        if parsed is None:
            raise ValueError(f"分录日期无法识别，不能判断期间归属：{entry.voucher_date}")
        if parsed.year != cutoff.year or parsed > cutoff:
            outside.append(parsed)
    return (len(outside), min(outside).isoformat(), max(outside).isoformat()) if outside else (0, "", "")


@dataclass(frozen=True, slots=True)
class ComparisonRow:
    item_id: str
    existing_cent: int | None
    computed_cent: int
    manual_adjustment_cent: int
    final_cent: int
    difference_cent: int | None
    support_component_ids: tuple[str, ...]
    system_adjustment_cent: int = 0
    detail_reconstruction_cent: int = 0
    detail_gap_cent: int | None = None


@dataclass(frozen=True, slots=True)
class StatementComparison:
    rows: tuple[ComparisonRow, ...]


@dataclass(frozen=True, slots=True)
class ReconciliationResult:
    status: str
    opening_cent: int | None
    closing_cent: int | None
    fx_cent: int | None
    net_cash_cent: int | None
    difference_cent: int | None
    classified_net_cent: int = 0
    pending_net_cent: int = 0
    confirmed_adjustment_cent: int = 0
    bridge_difference_cent: int | None = None
    final_difference_cent: int | None = None
    pending_component_ids: tuple[str, ...] = ()


def _migrate_negative_net(
    values: dict[str, int],
    support: dict[str, list[str]],
    source_id: str,
    target_id: str,
) -> None:
    """净额类项目为负时按应用指南迁移到对应"其他"投资活动项目。

    处置固定资产、无形资产和其他长期资产收回的现金净额（CFI-03）为负 →
    移入"支付其他与投资活动有关的现金"（CFI-09）；
    处置子公司及其他营业单位收到的现金净额（CFI-04）为负 →
    移入"支付其他与投资活动有关的现金"（CFI-09）；
    取得子公司及其他营业单位支付的现金净额（CFI-08）为负 →
    移入"收到其他与投资活动有关的现金"（CFI-05）。
    迁移连同支撑组成编号一并转移，保持留痕可追溯。
    """
    if values[source_id] >= 0:
        return
    values[target_id] += -values[source_id]
    values[source_id] = 0
    support[target_id].extend(support[source_id])
    support[source_id] = []


def aggregate_statement(
    components: Sequence[CashflowComponent],
    decisions: Sequence[ClassificationDecision],
    rules: RulePack,
    *,
    opening_cent: int | None = None,
    fx_cent: int | None = None,
    prior_values: dict[str, int | None] | None = None,
) -> StatementResult:
    item_by_id = rules.item_by_id
    values = {item.item_id: 0 for item in rules.statement_items}
    support: dict[str, list[str]] = {item.item_id: [] for item in rules.statement_items}
    component_by_id = {item.component_id: item for item in components}
    for decision in decisions:
        if decision.excluded:
            continue
        component = component_by_id[decision.component_id]
        item_id = (
            decision.system_item_id
            if decision.resolved
            else decision.original_standard_item_id
        )
        item = item_by_id.get(item_id)
        if item is None:
            continue
        if not item.is_leaf:
            raise ValueError(f"业务组成不能直接分类到汇总行：{item.item_id}")
        values[item.item_id] += statement_amount_cent(
            component.cash_delta_cent, item.normal_direction
        )
        support[item.item_id].append(component.component_id)

    # 净额类项目为负时的列报迁移（须在汇总行公式计算之前执行）
    _migrate_negative_net(values, support, "CFI-03", "CFI-09")
    _migrate_negative_net(values, support, "CFI-04", "CFI-09")
    _migrate_negative_net(values, support, "CFI-08", "CFI-05")

    if fx_cent is not None:
        values["FX"] = fx_cent
    if opening_cent is not None:
        values["CASH-OPENING"] = opening_cent
    for item in sorted(rules.statement_items, key=lambda value: value.display_order):
        if item.formula_components:
            values[item.item_id] = sum(
                values[source_id] * multiplier
                for source_id, multiplier in item.formula_components
            )
            support[item.item_id] = list(
                dict.fromkeys(
                    component_id
                    for source_id, _ in item.formula_components
                    for component_id in support[source_id]
                )
            )
    return StatementResult(
        values,
        {
            item.item_id: (prior_values or {}).get(item.item_id)
            for item in rules.statement_items
        },
        {item_id: tuple(component_ids) for item_id, component_ids in support.items()},
    )


def _roll_up_statement(
    leaf_values: dict[str, int],
    rules: RulePack,
    *,
    opening_cent: int | None = None,
    fx_cent: int | None = None,
    prior_values: dict[str, int | None] | None = None,
    support: dict[str, tuple[str, ...]] | None = None,
) -> StatementResult:
    """从叶子项目统一重算小计和净额，不改变客户已经列示的叶子正负号。"""
    values = {item.item_id: 0 for item in rules.statement_items}
    values.update(leaf_values)
    if fx_cent is not None:
        values["FX"] = fx_cent
    if opening_cent is not None:
        values["CASH-OPENING"] = opening_cent
    supports = {
        item.item_id: tuple((support or {}).get(item.item_id, ()))
        for item in rules.statement_items
    }
    for item in sorted(rules.statement_items, key=lambda value: value.display_order):
        if not item.formula_components:
            continue
        values[item.item_id] = sum(
            values[source_id] * multiplier
            for source_id, multiplier in item.formula_components
        )
        supports[item.item_id] = tuple(
            dict.fromkeys(
                component_id
                for source_id, _ in item.formula_components
                for component_id in supports[source_id]
            )
        )
    return StatementResult(
        values,
        {
            item.item_id: (prior_values or {}).get(item.item_id)
            for item in rules.statement_items
        },
        supports,
    )


def _decision_adjustments(
    components: Sequence[CashflowComponent],
    decisions: Sequence[ClassificationDecision],
    rules: RulePack,
    *,
    manual: bool,
) -> tuple[dict[str, int], dict[str, tuple[str, ...]]]:
    leaf_ids = {item.item_id for item in rules.statement_items if item.is_leaf}
    values = {item_id: 0 for item_id in leaf_ids}
    support: dict[str, list[str]] = {item_id: [] for item_id in leaf_ids}
    component_by_id = {item.component_id: item for item in components}
    for decision in decisions:
        is_manual = decision.decision_source == "manual"
        if is_manual != manual or not decision.resolved:
            continue
        component = component_by_id[decision.component_id]
        original_id = (
            decision.original_standard_item_id
            if decision.original_standard_item_id in leaf_ids
            else ""
        )
        target_id = (
            decision.system_item_id
            if not decision.excluded and decision.system_item_id in leaf_ids
            else ""
        )
        if original_id == target_id:
            continue
        if original_id:
            values[original_id] -= statement_amount_cent(
                component.cash_delta_cent,
                rules.item_by_id[original_id].normal_direction,
            )
            support[original_id].append(component.component_id)
        if target_id:
            values[target_id] += statement_amount_cent(
                component.cash_delta_cent,
                rules.item_by_id[target_id].normal_direction,
            )
            support[target_id].append(component.component_id)
    return values, {
        item_id: tuple(component_ids) for item_id, component_ids in support.items()
    }


def _original_detail_values(
    components: Sequence[CashflowComponent],
    decisions: Sequence[ClassificationDecision],
    rules: RulePack,
) -> tuple[dict[str, int], dict[str, tuple[str, ...]]]:
    leaf_ids = {item.item_id for item in rules.statement_items if item.is_leaf}
    values = {item_id: 0 for item_id in leaf_ids}
    support: dict[str, list[str]] = {item_id: [] for item_id in leaf_ids}
    decision_by_id = {item.component_id: item for item in decisions}
    for component in components:
        decision = decision_by_id.get(component.component_id)
        original_id = "" if decision is None else decision.original_standard_item_id
        if original_id not in leaf_ids:
            standardized = standardize_flow_item(component.original_item_text, rules)
            original_id = "" if standardized is None else standardized.item_id
        if original_id not in leaf_ids:
            continue
        values[original_id] += statement_amount_cent(
            component.cash_delta_cent,
            rules.item_by_id[original_id].normal_direction,
        )
        support[original_id].append(component.component_id)
    return values, {
        item_id: tuple(component_ids) for item_id, component_ids in support.items()
    }


def internal_transfer_statement_adjustments(
    entries: Sequence[NormalizedEntry],
    transfers: Sequence[InternalTransferLeg],
    rules: RulePack,
) -> tuple[StatementAdjustment, ...]:
    """把现金范围阶段排除的内部划转转换为客户正表的系统减项。"""
    entry_by_id = {entry.entry_id: entry for entry in entries}
    adjustments: list[StatementAdjustment] = []
    for transfer in transfers:
        entry = entry_by_id.get(transfer.entry_id)
        if entry is None:
            continue
        original = standardize_flow_item(entry.original_flow_item, rules)
        if original is None or not original.is_leaf:
            continue
        signed_matched_cent = (
            transfer.matched_cent
            if entry_cash_delta_cent(entry) > 0
            else -transfer.matched_cent
        )
        adjustments.append(
            StatementAdjustment(
                original.item_id,
                -statement_amount_cent(
                    signed_matched_cent,
                    original.normal_direction,
                ),
                transfer.entry_id,
            )
        )
    return tuple(adjustments)


def build_statement_layers(
    components: Sequence[CashflowComponent],
    decisions: Sequence[ClassificationDecision],
    rules: RulePack,
    *,
    existing: ExistingStatementResult | None = None,
    opening_cent: int | None = None,
    fx_cent: int | None = None,
    additional_system_adjustments: Sequence[StatementAdjustment] = (),
) -> StatementLayers:
    """分别形成独立系统编制金额、人工调整和原项目明细重建值。"""
    leaf_ids = tuple(
        item.item_id for item in rules.statement_items if item.is_leaf
    )
    system_leaf, system_support = _decision_adjustments(
        components, decisions, rules, manual=False
    )
    if existing is not None:
        support_lists = {
            item_id: list(source_ids)
            for item_id, source_ids in system_support.items()
        }
        for adjustment in additional_system_adjustments:
            if adjustment.item_id not in system_leaf:
                raise ValueError(f"系统调整不能写入非叶子项目：{adjustment.item_id}")
            system_leaf[adjustment.item_id] += adjustment.amount_cent
            support_lists[adjustment.item_id].append(adjustment.source_id)
        system_support = {
            item_id: tuple(source_ids)
            for item_id, source_ids in support_lists.items()
        }
    manual_leaf, _ = _decision_adjustments(
        components, decisions, rules, manual=True
    )
    detail_leaf, detail_support = _original_detail_values(
        components, decisions, rules
    )
    automatic = aggregate_statement(
        components,
        tuple(
            replace(decision, resolved=False)
            if decision.decision_source == "manual"
            else decision
            for decision in decisions
        ),
        rules,
        opening_cent=opening_cent,
        fx_cent=fx_cent,
        prior_values=None if existing is None else existing.prior_values,
    )
    detail = _roll_up_statement(
        detail_leaf,
        rules,
        opening_cent=opening_cent,
        fx_cent=fx_cent,
        prior_values=None if existing is None else existing.prior_values,
        support=detail_support,
    )
    system = _roll_up_statement(system_leaf, rules).values
    manual_values = _roll_up_statement(manual_leaf, rules).values
    final_statement = _roll_up_statement(
        {
            item_id: automatic.values[item_id] + manual_leaf[item_id]
            for item_id in leaf_ids
        },
        rules,
        opening_cent=opening_cent,
        fx_cent=fx_cent,
        prior_values=None if existing is None else existing.prior_values,
        support=automatic.support_component_ids,
    )
    return StatementLayers(
        automatic,
        final_statement,
        detail,
        system,
        manual_values,
    )


def _normalize_item_name(value: str) -> str:
    text = re.sub(r"[\s，。；：、,.!！?？（）()《》\[\]【】]+", "", value)
    return text.replace("以及", "及").replace("和", "").replace("其中", "")


# 常见措辞变体：归一化后的写法 → 归一化后的标准名（A2 模糊匹配别名表）
_ITEM_ALIASES = {
    "收到的税收返还": "收到的税费返还",
    "税收返还": "税费返还",
    "支付的其他与经营活动有关的现金": "支付其他与经营活动有关的现金",
    "收到的其他与经营活动有关的现金": "收到其他与经营活动有关的现金",
    "收到的其他与投资活动有关的现金": "收到其他与投资活动有关的现金",
    "支付的其他与投资活动有关的现金": "支付其他与投资活动有关的现金",
    "收到的其他与筹资活动有关的现金": "收到其他与筹资活动有关的现金",
    "支付的其他与筹资活动有关的现金": "支付其他与筹资活动有关的现金",
    "汇率变动对现金的影响": "汇率变动对现金及现金等价物的影响",
    "汇率变动对现金及等价物的影响": "汇率变动对现金及现金等价物的影响",
}


def _edit_distance_at_most(a: str, b: str, limit: int = 2) -> bool:
    """判断 a、b 编辑距离是否 ≤ limit；长度差超限直接 False。"""
    if abs(len(a) - len(b)) > limit:
        return False
    previous = list(range(len(b) + 1))
    for i, char_a in enumerate(a, 1):
        current = [i]
        for j, char_b in enumerate(b, 1):
            cost = 0 if char_a == char_b else 1
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + cost))
        if min(current) > limit:
            return False
        previous = current
    return previous[len(b)] <= limit


def _mapping_question(
    role: str,
    text: str,
    row_number: int,
    sheet_name: str = "",
) -> MappingQuestion:
    candidate = ColumnMapping(
        role,
        1,
        "A",
        (text,),
        f"A{row_number}",
        0,
    )
    return MappingQuestion(role, candidate, (), (text, "", ""), sheet_name)


def _amount_to_cent(value: object, unit_multiplier: int) -> int | None:
    if value in (None, ""):
        return None
    return yuan_to_cent(value, unit_multiplier)


def _parse_statement_rows(
    rows: list[tuple[object, ...]],
    sheet_name: str,
    rules: RulePack,
    reference_years: frozenset[int] = frozenset(),
    merged_ranges: Sequence[str] = (),
) -> ExistingStatementResult | MappingQuestion | None:
    merged_map = _merged_value_map_from_ranges(rows, merged_ranges)

    def _cell_at(row_number: int, row: tuple[object, ...], column: int) -> object:
        if (row_number, column + 1) in merged_map:
            return merged_map[(row_number, column + 1)]
        return row[column] if column < len(row) else None

    unit_text = "|".join(
        str(value)
        for row in rows[:20]
        for value in row
        if value not in (None, "") and not isinstance(value, UnresolvedFormula)
    )
    unit_multiplier = 10_000 if "万元" in unit_text else 1
    block = _statement_header_block(rows, merged_map)
    if block is None:
        return None
    header_row, header_last_row, project_column = block

    normalized_to_id = {
        _normalize_item_name(item.name): item.item_id for item in rules.statement_items
    }
    ambiguities: list[tuple[str, tuple[str, ...]]] = []

    def _match_item_id(normalized: str) -> str | None:
        """多级匹配标准项目名：精确 → 序数前缀 → 别名 → 包含 → 编辑距离；歧义记入但不武断选中。"""
        item_id = normalized_to_id.get(normalized)
        if item_id is not None:
            return item_id
        stripped = re.sub(r"^[一二三四五六七八九十]+", "", normalized)
        item_id = normalized_to_id.get(stripped)
        if item_id is not None:
            return item_id
        alias = _ITEM_ALIASES.get(normalized) or _ITEM_ALIASES.get(stripped)
        if alias is not None:
            item_id = normalized_to_id.get(alias)
            if item_id is not None:
                return item_id
        standards = [
            (item.item_id, _normalize_item_name(item.name))
            for item in rules.statement_items
        ]
        fuzzy: list[str] = []
        for std_id, std in standards:
            if not std:
                continue
            shorter, longer = (stripped, std) if len(stripped) <= len(std) else (std, stripped)
            if len(shorter) >= 6 and shorter in longer:
                fuzzy.append(std_id)
        if not fuzzy:
            for std_id, std in standards:
                if not std:
                    continue
                if len(max(stripped, std, key=len)) >= 6 and _edit_distance_at_most(stripped, std):
                    fuzzy.append(std_id)
        unique = tuple(dict.fromkeys(fuzzy))
        if len(unique) == 1:
            return unique[0]
        if len(unique) > 1:
            ambiguities.append((stripped, unique))
        return None

    activity_sections = tuple(
        dict.fromkeys(
            item.section
            for item in rules.statement_items
            if item.name.endswith("现金流入小计") or item.name.endswith("现金流出小计")
        )
    )
    data_records: list[tuple[int, tuple[object, ...], str]] = []
    for row_number in range(header_last_row + 1, len(rows) + 1):
        row = rows[row_number - 1]
        raw_name = _cell_at(row_number, row, project_column)
        if raw_name in (None, "") or isinstance(raw_name, UnresolvedFormula):
            continue
        name = str(raw_name).strip()
        if _normalize_item_name(name) == "项目":
            continue
        data_records.append((row_number, row, name))

    row_item_ids: dict[int, str | None] = {}
    row_ambiguous: dict[int, tuple[str, ...]] = {}
    section_rows: set[int] = set()
    current_section: str | None = None
    for row_number, _, name in data_records:
        normalized = _normalize_item_name(name)
        stripped = re.sub(r"^[一二三四五六七八九十]+", "", normalized)
        section_hit = next(
            (
                sec
                for sec in activity_sections
                if stripped == sec
                or stripped == f"{sec}产生的现金流量"
                or (
                    stripped.startswith(sec)
                    and "现金流量" in stripped
                    and not any(word in stripped for word in ("小计", "净额", "收到", "支付"))
                )
            ),
            None,
        )
        if section_hit is not None:
            current_section = section_hit
            section_rows.add(row_number)
            row_item_ids[row_number] = None
            continue
        before = len(ambiguities)
        item_id = _match_item_id(normalized)
        if item_id is None and current_section and stripped in ("现金流入小计", "现金流出小计"):
            target = next(
                (
                    item.item_id
                    for item in rules.statement_items
                    if item.section == current_section
                    and _normalize_item_name(item.name) == f"{current_section}{stripped}"
                ),
                None,
            )
            if target is not None:
                item_id = target
                del ambiguities[before:]
        row_item_ids[row_number] = item_id
        if item_id is None and len(ambiguities) > before:
            row_ambiguous[row_number] = ambiguities[-1][1]

    item_rows = [
        row for row_number, row, _ in data_records if row_number not in section_rows
    ]
    hits = sum(
        1
        for row_number, _, _ in data_records
        if row_number not in section_rows and row_item_ids[row_number] is not None
    )
    matched_item_ids = {
        row_item_ids[row_number]
        for row_number in row_item_ids
        if row_number not in section_rows and row_item_ids[row_number] is not None
    }
    if not item_rows or hits == 0 or len(matched_item_ids) < 5:
        return None  # 项目列零命中或仅期初期末等少量勾稽行（如余额资料表），不是现流正表
    if hits / len(item_rows) < 0.5:
        return _mapping_question(
            "statement_header",
            f"项目列与标准现流项目匹配率过低（{hits}/{len(item_rows)}），未认定为现流正表",
            header_row,
            sheet_name,
        )

    header_texts: list[str] = []
    header_width = max(
        (len(row) for row in rows[header_row - 1 : header_last_row]), default=0
    )
    for column in range(header_width):
        parts: list[str] = []
        for row_number in range(header_row, header_last_row + 1):
            value = _cell_at(row_number, rows[row_number - 1], column)
            if value is not None and not isinstance(value, UnresolvedFormula):
                text = _normalize_item_name(str(value))
                if text and text not in parts:
                    parts.append(text)
        header_texts.append("".join(parts))

    prior_column = next(
        (index for index, text in enumerate(header_texts) if "上期" in text or "上年" in text),
        None,
    )

    def _numeric_share(column: int) -> float:
        values = [
            row[column] for row in item_rows
            if column < len(row) and row[column] not in (None, "")
        ]
        if not values:
            return 0.0
        numeric = sum(
            1 for value in values
            if isinstance(value, (int, float)) and not isinstance(value, bool)
        )
        return numeric / len(values)

    def _is_sequence_column(column: int) -> bool:
        values = [
            row[column] for row in item_rows
            if column < len(row) and isinstance(row[column], (int, float)) and not isinstance(row[column], bool)
        ]
        return bool(values) and [int(value) for value in values] == list(range(1, len(values) + 1))

    candidates = [
        index
        for index in range(len(header_texts))
        if index != project_column
        and index != prior_column
        and "行次" not in header_texts[index]
        and "序号" not in header_texts[index]
        and _numeric_share(index) >= 0.6
        and not _is_sequence_column(index)
    ]
    if not candidates:
        first_error = next(
            (
                value.message
                for row in item_rows
                for value in row[project_column + 1 :]
                if isinstance(value, UnresolvedFormula)
            ),
            None,
        )
        reason = (
            f"本期金额公式无法可靠计算：{first_error}"
            if first_error
            else "项目列已匹配标准项目，但未找到数值占比足够且非行次/上期的本期金额列"
        )
        return _mapping_question("statement_header", reason, header_row, sheet_name)
    best_share = max(_numeric_share(index) for index in candidates)
    tied = [index for index in candidates if _numeric_share(index) == best_share]
    if len(tied) > 1:
        preferred = [
            index for index in tied
            if any(word in header_texts[index] for word in ("本期", "本年", "金额"))
        ]
        if preferred:
            tied = preferred
    # 多时间列：并列时结合明细日期区间推断本期年份，命中含该年份表头的列（A3）
    if len(tied) > 1 and reference_years:
        year = max(reference_years)
        year_hits = [
            index for index in tied if str(year) in str(header_texts[index])
        ]
        if year_hits:
            tied = year_hits
    if len(tied) > 1:
        return _mapping_question("statement_header", "本期金额列存在并列候选，无法确定", header_row, sheet_name)
    current_column = tied[0]
    values: dict[str, int | None] = {}
    prior_values: dict[str, int | None] = {}
    custom_rows: list[ExistingCustomRow] = []
    last_standard_id = ""
    for row_number, row, name in data_records:
        if row_number in section_rows:
            continue
        normalized = _normalize_item_name(name)
        item_id = row_item_ids[row_number]
        if item_id is None:
            ambiguous = row_ambiguous.get(row_number)
            if ambiguous is not None:
                names = " / ".join(rules.item_by_id[item_id].name for item_id in ambiguous)
                return _mapping_question(
                    "statement_item",
                    f"该行可匹配多个标准项目：{names}，请确认",
                    row_number,
                    sheet_name,
                )
        current_value = row[current_column] if current_column < len(row) else None
        prior_value = row[prior_column] if prior_column is not None and prior_column < len(row) else None
        if isinstance(current_value, UnresolvedFormula):
            coord = f"{sheet_name}!{get_column_letter(current_column + 1)}{row_number}"
            return _mapping_question(
                "statement_item",
                f"本期金额公式无法可靠计算（{coord}）：{current_value.message}",
                row_number,
                sheet_name,
            )
        if isinstance(prior_value, UnresolvedFormula):
            coord = f"{sheet_name}!{get_column_letter(prior_column + 1)}{row_number}"
            return _mapping_question(
                "statement_item",
                f"上期金额公式无法可靠计算（{coord}）：{prior_value.message}",
                row_number,
                sheet_name,
            )
        # 占位符（如"——"）视为无金额，节标题行才能正确跳过
        if isinstance(current_value, str) and current_value.strip() in {"——", "—", "–", "-", "―"}:
            current_value = None
        if isinstance(prior_value, str) and prior_value.strip() in {"——", "—", "–", "-", "―"}:
            prior_value = None
        # 纯空白字符串金额视为无金额（注释行等）
        if isinstance(current_value, str) and not current_value.strip():
            current_value = None
        if isinstance(prior_value, str) and not prior_value.strip():
            prior_value = None
        # 金融企业专用行（△ 前缀）金额全为零或无金额时不参与一般企业正表核对，直接跳过
        if name.startswith("△") and not current_value and not prior_value:
            continue
        # 未识别行金额全为零或无金额时同样无核对信息，直接跳过（客户常原样保留无△前缀的金融企业专用行）
        if item_id is None and not current_value and not prior_value:
            continue
        if item_id is not None:
            values[item_id] = _amount_to_cent(current_value, unit_multiplier)
            prior_values[item_id] = _amount_to_cent(prior_value, unit_multiplier)
            last_standard_id = item_id
            continue
        if current_value in (None, ""):
            continue  # 节标题等无金额行跳过
        last_item = rules.item_by_id.get(last_standard_id)
        if last_standard_id and (
            name.startswith("其中")
            or (
                last_item is not None
                and last_item.is_leaf
                and not any(term in name for term in ("合计", "总额", "净额", "余额", "影响"))
            )
        ):
            custom_rows.append(
                ExistingCustomRow(
                    name,
                    last_standard_id,
                    _amount_to_cent(current_value, unit_multiplier),
                    _amount_to_cent(prior_value, unit_multiplier),
                    f"A{row_number}",
                )
            )
            continue
        return _mapping_question("statement_item", name, row_number, sheet_name)

    if len(values) != len(rules.statement_items):
        missing = next(
            item.item_id for item in rules.statement_items if item.item_id not in values
        )
        return _mapping_question(
            "statement_item",
            f"缺少标准项目 {missing}",
            header_row,
            sheet_name,
        )
    return ExistingStatementResult(
        values,
        prior_values,
        dict(values),
        tuple(custom_rows),
        unit_multiplier,
        sheet_name,
    )


def _statement_candidate_rows(
    rows: list[tuple[object, ...]],
    merged_map: dict[tuple[int, int], object],
    standard_names: set[str],
) -> bool:
    block = _statement_header_block(rows, merged_map)
    if block is None:
        return False
    _, header_last_row, project_column = block
    matched: set[str] = set()
    for row in rows[header_last_row:]:
        value = row[project_column] if project_column < len(row) else None
        if value in (None, "") or isinstance(value, UnresolvedFormula):
            continue
        normalized = _normalize_item_name(str(value))
        stripped = re.sub(r"^[一二三四五六七八九十]+", "", normalized)
        alias = _ITEM_ALIASES.get(normalized) or _ITEM_ALIASES.get(stripped)
        if alias:
            matched.add(alias)
        elif normalized in standard_names:
            matched.add(normalized)
        elif stripped in standard_names:
            matched.add(stripped)
    return len(matched) >= 5


def detect_statement_sheets(
    path: Path,
    rules: RulePack,
    reference_years: frozenset[int] = frozenset(),
) -> dict[str, ExistingStatementResult | MappingQuestion | None]:
    """逐工作表识别客户现有正表。键为工作表名，None 表示该表不是正表。

    提供按工作表粒度的识别能力，供"明细与正表同文件"双角色读取使用，
    避免一个文件只能被读成明细或正表中的单一角色。
    """
    from cashflow_direct.workbook_structure import _xml_sheet_metadata

    merges_by_sheet = {
        name: merges
        for name, (merges, _) in _xml_sheet_metadata(path).items()
    }
    standard_names = {_normalize_item_name(item.name) for item in rules.statement_items}
    workbook = open_workbook_robust(path)
    try:
        candidates = []
        resolved: dict[str, ExistingStatementResult | MappingQuestion | None] = {
            worksheet.title: None for worksheet in workbook.worksheets
        }
        for worksheet in workbook.worksheets:
            preview = [tuple(row) for row in worksheet.iter_rows(max_row=200, values_only=True)]
            merged_map = _merged_value_map_from_ranges(
                preview, merges_by_sheet.get(worksheet.title, ())
            )
            if _statement_candidate_rows(preview, merged_map, standard_names):
                candidates.append(worksheet)
        if candidates:
            formula_workbook = load_workbook(path, read_only=True, data_only=False, keep_vba=False)
            try:
                formula_sheets = {sheet.title: sheet for sheet in formula_workbook.worksheets}
                for worksheet in candidates:
                    resolved[worksheet.title] = _parse_statement_rows(
                        _resolved_sheet_rows(worksheet, formula_sheets[worksheet.title]),
                        worksheet.title,
                        rules,
                        reference_years,
                        merges_by_sheet.get(worksheet.title, ()),
                    )
            finally:
                formula_workbook.close()
        return resolved
    finally:
        workbook.close()


def read_non_statement_cash_balances(
    path: Path,
    rules: RulePack,
    exclude_sheets: frozenset[str] = frozenset(),
) -> dict[str, tuple[int, int]]:
    """只从非正表余额资料读取现金余额；公式无缓存且无法可靠计算时明确报错。"""
    from cashflow_direct.workbook_structure import _xml_sheet_metadata

    merges_by_sheet = {
        name: merges for name, (merges, _) in _xml_sheet_metadata(path).items()
    }
    standard_names = {_normalize_item_name(item.name) for item in rules.statement_items}
    workbook = open_workbook_robust(path)
    try:
        hits_by_sheet: dict[str, list[tuple[int, int, str, int, int, tuple[object, ...]]]] = {}
        for worksheet in workbook.worksheets:
            if worksheet.title in exclude_sheets:
                continue
            rows = [tuple(row) for row in worksheet.iter_rows(max_row=200, values_only=True)]
            if not rows:
                continue
            merged_map = _merged_value_map_from_ranges(
                rows, merges_by_sheet.get(worksheet.title, ())
            )
            if _statement_candidate_rows(rows, merged_map, standard_names):
                continue
            priority = 2 if "余额" in worksheet.title else 1
            unit_text = "|".join(
                str(value)
                for row in rows[:20]
                for value in row[:10]
                if value not in (None, "") and not isinstance(value, UnresolvedFormula)
            )
            multiplier = 10_000 if "万元" in unit_text else 1
            for r_idx, row in enumerate(rows):
                for index, value in enumerate(row):
                    if not isinstance(value, str):
                        continue
                    key = None
                    if "期初现金及现金等价物余额" in value:
                        key = "opening_cent"
                    elif "期末现金及现金等价物余额" in value:
                        key = "closing_cent"
                    elif "汇率变动对现金" in value and "影响" in value:
                        key = "fx_cent"
                    elif "现金及现金等价物净增加额" in value:
                        key = "net_cash_cent"
                    if key is not None:
                        hits_by_sheet.setdefault(worksheet.title, []).append(
                            (r_idx, index, key, priority, multiplier, row)
                        )
        found: dict[str, tuple[int, int]] = {}
        if not hits_by_sheet:
            return found
        formula_workbook = load_workbook(path, read_only=True, data_only=False, keep_vba=False)
        try:
            formula_sheets = {sheet.title: sheet for sheet in formula_workbook.worksheets}
            for sheet_name, hits in hits_by_sheet.items():
                worksheet = workbook[sheet_name]
                values_rows = [list(row) for row in worksheet.iter_rows(max_row=200, values_only=True)]
                formulas_rows = [
                    list(row)
                    for row in formula_sheets[sheet_name].iter_rows(max_row=200, values_only=True)
                ]
                resolver = _SheetFormulaResolver(sheet_name, values_rows, formulas_rows)
                cached_rows = [tuple(row) for row in values_rows]
                for r_idx, index, key, priority, multiplier, row in hits:
                    header_cells: tuple[object, ...] = ()
                    for above in range(r_idx - 1, max(-1, r_idx - 10), -1):
                        candidate_row = cached_rows[above]
                        if any(
                            isinstance(v, str) and any(t in v for t in ("项目", "行次", "本期", "上期"))
                            for v in candidate_row[:12]
                        ):
                            header_cells = candidate_row
                            break
                    explicit_cols: list[int] = []
                    other_cols: list[int] = []
                    for col in range(index + 1, min(len(row), index + 8)):
                        h_text = (
                            "" if col >= len(header_cells) or header_cells[col] is None
                            else str(header_cells[col])
                        )
                        if any(t in h_text for t in ("行次", "序号", "上期", "上年")):
                            continue
                        if any(t in h_text for t in ("本期", "本年", "金额")):
                            explicit_cols.append(col)
                        else:
                            other_cols.append(col)
                    best_col: int | None = None
                    for col in (explicit_cols or other_cols):
                        try:
                            raw_amount = resolver.cell(r_idx + 1, col + 1)
                        except StatementFormulaError as error:
                            raw_amount = UnresolvedFormula(str(error))
                        if isinstance(raw_amount, UnresolvedFormula):
                            raise ValueError(
                                f"现金余额公式无法可靠计算（{path.name}／{sheet_name}）：{raw_amount.message}"
                            )
                        if raw_amount in (None, ""):
                            if explicit_cols:
                                break
                            continue
                        best_col = col
                        break
                    if best_col is None:
                        continue
                    try:
                        amount = yuan_to_cent(resolver.cell(r_idx + 1, best_col + 1), multiplier)
                    except ValueError:
                        continue
                    if key not in found or priority > found[key][0]:
                        found[key] = (priority, amount)
        finally:
            formula_workbook.close()
        return found
    finally:
        workbook.close()


def parse_existing_statement(
    path: Path,
    rules: RulePack,
    reference_years: frozenset[int] = frozenset(),
) -> ExistingStatementResult | MappingQuestion:
    candidates = tuple(detect_statement_sheets(path, rules, reference_years).values())
    valid = tuple(item for item in candidates if isinstance(item, ExistingStatementResult))
    if len(valid) > 1:
        names = "、".join(item.sheet_name for item in valid)
        return _mapping_question(
            "statement_sheet",
            f"识别到多个现金流量表工作表：{names}",
            1,
        )
    if valid:
        return valid[0]
    question = next((item for item in candidates if isinstance(item, MappingQuestion)), None)
    return question or _mapping_question("statement_header", "未找到项目列或可用金额列", 1)


def compare_statement(
    existing: ExistingStatementResult,
    computed: StatementResult,
    *,
    system_adjustments: dict[str, int] | None = None,
    manual_adjustments: dict[str, int] | None = None,
    detail_reconstruction: StatementResult | None = None,
) -> StatementComparison:
    rows: list[ComparisonRow] = []
    for item_id, computed_value in computed.values.items():
        existing_value = existing.standardized_values.get(item_id)
        manual_value = (manual_adjustments or {}).get(item_id, 0)
        final_value = computed_value + manual_value
        detail_value = (
            computed_value
            if detail_reconstruction is None
            else detail_reconstruction.values[item_id]
        )
        rows.append(
            ComparisonRow(
                item_id,
                existing_value,
                computed_value,
                manual_value,
                final_value,
                None if existing_value is None else final_value - existing_value,
                computed.support_component_ids[item_id],
                (
                    computed_value - int(existing_value or 0)
                    if system_adjustments is None
                    else system_adjustments.get(item_id, 0)
                ),
                detail_value,
                None if existing_value is None else detail_value - existing_value,
            )
        )
    return StatementComparison(tuple(rows))


def reconcile_cash(
    statement: StatementResult,
    opening_cent: int | None,
    closing_cent: int | None,
    fx_cent: int | None,
    *,
    components: Sequence[CashflowComponent] = (),
    decisions: Sequence[ClassificationDecision] = (),
    confirmed_adjustment_cent: int = 0,
) -> ReconciliationResult:
    if opening_cent is None or closing_cent is None or fx_cent is None:
        return ReconciliationResult(
            _RECONCILIATION_STATUS["incomplete"], opening_cent, closing_cent, fx_cent, None, None
        )
    classified_net = (
        statement.values["CFO-NET"]
        + statement.values["CFI-NET"]
        + statement.values["CFF-NET"]
    )
    decision_by_id = {item.component_id: item for item in decisions}
    unresolved_components = tuple(
        component
        for component in components
        if (
            (decision := decision_by_id.get(component.component_id)) is not None
            and not decision.resolved
            and not decision.excluded
        )
    )
    pending_bridge_components = tuple(
        component
        for component in unresolved_components
        if (
            (decision := decision_by_id.get(component.component_id)) is not None
            and not decision.original_standard_item_id
        )
    )
    pending_net = sum(
        component.cash_delta_cent for component in pending_bridge_components
    )
    final_difference = (
        closing_cent
        - opening_cent
        - classified_net
        - fx_cent
        - confirmed_adjustment_cent
    )
    bridge_difference = final_difference - pending_net
    if not components and not decisions:
        status = (
            _RECONCILIATION_STATUS["legacy_match"]
            if final_difference == 0
            else _RECONCILIATION_STATUS["legacy_difference"]
        )
    elif bridge_difference == 0 and unresolved_components:
        status = _RECONCILIATION_STATUS["bridge_pending"]
    elif bridge_difference == 0 and final_difference == 0:
        status = _RECONCILIATION_STATUS["final_success"]
    else:
        status = _RECONCILIATION_STATUS["bridge_difference"]
    return ReconciliationResult(
        status,
        opening_cent,
        closing_cent,
        fx_cent,
        classified_net + fx_cent,
        final_difference,
        classified_net,
        pending_net,
        confirmed_adjustment_cent,
        bridge_difference,
        final_difference,
        tuple(component.component_id for component in unresolved_components),
    )
