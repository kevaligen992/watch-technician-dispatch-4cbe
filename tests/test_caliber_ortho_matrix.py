"""Unit tests for caliber_ortho_matrix subpackage."""

from __future__ import annotations

import unittest

from watch_calib_ab.caliber_ortho_matrix import CaliberOrthoMatrixService, LayerCandidateExp


class TestCaliberOrthoMatrix(unittest.TestCase):
    """Tests for order-invariant layer conflict arbitration and config_hash caching."""

    def _sample_candidates(self) -> list[LayerCandidateExp]:
        return [
            LayerCandidateExp(
                exp_id="exp_chrono_bench_v2",
                layer_id="layer_chronograph_train",
                layer_mode="mutex",
                mutex_domain="high_complication_dispatch",
                assigned_arm="chrono_specialist_rerank",
                bucket_id=1200,
                priority_rank=2,
                layer_weight=85,
            ),
            LayerCandidateExp(
                exp_id="exp_tourbillon_master_v1",
                layer_id="layer_complication_mutex",
                layer_mode="mutex",
                mutex_domain="high_complication_dispatch",
                assigned_arm="master_craftsman_boost",
                bucket_id=4500,
                priority_rank=1,
                layer_weight=100,
            ),
            LayerCandidateExp(
                exp_id="exp_caliber_skill_rank_v3",
                layer_id="layer_ranker_ortho",
                layer_mode="orthogonal",
                mutex_domain="ranker_slot",
                assigned_arm="caliber_affinity_rerank",
                bucket_id=6200,
                priority_rank=10,
                layer_weight=70,
            ),
        ]

    def test_priority_arbitration_invariant_to_candidate_order(self) -> None:
        svc = CaliberOrthoMatrixService(initial_config_hash="cfg_v1")
        cands = self._sample_candidates()
        res_forward = svc.arbitrate(cands, config_hash="cfg_v1")
        svc.invalidate_cache("cfg_v1_fresh", reason="reset")
        res_reversed = svc.arbitrate(list(reversed(cands)), config_hash="cfg_v1_fresh")
        svc.invalidate_cache("cfg_v1_rot", reason="reset")
        res_rotated = svc.arbitrate([cands[1], cands[2], cands[0]], config_hash="cfg_v1_rot")

        self.assertIsNotNone(res_forward.primary_winner)
        self.assertEqual(res_forward.primary_winner.exp_id, "exp_tourbillon_master_v1")
        self.assertEqual(res_reversed.primary_winner.exp_id, "exp_tourbillon_master_v1")
        self.assertEqual(res_rotated.primary_winner.exp_id, "exp_tourbillon_master_v1")
        self.assertEqual(res_forward.signature, res_reversed.signature)
        self.assertEqual(
            [s.exp_id for s in res_forward.selected_experiments],
            [s.exp_id for s in res_reversed.selected_experiments],
        )

    def test_orthogonal_domains_coexist_while_mutex_picks_one(self) -> None:
        svc = CaliberOrthoMatrixService(initial_config_hash="cfg_v1")
        res = svc.arbitrate(self._sample_candidates(), config_hash="cfg_v1")
        self.assertEqual(len(res.mutex_winners), 1)
        self.assertEqual(res.mutex_winners[0].exp_id, "exp_tourbillon_master_v1")
        self.assertEqual(len(res.orthogonal_slots), 1)
        self.assertEqual(res.orthogonal_slots[0].exp_id, "exp_caliber_skill_rank_v3")
        self.assertEqual(len(res.suppressed_conflicts), 1)
        self.assertEqual(res.suppressed_conflicts[0].suppressed_exp_id, "exp_chrono_bench_v2")
        self.assertEqual(res.suppressed_conflicts[0].reason, "MUTEX_PRIORITY_OVERRIDDEN")

    def test_config_hash_cache_hit_and_invalidation(self) -> None:
        svc = CaliberOrthoMatrixService(initial_config_hash="cfg_v1")
        cands = self._sample_candidates()
        first = svc.arbitrate(cands, config_hash="cfg_v1")
        second = svc.arbitrate(list(reversed(cands)), config_hash="cfg_v1")
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)
        self.assertEqual(svc.cache_stats().hits, 1)

        removed = svc.invalidate_cache("cfg_v2", reason="policy_rollout")
        self.assertEqual(removed, 1)
        third = svc.arbitrate(cands, config_hash="cfg_v2")
        self.assertFalse(third.cache_hit)
        self.assertEqual(third.config_hash, "cfg_v2")

    def test_inactive_candidates_suppressed_with_reason(self) -> None:
        svc = CaliberOrthoMatrixService(initial_config_hash="cfg_v1")
        cands = [
            LayerCandidateExp(
                exp_id="exp_tripped",
                layer_id="layer_1",
                layer_mode="mutex",
                mutex_domain="d1",
                assigned_arm="arm_1",
                bucket_id=10,
                priority_rank=1,
                layer_weight=90,
                status="TRIPPED",
            ),
            LayerCandidateExp(
                exp_id="exp_backup",
                layer_id="layer_2",
                layer_mode="mutex",
                mutex_domain="d1",
                assigned_arm="arm_2",
                bucket_id=20,
                priority_rank=2,
                layer_weight=50,
                status="ACTIVE",
            ),
        ]
        res = svc.arbitrate(cands, config_hash="cfg_v1")
        self.assertEqual(res.primary_winner.exp_id, "exp_backup")
        self.assertTrue(any(s.reason == "INACTIVE_STATUS_TRIPPED" for s in res.suppressed_conflicts))

    def test_tie_breaker_by_weight_and_exp_id(self) -> None:
        svc = CaliberOrthoMatrixService(initial_config_hash="cfg_v1")
        cands = [
            {
                "exp_id": "exp_b",
                "layer_id": "l_b",
                "layer_mode": "mutex",
                "mutex_domain": "dom",
                "assigned_arm": "arm_b",
                "priority_rank": 5,
                "layer_weight": 50,
            },
            {
                "exp_id": "exp_a",
                "layer_id": "l_a",
                "layer_mode": "mutex",
                "mutex_domain": "dom",
                "assigned_arm": "arm_a",
                "priority_rank": 5,
                "layer_weight": 80,
            },
        ]
        res = svc.arbitrate(cands, config_hash="cfg_v1")
        self.assertEqual(res.primary_winner.exp_id, "exp_a")

    def test_empty_candidates_raises_value_error(self) -> None:
        svc = CaliberOrthoMatrixService()
        with self.assertRaises(ValueError):
            svc.arbitrate([])


if __name__ == "__main__":
    unittest.main()
