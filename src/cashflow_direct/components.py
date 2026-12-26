from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace

from cashflow_direct.models import CashflowComponent, NormalizedEntry, SourceLocator
from cashflow_direct.component_structure import (
    VoucherStructurePlan, plan_from_agent_proposal, resolve_voucher_structure,
    resolved_structure_policy, structure_word_layers,
)
from cashflow_direct.money import stable_id
from cashflow_direct.account_mapping import extract_original_level1
from cashflow_direct.rule_registry import default_rule_registry


_SPECIAL_POLICY = default_rule_registry().special_policy
_CASH_SCOPE_POLICY = _SPECIAL_POLICY["cash_scope"]
_COMPONENT_POLICY = _SPECIAL_POLICY["component_structure"]
CASH_TERMS = tuple(_CASH_SCOPE_POLICY["cash_terms"])
CASH_EQUIVALENT_TERMS = tuple(_CASH_SCOPE_POLICY["cash_equivalent_terms"])
NONCASH_SUMMARY_TERMS = tuple(default_rule_registry().summary_semantics.get("summary_structure_terms", {}).get("noncash_summary_terms", ()))
_NEGATION_EXPRESSIONS = tuple(
    str(value)
    for value in default_rule_registry().summary_semantics.get("negation_matching", {}).get("expressions", ())
    if value
)
INFLOW_ITEM_TERMS = tuple(_COMPONENT_POLICY["inflow_item_terms"])
OUTFLOW_ITEM_TERMS = tuple(_COMPONENT_POLICY["outflow_item_terms"])
def structure_term_policy() -> dict[str, dict[str, object]]:
    return structure_word_layers()


def _relation_policy() -> dict[str, object]:
    return resolved_structure_policy(_COMPONENT_POLICY["relations"])


SINGLE_CASH_SAME_SUMMARY_EXACT_MATCH = bool(
    _COMPONENT_POLICY["single_cash_same_summary_exact_match"]
)
MAX_AMOUNT_COMBINATION_ROWS = 64
MAX_AMOUNT_COMBINATION_STATES = 50_000


@dataclass(frozen=True, slots=True)
class CashScopeCandidate:
    account_key: str
    account_names: tuple[str, ...]
    debit_cent: int
    credit_cent: int
    net_change_cent: int
    restricted_terms: tuple[str, ...]
    system_suggestion: str
    cash_equivalent_terms: tuple[str, ...] = ()
    period_change_terms: tuple[str, ...] = ()
    standard_account_names: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CashScopeProposal:
    candidates: tuple[CashScopeCandidate, ...]


@dataclass(frozen=True, slots=True)
class CashScope:
    included_keys: frozenset[str]
    excluded_keys: frozenset[str]
    account_names_by_key: tuple[tuple[str, tuple[str, ...]], ...]
    scope_hash: str


@dataclass(frozen=True, slots=True)
class InternalTransferLeg:
    voucher_key: str
    entry_id: str
    matched_cent: int


@dataclass(frozen=True, slots=True)
class RoughReconciliation:
    applicable: bool
    status: str
    detail_sum_cent: int | None
    expected_cent: int | None
    difference_cent: int | None
    source_file_ids: tuple[str, ...] = ()
    check_basis: str = ""
    note: str = ""


@dataclass(frozen=True, slots=True)
class CounterpartLevel1Check:
    cash_entry_id: str
    source: SourceLocator
    declared_counterpart: str
    declared_level1: str
    actual_level1s: tuple[str, ...]
    component_ids: tuple[str, ...]
    status: str
    reason: str


@dataclass(frozen=True, slots=True)
class ComponentBuildResult:
    components: tuple[CashflowComponent, ...]
    excluded_internal_transfers: tuple[InternalTransferLeg, ...]
    unresolved_cash_delta_cent: int = 0
    source_allocations: tuple[ComponentSourceAllocation, ...] = ()
    structure_requests: tuple[ComponentStructureRequest, ...] = ()
    structure_plans: tuple[VoucherStructurePlan, ...] = ()
    counterpart_level1_checks: tuple[CounterpartLevel1Check, ...] = ()


@dataclass(frozen=True, slots=True)
class ComponentStructureRequest:
    voucher_key: str
    cash_delta_cent: int
    candidate_entry_id_combinations: tuple[tuple[str, ...], ...]
    reason: str
    candidate_plans: tuple[VoucherStructurePlan, ...] = ()
    unresolved_entry_ids: tuple[str, ...] = ()
    search_complete: bool = True
    exposure_cent: int = 0
    suggested_agent_plan: Mapping[str, object] | None = None


@dataclass(frozen=True, slots=True)
class ComponentSourceAllocation:
    component_id: str
    entry_id: str
    allocated_cent: int


@dataclass(frozen=True, slots=True)
class CashRowCleanupRequest:
    """无法可靠定位现金腿时，交给用户清洗输入的最小定位信息。"""

    voucher_key: str
    entry_ids: tuple[str, ...]
    reason: str


def _account_key(account_name: str) -> str:
    match = re.match(r"\s*(\d{4,})", account_name)
    return match.group(1) if match else "".join(account_name.split())


def account_key_for_entry(
    entry: NormalizedEntry, *, counterpart: bool = False
) -> str:
    if not counterpart and entry.account_code.strip():
        return "".join(entry.account_code.split())
    name = entry.counterpart_name if counterpart else entry.account_name
    return _account_key(name)


def _counterpart_is_included_cash(entry: NormalizedEntry, scope: CashScope) -> bool:
    """对方可写账户编码、已确认全名或一级别名；具体排除账户不继承纳入属性。"""
    if not entry.counterpart_name:
        return False
    key = account_key_for_entry(entry, counterpart=True)
    named_keys = {
        account_key for account_key, names in scope.account_names_by_key
        if any(_account_key(name) == key for name in names)
    }
    if named_keys:
        return bool(named_keys.intersection(scope.included_keys)) and not bool(
            named_keys.intersection(scope.excluded_keys)
        )
    return key in scope.included_keys


def find_cash_row_cleanup_requests(
    entries: Sequence[NormalizedEntry], scope: CashScope
) -> tuple[CashRowCleanupRequest, ...]:
    """找出带现金流痕迹、但无法确认哪一行是现金分录的凭证。"""
    grouped: dict[str, list[NormalizedEntry]] = defaultdict(list)
    for entry in entries:
        grouped[entry.voucher_key].append(entry)

    requests: list[CashRowCleanupRequest] = []
    for voucher_key, voucher_entries in grouped.items():
        has_included_cash = any(
            entry.account_name
            and account_key_for_entry(entry) in scope.included_keys
            for entry in voucher_entries
        )
        has_named_included_cash = any(
            _counterpart_is_included_cash(entry, scope)
            for entry in voucher_entries
        )
        if has_included_cash or has_named_included_cash:
            continue
        has_confirmed_excluded_cash = any(
            entry.account_name
            and account_key_for_entry(entry) in scope.excluded_keys
            for entry in voucher_entries
        )
        if has_confirmed_excluded_cash:
            # 整张凭证只有已排除现金范围的账户，不构成现金及现金等价物流量。
            continue

        ambiguous: list[NormalizedEntry] = []
        for entry in voucher_entries:
            account_key = account_key_for_entry(entry) if entry.account_name else ""
            confirmed_excluded_cash = bool(account_key and account_key in scope.excluded_keys)
            has_flow_evidence = bool(
                entry.original_flow_item.strip() or entry.flow_amount_cent
            )
            structurally_marked_cash = entry.retained_side == "cash"
            if (has_flow_evidence or structurally_marked_cash) and not confirmed_excluded_cash:
                ambiguous.append(entry)
        if ambiguous:
            requests.append(
                CashRowCleanupRequest(
                    voucher_key=voucher_key,
                    entry_ids=tuple(entry.entry_id for entry in ambiguous),
                    reason=(
                        "存在现流项目、现流金额或现金行标记，但找不到已确认范围内的现金账户行，"
                        "也没有明确指向该现金账户的对方科目"
                    ),
                )
            )
    return tuple(requests)


def _account_identity(entry: NormalizedEntry) -> str:
    return (
        "".join(entry.account_code.split())
        if entry.account_code.strip()
        else "".join(entry.account_name.split())
    )


def _looks_like_cash(account_name: str) -> bool:
    return bool(account_name) and any(term in account_name for term in CASH_TERMS)


def _looks_like_cash_scope_candidate(account_name: str) -> bool:
    return bool(account_name) and any(
        term in account_name for term in (*CASH_TERMS, *CASH_EQUIVALENT_TERMS)
    )


def discover_cash_scope(entries: Sequence[NormalizedEntry]) -> CashScopeProposal:
    grouped: dict[str, list[tuple[NormalizedEntry, str, int, int]]] = defaultdict(list)
    for entry in entries:
        if _looks_like_cash_scope_candidate(entry.account_name):
            grouped[account_key_for_entry(entry)].append(
                (
                    entry,
                    entry.original_account_name or entry.account_name,
                    entry.debit_cent,
                    entry.credit_cent,
                )
            )
        elif entry.retained_side == "counterpart" and _looks_like_cash_scope_candidate(entry.counterpart_name):
            grouped[account_key_for_entry(entry, counterpart=True)].append(
                (
                    entry,
                    entry.original_counterpart_name or entry.counterpart_name,
                    entry.credit_cent,
                    entry.debit_cent,
                )
            )
    layers = structure_word_layers()
    restricted_hints = tuple(layers["account"]["restricted_terms"])
    period_terms = tuple(layers["summary"]["period_change_terms"])
    neg_exprs = _negation_expressions()
    candidates: list[CashScopeCandidate] = []
    for key, items in sorted(grouped.items()):
        names = tuple(sorted({name for _, name, _, _ in items}))
        standard_names = tuple(sorted({
            entry.account_name
            if _looks_like_cash_scope_candidate(entry.account_name)
            else entry.counterpart_name
            for entry, _, _, _ in items
        }))
        debit = sum(item_debit for _, _, item_debit, _ in items)
        credit = sum(item_credit for _, _, _, item_credit in items)
        restrictions = tuple(
            term for term in restricted_hints
            if any(_unnegated_term_present(name, term, neg_exprs) for name in (*names, *standard_names))
        )
        product_names = standard_names or names
        cash_equivalent_terms = tuple(
            term for term in CASH_EQUIVALENT_TERMS
            if any(_node_product_match(name, term, neg_exprs) for name in product_names)
        )
        period_change_terms = tuple(
            term
            for term in period_terms
            if any(term in entry.summary for entry, _, _, _ in items)
        )
        suggestion = (
            "clarify_period_change"
            if period_change_terms
            else "confirm_cash_equivalent"
            if cash_equivalent_terms
            else "confirm"
            if restrictions
            else "include"
        )
        candidates.append(
            CashScopeCandidate(
                key,
                names,
                debit,
                credit,
                debit - credit,
                restrictions,
                suggestion,
                cash_equivalent_terms,
                period_change_terms,
                standard_names,
            )
        )
    return CashScopeProposal(tuple(candidates))


def confirm_cash_scope(
    proposal: CashScopeProposal,
    decisions: Mapping[str, object],
) -> CashScope:
    expected = {candidate.account_key for candidate in proposal.candidates}
    if set(decisions) != expected:
        raise ValueError("等待现金范围确认：每个候选均需选择 include 或 exclude")
    candidate_by_key = {candidate.account_key: candidate for candidate in proposal.candidates}
    normalized: dict[str, str] = {}
    normalized_details: list[str] = []
    neg_exprs = _negation_expressions()
    for key, raw in decisions.items():
        candidate = candidate_by_key[key]
        detail = raw if isinstance(raw, Mapping) else {}
        status = str(detail.get("status", "")) if detail else str(raw)
        if status not in {"include", "exclude"}:
            raise ValueError("等待现金范围确认：每个候选均需选择 include 或 exclude")
        deposit_policy = _CASH_SCOPE_POLICY["withdrawable_deposit"]
        if (status == "include"
                and detail.get(deposit_policy["basis_field"]) == deposit_policy["basis_value"]):
            standard_names = candidate.standard_account_names or candidate.account_names
            if (not standard_names
                    or not all(extract_original_level1(name) in deposit_policy["require_level1"]
                               for name in standard_names)
                    or any(
                        _is_restricted_deposit_node(name, neg_exprs)
                        for name in (*candidate.account_names, *standard_names)
                    )
                    or any(
                        _node_product_match(name, term, neg_exprs)
                        for term in deposit_policy["forbidden_account_terms"]
                        for name in (*candidate.account_names, *standard_names)
                    )):
                raise ValueError("随时支取存款分支仅适用于无受限标志的银行存款，理财、债券和基金等投资不可使用")
            criteria = tuple(deposit_policy["required_facts"])
            if not all(detail.get(name) is True for name in criteria):
                raise ValueError("纳入随时支取存款前必须确认可随时全额支取本金、无提款限制及可随时支付")
            normalized_details.append(key + ":" + deposit_policy["basis_value"] + ":" + ",".join(criteria))
        elif candidate.cash_equivalent_terms and status == "include":
            criteria = tuple(_CASH_SCOPE_POLICY["cash_equivalent_required_facts"])
            if not detail or not all(detail.get(name) is True for name in criteria):
                raise ValueError("纳入现金等价物前必须确认期限短、流动性强、金额确定、价值变动风险小四项条件及可随时支付")
            normalized_details.append(key + ":" + ",".join(criteria))
        normalized[key] = status
    included = frozenset(key for key, value in normalized.items() if value == "include")
    excluded = frozenset(key for key, value in normalized.items() if value == "exclude")
    names = tuple((candidate.account_key, candidate.account_names) for candidate in proposal.candidates)
    source = "|".join(
        [*(f"{key}:{normalized[key]}" for key in sorted(expected)), *sorted(normalized_details)]
    )
    scope_hash = hashlib.sha256(source.encode("utf-8")).hexdigest()
    return CashScope(included, excluded, names, scope_hash)


def _keyword_direction(item: str) -> int | None:
    """标准项目名定收付方向：流出 -1，流入 +1，认不出 None。"""
    if any(term in item for term in OUTFLOW_ITEM_TERMS):
        return -1
    if any(term in item for term in INFLOW_ITEM_TERMS):
        return 1
    return None


def flow_direction_source(entry: NormalizedEntry) -> str:
    """该行现金方向的判定依据（写入留痕）。"""
    if entry.flow_amount_cent:
        return "借贷列+流量金额"
    return "借贷差额"


def entry_cash_delta_cent(entry: NormalizedEntry) -> int:
    if entry.flow_amount_cent:
        account_delta = entry.debit_cent - entry.credit_cent
        side_delta = (
            abs(entry.flow_amount_cent)
            if account_delta > 0
            else -abs(entry.flow_amount_cent)
            if account_delta < 0
            else entry.flow_amount_cent
        )
    else:
        side_delta = entry.debit_cent - entry.credit_cent
    return -side_delta if entry.retained_side == "counterpart" else side_delta


# 保留项目内既有测试和调用入口；正式跨模块调用使用公开名称。
_signed_flow = entry_cash_delta_cent


def compute_rough_reconciliation(
    entries: Sequence[NormalizedEntry],
    profiles: Mapping[str, object],
    opening_cent: int,
    closing_cent: int,
    fx_cent: int,
    *,
    cash_scope_keys: frozenset[str] | set[str] | None = None,
) -> RoughReconciliation:
    """单边明细沿用原口径；传入已确认现金范围时按实际现金行核对完整序时账。"""
    applicable_ids = tuple(
        sorted(
            file_id
            for file_id, profile in profiles.items()
            if profile.has_flow_amount
            and profile.retained_side_values <= frozenset({"counterpart"})
        )
    )
    expected = closing_cent - opening_cent - fx_cent
    if applicable_ids:
        detail_sum = sum(
            entry_cash_delta_cent(entry)
            for entry in entries
            if entry.source.file_id in applicable_ids
        )
        difference = detail_sum - expected
        return RoughReconciliation(
            True,
            "相符" if difference == 0 else "存在差异",
            detail_sum,
            expected,
            difference,
            applicable_ids,
            "单边现流明细",
        )
    if not cash_scope_keys:
        return RoughReconciliation(False, "不适用", None, None, None, ())
    cash_entries = [
        entry
        for entry in entries
        if entry.account_name and account_key_for_entry(entry) in cash_scope_keys
    ]
    detail_sum = sum(entry.debit_cent - entry.credit_cent for entry in cash_entries)
    difference = detail_sum - expected
    return RoughReconciliation(
        True,
        "相符" if difference == 0 else "存在差异",
        detail_sum,
        expected,
        difference,
        tuple(sorted({entry.source.file_id for entry in cash_entries})),
        "完整序时账确认现金范围现金行",
        f"按 {len(cash_entries)} 行实际现金分录借贷净变动核对；差异仅留痕提示，不强行调平",
    )


def _component(
    voucher_key: str,
    sequence: int,
    amount: int,
    summary: str,
    counterpart_accounts: tuple[str, ...],
    item: str,
    source_keys: tuple[str, ...],
    anomalies: tuple[str, ...],
    evidence_strength: str,
) -> CashflowComponent:
    return CashflowComponent(
        component_id=stable_id("CMP", voucher_key, sequence, item, amount, *source_keys),
        voucher_key=voucher_key,
        summary=summary,
        cash_delta_cent=amount,
        counterpart_accounts=counterpart_accounts,
        original_item_text=item,
        source_keys=tuple(dict.fromkeys(source_keys)),
        anomalies=anomalies,
        evidence_strength=evidence_strength,
    )


def _negation_expressions() -> tuple[str, ...]:
    return _NEGATION_EXPRESSIONS


def _unnegated_term_present(
    text: str, term: str, negation_expressions: Sequence[str]
) -> bool:
    if not text or not term:
        return False
    start = text.find(term)
    while start != -1:
        before = text[:start]
        if not any(expr and before.endswith(expr) for expr in negation_expressions):
            return True
        start = text.find(term, start + 1)
    return False


def _account_nodes(account_name: str) -> tuple[str, ...]:
    nodes = []
    for part in re.split(r"[_/\>|：:\-—－]+", str(account_name or "")):
        node = re.sub(r"^\s*\d+\s*", "", part).replace(" ", "").strip()
        if node:
            nodes.append(node)
    return tuple(nodes)


_PRODUCT_NODE_PATTERNS: dict[str, re.Pattern[str]] = {}


def _node_product_match(account_name: str, term: str, negation_expressions: Sequence[str]) -> bool:
    suffixes = _CASH_SCOPE_POLICY["non_product_node_suffixes"]
    pattern = _PRODUCT_NODE_PATTERNS.get(term)
    if pattern is None:
        core = re.escape(term) if term.endswith("产品") else re.escape(term) + r"(?:产品)?"
        tail = r"(?:[0-9A-Za-z]+(?:号|期|款)?|[0-9一二三四五六七八九十半]+(?:个?月|天|年)|债券|存款)?"
        pattern = _PRODUCT_NODE_PATTERNS[term] = re.compile(rf".*?{core}{tail}")
    return any(
        not any(node.endswith(suffix) for suffix in suffixes)
        and pattern.fullmatch(node) is not None
        and _unnegated_term_present(node, term, negation_expressions)
        for node in _account_nodes(account_name)
    )


def _is_restricted_deposit_node(account_name: str, negation_expressions: Sequence[str]) -> bool:
    terms = _CASH_SCOPE_POLICY["restricted_deposit_terms"]
    return any(
        (node.endswith("存款") or node in terms)
        and any(_unnegated_term_present(node, term, negation_expressions) for term in terms)
        for node in _account_nodes(account_name)
    )


def _negated_in_clause(text: str, term_start: int, negation_expressions: Sequence[str]) -> bool:
    clause_start = max(
        (text.rfind(token, 0, term_start) for token in ("，", ",", "。", "；", ";")),
        default=-1,
    ) + 1
    window = text[clause_start:term_start]
    for expr in negation_expressions:
        pos = window.rfind(expr)
        if pos != -1 and len(window) - (pos + len(expr)) <= 3:
            return True
    return False


def _has_principal_and_interest(rows: Sequence[NormalizedEntry]) -> bool:
    account_words = structure_term_policy()["account"]
    p_terms = tuple(account_words["principal_account_terms"])
    i_terms = tuple(account_words["interest_account_terms"])
    if not p_terms or not i_terms:
        return False
    neg_exprs = _negation_expressions()
    interest_ids = {
        row.entry_id for row in rows
        if any(_unnegated_term_present(row.account_name, term, neg_exprs) for term in i_terms)
    }
    principal_ids = set()
    for row in rows:
        if row.entry_id in interest_ids:
            continue
        for term in p_terms:
            pos = row.account_name.find(term)
            while pos != -1:
                after = row.account_name[pos + len(term) :]
                if not any(after.startswith(it) for it in i_terms) and _unnegated_term_present(
                    row.account_name, term, neg_exprs
                ):
                    principal_ids.add(row.entry_id)
                pos = row.account_name.find(term, pos + 1)
    return bool(principal_ids and interest_ids)


def _voucher_non_cash_marks(entries: Sequence[NormalizedEntry], has_cash_leg: bool = False) -> tuple[str, ...]:
    """非现金标记保守：有现金腿才打 accrual_with_cash_leg，单凭摘要字样不标 non_cash。"""
    terms = tuple(structure_term_policy()["summary"]["noncash_summary_terms"])
    if (
        has_cash_leg
        and terms
        and entries
        and all(any(term in entry.summary for term in terms) for entry in entries)
    ):
        return ("accrual_with_cash_leg",)
    return ()


def _connected_summary(entries: Sequence[NormalizedEntry]) -> tuple[str, tuple[str, ...]]:
    summaries = tuple(dict.fromkeys(entry.summary for entry in entries if entry.summary))
    if len(summaries) == 1:
        return summaries[0], ()
    if not summaries:
        return "", ("summary_empty",)
    return "", ("summary_allocation_ambiguous",)


def _annotate_voucher_components(
    entries: Sequence[NormalizedEntry],
    components: Sequence[CashflowComponent],
    *,
    suppress_non_cash: bool = False,
    has_cash_leg: bool = False,
) -> list[CashflowComponent]:
    """为同一凭证的组件统一追加 non_cash / netting_suspect 标记。

    netting_suspect：同凭证同时存在大额流入与流出，却全部挂在同一方向标签时，
    标记送 AI 复核，不自动改分类。
    """
    extra = list(_voucher_non_cash_marks(entries, has_cash_leg))
    if suppress_non_cash:
        extra = [marker for marker in extra if marker != "non_cash"]
    directions = {1 if component.cash_delta_cent > 0 else -1 for component in components}
    if 1 in directions and -1 in directions:
        red_ids = {entry.entry_id for entry in entries if entry.flow_amount_cent < 0}
        red_explains = bool(red_ids) and all(
            (
                _keyword_direction(component.original_item_text) is not None
                and (
                    component.cash_delta_cent > 0
                    if _keyword_direction(component.original_item_text) == 1
                    else component.cash_delta_cent < 0
                )
            )
            or any(key in red_ids for key in component.source_keys)
            for component in components
        )
        label_dirs = {
            _keyword_direction(component.original_item_text)
            for component in components
            if component.original_item_text
        }
        if not red_explains and label_dirs and (label_dirs <= {1} or label_dirs <= {-1}):
            extra.append("netting_suspect")
    return [
        replace(component, anomalies=tuple(dict.fromkeys((*component.anomalies, *extra))))
        for component in components
    ]


def _build_one_sided(entry: NormalizedEntry) -> CashflowComponent:
    amount = entry_cash_delta_cent(entry)
    counterpart = (entry.account_name,) if entry.retained_side == "counterpart" and entry.account_name else ()
    usable_counterpart = entry.retained_side == "counterpart" and bool(entry.account_name)
    return _component(
        entry.voucher_key,
        1,
        amount,
        entry.summary,
        counterpart,
        entry.original_flow_item,
        (entry.entry_id,),
        tuple(
            dict.fromkeys(
                (*entry.input_issues, *(() if usable_counterpart else ("one_sided_source",)))
            )
        ),
        "medium" if usable_counterpart else "weak",
    )


def _match_internal_transfers(
    voucher_key: str,
    cash_entries: list[NormalizedEntry],
    external_amounts: Sequence[int] = (),
) -> tuple[dict[str, int], list[InternalTransferLeg]]:
    remaining = {entry.entry_id: entry_cash_delta_cent(entry) for entry in cash_entries}
    for external in external_amounts:
        candidates = (
            [entry for entry in cash_entries if remaining[entry.entry_id] > 0]
            if external > 0
            else [entry for entry in cash_entries if remaining[entry.entry_id] < 0]
        )
        amount_left = abs(external)
        for entry in candidates:
            available = abs(remaining[entry.entry_id])
            used = min(available, amount_left)
            remaining[entry.entry_id] -= used if external > 0 else -used
            amount_left -= used
            if amount_left == 0:
                break
    positives = [entry for entry in cash_entries if remaining[entry.entry_id] > 0]
    negatives = [entry for entry in cash_entries if remaining[entry.entry_id] < 0]
    excluded: list[InternalTransferLeg] = []
    for outgoing in negatives:
        for incoming in positives:
            if _account_identity(outgoing) == _account_identity(incoming):
                continue
            amount = min(-remaining[outgoing.entry_id], remaining[incoming.entry_id])
            if amount <= 0:
                continue
            remaining[outgoing.entry_id] += amount
            remaining[incoming.entry_id] -= amount
            excluded.extend(
                (
                    InternalTransferLeg(voucher_key, outgoing.entry_id, amount),
                    InternalTransferLeg(voucher_key, incoming.entry_id, amount),
                )
            )
            if remaining[outgoing.entry_id] == 0:
                break
    return remaining, excluded


def _unique_minimum_amount_rows(
    rows: Sequence[NormalizedEntry], target: int
) -> tuple[NormalizedEntry, ...]:
    combinations = _minimum_amount_row_combinations(rows, target)
    return combinations[0] if len(combinations) == 1 else ()


def _minimum_amount_row_combinations(
    rows: Sequence[NormalizedEntry], target: int
) -> tuple[tuple[NormalizedEntry, ...], ...]:
    if len(rows) > MAX_AMOUNT_COMBINATION_ROWS:
        return ()
    states: dict[int, tuple[int, tuple[tuple[int, ...], ...]]] = {0: (0, ((),))}
    for index, row in enumerate(rows):
        amount = entry_cash_delta_cent(row)
        if not amount:
            continue
        updated = dict(states)
        for total, (count, index_sets) in tuple(states.items()):
            new_total = total + amount
            candidates = tuple((*indices, index) for indices in index_sets)
            existing = updated.get(new_total)
            if existing is None or count + 1 < existing[0]:
                updated[new_total] = (count + 1, candidates[:20])
            elif count + 1 == existing[0]:
                merged = tuple(
                    dict.fromkeys((*existing[1], *candidates))
                )
                updated[new_total] = (existing[0], merged[:20])
        if len(updated) > MAX_AMOUNT_COMBINATION_STATES:
            return ()
        states = updated
    matched = states.get(target)
    if matched is None:
        return ()
    return tuple(
        tuple(rows[index] for index in indices)
        for indices in matched[1]
        if indices
    )


def _group_pairing_signature(main_ids, settlement_ids, cash_shares) -> tuple:
    return (
        frozenset(main_ids),
        frozenset(settlement_ids),
        tuple(sorted((s.entry_id, s.amount_cent) for s in cash_shares)),
    )


def _voucher_components(
    voucher_key: str,
    entries: list[NormalizedEntry],
    cash_entries: list[NormalizedEntry],
    selected_entry_ids: tuple[str, ...] = (),
    use_summary: bool = True,
) -> tuple[list[CashflowComponent], list[InternalTransferLeg]]:
    noncash = [entry for entry in entries if entry not in cash_entries]
    imbalance = sum(entry.debit_cent - entry.credit_cent for entry in entries)
    cash_delta = sum(
        entry.debit_cent - entry.credit_cent for entry in cash_entries
    )
    base_anomalies = tuple(
        dict.fromkeys(
            (*(("voucher_unbalanced",) if imbalance else ()),
             *(issue for entry in entries for issue in entry.input_issues))
        )
    )
    counterpart_accounts = tuple(dict.fromkeys(entry.account_name for entry in noncash if entry.account_name))
    labeled = [entry for entry in noncash if entry.original_flow_item]
    positions = {entry.entry_id: position for position, entry in enumerate(entries)}

    if use_summary and len(cash_entries) > 1 and all(entry.summary for entry in cash_entries):
        matched_groups = tuple(
            (
                cash_entry,
                tuple(
                    entry
                    for entry in noncash
                    if entry.summary == cash_entry.summary
                ),
            )
            for cash_entry in cash_entries
        )
        matched_ids = {
            entry.entry_id
            for _, matched in matched_groups
            for entry in matched
        }
        if (
            matched_ids == {entry.entry_id for entry in noncash}
            and all(matched for _, matched in matched_groups)
            and all(
                sum(entry_cash_delta_cent(entry) for entry in matched)
                == cash_entry.debit_cent - cash_entry.credit_cent
                for cash_entry, matched in matched_groups
            )
        ):
            components = [
                _component(
                    voucher_key,
                    sequence,
                    cash_entry.debit_cent - cash_entry.credit_cent,
                    cash_entry.summary,
                    tuple(
                        dict.fromkeys(
                            entry.account_name
                            for entry in matched
                            if entry.account_name
                        )
                    ),
                    next(
                        (
                            entry.original_flow_item
                            for entry in matched
                            if entry.original_flow_item
                        ),
                        "",
                    ),
                    (cash_entry.entry_id, *(entry.entry_id for entry in matched)),
                    base_anomalies,
                    "strong",
                )
                for sequence, (cash_entry, matched) in enumerate(matched_groups, 1)
            ]
            _, excluded = _match_internal_transfers(
                voucher_key,
                cash_entries,
                tuple(item.cash_delta_cent for item in components),
            )
            return components, excluded

    def belongs_to_excluded_cash(entry: NormalizedEntry) -> bool:
        if _looks_like_cash(entry.account_name):
            return False
        position = positions[entry.entry_id]
        neighbors = entries[max(0, position - 1):position] + entries[position + 1:position + 2]
        return any(
            neighbor not in cash_entries
            and _looks_like_cash(neighbor.account_name)
            and neighbor.summary == entry.summary
            and entry_cash_delta_cent(neighbor) == entry_cash_delta_cent(entry)
            for neighbor in neighbors
        )

    labeled = [entry for entry in labeled if not belongs_to_excluded_cash(entry)]
    labeled_flow_rows = [entry for entry in labeled if entry.flow_amount_cent]
    cash_directions = {
        1 if entry_cash_delta_cent(entry) > 0 else -1
        for entry in cash_entries
        if entry_cash_delta_cent(entry)
    }
    if len(cash_directions) > 1:
        supported_ids: set[str] = set()
        for direction in cash_directions:
            cash_direction_total = sum(
                entry_cash_delta_cent(entry)
                for entry in cash_entries
                if entry_cash_delta_cent(entry) * direction > 0
            )
            same_direction_labels = tuple(
                entry
                for entry in labeled_flow_rows
                if entry_cash_delta_cent(entry) * direction > 0
            )
            supported_ids.update(
                entry.entry_id
                for entry in _unique_minimum_amount_rows(
                    same_direction_labels, cash_direction_total
                )
            )
        labeled_flow_rows = [
            entry for entry in labeled_flow_rows if entry.entry_id in supported_ids
        ]
    if labeled_flow_rows:
        components = [
            _component(
                voucher_key,
                sequence,
                entry_cash_delta_cent(entry),
                entry.summary,
                (entry.account_name,) if entry.account_name else (),
                entry.original_flow_item,
                tuple(item.entry_id for item in cash_entries) + (entry.entry_id,),
                tuple(
                    dict.fromkeys(
                        (
                            *(("voucher_unbalanced",) if imbalance else ()),
                            *entry.input_issues,
                            *(("summary_empty",) if not entry.summary else ()),
                        )
                    )
                ),
                "strong",
            )
            for sequence, entry in enumerate(labeled_flow_rows, 1)
        ]
        allocated = sum(item.cash_delta_cent for item in components)
        residual = cash_delta - allocated
        if residual:
            residual_entries = [entry for entry in noncash if entry not in labeled_flow_rows]
            residual_summary, residual_anomalies = _connected_summary(residual_entries)
            components.append(
                _component(
                    voucher_key,
                    len(components) + 1,
                    residual,
                    residual_summary,
                    tuple(
                        dict.fromkeys(
                            entry.account_name for entry in residual_entries if entry.account_name
                        )
                    ),
                    "",
                    tuple(entry.entry_id for entry in cash_entries),
                    tuple(
                        dict.fromkeys(
                            (*base_anomalies, *residual_anomalies, "unallocated_cash")
                        )
                    ),
                    "weak",
                )
            )
        remaining, excluded = _match_internal_transfers(
            voucher_key, cash_entries, tuple(item.cash_delta_cent for item in components)
        )
        if sum(remaining.values()):
            components[-1] = replace(
                components[-1],
                anomalies=tuple(
                    dict.fromkeys((*components[-1].anomalies, "cash_allocation_mismatch"))
                ),
                evidence_strength="weak",
            )
        return components, excluded

    has_principal_and_interest = _has_principal_and_interest(noncash)
    if (
        use_summary
        and SINGLE_CASH_SAME_SUMMARY_EXACT_MATCH
        and len(cash_entries) == 1
        and cash_entries[0].summary
        and not labeled
        and not has_principal_and_interest
    ):
        cash_entry = cash_entries[0]
        same_summary_rows = tuple(
            entry for entry in noncash if entry.summary == cash_entry.summary
        )
        same_summary_combinations = _minimum_amount_row_combinations(
            same_summary_rows,
            cash_delta,
        )
        selected_combination: tuple[NormalizedEntry, ...] = ()
        if selected_entry_ids:
            selected = tuple(
                entry for entry in same_summary_rows if entry.entry_id in selected_entry_ids
            )
            if tuple(entry.entry_id for entry in selected) in {
                tuple(entry.entry_id for entry in combination)
                for combination in same_summary_combinations
            }:
                selected_combination = selected
        elif len(same_summary_combinations) == 1 and len(same_summary_combinations[0]) == 1:
            selected_combination = same_summary_combinations[0]
        if selected_combination:
            remaining, excluded = _match_internal_transfers(
                voucher_key, cash_entries, (cash_delta,)
            )
            return [
                _component(
                    voucher_key,
                    1,
                    cash_delta,
                    cash_entry.summary,
                    tuple(
                        dict.fromkeys(
                            entry.account_name
                            for entry in selected_combination
                            if entry.account_name
                        )
                    ),
                    next(
                        (
                            entry.original_flow_item
                            for entry in selected_combination
                            if entry.original_flow_item
                        ),
                        "",
                    ),
                    (cash_entry.entry_id, *(entry.entry_id for entry in selected_combination)),
                    base_anomalies,
                    "strong",
                )
            ], excluded

    amount_combinations = _minimum_amount_row_combinations(labeled, cash_delta)
    if selected_entry_ids:
        candidate_ids = {
            tuple(entry.entry_id for entry in combination)
            for combination in amount_combinations
        }
        if selected_entry_ids not in candidate_ids:
            raise ValueError(f"业务组成确认不属于既有候选组合：{voucher_key}")
        selected = set(selected_entry_ids)
        amount_matched_rows = tuple(
            entry for entry in labeled if entry.entry_id in selected
        )
    else:
        amount_matched_rows = (
            amount_combinations[0] if len(amount_combinations) == 1 else ()
        )
    if amount_matched_rows:
        components = [
            _component(
                voucher_key,
                sequence,
                entry_cash_delta_cent(entry),
                entry.summary,
                (entry.account_name,) if entry.account_name else (),
                entry.original_flow_item,
                tuple(item.entry_id for item in cash_entries) + (entry.entry_id,),
                tuple(
                    dict.fromkeys(
                        (
                            *(('voucher_unbalanced',) if imbalance else ()),
                            *entry.input_issues,
                            *(('summary_empty',) if not entry.summary else ()),
                        )
                    )
                ),
                "strong",
            )
            for sequence, entry in enumerate(amount_matched_rows, 1)
        ]
        remaining, excluded = _match_internal_transfers(
            voucher_key, cash_entries, tuple(item.cash_delta_cent for item in components)
        )
        if sum(remaining.values()):
            components[-1] = replace(
                components[-1],
                anomalies=tuple(
                    dict.fromkeys((*components[-1].anomalies, "cash_allocation_mismatch"))
                ),
                evidence_strength="weak",
            )
        return components, excluded

    by_item: dict[str, list[NormalizedEntry]] = defaultdict(list)
    for entry in labeled:
        direction = "in" if entry_cash_delta_cent(entry) > 0 else "out"
        by_item[f"{direction}\x1f{entry.original_flow_item}"].append(entry)
    principal_and_interest = (
        any(any(term in entry.account_name for term in ("借款", "债务")) for entry in noncash)
        and any("利息" in entry.account_name for entry in noncash)
    )
    if not by_item and principal_and_interest:
        for entry in noncash:
            direction = "in" if entry_cash_delta_cent(entry) > 0 else "out"
            by_item[f"{direction}\x1f{entry.account_name}"].append(entry)

    if len(by_item) <= 1:
        item_entries = next(iter(by_item.values()), [])
        item = item_entries[0].original_flow_item if item_entries else next(
            (entry.original_flow_item for entry in cash_entries if entry.original_flow_item), ""
        )
        remaining, excluded = _match_internal_transfers(voucher_key, cash_entries, (cash_delta,))
        if cash_delta == 0:
            return [], excluded
        summary, summary_anomalies = _connected_summary(item_entries or noncash)
        return [
            _component(
                voucher_key,
                1,
                cash_delta,
                summary,
                counterpart_accounts,
                item,
                tuple(entry.entry_id for entry in cash_entries) + tuple(
                    entry.entry_id for entry in item_entries
                ),
                tuple(dict.fromkeys((*base_anomalies, *summary_anomalies))),
                "strong" if noncash else "weak",
            )
        ], excluded

    components: list[CashflowComponent] = []
    for sequence, item_entries in enumerate(by_item.values(), 1):
        item = item_entries[0].original_flow_item
        amount = sum(entry_cash_delta_cent(entry) for entry in item_entries)
        item_accounts = tuple(dict.fromkeys(entry.account_name for entry in item_entries if entry.account_name))
        summary, summary_anomalies = _connected_summary(item_entries)
        components.append(
            _component(
                voucher_key,
                sequence,
                amount,
                summary,
                item_accounts,
                item,
                tuple(entry.entry_id for entry in cash_entries)
                + tuple(entry.entry_id for entry in item_entries),
                tuple(dict.fromkeys((*base_anomalies, *summary_anomalies))),
                "strong",
            )
        )
    allocated = sum(item.cash_delta_cent for item in components)
    residual = cash_delta - allocated
    if residual:
        residual_summary, residual_anomalies = _connected_summary(noncash)
        components.append(
            _component(
                voucher_key,
                len(components) + 1,
                residual,
                residual_summary,
                counterpart_accounts,
                "",
                tuple(entry.entry_id for entry in cash_entries),
                tuple(
                    dict.fromkeys(
                        (*base_anomalies, *residual_anomalies, "unallocated_cash")
                    )
                ),
                "weak",
            )
        )
    remaining, excluded = _match_internal_transfers(
        voucher_key, cash_entries, tuple(item.cash_delta_cent for item in components)
    )
    if sum(remaining.values()):
        components[-1] = _component(
            voucher_key,
            len(components),
            components[-1].cash_delta_cent,
            components[-1].summary,
            components[-1].counterpart_accounts,
            components[-1].original_item_text,
            components[-1].source_keys,
            tuple(dict.fromkeys(components[-1].anomalies + ("cash_allocation_mismatch",))),
            "weak",
        )
    return components, excluded


def _build_source_allocations(
    entries: Sequence[NormalizedEntry],
    components: Sequence[CashflowComponent],
    scope: CashScope,
) -> tuple[ComponentSourceAllocation, ...]:
    entries_by_voucher: dict[str, list[NormalizedEntry]] = defaultdict(list)
    entry_by_id = {entry.entry_id: entry for entry in entries}
    for entry in entries:
        entries_by_voucher[entry.voucher_key].append(entry)

    allocations: list[ComponentSourceAllocation] = []
    for voucher_key, voucher_components in _group_components(components).items():
        cash_entries = [
            entry
            for entry in entries_by_voucher.get(voucher_key, ())
            if entry.account_name
            and account_key_for_entry(entry) in scope.included_keys
            and not _counterpart_is_included_cash(entry, scope)
        ]
        remaining = {entry.entry_id: entry_cash_delta_cent(entry) for entry in cash_entries}
        for component in voucher_components:
            amount_left = component.cash_delta_cent
            for entry in cash_entries:
                available = remaining[entry.entry_id]
                if not amount_left or available * amount_left <= 0:
                    continue
                used = min(abs(available), abs(amount_left))
                allocated = used if amount_left > 0 else -used
                allocations.append(
                    ComponentSourceAllocation(
                        component.component_id,
                        entry.entry_id,
                        allocated,
                    )
                )
                remaining[entry.entry_id] -= allocated
                amount_left -= allocated
            if amount_left and not cash_entries:
                direct = next(
                    (
                        entry_by_id[key]
                        for key in component.source_keys
                        if key in entry_by_id
                        and entry_cash_delta_cent(entry_by_id[key]) * amount_left > 0
                    ),
                    None,
                )
                if direct is not None:
                    allocations.append(
                        ComponentSourceAllocation(
                            component.component_id,
                            direct.entry_id,
                            amount_left,
                        )
                    )
    return tuple(allocations)


def _group_components(
    components: Sequence[CashflowComponent],
) -> dict[str, list[CashflowComponent]]:
    grouped: dict[str, list[CashflowComponent]] = defaultdict(list)
    for component in components:
        grouped[component.voucher_key].append(component)
    return grouped


def _check_counterpart_level1(
    entries: Sequence[NormalizedEntry],
    components: Sequence[CashflowComponent],
    allocations: Sequence[ComponentSourceAllocation],
    scope: CashScope,
    excluded: Sequence[InternalTransferLeg],
) -> tuple[CounterpartLevel1Check, ...]:
    """按已确定的实际现金来源核验一级集合，不替代路径、评分或业务关联。"""
    by_id = {component.component_id: component for component in components}
    related: dict[str, set[str]] = defaultdict(set)
    allocated: dict[str, int] = defaultdict(int)
    for allocation in allocations:
        if allocation.allocated_cent:
            related[allocation.entry_id].add(allocation.component_id)
            allocated[allocation.entry_id] += allocation.allocated_cent
    internal_ids = {leg.entry_id for leg in excluded}
    uncertain_markers = {
        "structure_pending", "summary_allocation_ambiguous", "cash_allocation_mismatch",
        "unallocated_cash", "voucher_unbalanced",
    }
    checks = []
    for entry in sorted(entries, key=lambda row: row.entry_id):
        if not entry.account_name or account_key_for_entry(entry) not in scope.included_keys:
            continue
        component_ids = tuple(sorted(related[entry.entry_id]))
        associated = tuple(by_id[key] for key in component_ids)
        actual = tuple(sorted({
            level1 for component in associated for path in component.counterpart_accounts
            if (level1 := extract_original_level1(path))
        }))
        declared = extract_original_level1(entry.counterpart_name)
        if not declared:
            status, reason = "未提供", "现金行未提供可用对方科目，不新增核验异常"
        elif not associated and (entry.entry_id in internal_ids or not entry_cash_delta_cent(entry)):
            status, reason = "不适用", "该现金行已确认内部划转或没有现金变化"
        elif (not associated or not actual
              or allocated[entry.entry_id] != entry_cash_delta_cent(entry)
              or any(uncertain_markers.intersection(component.anomalies)
                     or not component.counterpart_accounts for component in associated)):
            status, reason = "待核实", "对应业务尚未全部确定，不据此判断对方一级矛盾"
        elif declared in actual:
            status, reason = "一致", "现金行对方一级包含在对应业务的一级科目集合中"
        else:
            status, reason = "不一致", "现金行对方一级不在对应业务集合中，请核实对方字段或业务关联"
        checks.append(CounterpartLevel1Check(
            entry.entry_id, entry.source,
            entry.original_counterpart_name or entry.counterpart_name,
            declared, actual, component_ids, status, reason,
        ))
    return tuple(checks)


def _agent_internal_transfer_rows(
    voucher_entries: Sequence[NormalizedEntry],
    cash_entries: Sequence[NormalizedEntry],
    raw_ids: object,
    relation_policy: Mapping[str, object],
) -> tuple[NormalizedEntry, ...]:
    """只核验并回填模型指明的原内部划转现金行；不凭零和自行挑行，也不覆盖已有候选。"""
    if (
        not isinstance(raw_ids, (list, tuple))
        or not raw_ids
        or any(not isinstance(value, str) for value in raw_ids)
        or len(set(raw_ids)) != len(raw_ids)
    ):
        raise ValueError("Agent 指定内部划转现金行必须是非空且不重复的原始行编号数组")
    ids = tuple(raw_ids)
    voucher_ids = {row.entry_id for row in voucher_entries}
    cash_by_id = {row.entry_id: row for row in cash_entries}
    if any(value not in voucher_ids or value not in cash_by_id for value in ids):
        raise ValueError("Agent 指定内部划转现金行不属于本凭证剩余现金范围或已被处理")
    rows = [cash_by_id[value] for value in ids]
    by_summary: dict[str, list[NormalizedEntry]] = defaultdict(list)
    for row in rows:
        by_summary[row.summary].append(row)
    for summary, group in by_summary.items():
        if not summary or len(group) < 2:
            raise ValueError("Agent 指定内部划转必须按非空完整摘要整组且至少两行")
        if {row.entry_id for row in group} != {
            row.entry_id for row in cash_entries if row.summary == summary
        }:
            raise ValueError("Agent 指定内部划转未覆盖同一完整摘要的全部现金行")
        amounts = [entry_cash_delta_cent(row) for row in group]
        if (
            sum(amounts) != 0
            or not any(value > 0 for value in amounts)
            or not any(value < 0 for value in amounts)
        ):
            raise ValueError("Agent 指定内部划转现金行金额不是正负净零")
        if any(row.summary == summary for row in voucher_entries if row not in cash_entries):
            raise ValueError("Agent 指定内部划转摘要下仍混有非现金分录，不能直接排除")
    pre_search = resolve_voucher_structure(
        voucher_entries, tuple(row.entry_id for row in cash_entries), relation_policy
    )
    if pre_search.candidates or not (
        pre_search.plan.unresolved_entry_ids or pre_search.plan.pending_cash_shares
    ):
        raise ValueError("凭证已有确定结果或完整结构候选，不能用指定内部划转绕过")
    return tuple(rows)


def build_cashflow_components(
    entries: Sequence[NormalizedEntry],
    scope: CashScope,
    single_sided_file_ids: frozenset[str] = frozenset(),
    structure_selections: Mapping[str, tuple[str, ...]] | None = None,
    structure_selection_basis: Mapping[str, str] | None = None,
    structure_plan_selections: Mapping[str, str] | None = None,
    structure_agent_plans: Mapping[str, Mapping[str, object]] | None = None,
) -> ComponentBuildResult:
    """按凭证构建现金流业务组成，并保持现金腿金额不变量。"""
    grouped: dict[str, list[NormalizedEntry]] = defaultdict(list)
    for entry in entries:
        grouped[entry.voucher_key].append(entry)

    components: list[CashflowComponent] = []
    excluded: list[InternalTransferLeg] = []
    structure_requests: list[ComponentStructureRequest] = []
    structure_plans: list[VoucherStructurePlan] = []
    explicit_allocations: list[ComponentSourceAllocation] = []
    structure_selections = structure_selections or {}
    structure_selection_basis = structure_selection_basis or {}
    structure_agent_plans = structure_agent_plans or {}
    used_agent_plans: set[str] = set()
    selected_voucher_keys: set[str] = set()
    relation_policy = _relation_policy()
    transfer_terms = tuple(relation_policy["internal_transfer_summary_terms"])
    neg_exprs = _negation_expressions()
    for voucher_key, voucher_entries in grouped.items():
        single_sided = all(
            entry.source.file_id in single_sided_file_ids for entry in voucher_entries
        )
        cash_entries = [
            entry
            for entry in voucher_entries
            if entry.account_name and account_key_for_entry(entry) in scope.included_keys
        ]
        if cash_entries:
            selected_voucher_keys.add(voucher_key)
            if (not single_sided and len(cash_entries) == len(voucher_entries)
                    and sum(row.debit_cent - row.credit_cent for row in cash_entries) == 0):
                excluded.extend(
                    InternalTransferLeg(voucher_key, row.entry_id, abs(entry_cash_delta_cent(row)))
                    for row in cash_entries if entry_cash_delta_cent(row)
                )
                continue
            explicit_internal = [
                entry
                for entry in cash_entries
                if _counterpart_is_included_cash(entry, scope)
                and (single_sided or not any(
                    account_key_for_entry(other) in scope.excluded_keys
                    and other.summary == entry.summary
                    and entry_cash_delta_cent(other) == -entry_cash_delta_cent(entry)
                    for other in voucher_entries
                ))
            ]
            if explicit_internal:
                excluded.extend(
                    InternalTransferLeg(voucher_key, entry.entry_id, abs(entry_cash_delta_cent(entry)))
                    for entry in explicit_internal
                )
                cash_entries = [entry for entry in cash_entries if entry not in explicit_internal]
                voucher_entries = [entry for entry in voucher_entries if entry not in explicit_internal]
            if not single_sided and len(cash_entries) > 1:
                pairs = {}
                for entry in cash_entries:
                    matches = [other for other in cash_entries
                               if other.entry_id != entry.entry_id
                               and other.summary == entry.summary
                               and account_key_for_entry(other) != account_key_for_entry(entry)
                               and entry_cash_delta_cent(other) == -entry_cash_delta_cent(entry)
                               and not any(row.summary == entry.summary
                                           for row in voucher_entries if row not in cash_entries)]
                    if len(matches) == 1:
                        pairs[entry.entry_id] = matches[0].entry_id
                internal_ids = {key for key, other in pairs.items() if pairs.get(other) == key}
                if internal_ids:
                    excluded.extend(
                        InternalTransferLeg(voucher_key, entry.entry_id, abs(entry_cash_delta_cent(entry)))
                        for entry in cash_entries if entry.entry_id in internal_ids
                    )
                    cash_entries = [entry for entry in cash_entries if entry.entry_id not in internal_ids]
                    voucher_entries = [entry for entry in voucher_entries if entry.entry_id not in internal_ids]
            # 同凭证混有收付业务时，单独识别只有现金行、整组净额为零的转款。
            # 即使原账把两个银行账户记在同一科目路径下，也保留每条现金来源。
            cash_by_summary = defaultdict(list)
            for entry in cash_entries:
                cash_by_summary[entry.summary].append(entry)
            standalone_transfer_ids = set()
            for summary, group in cash_by_summary.items():
                if (summary and len(group) >= 2 and any(
                            _unnegated_term_present(summary, term, neg_exprs)
                            and not _negated_in_clause(summary, summary.find(term), neg_exprs)
                            for term in transfer_terms
                        )
                        and sum(entry_cash_delta_cent(entry) for entry in group) == 0
                        and any(entry_cash_delta_cent(entry) > 0 for entry in group)
                        and any(entry_cash_delta_cent(entry) < 0 for entry in group)
                        and not any(entry.summary == summary for entry in voucher_entries
                                    if entry not in cash_entries)):
                    standalone_transfer_ids.update(entry.entry_id for entry in group)
            if standalone_transfer_ids:
                excluded.extend(
                    InternalTransferLeg(voucher_key, entry.entry_id, abs(entry_cash_delta_cent(entry)))
                    for entry in cash_entries if entry.entry_id in standalone_transfer_ids
                )
                cash_entries = [entry for entry in cash_entries
                                if entry.entry_id not in standalone_transfer_ids]
                voucher_entries = [entry for entry in voucher_entries
                                   if entry.entry_id not in standalone_transfer_ids]
            if not cash_entries:
                continue
            agent_plan = structure_agent_plans.get(voucher_key)
            agent_business_plan = None
            agent_it_applied = False
            if agent_plan is not None:
                if not isinstance(agent_plan, Mapping) or set(agent_plan).difference(
                    {"business_groups", "noncash_groups", "internal_transfer_entry_ids"}
                ):
                    raise ValueError("Agent 业务组成字段含未知内容：" + voucher_key)
                has_groups = "business_groups" in agent_plan or "noncash_groups" in agent_plan
                if has_groups:
                    if not {"business_groups", "noncash_groups"}.issubset(agent_plan):
                        raise ValueError("Agent 业务组成字段不完整：" + voucher_key)
                    if agent_plan["business_groups"] or agent_plan["noncash_groups"]:
                        agent_business_plan = {
                            "business_groups": agent_plan["business_groups"],
                            "noncash_groups": agent_plan["noncash_groups"],
                        }
                if not has_groups and "internal_transfer_entry_ids" not in agent_plan:
                    raise ValueError("Agent 业务组成方案不能为空：" + voucher_key)
            agent_it_request_start = len(structure_requests)
            agent_it_component_start = len(components)
            if agent_plan is not None and "internal_transfer_entry_ids" in agent_plan:
                if voucher_key in structure_selections or voucher_key in (structure_plan_selections or {}):
                    raise ValueError("同一凭证不能同时选择系统方案和 Agent 内部划转：" + voucher_key)
                transfer_rows = _agent_internal_transfer_rows(
                    voucher_entries, cash_entries,
                    agent_plan["internal_transfer_entry_ids"], relation_policy,
                )
                transfer_ids = {row.entry_id for row in transfer_rows}
                excluded.extend(
                    InternalTransferLeg(voucher_key, row.entry_id, abs(entry_cash_delta_cent(row)))
                    for row in transfer_rows
                )
                cash_entries = [entry for entry in cash_entries if entry.entry_id not in transfer_ids]
                voucher_entries = [entry for entry in voucher_entries if entry.entry_id not in transfer_ids]
                agent_it_applied = True
                if not cash_entries or len(voucher_entries) == len(cash_entries):
                    raise ValueError("Agent 内部划转回填只支持保留业务和现金的混合凭证剩余，不能排光全部现金行：" + voucher_key)
            noncash = [entry for entry in voucher_entries if entry not in cash_entries]
            relation_structure = (
                noncash and not single_sided
                and not any(entry.flow_amount_cent for entry in voucher_entries)
                and (len({entry.summary for entry in voucher_entries}) > 1
                     or len(voucher_entries) > 2 and len({
                         1 if row.debit_cent - row.credit_cent > 0 else -1 for row in cash_entries}) == 1)
            )
            if relation_structure:
                search = resolve_voucher_structure(
                    voucher_entries, tuple(row.entry_id for row in cash_entries),
                    relation_policy,
                )
                plan = search.plan
                selected_plan = (structure_plan_selections or {}).get(voucher_key)
                agent_plan = structure_agent_plans.get(voucher_key)
                if selected_plan and agent_plan:
                    raise ValueError("同一凭证不能同时选择系统方案和 Agent 方案：" + voucher_key)
                if agent_business_plan and search.candidates:
                    raise ValueError("已有完整候选时不能改用 Agent 自拟方案：" + voucher_key)
                if selected_plan:
                    selected = next((p for p in search.candidates if p.plan_id == selected_plan), None)
                    if selected is None or not search.search_complete:
                        raise ValueError("业务组成方案已过期或不属于完整合法候选：" + voucher_key)
                    plan = selected
                if agent_business_plan:
                    plan = plan_from_agent_proposal(
                        voucher_entries, tuple(row.entry_id for row in cash_entries), agent_business_plan,
                    )
                    used_agent_plans.add(voucher_key)
                structure_plans.append(plan)
                by_id = {row.entry_id: row for row in voucher_entries}
                non_summary_group_signatures: list[tuple] = []
                if plan.business_groups:
                    non_summary_search = resolve_voucher_structure(
                        voucher_entries, tuple(row.entry_id for row in cash_entries),
                        relation_policy, use_summary=False,
                    )
                    if non_summary_search.search_complete and not non_summary_search.plan.pending_cash_shares:
                        non_summary_group_signatures = [
                            _group_pairing_signature(g.main_entry_ids, g.settlement_entry_ids, g.cash_shares)
                            for g in non_summary_search.plan.business_groups
                        ]
                for group in plan.business_groups:
                    main = [by_id[key] for key in group.main_entry_ids]
                    cash_rows = [by_id[s.entry_id] for s in group.cash_shares]
                    labels = tuple(sorted({r.original_flow_item for r in (*main, *cash_rows) if r.original_flow_item}))
                    group_signature = _group_pairing_signature(
                        group.main_entry_ids, group.settlement_entry_ids, group.cash_shares
                    )
                    independent_pairing = (
                        not group.entry_shares
                        and non_summary_group_signatures.count(group_signature) == 1
                    )
                    component = CashflowComponent(
                        component_id=stable_id("CMP", voucher_key, group.group_id),
                        voucher_key=voucher_key,
                        summary=main[0].summary,
                        cash_delta_cent=sum(s.amount_cent for s in group.cash_shares),
                        counterpart_accounts=tuple(dict.fromkeys(r.account_name for r in main)),
                        pairing_independence_restored=independent_pairing,
                        original_item_text="；".join(labels),
                        source_keys=tuple(sorted({*group.main_entry_ids, *group.settlement_entry_ids,
                                                  *(s.entry_id for s in group.cash_shares)})),
                        anomalies=tuple(dict.fromkeys((*(
                            tuple() if independent_pairing else ("path_depends_on_summary",)
                        ),
                            *(("original_item_conflict",) if len(labels) > 1 else ()),
                            *(issue for r in (*main, *cash_rows) for issue in r.input_issues)))),
                    )
                    components.append(component)
                    explicit_allocations.extend(ComponentSourceAllocation(component.component_id, s.entry_id, s.amount_cent)
                                                for s in group.cash_shares)
                for share in plan.pending_cash_shares:
                    row = by_id[share.entry_id]
                    component = CashflowComponent(
                        component_id=stable_id("PENDING", voucher_key, share.entry_id),
                        voucher_key=voucher_key, summary=row.summary,
                        cash_delta_cent=share.amount_cent, original_item_text=row.original_flow_item,
                        source_keys=(share.entry_id, *plan.unresolved_entry_ids),
                        anomalies=("structure_pending",), evidence_strength="weak",
                    )
                    components.append(component)
                    explicit_allocations.append(ComponentSourceAllocation(component.component_id, share.entry_id, share.amount_cent))
                if plan.pending_cash_shares or plan.unresolved_entry_ids:
                    structure_requests.append(ComponentStructureRequest(
                        voucher_key, sum(s.amount_cent for s in plan.pending_cash_shares), (), search.reason,
                        search.candidates, plan.unresolved_entry_ids, search.search_complete,
                        max((abs(s.amount_cent) for s in plan.pending_cash_shares), default=0),
                        search.suggested_agent_plan,
                    ))
                if agent_it_applied and agent_business_plan is None:
                    if plan.unresolved_entry_ids or plan.pending_cash_shares or len(structure_requests) != agent_it_request_start:
                        raise ValueError("Agent 内部划转后剩余分录未自动闭合，不接受仅内部划转回填：" + voucher_key)
                    used_agent_plans.add(voucher_key)
                continue
            built, internal = _voucher_components(
                voucher_key,
                voucher_entries,
                cash_entries,
                tuple(structure_selections.get(voucher_key, ())),
            )
            if (
                voucher_key not in structure_selections
                and any(
                    "summary_allocation_ambiguous" in item.anomalies
                    for item in built
                )
            ):
                noncash = [entry for entry in voucher_entries if entry not in cash_entries]
                labeled = [entry for entry in noncash if entry.original_flow_item]
                imbalance = sum(
                    entry.debit_cent - entry.credit_cent for entry in voucher_entries
                )
                cash_delta = (
                    sum(entry.debit_cent - entry.credit_cent for entry in cash_entries)
                    if len(voucher_entries) > 1 and imbalance == 0
                    else sum(entry_cash_delta_cent(entry) for entry in cash_entries)
                )
                combinations = _minimum_amount_row_combinations(labeled, cash_delta)
                if len(combinations) > 1:
                    structure_requests.append(
                        ComponentStructureRequest(
                            voucher_key,
                            cash_delta,
                            tuple(
                                tuple(entry.entry_id for entry in combination)
                                for combination in combinations
                            ),
                            "存在多个同样精简且金额都能闭合的业务组成组合，不能自动选择",
                        )
                    )
            annotated = _annotate_voucher_components(
                voucher_entries, built, suppress_non_cash=single_sided, has_cash_leg=True
            )
            if (
                voucher_key in structure_selections
                and structure_selection_basis.get(voucher_key)
                != "independent_external"
            ):
                non_summary_built, _ = _voucher_components(
                    voucher_key, voucher_entries, cash_entries, (), use_summary=False
                )
                cash_ids = {row.entry_id for row in cash_entries}
                refreshed_annotated = []
                for item in annotated:
                    item_noncash = frozenset(k for k in item.source_keys if k not in cash_ids)
                    matches = [
                        candidate
                        for candidate in non_summary_built
                        if frozenset(k for k in candidate.source_keys if k not in cash_ids) == item_noncash
                        and frozenset(k for k in candidate.source_keys if k in cash_ids)
                        == frozenset(k for k in item.source_keys if k in cash_ids)
                        and candidate.cash_delta_cent == item.cash_delta_cent
                        and set(candidate.counterpart_accounts) == set(item.counterpart_accounts)
                    ]
                    refreshed_annotated.append(
                        replace(item, pairing_independence_restored=True) if len(matches) == 1 else replace(
                            item,
                            anomalies=tuple(dict.fromkeys((*item.anomalies, "path_depends_on_summary"))),
                        )
                    )
                annotated = refreshed_annotated
            components.extend(annotated)
            excluded.extend(internal)
            if agent_business_plan is not None:
                raise ValueError("Agent 附加业务分组未进入结构方案校验，不能作为未消费分组通过：" + voucher_key)
            if agent_it_applied:
                uncertain = {
                    "structure_pending", "summary_allocation_ambiguous",
                    "cash_allocation_mismatch", "unallocated_cash", "voucher_unbalanced",
                }
                new_components = components[agent_it_component_start:]
                if (
                    len(structure_requests) != agent_it_request_start
                    or not new_components
                    or any(uncertain.intersection(item.anomalies) for item in new_components)
                ):
                    raise ValueError("Agent 内部划转后剩余分录未自动闭合，不接受仅内部划转回填：" + voucher_key)
                used_agent_plans.add(voucher_key)
            continue
        if any(entry.retained_side == "cash" for entry in voucher_entries):
            continue
        one_sided: list[CashflowComponent] = []
        for entry in voucher_entries:
            named_cash_counterpart = _counterpart_is_included_cash(entry, scope)
            if (
                entry.retained_side == "counterpart"
                and named_cash_counterpart
                and (entry.flow_amount_cent or entry.debit_cent or entry.credit_cent)
            ):
                one_sided.append(_build_one_sided(entry))
        if not one_sided:
            continue
        selected_voucher_keys.add(voucher_key)
        components.extend(
            _annotate_voucher_components(
                voucher_entries, one_sided, suppress_non_cash=single_sided, has_cash_leg=False
            )
        )
    cash_related_entries = tuple(
        entry for entry in entries if entry.voucher_key in selected_voucher_keys
    )
    frozen_components = tuple(components)
    structured_vouchers = {p.voucher_key for p in structure_plans}
    allocations = tuple(explicit_allocations) + _build_source_allocations(
        cash_related_entries, tuple(c for c in frozen_components
                       if c.voucher_key not in structured_vouchers), scope)
    # 原项目跟随已确定的现金来源，不参与业务关联或金额分配。
    entry_by_id = {entry.entry_id: entry for entry in cash_related_entries}
    cash_items: dict[str, list[str]] = defaultdict(list)
    for allocation in allocations:
        entry = entry_by_id[allocation.entry_id]
        if allocation.allocated_cent and account_key_for_entry(entry) in scope.included_keys:
            cash_items[allocation.component_id].append(entry.original_flow_item)
    preserved_components = []
    for component in frozen_components:
        labels = tuple(dict.fromkeys(
            part for text in (component.original_item_text, *cash_items[component.component_id])
            for part in text.split("；") if part
        ))
        preserved_components.append(replace(
            component,
            original_item_text="；".join(labels),
            anomalies=tuple(dict.fromkeys((
                *component.anomalies,
                *(("original_item_conflict",) if len(labels) > 1 else ()),
            ))),
        ))
    checks = _check_counterpart_level1(cash_related_entries, preserved_components, allocations, scope, excluded)
    mismatch_ids = {key for check in checks if check.status == "不一致" for key in check.component_ids}
    checked_components = tuple(
        replace(component, anomalies=tuple(dict.fromkeys((
            *component.anomalies, "counterpart_level1_mismatch",
        )))) if component.component_id in mismatch_ids else component
        for component in preserved_components
    )
    if set(structure_agent_plans) != used_agent_plans:
        raise ValueError("Agent 业务组成方案已过期或对应凭证不再需要结构判断")
    return ComponentBuildResult(
        checked_components,
        tuple(excluded),
        0,
        allocations,
        tuple(structure_requests),
        tuple(structure_plans),
        checks,
    )
