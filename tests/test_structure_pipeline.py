import json
import sqlite3
from dataclasses import replace

import pytest
from openpyxl import Workbook

from cashflow_direct import pipeline as p
from tests.test_business_structure import ambiguous_payroll, entry
from tests.fixture_factory import mark_dictionary_complete
from tests.test_pipeline import _complete_all_pending_ai


def start_run(tmp_path, additional_structure=False):
    rows = (*ambiguous_payroll(),
            replace(entry(8, "银行存款", -500, "支付银行手续费"), voucher_key="V-OTHER"),
            replace(entry(9, "财务费用 - 手续费", 500, "支付银行手续费"), voucher_key="V-OTHER"))
    if additional_structure:
        rows += tuple(replace(row, voucher_key="V-SECOND") for row in ambiguous_payroll())
    book = Workbook()
    sheet = book.active
    sheet.append(["日期", "凭证号", "摘要", "科目名称", "借方金额", "贷方金额"])
    for row in rows:
        sheet.append(["2026-03-01", row.voucher_key, row.summary, row.account_name,
                      row.debit_cent / 100, row.credit_cent / 100])
    path = tmp_path / "合成序时账.xlsx"
    book.save(path)
    book.close()
    run = p.run_preflight([path], ("100000", "50000", "5000"), tmp_path).run_dir
    state = p._load_state(run)
    p.confirm_cash_scope(run, {c["account_key"]: "include" for c in state["cash_scope_proposal"]["candidates"]})
    p.supplement_cash_balances(run, "100", "51" if additional_structure else "73", "0", "合成测试余额")
    mark_dictionary_complete(run)
    return run


def test_pending_structure_allows_independent_classification_and_restart(tmp_path):
    run = start_run(tmp_path)
    p.run_classification(run)
    _complete_all_pending_ai(run, tmp_path)
    state = p._load_state(run)
    assert state["component_structure_requests"]
    assert any(d["candidate_status"] != "structure_pending" for d in state["decisions"])
    old_tasks = state["ai_tasks"]
    old_decisions = {d["component_id"]: d for d in state["decisions"] if d["candidate_status"] != "structure_pending"}
    assert len(state["component_structure_ai_tasks"]) == 1
    p.run_classification(run)
    assert p._load_state(run)["ai_tasks"] == old_tasks
    with pytest.raises(RuntimeError, match="业务组成"):
        p.finalize_run(run)
    request = state["component_structure_requests"][0]
    p.confirm_component_structure(run, {request["voucher_key"]: {"plan_id": request["candidate_plans"][0]["plan_id"]}})
    mark_dictionary_complete(run)
    p.run_classification(run)
    after = p._load_state(run)
    assert not after.get("component_structure_requests")
    assert all(d["candidate_status"] != "structure_pending" for d in after["decisions"])
    assert all(next(d for d in after["decisions"] if d["component_id"] == key) == value for key, value in old_decisions.items())
    assert sum(a["allocated_cent"] for a in after["source_allocations"]) == -2700
    with sqlite3.connect(run / "计算留痕数据" / "计算留痕.sqlite3") as db:
        stored = [json.loads(r[0]) for r in db.execute('select payload_json from component_structure')]
    assert len(stored) == 1
    assert stored[0] == after["component_structure_plans"][0]


def test_changed_or_forged_structure_record_is_rejected(tmp_path):
    run = start_run(tmp_path)
    p.run_classification(run)
    state_path = run / "计算留痕数据" / "运行状态.json"
    state = p._load_state(run)
    state["component_structure_plans"][0]["unresolved_entry_ids"] = []
    state_path.write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(RuntimeError, match="业务组成.*不一致"):
        p.run_classification(run)


def test_full_plan_ai_import_rebuilds_and_rejects_unknown_plan(tmp_path):
    run = start_run(tmp_path)
    p.run_classification(run)
    state = p._load_state(run)
    task = state["component_structure_ai_tasks"][0]
    payload = {"task_id": task["task_id"], "voucher_key": task["voucher_key"],
               "review_round": task["review_round"], "selected_entry_ids": [],
               "selected_plan_id": task["candidate_plan_ids"][0], "confidence": "high",
               "reason": "核对原文对象、角色和每条现金分配后选择完整候选", "reviewer_id": "test-reviewer",
               "model_id": "test-model", "reviewed_at": "2026-10-10T08:00:00+08:00"}
    path = tmp_path / "结构结果.jsonl"
    path.write_text(json.dumps(payload), encoding="utf-8")
    p.import_component_structure_ai_results(run, path)
    mark_dictionary_complete(run)
    p.run_classification(run)
    after = p._load_state(run)
    assert not after.get("component_structure_requests")
    assert after["component_structure_plans"][0]["plan_id"] == payload["selected_plan_id"]
    assert sum(a["allocated_cent"] for a in after["source_allocations"]) == -2700


def test_database_structure_rows_cannot_disagree_with_snapshot(tmp_path):
    from contextlib import closing
    run = start_run(tmp_path)
    p.run_classification(run)
    with closing(sqlite3.connect(run / "计算留痕数据" / "计算留痕.sqlite3")) as db, db:
        db.execute("DELETE FROM component_structure")
    with pytest.raises(RuntimeError, match="业务组成.*不一致"):
        p.run_classification(run)


def test_structural_rebuild_does_not_reuse_a_forged_classification(tmp_path):
    run = start_run(tmp_path)
    p.run_classification(run)
    state = p._load_state(run)
    request = state["component_structure_requests"][0]
    p.confirm_component_structure(run, {request["voucher_key"]: {"plan_id": request["candidate_plans"][0]["plan_id"]}})
    mark_dictionary_complete(run)
    state_path = run / "计算留痕数据" / "运行状态.json"
    state = p._load_state(run)
    state["decisions"][-1]["reason"] = "伪造分类理由"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(RuntimeError, match="分类决定"):
        p.run_classification(run)


def test_partial_manual_confirmation_retires_only_its_structure_tasks(tmp_path):
    run = start_run(tmp_path, additional_structure=True)
    p.run_classification(run)
    before = p._load_state(run)
    request = before["component_structure_requests"][0]
    assert len(before["component_structure_ai_tasks"]) == 2
    p.confirm_component_structure(run, {request["voucher_key"]: {"plan_id": request["candidate_plans"][0]["plan_id"]}})
    after = p._load_state(run)
    assert len(after["component_structure_ai_tasks"]) == 1
    assert after["component_structure_ai_tasks"][0]["voucher_key"] != request["voucher_key"]
    assert len(after["component_structure_ai_task_history"]) == 1


def test_agent_original_journal_plan_is_accepted_only_when_cash_reconciles(tmp_path):
    rows = (
        entry(1, "银行存款", -1000, "支付维修费"),
        entry(2, "管理费用_维修费", 1000, "支付维修费"),
        entry(3, "预付账款", 200, "另项内部结算"),
        entry(4, "其他应收款", -200, "另项内部结算"),
    )
    book = Workbook()
    sheet = book.active
    sheet.append(["日期", "凭证号", "摘要", "科目名称", "借方金额", "贷方金额"])
    for row in rows:
        sheet.append(["2026-03-01", "7", row.summary, row.account_name,
                      row.debit_cent / 100, row.credit_cent / 100])
    path = tmp_path / "待结构分析序时账.xlsx"
    book.save(path)
    book.close()
    run = p.run_preflight([path], ("100000", "50000", "5000"), tmp_path).run_dir
    state = p._load_state(run)
    p.confirm_cash_scope(run, {c["account_key"]: "include" for c in state["cash_scope_proposal"]["candidates"]})
    p.supplement_cash_balances(run, "100", "90", "0", "合成测试余额")
    p.run_classification(run)
    before = p._load_state(run)
    request = before["component_structure_requests"][0]
    assert not request["candidate_plans"]
    source_rows = request["source_entries"]
    cash = next(row for row in source_rows if row["account_name"] == "银行存款")
    expense = next(row for row in source_rows if row["account_name"] == "管理费用_维修费")
    others = [row for row in source_rows if row not in (cash, expense)]
    proposal = {
        "business_groups": [{"main_entry_ids": [expense["entry_id"]], "settlement_entry_ids": [],
                             "cash_shares": [{"entry_id": cash["entry_id"], "amount_cent": -1000}]}],
        "noncash_groups": [{"entry_ids": [row["entry_id"] for row in others]}],
    }
    with pytest.raises(ValueError, match="依据"):
        p.confirm_component_structure(run, {request["voucher_key"]: {"agent_plan": proposal}})
    p.confirm_component_structure(run, {request["voucher_key"]: {
        "agent_plan": proposal, "reason": "原始账显示维修费由银行支付；另两行内部结算借贷相等。",
    }})
    mark_dictionary_complete(run)
    p.run_classification(run)
    after = p._load_state(run)
    assert not after.get("component_structure_requests")
    assert after["component_structure_agent_plans"][request["voucher_key"]] == proposal
    assert sum(item["allocated_cent"] for item in after["source_allocations"]) == -1000


def test_cleared_or_partial_structure_requests_block_formal_finalize_but_allow_recovery(tmp_path):
    from cashflow_direct.cli import main as cli_main

    run = start_run(tmp_path, additional_structure=True)
    p.run_classification(run)
    before = p._load_state(run)
    original = list(before["component_structure_requests"])
    assert len(original) >= 2
    vouchers = [r["voucher_key"] for r in original]

    # 模型清空待办并调用内部保存，JSON 与 SQLite 同时被写成空待办
    cleared = dict(before)
    cleared["component_structure_requests"] = []
    p._save_state(run, cleared)
    assert p._load_state(run).get("component_structure_requests") == []

    with pytest.raises(RuntimeError, match="业务组成"):
        p.finalize_run(run)

    # 短状态提示被改动、真实结构待办与恢复来源，不自动改写用户待办
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert cli_main(["status", "--run-dir", str(run)]) == 0
    short = json.loads(buf.getvalue())
    assert short["structure_todo_count"] >= 2
    assert "结构" in short["next_step"] and ("恢复" in short["next_step"] or "改动" in short["next_step"])
    assert "业务组成待确认.jsonl" in (short.get("structure_recovery_source", "") + short["next_step"])
    assert p._load_state(run)["component_structure_requests"] == []

    # 再手工补回残缺项（只剩 1 项且缺字段），JSON 与 SQLite 也不一致
    state_path = run / "计算留痕数据" / "运行状态.json"
    patched = json.loads(state_path.read_text(encoding="utf-8-sig"))
    patched["component_structure_requests"] = [{"voucher_key": vouchers[0]}]
    state_path.write_text(json.dumps(patched, ensure_ascii=False), encoding="utf-8-sig")
    with pytest.raises(RuntimeError, match="业务组成"):
        p.finalize_run(run)

    # 正常确认不被阻止：确认前按原请求补齐缺失字段，且不覆盖未确认项
    p.confirm_component_structure(run, {vouchers[0]: {"plan_id": original[0]["candidate_plans"][0]["plan_id"]}})
    after = p._load_state(run)
    assert after["component_structure_plan_selections"][vouchers[0]] == original[0]["candidate_plans"][0]["plan_id"]
    remaining = after.get("component_structure_requests", [])
    assert [r["voucher_key"] for r in remaining] == vouchers[1:]
    assert remaining[0].get("candidate_plans")
    assert "materiality_level" in remaining[0]


def test_cleared_structure_requests_allow_diagnostic_export_and_keep_legal_confirm(tmp_path):
    run = start_run(tmp_path)
    p.run_classification(run)
    before = p._load_state(run)
    req = before["component_structure_requests"][0]
    # 先做一次合法确认，再清空剩余待办：合法已确认不能被重新当作待办或覆盖
    p.confirm_component_structure(run, {req["voucher_key"]: {"plan_id": req["candidate_plans"][0]["plan_id"]}})
    confirmed_state = p._load_state(run)
    assert not confirmed_state.get("component_structure_requests")
    # 伪造清空一个本不该存在的待办记录再导出诊断：不阻止诊断导出，也不把已确认项塞回待办
    forged = dict(confirmed_state)
    forged["component_structure_requests"] = []
    p._save_state(run, forged)
    mark_dictionary_complete(run)
    p.run_classification(run)
    diagnostic = p.export_diagnostic_run(run)
    assert diagnostic.workbook_path.is_file()
    after = p._load_state(run)
    assert after["component_structure_plan_selections"][req["voucher_key"]] == req["candidate_plans"][0]["plan_id"]
    assert not after.get("component_structure_requests")


def test_confirm_components_cli_accepts_file_inline_and_rejects_non_object(tmp_path):
    from cashflow_direct.cli import main as cli_main

    run = start_run(tmp_path)
    p.run_classification(run)
    request = p._load_state(run)["component_structure_requests"][0]
    selection = {request["voucher_key"]: {"plan_id": request["candidate_plans"][0]["plan_id"]}}

    # 非 JSON 对象拒绝
    assert cli_main(["confirm-components", "--run-dir", str(run), "--decisions", "[1, 2]"]) == 1
    # 内联 JSON 对象可用
    assert cli_main(["confirm-components", "--run-dir", str(run), "--decisions", json.dumps(selection, ensure_ascii=False)]) == 0

    second_dir = tmp_path / "second"
    second_dir.mkdir()
    run2 = start_run(second_dir)
    p.run_classification(run2)
    request2 = p._load_state(run2)["component_structure_requests"][0]
    selection2 = {request2["voucher_key"]: {"plan_id": request2["candidate_plans"][0]["plan_id"]}}
    decisions_file = tmp_path / "结构确认.json"
    decisions_file.write_text(json.dumps(selection2, ensure_ascii=False), encoding="utf-8")
    assert cli_main(["confirm-components", "--run-dir", str(run2), "--decisions", str(decisions_file)]) == 0


def test_预检映射问题短状态给出确切文件表名键与decisions(tmp_path):
    from tests.test_正表汇率与期间漏项 import _preflight_with_candidate_and_balance

    src = tmp_path / "字段待确认.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "序时账"
    ws.append(["日期", "凭证号", "摘要", "一级科目", "借方", "贷方", "科目名称"])
    ws.append(["2026-01-01", "记-1", "收货款", "应收账款", None, 100, "客户甲"])
    ws.append(["2026-01-01", "记-1", "收货款", "银行存款", 100, None, "人民币"])
    wb.save(src)
    wb.close()

    pre = p.run_preflight([src], (2_200_000, 1_100_000, 55_000), tmp_path / "out_field")
    assert pre.status == "waiting_mapping"
    run = pre.run_dir
    state = p._load_state(run)
    assert state["stage"] == "waiting_mapping"
    fid = state["files"][0]["file_id"]
    full_key = f"{fid}:序时账:account_name"

    short = p.build_short_progress(state, run)
    assert short["mapping_decisions_example"] == {full_key: "G"}
    item = next(i for i in short["mapping_questions"] if i["decision_key"] == full_key)
    assert item["file"] == "字段待确认.xlsx" and item["sheet"] == "序时账"
    assert full_key in short["next_step"] and "confirm-mapping --decisions" in short["next_step"]
    assert "字段待确认.xlsx" in short["next_step"] and "序时账" in short["next_step"]
    assert "entries" not in short and len(json.dumps(short, ensure_ascii=False)) < 30000
    p.confirm_mapping(run, short["mapping_decisions_example"])

    legacy = dict(state)
    legacy["stage"] = "preflight"
    legacy_short = p.build_short_progress(legacy, run)
    assert full_key in legacy_short["next_step"] and "confirm-mapping --decisions" in legacy_short["next_step"]

    pre_stmt = _preflight_with_candidate_and_balance(tmp_path)
    sstate = p._load_state(pre_stmt.run_dir)
    assert sstate["stage"] == "waiting_mapping"
    cand = sstate["statement_candidates"][0]
    skey = f"{cand['file_id']}:statement:{cand['sheet']}"
    sshort = p.build_short_progress(sstate, pre_stmt.run_dir)
    sitem = next(i for i in sshort["mapping_questions"] if i["decision_key"] == skey)
    assert sitem["sheet"] == cand["sheet"] and cand["file"] in str(sitem["file"]) + str(sitem.get("path", ""))
    assert "use" in sitem["value"] and skey in sshort["next_step"]


def test_短状态与分类回执优先结构且与待科目同存不误判(tmp_path, capsys):
    from cashflow_direct.cli import main as cli_main

    run = start_run(tmp_path)
    p.run_classification(run)
    state = p._load_state(run)
    assert state.get("component_structure_requests")

    st = dict(state)
    st["stage"] = "waiting_account_mapping"
    short_acc = p.build_short_progress(st, run)
    assert "confirm-components" in short_acc["next_step"] and "结构" in short_acc["next_step"]
    assert "status" in short_acc["next_step"]
    assert "confirm-account-mapping" not in short_acc["next_step"] and "同步" not in short_acc["next_step"] and "finalize" not in short_acc["next_step"]

    st2 = dict(state)
    st2["stage"] = "waiting_dictionary"
    short_dict = p.build_short_progress(st2, run)
    assert "confirm-components" in short_dict["next_step"] and "status" in short_dict["next_step"]
    assert "import-dictionary" not in short_dict["next_step"] and "另需" not in short_dict["next_step"]

    structure_pending_ids = {d["component_id"] for d in state["decisions"] if d.get("candidate_status") == "structure_pending"}
    assert structure_pending_ids
    expected_human = sum(
        1 for d in state["decisions"]
        if not d.get("resolved") and not d.get("excluded")
        and d["component_id"] not in structure_pending_ids
        and d.get("decision_action") not in p._AI_PENDING_ACTIONS
    )
    short_now = p.build_short_progress(state, run)
    assert short_now["business_count"] == len(state["decisions"])
    assert short_now["business_pending_human"] == expected_human
    if short_now["structure_todo_count"] == 1:
        t0 = short_now["structure_todos"][0]
        assert f"{t0['voucher_cash_net_cent'] / 100:.2f}" in short_now["next_step"]
        assert f"{t0['pending_allocation_cent'] / 100:.2f}" in short_now["next_step"]
        assert "整张现金净额" in short_now["next_step"] and "元" in short_now["next_step"] and "合计" not in short_now["next_step"]

    assert cli_main(["status", "--run-dir", str(run)]) == 0
    status_short = json.loads(capsys.readouterr().out)
    assert "confirm-components" in status_short["next_step"]
    assert cli_main(["classify", "--run-dir", str(run)]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert "confirm-components" in receipt["next_step"]
    assert receipt["next_step"] == p.build_short_progress(p._load_state(run), run)["next_step"]


def test_结构待办与agent_plan区分整张现金净额与待配金额(tmp_path, monkeypatch):
    from cashflow_direct.components import account_key_for_entry

    run = start_run(tmp_path)
    p.run_classification(run)
    state = p._load_state(run)
    seen_vouchers: list[str] = []
    orig_from_dict = p._entry_from_dict

    def _spy(item):
        seen_vouchers.append(str(item.get("voucher_key", "")))
        return orig_from_dict(item)

    monkeypatch.setattr(p, "_entry_from_dict", _spy)
    short = p.build_short_progress(state, run)
    monkeypatch.setattr(p, "_entry_from_dict", orig_from_dict)
    assert short.get("structure_todos")
    target_vs = {t["voucher_key"] for t in short["structure_todos"]}
    assert seen_vouchers and set(seen_vouchers) <= target_vs

    scope = p._scope_from_dict(state["cash_scope"])
    entries = p._standardized_entries_from_state(state)
    plans_by_v = {str(pl["voucher_key"]): pl for pl in state.get("component_structure_plans", ())}
    for todo in short["structure_todos"]:
        vk = todo["voucher_key"]
        full_net = sum(e.debit_cent - e.credit_cent for e in entries if e.voucher_key == vk and e.account_name and account_key_for_entry(e) in scope.included_keys)
        pl = plans_by_v.get(vk, {})
        expected_pending = sum(int(s["amount_cent"]) for s in pl.get("pending_cash_shares", ()))
        assert todo["voucher_cash_net_cent"] == full_net
        assert todo["pending_allocation_cent"] == expected_pending

    # 独立凭证两行现金（-600 与 -400），agent_plan 两组分配，reason 误把 -600 当合计
    rows = (
        entry(1, "银行存款", -600, "支付维修与办公"),
        entry(2, "银行存款", -400, "支付维修与办公"),
        entry(3, "管理费用_维修费", 600, "支付维修"),
        entry(4, "管理费用_办公费", 400, "支付办公"),
    )
    wb = Workbook()
    ws = wb.active
    ws.append(["日期", "凭证号", "摘要", "科目名称", "借方金额", "贷方金额"])
    for r in rows:
        ws.append(["2026-03-01", "9", r.summary, r.account_name, r.debit_cent / 100, r.credit_cent / 100])
    path = tmp_path / "双现金凭证.xlsx"
    wb.save(path)
    wb.close()
    run2 = p.run_preflight([path], ("100000", "50000", "5000"), tmp_path / "out2").run_dir
    s2 = p._load_state(run2)
    p.confirm_cash_scope(run2, {c["account_key"]: "include" for c in s2["cash_scope_proposal"]["candidates"]})
    p.supplement_cash_balances(run2, "100", "90", "0", "合成测试余额")
    p.run_classification(run2)
    req = p._load_state(run2)["component_structure_requests"][0]
    vk = req["voucher_key"]
    cash_rows = [r for r in req["source_entries"] if r["account_name"] == "银行存款"]
    c1 = next(r["entry_id"] for r in cash_rows if r["debit_cent"] - r["credit_cent"] == -600)
    c2 = next(r["entry_id"] for r in cash_rows if r["debit_cent"] - r["credit_cent"] == -400)
    e3 = next(r["entry_id"] for r in req["source_entries"] if r["account_name"] == "管理费用_维修费")
    e4 = next(r["entry_id"] for r in req["source_entries"] if r["account_name"] == "管理费用_办公费")
    proposal = {
        "business_groups": [
            {"main_entry_ids": [e3], "settlement_entry_ids": [], "cash_shares": [{"entry_id": c1, "amount_cent": -600}]},
            {"main_entry_ids": [e4], "settlement_entry_ids": [], "cash_shares": [{"entry_id": c2, "amount_cent": -400}]},
        ],
        "noncash_groups": [],
    }
    res = p.confirm_component_structure(run2, {vk: {"agent_plan": proposal, "reason": "误写：整张合计只有-600"}})
    after = p._load_state(run2)
    assert after["component_structure_agent_plans"][vk] == proposal
    assert sum(a["allocated_cent"] for a in after["source_allocations"]) == -1000
    basis = after["component_structure_agent_basis"][vk]
    sys_part = basis.split("业务原因原文")[0]
    assert "整张现金净额" in sys_part and "-10.00元" in sys_part and "待配金额=0.00元" in sys_part
    assert "-6.00元" in sys_part and "-4.00元" in sys_part
    assert "-1000" not in sys_part and "-600" not in sys_part and "单位分" not in sys_part
    assert "误写：整张合计只有-600" in basis and basis.index("整张现金净额") < basis.rindex("误写：整张合计只有-600")
    assert "整张现金净额" in res.next_action and "-10.00元" in res.next_action and "-1000" not in res.next_action

    mdir = tmp_path / "multi_s"
    mdir.mkdir()
    mrun = start_run(mdir, additional_structure=True)
    p.run_classification(mrun)
    mshort = p.build_short_progress(p._load_state(mrun), mrun)
    assert mshort["structure_todo_count"] >= 2
    assert mshort["structure_todos"] and "voucher_cash_net_cent" in mshort["structure_todos"][0]
    assert "整张现金净额" not in mshort["next_step"] and "待分配金额" not in mshort["next_step"]
    assert "合计" not in mshort["next_step"] and "status" in mshort["next_step"]
