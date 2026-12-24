from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from collections.abc import Sequence
from pathlib import Path

from cashflow_direct.intake import choose_input_files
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
    preflight.add_argument("--statement-path", help="客户现有现金流量表正表文件；指定后只认该文件，识别失败即报错")
    preflight.add_argument("--statement-period-end", help="客户正表期间截止日 YYYY-MM-DD；正表表头没有日期时，向用户确认后传入")
    preflight.add_argument("--context-mode", choices=("1M", "128K"), default="1M", help="上下文模式；1M不走128K调度，128K须在派业务前完成调度初始化")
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
            command.add_argument("--decisions", required=True, help="字段映射确认 JSON")
        elif name == "confirm-account-mapping":
            command.add_argument("--decisions", required=True, help="客户一级科目映射确认 JSON")
        elif name == "confirm-cash":
            command.add_argument("--decisions", required=True, help="现金范围决定 JSON")
        elif name == "confirm-notes":
            command.add_argument("--decisions", required=True, help="公司特殊规则清单 JSON 数组")
        elif name == "confirm-components":
            command.add_argument(
                "--decisions",
                required=True,
                help="业务组成确认 JSON；键为凭证，新结构值为含 plan_id 的对象",
            )
        elif name == "import-component-ai":
            command.add_argument(
                "--result-path",
                required=True,
                help="业务组成AI返回结果 JSONL",
            )
        elif name == "supplement-cash":
            command.add_argument("--opening", required=True, help="期初现金余额，单位元")
            command.add_argument("--closing", required=True, help="期末现金余额，单位元")
            command.add_argument("--fx", required=True, help="汇率变动影响，单位元；没有则填零")
            command.add_argument("--source-note", required=True, help="补充数据的资料来源说明")
        elif name == "import-dictionary":
            command.add_argument("--result-path", required=True, help="科目语义 AI 返回结果 JSONL")
        elif name == "import-summary":
            command.add_argument("--result-path", required=True, help="摘要语义 AI 返回结果 JSONL")
        elif name == "import-ai":
            command.add_argument("--result-path", required=True, help="AI 返回结果 JSONL")
            command.add_argument("--run-id", default=None, help="核对本次导入所属运行编号")
            command.add_argument("--batch-id", default=None, help="核对本次导入所属当前有效批次")
            command.add_argument("--strict-rounds", action="store_true", help="严格按当前放行轮次和批次导入")
            command.add_argument("--execution-windows", default=None, help="执行窗口记录 JSON 文件路径或 JSON 数组字符串")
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
    return parser


def _compact_import_payload(payload: dict) -> dict:
    compact = dict(payload)
    errors = list(compact.get("errors") or ())
    if "errors" in compact or errors:
        compact["errors"] = errors[:10]
        compact["error_count"] = len(errors)
        if len(errors) > 10:
            compact["errors_truncated"] = True
    missing = compact.get("missing_ids")
    if isinstance(missing, (list, tuple)) and len(missing) > 30:
        compact["missing_ids"] = list(missing[:30])
        compact["missing_ids_truncated"] = True
    return compact


def _short_status_summary(state: dict, run_dir: Path | None = None) -> dict:
    from cashflow_direct.state_integrity import assert_ai_batch_manifest_consistent

    summary = {
        key: state[key]
        for key in ("run_id", "stage", "company_name", "overall_status")
        if key in state
    }
    classification = state.get("classification_summary")
    if isinstance(classification, dict):
        summary["classification_status"] = classification.get("status", "")
        summary["ai_tasks_missing"] = classification.get("ai_tasks_missing", 0)
    validation = state.get("structured_ai_validation")
    if isinstance(validation, dict) and validation.get("status"):
        summary["ai_status"] = validation.get("status")
    manifest = state.get("ai_batch_manifest")
    if isinstance(manifest, dict):
        summary["active_batch_files"] = list(manifest.get("active_files", ()))
        summary["active_batch_id"] = manifest.get("batch_id", "")
        summary["active_review_rounds"] = sorted({
            str(item.get("round", "")) for item in manifest.get("batches", ())
            if isinstance(item, dict)
        })
        summary["deferred_task_count"] = len(manifest.get("deferred_task_ids", ()))
    if run_dir is not None:
        try:
            assert_ai_batch_manifest_consistent(Path(run_dir), state)
        except RuntimeError as exc:
            summary["ai_batch_error"] = str(exc)
    stage = str(state.get("stage", ""))
    pending_ids: list[str] = []
    if stage == "waiting_dictionary" and isinstance(state.get("account_dictionary"), dict):
        pending_ids = [str(v) for v in state["account_dictionary"].get("missing_ids", ())]
    elif stage in {"waiting_summary_semantics", "summary_semantics_completed"} and isinstance(state.get("summary_semantics"), dict):
        pending_ids = [str(v) for v in state["summary_semantics"].get("missing_ids", ())]
    elif stage == "waiting_component_structure_ai" and isinstance(state.get("component_structure_ai_validation"), dict):
        pending_ids = [str(v) for v in state["component_structure_ai_validation"].get("missing_ids", ())]
    elif isinstance(state.get("structured_ai_validation"), dict):
        pending_ids = [str(v) for v in state["structured_ai_validation"].get("missing_ids", ())]
    summary["pending_task_ids"] = pending_ids
    if state.get("context_mode"):
        summary["context_mode"] = state["context_mode"]
    if summary.get("ai_batch_error"):
        summary["next_step"] = "先核对并修复当前有效批次归属，再导入或派发"
    elif stage == "waiting_ai" and int(state.get("ai_no_progress_imports", 0) or 0) >= 1:
        summary["next_step"] = "已检测到无进展重复提交：停止重复提交空包或旧结果；按当前有效批次和未完成编号在新执行窗口生成新结果后再 import-ai"
    elif stage == "waiting_ai":
        summary["next_step"] = (
            f"仅派发当前放行批次 {summary.get('active_batch_id', '')} 并提交结果后执行 import-ai"
            if summary.get("active_batch_files")
            else "按未完成清单执行当前AI任务并执行 import-ai"
        )
    elif stage == "waiting_human":
        summary["next_step"] = "执行 finalize 输出含人工待办事项的底稿（正常流程无需先执行 confirm-manual，如需修改个别决定再执行 confirm-manual）"
    elif stage == "finalized":
        summary["next_step"] = "运行已定稿，按需查看交付文件与复核说明"
    else:
        summary["next_step"] = f"按阶段 {stage or '当前进度'} 继续下一程序步骤"
    return summary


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
            inputs = (
                tuple(Path(item) for item in arguments.paths)
                if arguments.paths
                else choose_input_files()
            )
            result = run_preflight(
                inputs,
                (arguments.overall, arguments.performance, arguments.trivial),
                None if arguments.output_parent is None else Path(arguments.output_parent),
                None if arguments.statement_path is None else Path(arguments.statement_path),
                notes=notes,
                automatic_change_threshold=arguments.automatic_change_threshold,
                statement_period_end=arguments.statement_period_end,
                context_mode=arguments.context_mode,
            )
        elif arguments.command == "confirm-mapping":
            result = confirm_mapping(Path(arguments.run_dir), json.loads(arguments.decisions))
        elif arguments.command == "confirm-account-mapping":
            result = confirm_account_mapping(
                Path(arguments.run_dir), json.loads(arguments.decisions)
            )
        elif arguments.command == "confirm-cash":
            result = confirm_cash_scope(Path(arguments.run_dir), json.loads(arguments.decisions))
        elif arguments.command == "confirm-notes":
            result = confirm_company_notes(Path(arguments.run_dir), json.loads(arguments.decisions))
        elif arguments.command == "confirm-components":
            result = confirm_component_structure(
                Path(arguments.run_dir), json.loads(arguments.decisions)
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
        elif arguments.command == "import-dictionary":
            result = import_dictionary_results(Path(arguments.run_dir), Path(arguments.result_path))
        elif arguments.command == "import-summary":
            result = import_summary_results(Path(arguments.run_dir), Path(arguments.result_path))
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
            result = state if arguments.full else _short_status_summary(state, Path(arguments.run_dir))
        payload = asdict(result) if hasattr(result, "__dataclass_fields__") else result
        if arguments.command in {"import-ai", "import-summary", "import-dictionary", "import-component-ai"} and isinstance(payload, dict):
            payload = _compact_import_payload(payload)
        print(json.dumps(payload, ensure_ascii=False, default=str))
        return 0
    except Exception as exc:
        print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False))
        return 1
