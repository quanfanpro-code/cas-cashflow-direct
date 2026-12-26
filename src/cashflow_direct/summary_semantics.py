from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from cashflow_direct.decision_policy import EvidenceQuality
from cashflow_direct.rule_registry import dictionary_matching_enabled, load_rule_registry


_LEXICON_SECTIONS = (
    "cash_actions",
    "business_relations",
    "business_objects",
    "counterparty_roles",
    "document_contexts",
    "modifiers",
    "purposes_attributes",
)
_FORBIDDEN_AGENT_FIELDS = {
    "item_id",
    "candidate_item_ids",
    "quality",
    "score",
    "action",
    "confidence",
    "evidence_level",
    "original_item",
    "account_path",
    "amount",
}


@dataclass(frozen=True, slots=True)
class SummarySpan:
    slot: str
    text: str
    start: int
    end: int
    source: str = "rule"
    value: str = ""


@dataclass(frozen=True, slots=True)
class SummarySemanticResult:
    summary: str
    status: str
    spans: tuple[SummarySpan, ...]
    candidate_item_ids: tuple[str, ...]
    quality: EvidenceQuality
    reason: str
    unresolved_slots: tuple[str, ...] = ()
    unexplained_spans: tuple[SummarySpan, ...] = ()


@dataclass(frozen=True, slots=True)
class _Fact:
    slot: str
    value: str
    text: str
    start: int
    end: int
    source: str = "rule"

    def public(self) -> SummarySpan:
        return SummarySpan(self.slot, self.text, self.start, self.end, self.source, self.value)


def load_summary_rules(project_root: Path) -> dict[str, object]:
    root = Path(project_root)
    registry = load_rule_registry(root)
    rules = registry.summary_semantics
    lexicons = rules.get("lexicons")
    if not isinstance(lexicons, dict) or tuple(lexicons) != _LEXICON_SECTIONS:
        raise ValueError("摘要语义规则必须按约定包含七个词典分区")
    if not rules.get("schema_version") or not isinstance(rules.get("candidate_rules"), list):
        raise ValueError("摘要语义规则缺少版本或候选组合规则")

    statement = registry.statement_policy
    leaf_ids = {
        item["item_id"]
        for item in statement.get("statement_items", [])
        if item.get("is_leaf")
    }
    covered = {
        item_id
        for rule in rules["candidate_rules"]
        for item_id in rule.get("candidate_item_ids", [])
    }
    if covered != leaf_ids:
        raise ValueError("摘要语义候选组合规则必须完整覆盖22个正表叶子项目")
    result = dict(rules)
    result["keyword_matching_enabled"] = dictionary_matching_enabled()
    return result


def _keyword_matching_enabled(rules: Mapping[str, object]) -> bool:
    marker = rules.get("keyword_matching_enabled")
    return dictionary_matching_enabled() if marker is None else bool(marker)


def _overlaps(start: int, end: int, occupied: Sequence[tuple[int, int]]) -> bool:
    return any(start < right and end > left for left, right in occupied)


def _noise_facts(summary: str, rules: Mapping[str, object]) -> list[_Fact]:
    facts: list[_Fact] = []
    occupied: list[tuple[int, int]] = []
    for spec in rules.get("noise_patterns", []):
        pattern = spec.get("pattern", "")
        slot = spec.get("slot", "noise")
        for match in re.finditer(pattern, summary, re.IGNORECASE):
            if not _overlaps(match.start(), match.end(), occupied):
                facts.append(_Fact(slot, slot, match.group(0), match.start(), match.end()))
                occupied.append((match.start(), match.end()))
    return facts


def _all_action_terms(rules: Mapping[str, object]) -> tuple[str, ...]:
    lexicons = rules["lexicons"]
    return tuple(
        sorted(
            {
                term
                for entry in lexicons["cash_actions"]
                for term in entry.get("terms", [])
            },
            key=len,
            reverse=True,
        )
    )


def _entity_facts(summary: str, rules: Mapping[str, object]) -> list[_Fact]:
    suffix_pattern = rules.get(
        "organization_suffix_pattern",
        r"(?:有限责任公司|股份有限公司|有限公司|公司|银行|中心|事务所|合作社|工厂)",
    )
    action_terms = _all_action_terms(rules)
    structural_boundaries = ("向", "给", "由", "从", "，", ",", "。", ";", "；", ":", "：")
    non_entities = set(rules.get("non_entity_organization_terms", []))
    non_entity_follow = tuple(rules.get("organization_suffix_non_entity_follow", []))
    facts: list[_Fact] = []
    for match in re.finditer(suffix_pattern, summary):
        if any(
            summary[max(0, match.end() - len(term)) : match.end()] == term
            for term in non_entities
        ):
            continue
        left = max(0, match.start() - 30)
        prefix = summary[left : match.start()]
        boundary_end = 0
        for token in structural_boundaries:
            position = prefix.rfind(token)
            if position >= 0:
                boundary_end = max(boundary_end, position + len(token))
        segment = prefix[boundary_end:]
        action_starts = sorted(
            (segment.find(term), len(term))
            for term in action_terms
            if segment.find(term) >= 0
        )
        if action_starts:
            first_start, first_length = action_starts[0]
            boundary_end += first_start + first_length
        elif segment.startswith("付"):
            boundary_end += 1
        start = left + boundary_end
        while start < match.end() and summary[start] in " 　0123456789年月日-_/":
            start += 1
        entity_text = summary[start : match.end()]
        followed_by_business_noun = any(
            summary.startswith(term, match.end()) for term in non_entity_follow
        )
        if (
            match.end() - start >= 2
            and entity_text not in non_entities
            and not followed_by_business_noun
        ):
            facts.append(
                _Fact(
                    "counterparty_entity",
                    "organization",
                    entity_text,
                    start,
                    match.end(),
                )
            )
    return facts


def _term_occurrences(summary: str, term: str) -> list[tuple[int, int]]:
    positions: list[tuple[int, int]] = []
    start = 0
    while True:
        index = summary.find(term, start)
        if index < 0:
            return positions
        positions.append((index, index + len(term)))
        start = index + 1


def _lexicon_facts(
    summary: str,
    rules: Mapping[str, object],
    protected: Sequence[tuple[int, int]],
) -> list[_Fact]:
    matches: list[tuple[int, int, str, str, str]] = []
    lexicons = rules["lexicons"]
    for section in _LEXICON_SECTIONS:
        for entry in lexicons[section]:
            if entry.get("slot") == "negation":
                continue
            slot = entry["slot"]
            value = entry["value"]
            for term in entry.get("terms", []):
                for start, end in _term_occurrences(summary, term):
                    if not _overlaps(start, end, protected):
                        matches.append((start, end, slot, value, term))

    occupied_by_slot: dict[str, list[tuple[int, int]]] = {}
    facts: list[_Fact] = []
    for start, end, slot, value, term in sorted(
        matches,
        key=lambda match: (-(match[1] - match[0]), match[0], match[2], match[3]),
    ):
        occupied = occupied_by_slot.setdefault(slot, [])
        if _overlaps(start, end, occupied):
            continue
        facts.append(_Fact(slot, value, term, start, end))
        occupied.append((start, end))
    return facts


def _anchored_cash_action_fact(
    summary: str,
    facts: Sequence[_Fact],
    rules: Mapping[str, object],
) -> _Fact | None:
    for specification in rules.get("anchored_cash_actions", ()):
        if not isinstance(specification, Mapping):
            continue
        match = re.match(str(specification.get("pattern", "")), summary)
        if match is None:
            continue
        start, end = match.span(1)
        if any(
            fact.slot == "cash_action"
            and _overlaps(start, end, ((fact.start, fact.end),))
            for fact in facts
        ):
            return None
        return _Fact(
            "cash_action",
            str(specification.get("value", "")),
            match.group(1),
            start,
            end,
        )
    return None


def _inside_parentheses(summary: str, position: int) -> bool:
    left = max(summary.rfind("（", 0, position), summary.rfind("(", 0, position))
    right = max(summary.rfind("）", 0, position), summary.rfind(")", 0, position))
    return left > right


def _apply_action_conditioned_object_overrides(
    facts: Sequence[_Fact],
    rules: Mapping[str, object],
) -> list[_Fact]:
    actions = {
        fact.value for fact in facts if fact.slot == "cash_action"
    }
    normalized = list(facts)
    for specification in sorted(
        (
            item
            for item in rules.get("action_conditioned_object_overrides", ())
            if isinstance(item, Mapping) and item.get("status", "active") == "active"
        ),
        key=lambda item: int(item.get("priority", 0)),
    ):
        if str(specification.get("cash_action", "")) not in actions:
            continue
        source_value = str(specification.get("from_value", ""))
        target_value = str(specification.get("to_value", ""))
        terms = {str(term) for term in specification.get("terms", ())}
        normalized = [
            _Fact(
                fact.slot,
                target_value,
                fact.text,
                fact.start,
                fact.end,
                fact.source,
            )
            if fact.slot == "business_object"
            and fact.value == source_value
            and fact.text in terms
            else fact
            for fact in normalized
        ]
    return normalized


def _normalize_nested_actions(
    summary: str,
    facts: Sequence[_Fact],
    rules: Mapping[str, object],
) -> list[_Fact]:
    anchored = _anchored_cash_action_fact(summary, facts, rules)
    if anchored is not None:
        facts = (*facts, anchored)
    actions = sorted((fact for fact in facts if fact.slot == "cash_action"), key=lambda fact: fact.start)
    if len(actions) < 2:
        return list(facts)
    relations = [fact for fact in facts if fact.slot == "business_relation"]
    # “取得子公司支付现金”中的“取得”描述交易关系，不是另一条现金流动作。
    relation_actions = {
        action
        for action in actions[:-1]
        if action.value == "inflow"
        and any(
            relation.value == "acquire"
            and relation.start == action.start
            and relation.end == action.end
            for relation in relations
        )
        and any(later.value == "outflow" for later in actions if later.start > action.end)
    }
    if relation_actions:
        facts = [fact for fact in facts if fact not in relation_actions]
        actions = [action for action in actions if action not in relation_actions]
        if len(actions) < 2:
            return list(facts)
    roles = [fact for fact in facts if fact.slot == "counterparty_role"]
    entities = [fact for fact in facts if fact.slot == "counterparty_entity"]
    business_objects = [fact for fact in facts if fact.slot == "business_object"]
    primary = actions[0]
    nested = {
        action
        for action in actions[1:]
        if any(
            primary.end <= marker.start < action.start
            for marker in (*roles, *entities)
        )
        and action.value != primary.value
        or (
            primary.value == "inflow"
            and action.value == "outflow"
            and action.text in {"退回", "退还"}
        )
        or (
            action.text == "回款"
            and primary.value == "outflow"
            and (
                bool(
                    re.search(
                        r"(?:沟通|协调|催收|跟进|对账|合同|项目|事项|业务拓展)[^，,。；;]{0,10}$",
                        summary[max(0, action.start - 16) : action.start],
                    )
                )
                or bool(
                    re.match(
                        r"(?:事宜|事项|协调|沟通|挂账)",
                        summary[action.end : action.end + 4],
                    )
                )
            )
        )
        or (
            action.text == "支出"
            and summary[action.end : action.end + 1] == "户"
        )
        or (
            action.text in {"收款", "付款"}
            and (
                summary[max(0, action.start - 1) : action.start] in {"验", "赔"}
                or bool(re.search(r"第?\d+次$", summary[max(0, action.start - 6) : action.start]))
            )
        )
        or (
            bool(re.search(r"(?:前期)?已$", summary[max(0, action.start - 4) : action.start]))
            or (
                action.text in {"支付", "付款"}
                and bool(re.search(r"后(?:\d+个?月)?$", summary[max(0, action.start - 8) : action.start]))
            )
            or _inside_parentheses(summary, action.start)
        )
        or (
            primary.value == "outflow"
            and action.text == "收到"
            and bool(
                re.match(
                    r"[^，,。；;]{0,8}(?:发票|火车票|机票|票据|收据|证书)",
                    summary[action.end : action.end + 12],
                )
            )
        )
        or (
            primary.value == "outflow"
            and action.text == "取得"
            and bool(re.search(r"(?:未|已)$", summary[max(0, action.start - 3) : action.start]))
        )
        or (
            primary.value == "inflow"
            and action.value == "outflow"
            and not any(
                primary.end <= business.start < action.start
                for business in business_objects
            )
            and bool(re.fullmatch(r"[\u4e00-\u9fff·]{2,4}", summary[primary.end : action.start]))
        )
    }
    return [
        _Fact("counterparty_action", fact.value, fact.text, fact.start, fact.end, fact.source)
        if fact in nested
        else fact
        for fact in facts
    ]


def _apply_scoped_negation(
    summary: str,
    lexical: Sequence[_Fact],
    rules: Mapping[str, object],
    protected: Sequence[tuple[int, int]],
) -> tuple[list[_Fact], tuple[tuple[int, int], ...]]:
    cfg = rules.get("negation_matching", {})
    expressions = sorted(
        (
            str(value)
            for value in cfg.get("expressions", ())
        ),
        key=len,
        reverse=True,
    )
    protected_words = tuple(str(value) for value in cfg.get("protected_words", ()))
    end_tokens = tuple(str(value) for value in cfg.get("scope_end_tokens", ()))
    max_action_gap = int(cfg.get("max_action_gap", 2))
    max_object_gap = int(cfg.get("max_object_gap", 1))
    single_char_modifiers = tuple(str(value) for value in cfg.get("single_char_modifiers", ()))

    covered_ranges = list(protected)
    for word in protected_words:
        for start, end in _term_occurrences(summary, word):
            covered_ranges.append((start, end))

    anchors: list[tuple[int, int, str]] = []
    for expr in expressions:
        if not expr:
            continue
        for start, end in _term_occurrences(summary, expr):
            if _overlaps(start, end, covered_ranges):
                continue
            covered_ranges.append((start, end))
            anchors.append((start, end, expr))
    anchors.sort(key=lambda anchor: (anchor[0], anchor[1]))

    negated: set[_Fact] = set()
    negation_facts: list[_Fact] = []
    governed_ranges: list[tuple[int, int]] = []
    for a_start, a_end, expr in anchors:
        allowed_gaps = ("", *single_char_modifiers) if len(expr) == 1 else None
        scope_end = len(summary)
        for token in end_tokens:
            pos = summary.find(token, a_end)
            if pos != -1:
                scope_end = min(scope_end, pos)
        action_hits = sorted(
            (
                fact
                for fact in lexical
                if fact.slot in {"cash_action", "business_relation"}
                and a_end <= fact.start < scope_end
                and fact.start - a_end <= max_action_gap
                and (allowed_gaps is None or summary[a_end : fact.start] in allowed_gaps)
            ),
            key=lambda fact: (fact.start, fact.slot != "cash_action", -len(fact.text)),
        )
        if action_hits:
            target = action_hits[0]
            later_actions = [
                fact.start
                for fact in lexical
                if fact.slot == "cash_action" and fact.start >= target.end and fact.start < scope_end
            ]
            object_limit = min(later_actions) if later_actions else scope_end
            objects = [
                fact
                for fact in lexical
                if fact.slot in {"business_object", "refund"}
                and a_end <= fact.start
                and fact.end <= object_limit
            ]
            targets = [target, *objects]
        else:
            obj_hits = [
                fact
                for fact in lexical
                if fact.slot == "business_object"
                and a_end <= fact.start < scope_end
                and fact.start - a_end <= max_object_gap
                and fact.end <= scope_end
                and (allowed_gaps is None or summary[a_end : fact.start] in allowed_gaps)
            ]
            if not obj_hits:
                continue
            first_start = min(fact.start for fact in obj_hits)
            targets = [fact for fact in obj_hits if fact.start == first_start]
        negated.update(targets)
        negation_facts.append(
            _Fact("negation", "negative", summary[a_start:a_end], a_start, a_end)
        )
        governed_ranges.append((a_start, scope_end))

    transformed = [
        _Fact(
            f"{fact.slot}_negated" if fact in negated else fact.slot,
            fact.value,
            fact.text,
            fact.start,
            fact.end,
            fact.source,
        )
        for fact in lexical
    ]
    return [*transformed, *negation_facts], tuple(governed_ranges)


def _normalize_business_relations(
    summary: str,
    facts: Sequence[_Fact],
    protected_ranges: Sequence[tuple[int, int]] = (),
) -> list[_Fact]:
    """先绑定复合名词和服务对象，避免孤立关键词越级形成候选。"""
    normalized = list(facts)
    protected = tuple(protected_ranges) + tuple(
        (fact.start, fact.end)
        for fact in facts
        if fact.slot == "counterparty_entity"
    )

    wage_account_spans = tuple(
        match.span()
        for match in re.finditer(
            r"(?:农民工?)?工资(?:专用)?(?:账户|专户)|工资保证金",
            summary,
        )
        if not _overlaps(match.start(), match.end(), protected)
    )
    if wage_account_spans:
        normalized = [
            fact
            for fact in normalized
            if not (
                fact.slot == "business_object"
                and fact.value == "staff_compensation"
                and _overlaps(fact.start, fact.end, wage_account_spans)
            )
        ]
        normalized.extend(
            _Fact("attribute", "restricted_account", summary[start:end], start, end)
            for start, end in wage_account_spans
        )

    employee_role = any(
        fact.slot == "counterparty_role" and fact.value == "employee"
        for fact in normalized
    )
    advance_matches = [
        match
        for match in re.finditer(
            r"(?:退回|归还|收回)[^，,。；;]{0,6}(借款|借支)|"
            r"(借款|借支)[^，,。；;]{0,6}(?:退回|归还)",
            summary,
        )
        if not _overlaps(match.start(), match.end(), protected)
    ]
    advance_match = advance_matches[0] if advance_matches else None
    if employee_role and advance_match is not None:
        normalized = [
            fact
            for fact in normalized
            if not (
                (fact.slot == "business_object" and fact.value == "borrowing")
                or (fact.slot == "business_relation" and fact.value == "borrow")
            )
        ]
        start, end = next(
            span
            for index in (1, 2)
            if (span := advance_match.span(index)) != (-1, -1)
        )
        normalized.append(
            _Fact("business_object", "employee_advance", summary[start:end], start, end)
        )

    trade_object = any(
        fact.slot == "business_object" and fact.value == "trade_goods"
        for fact in normalized
    )
    asset_match = next(
        (
            match
            for match in re.finditer(r"设备|固定资产|无形资产|生产线|在建工程|软件", summary)
            if not _overlaps(match.start(), match.end(), protected)
        ),
        None,
    )
    if trade_object and asset_match is not None:
        normalized.append(
            _Fact(
                "business_object",
                "long_asset_acquisition",
                asset_match.group(0),
                asset_match.start(),
                asset_match.end(),
            )
        )
    return normalized


def _facts_by_slot(facts: Sequence[_Fact]) -> dict[str, set[str]]:
    values: dict[str, set[str]] = {}
    for fact in facts:
        values.setdefault(fact.slot, set()).add(fact.value)
    return values


def _apply_contextual_semantic_rules(
    summary: str,
    facts: Sequence[_Fact],
    rules: Mapping[str, object],
    governed_ranges: Sequence[tuple[int, int]] = (),
) -> list[_Fact]:
    cfg = rules.get("context_matching_terms", {})
    if not isinstance(cfg, Mapping):
        return list(facts)

    def words(key: str) -> tuple[str, ...]:
        value = cfg.get(key, ())
        if isinstance(value, str):
            return (value,)
        return tuple(value) if isinstance(value, (list, tuple)) else ()

    def has(text: str, key: str) -> bool:
        return any(word in text for word in words(key))

    def pattern(key: str) -> str:
        value = cfg.get(key, "")
        return value if isinstance(value, str) else ""

    def retag(fact: _Fact, slot: str | None = None, value: str | None = None) -> _Fact:
        return _Fact(
            slot or fact.slot,
            value or fact.value,
            fact.text,
            fact.start,
            fact.end,
            fact.source,
        )

    current = list(facts)
    masked_chars = list(summary)
    for fact in current:
        if fact.slot == "counterparty_entity" or fact.slot.startswith("noise"):
            for index in range(fact.start, fact.end):
                masked_chars[index] = "\u3000"
    for start, end in governed_ranges:
        for index in range(start, end):
            masked_chars[index] = "\u3000"
    masked = "".join(masked_chars)
    clauses = [(m.start(), m.end()) for m in re.finditer(r"[^，,。；;]+", summary)]

    def clause_span(fact: _Fact) -> tuple[int, int]:
        for start, end in clauses:
            if start <= fact.start and fact.end <= end:
                return start, end
        return 0, len(summary)

    def replace_object_span(
        start: int, end: int, value: str, drop_attribute_values: tuple[str, ...] = ()
    ) -> None:
        nonlocal current
        span = ((start, end),)
        if any(
            f.slot == "business_object"
            and f.source == "agent"
            and _overlaps(f.start, f.end, span)
            for f in current
        ):
            return
        current = [
            f
            for f in current
            if not (
                f.source != "agent"
                and (
                    (f.slot == "business_object" and _overlaps(f.start, f.end, span))
                    or (
                        f.slot == "attribute"
                        and f.value in drop_attribute_values
                        and _overlaps(f.start, f.end, span)
                    )
                )
            )
        ]
        current.append(_Fact("business_object", value, summary[start:end], start, end))

    tax_pattern = pattern("individual_tax_phrase_pattern")
    for match in re.finditer(tax_pattern, masked) if tax_pattern else ():
        text = summary[match.start() : match.end()]
        value = (
            "shareholder_individual_tax"
            if text.startswith(("股利", "分红"))
            else "staff_individual_tax"
            if text == "个人所得税"
            else "employee_individual_tax"
        )
        if any(
            f.slot == "business_object"
            and f.value == value
            and f.start <= match.start()
            and match.end() <= f.end
            for f in current
        ):
            continue
        replace_object_span(match.start(), match.end(), value)

    deposit_pattern = pattern("special_deposit_pattern")
    for match in re.finditer(deposit_pattern, masked) if deposit_pattern else ():
        replace_object_span(
            match.start(), match.end(), "unspecified_object", ("restricted_account",)
        )

    doc_spans = [
        (f.start, f.end)
        for f in current
        if f.slot == "document_context" and f.value == "invoice"
    ] + [(m.start(), m.end()) for m in re.finditer(r"单据|收据", masked)]
    trade_goods_spans = [
        (f.start, f.end, id(f))
        for f in current
        if f.slot == "business_object" and f.value == "trade_goods"
    ]
    context_action_ids: set[int] = set()
    document_goods_ids: set[int] = set()
    for fact in current:
        if fact.slot != "cash_action" or fact.source == "agent":
            continue
        if fact.value == "inflow" and fact.text in {"收到", "取得", "收取", "收"}:
            for ds, _ in doc_spans:
                if fact.end > ds:
                    continue
                adjacent = [
                    obj_id
                    for os, oe, obj_id in trade_goods_spans
                    if fact.end <= os and oe == ds
                ]
                if adjacent or fact.end == ds:
                    context_action_ids.add(id(fact))
                    document_goods_ids.update(adjacent)
                    break
        if (
            (fact.text == "收款" and masked[max(0, fact.start - 4) : fact.start] == "票据到期")
            or (fact.text == "付款" and masked[max(0, fact.start - 2) : fact.start] == "逾期")
        ):
            context_action_ids.add(id(fact))

    current = [
        retag(f, slot="context_role")
        if (
            f.source != "agent"
            and f.slot == "counterparty_role"
            and f.value == "employee"
            and f.text == "员工"
            and summary[max(0, f.start - 1) : f.start] == "人"
        )
        else retag(f, slot="context_action")
        if id(f) in context_action_ids
        else f
        for f in current
    ]

    clause_cache: dict[tuple[int, int], tuple[dict[str, set[str]], set[str]]] = {}

    def local_context(fact: _Fact) -> tuple[str, str, dict[str, set[str]], set[str]]:
        cs, ce = clause_span(fact)
        if (cs, ce) not in clause_cache:
            inside = [f for f in current if cs <= f.start and f.end <= ce]
            clause_cache[(cs, ce)] = (
                _facts_by_slot(inside),
                {f.text for f in inside if f.slot == "cash_action"},
            )
        values, action_texts = clause_cache[(cs, ce)]
        return masked[cs:ce], masked[max(cs, fact.start - 8) : fact.start], values, action_texts

    invoice_spans = tuple(
        (f.start, f.end)
        for f in current
        if f.slot == "document_context" and f.value == "invoice"
    )
    demoted: list[_Fact] = []
    for fact in current:
        if fact.slot != "business_object" or fact.source == "agent":
            demoted.append(fact)
            continue
        ctx, before, lv, action_texts = local_context(fact)
        actions = lv.get("cash_action", set())
        roles = lv.get("counterparty_role", set())
        purps = lv.get("purpose", set())
        rel_vals = lv.get("business_relation", set())
        has_refund = "refund" in lv
        inflow_only = "inflow" in actions and "outflow" not in actions
        outflow = "outflow" in actions
        daishou = has(ctx, "daishou_words")
        v = fact.value
        t = fact.text
        drop = False
        if v == "investment_principal":
            drop = (
                inflow_only
                and t in words("ambiguous_investment_objects")
                and not action_texts.intersection(words("recovery_action_words"))
            ) or (outflow and has_refund)
        elif v == "capital_contribution":
            drop = has_refund or (
                t == "资本金" and not ({"shareholder"} & roles or has(ctx, "capital_cues"))
            )
        elif v == "borrowing" and inflow_only:
            drop = (
                "收回" in action_texts
                or has_refund
                or "退回" in ctx
                or bool(re.search(r"(?:归还|偿还|还款)[^，,。；;]{0,4}$", before))
                or (
                    "银行" not in ctx
                    and "借入" not in ctx
                    and "shareholder" not in roles
                    and (t in words("loan_principal_terms") or t == "借款")
                )
            )
        elif v == "debt_principal":
            drop = t in words("generic_debt_principal_terms") and not has(ctx, "debt_interest_cues")
        elif v == "bank_deposit_interest":
            drop = "inflow" not in actions or (
                t in words("generic_bank_interest_terms") and "存款" not in ctx
            )
        elif v == "dividend_interest":
            drop = t == "利息" and not has(ctx, "debt_interest_cues")
        elif v == "financing_other":
            drop = t in words("lease_financing_terms") and inflow_only
        elif v == "operating_deposit":
            drop = (
                t in words("generic_deposit_terms")
                and "operating_use" not in purps
                and not has(ctx, "deposit_purpose_cues")
            )
        elif v == "employee_advance":
            drop = t == "备用金" and "employee" not in roles and "领用" not in ctx
        elif v == "sales_note_collection":
            drop = t == "票据到期收款" and "销售" not in ctx and "销货" not in ctx
        elif v == "long_asset_disposal":
            drop = t == "资产处置款" and not has(ctx, "long_asset_noun_cues")
        elif v == "long_asset_acquisition":
            drop = t in words("generic_equipment_terms") and not (
                outflow
                and (
                    "purchase" in rel_vals
                    or "own_asset_use" in purps
                    or "capital_use" in purps
                    or has(ctx, "equipment_self_use_cues")
                )
            )
        elif v == "trade_goods":
            bare_purchase = (
                outflow
                and t == "采购款"
                and not has_refund
                and not has(ctx, "explicit_trade_goods_cues")
                and "long_asset_acquisition" not in lv.get("business_object", set())
            )
            drop = bare_purchase or (
                (inflow_only and t in words("purchase_goods_terms") and not has_refund)
                or (outflow and t in words("sales_goods_terms") and not has_refund)
                or (inflow_only and "supplier" in roles and not has_refund)
                or (inflow_only and daishou)
            )
        elif v == "service_revenue":
            drop = inflow_only and daishou
        elif v == "subsidiary_business":
            sub_asset_pattern = pattern("subsidiary_asset_pattern")
            sub_equity_pattern = pattern("partial_equity_pattern")
            drop = (
                (("dispose" in rel_vals or "acquire" in rel_vals) and bool(sub_asset_pattern and re.search(sub_asset_pattern, ctx)))
                or bool(sub_equity_pattern and re.search(sub_equity_pattern, ctx))
            )
        elif v == "tax_payment":
            on_behalf_pattern = pattern("on_behalf_tax_pattern")
            drop = bool(on_behalf_pattern and re.search(on_behalf_pattern, ctx)) or any(
                _overlaps(fact.start, fact.end, (span,)) for span in invoice_spans
            )
        elif v in {"shareholder_individual_tax", "employee_individual_tax", "staff_individual_tax"}:
            drop = inflow_only and not has_refund
        elif v == "operating_professional_service":
            drop = (
                inflow_only
                or (
                    t in words("generic_commission_terms")
                    and not (
                        has(ctx, "professional_noun_cues")
                        or "sale" in rel_vals
                        or "purchase" in rel_vals
                        or "operating_use" in purps
                    )
                )
                or has(before, "nonoperating_service_prefix_cues")
            )
        elif v == "acquisition_service":
            drop = inflow_only or (t == "尽调服务费" and "并购" not in ctx and "收购" not in ctx)
        elif v == "engineering_service":
            drop = not ("capital_use" in purps or has(ctx, "capital_build_cues"))
        elif v == "production_service":
            drop = inflow_only or not (
                "production_use" in purps or t in words("explicit_production_service_terms")
            )
        elif v == "customer_project_service":
            drop = inflow_only
        elif v == "maintenance_service":
            drop = inflow_only or not ("administrative_use" in purps or "日常" in t)
        elif v == "financing_service":
            drop = inflow_only or (
                t in words("generic_financing_fee_terms")
                and not has(ctx, "explicit_financing_object_cues")
            )
        elif v == "staff_compensation":
            drop = "employee" not in roles and (
                bool({"customer", "supplier"} & roles)
                or t in words("staff_generic_bonus_terms")
                or t in words("unspecified_salary_terms")
                or has(ctx, "outsource_payroll_cues")
            )
        elif v == "tax_refund":
            drop = "inflow" not in actions and "缴回" not in action_texts
        elif v == "asset_acquisition_tax":
            drop = not (
                outflow
                and (
                    "自用" in ctx
                    or "自有" in ctx
                    or "own_asset_use" in purps
                    or "capital_use" in purps
                )
            )
        elif v == "utility_fund":
            drop = not outflow or daishou
        elif v == "utilities":
            if outflow:
                drop = not (
                    "production_use" in purps
                    or "operating_use" in purps
                    or "administrative_use" in purps
                    or "办公" in ctx
                )
            else:
                drop = not (has_refund and inflow_only and not daishou)
        elif v in {"operating_other", "travel_expense"} and inflow_only:
            drop = not (has_refund and not daishou)
        if not drop and v == "operating_other" and outflow and t == "手续费":
            drop = not ("operating_use" in purps or has(ctx, "daily_fee_cues"))
        if not drop and v == "operating_other" and outflow and t == "清理费":
            drop = not has(ctx, "daily_cleaning_cues")
        if not drop and id(fact) in document_goods_ids:
            drop = True
        demoted.append(retag(fact, value="unspecified_object") if drop else fact)
    current = demoted
    clause_cache.clear()

    surviving_objects = [f for f in current if f.slot == "business_object"]
    relation_ids: set[int] = set()
    for fact in current:
        if fact.slot != "business_relation" or fact.source == "agent":
            continue
        _, _, lv, _ = local_context(fact)
        if fact.value == "sale" and "long_asset" in lv.get("business_object", set()):
            relation_ids.add(id(fact))
        elif fact.value == "purchase" and fact.text in words("purchase_relation_terms"):
            has_goods_overlap = any(
                obj.value == "trade_goods"
                and _overlaps(fact.start, fact.end, ((obj.start, obj.end),))
                for obj in surviving_objects
            )
            if not has_goods_overlap and "long_asset_acquisition" not in lv.get("business_object", set()):
                relation_ids.add(id(fact))
    current = [retag(f, slot="context_relation") if id(f) in relation_ids else f for f in current]
    clause_cache.clear()

    demoted = list(current)
    for cond in current:
        if cond.slot not in {"conditional", "uncertainty"} or cond.source == "agent":
            continue
        if cond.text == "待" and summary[cond.end : cond.end + 1] in {"售", "摊"}:
            continue
        cs, ce = clause_span(cond)
        demoted = [
            retag(f, value="unspecified_object")
            if f.source != "agent" and f.slot == "business_object" and cs <= f.start and f.end <= ce
            else retag(f, slot="context_relation")
            if f.source != "agent" and f.slot == "business_relation" and cs <= f.start and f.end <= ce
            else f
            for f in demoted
        ]
    return demoted


def _rule_matches(rule: Mapping[str, object], values: Mapping[str, set[str]]) -> bool:
    required = rule.get("all", {})
    excluded = rule.get("without", {})
    return all(
        values.get(slot, set()).intersection(allowed)
        for slot, allowed in required.items()
    ) and not any(
        values.get(slot, set()).intersection(disallowed)
        for slot, disallowed in excluded.items()
    )


def _candidate_ids(facts: Sequence[_Fact], rules: Mapping[str, object]) -> tuple[str, ...]:
    values = _facts_by_slot(facts)
    candidates = {
        item_id
        for rule in rules["candidate_rules"]
        if _rule_matches(rule, values)
        for item_id in rule["candidate_item_ids"]
    }
    return tuple(sorted(candidates))


def _unexplained_business_spans(
    summary: str,
    facts: Sequence[_Fact],
    rules: Mapping[str, object],
) -> tuple[SummarySpan, ...]:
    covered = [False] * len(summary)
    for fact in facts:
        for index in range(fact.start, fact.end):
            covered[index] = True

    patterns = tuple(
        str(pattern)
        for pattern in (
            *rules.get("agent_trigger_patterns", ()),
            *rules.get("unexplained_business_patterns", ()),
        )
    )
    spans: list[SummarySpan] = []
    for chinese_run in re.finditer(r"[\u4e00-\u9fff]+", summary):
        start = chinese_run.start()
        while start < chinese_run.end():
            while start < chinese_run.end() and covered[start]:
                start += 1
            end = start
            while end < chinese_run.end() and not covered[end]:
                end += 1
            text = summary[start:end]
            if len(text) >= 2 and any(re.search(pattern, text) for pattern in patterns):
                spans.append(SummarySpan("unexplained", text, start, end))
            start = end
    return tuple(spans)


def _unresolved_slots(
    facts: Sequence[_Fact],
    unexplained_spans: Sequence[SummarySpan],
) -> tuple[str, ...]:
    actions = [fact for fact in facts if fact.slot == "cash_action"]
    resolved_slots = {fact.slot for fact in facts}
    unresolved: list[str] = []
    if len({fact.value for fact in actions}) > 1 and "clause_binding" not in resolved_slots:
        unresolved.append("clause_binding")
    if unexplained_spans:
        if not actions:
            unresolved.append("cash_action")
        unresolved.extend(
            (
                "business_relation",
                "business_object",
                "counterparty_role",
                "purpose",
                "attribute",
                "clause_binding",
            )
        )
    return tuple(dict.fromkeys(unresolved))


def _quality(
    facts: Sequence[_Fact],
    candidates: Sequence[str],
    status: str,
    rules: Mapping[str, object],
) -> EvidenceQuality:
    values = _facts_by_slot(facts)
    meaningful_slots = {"cash_action", "business_relation", "business_object", "refund", "purpose", "attribute"}
    if status == "invalid" or not meaningful_slots.intersection(values):
        return EvidenceQuality.INVALID
    if status == "needs_agent":
        return EvidenceQuality.INVALID
    agent_negation = any(fact.slot == "negation" and fact.source == "agent" for fact in facts)
    if {"conditional", "uncertainty"}.intersection(values) or agent_negation or len(candidates) > 1:
        return EvidenceQuality.WEAK
    if not candidates:
        return EvidenceQuality.WEAK

    quality_rules = rules.get("quality_rules", {})
    strong_values = quality_rules.get("strong_values", {})
    has_decisive_fact = any(
        values.get(slot, set()).intersection(allowed)
        for slot, allowed in strong_values.items()
    )
    if len(candidates) == 1 and "cash_action" in values and "business_object" in values and has_decisive_fact:
        return EvidenceQuality.STRONG
    return EvidenceQuality.MEDIUM


def _reason(status: str, candidates: Sequence[str], quality: EvidenceQuality) -> str:
    if status == "invalid":
        return "摘要为空或只有无业务含义的编号，不能形成有效候选"
    if status == "needs_agent":
        return "固定规则无法确定语言槽位，等待受限Agent补充原文区间"
    if len(candidates) > 1:
        return f"摘要形成多个合理候选：{'、'.join(candidates)}"
    if len(candidates) == 1:
        return f"摘要固定规则形成候选{candidates[0]}，证据质量{quality.value}分"
    return f"摘要只形成部分业务语义，证据质量{quality.value}分"


def _disabled_unexplained_spans(
    summary: str,
    facts: Sequence[_Fact],
) -> tuple[SummarySpan, ...]:
    covered = [False] * len(summary)
    for fact in facts:
        for index in range(fact.start, fact.end):
            covered[index] = True
    spans: list[SummarySpan] = []
    for run in re.finditer(r"[\u4e00-\u9fff]+", summary):
        start = run.start()
        while start < run.end():
            while start < run.end() and covered[start]:
                start += 1
            end = start
            while end < run.end() and not covered[end]:
                end += 1
            if end > start:
                spans.append(SummarySpan("unexplained", summary[start:end], start, end))
            start = end
    if not spans and summary.strip():
        start = 0
        while start < len(summary) and summary[start].isspace():
            start += 1
        end = len(summary)
        while end > start and summary[end - 1].isspace():
            end -= 1
        if end > start:
            spans.append(SummarySpan("unexplained", summary[start:end], start, end))
    return tuple(spans)


def _analyze_without_keyword_matching(
    summary: str,
    rules: Mapping[str, object],
    agent_facts: Sequence[_Fact],
) -> SummarySemanticResult:
    noise = _noise_facts(summary, rules)
    facts = [*noise, *agent_facts]
    unexplained = () if agent_facts else _disabled_unexplained_spans(summary, facts)
    unresolved = () if not summary.strip() else _unresolved_slots(facts, unexplained)
    if unresolved and not agent_facts:
        unresolved = tuple(
            dict.fromkeys((*unresolved, *_allowed_values(rules).keys()))
        )
    meaningful = [
        fact
        for fact in facts
        if fact.slot not in {"noise", "noise_date", "noise_amount", "noise_number", "counterparty_entity", "document_context"}
    ]
    if not summary.strip():
        status = "invalid"
    elif unresolved:
        status = "needs_agent"
    elif agent_facts and meaningful:
        status = "agent_complete"
    else:
        status = "invalid"
    candidates = _candidate_ids(facts, rules) if status == "agent_complete" else ()
    quality = _quality(facts, candidates, status, rules)
    spans = tuple(
        fact.public()
        for fact in sorted(facts, key=lambda fact: (fact.start, fact.end, fact.slot, fact.source))
    )
    return SummarySemanticResult(
        summary,
        status,
        spans,
        candidates,
        quality,
        _reason(status, candidates, quality),
        unresolved if status == "needs_agent" else (),
        unexplained if status == "needs_agent" else (),
    )


def _analyze(
    summary: str,
    rules: Mapping[str, object],
    agent_facts: Sequence[_Fact] = (),
) -> SummarySemanticResult:
    if not isinstance(summary, str):
        raise TypeError("摘要必须是字符串")
    if not _keyword_matching_enabled(rules):
        return _analyze_without_keyword_matching(summary, rules, agent_facts)
    noise = _noise_facts(summary, rules)
    entities = _entity_facts(summary, rules)
    protected = [(fact.start, fact.end) for fact in (*noise, *entities)]
    lexical = _lexicon_facts(summary, rules, protected)
    lexical = [
        fact
        for fact in lexical
        if not (
            fact.slot == "conditional"
            and fact.text == "待"
            and summary[max(0, fact.start - 1) : fact.start] == "招"
        )
    ]
    lexical, governed_ranges = _apply_scoped_negation(
        summary,
        lexical,
        rules,
        tuple((fact.start, fact.end) for fact in entities),
    )
    facts = _normalize_nested_actions(
        summary,
        (*noise, *entities, *lexical, *agent_facts),
        rules,
    )
    facts = _apply_action_conditioned_object_overrides(facts, rules)
    facts = _normalize_business_relations(summary, facts, governed_ranges)
    facts = _apply_contextual_semantic_rules(summary, facts, rules, governed_ranges)
    unexplained = _unexplained_business_spans(summary, facts, rules)
    unresolved = _unresolved_slots(facts, unexplained)
    meaningful = [
        fact
        for fact in facts
        if fact.slot not in {"noise", "noise_date", "noise_amount", "noise_number", "counterparty_entity", "document_context"}
    ]
    if not summary.strip():
        status = "invalid"
    elif unresolved:
        status = "needs_agent"
    elif not meaningful:
        status = "invalid"
    else:
        status = "agent_complete" if agent_facts else "rule_complete"
    candidates = () if status == "needs_agent" else _candidate_ids(facts, rules)
    quality = _quality(facts, candidates, status, rules)
    spans = tuple(
        fact.public()
        for fact in sorted(facts, key=lambda fact: (fact.start, fact.end, fact.slot, fact.source))
    )
    return SummarySemanticResult(
        summary,
        status,
        spans,
        candidates,
        quality,
        _reason(status, candidates, quality),
        unresolved,
        unexplained,
    )


def analyze_summary(summary: str, rules: Mapping[str, object]) -> SummarySemanticResult:
    return _analyze(summary, rules)


_SUMMARY_ALLOWED_VALUES_CACHE: dict[str, set[str]] | None = None


def _summary_enum_hint(
    slots: Sequence[str], rules: Mapping[str, object] | None
) -> str:
    global _SUMMARY_ALLOWED_VALUES_CACHE
    if rules is not None:
        allowed = _allowed_values(rules)
    else:
        if _SUMMARY_ALLOWED_VALUES_CACHE is None:
            loaded = load_summary_rules(Path(__file__).resolve().parents[2])
            _SUMMARY_ALLOWED_VALUES_CACHE = _allowed_values(loaded)
        allowed = _SUMMARY_ALLOWED_VALUES_CACHE
    hint = {slot: sorted(allowed.get(slot, set())) for slot in slots}
    return json.dumps(hint, ensure_ascii=False, sort_keys=True)


def build_summary_agent_task(
    result: SummarySemanticResult,
    rules: Mapping[str, object] | None = None,
) -> dict[str, object] | None:
    if result.status != "needs_agent":
        return None
    enum_hint = _summary_enum_hint(result.unresolved_slots, rules)
    return {
        "task_id": "SUMMARY-" + hashlib.sha256(result.summary.encode("utf-8")).hexdigest()[:20],
        "summary": result.summary,
        "unresolved_slots": list(result.unresolved_slots),
        "unexplained_spans": [
            {"text": span.text, "start": span.start, "end": span.end}
            for span in result.unexplained_spans
        ],
        "allowed_slots": list(result.unresolved_slots),
        "allowed_outcomes": ["resolved", "source_insufficient"],
        "instruction": (
            "只返回未解释原文中的受控语义槽位、枚举值和半开区间；确实无法从原文解释时返回source_insufficient；"
            "不得判断项目、质量、分数或动作。当前未决槽位可用枚举值：" + enum_hint
            + (
                ""
                if dictionary_matching_enabled()
                else (
                    "。受控枚举仅说明原文含义，原文未交代的事实不能补造："
                    "否定项不作为肯定事实，整句纯否定只交否定标记negative；"
                    "转折后或句中有实际事项时只交实际有效片段，不把否定标记套用在后一句。"
                    "解释摘要时按整句分别提取收付方向、具体业务关系、对象、明确的对方身份和属性；"
                    "明确的购建长期资产用business_relation=acquire和business_object=long_asset"
                    "（或用long_asset_acquisition），purchase仅表示商品或劳务采购，用途不能替代已写明的费用对象；"
                    "区分个税本身与服务对象，工资个税对象用employee_individual_tax"
                    "（另有工资身份或税务服务属性时保留employee或employee_tax_service），"
                    "股东个税对象用shareholder_individual_tax（属性可用shareholder_tax_service），"
                    "另有身份信息就一并保留；仅知道是个税、对象不明时用staff_individual_tax，"
                    "明确工资个税用employee_individual_tax或employee_tax_service，非员工不能当员工。"
                )
            )
        ),
    }


def _allowed_values(rules: Mapping[str, object]) -> dict[str, set[str]]:
    allowed: dict[str, set[str]] = {
        "clause_binding": {"single_cash_leg", "multiple_cash_legs", "counterparty_action"}
    }
    for section in _LEXICON_SECTIONS:
        for entry in rules["lexicons"][section]:
            allowed.setdefault(entry["slot"], set()).add(entry["value"])
    return allowed


def merge_summary_agent_slots(
    result: SummarySemanticResult,
    payload: Mapping[str, object],
    rules: Mapping[str, object],
) -> SummarySemanticResult:
    forbidden = _FORBIDDEN_AGENT_FIELDS.intersection(payload)
    if forbidden:
        raise ValueError(f"Agent不得返回会计判断字段：{'、'.join(sorted(forbidden))}")
    if result.status != "needs_agent":
        raise ValueError("该摘要没有待Agent补充的语言槽位")
    if payload.get("summary", result.summary) != result.summary:
        raise ValueError("Agent结果摘要与当前任务不一致")
    outcome = payload.get("outcome", "resolved")
    if outcome not in {"resolved", "source_insufficient"}:
        raise ValueError("Agent结果outcome必须是resolved或source_insufficient")
    raw_spans = payload.get("spans")
    if outcome == "source_insufficient":
        if raw_spans not in (None, []):
            raise ValueError("原文无法进一步解释时不得同时返回语义槽位")
        return SummarySemanticResult(
            result.summary,
            "agent_insufficient",
            result.spans,
            (),
            EvidenceQuality.INVALID,
            "摘要Agent仍无法从原文解释剩余业务内容；摘要不参与候选和评分",
            result.unresolved_slots,
            result.unexplained_spans,
        )
    if not isinstance(raw_spans, list) or not raw_spans:
        raise ValueError("Agent结果必须包含非空spans")

    allowed = _allowed_values(rules)
    agent_facts: list[_Fact] = []
    for raw in raw_spans:
        if not isinstance(raw, Mapping):
            raise ValueError("Agent槽位必须是对象")
        extra = set(raw).difference({"slot", "value", "text", "start", "end"})
        if extra:
            raise ValueError(f"Agent槽位包含未允许字段：{'、'.join(sorted(extra))}")
        slot = raw.get("slot")
        value = raw.get("value")
        start = raw.get("start")
        end = raw.get("end")
        text = raw.get("text")
        if slot not in result.unresolved_slots or value not in allowed.get(slot, set()):
            raise ValueError("Agent返回了未授权槽位或枚举值")
        if not isinstance(start, int) or not isinstance(end, int) or not 0 <= start < end <= len(result.summary):
            raise ValueError("Agent返回的原文区间非法")
        if result.summary[start:end] != text:
            raise ValueError("Agent返回的原文区间与摘要不一致")
        if not any(
            unresolved.start <= start and end <= unresolved.end
            for unresolved in result.unexplained_spans
        ):
            raise ValueError("Agent只能解释当前记录的未解释原文区间")
        agent_facts.append(_Fact(slot, value, text, start, end, "agent"))

    merged = _analyze(result.summary, rules, agent_facts)
    if merged.status != "agent_complete":
        raise ValueError("Agent补充后摘要语义仍未完成")
    return merged


def validate_summary_batch(
    results: Sequence[SummarySemanticResult],
    expected_summaries: Sequence[str],
) -> None:
    expected = tuple(expected_summaries)
    if len(results) != len(expected) or {result.summary for result in results} != set(expected):
        raise ValueError("摘要语义结果与当前任务不完整对应")
    if any(result.status == "needs_agent" for result in results):
        raise ValueError("摘要语义仍有未完成Agent任务")
    for result in results:
        if any(result.summary[span.start : span.end] != span.text for span in result.spans):
            raise ValueError("摘要语义存在与原文不一致的区间")
        if result.status in {"rule_complete", "agent_complete"} and result.unexplained_spans:
            raise ValueError("摘要语义标记完成但仍有未解释业务内容")
        if (
            result.status in {"rule_complete", "agent_complete"}
            and result.quality is EvidenceQuality.INVALID
            and not result.spans
        ):
            raise ValueError("整批摘要语义退化：完成状态没有形成有效语义证据")
        if (
            result.status == "agent_insufficient"
            and not result.unresolved_slots
            and not result.unexplained_spans
        ):
            raise ValueError("摘要原文不足终态必须保留未决语言槽位或未解释业务内容")
