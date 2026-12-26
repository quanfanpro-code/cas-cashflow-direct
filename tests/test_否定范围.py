from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest import mock

from cashflow_direct.summary_semantics import (
    analyze_summary,
    load_summary_rules,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class NegationScopeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        with mock.patch.dict(os.environ, {"CAS_CASHFLOW_DICTIONARY_MATCHING": "on"}):
            cls.rules = load_summary_rules(PROJECT_ROOT)

    def assert_offsets_preserved(self, summary: str, result) -> None:
        self.assertEqual(summary, result.summary)
        self.assertTrue(
            all(summary[span.start : span.end] == span.text for span in result.spans)
        )

    def test_bu_negated_payments_and_receipts_do_not_form_cash_candidates(self):
        cases = {
            "不支付设备款": ("不", 0, 1, "支付"),
            "不再支付设备款": ("不再", 0, 2, "支付"),
            "不予支付货款": ("不予", 0, 2, "支付"),
            "不收取货款": ("不", 0, 1, "收取"),
        }
        for summary, (neg_text, neg_start, neg_end, action_text) in cases.items():
            with self.subTest(summary=summary):
                result = analyze_summary(summary, self.rules)
                self.assert_offsets_preserved(summary, result)
                self.assertEqual((), result.candidate_item_ids)
                self.assertEqual(0, result.quality.value)
                self.assertFalse(
                    any(span.slot == "cash_action" for span in result.spans)
                )
                self.assertIn(
                    (neg_text, neg_start, neg_end),
                    [
                        (span.text, span.start, span.end)
                        for span in result.spans
                        if span.slot == "negation"
                    ],
                )
                self.assertIn(
                    action_text,
                    [
                        span.text
                        for span in result.spans
                        if span.slot == "cash_action_negated"
                    ],
                )

    def test_negated_first_clause_leaves_only_equipment_candidate(self):
        summary = "本次不支付货款，只支付自用设备款"
        result = analyze_summary(summary, self.rules)
        self.assert_offsets_preserved(summary, result)
        self.assertEqual(("CFI-06",), result.candidate_item_ids)
        self.assertEqual(
            [("支付", summary.index("只支付") + 1, summary.index("只支付") + 3)],
            [
                (span.text, span.start, span.end)
                for span in result.spans
                if span.slot == "cash_action"
            ],
        )

    def test_wuxi_place_name_does_not_negate_payment(self):
        summary = "无锡支付自用设备款"
        result = analyze_summary(summary, self.rules)
        self.assert_offsets_preserved(summary, result)
        self.assertEqual(("CFI-06",), result.candidate_item_ids)
        self.assertEqual(25, result.quality.value)
        self.assertFalse(any(span.slot == "negation" for span in result.spans))
        self.assertIn(
            "支付",
            [span.text for span in result.spans if span.slot == "cash_action"],
        )

    def test_un_related_single_character_gap_does_not_negate(self):
        for summary in ("无由支付自用设备款", "未来支付自用设备款"):
            with self.subTest(summary=summary):
                result = analyze_summary(summary, self.rules)
                self.assertIn("CFI-06", result.candidate_item_ids)
                self.assertFalse(
                    any(span.slot == "negation" for span in result.spans)
                )

    def test_negation_with_actual_modifier_remains_effective(self):
        cases = {
            "未实际收到税费返还": ("收到", 3, 5),
            "并未实际支付设备款": ("支付", 4, 6),
        }
        for summary, (action_text, start, end) in cases.items():
            with self.subTest(summary=summary):
                result = analyze_summary(summary, self.rules)
                self.assert_offsets_preserved(summary, result)
                self.assertEqual((), result.candidate_item_ids)
                self.assertIn(
                    (action_text, start, end),
                    [
                        (span.text, span.start, span.end)
                        for span in result.spans
                        if span.slot == "cash_action_negated"
                    ],
                )

    def test_protected_and_unrelated_negation_contexts_are_unchanged(self):
        expected_candidates = {
            "支付非标自用设备款": ("CFI-06",),
            "支付不锈钢材料款": ("CFO-04",),
            "已支付自用设备款，未收到发票": ("CFI-06",),
            "未收到发票，已支付自用设备款": ("CFI-06",),
            "未分配利润": (),
        }
        for summary, expected in expected_candidates.items():
            with self.subTest(summary=summary):
                result = analyze_summary(summary, self.rules)
                self.assert_offsets_preserved(summary, result)
                self.assertEqual(expected, result.candidate_item_ids)
                if "发票" in summary:
                    self.assertIn(
                        "支付",
                        [span.text for span in result.spans if span.slot == "cash_action"],
                    )
                    self.assertFalse(
                        any(
                            span.slot == "cash_action_negated" and span.text == "支付"
                            for span in result.spans
                        )
                    )
                else:
                    self.assertFalse(
                        any(span.slot == "negation" for span in result.spans)
                    )
                if expected:
                    self.assertEqual(25, result.quality.value)

    def test_keyword_switch_off_bypasses_scoped_negation(self):
        with mock.patch.dict(os.environ, {"CAS_CASHFLOW_DICTIONARY_MATCHING": "off"}):
            off_rules = load_summary_rules(PROJECT_ROOT)
        summary = "未支付设备款"
        on_result = analyze_summary(summary, self.rules)
        off_result = analyze_summary(summary, off_rules)
        self.assertIs(False, off_rules["keyword_matching_enabled"])
        self.assertEqual((), on_result.candidate_item_ids)
        self.assertEqual("needs_agent", off_result.status)
        self.assertEqual((), off_result.candidate_item_ids)
        self.assertFalse(
            any("negated" in span.slot or span.slot == "negation" for span in off_result.spans)
        )


if __name__ == "__main__":
    unittest.main()
