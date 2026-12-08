"""Unit tests for horology_uplift_eval subpackage."""

from __future__ import annotations

import math
import unittest

from watch_calib_ab.horology_uplift_eval import HorologyUpliftEvalService, compute_brier_and_ece


class TestHorologyUpliftEval(unittest.TestCase):
    """Tests for treatment vs control horology uplift evaluation and empty/all-negative guards."""

    def setUp(self) -> None:
        self.evaluator = HorologyUpliftEvalService()

    def test_empty_cohort_and_all_negative_bucket_safe_handling(self) -> None:
        empty_res = self.evaluator.evaluate_cohort("empty_vintage_pocket", control=[], treatment=[])
        self.assertEqual(empty_res.status_code, "EMPTY_COHORT")
        self.assertFalse(empty_res.guardrail_passed)
        self.assertEqual(empty_res.rate_error_delta, 0.0)

        all_neg = self.evaluator.evaluate_cohort(
            "all_negative_tourbillon",
            control=[{"rate_error": 9.5, "rework": 1, "prob": 0.85}],
            treatment=[{"rate_error": 11.0, "rework": 1, "prob": 0.92}],
        )
        self.assertEqual(all_neg.status_code, "ALL_NEGATIVE_BUCKET")
        self.assertFalse(all_neg.guardrail_passed)
        self.assertEqual(all_neg.treatment_rework_rate, 1.0)
        self.assertFalse(math.isnan(all_neg.welch_z_score))

    def test_normal_uplift_improves_rate_error_and_passes_guardrail(self) -> None:
        res = self.evaluator.evaluate_cohort(
            "normal_caliber_3235",
            control=[
                {"rate_error": 3.0, "rework": 0, "prob": 0.12},
                {"rate_error": 3.5, "rework": 1, "prob": 0.35},
                {"rate_error": 2.7, "rework": 0, "prob": 0.10},
            ],
            treatment=[
                {"rate_error": 1.6, "rework": 0, "prob": 0.05},
                {"rate_error": 1.8, "rework": 0, "prob": 0.06},
                {"rate_error": 1.5, "rework": 0, "prob": 0.04},
            ],
        )
        self.assertEqual(res.status_code, "OK")
        self.assertTrue(res.guardrail_passed)
        self.assertLess(res.rate_error_delta, 0.0)
        self.assertLess(res.welch_z_score, 0.0)

    def test_rework_uplift_breach_flags_guardrail_breached(self) -> None:
        res = self.evaluator.evaluate_cohort(
            "chrono_breach",
            control=[
                {"rate_error": 2.0, "rework": 0, "prob": 0.05},
                {"rate_error": 2.2, "rework": 0, "prob": 0.05},
            ],
            treatment=[
                {"rate_error": 3.0, "rework": 1, "prob": 0.75},
                {"rate_error": 2.8, "rework": 0, "prob": 0.10},
            ],
        )
        self.assertEqual(res.status_code, "GUARDRAIL_BREACHED")
        self.assertFalse(res.guardrail_passed)

    def test_brier_and_ece_calibration_bounds(self) -> None:
        brier_empty, ece_empty = compute_brier_and_ece([])
        self.assertEqual(brier_empty, 0.0)
        self.assertEqual(ece_empty, 0.0)

    def test_evaluate_suite_empty_list_returns_empty_cohort(self) -> None:
        summary = self.evaluator.evaluate_suite([])
        self.assertEqual(summary.status_code, "EMPTY_COHORT")
        self.assertEqual(summary.valid_cohort_count, 0)

    def test_zero_variance_rates_do_not_produce_nan_welch_z(self) -> None:
        res = self.evaluator.evaluate_cohort(
            "constant_rates",
            control=[{"rate_error": 2.0, "rework": 0, "prob": 0.1}] * 3,
            treatment=[{"rate_error": 2.0, "rework": 0, "prob": 0.1}] * 3,
        )
        self.assertEqual(res.status_code, "OK")
        self.assertEqual(res.welch_z_score, 0.0)


if __name__ == "__main__":
    unittest.main()
