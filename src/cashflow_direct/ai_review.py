from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path

from cashflow_direct.decision_policy import (
    DEFAULT_AUTOMATIC_CHANGE_SCORE,
    DecisionAction,
    EvidenceQuality,
    EvidenceSource,
    EvidenceSourceAssessment,
    MaterialityLevel,
    OriginalItemState,
    combine_source_assessments,
    score_meets_change_threshold,
    unresolved_after_ai_review_action,
    validate_automatic_change_threshold,
)
from cashflow_direct.evidence import RuleScore, split_account_levels
from cashflow_direct.models import (
    AITask,
    CashflowComponent,
    ClassificationDecision,
)
from cashflow_direct.money import stable_id
from cashflow_direct.rule_registry import default_rule_registry


_AI_RULES = default_rule_registry()
ACTIVE_COMPANY_NOTE_STATUSES = frozenset(
    _AI_RULES.special_policy["company_rule_inputs"]["active_statuses"]
)
_AI_OUTCOME_POLICY = _AI_RULES.evidence_policy["ai_review_outcomes"]
_AI_UNRESOLVED_ACTION = unresolved_after_ai_review_action()
_BLANK_SINGLE_MINIMUM_SCORES = dict(
    _AI_OUTCOME_POLICY["blank_single_minimum_scores"]
)


def company_note_is_active(note: Mapping[str, object]) -> bool:
    return str(note.get("状态", "采用")) in ACTIVE_COMPANY_NOTE_STATUSES


def _note_values(note: Mapping[str, object], key: str) -> tuple[str, ...]:
    raw = note.get(key, ())
    values = raw if isinstance(raw, (list, tuple)) else (raw,)
    return tuple(str(value).strip() for value in values if str(value).strip())


def company_note_applies(
    note: Mapping[str, object],
    summary: str,
    account_paths: Sequence[str],
) -> bool:
    if not company_note_is_active(note):
        return False
    levels = tuple(split_account_levels(path) for path in account_paths if path.strip())
    checks = (
        ("适用完整路径", set(account_paths)),
        ("适用标准一级科目", {item[0] for item in levels if item}),
        ("适用中间层级", {part for item in levels for part in item[1:-1]}),
        ("适用末级明细", {item[-1] for item in levels if item}),
    )
    scope_configured = False
    for key, actual in checks:
        required = _note_values(note, key)
        scope_configured = scope_configured or bool(required)
        if required and not set(required).intersection(actual):
            return False
    summary_terms = _note_values(note, "适用摘要词")
    scope_configured = scope_configured or bool(summary_terms)
    if summary_terms and not any(term in summary for term in summary_terms):
        return False
    terms = _note_values(note, "涉及科目或词")
    if not terms:
        return scope_configured
    return any(
        term in summary or any(term in path for path in account_paths)
        for term in terms
    )


@dataclass(frozen=True, slots=True)
class AISourceReview:
    candidate_item_id: str
    quality: EvidenceQuality
    basis_text: str
    classification_facts: tuple[str, ...]
    conflict: bool
    candidate_item_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        candidates = tuple(
            dict.fromkeys(
                self.candidate_item_ids
                or ((self.candidate_item_id,) if self.candidate_item_id else ())
            )
        )
        object.__setattr__(self, "candidate_item_ids", candidates)


@dataclass(frozen=True, slots=True)
class StructuredAIResult:
    task_id: str
    component_id: str
    summary: AISourceReview
    account_path: AISourceReview
    sources_independent: bool
    business_conflict: bool
    direction_status: str
    reason: str
    alternative_item_ids: tuple[str, ...]
    note_ids: tuple[str, ...]
    review_round: str = ""
    reviewer_id: str = ""
    model_id: str = ""
    reviewed_at: str = ""
    prior_result_difference: str = ""
    open_candidate_sources: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class StructuredAIValidation:
    valid_results: tuple[StructuredAIResult, ...]
    missing_ids: tuple[str, ...]
    duplicate_ids: tuple[str, ...]
    invalid_ids: tuple[str, ...]
    status: str
    renamed_ids: tuple[str, ...] = ()


def structured_ai_result_from_mapping(
    payload: Mapping[str, object],
) -> StructuredAIResult:
    def source(key: str) -> AISourceReview:
        item = payload[key]
        if not isinstance(item, Mapping):
            raise ValueError(f"AI结构化结果缺少来源：{key}")
        raw_quality = item.get("quality")
        quality = (
            _AI_QUALITY_NAMES.get(str(raw_quality))
            if isinstance(raw_quality, str)
            else EvidenceQuality(int(raw_quality))
        )
        if quality is None:
            raise ValueError(f"AI结构化结果质量非法：{raw_quality}")
        return AISourceReview(
            candidate_item_id=str(item.get("candidate_item_id", "")),
            quality=quality,
            basis_text=str(item.get("basis_text", "")),
            classification_facts=tuple(
                str(value) for value in item.get("classification_facts", ())
            ),
            conflict=bool(item.get("conflict", False)),
            candidate_item_ids=tuple(
                str(value) for value in item.get("candidate_item_ids", ())
            ),
        )

    return StructuredAIResult(
        task_id=str(payload["task_id"]),
        component_id=str(payload["component_id"]),
        summary=source("summary"),
        account_path=source("account_path"),
        sources_independent=bool(payload.get("sources_independent", False)),
        business_conflict=bool(payload.get("business_conflict", False)),
        direction_status=str(payload.get("direction_status", "")),
        reason=str(payload.get("reason", "")),
        alternative_item_ids=tuple(
            str(value) for value in payload.get("alternative_item_ids", ())
        ),
        note_ids=tuple(str(value) for value in payload.get("note_ids", ())),
        review_round=str(payload.get("review_round", "")),
        reviewer_id=str(payload.get("reviewer_id", "")),
        model_id=str(payload.get("model_id", "")),
        reviewed_at=str(payload.get("reviewed_at", "")),
        prior_result_difference=str(payload.get("prior_result_difference", "")),
        open_candidate_sources=tuple(
            str(value) for value in payload.get("open_candidate_sources", ())
        ),
    )


def redact_text(text: str) -> str:
    """在 AI 请求生成前遮蔽身份证、长账号和手机号。"""
    masked = re.sub(r"(?<!\d)\d{6}(?:19|20)\d{2}\d{2}\d{2}\d{3}[\dXx](?!\d)", "[身份证已遮蔽]", text)
    masked = re.sub(r"(?<!\d)\d{12,19}(?!\d)", "[账号已遮蔽]", masked)
    return re.sub(r"(?<!\d)1[3-9]\d{9}(?!\d)", "[手机号已遮蔽]", masked)


def build_ai_task(
    component: CashflowComponent,
    decision: ClassificationDecision,
    company_notes: Sequence[Mapping[str, object]] = (),
) -> AITask:
    candidates = tuple(
        value
        for value in dict.fromkeys(
            decision.candidate_item_ids or (decision.system_item_id,)
        )
        if value
    )
    context = redact_text(
        f"摘要原文：{component.summary}；"
        f"完整对方科目路径：{'、'.join(component.counterpart_accounts)}"
    )
    return AITask(
        task_id=stable_id("AI", component.component_id, decision.system_item_id),
        component_id=component.component_id,
        context=context,
        original_item="",
        system_item_id=decision.system_item_id,
        rule_evidence="系统候选仅供复核，不得作为新增事实",
        candidate_item_ids=candidates,
        summary_candidate_item_ids=(
            candidates
            if decision.summary_candidate_item_ids is None
            else tuple(decision.summary_candidate_item_ids)
        ),
        account_path_candidate_item_ids=(
            candidates
            if decision.account_path_candidate_item_ids is None
            else tuple(decision.account_path_candidate_item_ids)
        ),
        cash_direction="inflow" if component.cash_delta_cent > 0 else "outflow",
    )


_LEAF_ITEM_NAMES_CACHE: dict[str, str] | None = None


def _leaf_item_names() -> dict[str, str]:
    global _LEAF_ITEM_NAMES_CACHE
    if _LEAF_ITEM_NAMES_CACHE is None:
        from cashflow_direct.classification import load_rule_pack

        pack = load_rule_pack(Path(__file__).resolve().parents[2])
        _LEAF_ITEM_NAMES_CACHE = {
            item.item_id: item.name for item in pack.statement_items if item.is_leaf
        }
    return _LEAF_ITEM_NAMES_CACHE


_LEAF_ITEM_DIRECTIONS_CACHE: dict[str, str] | None = None


def _leaf_item_directions() -> dict[str, str]:
    global _LEAF_ITEM_DIRECTIONS_CACHE
    if _LEAF_ITEM_DIRECTIONS_CACHE is None:
        from cashflow_direct.classification import load_rule_pack

        pack = load_rule_pack(Path(__file__).resolve().parents[2])
        _LEAF_ITEM_DIRECTIONS_CACHE = {
            item.item_id: item.normal_direction
            for item in pack.statement_items
            if item.is_leaf
        }
    return _LEAF_ITEM_DIRECTIONS_CACHE


def _task_cash_direction(task: AITask) -> str:
    if task.cash_direction in {"inflow", "outflow"}:
        return task.cash_direction
    if "现金方向：inflow" in task.context:
        return "inflow"
    if "现金方向：outflow" in task.context:
        return "outflow"
    return ""


def _candidates_match_direction(
    candidates: Sequence[str],
    task_direction: str,
    item_directions: Mapping[str, str],
) -> bool:
    if task_direction not in {"inflow", "outflow"}:
        return True
    return all(item_directions.get(value) == task_direction for value in candidates)


def build_ai_review_instructions(task: AITask) -> dict[str, object]:
    """任务 JSONL 的独立填写说明：只给来源可用范围、收支事实与填法，不进 context。"""
    names = _leaf_item_names()

    def options(values: tuple[str, ...] | None) -> list[dict[str, str]]:
        selected = task.candidate_item_ids if values is None else values
        return [
            {"item_id": item_id, "item_name": names.get(item_id, "")}
            for item_id in sorted({value for value in selected if value})
        ]

    open_labels = [
        label
        for key, label in (("summary", "摘要"), ("account_path", "科目路径"))
        if key in task.open_candidate_sources
    ]
    constraints = [
        "context 只含摘要原文与完整对方科目路径两个来源，basis_text 必须逐字摘自本来源原文，不得照抄字段标签或另一来源文字。",
        "quality 可填 strong、medium、weak、invalid（或对应质量值 45、25、10、0），程序按原文与事实限分并复算总分；不得自报分数、金额或后续动作。",
        "classification_facts 优先用受控标签填写本来源原文支持的具体事实：摘要来源用 summary:原文支持的具体摘要事实，科目路径来源用 account:原文支持的具体科目事实，或用已支持的其他标签（受控标签如 action、business、object、purpose 等）及与本来源原文有实质重合的业务片段；标签仅限受控标签，禁止自造标签。不能只写项目编号、分数、现金方向、照抄basis_text或无关句子；同一来源只支持多个候选时 quality 只能填 weak，且 candidate_item_ids 列出全部候选。",
        "两个来源都有效且事实不同才可将 sources_independent 填 true；只有一方有效或双方缺证时填 false。",
        "除 context、task_id、component_id 外，结果还须带 business_conflict、direction_status（compatible 或 incompatible）、reason、alternative_item_ids、note_ids、review_round、reviewer_id、model_id、带时区 ISO 格式的 reviewed_at、prior_result_difference；摘要与路径字段用 quality/basis_text/classification_facts/conflict 并含 candidate_item_id 或 candidate_item_ids。",
    ]
    constraints.append(
        "摘要可用项目范围与科目路径可用项目范围均为词典建议而非硬性限制；"
        "有本来源原文依据且与原始现金方向一致的合法末级项目也可提出，质量由程序按真实依据复算。"
    )
    if open_labels:
        constraints.append(
            f"{'、'.join(open_labels)}当前没有词典建议候选，仅供核实与提出线索，不因此压低原有证据质量；"
            "没有真实原文依据时按缺证填 invalid，不得凭空取得分数。"
        )
    return {
        "原始收付方向": {
            "inflow": "流入",
            "outflow": "流出",
        }.get(task.cash_direction, ""),
        "开放调查范围来源": open_labels,
        "摘要可用项目范围": options(task.summary_candidate_item_ids),
        "科目路径可用项目范围": options(task.account_path_candidate_item_ids),
        "返回填写约束": constraints,
        "缺证填法": {
            "某来源缺证时该来源填写": {
                "candidate_item_id": "",
                "candidate_item_ids": [],
                "quality": "invalid",
                "basis_text": "",
                "classification_facts": [],
                "conflict": False,
            },
            "说明": "某来源无真实原文依据时按缺证填写，不得借用另一来源的候选、原文或事实，也不得把开放范围当成证据；双方均缺证时由系统按 0 分与既定行动表、低金额或人工出口处理，仍是合法答复。",
        },
    }


def build_blind_ai_tasks(
    component: CashflowComponent,
    decision: ClassificationDecision,
    slots: Sequence[str],
    company_notes: Sequence[Mapping[str, object]] = (),
) -> tuple[AITask, ...]:
    """只用原始摘要和完整路径生成互盲任务，不传递其他AI的意见。"""
    allowed_slots = {"A", "B", "C"}
    if not slots or any(slot not in allowed_slots for slot in slots):
        raise ValueError("互盲复核轮次只允许A、B或C")
    base = build_ai_task(component, decision, company_notes)
    tasks = []
    for slot in slots:
        prohibition = (
            "不得查看独立复核A、B结果"
            if slot == "C"
            else "不得查看另一复核结果"
        )
        tasks.append(
            replace(
                base,
                task_id=stable_id(
                    "AI",
                    component.component_id,
                    decision.system_item_id,
                    "blind",
                    slot,
                ),
                context=f"{base.context}；独立复核{slot}：{prohibition}",
            )
        )
    return tuple(tasks)


def review_text_pattern(text: str) -> str:
    """复核分组用的文本模式：剔除日期、数字与标点，仅保留业务文字。"""
    without_dates = re.sub(r"\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}日?", "", text)
    without_numbers = re.sub(r"\d[\d,，.]*", "", without_dates)
    normalized = re.sub(r"[\s，。；：、,.!！?？（）()《》\[\]【】_-]+", "", without_numbers)
    return normalized.lower() or "空白"


def chunk_ai_tasks(
    tasks: Sequence[AITask],
    size: int = 25,
) -> tuple[tuple[AITask, ...], ...]:
    if not 1 <= size <= 25:
        raise ValueError("AI 单批数量必须在 1 至 25 之间")
    frozen = tuple(tasks)
    return tuple(frozen[index : index + size] for index in range(0, len(frozen), size))


def validate_basis_text(text: str) -> str | None:
    """AI 依据门禁：理由必须含四类可追查依据之一，否则返回拒绝原因。

    四类依据：准则条款（含"准则"且含"第×条"或"第×项"）、应用指南（含"应用指南"且含章节号
    或不短于 4 字的引文）、知识库（含"知识库"且含行号/章节/引文）、公司特殊规则
    NOTE 编号。只在导入校验环节把关，防止空泛理由进入复核链。
    """
    stripped = (text or "").strip()
    if not stripped:
        return "理由为空"
    if re.search(r"NOTE-\d+", stripped):
        return None
    clause = re.search(r"第[0-9一二三四五六七八九十百]+[条项]", stripped)
    if "准则" in stripped and clause:
        return None
    quoted = re.search(r"[\"'“”‘’《》][^\"'“”‘’《》]{4,}[\"'“”‘’《》]", stripped)
    chapter = re.search(r"第[0-9一二三四五六七八九十百]+[章节]", stripped)
    if "应用指南" in stripped and (chapter or quoted):
        return None
    if "知识库" in stripped and (re.search(r"第?\d+行", stripped) or chapter or quoted):
        return None
    return "理由缺少可追查依据（须含准则条款、应用指南章节或引文、知识库位置或 NOTE-编号）"


_AI_QUALITY_NAMES = {
    "invalid": EvidenceQuality.INVALID,
    "weak": EvidenceQuality.WEAK,
    "medium": EvidenceQuality.MEDIUM,
    "strong": EvidenceQuality.STRONG,
}


def _quality_from_payload(value: object) -> EvidenceQuality | None:
    if isinstance(value, str):
        return _AI_QUALITY_NAMES.get(value)
    try:
        return EvidenceQuality(int(value))
    except (TypeError, ValueError):
        return None
_AI_FORBIDDEN_FIELDS = {
    "score",
    "total",
    "amount",
    "amount_cent",
    "action",
    "permission",
    "materiality",
}


def _second_review_difference_is_substantive(text: str) -> bool:
    normalized = re.sub(r"\s+", "", text or "")
    boilerplate = (
        "与上一轮一致",
        "同意上一轮",
        "无差异",
        "没有差异",
        "重复第一次",
        "未查看另一结果",
    )
    if not normalized or any(term in normalized for term in boilerplate):
        return False
    return any(
        term in normalized
        for term in ("原文", "结构", "规则", "依据", "质量", "候选", "冲突", "语义")
    )


_GENERIC_FACT_VALUES = frozenset(
    {
        "inflow",
        "outflow",
        "现金流入",
        "现金流出",
        "流入",
        "流出",
        "符合准则",
        "符合规定",
        "正常业务",
        "通用依据",
        "依据充分",
        "证据充分",
    }
)
_BASIS_LABELS = frozenset(
    {"摘要原文", "摘要", "完整对方科目路径", "对方科目", "科目路径", "原文"}
)
_WEAK_BASIS_TERMS = frozenset({"往来", "款项", "现金", "银行", "费用", "其他"})


def _source_original_text(context: str, source: EvidenceSource) -> str | None:
    if source is EvidenceSource.SUMMARY:
        for marker in ("摘要原文：", "摘要："):
            if marker in context and "；完整对方科目路径：" in context:
                return context.split(marker, 1)[1].split("；完整对方科目路径：", 1)[0]
        return None
    if "完整对方科目路径：" in context:
        return context.split("完整对方科目路径：", 1)[1].split("；", 1)[0]
    return None


def _concrete_facts(facts: Sequence[str]) -> tuple[str, ...]:
    result: list[str] = []
    for fact in facts:
        stripped = fact.strip()
        value = (stripped.partition(":")[2] if ":" in stripped else stripped).strip()
        if (
            not stripped
            or stripped.startswith("cash_direction:")
            or value in _GENERIC_FACT_VALUES
        ):
            continue
        if stripped not in result:
            result.append(stripped)
    return tuple(result)


_NON_FACT_TAGS = frozenset(
    {
        "item", "item_id", "candidate", "candidate_item", "candidate_item_id",
        "score", "review_score", "evidence_score", "quality", "total",
        "cash_direction",
    }
)
_ITEM_CODE_PATTERN = re.compile(r"^[A-Za-z]{2,}-\d+(?:-\d+)*$")
_GENERIC_FACT_NORMS = frozenset(
    re.sub(r"[\s，。；：、,.!！?？（）()《》\[\]【】_\-]+", "", value).lower()
    for value in _GENERIC_FACT_VALUES
)
_CODE_TOKEN_TERMS = frozenset(
    {
        "sale", "sales", "collection", "collect", "payment", "pay", "purchase",
        "operating", "salary", "wage", "receivable", "payable", "receipt", "refund",
        "contract", "liability", "asset", "long", "construction", "main", "revenue",
        "other", "customer", "supplier", "employee", "welfare", "tax", "interest",
        "dividend", "capital", "loan", "borrow", "repay", "inprogress", "settlement",
    }
)
_CODE_STOP_TOKENS = frozenset({"in", "of", "for", "and", "to"})


def _controlled_fact_vocabulary() -> tuple[frozenset[str], frozenset[str]]:
    tags = {
        "action", "account", "business", "party", "object", "purpose",
        "summary", "summary_fact", "account_fact", "account_path", "path",
    }
    codes: set[str] = set()
    for entries in _AI_RULES.summary_semantics.get("lexicons", {}).values():
        for entry in entries:
            slot = str(entry.get("slot", "")).strip().lower()
            value = str(entry.get("value", "")).strip().lower()
            if slot:
                tags.add(slot)
            if value:
                codes.add(value)
    for concept in _AI_RULES.account_semantics.get("concepts", ()):
        value = str(concept.get("concept", "")).strip().lower()
        if value:
            codes.add(value)
    return frozenset(tags), frozenset(codes)


_CONTROLLED_FACT_TAGS, _DICTIONARY_CODES = _controlled_fact_vocabulary()
_CONTROLLED_FACT_TAGS = _CONTROLLED_FACT_TAGS | {"source"}
_SOURCE_FACT_TAGS = frozenset({"summary", "summary_fact", "account", "account_fact", "account_path", "path", "source"})


def _is_known_business_code(content: str) -> bool:
    code = content.strip().lower()
    if not re.fullmatch(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*", code):
        return False
    if code in _DICTIONARY_CODES or code in _CODE_TOKEN_TERMS:
        return True
    parts = code.replace("in_progress", "inprogress").split("_")
    return all(
        part in _CODE_STOP_TOKENS or part in _CODE_TOKEN_TERMS or part in _DICTIONARY_CODES
        for part in parts
    )


def _strip_direction_prefix(text: str) -> str:
    return re.sub(r"^(?:收到|收取|支付|付出|收|付)+", "", text)


def _substantive_facts(
    facts: Sequence[str],
    basis_text: str,
    candidate_item_ids: Sequence[str] = (),
    *,
    open_source: bool = False,
    strict_open: bool = False,
) -> tuple[str, ...]:
    """实质事实内容：非开放来源沿用原受控标签与重合要求；开放来源认可已知业务码、原文重合或至少两处不同双字重合，strict_open 去照抄保障保持不变。"""
    basis_norm = _normalized_basis_text(basis_text).lower()
    basis_bigrams = {basis_norm[i : i + 2] for i in range(len(basis_norm) - 1)}
    check_open_copy = open_source and strict_open
    basis_stripped = _strip_direction_prefix(basis_norm) if check_open_copy else ""
    segments = (
        [seg for seg in re.split(r"[/_\\>|：:]+|\s+[-－—–]\s+", basis_text) if seg.strip()]
        if check_open_copy
        else []
    )
    leaf_norm = _normalized_basis_text(segments[-1]).lower() if segments else ""
    candidate_norms = {
        _normalized_basis_text(value).lower() for value in candidate_item_ids
    }
    result: list[str] = []
    for fact in facts:
        stripped = fact.strip()
        tag, sep, value = stripped.partition(":")
        tag_key = tag.strip().lower()
        if sep and tag_key in _NON_FACT_TAGS:
            continue
        content = value.strip() if sep else stripped
        norm = _normalized_basis_text(content).lower()
        if (
            len(norm) < 2
            or norm in _GENERIC_FACT_NORMS
            or norm in _WEAK_BASIS_TERMS
            or norm in _BASIS_LABELS
            or norm.isdigit()
            or _ITEM_CODE_PATTERN.fullmatch(content)
            or norm in candidate_norms
        ):
            continue
        overlaps_basis = bool(basis_norm) and (
            any(norm[i : i + 3] in basis_norm for i in range(len(norm) - 2))
            or (len(norm) >= 2 and norm in basis_norm)
            or (not open_source and any(norm[i : i + 2] in basis_norm for i in range(len(norm) - 1)))
        )
        code_supported = _is_known_business_code(content)
        if open_source:
            if sep and tag_key not in _CONTROLLED_FACT_TAGS:
                continue
            local_overlap = bool(basis_norm) and (
                norm in basis_norm
                or any(norm[i : i + 2] in basis_norm for i in range(max(0, len(norm) - 1)))
            )
            if check_open_copy:
                overlap_for_open = local_overlap
            else:
                shared_bigrams = {
                    norm[i : i + 2] for i in range(len(norm) - 1)
                } & basis_bigrams
                overlap_for_open = overlaps_basis or len(shared_bigrams) >= 2
            if not code_supported and not overlap_for_open:
                continue
            if not sep and (norm == basis_norm or not overlap_for_open):
                continue
            # 调查范围里的照抄原文、去收付前缀照抄、原文开头截短照抄或路径末级照抄不算实质事实。
            if check_open_copy and (
                norm == basis_norm
                or (bool(basis_stripped) and _strip_direction_prefix(norm) == basis_stripped)
                or (bool(basis_norm) and basis_norm.startswith(norm))
                or (bool(basis_stripped) and bool(_strip_direction_prefix(norm))
                    and basis_stripped.startswith(_strip_direction_prefix(norm)))
                or (bool(leaf_norm) and norm == leaf_norm)
            ):
                continue
        else:
            if sep and tag_key not in _CONTROLLED_FACT_TAGS:
                continue
            if not code_supported:
                if tag_key in _SOURCE_FACT_TAGS:
                    if not overlaps_basis:
                        continue
                elif norm == basis_norm or not overlaps_basis:
                    continue
        if norm not in result:
            result.append(norm)
    return tuple(result)


def _normalized_basis_text(text: str) -> str:
    return re.sub(r"[\s，。；：、,.!！?？（）()《》\[\]【】_\-]+", "", text)


def _parse_source_review(
    payload: object,
    task: AITask,
    valid_item_ids: set[str],
    source: EvidenceSource,
) -> AISourceReview | None:
    if not isinstance(payload, Mapping) or _AI_FORBIDDEN_FIELDS.intersection(payload):
        return None
    required = {
        "quality",
        "basis_text",
        "classification_facts",
        "conflict",
    }
    if not required.issubset(payload) or not {
        "candidate_item_id", "candidate_item_ids"
    }.intersection(payload):
        return None
    candidate = payload.get("candidate_item_id")
    raw_candidates = payload.get("candidate_item_ids", ())
    quality = _quality_from_payload(payload.get("quality"))
    basis = payload.get("basis_text")
    facts = payload.get("classification_facts")
    conflict = payload.get("conflict")
    if (
        not isinstance(candidate, str)
        or not isinstance(raw_candidates, (list, tuple))
        or not all(isinstance(value, str) for value in raw_candidates)
        or quality is None
        or not isinstance(basis, str)
        or not isinstance(facts, list)
        or not all(isinstance(fact, str) and fact.strip() for fact in facts)
        or not isinstance(conflict, bool)
    ):
        return None
    candidates = tuple(
        dict.fromkeys(
            tuple(str(value) for value in raw_candidates)
            or ((candidate,) if candidate else ())
        )
    )
    source_candidates = (
        task.summary_candidate_item_ids
        if source is EvidenceSource.SUMMARY
        else task.account_path_candidate_item_ids
    )
    original_allowed = set(
        (task.candidate_item_ids or (task.system_item_id,))
        if source_candidates is None
        else source_candidates
    )
    item_directions = _leaf_item_directions()
    outside_original = not set(candidates).issubset(original_allowed)
    if quality is EvidenceQuality.INVALID:
        if candidates or basis or facts:
            return None
    elif (
        not candidates
        or any(value not in valid_item_ids for value in candidates)
        or (
            outside_original
            and not _candidates_match_direction(
                candidates, _task_cash_direction(task), item_directions
            )
        )
        or (len(candidates) > 1 and quality is not EvidenceQuality.WEAK)
        or not basis.strip()
        or basis.strip() not in task.context
        or not facts
    ):
        return None
    if quality is not EvidenceQuality.INVALID:
        origin_text = _source_original_text(task.context, source)
        norm_basis = _normalized_basis_text(basis)
        concrete = _concrete_facts(facts)
        in_own_source = (
            basis.strip() in origin_text
            if origin_text is not None
            else basis.strip() in task.context
        )
        if (
            not in_own_source
            or len(norm_basis) < 2
            or norm_basis in _BASIS_LABELS
            or not concrete
        ):
            return None
        facts = list(concrete)
    return AISourceReview(
        candidate,
        quality,
        basis.strip(),
        tuple(str(fact).strip() for fact in facts),
        conflict,
        candidates,
    )


def validate_structured_ai_results(
    expected: Sequence[AITask],
    payloads: Sequence[Mapping[str, object]],
    valid_item_ids: set[str],
) -> StructuredAIValidation:
    expected_by_id = {task.task_id: task for task in expected}
    counts = Counter(str(payload.get("task_id", "")) for payload in payloads)
    duplicate_ids = tuple(
        sorted(task_id for task_id, count in counts.items() if task_id and count > 1)
    )
    valid: list[StructuredAIResult] = []
    invalid: set[str] = set()
    required = {
        "task_id",
        "component_id",
        "summary",
        "account_path",
        "sources_independent",
        "business_conflict",
        "direction_status",
        "reason",
        "alternative_item_ids",
        "note_ids",
        "review_round",
        "reviewer_id",
        "model_id",
        "reviewed_at",
        "prior_result_difference",
    }
    for payload in payloads:
        task_id = str(payload.get("task_id", ""))
        task = expected_by_id.get(task_id)
        forbidden = _AI_FORBIDDEN_FIELDS.intersection(payload)
        if task is None or counts[task_id] != 1 or forbidden or not required.issubset(payload):
            if task_id:
                invalid.add(task_id)
            continue
        summary = _parse_source_review(
            payload.get("summary"), task, valid_item_ids, EvidenceSource.SUMMARY
        )
        account = _parse_source_review(
            payload.get("account_path"),
            task,
            valid_item_ids,
            EvidenceSource.ACCOUNT_PATH,
        )
        component_id = payload.get("component_id")
        independent = payload.get("sources_independent")
        business_conflict = payload.get("business_conflict")
        direction_status = payload.get("direction_status")
        reason = payload.get("reason")
        alternatives = payload.get("alternative_item_ids")
        note_ids = payload.get("note_ids")
        review_round = payload.get("review_round")
        reviewer_id = payload.get("reviewer_id")
        model_id = payload.get("model_id")
        reviewed_at = payload.get("reviewed_at")
        prior_difference = payload.get("prior_result_difference")
        expected_round = (
            "A"
            if "；独立复核A：" in task.context
            else "B"
            if "；独立复核B：" in task.context
            else "C"
            if "；独立复核C：" in task.context
            else "single"
        )
        try:
            reviewed_time = datetime.fromisoformat(
                str(reviewed_at).replace("Z", "+00:00")
            )
            valid_reviewed_at = reviewed_time.tzinfo is not None
        except ValueError:
            valid_reviewed_at = False
        is_valid = (
            summary is not None
            and account is not None
            and component_id == task.component_id
            and isinstance(independent, bool)
            and isinstance(business_conflict, bool)
            and direction_status in {"compatible", "incompatible"}
            and isinstance(reason, str)
            and bool(reason.strip())
            and isinstance(alternatives, list)
            and all(
                item in valid_item_ids
                and (
                    item in set(task.candidate_item_ids or (task.system_item_id,))
                    or _candidates_match_direction(
                        (item,), _task_cash_direction(task), _leaf_item_directions()
                    )
                )
                for item in alternatives
            )
            and isinstance(note_ids, list)
            and all(
                isinstance(note_id, str)
                and re.fullmatch(r"NOTE-\d+", note_id)
                and note_id in task.context
                for note_id in note_ids
            )
            and review_round == expected_round
            and isinstance(reviewer_id, str)
            and bool(reviewer_id.strip())
            and isinstance(model_id, str)
            and bool(model_id.strip())
            and isinstance(reviewed_at, str)
            and valid_reviewed_at
            and isinstance(prior_difference, str)
            and (
                expected_round in {"single", "A", "B", "C"}
                or bool(prior_difference.strip())
            )
            and (
                expected_round != "second"
                or _second_review_difference_is_substantive(prior_difference)
            )
        )
        if is_valid and independent:
            is_valid = (
                summary.quality is not EvidenceQuality.INVALID
                and account.quality is not EvidenceQuality.INVALID
                and set(summary.classification_facts)
                != set(account.classification_facts)
            )
        if is_valid and summary.candidate_item_ids and account.candidate_item_ids:
            if not set(summary.candidate_item_ids).intersection(account.candidate_item_ids):
                is_valid = summary.conflict or account.conflict or business_conflict
        if not is_valid:
            invalid.add(task_id)
            continue
        result = StructuredAIResult(
            task_id=task_id,
            component_id=str(component_id),
            summary=summary,
            account_path=account,
            sources_independent=bool(independent),
            business_conflict=bool(business_conflict),
            direction_status=str(direction_status),
            reason=reason.strip(),
            alternative_item_ids=tuple(str(item) for item in alternatives),
            note_ids=tuple(str(item) for item in note_ids),
            review_round=str(review_round),
            reviewer_id=str(reviewer_id).strip(),
            model_id=str(model_id).strip(),
            reviewed_at=str(reviewed_at),
            prior_result_difference=str(prior_difference).strip(),
            open_candidate_sources=task.open_candidate_sources,
        )
        # 结构校验和证据重算必须使用同一套独立性约束；事实仅为另一来源
        # 子集时，不得等到正式导入阶段才因“虚假独立”抛错。
        try:
            recalculate_ai_evidence(result)
        except ValueError:
            invalid.add(task_id)
            continue
        valid.append(result)

    valid_by_component: dict[str, list[StructuredAIResult]] = {}
    for result in valid:
        valid_by_component.setdefault(result.component_id, []).append(result)
    for component_results in valid_by_component.values():
        rounds = {result.review_round for result in component_results}
        blind_rounds = rounds.intersection({"A", "B", "C"})
        if len(blind_rounds) >= 2 and len(
            {
                result.reviewer_id
                for result in component_results
                if result.review_round in blind_rounds
            }
        ) != len(blind_rounds):
            invalid.update(
                result.task_id
                for result in component_results
                if result.review_round in blind_rounds
            )
    valid = [result for result in valid if result.task_id not in invalid]
    valid_ids = {item.task_id for item in valid}
    missing = tuple(sorted(set(expected_by_id) - valid_ids))
    status = "AI 已完成" if not missing and not duplicate_ids and not invalid else "AI 未完成"
    return StructuredAIValidation(
        tuple(valid),
        missing,
        duplicate_ids,
        tuple(sorted(invalid)),
        status,
    )


def _ai_business_key(item: StructuredAIResult) -> tuple[object, ...]:
    return (
        item.task_id, item.component_id, item.summary, item.account_path,
        item.sources_independent, item.business_conflict, item.direction_status,
        item.reason, item.alternative_item_ids, item.note_ids,
        item.review_round, item.prior_result_difference,
    )


def merge_structured_ai_results(
    expected: Sequence[AITask],
    prior_results: Sequence[StructuredAIResult],
    payloads: Sequence[Mapping[str, object]],
    valid_item_ids: set[str],
) -> StructuredAIValidation:
    incoming = validate_structured_ai_results(expected, payloads, valid_item_ids)
    merged = {item.task_id: item for item in prior_results}
    prior_blind_reviewers = {
        (item.component_id, item.reviewer_id): item.review_round
        for item in prior_results
        if item.review_round in {"A", "B", "C"}
    }
    cross_batch_invalid = {
        item.task_id
        for item in incoming.valid_results
        if item.task_id not in merged
        and item.review_round in {"A", "B", "C"}
        and (item.component_id, item.reviewer_id) in prior_blind_reviewers
        and prior_blind_reviewers[(item.component_id, item.reviewer_id)]
        != item.review_round
    }
    renamed: set[str] = set()
    for item in incoming.valid_results:
        if item.task_id in cross_batch_invalid:
            continue
        prior = merged.get(item.task_id)
        if prior is not None:
            if _ai_business_key(prior) != _ai_business_key(item):
                raise ValueError(f"AI任务 {item.task_id} 与已导入结果冲突")
            if (prior.reviewer_id, prior.model_id) != (item.reviewer_id, item.model_id):
                renamed.add(item.task_id)
            continue
        merged[item.task_id] = item
    ordered = tuple(
        merged[task.task_id] for task in expected if task.task_id in merged
    )
    merged_ids = {item.task_id for item in ordered}
    missing = tuple(task.task_id for task in expected if task.task_id not in merged)
    invalid_ids = tuple(
        sorted(set(incoming.invalid_ids).union(cross_batch_invalid) - merged_ids)
    )
    duplicate_ids = tuple(
        task_id for task_id in incoming.duplicate_ids if task_id not in merged_ids
    )
    status = (
        "AI 已完成"
        if not missing and not duplicate_ids and not invalid_ids
        else "AI 未完成"
    )
    return StructuredAIValidation(
        ordered,
        missing,
        duplicate_ids,
        invalid_ids,
        status,
        tuple(sorted(renamed)),
    )


def explain_structured_ai_failure(
    task: AITask,
    payload: Mapping[str, object],
    valid_item_ids: set[str],
) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []

    def add(side: str, source: str, field_name: str, reason: str, action: str) -> None:
        issues.append({"side": side, "source": source, "field": field_name, "reason": reason, "action": action})

    forbidden = sorted(_AI_FORBIDDEN_FIELDS.intersection(payload))
    if forbidden:
        add("top", "整体", "、".join(forbidden), "包含禁止模型自报的字段", "删除分数、金额、动作、重要性等由程序计算的字段")
        return issues
    required = {
        "task_id", "component_id", "summary", "account_path", "sources_independent",
        "business_conflict", "direction_status", "reason", "alternative_item_ids",
        "note_ids", "review_round", "reviewer_id", "model_id", "reviewed_at",
        "prior_result_difference",
    }
    missing_fields = sorted(required - set(payload))
    if missing_fields:
        add("top", "整体", "、".join(missing_fields), "缺少必填字段", "按任务字段契约补齐缺失字段后重发")
    if "component_id" in payload and payload.get("component_id") != task.component_id:
        add("top", "整体", "component_id", "业务组成编号与任务不一致", f"改为当前任务的component_id={task.component_id}")

    def inspect_source(key: str, side: str, label: str, allowed: set[str]) -> None:
        raw = payload.get(key)
        if not isinstance(raw, Mapping):
            add(side, label, key, f"{label}内容不是对象", f"将{key}改为该来源的复核对象")
            return
        side_forbidden = sorted(_AI_FORBIDDEN_FIELDS.intersection(raw))
        if side_forbidden:
            add(side, label, "、".join(side_forbidden), f"{label}包含禁止自报字段", "删除项目分数、金额或动作字段")
            return
        source_required = {"quality", "basis_text", "classification_facts", "conflict"}
        missing_source = sorted(source_required - set(raw))
        if missing_source or not {"candidate_item_id", "candidate_item_ids"}.intersection(raw):
            add(side, label, key, f"{label}缺少字段：{'、'.join(missing_source or ['candidate_item_id'])}", f"补齐{label}的候选、质量、依据、事实和冲突标记")
            return
        quality = _quality_from_payload(raw.get("quality"))
        basis = raw.get("basis_text")
        facts = raw.get("classification_facts")
        candidate = raw.get("candidate_item_id")
        raw_candidates = raw.get("candidate_item_ids", ())
        if (
            quality is None or not isinstance(candidate, str)
            or not isinstance(raw_candidates, (list, tuple))
            or not all(isinstance(v, str) for v in raw_candidates)
            or not isinstance(basis, str)
            or not isinstance(facts, list)
            or not isinstance(raw.get("conflict"), bool)
        ):
            add(side, label, key, f"{label}字段类型或quality取值非法（quality限invalid/weak/medium/strong）", f"按{label}字段类型重填，quality用英文枚举值")
            return
        candidates = tuple(dict.fromkeys(tuple(raw_candidates) or ((candidate,) if candidate else ())))
        if quality is EvidenceQuality.INVALID:
            if candidates or basis or facts:
                add(side, label, key, f"{label}质量为invalid但携带了候选、依据或事实", f"确无依据时清空candidate_item_id/candidate_item_ids/basis_text/classification_facts；有据时改quality为非invalid并补正")
            return
        if not allowed:
            add(side, label, "candidate_item_ids", f"{label}任务开放候选为空集合，不能形成非invalid项目候选", f"如该侧确无依据请将quality填invalid并留空候选；否则核对任务候选配置")
        if not candidates:
            add(side, label, "candidate_item_ids", f"{label}候选集合为空但质量不是invalid", f"从{label}允许候选（{'、'.join(sorted(allowed))}）中选择；确无依据则quality填invalid并清空候选、依据和事实")
        else:
            bad_leaf = [c for c in candidates if c not in valid_item_ids]
            out_scope = [c for c in candidates if c not in allowed]
            if bad_leaf:
                add(side, label, "candidate_item_ids", f"{label}候选项目编号越界或不存在：{'、'.join(bad_leaf)}", f"只填标准正表末级项目且属于{label}允许候选")
            if out_scope:
                add(side, label, "candidate_item_ids", f"{label}候选超出该侧允许候选范围：{'、'.join(out_scope)}（允许：{'、'.join(sorted(allowed))}）", f"仅保留{label}允许范围内的候选项目")
            if len(candidates) > 1 and quality is not EvidenceQuality.WEAK:
                add(side, label, "quality", f"{label}返回多个候选时质量必须是weak", "多候选时quality改为weak，或收敛为唯一候选")
        if not basis.strip() or basis.strip() not in task.context:
            add(side, label, "basis_text", f"{label}依据原文未在任务context中出现或为空", f"从任务context中摘录与{label}对应的连续原文作为basis_text")
        if not facts or any(not str(f).strip() for f in facts):
            add(side, label, "classification_facts", f"{label}事实清单为空或含空白事实", f"填写{label}可核查的具体事实；若确无依据改用quality=invalid并留空事实")
        elif basis.strip() and not _substantive_facts([str(f) for f in facts], basis, candidates, open_source=key in task.open_candidate_sources):
            add(side, label, "classification_facts", f"{label}事实仅为项目编号、分数、方向标签、照抄依据或与依据无关的空泛句子，不能证明业务分类", f"按{label}原文改写为 维度:具体业务内容 或与原文有实质重合的业务片段；确无依据则quality填invalid并留空事实")

    task_direction = _task_cash_direction(task)
    item_directions = _leaf_item_directions()
    suggested_pool = {
        item_id
        for item_id in valid_item_ids
        if _candidates_match_direction((item_id,), task_direction, item_directions)
    }
    original_pool = set(task.candidate_item_ids or (task.system_item_id,))
    for side_ids in (task.summary_candidate_item_ids, task.account_path_candidate_item_ids):
        if side_ids:
            original_pool.update(side_ids)
    suggested_pool.update(item_id for item_id in original_pool if item_id in valid_item_ids)
    inspect_source("summary", "summary", "摘要侧", suggested_pool)
    inspect_source("account_path", "account_path", "科目路径侧", suggested_pool)
    if payload.get("direction_status") not in {"compatible", "incompatible"}:
        add("top", "整体", "direction_status", "方向状态取值非法", "direction_status填compatible或incompatible")
    expected_round = (
        "A" if "；独立复核A：" in task.context
        else "B" if "；独立复核B：" in task.context
        else "C" if "；独立复核C：" in task.context
        else "single"
    )
    if payload.get("review_round") != expected_round:
        add("top", "整体", "review_round", f"复核轮次应为{expected_round}而非{payload.get('review_round')}", f"将review_round改为{expected_round}且不要跨轮混答")
    summary = _parse_source_review(payload.get("summary"), task, valid_item_ids, EvidenceSource.SUMMARY)
    account = _parse_source_review(payload.get("account_path"), task, valid_item_ids, EvidenceSource.ACCOUNT_PATH)
    if summary is not None and account is not None:
        summary_sub = set(_substantive_facts(summary.classification_facts, summary.basis_text, summary.candidate_item_ids, open_source="summary" in task.open_candidate_sources))
        account_sub = set(_substantive_facts(account.classification_facts, account.basis_text, account.candidate_item_ids, open_source="account_path" in task.open_candidate_sources))
        if payload.get("sources_independent") is True and (
            summary.quality is EvidenceQuality.INVALID
            or account.quality is EvidenceQuality.INVALID
            or not summary_sub
            or not account_sub
            or summary_sub == account_sub
        ):
            add("top", "两侧交叉", "sources_independent", "声明独立但存在无效证据、无实质事实或去标签后两侧实质内容相同", "补充两侧各自不同的实质事实或改为sources_independent=false；无效证据不要声明独立")
        if summary.candidate_item_ids and account.candidate_item_ids and not set(summary.candidate_item_ids).intersection(account.candidate_item_ids) and not (summary.conflict or account.conflict or payload.get("business_conflict") is True):
            add("top", "两侧交叉", "business_conflict", "两侧候选无交集但未标记冲突", "核实候选差异；确属冲突则将对应conflict或business_conflict如实标记")
    if not issues:
        add("top", "整体", "reviewed_at", "结构字段未全部通过（检查reviewed_at时区、note_ids、alternative_item_ids或理由长度）", "核对reviewed_at带时区ISO格式、note_ids在任务中出现、alternative_item_ids不越界")
    return issues


def _with_verified_account_path(
    result: StructuredAIResult,
    evidence: RuleScore,
    initial_conflict: bool,
) -> StructuredAIResult:
    """按同一个路径来源复核，保留已从序时账核实的业务事实。"""
    path = result.account_path
    if not path.candidate_item_ids and not result.summary.candidate_item_ids:
        # 单凭程序的追查结果不能把未表态的 AI 当作同意改列。
        return replace(result, business_conflict=result.business_conflict or initial_conflict)
    candidates = tuple(dict.fromkeys((*path.candidate_item_ids, evidence.item_id)))
    conflict = initial_conflict or path.conflict or len(candidates) > 1
    quality = EvidenceQuality(evidence.account_part)
    if len(candidates) == 1 and path.quality >= quality:
        return replace(result, business_conflict=result.business_conflict or conflict)
    verified_path = AISourceReview(
        evidence.item_id if len(candidates) == 1 else "",
        quality if len(candidates) == 1 else EvidenceQuality.WEAK,
        "、".join(filter(None, (path.basis_text, *evidence.account_hits))),
        tuple(dict.fromkeys((*path.classification_facts, *evidence.account_facts))),
        conflict,
        candidates,
    )
    return replace(
        result,
        account_path=verified_path,
        sources_independent=False,
        business_conflict=result.business_conflict or conflict,
    )


def _effective_source_quality(
    quality: EvidenceQuality,
    basis: str,
    source: EvidenceSource,
    open_sources: tuple[str, ...],
) -> EvidenceQuality:
    if _normalized_basis_text(basis) in _WEAK_BASIS_TERMS and quality > EvidenceQuality.WEAK:
        return EvidenceQuality.WEAK
    return quality


def recalculate_ai_evidence(result: StructuredAIResult, *, strict_open: bool = False):
    summary_facts = _substantive_facts(
        result.summary.classification_facts,
        result.summary.basis_text,
        result.summary.candidate_item_ids,
        open_source=EvidenceSource.SUMMARY.value in result.open_candidate_sources,
        strict_open=strict_open,
    )
    account_facts = _substantive_facts(
        result.account_path.classification_facts,
        result.account_path.basis_text,
        result.account_path.candidate_item_ids,
        open_source=EvidenceSource.ACCOUNT_PATH.value in result.open_candidate_sources,
        strict_open=strict_open,
    )
    summary_quality = _effective_source_quality(
        result.summary.quality,
        result.summary.basis_text,
        EvidenceSource.SUMMARY,
        result.open_candidate_sources,
    )
    account_quality = _effective_source_quality(
        result.account_path.quality,
        result.account_path.basis_text,
        EvidenceSource.ACCOUNT_PATH,
        result.open_candidate_sources,
    )
    summary = EvidenceSourceAssessment(
        EvidenceSource.SUMMARY,
        result.summary.candidate_item_id if summary_facts else "",
        summary_quality if summary_facts else EvidenceQuality.INVALID,
        result.summary.basis_text if summary_facts else "",
        summary_facts,
        result.summary.candidate_item_ids if summary_facts else (),
    )
    account_path = EvidenceSourceAssessment(
        EvidenceSource.ACCOUNT_PATH,
        result.account_path.candidate_item_id if account_facts else "",
        account_quality if account_facts else EvidenceQuality.INVALID,
        result.account_path.basis_text if account_facts else "",
        account_facts,
        result.account_path.candidate_item_ids if account_facts else (),
    )
    return combine_source_assessments(
        summary,
        account_path,
        sources_independent=result.sources_independent,
    )


def _review_policy(
    decision: ClassificationDecision,
    materiality: MaterialityLevel,
    has_valid_original: bool,
) -> str:
    if decision.ai_review_policy:
        return decision.ai_review_policy
    if decision.decision_action == DecisionAction.AI_DOUBLE_FOLLOWUP_REVIEW.value:
        return "valid_original_retention"
    if decision.decision_action == DecisionAction.AI_THIRD_REVIEW.value:
        return "blank_low_majority"
    score = decision.evidence_score
    if has_valid_original:
        if materiality is MaterialityLevel.M2 and (score is None or score <= 50):
            return "valid_original_retention"
        return "valid_original_change"
    if score is None or score <= 50:
        return (
            "blank_low_single"
            if materiality is MaterialityLevel.M0
            else "blank_low_majority"
        )
    if score == 55:
        return (
            "blank_55_double"
            if materiality is MaterialityLevel.M2
            else "blank_55_single"
        )
    if score == 70:
        return "blank_70_single"
    return "blank_90_single"


def _apply_ai_outcome(
    decision: ClassificationDecision,
    *,
    action: DecisionAction,
    candidate_id: str,
    score: int | None,
    selected_result: StructuredAIResult | None,
    selected_assessment,
    item_names: Mapping[str, str],
    item_directions: Mapping[str, str],
    source_conflict: bool = False,
    business_conflict: bool = False,
    direction_status: str = "compatible",
    decision_source: str,
    review_policy: str,
) -> ClassificationDecision:
    if action is DecisionAction.AUTOMATIC_KEEP:
        candidate_id = decision.original_standard_item_id
    resolved = action in {
        DecisionAction.AUTOMATIC_KEEP,
        DecisionAction.AUTOMATIC_FILL,
        DecisionAction.AUTOMATIC_CHANGE,
    }
    if selected_result is None or selected_assessment is None:
        summary_quality = decision.summary_quality
        account_quality = decision.account_path_quality
        independent = False
        evidence_sources = decision.evidence_sources
        summary_candidates = decision.summary_candidate_item_ids or ()
        account_path_candidates = decision.account_path_candidate_item_ids or ()
        summary_preferred = decision.summary_preferred_item_id
        account_path_preferred = decision.account_path_preferred_item_id
    else:
        summary_open = EvidenceSource.SUMMARY.value in selected_result.open_candidate_sources
        account_open = EvidenceSource.ACCOUNT_PATH.value in selected_result.open_candidate_sources
        strict_open = review_policy == "blank_low_single"
        summary_facts = _substantive_facts(
            selected_result.summary.classification_facts,
            selected_result.summary.basis_text,
            selected_result.summary.candidate_item_ids,
            open_source=summary_open,
            strict_open=strict_open,
        )
        account_facts = _substantive_facts(
            selected_result.account_path.classification_facts,
            selected_result.account_path.basis_text,
            selected_result.account_path.candidate_item_ids,
            open_source=account_open,
            strict_open=strict_open,
        )
        summary_q = (
            _effective_source_quality(
                selected_result.summary.quality,
                selected_result.summary.basis_text,
                EvidenceSource.SUMMARY,
                selected_result.open_candidate_sources,
            )
            if summary_facts
            else EvidenceQuality.INVALID
        )
        account_q = (
            _effective_source_quality(
                selected_result.account_path.quality,
                selected_result.account_path.basis_text,
                EvidenceSource.ACCOUNT_PATH,
                selected_result.open_candidate_sources,
            )
            if account_facts
            else EvidenceQuality.INVALID
        )
        summary_quality = summary_q.value
        account_quality = account_q.value
        independent = selected_assessment.sources_independent
        summary_candidates = selected_result.summary.candidate_item_ids if summary_facts else ()
        account_path_candidates = selected_result.account_path.candidate_item_ids if account_facts else ()
        summary_preferred = selected_result.summary.candidate_item_id if summary_facts else ""
        account_path_preferred = selected_result.account_path.candidate_item_id if account_facts else ""
        evidence_sources = tuple(
            source.value
            for source, quality in (
                (EvidenceSource.SUMMARY, summary_q),
                (EvidenceSource.ACCOUNT_PATH, account_q),
            )
            if quality is not EvidenceQuality.INVALID
        )
    evidence_level = (
        "invalid"
        if score in {None, 0}
        else "strong"
        if score >= 70
        else "medium"
        if score >= 45
        else "weak"
    )
    original_state = OriginalItemState(decision.original_item_state)
    if action is DecisionAction.AUTOMATIC_KEEP:
        original_state = OriginalItemState.AGREES
    elif candidate_id and decision.original_standard_item_id:
        original_state = (
            OriginalItemState.AGREES
            if candidate_id == decision.original_standard_item_id
            else OriginalItemState.CONFLICTS
        )
    return replace(
        decision,
        system_item_id=candidate_id,
        system_item_name=item_names.get(candidate_id, decision.system_item_name),
        normal_direction=item_directions.get(candidate_id, decision.normal_direction),
        reason=(
            f"{decision.reason}；AI仅重新解释原始摘要和完整路径；"
            f"系统重算证据分数为{'无可用分数' if score is None else score}；"
            f"后续动作：{action.value}"
        ),
        evidence_level=evidence_level,
        resolved=resolved,
        decision_source=decision_source,
        evidence_score=score,
        evidence_sources=evidence_sources,
        candidate_item_ids=tuple(
            dict.fromkeys((*summary_candidates, *account_path_candidates))
        ),
        summary_candidate_item_ids=summary_candidates,
        account_path_candidate_item_ids=account_path_candidates,
        summary_preferred_item_id=summary_preferred,
        account_path_preferred_item_id=account_path_preferred,
        summary_quality=summary_quality,
        account_path_quality=account_quality,
        sources_independent=independent,
        source_conflict=source_conflict,
        business_conflict=business_conflict,
        direction_status=direction_status,
        decision_action=action.value,
        decision_rule_id=f"POLICY-AI-OUTCOME:{review_policy}:{action.value}",
        ai_review_policy=review_policy,
        original_item_state=original_state.value,
        candidate_status="available" if candidate_id else decision.candidate_status,
    )


def resolve_structured_ai_results(
    decisions: Sequence[ClassificationDecision],
    tasks: Sequence[AITask],
    results: Sequence[StructuredAIResult],
    item_names: Mapping[str, str],
    item_directions: Mapping[str, str],
    *,
    failed_task_ids: set[str] | frozenset[str] = frozenset(),
    automatic_change_threshold: int = DEFAULT_AUTOMATIC_CHANGE_SCORE,
    verified_account_paths: Mapping[str, RuleScore] | None = None,
) -> tuple[ClassificationDecision, ...]:
    """把AI对两个原始来源的解释交回系统，按既定门槛形成唯一后续动作。"""
    automatic_change_threshold = validate_automatic_change_threshold(
        automatic_change_threshold
    )
    tasks_by_component: dict[str, list[AITask]] = {}
    for task in tasks:
        tasks_by_component.setdefault(task.component_id, []).append(task)
    result_by_task = {result.task_id: result for result in results}
    routed: list[ClassificationDecision] = []
    ai_actions = {
        DecisionAction.AI_REVIEW.value,
        DecisionAction.DOUBLE_AI_REVIEW.value,
        DecisionAction.AI_DOUBLE_FOLLOWUP_REVIEW.value,
        DecisionAction.AI_THIRD_REVIEW.value,
    }
    for decision in decisions:
        if decision.decision_action not in ai_actions:
            routed.append(decision)
            continue
        component_tasks = tasks_by_component.get(decision.component_id, [])
        component_results = [
            result_by_task[task.task_id]
            for task in component_tasks
            if task.task_id in result_by_task
        ]
        action_kind = DecisionAction(decision.decision_action)
        required_count = (
            3
            if action_kind is DecisionAction.AI_THIRD_REVIEW
            else 2
            if action_kind
            in {
                DecisionAction.DOUBLE_AI_REVIEW,
                DecisionAction.AI_DOUBLE_FOLLOWUP_REVIEW,
            }
            else 1
        )
        if required_count > 1:
            slots = ("A", "B", "C") if required_count == 3 else ("A", "B")
            tagged_tasks = [
                task
                for task in component_tasks
                if any(f"独立复核{slot}" in task.context for slot in slots)
            ]
            # 优先取末尾带互盲标签的当前任务，无标签则取末尾所需任务，只按选中任务 task_id 取答案。
            component_tasks = (
                tagged_tasks[-required_count:]
                if tagged_tasks
                else component_tasks[-required_count:]
            )
            component_results = [
                result_by_task[task.task_id]
                for task in component_tasks
                if task.task_id in result_by_task
            ]
        component_failed_ids = {
            task.task_id for task in component_tasks if task.task_id in failed_task_ids
        }
        if len(component_tasks) != required_count or (
            len(component_results) + len(component_failed_ids) != required_count
        ):
            raise ValueError(f"AI复核结果不完整：{decision.component_id}")

        verified = (verified_account_paths or {}).get(decision.component_id)
        if verified is not None:
            component_results = [
                _with_verified_account_path(result, verified, decision.business_conflict)
                for result in component_results
            ]
        try:
            materiality = MaterialityLevel(decision.materiality_level)
        except ValueError as error:
            raise ValueError(
                f"AI复核决定缺少有效重要性层级：{decision.component_id}"
            ) from error
        original_state = OriginalItemState(decision.original_item_state)
        has_valid_original = bool(decision.original_standard_item_id) and original_state in {
            OriginalItemState.AGREES,
            OriginalItemState.CONFLICTS,
            OriginalItemState.PENDING_COMPARISON,
        }
        review_policy = _review_policy(decision, materiality, has_valid_original)
        assessments = [
            recalculate_ai_evidence(
                result, strict_open=review_policy == "blank_low_single"
            )
            for result in component_results
        ]
        candidate_ids = {
            assessment.candidate_item_id for assessment in assessments
        }
        # A、B的一致性看候选是否相同，不要求内部质量组合或总分相同。
        # 各行动分支随后分别检查每份结果是否达到本格最低门槛。
        review_disagreement = len(candidate_ids) != 1
        source_conflict = review_disagreement or any(
            assessment.conflict for assessment in assessments
        )
        business_conflict = any(result.business_conflict for result in component_results)
        direction_statuses = {result.direction_status for result in component_results}
        direction_status = (
            direction_statuses.pop()
            if len(direction_statuses) == 1
            else "incompatible"
        )

        usable = [
            (assessment, result)
            for assessment, result in zip(assessments, component_results)
            if assessment.score is not None and assessment.candidate_item_id
        ]
        chosen_assessment = None
        chosen_result = None
        if not source_conflict and usable:
            chosen_assessment, chosen_result = min(
                usable,
                key=lambda pair: (
                    pair[0].score,
                    pair[1].summary.quality.value,
                    pair[1].account_path.quality.value,
                    pair[1].task_id,
                ),
            )
        valid_votes = [
            (assessment, result)
            for assessment, result in zip(assessments, component_results)
            if assessment.score is not None
            and assessment.candidate_item_id
            and not assessment.conflict
            and not result.business_conflict
            and result.direction_status == "compatible"
        ]

        if action_kind is DecisionAction.AI_THIRD_REVIEW:
            vote_counts = Counter(
                assessment.candidate_item_id for assessment, _ in valid_votes
            )
            majority = next(
                (
                    candidate_id
                    for candidate_id, count in vote_counts.items()
                    if count >= 2
                ),
                "",
            )
            majority_votes = [
                pair
                for pair in valid_votes
                if pair[0].candidate_item_id == majority
            ]
            if majority_votes:
                chosen_assessment, chosen_result = min(
                    majority_votes,
                    key=lambda pair: (
                        pair[0].score,
                        pair[1].summary.quality.value,
                        pair[1].account_path.quality.value,
                        pair[1].task_id,
                    ),
                )
                next_action = DecisionAction.AUTOMATIC_FILL
                decision_source = "ai_majority_decision"
                candidate_id = majority
                score = chosen_assessment.score
            else:
                chosen_assessment = chosen_result = None
                next_action = _AI_UNRESOLVED_ACTION
                decision_source = "ai_review_pending_human"
                candidate_id = decision.system_item_id
                score = None
            routed.append(
                _apply_ai_outcome(
                    decision,
                    action=next_action,
                    candidate_id=candidate_id,
                    score=score,
                    selected_result=chosen_result,
                    selected_assessment=chosen_assessment,
                    item_names=item_names,
                    item_directions=item_directions,
                    source_conflict=not bool(majority_votes),
                    decision_source=decision_source,
                    review_policy=review_policy,
                )
            )
            continue

        if (
            action_kind is DecisionAction.DOUBLE_AI_REVIEW
            and review_policy == "individual_tax_service"
        ):
            same_candidate = bool(valid_votes) and len(valid_votes) == 2 and len(
                {assessment.candidate_item_id for assessment, _ in valid_votes}
            ) == 1
            chosen_assessment = chosen_result = None
            if same_candidate:
                chosen_assessment, chosen_result = min(
                    valid_votes,
                    key=lambda pair: (
                        pair[0].score,
                        pair[1].summary.quality.value,
                        pair[1].account_path.quality.value,
                        pair[1].task_id,
                    ),
                )
            if not same_candidate:
                next_action = _AI_UNRESOLVED_ACTION
                candidate_id = decision.system_item_id
                score = None
                decision_source = "ai_review_pending_human"
            elif has_valid_original:
                can_change = bool(
                    chosen_assessment is not None
                    and chosen_assessment.candidate_item_id
                    != decision.original_standard_item_id
                    and all(
                        assessment.score is not None
                        and score_meets_change_threshold(
                            assessment.score,
                            automatic_change_threshold,
                            result.summary.quality.value,
                            result.account_path.quality.value,
                        )
                        for assessment, result in valid_votes
                    )
                )
                next_action = (
                    DecisionAction.AUTOMATIC_CHANGE
                    if can_change
                    else DecisionAction.AUTOMATIC_KEEP
                )
                candidate_id = (
                    chosen_assessment.candidate_item_id
                    if can_change and chosen_assessment is not None
                    else decision.original_standard_item_id
                )
                score = chosen_assessment.score if chosen_assessment else None
                decision_source = (
                    "ai_blind_consensus_decision"
                    if can_change
                    else "ai_reviewed_original_kept"
                )
            else:
                next_action = DecisionAction.AUTOMATIC_FILL
                candidate_id = chosen_assessment.candidate_item_id
                score = chosen_assessment.score
                decision_source = "ai_blind_consensus_decision"
            routed.append(
                _apply_ai_outcome(
                    decision,
                    action=next_action,
                    candidate_id=candidate_id,
                    score=score,
                    selected_result=chosen_result,
                    selected_assessment=chosen_assessment,
                    item_names=item_names,
                    item_directions=item_directions,
                    source_conflict=not same_candidate,
                    decision_source=decision_source,
                    review_policy=review_policy,
                )
            )
            continue

        if review_policy in {"direction_compatibility", "reversal_one_time"} and action_kind in {
            DecisionAction.AI_REVIEW,
            DecisionAction.DOUBLE_AI_REVIEW,
        }:
            required_votes = (
                2 if action_kind is DecisionAction.DOUBLE_AI_REVIEW else 1
            )
            same_candidate = bool(valid_votes) and len(valid_votes) == required_votes and len(
                {assessment.candidate_item_id for assessment, _ in valid_votes}
            ) == 1
            chosen_assessment = chosen_result = None
            if same_candidate:
                chosen_assessment, chosen_result = min(
                    valid_votes,
                    key=lambda pair: (
                        pair[0].score,
                        pair[1].summary.quality.value,
                        pair[1].account_path.quality.value,
                        pair[1].task_id,
                    ),
                )
            if not same_candidate:
                next_action = _AI_UNRESOLVED_ACTION
                candidate_id = decision.system_item_id
                score = None
                decision_source = "ai_review_pending_human"
            elif not has_valid_original:
                next_action = DecisionAction.AUTOMATIC_FILL
                candidate_id = chosen_assessment.candidate_item_id
                score = chosen_assessment.score
                decision_source = "ai_reviewed_system_decision"
            elif chosen_assessment.candidate_item_id == decision.original_standard_item_id:
                next_action = DecisionAction.AUTOMATIC_KEEP
                candidate_id = decision.original_standard_item_id
                score = chosen_assessment.score
                decision_source = "ai_reviewed_original_kept"
            else:
                can_change = all(
                    assessment.score is not None
                    and score_meets_change_threshold(
                        assessment.score,
                        automatic_change_threshold,
                        result.summary.quality.value,
                        result.account_path.quality.value,
                    )
                    for assessment, result in valid_votes
                )
                next_action = (
                    DecisionAction.AUTOMATIC_CHANGE
                    if can_change
                    else _AI_UNRESOLVED_ACTION
                )
                candidate_id = (
                    chosen_assessment.candidate_item_id
                    if can_change
                    else decision.system_item_id
                )
                score = chosen_assessment.score if can_change else None
                decision_source = (
                    "ai_reviewed_system_decision"
                    if can_change
                    else "ai_review_pending_human"
                )
            routed.append(
                _apply_ai_outcome(
                    decision,
                    action=next_action,
                    candidate_id=candidate_id,
                    score=score,
                    selected_result=chosen_result,
                    selected_assessment=chosen_assessment,
                    item_names=item_names,
                    item_directions=item_directions,
                    source_conflict=not same_candidate,
                    direction_status=(
                        chosen_result.direction_status
                        if chosen_result is not None
                        else "incompatible"
                    ),
                    decision_source=decision_source,
                    review_policy=review_policy,
                )
            )
            continue

        if action_kind in {
            DecisionAction.DOUBLE_AI_REVIEW,
            DecisionAction.AI_DOUBLE_FOLLOWUP_REVIEW,
        } and review_policy in {
            "blank_low_majority",
            "blank_55_double",
            "valid_original_retention",
            "valid_original_change",
        }:
            same_candidate = bool(valid_votes) and len(valid_votes) == 2 and len(
                {assessment.candidate_item_id for assessment, _ in valid_votes}
            ) == 1
            chosen_assessment = chosen_result = None
            if same_candidate:
                chosen_assessment, chosen_result = min(
                    valid_votes,
                    key=lambda pair: (
                        pair[0].score,
                        pair[1].summary.quality.value,
                        pair[1].account_path.quality.value,
                        pair[1].task_id,
                    ),
                )
            if review_policy == "blank_low_majority":
                if same_candidate:
                    next_action = DecisionAction.AUTOMATIC_FILL
                    candidate_id = chosen_assessment.candidate_item_id
                    score = chosen_assessment.score
                    decision_source = "ai_blind_consensus_decision"
                elif not valid_votes:
                    next_action = _AI_UNRESOLVED_ACTION
                    candidate_id = decision.system_item_id
                    score = None
                    decision_source = "ai_review_pending_human"
                else:
                    next_action = DecisionAction.AI_THIRD_REVIEW
                    candidate_id = decision.system_item_id
                    score = None
                    decision_source = "ai_review_waiting_third"
            elif review_policy == "blank_55_double":
                can_fill = bool(
                    same_candidate
                    and chosen_assessment is not None
                    and chosen_assessment.score is not None
                    and chosen_assessment.score >= 55
                )
                next_action = (
                    DecisionAction.AUTOMATIC_FILL
                    if can_fill
                    else _AI_UNRESOLVED_ACTION
                )
                candidate_id = (
                    chosen_assessment.candidate_item_id
                    if can_fill and chosen_assessment is not None
                    else decision.system_item_id
                )
                score = chosen_assessment.score if can_fill else None
                decision_source = (
                    "ai_blind_consensus_decision"
                    if can_fill
                    else "ai_review_pending_human"
                )
            else:
                can_change = bool(
                    same_candidate
                    and chosen_assessment is not None
                    and all(
                        assessment.score is not None
                        and score_meets_change_threshold(
                            assessment.score,
                            automatic_change_threshold,
                            result.summary.quality.value,
                            result.account_path.quality.value,
                        )
                        for assessment, result in valid_votes
                    )
                    and chosen_assessment.candidate_item_id
                    != decision.original_standard_item_id
                )
                next_action = (
                    DecisionAction.AUTOMATIC_CHANGE
                    if can_change
                    else DecisionAction.AUTOMATIC_KEEP
                )
                candidate_id = (
                    chosen_assessment.candidate_item_id
                    if can_change and chosen_assessment is not None
                    else decision.original_standard_item_id
                )
                score = chosen_assessment.score if can_change else None
                decision_source = (
                    "ai_blind_consensus_decision"
                    if can_change
                    else "ai_reviewed_original_kept"
                )
            routed.append(
                _apply_ai_outcome(
                    decision,
                    action=next_action,
                    candidate_id=candidate_id,
                    score=score,
                    selected_result=chosen_result,
                    selected_assessment=chosen_assessment,
                    item_names=item_names,
                    item_directions=item_directions,
                    source_conflict=not same_candidate,
                    decision_source=decision_source,
                    review_policy=review_policy,
                )
            )
            continue

        if action_kind is DecisionAction.AI_REVIEW and review_policy in {
            "valid_original_retention",
            "valid_original_change",
            "blank_low_single",
            "blank_55_single",
            "blank_70_single",
            "blank_90_single",
            "blank_70_first_a",
            "blank_90_first_a",
        }:
            chosen_assessment, chosen_result = (
                valid_votes[0] if len(valid_votes) == 1 else (None, None)
            )
            if review_policy == "valid_original_retention":
                no_modification_claim = bool(
                    chosen_assessment is None
                    and not source_conflict
                    and not business_conflict
                    and direction_status == "compatible"
                )
                confirms_keep = bool(
                    no_modification_claim
                    or (
                        chosen_assessment is not None
                        and chosen_assessment.candidate_item_id
                        == decision.original_standard_item_id
                    )
                )
                next_action = (
                    DecisionAction.AUTOMATIC_KEEP
                    if confirms_keep
                    else DecisionAction.AI_DOUBLE_FOLLOWUP_REVIEW
                )
                candidate_id = (
                    decision.original_standard_item_id
                    if confirms_keep
                    else (
                        chosen_assessment.candidate_item_id
                        if chosen_assessment is not None
                        else decision.system_item_id
                    )
                )
                score = (
                    chosen_assessment.score
                    if chosen_assessment is not None
                    else None
                )
                decision_source = (
                    "ai_reviewed_original_kept"
                    if confirms_keep
                    else "ai_review_waiting_blind_double"
                )
            elif review_policy == "valid_original_change":
                can_change = bool(
                    chosen_assessment is not None
                    and chosen_assessment.score is not None
                    and score_meets_change_threshold(
                        chosen_assessment.score,
                        automatic_change_threshold,
                        (
                            chosen_result.summary.quality.value
                            if chosen_result is not None
                            else 0
                        ),
                        (
                            chosen_result.account_path.quality.value
                            if chosen_result is not None
                            else 0
                        ),
                    )
                    and chosen_assessment.candidate_item_id == decision.system_item_id
                    and chosen_assessment.candidate_item_id
                    != decision.original_standard_item_id
                )
                next_action = (
                    DecisionAction.AUTOMATIC_CHANGE
                    if can_change
                    else DecisionAction.AUTOMATIC_KEEP
                )
                candidate_id = (
                    chosen_assessment.candidate_item_id
                    if can_change and chosen_assessment is not None
                    else decision.original_standard_item_id
                )
                score = (
                    chosen_assessment.score
                    if chosen_assessment is not None
                    else None
                )
                decision_source = (
                    "ai_reviewed_system_decision"
                    if can_change
                    else "ai_reviewed_original_kept"
                )
            else:
                minimum = _BLANK_SINGLE_MINIMUM_SCORES[review_policy]
                can_fill = bool(
                    chosen_assessment is not None
                    and chosen_assessment.score is not None
                    and chosen_assessment.score >= minimum
                )
                if can_fill:
                    next_action = DecisionAction.AUTOMATIC_FILL
                    candidate_id = chosen_assessment.candidate_item_id
                    score = chosen_assessment.score
                    decision_source = "ai_reviewed_system_decision"
                elif review_policy in {"blank_70_first_a", "blank_90_first_a"}:
                    next_action = DecisionAction.DOUBLE_AI_REVIEW
                    candidate_id = decision.system_item_id
                    score = None
                    decision_source = "ai_review_waiting_blind_double"
                    review_policy = "blank_low_majority"
                elif (
                    review_policy not in {"blank_low_single", "blank_55_single"}
                    and materiality in {MaterialityLevel.M1, MaterialityLevel.M2}
                ):
                    next_action = DecisionAction.DOUBLE_AI_REVIEW
                    candidate_id = decision.system_item_id
                    score = None
                    decision_source = "ai_review_waiting_blind_double"
                    review_policy = "blank_low_majority"
                else:
                    next_action = _AI_UNRESOLVED_ACTION
                    candidate_id = decision.system_item_id
                    score = None
                    decision_source = "ai_review_pending_human"
            routed.append(
                _apply_ai_outcome(
                    decision,
                    action=next_action,
                    candidate_id=candidate_id,
                    score=score,
                    selected_result=chosen_result,
                    selected_assessment=chosen_assessment,
                    item_names=item_names,
                    item_directions=item_directions,
                    source_conflict=chosen_assessment is None,
                    decision_source=decision_source,
                    review_policy=review_policy,
                )
            )
            continue

        raise RuntimeError(
            "分类AI动作没有命中正式行动表："
            f"{decision.component_id}（{action_kind.value}，{review_policy}）"
        )
    return tuple(routed)


def write_ai_tasks_jsonl(
    path: Path,
    tasks: Sequence[AITask],
    *,
    run_id: str = "",
    batch_id: str = "",
) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8-sig", newline="\n") as output:
        for task in tasks:
            payload = asdict(task)
            payload["review_round"] = (
                "A" if "；独立复核A：" in task.context
                else "B" if "；独立复核B：" in task.context
                else "C" if "；独立复核C：" in task.context
                else "single"
            )
            for field in (
                "original_item",
                "system_item_id",
                "rule_evidence",
                "candidate_item_ids",
                "summary_candidate_item_ids",
                "account_path_candidate_item_ids",
                "cash_direction",
                "open_candidate_sources",
            ):
                payload.pop(field, None)
            payload["填写说明"] = build_ai_review_instructions(task)
            if run_id:
                payload["run_id"] = run_id
            if batch_id:
                payload["batch_id"] = batch_id
            output.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
