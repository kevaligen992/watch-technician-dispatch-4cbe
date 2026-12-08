"""Unit tests for rework_cap_breaker subpackage."""

from __future__ import annotations

from decimal import Decimal, getcontext
import math
import unittest

from watch_calib_ab.rework_cap_breaker import (
    ReworkCapBreakerService,
    ReworkGuardrailPolicy,
    helmholtz_free_energy,
    shifted_logsumexp,
    shifted_softmax,
)


def _decimal_logsumexp_oracle(logits: list[float], temperature: float) -> float:
    getcontext().prec = 50
    temp = Decimal(str(temperature))
    scaled = [Decimal(str(x)) / temp for x in logits]
    m = max(scaled)
    acc = sum((val - m).exp() for val in scaled)
    return float(m + acc.ln())


class TestReworkCapBreaker(unittest.TestCase):
    """Tests for rework guardrail breaker, ±500 LogSumExp/Softmax, and Helmholtz OOD guard."""

    def setUp(self) -> None:
        self.breaker = ReworkCapBreakerService(
            policy=ReworkGuardrailPolicy(
                max_30d_rework_rate=0.065,
                max_relative_uplift=0.02,
                min_sample_size=30,
                baseline_rate=0.032,
                temperature=1.35,
                free_energy_threshold=-1.8,
                z_norm_threshold=4.2,
            ),
            initial_config_hash="cfg_v1",
        )

    def test_shifted_logsumexp_softmax_extreme_500_vs_decimal_oracle(self) -> None:
        pos_logits = [500.0, 498.5, -500.0]
        neg_logits = [-495.0, -497.0, -500.0]

        for logits in (pos_logits, neg_logits):
            lse = shifted_logsumexp(logits, temperature=1.35)
            oracle = _decimal_logsumexp_oracle(logits, temperature=1.35)
            self.assertLess(abs(lse - oracle), 1e-6)
            probs = shifted_softmax(logits, temperature=1.35)
            self.assertAlmostEqual(sum(probs), 1.0, places=9)
            self.assertTrue(all(math.isfinite(p) and 0.0 <= p <= 1.0 for p in probs))

    def test_helmholtz_free_energy_and_znorm_ood_rejection(self) -> None:
        in_dist = self.breaker.evaluate(
            exp_id="exp_caliber_skill_rank_v3",
            sample_size=120,
            rework_count=4,
            logits=[2.4, -0.3, -1.5],
            rate_error_sec_day=1.8,
            rework_days=13.5,
            config_hash="cfg_v1",
        )
        self.assertFalse(in_dist.ood_rejected)
        self.assertFalse(in_dist.tripped)
        self.assertEqual(in_dist.action, "KEEP_EXPERIMENT")

        ood_flat = self.breaker.evaluate(
            exp_id="exp_caliber_skill_rank_v3",
            sample_size=120,
            rework_count=4,
            logits=[0.05, 0.0, -0.05],
            rate_error_sec_day=1.9,
            rework_days=14.0,
            config_hash="cfg_v1",
        )
        self.assertGreater(helmholtz_free_energy([0.05, 0.0, -0.05], 1.35), -1.8)
        self.assertTrue(ood_flat.ood_rejected)
        self.assertTrue(ood_flat.tripped)
        self.assertEqual(ood_flat.fallback_arm, "control_baseline")

        ood_spike = self.breaker.evaluate(
            exp_id="exp_tourbillon_master_v1",
            sample_size=50,
            rework_count=1,
            logits=[500.0, 498.5, -500.0],
            rate_error_sec_day=28.5,
            rework_days=29.0,
            config_hash="cfg_v1",
        )
        self.assertTrue(ood_spike.ood_rejected)
        self.assertTrue(ood_spike.tripped)
        self.assertIn("OOD_TELEMETRY_ZNORM_EXCEEDED", ood_spike.trip_reasons)

    def test_rework_cap_breach_trips_back_to_control_baseline(self) -> None:
        decision = self.breaker.evaluate(
            exp_id="exp_chrono_bench_v2",
            sample_size=120,
            rework_count=18,
            logits=[2.5, -0.4, -1.6],
            baseline_rate=0.032,
            rate_error_sec_day=2.1,
            rework_days=14.5,
            config_hash="cfg_v1",
        )
        self.assertTrue(decision.tripped)
        self.assertEqual(decision.action, "TRIP_TO_CONTROL")
        self.assertEqual(decision.fallback_arm, "control_baseline")
        self.assertIn("REWORK_CAP_BREACHED", decision.trip_reasons)
        self.assertIn("REWORK_UPLIFT_EXCEEDED", decision.trip_reasons)

    def test_small_sample_under_min_threshold_does_not_trip_on_rate(self) -> None:
        decision = self.breaker.evaluate(
            exp_id="exp_small_batch",
            sample_size=10,
            rework_count=2,
            logits=[2.5, -0.4, -1.6],
            rate_error_sec_day=1.9,
            rework_days=14.0,
            config_hash="cfg_v1",
        )
        self.assertFalse(decision.tripped)
        self.assertEqual(decision.action, "KEEP_EXPERIMENT")

    def test_breaker_cache_hit_and_config_hash_invalidation(self) -> None:
        d1 = self.breaker.evaluate(
            exp_id="exp_cache",
            sample_size=100,
            rework_count=3,
            logits=[2.4, -0.3, -1.5],
            config_hash="cfg_v1",
        )
        d2 = self.breaker.evaluate(
            exp_id="exp_cache",
            sample_size=100,
            rework_count=3,
            logits=[2.4, -0.3, -1.5],
            config_hash="cfg_v1",
        )
        self.assertFalse(d1.cache_hit)
        self.assertTrue(d2.cache_hit)
        self.breaker.invalidate_cache("cfg_v2", reason="trip")
        d3 = self.breaker.evaluate(
            exp_id="exp_cache",
            sample_size=100,
            rework_count=3,
            logits=[2.4, -0.3, -1.5],
            config_hash="cfg_v2",
        )
        self.assertFalse(d3.cache_hit)

    def test_invalid_counts_and_non_finite_logits_raise(self) -> None:
        with self.assertRaises(ValueError):
            self.breaker.evaluate("exp_x", sample_size=10, rework_count=12, logits=[2.0, 0.0])
        with self.assertRaises(ValueError):
            shifted_logsumexp([1.0, float("inf")])


if __name__ == "__main__":
    unittest.main()
