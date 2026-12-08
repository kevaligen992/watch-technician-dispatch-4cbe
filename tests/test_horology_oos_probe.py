"""Unit tests for horology_oos_probe subpackage."""

from __future__ import annotations

import unittest

from watch_calib_ab.caliber_ortho_matrix import CaliberOrthoMatrixService
from watch_calib_ab.horology_oos_probe import HorologyOosProbeService
from watch_calib_ab.horology_uplift_eval import HorologyUpliftEvalService
from watch_calib_ab.rework_cap_breaker import ReworkCapBreakerService
from watch_calib_ab.timing_srm_monitor import TimingSrmMonitorService


class TestHorologyOosProbe(unittest.TestCase):
    """Tests for OOD request sensitivity, permutation invariance, and SRM calibration probes."""

    def setUp(self) -> None:
        self.srm = TimingSrmMonitorService()
        self.breaker = ReworkCapBreakerService()
        self.uplift = HorologyUpliftEvalService()
        self.matrix = CaliberOrthoMatrixService()
        self.probe = HorologyOosProbeService(
            srm_monitor=self.srm,
            breaker_service=self.breaker,
            uplift_eval=self.uplift,
            matrix_service=self.matrix,
        )

    def test_oos_probe_flags_ood_requests_and_preserves_indist(self) -> None:
        requests = [
            {
                "request_id": "IN-1",
                "caliber_code": "3235",
                "risk_logits": [2.4, -0.3, -1.5],
                "rate_error_sec_day": 1.8,
                "rework_days": 13.5,
                "is_ood_expected": False,
            },
            {
                "request_id": "OOD-1",
                "caliber_code": "CAL89",
                "risk_logits": [500.0, 498.5, -500.0],
                "rate_error_sec_day": 28.5,
                "rework_days": 29.0,
                "is_ood_expected": True,
            },
        ]
        report = self.probe.run_probe(
            requests=requests,
            observed_arm_counts={"control_baseline": 502, "treatment": 498},
            expected_arm_ratios={"control_baseline": 0.5, "treatment": 0.5},
        )
        self.assertEqual(report.probe_count, 2)
        self.assertEqual(report.ood_rejection_count, 1)
        self.assertEqual(report.in_dist_acceptance_rate, 1.0)
        self.assertTrue(report.passed_safety_checks)

    def test_permutation_invariance_across_rotations(self) -> None:
        candidates = [
            {
                "exp_id": "exp_c",
                "layer_id": "l3",
                "layer_mode": "mutex",
                "mutex_domain": "dom",
                "assigned_arm": "arm_c",
                "priority_rank": 3,
                "layer_weight": 40,
            },
            {
                "exp_id": "exp_a",
                "layer_id": "l1",
                "layer_mode": "mutex",
                "mutex_domain": "dom",
                "assigned_arm": "arm_a",
                "priority_rank": 1,
                "layer_weight": 90,
            },
            {
                "exp_id": "exp_b",
                "layer_id": "l2",
                "layer_mode": "mutex",
                "mutex_domain": "dom",
                "assigned_arm": "arm_b",
                "priority_rank": 2,
                "layer_weight": 60,
            },
        ]
        res = self.probe.probe_permutation_invariance(candidates)
        self.assertTrue(res.consistent)
        self.assertEqual(res.canonical_winner_id, "exp_a")

    def test_bucket_uniformity_passes_srm_calibration(self) -> None:
        keys = [f"DISP-01:3235:REQ-{i:04d}" for i in range(400)]
        res = self.probe.probe_bucket_uniformity(
            layer_salt="salt_ranker_ortho_77c",
            routing_keys=keys,
            expected_ratios={"control_baseline": 0.5, "caliber_affinity_rerank": 0.5},
        )
        self.assertEqual(res.sample_size, 400)
        self.assertFalse(res.srm_detected)
        self.assertGreater(res.p_value, 0.01)

    def test_temperature_sensitivity_sweep_monotone(self) -> None:
        sweep = self.probe.sweep_temperature_sensitivity([2.4, -0.3, -1.5], [0.8, 1.35, 2.5])
        self.assertEqual(len(sweep), 3)
        self.assertGreater(sweep["T=0.80"], sweep["T=2.50"])

    def test_srm_alert_sets_safety_check_false(self) -> None:
        report = self.probe.run_probe(
            requests=[
                {
                    "request_id": "IN-1",
                    "caliber_code": "2824",
                    "risk_logits": [2.4, -0.3, -1.5],
                    "rate_error_sec_day": 1.8,
                    "rework_days": 14.0,
                }
            ],
            observed_arm_counts={"control_baseline": 700, "treatment": 300},
            expected_arm_ratios={"control_baseline": 0.5, "treatment": 0.5},
        )
        self.assertTrue(report.srm_alert_detected)
        self.assertFalse(report.passed_safety_checks)

    def test_empty_requests_or_candidates_raise_value_error(self) -> None:
        with self.assertRaises(ValueError):
            self.probe.run_probe([], {"a": 10, "b": 10}, {"a": 0.5, "b": 0.5})
        with self.assertRaises(ValueError):
            self.probe.probe_permutation_invariance([])


if __name__ == "__main__":
    unittest.main()
