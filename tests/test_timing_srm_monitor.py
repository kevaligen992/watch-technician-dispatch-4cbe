"""Unit tests for timing_srm_monitor subpackage."""

from __future__ import annotations

import math
import unittest

from watch_calib_ab.timing_srm_monitor import TimingSrmMonitorService, WelfordOnlineTracker


class TestTimingSrmMonitor(unittest.TestCase):
    """Tests for Pearson chi-square SRM monitoring and Welford single-pass telemetry."""

    def setUp(self) -> None:
        self.monitor = TimingSrmMonitorService(alpha=0.01, eps=1e-12)

    def test_welford_large_1e5_offset_and_zero_variance_stability(self) -> None:
        offset_vals = [100001.2, 100001.5, 100001.8, 100002.1, 100001.4]
        stats = self.monitor.summarize_cohort(
            cohort_id="caliber_3235_offset_1e5",
            rate_errors_sec_day=offset_vals,
            rework_flags=[0, 0, 0, 0, 0],
        )
        expected_mean = sum(offset_vals) / len(offset_vals)
        expected_var = sum((x - expected_mean) ** 2 for x in offset_vals) / len(offset_vals)
        self.assertAlmostEqual(stats.mean, expected_mean, places=9)
        self.assertAlmostEqual(stats.variance, expected_var, places=9)
        self.assertGreaterEqual(stats.variance, 0.0)
        self.assertFalse(math.isnan(stats.std_dev))

        const_tracker = WelfordOnlineTracker("zero_var_cohort", eps=1e-12)
        const_tracker.extend([100000.0, 100000.0, 100000.0, 100000.0], [0, 0, 0, 0])
        const_stats = const_tracker.finalize()
        self.assertEqual(const_stats.variance, 0.0)
        self.assertTrue(const_stats.zero_variance_guarded)
        self.assertAlmostEqual(const_stats.std_dev, math.sqrt(1e-12), places=15)
        self.assertEqual(const_tracker.normalize(100000.0), 0.0)

    def test_srm_chi_square_detects_traffic_ratio_mismatch(self) -> None:
        res = self.monitor.evaluate_srm(
            layer_id="layer_complication_mutex",
            observed_counts={"control_baseline": 640, "master_craftsman_boost": 360},
            expected_ratios={"control_baseline": 0.5, "master_craftsman_boost": 0.5},
        )
        self.assertTrue(res.srm_detected)
        self.assertEqual(res.status_code, "SRM_ALERT")
        self.assertAlmostEqual(res.chi2_statistic, 78.4, places=4)
        self.assertLess(res.p_value, 0.01)

    def test_srm_balanced_traffic_passes_without_alert(self) -> None:
        res = self.monitor.evaluate_srm(
            layer_id="layer_ranker_ortho",
            observed_counts={"control_baseline": 506, "caliber_affinity_rerank": 494},
            expected_ratios={"control_baseline": 0.5, "caliber_affinity_rerank": 0.5},
        )
        self.assertFalse(res.srm_detected)
        self.assertEqual(res.status_code, "OK")
        self.assertGreater(res.p_value, 0.01)

    def test_welford_empty_cohort_safe_defaults(self) -> None:
        stats = self.monitor.summarize_cohort("empty_cohort", [])
        self.assertEqual(stats.count, 0)
        self.assertEqual(stats.rework_rate, 0.0)
        self.assertTrue(stats.zero_variance_guarded)
        self.assertFalse(math.isnan(stats.std_dev))

    def test_srm_rejects_negative_counts_or_unknown_arms(self) -> None:
        with self.assertRaises(ValueError):
            self.monitor.evaluate_srm(
                layer_id="l1",
                observed_counts={"control_baseline": -5, "treatment": 10},
                expected_ratios={"control_baseline": 0.5, "treatment": 0.5},
            )
        with self.assertRaises(ValueError):
            self.monitor.evaluate_srm(
                layer_id="l1",
                observed_counts={"unknown_arm": 10, "control_baseline": 10},
                expected_ratios={"control_baseline": 0.5, "treatment": 0.5},
            )

    def test_analyze_batch_combines_srm_and_cohorts(self) -> None:
        report = self.monitor.analyze_batch(
            srm_batches=[
                {
                    "layer_id": "layer_a",
                    "observed_counts": {"a": 600, "b": 400},
                    "expected_ratios": {"a": 0.5, "b": 0.5},
                }
            ],
            welford_cohorts=[
                {
                    "cohort_id": "c1",
                    "rate_errors_sec_day": [2.0, 4.0, 6.0],
                    "rework_flags": [0, 1, 0],
                }
            ],
        )
        self.assertTrue(report.has_srm_alert)
        self.assertEqual(len(report.cohort_stats), 1)
        self.assertAlmostEqual(report.cohort_stats[0].rework_rate, 1.0 / 3.0, places=6)


if __name__ == "__main__":
    unittest.main()
