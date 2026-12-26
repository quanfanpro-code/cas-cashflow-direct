# -*- coding: utf-8 -*-
"""普通往来付款的账内追查。

只使用本次输入的序时账查找此前的欠款凭证：摘要明确引用账内凭证号、
往来对象和科目一致、欠款在前付款在后、金额可守恒且历史业务性质唯一时，
才认定明确关联，并把历史用途补足到完整对方科目路径侧证据；
其余情况一律保留线索，不按供应商、日期或金额猜配，也不产生改列证据。
口径依据 docs/superpowers/specs/2026-12-09-往来款归类与账内追查-design.md。
"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date

from cashflow_direct.account_dictionary import AccountDictionary, score_dictionary_hits
from cashflow_direct.evidence import SOURCE_ACCOUNT_PATH, RuleScore, split_account_levels
from cashflow_direct.models import CashflowComponent, ClassificationDecision, NormalizedEntry

# 摘要语义规则中通用往来款对应的普通结算含义（可识别、不参与候选）。
_GENERIC_SETTLEMENT_TEXT = "往来款"

# 历史凭证里识别现金腿的一级科目前缀，避免把现金行误当业务性质。
_CASH_ACCOUNT_PREFIXES = ("库存现金", "银行存款", "其他货币资金")

# 摘要中明确引用账内凭证号的写法，如“对应记5”“（凭证-12）”；后跟月、日、年的数字不是凭证号。
_VOUCHER_REFERENCE_RE = re.compile(
    r"(?<!登)(?:凭证|记)\s*[-－—]?\s*(\d{1,6})(?!\d|\s*[月日年笔元万])"
)
_VOUCHER_NUMBER_RE = re.compile(r"(?:记\s*[-－—]?\s*)?(\d{1,6})(?:号(?:凭证)?)?")

# 常见日期写法，用于确认欠款在前、付款在后。
_DATE_RE = re.compile(r"\s*(\d{4})\s*[./\-年]\s*(\d{1,2})\s*[./\-月]\s*(\d{1,2})日?\s*")

# 追查证据沿用原有质量等级，且只补足对方科目路径侧，不新增来源。
_TRACE_PRIORITY = -90


@dataclass(frozen=True, slots=True)
class PayableTraceMatch:
    """明确关联的历史欠款：付款与历史凭证一一对应，可用于补足路径证据。"""

    component_id: str
    item_id: str
    quality: int
    rule_score: RuleScore


@dataclass(frozen=True, slots=True)
class PayableTraceClue:
    """未能确认关联的付款：只留线索和未定原因，不产生任何改列证据。"""

    component_id: str
    reason: str
    candidate_entry_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PayableTraceOutcome:
    matches: tuple[PayableTraceMatch, ...]
    clues: tuple[PayableTraceClue, ...]
    records: tuple[dict[str, object], ...]


def _date_key(text: str) -> date | None:
    match = _DATE_RE.fullmatch(text or "")
    if not match:
        return None
    try:
        return date(*(int(value) for value in match.groups()))
    except ValueError:
        return None


def _referenced_voucher_no(summary: str) -> str:
    matches = tuple(dict.fromkeys(_VOUCHER_REFERENCE_RE.findall(summary or "")))
    return matches[0] if len(matches) == 1 else ""


def _voucher_number(text: str) -> int | None:
    match = _VOUCHER_NUMBER_RE.fullmatch((text or "").strip())
    return int(match.group(1)) if match else None


def _account_location(entry: NormalizedEntry) -> tuple[str, str, str]:
    return entry.source.file_id, entry.source.sheet_name, entry.account_name.strip()


def _has_business_conflict(decision: ClassificationDecision) -> bool:
    return (
        decision.original_item_state == "conflicts"
        or decision.source_conflict
        or decision.business_conflict
    )


def _is_cash_account(account_name: str) -> bool:
    return str(account_name or "").strip().startswith(_CASH_ACCOUNT_PREFIXES)


def _is_trace_target(
    component: CashflowComponent,
    decision: ClassificationDecision,
    summary_semantics: Mapping[str, object],
    performance_cent: int,
) -> bool:
    """普通往来付款才进入追查：摘要只含通用往来款，金额达标或存在明确矛盾。"""
    if component.cash_delta_cent >= 0:
        return False
    result = summary_semantics.get(component.summary)
    if result is None or getattr(result, "status", "") not in {"rule_complete", "agent_complete"}:
        return False
    object_values = {
        (
            getattr(span, "value", "")
            or (
                "generic_settlement"
                if span.text == _GENERIC_SETTLEMENT_TEXT
                else span.text
            )
        )
        for span in getattr(result, "spans", ())
        if span.slot == "business_object"
    }
    if object_values != {"generic_settlement"}:
        # 摘要含具体业务实质的往来表述按原有具体语义处理，不扩大追查范围。
        return False
    reached = abs(component.cash_delta_cent) >= performance_cent
    return reached or _has_business_conflict(decision)


def _trigger_reason(component, decision, performance_cent: int) -> str:
    reasons = []
    if abs(component.cash_delta_cent) >= performance_cent:
        reasons.append("达到实际执行重要性")
    if _has_business_conflict(decision):
        reasons.append("存在明确业务矛盾")
    return "、".join(reasons)


def _empty_record(component, trigger: str, reference: str) -> dict[str, object]:
    return {
        "付款业务": component.component_id,
        "付款凭证号": component.voucher_no,
        "付款日期": component.voucher_date,
        "付款摘要": component.summary,
        "对方科目": "、".join(component.counterpart_accounts),
        "付款金额分": abs(component.cash_delta_cent),
        "触发原因": trigger,
        "结论": "保留线索",
        "引用凭证号": reference,
        "历史凭证号": "",
        "历史凭证日期": "",
        "历史凭证摘要": "",
        "历史科目": "",
        "历史贷方金额分": "",
        "历史行定位": "",
        "历史来源文件": "",
        "历史来源工作表": "",
        "历史来源行": "",
        "历史业务项目": "",
        "历史业务名称": "",
        "历史证据质量": "",
        "候选欠款行": (),
        "未定原因": "",
    }


def _debit_nature_accounts(
    history: NormalizedEntry,
    entries_by_voucher: Mapping[str, Sequence[NormalizedEntry]],
    payment_counterparts: frozenset[str],
) -> tuple[str, ...]:
    voucher_entries = entries_by_voucher.get(history.voucher_key, ())
    # 只有一笔贷方欠款，且整个历史凭证的借方用途明确，才把用途归给该欠款。
    if [row.entry_id for row in voucher_entries if row.credit_cent > 0] != [history.entry_id]:
        return ()
    debit_rows = [row for row in voucher_entries if row.debit_cent > 0]
    if (
        sum(row.debit_cent for row in debit_rows) != history.credit_cent
        or any(
            _is_cash_account(row.account_name)
            or row.account_name.strip() in payment_counterparts
            for row in debit_rows
        )
    ):
        return ()
    return tuple(
        dict.fromkeys(
            row.account_name.strip()
            for row in debit_rows
            if not (row.account_name.startswith("应交税费") and "进项税" in row.account_name)
        )
    )


def _history_business_nature(
    history: NormalizedEntry,
    entries_by_voucher: Mapping[str, Sequence[NormalizedEntry]],
    payment_counterparts: frozenset[str],
    dictionary: AccountDictionary,
) -> tuple[str, int, RuleScore | None]:
    """用现有科目语义词典读历史凭证借方业务，必须唯一才能作为明确关联。"""
    nature_accounts = _debit_nature_accounts(history, entries_by_voucher, payment_counterparts)
    if not nature_accounts:
        return "", 0, None
    synthetic = CashflowComponent(
        component_id=f"HIST-{history.entry_id}",
        voucher_key=history.voucher_key,
        summary=history.summary,
        cash_delta_cent=-history.credit_cent,
    )
    basis_scores = []
    for account in nature_accounts:
        hits = score_dictionary_hits(replace(synthetic, counterpart_accounts=(account,)), dictionary)
        if not hits:
            return "", 0, None
        basis_scores.extend(hits)
    item_ids = {
        candidate
        for score in basis_scores
        for candidate in (score.candidate_item_ids or ((score.item_id,) if score.item_id else ()))
    }
    if len(item_ids) != 1:
        return "", 0, None
    best = min(basis_scores, key=lambda score: (score.account_part, score.rule_id))
    return next(iter(item_ids)), best.account_part, best


def _remaining_balance(
    history: NormalizedEntry,
    payment: NormalizedEntry,
    debits: Sequence[NormalizedEntry],
    dates: Mapping[str, date | None],
) -> int:
    history_date = dates[history.entry_id]
    payment_date = dates[payment.entry_id]
    assert history_date and payment_date
    # 账中其他可能冲减该欠款的借方都占用其额度。包括未触发追查的小额付款；
    # 当天先后或日期不明时也先保留额度，避免重复确认。
    reserved = sum(
        row.debit_cent for row in debits
        if row.voucher_key not in {history.voucher_key, payment.voucher_key}
        and (dates[row.entry_id] is None or history_date <= dates[row.entry_id] <= payment_date)
    )
    return history.credit_cent - reserved


def _trace_entry_indexes(entries: Sequence[NormalizedEntry]):
    entries_by_voucher: dict[str, list[NormalizedEntry]] = {}
    credits_by_account: dict[tuple[str, str, str], list[NormalizedEntry]] = {}
    debits_by_account: dict[tuple[str, str, str], list[NormalizedEntry]] = {}
    locations_by_reference: dict[int, set[tuple[str, str, str]]] = {}
    dates = {entry.entry_id: _date_key(entry.voucher_date) for entry in entries}
    for entry in entries:
        entries_by_voucher.setdefault(entry.voucher_key, []).append(entry)
        if entry.credit_cent > 0 and entry.account_name.strip():
            location = _account_location(entry)
            credits_by_account.setdefault(location, []).append(entry)
            number = _voucher_number(entry.voucher_no)
            if number is not None:
                locations_by_reference.setdefault(number, set()).add(location)
        if entry.debit_cent > 0 and entry.account_name.strip():
            debits_by_account.setdefault(_account_location(entry), []).append(entry)
    return entries_by_voucher, credits_by_account, debits_by_account, locations_by_reference, dates


def _locate_candidate_history(
    component: CashflowComponent,
    entries_by_voucher: Mapping[str, Sequence[NormalizedEntry]],
    credits_by_account: Mapping[tuple[str, str, str], Sequence[NormalizedEntry]],
    debits_by_account: Mapping[tuple[str, str, str], Sequence[NormalizedEntry]],
    locations_by_reference: Mapping[int, set[tuple[str, str, str]]],
    dates: Mapping[str, date | None],
):
    """沿用原方向、凭证引用、唯一性、先后顺序与余额守恒条件定位唯一历史欠款行。"""
    reference = _referenced_voucher_no(component.summary)
    payment_counterparts = frozenset(account.strip() for account in component.counterpart_accounts)
    payment_rows = [
        row for row in entries_by_voucher.get(component.voucher_key, ())
        if row.debit_cent > 0 and row.account_name.strip() in payment_counterparts
    ]
    amount = abs(component.cash_delta_cent)
    payment = payment_rows[0] if (
        len(payment_counterparts) == 1
        and len(payment_rows) == 1
        and payment_rows[0].debit_cent == amount
        and len(split_account_levels(payment_rows[0].account_name)) > 1
    ) else None
    location = _account_location(payment) if payment else None
    payment_date = _date_key(component.voucher_date)
    number = _voucher_number(reference)
    candidates = [
        entry for entry in credits_by_account.get(location, ())
        if entry.voucher_key != component.voucher_key
        and (number is None or _voucher_number(entry.voucher_no) == number)
        and (payment_date is None or dates[entry.entry_id] is None or dates[entry.entry_id] <= payment_date)
    ]
    if payment is None:
        reason = "付款凭证不能唯一定位到同一往来明细及其借方金额"
    elif number is None:
        reason = "摘要未引用唯一账内凭证号，同供应商、日期相近和等额只作线索，不用于归属"
    elif not candidates:
        other_locations = locations_by_reference.get(number, set())
        reason = (
            "引用凭证位于其他来源文件或工作表，来源范围不同，不能确认同一序时账内的关联"
            if any(key[:2] != location[:2] and key[2] == location[2] for key in other_locations)
            else "引用的凭证号在本次序时账中未构成同一往来科目的欠款记录"
        )
    elif len(candidates) > 1:
        reason = "候选欠款不唯一，等额与日期相近不用于归属"
    elif (
        payment_date is None
        or dates[candidates[0].entry_id] is None
        or dates[candidates[0].entry_id] >= payment_date
    ):
        reason = "无法确认欠款在前、付款在后的先后顺序"
    elif _remaining_balance(candidates[0], payment, debits_by_account.get(location, ()), dates) < amount:
        reason = "历史欠款余额可能已被其他付款或调整占用，金额无法守恒，不能重复配对"
    else:
        return candidates[0], "", reference, tuple(candidates), payment_counterparts
    return None, reason, reference, tuple(candidates), payment_counterparts


def trace_payable_payments(
    components: Sequence[CashflowComponent],
    decisions: Sequence[ClassificationDecision],
    entries: Sequence[NormalizedEntry],
    summary_semantics: Mapping[str, object],
    thresholds,
    dictionary: AccountDictionary,
    item_names: Mapping[str, str] | None = None,
) -> PayableTraceOutcome:
    """对触发了追查条件的普通往来付款，在本次输入序时账内核查历史欠款。"""
    names = item_names or {}
    performance_cent = int(thresholds.performance_cent)
    targets = [
        (component, decision)
        for component, decision in zip(components, decisions)
        if _is_trace_target(component, decision, summary_semantics, performance_cent)
    ]
    if not targets:
        return PayableTraceOutcome((), (), ())
    entries_by_voucher, credits_by_account, debits_by_account, locations_by_reference, dates = _trace_entry_indexes(entries)
    matches: list[PayableTraceMatch] = []
    clues: list[PayableTraceClue] = []
    records: list[dict[str, object]] = []

    for component, decision in targets:
        trigger = _trigger_reason(component, decision, performance_cent)
        history, reason, reference, candidates, payment_counterparts = _locate_candidate_history(
            component, entries_by_voucher, credits_by_account, debits_by_account, locations_by_reference, dates
        )
        record = _empty_record(component, trigger, reference)
        if history is None:
            clue = PayableTraceClue(component.component_id, reason, tuple(entry.entry_id for entry in candidates))
            clues.append(clue)
            record.update({"未定原因": clue.reason, "候选欠款行": clue.candidate_entry_ids})
            records.append(record)
            continue
        item_id, quality, basis = _history_business_nature(
            history, entries_by_voucher, payment_counterparts, dictionary
        )
        if item_id == "":
            clue = PayableTraceClue(
                component.component_id,
                "历史凭证借方业务性质不明，不能据此确认用途",
                (history.entry_id,),
            )
            clues.append(clue)
            record.update({"未定原因": clue.reason, "候选欠款行": clue.candidate_entry_ids})
            records.append(record)
            continue
        rule_score = RuleScore(
            rule_id=f"PAYABLE-TRACE-{component.component_id}",
            item_id=item_id,
            priority=_TRACE_PRIORITY,
            source=SOURCE_ACCOUNT_PATH,
            score=quality,
            summary_part=0,
            account_part=quality,
            direction_compatible=True,
            summary_hits=(),
            account_hits=(
                f"历史凭证{history.voucher_no}（{history.voucher_date}）{history.account_name}",
            ),
            channels=(SOURCE_ACCOUNT_PATH,),
            account_facts=(
                f"payable_trace:{history.voucher_no}|{history.voucher_date}|{history.credit_cent}",
                f"business:{item_id}",
                f"历史行:{history.entry_id}",
            ),
            business_object=basis.business_object if basis else "",
            purpose=basis.purpose if basis else "",
            candidate_item_ids=(item_id,),
        )
        matches.append(PayableTraceMatch(component.component_id, item_id, quality, rule_score))
        record.update(
            {
                "结论": "明确匹配",
                "历史凭证号": history.voucher_no,
                "历史凭证日期": history.voucher_date,
                "历史凭证摘要": history.summary,
                "历史科目": history.account_name,
                "历史贷方金额分": history.credit_cent,
                "历史行定位": history.entry_id,
                "历史来源文件": history.source.file_id,
                "历史来源工作表": history.source.sheet_name,
                "历史来源行": history.source.row_start,
                "历史业务项目": item_id,
                "历史业务名称": names.get(item_id, ""),
                "历史证据质量": quality,
            }
        )
        records.append(record)
    return PayableTraceOutcome(tuple(matches), tuple(clues), tuple(records))


def unresolved_history_debit_accounts(
    components: Sequence[CashflowComponent],
    decisions: Sequence[ClassificationDecision],
    entries: Sequence[NormalizedEntry],
    summary_semantics: Mapping[str, object],
    thresholds,
    dictionary: AccountDictionary,
) -> tuple[str, ...]:
    """只列已满足原追查条件、但借方非税路径尚无词典命中的科目完整路径。"""
    performance_cent = int(thresholds.performance_cent)
    targets = [
        (component, decision)
        for component, decision in zip(components, decisions)
        if _is_trace_target(component, decision, summary_semantics, performance_cent)
    ]
    if not targets:
        return ()
    entries_by_voucher, credits_by_account, debits_by_account, locations_by_reference, dates = _trace_entry_indexes(entries)
    missing: dict[str, None] = {}
    for component, _decision in targets:
        history, _reason, _reference, _candidates, payment_counterparts = _locate_candidate_history(
            component, entries_by_voucher, credits_by_account, debits_by_account, locations_by_reference, dates
        )
        if history is None:
            continue
        nature_accounts = _debit_nature_accounts(history, entries_by_voucher, payment_counterparts)
        if not nature_accounts:
            continue
        synthetic = CashflowComponent(
            component_id=f"HIST-{history.entry_id}",
            voucher_key=history.voucher_key,
            summary=history.summary,
            cash_delta_cent=-history.credit_cent,
        )
        for account in nature_accounts:
            if score_dictionary_hits(replace(synthetic, counterpart_accounts=(account,)), dictionary):
                continue
            missing.setdefault(account, None)
    return tuple(missing)
