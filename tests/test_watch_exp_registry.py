"""Unit tests for watch_exp_registry subpackage."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from watch_calib_ab.caliber_ab_ledger import CaliberAbLedgerService
from watch_calib_ab.caliber_ortho_matrix import CaliberOrthoMatrixService
from watch_calib_ab.exp_wal_store import HorologyExpWalStore, StaleVersionError
from watch_calib_ab.rework_cap_breaker import ReworkCapBreakerService
from watch_calib_ab.watch_exp_registry import WatchExpRegistryService


SEED_EXPERIMENTS = [
    {
        "exp_id": "exp_tourbillon_master_v1",
        "layer_id": "layer_complication_mutex",
        "treatment_arm": "master_craftsman_boost",
        "control_arm": "control_baseline",
        "status": "ACTIVE",
    },
    {
        "exp_id": "exp_chrono_bench_v2",
        "layer_id": "layer_chronograph_train",
        "treatment_arm": "chrono_specialist_rerank",
        "control_arm": "control_baseline",
        "status": "ACTIVE",
    },
]


class TestWatchExpRegistry(unittest.TestCase):
    """Tests for WAL BEGIN IMMEDIATE optimistic locks, fallback paths, and cache invalidation."""

    def _build_registry(self, db_path: Path) -> tuple[HorologyExpWalStore, WatchExpRegistryService]:
        store = HorologyExpWalStore(db_path=db_path)
        matrix = CaliberOrthoMatrixService()
        breaker = ReworkCapBreakerService()
        ledger = CaliberAbLedgerService(store=store)
        registry = WatchExpRegistryService(
            store=store,
            matrix_service=matrix,
            breaker_service=breaker,
            ledger_service=ledger,
        )
        registry.bootstrap_seed(SEED_EXPERIMENTS)
        return store, registry

    def test_stale_expected_version_rejected_and_blocker_path_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            blocker = tmp_dir / "blocker_regular_file"
            blocker.write_text("obstruct directory creation", encoding="utf-8")
            blocked_db = blocker / "nested.sqlite3"
            store, registry = self._build_registry(blocked_db)
            self.addCleanup(lambda: Path(store.active_path).unlink(missing_ok=True))

            status = registry.current_status()
            self.assertTrue(status.degraded_mode)
            self.assertNotEqual(status.active_path, str(blocked_db))

            receipt = registry.transition(
                exp_id="exp_chrono_bench_v2",
                action="TRIP",
                expected_version=status.version,
                reason="rework_spike",
            )
            self.assertEqual(receipt.new_version, status.version + 1)

            with self.assertRaises(StaleVersionError):
                registry.transition(
                    exp_id="exp_chrono_bench_v2",
                    action="ROLLBACK",
                    expected_version=status.version,
                    reason="stale_attempt",
                )

    def test_transition_updates_config_hash_and_invalidates_three_caches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "registry.sqlite3"
            _, registry = self._build_registry(db_path)
            old_hash = registry.current_status().config_hash

            registry.matrix_service.arbitrate(
                [
                    {
                        "exp_id": "exp_tourbillon_master_v1",
                        "layer_id": "layer_complication_mutex",
                        "layer_mode": "mutex",
                        "mutex_domain": "high_complication_dispatch",
                        "assigned_arm": "master_craftsman_boost",
                        "priority_rank": 1,
                        "layer_weight": 100,
                    }
                ],
                config_hash=old_hash,
            )
            registry.breaker_service.evaluate(
                exp_id="exp_tourbillon_master_v1",
                sample_size=50,
                rework_count=1,
                logits=[2.4, -0.3, -1.5],
                config_hash=old_hash,
            )
            registry.ledger_service.summarize_by_config_hash(old_hash)

            self.assertEqual(registry.matrix_service.cache_stats().entry_count, 1)
            self.assertEqual(registry.breaker_service.cache_stats().entry_count, 1)
            self.assertEqual(registry.ledger_service.cache_stats().cached_summaries, 1)

            receipt = registry.transition(
                exp_id="exp_chrono_bench_v2",
                action="ROLLBACK",
                expected_version=1,
                reason="manual_rollback",
            )
            self.assertNotEqual(receipt.config_hash, old_hash)
            self.assertEqual(receipt.invalidated_caches["caliber_ortho_matrix"], 1)
            self.assertEqual(receipt.invalidated_caches["rework_cap_breaker"], 1)
            self.assertEqual(receipt.invalidated_caches["caliber_ab_ledger"], 1)
            alignment = registry.verify_cache_alignment()
            self.assertTrue(alignment.all_aligned)
            self.assertEqual(alignment.persisted_config_hash, receipt.config_hash)

    def test_apply_breaker_trips_persists_tripped_status_and_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "trip.sqlite3"
            _, registry = self._build_registry(db_path)
            decision = registry.breaker_service.evaluate(
                exp_id="exp_chrono_bench_v2",
                sample_size=100,
                rework_count=15,
                logits=[2.4, -0.3, -1.5],
                config_hash=registry.current_status().config_hash,
            )
            self.assertTrue(decision.tripped)
            receipts = registry.apply_breaker_trips([decision])
            self.assertEqual(len(receipts), 1)
            self.assertEqual(receipts[0].new_status, "TRIPPED")
            exp_row = registry.get_experiment("exp_chrono_bench_v2")
            self.assertIsNotNone(exp_row)
            self.assertEqual(exp_row["status"], "TRIPPED")
            self.assertGreaterEqual(len(registry.ledger_service.list_entries()), 1)

    def test_invalid_transition_action_raises_value_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, registry = self._build_registry(Path(tmp) / "invalid.sqlite3")
            with self.assertRaises(ValueError):
                registry.transition("exp_chrono_bench_v2", "DESTROY", expected_version=1)

    def test_inventory_summary_counts_match_transitions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, registry = self._build_registry(Path(tmp) / "inv.sqlite3")
            registry.transition("exp_chrono_bench_v2", "PAUSE", expected_version=1, reason="maintenance")
            inv = registry.summarize_inventory()
            self.assertEqual(inv.total_experiments, 2)
            self.assertEqual(inv.active_count, 1)
            self.assertEqual(inv.paused_count, 1)

    def test_concurrent_begin_immediate_serializes_updates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "concurrent.sqlite3"
            _, reg_a = self._build_registry(db_path)
            store_b = HorologyExpWalStore(db_path=db_path)
            reg_b = WatchExpRegistryService(
                store=store_b,
                matrix_service=CaliberOrthoMatrixService(),
                breaker_service=ReworkCapBreakerService(),
                ledger_service=CaliberAbLedgerService(store=store_b),
            )
            r1 = reg_a.transition("exp_chrono_bench_v2", "TRIP", expected_version=1, reason="worker_a")
            self.assertEqual(r1.new_version, 2)
            with self.assertRaises(StaleVersionError):
                reg_b.transition("exp_tourbillon_master_v1", "TRIP", expected_version=1, reason="worker_b")


if __name__ == "__main__":
    unittest.main()
