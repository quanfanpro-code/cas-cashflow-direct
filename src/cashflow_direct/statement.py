from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from pathlib import Path

from cashflow_direct.classification import RulePack, standardize_flow_item
from cashflow_direct.components import InternalTransferLeg, entry_cash_delta_cent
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


_DATE_IN_TEXT = re.compile(r"(20\d{2})\s*[年./-]\s*(\d{1,2})\s*[月./-]\s*(\d{1,2})\s*日?")


def _statement_date(value: object) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        return None
    match = _DATE_IN_TEXT.search(value)
    if not match:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def statement_period_end(path: Path) -> str | None:
    """读取正表表头上方日期，返回报表截止日 YYYY-MM-DD。"""
    workbook = open_workbook_robust(path)
    try:
        ends: list[date] = []
        for worksheet in workbook.worksheets:
            rows = list(worksheet.iter_rows(values_only=True))
            header = next(
                (
                    index
                    for index, row in enumerate(rows)
                    if any(
                        _normalize_item_name(str(value)) == "项目"
                        for value in row
                        if value is not None
                    )
                ),
                None,
            )
            if header is None:
                continue
            for row in rows[:header]:
                ends.extend(
                    parsed for value in row if (parsed := _statement_date(value)) is not None
                )
        return max(ends).isoformat() if ends else None
    finally:
        workbook.close()


def journal_out_of_period(
    entries: Sequence[NormalizedEntry], period_end: str
) -> tuple[int, str, str]:
    """返回不在正表当年且不晚于截止日的分录条数及最早、最晚日期。"""
    year = period_end[:4]
    outside = [
        entry.voucher_date[:10]
        for entry in entries
        if entry.voucher_date
        and (entry.voucher_date[:4] != year or entry.voucher_date[:10] > period_end)
    ]
    return (len(outside), min(outside), max(outside)) if outside else (0, "", "")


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
    return yuan_to_cent(value) * unit_multiplier


def _parse_statement_rows(
    rows: list[tuple[object, ...]],
    sheet_name: str,
    rules: RulePack,
    reference_years: frozenset[int] = frozenset(),
) -> ExistingStatementResult | MappingQuestion | None:
    unit_text = "|".join(
        str(value)
        for row in rows[:20]
        for value in row
        if value not in (None, "")
    )
    unit_multiplier = 10_000 if "万元" in unit_text else 1
    header_row = None
    project_column = None
    header_texts: list[str] = []
    for row_index, row in enumerate(rows, 1):
        texts = [_normalize_item_name(str(value)) if value is not None else "" for value in row]
        project = next((index for index, text in enumerate(texts) if text == "项目"), None)
        if project is not None:
            header_row = row_index
            project_column = project
            header_texts = texts
            break
    if header_row is None or project_column is None:
        return None

    normalized_to_id = {
        _normalize_item_name(item.name): item.item_id for item in rules.statement_items
    }
    # 模糊匹配命中多个不同项目的歧义记录：(归一化后文字, 候选项目id)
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

    item_rows = [
        row for row in rows[header_row:]
        if project_column < len(row) and row[project_column] not in (None, "")
    ]
    hits = sum(
        1 for row in item_rows
        if _match_item_id(_normalize_item_name(str(row[project_column]))) is not None
    )
    if not item_rows or hits == 0:
        return None  # 项目列零命中，不是现流正表
    if hits / len(item_rows) < 0.5:
        return _mapping_question(
            "statement_header",
            f"项目列与标准现流项目匹配率过低（{hits}/{len(item_rows)}），未认定为现流正表",
            header_row,
            sheet_name,
        )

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
        return None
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
    for row_number, row in enumerate(rows[header_row:], header_row + 1):
        if project_column >= len(row):
            continue
        raw_name = row[project_column]
        if raw_name in (None, ""):
            continue
        name = str(raw_name).strip()
        normalized = _normalize_item_name(name)
        stripped = re.sub(r"^[一二三四五六七八九十]+", "", normalized)
        item_id = _match_item_id(normalized)
        if item_id is None:
            ambiguous = next(
                (ids for text, ids in ambiguities if text == stripped), None
            )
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


def detect_statement_sheets(
    path: Path,
    rules: RulePack,
    reference_years: frozenset[int] = frozenset(),
) -> dict[str, ExistingStatementResult | MappingQuestion | None]:
    """逐工作表识别客户现有正表。键为工作表名，None 表示该表不是正表。

    提供按工作表粒度的识别能力，供"明细与正表同文件"双角色读取使用，
    避免一个文件只能被读成明细或正表中的单一角色。
    """
    workbook = open_workbook_robust(path)
    try:
        return {
            worksheet.title: _parse_statement_rows(
                list(worksheet.iter_rows(values_only=True)),
                worksheet.title,
                rules,
                reference_years,
            )
            for worksheet in workbook.worksheets
        }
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
