from __future__ import annotations

import json
from pathlib import Path

import pytest
from openpyxl import Workbook

import cashflow_direct.pipeline as p
from cashflow_direct.pipeline import (
    confirm_cash_scope,
    finalize_run,
    import_ai_results,
    import_dictionary_results,
    import_summary_results,
    record_ai_dispatch,
    run_classification,
    run_preflight,
    scan_accounts,
)
from scripts.串行上下文调度 import initialize, start_dispatch
from tests.fixture_factory import mark_dictionary_complete, write_ai_end_to_end_case
from tests.test_pipeline import _structured_ai_payload


def _write_rows(path: Path, rows: list[dict]) -> Path:
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8-sig",
    )
    return path


def _packet_for(run_dir: Path, task_id: str) -> Path:
    state = p._load_state(run_dir)
    trace = run_dir / "计算留痕数据"
    for batch in state["ai_batch_manifest"]["batches"]:
        if task_id in batch["task_ids"]:
            return trace / batch["file"]
    raise AssertionError(f"找不到任务包：{task_id}")


def _start_128k_ai(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    source = write_ai_end_to_end_case(root)
    pre = run_preflight([source], ("1000000", "50000", "10000"), root / "out", context_mode="128K")
    confirm_cash_scope(pre.run_dir, pre.recommended_cash_decisions)
    mark_dictionary_complete(pre.run_dir)
    run_classification(pre.run_dir)
    return pre.run_dir


def _start_1m_ai(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    source = write_ai_end_to_end_case(root)
    pre = run_preflight([source], ("1000000", "50000", "10000"), root / "out")
    confirm_cash_scope(pre.run_dir, pre.recommended_cash_decisions)
    mark_dictionary_complete(pre.run_dir)
    run_classification(pre.run_dir)
    return pre.run_dir


def _blind_task(state: dict, slot: str, exclude: set[str] | None = None) -> dict:
    excluded = exclude or set()
    return next(
        t for t in state["ai_tasks"]
        if f"；独立复核{slot}：" in t["context"] and t["task_id"] not in excluded
    )


def test_128K科目与摘要无会话无日志凭活动包与原文导入(tmp_path: Path) -> None:
    wb_path = tmp_path / "科目.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "序时账"
    ws.append(["日期", "凭证号", "摘要", "科目编码", "科目", "借方", "贷方", "现流项目"])
    ws.append(["2026-01-01", "记-1", "支付设备款", "1002", "银行存款", None, 1000, "购建固定资产支付的现金"])
    ws.append(["2026-01-01", "记-1", "支付设备款", "2202", "应付账款_全新明细段XYZ", 1000, None, "购建固定资产支付的现金"])
    ws.append(["2026-01-02", "记-2", "支付服务费", "1002", "银行存款", None, 2000, "支付其他与经营活动有关的现金"])
    ws.append(["2026-01-02", "记-2", "支付尾款", "2202", "应付账款_神秘尾款段QWERT", 2000, None, "支付其他与经营活动有关的现金"])
    bal = wb.create_sheet("现金余额资料")
    bal.append(["项目", "金额"])
    bal.append(["期初现金及现金等价物余额", 0])
    bal.append(["期末现金及现金等价物余额", -3000])
    bal.append(["汇率变动对现金及现金等价物的影响", 0])
    wb.save(wb_path)
    wb.close()

    pre = run_preflight([wb_path], ("1000000", "750000", "50000"), tmp_path / "out_d", context_mode="128K")
    confirm_cash_scope(pre.run_dir, pre.recommended_cash_decisions)
    scan_accounts(pre.run_dir)
    run_dir = pre.run_dir
    state = p._load_state(run_dir)
    run_id = str(state["run_id"])
    tasks = state["account_dictionary"]["tasks"]
    assert tasks
    trace = run_dir / "计算留痕数据"
    packet = trace / "科目语义待判断_第01批.jsonl"
    backup = tmp_path / "backup_dict"
    initialize(run_dir, "128K", "m", backup, run_id=run_id)
    start_dispatch(run_dir, tasks[0]["task_id"], packet, "W-dict", backup, run_id=run_id)

    packet_ids = {
        json.loads(line)["task_id"]
        for line in packet.read_text(encoding="utf-8-sig").splitlines() if line.strip()
    }
    packet_tasks = [t for t in tasks if t["task_id"] in packet_ids][:2]
    rows = [
        {"task_id": t["task_id"], "account": t["account"], "node_concepts": [], "relations": []}
        for t in packet_tasks
    ]
    res_path = _write_rows(tmp_path / "科目无日志.jsonl", [rows[0], dict(rows[0]), *rows[1:]])
    # 篡改原活动包字节立即被活动包哈希校验拦截（须在仍有未完成待办时校验）
    orig_bytes = packet.read_bytes()
    packet.write_bytes(orig_bytes + b"\n")
    try:
        with pytest.raises(RuntimeError, match="哈希|改动|一致"):
            import_dictionary_results(run_dir, res_path)
    finally:
        packet.write_bytes(orig_bytes)

    # 文件内重复行只报该行错误，不影响首条有效结果
    out = import_dictionary_results(run_dir, res_path)
    assert out["errors"], out
    done_now = {r["task_id"] for r in p._load_state(run_dir)["account_dictionary"]["valid_results"] if r.get("task_id")}
    assert {t["task_id"] for t in packet_tasks} <= done_now

    # 摘要：无会话、无 execution-windows 部分导入保留成功项，坏行重复提交不污染结果
    sroot = tmp_path / "sum_case"
    sroot.mkdir()
    swb = Workbook()
    sws = swb.active
    sws.append(["日期", "凭证号", "摘要", "科目编码", "科目", "借方", "贷方", "现流项目"])
    pairs = [
        ("代甲方向乙方转处理尾款", "其他应收款_甲"),
        ("支付鉴定试验费", "管理费用_鉴定费"),
        ("收一笔说不清的往来款", "其他应收款_神秘"),
        ("付一笔性质待定的杂项", "其他应付款_待定"),
    ]
    for index, (summary, counterpart) in enumerate(pairs, 1):
        sws.append(["2026-01-01", f"记-{index}", summary, "1002", "银行存款", None, 1000, "收到其他与经营活动有关的现金"])
        sws.append(["2026-01-01", f"记-{index}", summary, "2202", counterpart, 1000, None, "收到其他与经营活动有关的现金"])
    sbal = swb.create_sheet("现金余额资料")
    sbal.append(["项目", "金额"])
    sbal.append(["期初现金及现金等价物余额", 0])
    sbal.append(["期末现金及现金等价物余额", -2000])
    sbal.append(["汇率变动对现金及现金等价物的影响", 0])
    sum_src = sroot / "摘要.xlsx"
    swb.save(sum_src)
    swb.close()

    pre_s = run_preflight([sum_src], ("1000000", "750000", "50000"), sroot / "out_s", context_mode="128K")
    confirm_cash_scope(pre_s.run_dir, pre_s.recommended_cash_decisions)
    mark_dictionary_complete(pre_s.run_dir)
    run_classification(pre_s.run_dir)
    run_s = pre_s.run_dir
    ss = p._load_state(run_s)
    rid_s = str(ss["run_id"])
    stasks = ss["summary_semantics"]["tasks"]
    assert len(stasks) >= 2
    spacket = run_s / "计算留痕数据" / "摘要语义待判断_第01批.jsonl"
    sbackup = tmp_path / "backup_sum"
    initialize(run_s, "128K", "m", sbackup, run_id=rid_s)
    start_dispatch(run_s, stasks[0]["task_id"], spacket, "W-sum", sbackup, run_id=rid_s)

    def _sum_row(t: dict) -> dict:
        return {"task_id": t["task_id"], "summary": t["summary"], "outcome": "source_insufficient", "spans": []}

    part_path = _write_rows(tmp_path / "摘要部分.jsonl", [_sum_row(stasks[0])])
    part_out = import_summary_results(run_s, part_path)
    assert stasks[0]["task_id"] not in part_out["missing_ids"]
    assert stasks[1]["task_id"] in part_out["missing_ids"]

    bad_t = stasks[1]
    bad_row = {
        "task_id": bad_t["task_id"], "summary": bad_t["summary"], "outcome": "resolved",
        "spans": [{"slot": "direction", "value": "inflow", "text": "原文里不存在", "start": 0, "end": 5}],
    }
    bad_path = _write_rows(tmp_path / "摘要坏行.jsonl", [bad_row])
    bad_first = import_summary_results(run_s, bad_path)
    bad_second = import_summary_results(run_s, bad_path)
    assert bad_t["task_id"] in bad_first["missing_ids"] and bad_t["task_id"] in bad_second["missing_ids"]
    assert stasks[0]["task_id"] not in bad_second["missing_ids"]

    missing_after_bad = set(p._load_state(run_s)["summary_semantics"]["missing_ids"])
    rest = [_sum_row(t) for t in stasks if t["task_id"] in missing_after_bad]
    done_out = import_summary_results(run_s, _write_rows(tmp_path / "摘要剩余.jsonl", rest))
    assert done_out["status"] == "摘要语义已导入", done_out
    assert done_out["missing_ids"] == []


def test_互盲无日志事前登记优先且防改名篡改混轮并支持execution_windows(tmp_path: Path) -> None:
    run_dir = _start_1m_ai(tmp_path, "clean")
    state = p._load_state(run_dir)
    run_id = str(state["run_id"])
    ta, tb = _blind_task(state, "A"), _blind_task(state, "B")
    ba = state["ai_batch_manifest"]["task_batch_ids"][ta["task_id"]]
    pa = _packet_for(run_dir, ta["task_id"])

    # 混合轮次一次派发直接拒绝；非法任务直接拒绝
    with pytest.raises(ValueError, match="轮|分开"):
        record_ai_dispatch(run_dir, window_id="W-MIX", session_id="S-MIX", task_ids=[ta["task_id"], tb["task_id"]], batch_id=ba)
    with pytest.raises(ValueError):
        record_ai_dispatch(run_dir, window_id="W-ILL", session_id="S-ILL", task_ids=["TASK-NOT-EXIST"], batch_id=ba)

    record_ai_dispatch(
        run_dir, window_id="W-A", session_id="S-A", task_ids=[ta["task_id"]],
        batch_id=ba, packet_path=str(pa), run_id=run_id,
    )
    ra = {**_structured_ai_payload(ta), "run_id": run_id, "batch_id": ba}
    pa_path = _write_rows(tmp_path / "A.jsonl", [ra])
    res_a = import_ai_results(run_dir, pa_path)
    assert ta["task_id"] in {v["task_id"] for v in p._load_state(run_dir)["structured_ai_validation"]["valid_results"]}, res_a.errors

    # 预登记后篡改 --execution-windows 会话标识：拒绝
    b_state = p._load_state(run_dir)
    manifest_b = b_state["ai_batch_manifest"]
    assert tb["task_id"] in set(manifest_b["task_ids"]), "A通过后应放行B轮"
    bb = manifest_b["task_batch_ids"][tb["task_id"]]
    pb = _packet_for(run_dir, tb["task_id"])
    record_ai_dispatch(
        run_dir, window_id="W-B", session_id="S-B", task_ids=[tb["task_id"]],
        batch_id=bb, packet_path=str(pb), run_id=run_id,
    )

    tamper_run = _start_1m_ai(tmp_path, "tamper")
    ts = p._load_state(tamper_run)
    tta, ttb = _blind_task(ts, "A"), _blind_task(ts, "B")
    tba = ts["ai_batch_manifest"]["task_batch_ids"][tta["task_id"]]
    record_ai_dispatch(tamper_run, window_id="W-TA", session_id="S-TA", task_ids=[tta["task_id"]], batch_id=tba)
    ra_t = {**_structured_ai_payload(tta), "batch_id": tba}
    import_ai_results(tamper_run, _write_rows(tmp_path / "tA.jsonl", [ra_t]))
    tbb = p._load_state(tamper_run)["ai_batch_manifest"]["task_batch_ids"][ttb["task_id"]]
    record_ai_dispatch(tamper_run, window_id="W-TB", session_id="S-TB", task_ids=[ttb["task_id"]], batch_id=tbb)
    rb_t = {**_structured_ai_payload(ttb), "batch_id": tbb}
    import_ai_results(
        tamper_run,
        _write_rows(tmp_path / "tB_tamper.jsonl", [rb_t]),
        execution_windows=[{"window_id": "W-TB", "session_id": "S-HACK", "task_ids": [ttb["task_id"]], "batch_id": tbb}],
    )
    assert ttb["task_id"] not in {v["task_id"] for v in p._load_state(tamper_run)["structured_ai_validation"]["valid_results"]}

    # 同一业务换 reviewer_id 但复用 A 的会话：视为仅改名，拒绝
    rename_run = _start_1m_ai(tmp_path, "rename")
    rs = p._load_state(rename_run)
    rta, rtb = _blind_task(rs, "A"), _blind_task(rs, "B")
    rba = rs["ai_batch_manifest"]["task_batch_ids"][rta["task_id"]]
    record_ai_dispatch(rename_run, window_id="W-RA", session_id="S-SAME", task_ids=[rta["task_id"]], batch_id=rba)
    import_ai_results(rename_run, _write_rows(tmp_path / "rA.jsonl", [{**_structured_ai_payload(rta), "batch_id": rba}]))
    rbb = p._load_state(rename_run)["ai_batch_manifest"]["task_batch_ids"][rtb["task_id"]]
    rb_rename = {**_structured_ai_payload(rtb), "batch_id": rbb, "reviewer_id": "仅改名后的另一个人"}
    import_ai_results(
        rename_run, _write_rows(tmp_path / "rB_rename.jsonl", [rb_rename]),
        execution_windows=[{"window_id": "W-RB2", "session_id": "S-SAME", "task_ids": [rtb["task_id"]], "batch_id": rbb}],
    )
    assert rtb["task_id"] not in {v["task_id"] for v in p._load_state(rename_run)["structured_ai_validation"]["valid_results"]}

    # 回到干净运行：合法 --execution-windows 与事前登记一致时放行 B 并完成互盲共识
    rb = {**_structured_ai_payload(tb), "run_id": run_id, "batch_id": bb}
    res_b = import_ai_results(
        run_dir, _write_rows(tmp_path / "B.jsonl", [rb]),
        execution_windows=[{"window_id": "W-B", "session_id": "S-B", "task_ids": [tb["task_id"]], "batch_id": bb}],
    )
    after_b = p._load_state(run_dir)
    assert tb["task_id"] in {v["task_id"] for v in after_b["structured_ai_validation"]["valid_results"]}, res_b.errors
    assert after_b["decisions"][0]["decision_source"] == "ai_blind_consensus_decision"
    assert after_b["ai_task_receipts"][tb["task_id"]]["session_id"] == "S-B"
    assert after_b["ai_task_receipts"][tb["task_id"]]["window_id"] == "W-B"
    finalize_run(run_dir)


def test_互盲C轮无日志独立窗口会话派发完成并过最终校验(tmp_path: Path) -> None:
    run_dir = _start_1m_ai(tmp_path, "round_c")
    state = p._load_state(run_dir)
    ta, tb = _blind_task(state, "A"), _blind_task(state, "B")
    ba = state["ai_batch_manifest"]["task_batch_ids"][ta["task_id"]]

    record_ai_dispatch(run_dir, window_id="W-CA", session_id="S-CA", task_ids=[ta["task_id"]], batch_id=ba)
    ra = {**_structured_ai_payload(ta), "batch_id": ba}
    import_ai_results(run_dir, _write_rows(tmp_path / "ca.jsonl", [ra]))
    assert ta["task_id"] in {v["task_id"] for v in p._load_state(run_dir)["structured_ai_validation"]["valid_results"]}

    bb = p._load_state(run_dir)["ai_batch_manifest"]["task_batch_ids"][tb["task_id"]]
    record_ai_dispatch(run_dir, window_id="W-CB", session_id="S-CB", task_ids=[tb["task_id"]], batch_id=bb)
    alt = next(c for c in tb["candidate_item_ids"] if c != ta["candidate_item_ids"][0])
    rb = {**_structured_ai_payload(tb, candidate_item_id=alt), "batch_id": bb}
    import_ai_results(run_dir, _write_rows(tmp_path / "cb.jsonl", [rb]))

    after_b = p._load_state(run_dir)
    tc = _blind_task(after_b, "C")
    assert tc["task_id"] in set(after_b["ai_batch_manifest"]["task_ids"])

    # C 轮经 record-ai-dispatch 独立窗口会话导入，无日志也通过
    record_ai_dispatch(
        run_dir, window_id="W-CC", session_id="S-CC", task_ids=[tc["task_id"]],
        batch_id=after_b["ai_batch_manifest"]["task_batch_ids"][tc["task_id"]],
    )
    rc = {**_structured_ai_payload(tc), "batch_id": after_b["ai_batch_manifest"]["task_batch_ids"][tc["task_id"]]}
    res_c = import_ai_results(run_dir, _write_rows(tmp_path / "cc.jsonl", [rc]))
    after_c = p._load_state(run_dir)
    assert tc["task_id"] in {v["task_id"] for v in after_c["structured_ai_validation"]["valid_results"]}, res_c.errors
    finalize_run(run_dir)


def test_互盲核验绑定具体任务批次与中文会话并拦未放行与跨运行登记(tmp_path: Path) -> None:
    from cashflow_direct.互盲执行证明 import verify_blind_execution

    packet = tmp_path / "包.jsonl"
    packet.write_text('{"task_id":"T1"}\n', encoding="utf-8")
    row = {"task_id": "T1", "component_id": "C1", "review_round": "A"}
    base_kw = dict(
        task_packets={"T1": packet}, result_rows={"T1": row}, result_path=tmp_path / "r.jsonl",
        batch_by_task={"T1": "B1"}, run_id="RUN-1",
    )
    assert not verify_blind_execution(**base_kw, windows=[{"window_id": "W1", "session_id": "S1", "task_ids": ["OTHER"], "batch_id": "B1"}])["T1"]["verified"]
    assert not verify_blind_execution(**base_kw, windows=[{"window_id": "W1", "session_id": "S1", "task_ids": ["T1"], "batch_id": "B2"}])["T1"]["verified"]
    assert not verify_blind_execution(**base_kw, windows=[{"window_id": "W1", "session_id": "S1"}])["T1"]["verified"]
    assert verify_blind_execution(**base_kw, windows=[{"window_id": "W1", "session_id": "会话甲", "task_ids": ["T1"]}])["T1"]["verified"]
    assert not verify_blind_execution(**base_kw, windows=[{"window_id": "W1", "session_id": "S1", "task_ids": ["T1"], "run_id": "RUN-OTHER"}])["T1"]["verified"]

    # 未放行 B 任务不得提前登记；跨运行派发记录不得用于核验
    run_dir = _start_1m_ai(tmp_path, "unreleased")
    state = p._load_state(run_dir)
    ta, tb = _blind_task(state, "A"), _blind_task(state, "B")
    with pytest.raises(ValueError, match="放行|批次"):
        record_ai_dispatch(run_dir, window_id="W-UB", session_id="S-UB", task_ids=[tb["task_id"]])

    ba = state["ai_batch_manifest"]["task_batch_ids"][ta["task_id"]]
    ra = {**_structured_ai_payload(ta), "batch_id": ba}
    ra_path = _write_rows(tmp_path / "ra_bind.jsonl", [ra])
    import_ai_results(run_dir, ra_path, execution_windows=[{"window_id": "W-ONLY", "session_id": "S-ONLY"}])
    assert ta["task_id"] not in {v["task_id"] for v in p._load_state(run_dir)["structured_ai_validation"]["valid_results"]}

    import_ai_results(run_dir, ra_path, execution_windows=[{"window_id": "W-BAD", "session_id": "S-BAD", "task_ids": [ta["task_id"]], "batch_id": "B-WRONG"}])
    assert ta["task_id"] not in {v["task_id"] for v in p._load_state(run_dir)["structured_ai_validation"]["valid_results"]}

    run_cross = _start_1m_ai(tmp_path, "cross_run_disp")
    cs = p._load_state(run_cross)
    cta = _blind_task(cs, "A")
    cs["ai_dispatches"] = [{
        "run_id": "OTHER-RUN", "window_id": "W-OTHER-RUN", "session_id": "S-OTHER-RUN",
        "task_ids": [cta["task_id"]], "batch_id": cs["ai_batch_manifest"]["task_batch_ids"][cta["task_id"]],
    }]
    p._save_state(run_cross, cs)
    cba = cs["ai_batch_manifest"]["task_batch_ids"][cta["task_id"]]
    cpath = _write_rows(tmp_path / "cross_a.jsonl", [{**_structured_ai_payload(cta), "batch_id": cba}])
    import_ai_results(run_cross, cpath)
    assert cta["task_id"] not in {v["task_id"] for v in p._load_state(run_cross)["structured_ai_validation"]["valid_results"]}

    # 中文会话标识经事前登记后直接核验通过（无平台日志）
    run_cn = _start_1m_ai(tmp_path, "cn_session")
    ns = p._load_state(run_cn)
    nta = _blind_task(ns, "A")
    nba = ns["ai_batch_manifest"]["task_batch_ids"][nta["task_id"]]
    record_ai_dispatch(run_cn, window_id="窗口甲", session_id="独立会话甲", task_ids=[nta["task_id"]], batch_id=nba)
    res_cn = import_ai_results(run_cn, _write_rows(tmp_path / "cn_a.jsonl", [{**_structured_ai_payload(nta), "batch_id": nba}]))
    assert nta["task_id"] in {v["task_id"] for v in p._load_state(run_cn)["structured_ai_validation"]["valid_results"]}, res_cn.errors


def test_128K科目摘要同包同错误结果二次导入给停止提示且保留已成功项(tmp_path: Path) -> None:
    wb_path = tmp_path / "科目重交.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "序时账"
    ws.append(["日期", "凭证号", "摘要", "科目编码", "科目", "借方", "贷方", "现流项目"])
    ws.append(["2026-01-01", "记-1", "支付设备款", "1002", "银行存款", None, 1000, "购建固定资产支付的现金"])
    ws.append(["2026-01-01", "记-1", "支付设备款", "2202", "应付账款_全新明细段XYZ", 1000, None, "购建固定资产支付的现金"])
    ws.append(["2026-01-02", "记-2", "支付服务费", "1002", "银行存款", None, 2000, "支付其他与经营活动有关的现金"])
    ws.append(["2026-01-02", "记-2", "支付尾款", "2202", "应付账款_神秘尾款段QWERT", 2000, None, "支付其他与经营活动有关的现金"])
    bal = wb.create_sheet("现金余额资料")
    bal.append(["项目", "金额"])
    bal.append(["期初现金及现金等价物余额", 0])
    bal.append(["期末现金及现金等价物余额", -3000])
    bal.append(["汇率变动对现金及现金等价物的影响", 0])
    wb.save(wb_path)
    wb.close()

    pre = run_preflight([wb_path], ("1000000", "750000", "50000"), tmp_path / "out_d", context_mode="128K")
    confirm_cash_scope(pre.run_dir, pre.recommended_cash_decisions)
    scan_accounts(pre.run_dir)
    run_dir = pre.run_dir
    state = p._load_state(run_dir)
    run_id = str(state["run_id"])
    tasks = state["account_dictionary"]["tasks"]
    trace = run_dir / "计算留痕数据"
    packet = trace / "科目语义待判断_第01批.jsonl"
    initialize(run_dir, "128K", "m", tmp_path / "bd", run_id=run_id)
    start_dispatch(run_dir, tasks[0]["task_id"], packet, "W-d", tmp_path / "bd", run_id=run_id)

    packet_ids = {
        json.loads(line)["task_id"]
        for line in packet.read_text(encoding="utf-8-sig").splitlines() if line.strip()
    }
    pts = [t for t in tasks if t["task_id"] in packet_ids][:2]
    assert len(pts) == 2
    good0 = {"task_id": pts[0]["task_id"], "account": pts[0]["account"], "node_concepts": [], "relations": []}
    bad1 = {"task_id": pts[1]["task_id"], "account": "错误科目路径不匹配", "node_concepts": [], "relations": []}
    mix_path = _write_rows(tmp_path / "科目好坏混合.jsonl", [good0, bad1])
    o1 = import_dictionary_results(run_dir, mix_path)
    assert o1["status"] == "AI 未完成"
    accepted1 = p._load_state(run_dir)["account_dictionary"]["valid_results"]
    o2 = import_dictionary_results(run_dir, mix_path)
    after2 = p._load_state(run_dir)["account_dictionary"]
    assert after2["valid_results"] == accepted1
    assert pts[1]["task_id"] in o2["missing_ids"]
    repeat_errs = [e for e in o2["errors"] if e.get("task_id") == pts[1]["task_id"]]
    assert repeat_errs and any("停止" in (e["reason"] + e["action"]) and "重复" in (e["reason"] + e["action"]) for e in repeat_errs), o2["errors"]

    good1 = {"task_id": pts[1]["task_id"], "account": pts[1]["account"], "node_concepts": [], "relations": []}
    rest = [t for t in tasks if t["task_id"] not in {good0["task_id"], good1["task_id"]}]
    all_rest = [good1, *[{"task_id": t["task_id"], "account": t["account"], "node_concepts": [], "relations": []} for t in rest]]
    o3 = import_dictionary_results(run_dir, _write_rows(tmp_path / "科目修正.jsonl", all_rest))
    assert o3["status"] == "科目语义已导入", o3

    # 摘要同包同错误结果二次导入
    swb = Workbook()
    sws = swb.active
    sws.append(["日期", "凭证号", "摘要", "科目编码", "科目", "借方", "贷方", "现流项目"])
    pairs = [("代甲方向乙方转处理尾款", "其他应收款_甲"), ("支付鉴定试验费", "管理费用_鉴定费"), ("收一笔说不清的往来款", "其他应收款_神秘")]
    for index, (summary, counterpart) in enumerate(pairs, 1):
        sws.append(["2026-01-01", f"记-{index}", summary, "1002", "银行存款", None, 1000, "收到其他与经营活动有关的现金"])
        sws.append(["2026-01-01", f"记-{index}", summary, "2202", counterpart, 1000, None, "收到其他与经营活动有关的现金"])
    sbal = swb.create_sheet("现金余额资料")
    sbal.append(["项目", "金额"])
    sbal.append(["期初现金及现金等价物余额", 0])
    sbal.append(["期末现金及现金等价物余额", -2000])
    sbal.append(["汇率变动对现金及现金等价物的影响", 0])
    sum_src = tmp_path / "摘要重交.xlsx"
    swb.save(sum_src)
    swb.close()
    pre_s = run_preflight([sum_src], ("1000000", "750000", "50000"), tmp_path / "out_s", context_mode="128K")
    confirm_cash_scope(pre_s.run_dir, pre_s.recommended_cash_decisions)
    mark_dictionary_complete(pre_s.run_dir)
    run_classification(pre_s.run_dir)
    run_s = pre_s.run_dir
    ss = p._load_state(run_s)
    rid_s = str(ss["run_id"])
    stasks = ss["summary_semantics"]["tasks"]
    spacket = run_s / "计算留痕数据" / "摘要语义待判断_第01批.jsonl"
    initialize(run_s, "128K", "m", tmp_path / "bs", run_id=rid_s)
    start_dispatch(run_s, stasks[0]["task_id"], spacket, "W-s", tmp_path / "bs", run_id=rid_s)

    sok = {"task_id": stasks[0]["task_id"], "summary": stasks[0]["summary"], "outcome": "source_insufficient", "spans": []}
    sbad = {
        "task_id": stasks[1]["task_id"], "summary": stasks[1]["summary"], "outcome": "resolved",
        "spans": [{"slot": "direction", "value": "inflow", "text": "原文里不存在", "start": 0, "end": 5}],
    }
    smix = _write_rows(tmp_path / "摘要好坏混合.jsonl", [sok, sbad])
    so1 = import_summary_results(run_s, smix)
    assert stasks[0]["task_id"] not in so1["missing_ids"]
    sres1 = p._load_state(run_s)["summary_semantics"]["results"]
    so2 = import_summary_results(run_s, smix)
    assert p._load_state(run_s)["summary_semantics"]["results"] == sres1
    assert stasks[1]["task_id"] in so2["missing_ids"]
    srepeat = [e for e in so2["errors"] if e.get("task_id") == stasks[1]["task_id"]]
    assert srepeat and any("停止" in (e["reason"] + e["action"]) and "重复" in (e["reason"] + e["action"]) for e in srepeat), so2["errors"]
