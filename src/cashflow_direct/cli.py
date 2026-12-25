from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from dataclasses import asdict
from collections.abc import Sequence
from pathlib import Path

from cashflow_direct.intake import _sha256, choose_input_files
from cashflow_direct.paired_input import prepare_paired_input
from cashflow_direct.decision_policy import (
    AUTOMATIC_CHANGE_SCORE_OPTIONS,
    DEFAULT_AUTOMATIC_CHANGE_SCORE,
)
from cashflow_direct.pipeline import (
    confirm_company_notes,
    confirm_component_structure,
    confirm_manual_decisions,
    confirm_account_mapping,
    confirm_mapping,
    confirm_cash_scope,
    finalize_run,
    export_diagnostic_run,
    import_ai_results,
    import_component_structure_ai_results,
    import_dictionary_results,
    import_summary_results,
    record_ai_dispatch,
    run_classification,
    run_preflight,
    scan_accounts,
    supplement_cash_balances,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="一般企业直接法现金流量表编制与校验")
    commands = parser.add_subparsers(dest="command")
    paired = commands.add_parser("prepare-paired-input", help="把摘要式现流明细与原始序时账配对为可处理的完整分录")
    paired.add_argument("--flow", required=True, help="摘要式现流明细工作簿")
    paired.add_argument("--journal", required=True, help="含完整原始分录的序时账工作簿")
    paired.add_argument("--output", required=True, help="新生成的配对工作簿，不覆盖已有文件")
    paired.add_argument("--flow-sheet", help="现流明细工作表；可唯一识别时省略")
    paired.add_argument("--journal-sheet", help="原始序时账工作表；可唯一识别时省略")
    preflight = commands.add_parser("preflight", help="选择并登记资料")
    preflight.add_argument("--overall", required=True, help="财务报表整体重要性，单位元")
    preflight.add_argument("--performance", required=True, help="实际执行的重要性，单位元")
    preflight.add_argument("--trivial", required=True, help="明显微小错报临界值，单位元")
    preflight.add_argument("--output-parent", help="由 Skill 自动传递的输出父目录")
    preflight.add_argument("--statement-path", help="客户现有现金流量表正表文件；指定后只认该文件，识别失败即报错；未列入 --paths 时自动并入并去重，内容重复冲突会明确报错")
    preflight.add_argument("--statement-period-end", help="客户正表期间截止日 YYYY-MM-DD；正表表头没有日期时，向用户确认后传入")
    preflight.add_argument("--context-mode", choices=("1M", "128K"), default="1M", help="上下文模式；1M不走128K调度，128K预检成功自动初始化并绑定本次调度")
    preflight.add_argument("--notes", help="公司特殊规则注意事项文本文件路径（UTF-8），可选")
    preflight.add_argument(
        "--automatic-change-threshold",
        type=int,
        choices=AUTOMATIC_CHANGE_SCORE_OPTIONS,
        default=DEFAULT_AUTOMATIC_CHANGE_SCORE,
        help="系统自动修改客户原项目的最低证据分；可选45、50、55、70、90，默认并推荐70",
    )
    preflight.add_argument("--paths", nargs="+", help="直接给出输入文件路径（可多个）；给定后不弹文件选择窗口")
    for name in (
        "confirm-mapping",
        "confirm-account-mapping",
        "confirm-cash",
        "confirm-notes",
        "confirm-components",
        "import-component-ai",
        "supplement-cash",
        "scan-accounts",
        "import-dictionary",
        "import-summary",
        "classify",
        "import-ai",
        "record-ai-dispatch",
        "confirm-manual",
        "finalize",
        "export-diagnostic",
        "status",
    ):
        command = commands.add_parser(name)
        command.add_argument("--run-dir", required=True, help="由上一阶段自动传递的运行目录")
        if name == "confirm-mapping":
            command.add_argument(
                "--decisions",
                required=True,
                help='字段映射确认内联 JSON：字段填 "文件ID:工作表:角色":"列字母"（角色如 debit、credit、account_name），疑似正表/数据表填 "文件ID:statement:工作表":"use" 或 "文件ID:dataset:工作表":"ignore"；示例：{"FILE123:序时账:debit":"E","FILE123:statement:现流表":"use"}',
            )
        elif name == "confirm-account-mapping":
            command.add_argument(
                "--decisions",
                required=True,
                help='客户一级科目映射确认内联 JSON，键为原一级科目、值为标准一级科目名称；示例：{"客户自定义成本":"生产成本"}',
            )
            command.add_argument("--source", choices=("user", "model"), default="model", help="确认来源：user 用户确认，model 模型判断（默认）")
        elif name == "confirm-cash":
            command.add_argument("--decisions", required=True, help="现金范围决定 JSON")
        elif name == "confirm-notes":
            command.add_argument("--decisions", required=True, help="公司特殊规则清单 JSON 数组")
        elif name == "confirm-components":
            command.add_argument(
                "--decisions",
                required=True,
                help=(
                    "业务组成确认 JSON 对象（内联或文件路径），键为凭证；agent_plan 同级必填非空原始依据 reason。"
                    "agent_plan 含 business_groups（每组 main_entry_ids、settlement_entry_ids、cash_shares，cash_shares 元素含 entry_id、amount_cent）"
                    "和 noncash_groups（每组 entry_ids）；有候选方案改填含 plan_id 的对象；"
                    "选既有行组合填含 entry_ids 的对象，可选 basis_type 取 existing_evidence 或 independent_external"
                ),
            )
        elif name == "import-component-ai":
            command.add_argument(
                "--result-path",
                required=True,
                help="业务组成AI结果 JSONL，每行必填非空 reason；另含 task_id、voucher_key、review_round、selected_entry_ids 或 selected_plan_id、confidence、reviewer_id、model_id、reviewed_at",
            )
        elif name == "supplement-cash":
            command.add_argument("--opening", required=True, help="期初现金余额，单位元")
            command.add_argument("--closing", required=True, help="期末现金余额，单位元")
            command.add_argument("--fx", required=True, help="汇率变动影响，单位元；没有则填零")
            command.add_argument("--source-note", required=True, help="补充数据的资料来源说明")
        elif name == "import-dictionary":
            command.add_argument("--result-path", required=True, help="科目语义 AI 返回结果 JSONL")
            command.add_argument("--execution-windows", default=None, help="执行窗口记录 JSON 文件路径或 JSON 数组字符串（可选，非必需）")
            command.add_argument("--session-id", default=None, help="执行会话标识（可选，非必需；单会话可覆盖本次多条）")
        elif name == "import-summary":
            command.add_argument("--result-path", required=True, help="摘要语义 AI 返回结果 JSONL")
            command.add_argument("--execution-windows", default=None, help="执行窗口记录 JSON 文件路径或 JSON 数组字符串（可选，非必需）")
            command.add_argument("--session-id", default=None, help="执行会话标识（可选，非必需；单会话可覆盖本次多条）")
        elif name == "import-ai":
            command.add_argument(
                "--result-path",
                required=True,
                help="AI 结果 JSONL，每行必填非空 reason；另含 task_id、component_id、summary、account_path、sources_independent、business_conflict、direction_status、alternative_item_ids、note_ids、review_round、reviewer_id、model_id、reviewed_at、prior_result_difference",
            )
            command.add_argument("--run-id", default=None, help="核对本次导入所属运行编号")
            command.add_argument("--batch-id", default=None, help="核对本次导入所属当前有效批次")
            command.add_argument("--strict-rounds", action="store_true", help="严格按当前放行轮次和批次导入")
            command.add_argument("--execution-windows", default=None, help="执行窗口记录 JSON 文件路径或 JSON 数组字符串（可选，非必需）")
        elif name == "record-ai-dispatch":
            command.add_argument("--task-ids", nargs="+", required=True, help="实际派发的任务编号")
            command.add_argument("--window-id", required=True, help="实际执行窗口标识")
            command.add_argument("--batch-id", default=None, help="派发所属当前批次编号")
            command.add_argument("--session-id", default=None, help="执行会话标识")
            command.add_argument("--packet-path", default=None, help="派发的任务文件路径")
            command.add_argument("--run-id", default=None, help="运行编号")
        elif name == "confirm-manual":
            command.add_argument(
                "--decisions",
                required=True,
                help="人工决定 JSON 数组；逐项填写业务编号、项目或排除、依据和处理人",
            )
    commands.choices["status"].add_argument(
        "--full", action="store_true", help="输出完整运行状态（默认仅输出短摘要）"
    )
    commands.choices["status"].add_argument(
        "--brief", action="store_true", help="仅输出简短进度、必要异常和下一步（关键错误优先，不含长待办清单）"
    )
    return parser


def _compact_import_payload(payload: dict) -> dict:
    compact = dict(payload)
    errors = list(compact.get("errors") or ())
    if "errors" in compact or errors:
        compact["errors"] = errors[:10]
        compact["error_count"] = len(errors)
        error_task_ids = {str(e.get("task_id")) for e in errors if isinstance(e, dict) and e.get("task_id")}
        if error_task_ids:
            compact["error_task_count"] = len(error_task_ids)
        if len(errors) > 10:
            compact["errors_truncated"] = True
    missing = compact.get("missing_ids")
    if isinstance(missing, (list, tuple)):
        compact.setdefault("missing_count", len(missing))
        if len(missing) > 30:
            compact["missing_ids"] = list(missing[:30])
            compact["missing_ids_truncated"] = True
    return compact


def _short_status_summary(state: dict, run_dir: Path | None = None) -> dict:
    from cashflow_direct.pipeline import build_short_progress

    summary = {
        key: state[key]
        for key in ("run_id", "stage", "company_name", "overall_status")
        if key in state
    }
    summary.update(build_short_progress(state, run_dir))
    return summary


_PROGRESS_KEYS = (
    "business_count", "business_auto", "business_manual",
    "business_pending_ai", "business_pending_human",
    "ai_task_count", "ai_valid_count", "ai_terminal_failure_count",
    "ai_unverified_count", "ai_todo_count", "structure_todo_count", "next_step",
)

def _brief_status_summary(state: dict, run_dir: Path) -> dict:
    summary = _short_status_summary(state, run_dir)
    brief = {
        key: summary[key]
        for key in ("run_id", "stage", "overall_status", "context_mode", "structure_todo_count", "active_packet_name")
        if key in summary
    }
    stage = str(state.get("stage", ""))
    sem_section = None
    if stage == "waiting_dictionary" and isinstance(state.get("account_dictionary"), dict):
        sem_section = state["account_dictionary"]
    elif stage in {"waiting_summary_semantics", "summary_semantics_completed"} and isinstance(state.get("summary_semantics"), dict):
        sem_section = state["summary_semantics"]
    if sem_section is not None:
        total = len(sem_section.get("tasks") or ())
        missing = len(sem_section.get("missing_ids") or ())
        brief["stage_task_total"] = total
        brief["stage_received_count"] = max(0, total - missing)
        brief["stage_remaining_count"] = missing
    else:
        for key in _PROGRESS_KEYS:
            if key != "next_step" and key in summary:
                brief[key] = summary[key]
    if int(summary.get("structure_missing_count") or 0) > 0:
        brief["structure_missing_count"] = summary["structure_missing_count"]
    next_step = str(summary.get("next_step") or "")
    extra_errors: list[str] = []
    for flag_key, text_key in (("ai_batch_error", "ai_batch_error"), ("structure_tampered", "structure_integrity")):
        if not summary.get(flag_key):
            continue
        text = str(summary.get(text_key) or "")
        if flag_key == "structure_tampered":
            brief[flag_key] = True
        if text:
            brief[text_key] = text
            if text not in next_step:
                extra_errors.append(text)
    if extra_errors:
        next_step = "；".join((*extra_errors, next_step)) if next_step else "；".join(extra_errors)
    brief["next_step"] = next_step
    return brief


def _merge_statement_input(paths: Sequence[Path], statement_path: Path | None) -> tuple[Path, ...]:
    merged: list[Path] = []
    seen: set[Path] = set()
    for item in paths:
        resolved = Path(item).resolve()
        if resolved not in seen:
            seen.add(resolved)
            merged.append(Path(item))
    if statement_path is None:
        return tuple(merged)
    target = Path(statement_path)
    if not target.is_file():
        raise ValueError(f"指定的正表文件不存在或无法读取：{target}")
    target_resolved = target.resolve()
    target_size = target.stat().st_size
    target_hash: str | None = None
    for item in merged:
        other = Path(item).resolve()
        if other == target_resolved or not other.is_file() or other.stat().st_size != target_size:
            continue
        if target_hash is None:
            target_hash = _sha256(target_resolved)
        if _sha256(other) == target_hash:
            raise ValueError(
                "指定正表路径与其他输入文件内容完全重复，按内容去重会排除指定正表（冲突不静默取舍）："
                f"正表={target_resolved}；重复输入={other}；请从 --paths 移除重复副本后重试"
            )
    if target_resolved not in seen:
        merged.append(target_resolved)
    return tuple(merged)


def _attach_short_progress(payload: dict, run_dir: Path, *, include_progress: bool = False) -> tuple[dict, dict]:
    from cashflow_direct.pipeline import build_short_progress

    state_file = Path(run_dir) / "计算留痕数据" / "运行状态.json"
    if not state_file.is_file():
        return {}, {}
    state = json.loads(state_file.read_text(encoding="utf-8-sig"))
    progress = build_short_progress(state, Path(run_dir))
    if progress.get("next_step"):
        payload["next_step"] = progress["next_step"]
    if include_progress:
        payload["progress"] = {key: progress[key] for key in _PROGRESS_KEYS if key in progress}
    return state, progress


def _load_json_argument(value: str) -> object:
    text = value.strip()
    if text.startswith("[") or text.startswith("{"):
        return json.loads(text)
    return json.loads(Path(value).read_text(encoding="utf-8-sig"))


def main(argv: Sequence[str] | None = None) -> int:
    arguments = build_parser().parse_args(argv)
    if arguments.command is None:
        build_parser().print_help()
        return 0
    try:
        if arguments.command == "prepare-paired-input":
            result = prepare_paired_input(
                Path(arguments.flow), Path(arguments.journal), Path(arguments.output),
                flow_sheet=arguments.flow_sheet, journal_sheet=arguments.journal_sheet,
            )
        elif arguments.command == "preflight":
            notes = (
                Path(arguments.notes).read_text(encoding="utf-8")
                if arguments.notes
                else None
            )
            raw_inputs = (
                tuple(Path(item) for item in arguments.paths)
                if arguments.paths
                else choose_input_files()
            )
            statement_path = None if arguments.statement_path is None else Path(arguments.statement_path)
            inputs = _merge_statement_input(raw_inputs, statement_path)
            result = run_preflight(
                inputs,
                (arguments.overall, arguments.performance, arguments.trivial),
                None if arguments.output_parent is None else Path(arguments.output_parent),
                statement_path,
                notes=notes,
                automatic_change_threshold=arguments.automatic_change_threshold,
                statement_period_end=arguments.statement_period_end,
                context_mode=arguments.context_mode,
            )
            if arguments.context_mode == "128K" and hasattr(result, "run_dir"):
                run_dir = Path(result.run_dir).resolve()
                script = (Path(__file__).resolve().parents[2] / "scripts" / "串行上下文调度.py").resolve()
                proc = subprocess.run(
                    [
                        sys.executable, str(script), "初始化",
                        "--run-dir", str(run_dir), "--mode", "128K",
                        "--backup-root", str(Path.home() / "BackUp" / run_dir.name),
                        "--run-id", str(getattr(result, "run_id", "") or ""),
                    ],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                )
                if proc.returncode != 0:
                    raise RuntimeError(f"128K调度初始化失败：{(proc.stdout or proc.stderr or '').strip()}")
        elif arguments.command == "confirm-mapping":
            result = confirm_mapping(Path(arguments.run_dir), json.loads(arguments.decisions))
        elif arguments.command == "confirm-account-mapping":
            result = confirm_account_mapping(
                Path(arguments.run_dir), json.loads(arguments.decisions), source=arguments.source
            )
        elif arguments.command == "confirm-cash":
            result = confirm_cash_scope(Path(arguments.run_dir), json.loads(arguments.decisions))
        elif arguments.command == "confirm-notes":
            result = confirm_company_notes(Path(arguments.run_dir), json.loads(arguments.decisions))
        elif arguments.command == "confirm-components":
            decisions = _load_json_argument(arguments.decisions)
            if not isinstance(decisions, dict):
                raise ValueError("confirm-components 的 --decisions 必须是 JSON 对象（内联 JSON 或文件路径）")
            result = confirm_component_structure(
                Path(arguments.run_dir), decisions
            )
        elif arguments.command == "import-component-ai":
            result = import_component_structure_ai_results(
                Path(arguments.run_dir), Path(arguments.result_path)
            )
        elif arguments.command == "supplement-cash":
            result = supplement_cash_balances(
                Path(arguments.run_dir),
                arguments.opening,
                arguments.closing,
                arguments.fx,
                arguments.source_note,
            )
        elif arguments.command == "scan-accounts":
            result = scan_accounts(Path(arguments.run_dir))
        elif arguments.command in {"import-dictionary", "import-summary"}:
            raw_sem_windows = (
                _load_json_argument(arguments.execution_windows)
                if arguments.execution_windows else None
            )
            sem_windows = tuple(raw_sem_windows) if isinstance(raw_sem_windows, list) else (
                tuple(raw_sem_windows.values()) if isinstance(raw_sem_windows, dict) else None
            )
            if arguments.command == "import-dictionary":
                result = import_dictionary_results(
                    Path(arguments.run_dir), Path(arguments.result_path),
                    execution_windows=sem_windows, session_id=arguments.session_id,
                )
            else:
                result = import_summary_results(
                    Path(arguments.run_dir), Path(arguments.result_path),
                    execution_windows=sem_windows, session_id=arguments.session_id,
                )
        elif arguments.command == "classify":
            result = run_classification(Path(arguments.run_dir))
        elif arguments.command == "import-ai":
            raw_windows = (
                _load_json_argument(arguments.execution_windows)
                if arguments.execution_windows else None
            )
            windows = tuple(raw_windows) if isinstance(raw_windows, list) else (
                tuple(raw_windows.values()) if isinstance(raw_windows, dict) else None
            )
            result = import_ai_results(
                Path(arguments.run_dir), Path(arguments.result_path),
                run_id=arguments.run_id,
                batch_id=arguments.batch_id,
                execution_windows=windows,
                strict_rounds=arguments.strict_rounds,
            )
        elif arguments.command == "record-ai-dispatch":
            result = record_ai_dispatch(
                Path(arguments.run_dir),
                window_id=arguments.window_id,
                task_ids=tuple(arguments.task_ids),
                batch_id=arguments.batch_id,
                session_id=arguments.session_id,
                packet_path=arguments.packet_path,
                run_id=arguments.run_id,
            )
        elif arguments.command == "confirm-manual":
            result = confirm_manual_decisions(
                Path(arguments.run_dir), json.loads(arguments.decisions)
            )
        elif arguments.command == "export-diagnostic":
            result = export_diagnostic_run(Path(arguments.run_dir))
        elif arguments.command == "finalize":
            result = finalize_run(Path(arguments.run_dir))
        else:
            state_path = Path(arguments.run_dir) / "计算留痕数据" / "运行状态.json"
            state = json.loads(state_path.read_text(encoding="utf-8-sig"))
            if arguments.full:
                result = state
            elif arguments.brief:
                result = _brief_status_summary(state, Path(arguments.run_dir))
            else:
                result = _short_status_summary(state, Path(arguments.run_dir))
        payload = asdict(result) if hasattr(result, "__dataclass_fields__") else result
        if arguments.command in {"import-ai", "import-summary", "import-dictionary", "import-component-ai"} and isinstance(payload, dict):
            payload = _compact_import_payload(payload)
        if arguments.command in {"import-ai", "classify", "finalize"} and isinstance(payload, dict):
            state, progress = _attach_short_progress(payload, Path(arguments.run_dir), include_progress=True)
            if arguments.command == "classify" and int(progress.get("structure_todo_count") or 0) > 0 and "结构" in str(progress.get("next_step", "")):
                payload["stage"] = state.get("stage", "")
                payload["pipeline_status"] = payload.get("status", "")
                payload["status"] = "待确认业务组成结构"
        elif arguments.command == "preflight" and isinstance(payload, dict):
            run_dir = Path(payload["run_dir"])
            _state, progress = _attach_short_progress(payload, run_dir, include_progress=True)
            payload["context_mode"] = _state.get("context_mode", arguments.context_mode)
            questions = list(progress.get("mapping_questions", ()) or ())
            payload["mapping_questions"] = questions[:20]
            if progress.get("mapping_questions_truncated") or len(questions) > 20:
                payload["mapping_questions_truncated"] = True
            if progress.get("mapping_decisions_example"):
                payload["mapping_decisions_example"] = progress["mapping_decisions_example"]
            if progress.get("account_mapping_pending"):
                payload["account_mapping_pending"] = progress["account_mapping_pending"]
        elif isinstance(payload, dict) and arguments.command in {
            "confirm-mapping", "confirm-account-mapping", "confirm-cash", "confirm-notes", "supplement-cash",
        }:
            _state, progress = _attach_short_progress(payload, Path(arguments.run_dir))
            if progress.get("next_step"):
                payload["next_action"] = progress["next_step"]
        elif isinstance(payload, dict) and arguments.command in {
            "scan-accounts", "confirm-components", "import-dictionary", "import-summary", "import-component-ai",
        }:
            _attach_short_progress(payload, Path(arguments.run_dir))
        print(json.dumps(payload, ensure_ascii=False, default=str))
        return 0
    except Exception as exc:
        print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False))
        return 1
