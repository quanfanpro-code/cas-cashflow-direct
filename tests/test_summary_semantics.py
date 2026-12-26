from __future__ import annotations

import unittest
from pathlib import Path

from cashflow_direct.decision_policy import EvidenceQuality
from cashflow_direct.summary_semantics import (
    SummarySemanticResult,
    analyze_summary,
    build_summary_agent_task,
    load_summary_rules,
    merge_summary_agent_slots,
    validate_summary_batch,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class SummarySemanticsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = load_summary_rules(PROJECT_ROOT)

    def test_noise_is_marked_without_changing_original_offsets(self):
        text = "2026年3月支付成都工程投资有限公司差旅费1000元"
        result = analyze_summary(text, self.rules)
        self.assertEqual(text, result.summary)
        self.assertTrue(all(text[span.start : span.end] == span.text for span in result.spans))
        self.assertNotIn("CFI-07", result.candidate_item_ids)

    def test_subject_action_relation_is_not_split_into_two_cash_legs(self):
        result = analyze_summary("收到客户支付货款", self.rules)
        self.assertEqual(("CFO-01",), result.candidate_item_ids)
        self.assertEqual(
            ["收到"],
            [span.text for span in result.spans if span.slot == "cash_action"],
        )

    def test_sentence_initial_single_character_receipt_and_payment_are_symmetric(self):
        cases = {
            "收场地使用费": ("收", "inflow"),
            "4.1付广告制作费": ("付", "outflow"),
        }

        for summary, expected in cases.items():
            with self.subTest(summary=summary):
                result = analyze_summary(summary, self.rules)
                actions = [
                    span.text for span in result.spans if span.slot == "cash_action"
                ]
                self.assertIn(expected[0], actions)
                task = build_summary_agent_task(result)
                if task is not None:
                    self.assertNotIn("cash_action", task["unresolved_slots"])

    def test_one_action_with_two_objects_stays_ambiguous(self):
        result = analyze_summary("支付货款及设备款", self.rules)
        self.assertEqual({"CFO-04", "CFI-06"}, set(result.candidate_item_ids))
        self.assertIs(EvidenceQuality.WEAK, result.quality)

    def test_entity_type_does_not_invent_business_role(self):
        result = analyze_summary("支付张三往来款", self.rules)
        self.assertFalse(
            any(span.slot in {"employee", "shareholder", "customer"} for span in result.spans)
        )

    def test_authoritative_quality_examples(self):
        self.assertEqual(10, analyze_summary("付款", self.rules).quality.value)
        self.assertEqual(10, analyze_summary("支付某公司咨询费", self.rules).quality.value)
        tax = analyze_summary("缴纳税款", self.rules)
        self.assertEqual(("CFO-06",), tax.candidate_item_ids)
        self.assertEqual(25, tax.quality.value)
        asset = analyze_summary("支付设备购置款用于生产线建设", self.rules)
        self.assertEqual(("CFI-06",), asset.candidate_item_ids)
        self.assertEqual(45, asset.quality.value)

    def test_purchase_borrow_and_repay_are_not_decisive_by_themselves(self):
        cases = {
            "支付采购货款": ("CFO-04",),
            "收到银行借款": ("CFF-02",),
            "支付偿还借款": ("CFF-04",),
        }
        for summary, candidate in cases.items():
            with self.subTest(summary=summary):
                result = analyze_summary(summary, self.rules)
                self.assertEqual(candidate, result.candidate_item_ids)
                self.assertLess(result.quality.value, 45)

    def test_wage_account_phrase_does_not_become_staff_compensation(self):
        for summary in (
            "付农民工资专用账户款",
            "转农民工工资专户资金",
            "支付工资保证金",
        ):
            with self.subTest(summary=summary):
                result = analyze_summary(summary, self.rules)
                self.assertNotIn("CFO-05", result.candidate_item_ids)
                self.assertLess(result.quality.value, 45)

    def test_external_service_relationships_use_purpose_instead_of_service_word(self):
        expected = {
            "支付生产线产品检测费": ("CFO-04",),
            "支付管理咨询费": ("CFO-07",),
            "支付客户项目设备安装服务费": ("CFO-04",),
            "支付委外加工费": ("CFO-04",),
            "支付设备日常维修费": ("CFO-07",),
        }
        for summary, candidate in expected.items():
            with self.subTest(summary=summary):
                result = analyze_summary(summary, self.rules)
                self.assertEqual(candidate, result.candidate_item_ids)
                self.assertIs(EvidenceQuality.STRONG, result.quality)

        generic = analyze_summary("支付外部物流运输费", self.rules)
        self.assertEqual({"CFO-04", "CFO-07"}, set(generic.candidate_item_ids))
        self.assertIs(EvidenceQuality.WEAK, generic.quality)

    def test_installation_and_utility_purpose_bind_to_the_business_object(self):
        asset = analyze_summary("支付自有设备安装改造款", self.rules)
        production_power = analyze_summary("支付生产用电费", self.rules)
        office_power = analyze_summary("支付办公用电费", self.rules)
        generic_power = analyze_summary("支付电费", self.rules)

        self.assertEqual(("CFI-06",), asset.candidate_item_ids)
        self.assertIs(EvidenceQuality.STRONG, asset.quality)
        self.assertEqual(("CFO-04",), production_power.candidate_item_ids)
        self.assertIs(EvidenceQuality.STRONG, production_power.quality)
        self.assertEqual(("CFO-07",), office_power.candidate_item_ids)
        self.assertIs(EvidenceQuality.STRONG, office_power.quality)
        self.assertNotIn("CFO-04", generic_power.candidate_item_ids)
        self.assertLess(generic_power.quality.value, 45)

    def test_individual_tax_uses_the_service_object(self) -> None:
        wage = analyze_summary("缴纳工资个税", self.rules)
        equity_incentive = analyze_summary("缴纳股权激励个税", self.rules)
        dividend = analyze_summary("缴纳分红个税", self.rules)
        generic = analyze_summary("缴纳个人所得税", self.rules)

        self.assertEqual(("CFO-05",), wage.candidate_item_ids)
        self.assertEqual(("CFO-05",), equity_incentive.candidate_item_ids)
        self.assertEqual(("CFF-05",), dividend.candidate_item_ids)
        self.assertTrue(
            all(
                result.quality is EvidenceQuality.STRONG
                for result in (wage, equity_incentive, dividend)
            )
        )
        self.assertNotEqual(("CFO-05",), generic.candidate_item_ids)

    def test_employee_advance_return_does_not_become_financing_borrowing(self):
        for summary in (
            "收到员工退回借款",
            "收回职工借支",
            "收到员工备用金退回",
        ):
            with self.subTest(summary=summary):
                result = analyze_summary(summary, self.rules)
                self.assertNotIn("CFF-02", result.candidate_item_ids)
                self.assertIn("CFO-03", result.candidate_item_ids)

    def test_equipment_purchase_is_not_monopolized_by_goods_word(self):
        result = analyze_summary("支付设备采购货款", self.rules)
        self.assertNotEqual(("CFO-04",), result.candidate_item_ids)
        self.assertIn("CFI-06", result.candidate_item_ids)

    def test_individual_tax_needs_an_employee_service_object(self):
        for summary in (
            "缴纳分红个税",
            "代缴股权转让个人所得税",
            "缴纳个人所得税",
        ):
            with self.subTest(summary=summary):
                result = analyze_summary(summary, self.rules)
                self.assertFalse(
                    result.candidate_item_ids == ("CFO-05",)
                    and result.quality is EvidenceQuality.STRONG
                )

        employee = analyze_summary("支付本公司员工本月工资薪金", self.rules)
        self.assertEqual(("CFO-05",), employee.candidate_item_ids)
        self.assertIs(EvidenceQuality.STRONG, employee.quality)

    def test_completed_refund_is_an_ordinary_semantic_relation(self):
        result = analyze_summary("收到员工退回备用金", self.rules)
        self.assertTrue(any(span.slot == "refund" for span in result.spans))
        self.assertIn(result.quality.value, {25, 45})

    def test_conditional_refund_is_capped_at_weak(self):
        self.assertLessEqual(analyze_summary("其中部分以后原路返回", self.rules).quality.value, 10)

    def test_invoice_context_does_not_invent_cash_action(self):
        result = analyze_summary("电费发票进项", self.rules)
        self.assertFalse(any(span.slot == "cash_action" for span in result.spans))
        self.assertEqual((), result.candidate_item_ids)

    def test_long_object_phrase_does_not_swallow_its_cash_action(self):
        result = analyze_summary("偿还银行借款本金", self.rules)

        self.assertEqual(("CFF-04",), result.candidate_item_ids)
        self.assertEqual(45, result.quality.value)
        self.assertIn("cash_action", {span.slot for span in result.spans})
        self.assertIn("business_object", {span.slot for span in result.spans})

    def test_agent_only_receives_unresolved_language_slots(self):
        resolved = analyze_summary("缴纳税款", self.rules)
        self.assertIsNone(build_summary_agent_task(resolved))
        unresolved = analyze_summary("代甲方向乙方转处理尾款", self.rules)
        task = build_summary_agent_task(unresolved)
        self.assertIsNotNone(task)
        self.assertEqual(
            {
                "task_id",
                "summary",
                "unresolved_slots",
                "unexplained_spans",
                "allowed_slots",
                "allowed_outcomes",
                "instruction",
            },
            set(task or {}),
        )

    def test_unexplained_business_phrases_are_sent_to_the_summary_agent(self):
        for summary, expected_text in (
            ("支付外部安装劳务费", "外部安装劳务费"),
            ("支付鉴定试验费", "鉴定试验费"),
            ("支付打孔加工费", "打孔加工费"),
        ):
            with self.subTest(summary=summary):
                result = analyze_summary(summary, self.rules)

                self.assertEqual("needs_agent", result.status)
                self.assertIn(
                    expected_text,
                    "".join(span.text for span in result.unexplained_spans),
                )
                self.assertIsNotNone(build_summary_agent_task(result))

    def test_names_numbers_and_a_bare_payment_suffix_do_not_trigger_the_agent(self):
        result = analyze_summary(
            "2026年3月支付成都工程投资有限公司款1000元，合同ABCD1234",
            self.rules,
        )

        self.assertEqual("rule_complete", result.status)
        self.assertEqual((), result.unexplained_spans)
        self.assertIsNone(build_summary_agent_task(result))

    def test_common_expenses_and_reimbursement_are_completed_by_fixed_rules(self):
        for summary in ("支付张三报销快递费", "支付打的费", "支付物业费"):
            with self.subTest(summary=summary):
                result = analyze_summary(summary, self.rules)

                self.assertEqual("rule_complete", result.status)
                self.assertEqual(("CFO-07",), result.candidate_item_ids)
                self.assertLess(result.quality.value, 45)

    def test_property_fee_uses_cash_action_to_distinguish_receipt_from_payment(self):
        receipt = analyze_summary(
            "收3-6月物业费，四川东方农博酒店有限责任公司",
            self.rules,
        )
        payment = analyze_summary("支付物业费", self.rules)

        self.assertEqual(("CFO-01",), receipt.candidate_item_ids)
        self.assertEqual(("CFO-07",), payment.candidate_item_ids)

    def test_employee_welfare_is_fixed_but_unclassified_rent_uses_the_agent(self):
        welfare = analyze_summary("支付员工福利", self.rules)
        rent = analyze_summary("收到某单位转入房租", self.rules)

        self.assertEqual("rule_complete", welfare.status)
        self.assertEqual(("CFO-05",), welfare.candidate_item_ids)
        self.assertEqual("needs_agent", rent.status)
        self.assertIn("房租", "".join(span.text for span in rent.unexplained_spans))

    def test_organization_suffix_and_clear_goods_sales_do_not_trigger_the_agent(self):
        result = analyze_summary(
            "收到中国北方车辆研究所电汇商品销售款",
            self.rules,
        )
        design_institute = analyze_summary(
            "收到中国长峰机电技术研究设计院电汇商品销售款",
            self.rules,
        )

        self.assertEqual("rule_complete", result.status)
        self.assertEqual(("CFO-01",), result.candidate_item_ids)
        self.assertIsNone(build_summary_agent_task(result))
        self.assertEqual("rule_complete", design_institute.status)
        self.assertEqual(("CFO-01",), design_institute.candidate_item_ids)

    def test_common_communication_union_and_environmental_tax_use_fixed_rules(self):
        expected = {
            "支付单位电话费": ("CFO-07",),
            "支付工会经费": ("CFO-05",),
            "支付职工薪酬": ("CFO-05",),
            "支付员工薪酬": ("CFO-05",),
            "缴纳环保税": ("CFO-06",),
        }
        for summary, candidate in expected.items():
            with self.subTest(summary=summary):
                result = analyze_summary(summary, self.rules)

                self.assertEqual("rule_complete", result.status)
                self.assertEqual(candidate, result.candidate_item_ids)

    def test_anonymized_placeholder_does_not_trigger_the_agent(self):
        for summary in ("匿名销售收款", "匿名采购付款"):
            with self.subTest(summary=summary):
                result = analyze_summary(summary, self.rules)

                self.assertEqual("rule_complete", result.status)
                self.assertEqual((), result.unexplained_spans)

    def test_agent_must_explain_every_remaining_business_phrase(self):
        summary = "支付外部安装劳务费并支付鉴定试验费"
        unresolved = analyze_summary(summary, self.rules)
        start = summary.index("外部安装劳务费")

        with self.assertRaisesRegex(ValueError, "仍未完成"):
            merge_summary_agent_slots(
                unresolved,
                {
                    "outcome": "resolved",
                    "spans": [
                        {
                            "slot": "business_object",
                            "value": "generic_service",
                            "text": "外部安装劳务费",
                            "start": start,
                            "end": start + len("外部安装劳务费"),
                        }
                    ],
                },
                self.rules,
            )

    def test_agent_can_finish_one_unexplained_business_phrase(self):
        summary = "支付鉴定试验费"
        unresolved = analyze_summary(summary, self.rules)
        start = summary.index("鉴定试验费")

        merged = merge_summary_agent_slots(
            unresolved,
            {
                "outcome": "resolved",
                "spans": [
                    {
                        "slot": "business_object",
                        "value": "ambiguous_external_service",
                        "text": "鉴定试验费",
                        "start": start,
                        "end": start + len("鉴定试验费"),
                    }
                ],
            },
            self.rules,
        )

        self.assertEqual("agent_complete", merged.status)
        self.assertEqual((), merged.unexplained_spans)
        self.assertEqual({"CFO-04", "CFO-07"}, set(merged.candidate_item_ids))

    def test_agent_can_record_that_the_source_is_still_insufficient(self):
        unresolved = analyze_summary("支付鉴定试验费", self.rules)

        merged = merge_summary_agent_slots(
            unresolved,
            {"outcome": "source_insufficient", "spans": []},
            self.rules,
        )

        self.assertEqual("agent_insufficient", merged.status)
        self.assertEqual((), merged.candidate_item_ids)
        self.assertIs(EvidenceQuality.INVALID, merged.quality)
        self.assertTrue(merged.unexplained_spans)

    def test_organization_name_does_not_create_a_second_cash_action(self):
        result = analyze_summary("收到支付宝支付科技有限公司款，验资", self.rules)

        self.assertEqual("needs_agent", result.status)
        self.assertEqual(
            ["收到"],
            [span.text for span in result.spans if span.slot == "cash_action"],
        )

    def test_refund_relation_after_receipt_is_not_a_second_cash_leg(self):
        result = analyze_summary("收到周杰退回备用金", self.rules)

        self.assertEqual("rule_complete", result.status)
        self.assertEqual(
            ["收到"],
            [span.text for span in result.spans if span.slot == "cash_action"],
        )
        self.assertTrue(any(span.slot == "refund" for span in result.spans))

    def test_purpose_wording_does_not_create_a_second_cash_leg(self):
        result = analyze_summary(
            "6.6支付陈思韬报5.29-5.30出差资阳沟通回款挂账住宿费",
            self.rules,
        )

        self.assertEqual("rule_complete", result.status)
        self.assertEqual(
            ["支付"],
            [span.text for span in result.spans if span.slot == "cash_action"],
        )

    def test_account_label_and_noun_do_not_create_cash_actions(self):
        result = analyze_summary(
            "收到资金集中收付管理中心第十六支出户款，项目回款",
            self.rules,
        )
        compensation = analyze_summary("收到虎文辉赔付款", self.rules)

        self.assertEqual("rule_complete", result.status)
        self.assertEqual("rule_complete", compensation.status)
        self.assertEqual(
            ["收到", "回款"],
            [span.text for span in result.spans if span.slot == "cash_action"],
        )
        self.assertEqual(
            ["收到"],
            [span.text for span in compensation.spans if span.slot == "cash_action"],
        )

    def test_current_payment_is_separated_from_history_and_future_terms(self):
        result = analyze_summary(
            "付设备验收款，合同前期已支付30%，尾款一年后支付",
            self.rules,
        )

        self.assertEqual("needs_agent", result.status)
        self.assertEqual(
            ["付"],
            [span.text for span in result.spans if span.slot == "cash_action"],
        )

    def test_travel_purpose_collection_is_not_a_second_cash_leg(self):
        result = analyze_summary(
            "付任映燃报销出差包头，核对账务，跟进项目合同及四季度回款事宜住宿",
            self.rules,
        )

        self.assertEqual("rule_complete", result.status)
        self.assertEqual(
            ["付"],
            [span.text for span in result.spans if span.slot == "cash_action"],
        )

    def test_receiving_an_invoice_is_document_context_not_cash_inflow(self):
        result = analyze_summary("付报销款，收到火车票发票", self.rules)
        missing_invoice = analyze_summary("付单位电话费，发票暂未取得", self.rules)

        self.assertEqual("rule_complete", result.status)
        self.assertEqual("rule_complete", missing_invoice.status)
        self.assertEqual(
            ["付"],
            [span.text for span in result.spans if span.slot == "cash_action"],
        )
        self.assertEqual(
            ["付"],
            [span.text for span in missing_invoice.spans if span.slot == "cash_action"],
        )

    def test_entertainment_expense_does_not_create_a_conditional_marker(self):
        result = analyze_summary("付出差招待费", self.rules)

        self.assertFalse(any(span.slot == "conditional" for span in result.spans))

    def test_penalty_candidate_respects_the_cash_action(self):
        received = analyze_summary("收到客户罚款", self.rules)
        paid = analyze_summary("支付税收滞纳金", self.rules)
        action_missing = analyze_summary("罚款", self.rules)

        self.assertEqual(("CFO-03",), received.candidate_item_ids)
        self.assertEqual(("CFO-07",), paid.candidate_item_ids)
        self.assertEqual(("CFO-03", "CFO-07"), action_missing.candidate_item_ids)
        self.assertEqual(EvidenceQuality.WEAK, action_missing.quality)

    def test_agent_cannot_return_accounting_decision_fields(self):
        unresolved = analyze_summary("代甲方向乙方转处理尾款", self.rules)
        with self.assertRaisesRegex(ValueError, "不得返回"):
            merge_summary_agent_slots(
                unresolved,
                {"item_id": "CFO-07", "spans": []},
                self.rules,
            )

    def test_batch_rejects_degenerate_results(self):
        empty = SummarySemanticResult(
            "摘要甲",
            "rule_complete",
            (),
            (),
            EvidenceQuality.INVALID,
            "占位",
        )
        with self.assertRaisesRegex(ValueError, "整批摘要语义退化"):
            validate_summary_batch((empty,), ("摘要甲",))

    def test_batch_accepts_rule_complete_invalid_result_with_real_rule_spans(self):
        limited = analyze_summary("招聘员工点咖啡", self.rules)

        self.assertEqual("rule_complete", limited.status)
        self.assertEqual(EvidenceQuality.INVALID, limited.quality)
        self.assertTrue(limited.spans)
        validate_summary_batch((limited,), (limited.summary,))

    def test_batch_accepts_source_insufficient_without_fixed_rule_spans(self):
        unresolved = analyze_summary("地下电动铲运机评估费", self.rules)
        insufficient = merge_summary_agent_slots(
            unresolved,
            {"outcome": "source_insufficient", "spans": []},
            self.rules,
        )

        validate_summary_batch((insufficient,), (insufficient.summary,))

    def test_batch_accepts_source_insufficient_with_only_unresolved_clause_binding(self):
        unresolved = analyze_summary("收预授权测试款，富友支付", self.rules)

        self.assertEqual(("clause_binding",), unresolved.unresolved_slots)
        self.assertEqual((), unresolved.unexplained_spans)

        insufficient = merge_summary_agent_slots(
            unresolved,
            {"outcome": "source_insufficient", "spans": []},
            self.rules,
        )

        validate_summary_batch((insufficient,), (insufficient.summary,))

    def test_batch_accepts_invalid_summary_next_to_source_insufficient(self):
        invalid = analyze_summary("", self.rules)
        unresolved = analyze_summary("地下电动铲运机评估费", self.rules)
        insufficient = merge_summary_agent_slots(
            unresolved,
            {"outcome": "source_insufficient", "spans": []},
            self.rules,
        )

        validate_summary_batch(
            (invalid, insufficient),
            (invalid.summary, insufficient.summary),
        )

    def test_plain_current_account_wording_is_settlement_only_without_candidates(self):
        # “付往来款”“收往来款”只是普通结算用语：不形成经营收支候选或归类得分，
        # 原文仍被识别为往来款词条，也不需要摘要Agent补充。
        for summary in ("付往来款", "收往来款"):
            with self.subTest(summary=summary):
                result = analyze_summary(summary, self.rules)
                self.assertEqual("rule_complete", result.status)
                self.assertEqual((), result.candidate_item_ids)
                self.assertTrue(
                    any(span.text == "往来款" for span in result.spans)
                )
                self.assertIsNone(build_summary_agent_task(result))

        # 明确写出活动属性的往来款继续按具体语义处理，保留投资、筹资候选。
        investing = analyze_summary("支付投资活动往来款", self.rules)
        self.assertEqual(("CFI-09",), investing.candidate_item_ids)
        financing = analyze_summary("支付筹资活动往来款", self.rules)
        self.assertEqual(("CFF-06",), financing.candidate_item_ids)

    def test_rule_file_covers_all_statement_leaf_items(self):
        covered = {
            item_id
            for rule in self.rules["candidate_rules"]
            for item_id in rule["candidate_item_ids"]
        }
        self.assertEqual(
            {
                "CFO-01", "CFO-02", "CFO-03", "CFO-04", "CFO-05", "CFO-06", "CFO-07",
                "CFI-01", "CFI-02", "CFI-03", "CFI-04", "CFI-05", "CFI-06", "CFI-07",
                "CFI-08", "CFI-09", "CFF-01", "CFF-02", "CFF-03", "CFF-04", "CFF-05",
                "CFF-06",
            },
            covered,
        )


if __name__ == "__main__":
    unittest.main()
