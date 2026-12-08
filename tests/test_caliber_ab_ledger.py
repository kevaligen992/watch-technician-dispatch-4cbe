"""Unit tests for caliber_ab_ledger subpackage."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from watch_calib_ab.caliber_ab_ledger import CaliberAbLedgerService, verify_hash_chain
from watch_calib_ab.caliber_ortho_matrix import CaliberOrthoMatrixService
from watch_calib_ab.exp_wal_store import HorologyExpWalStore
from watch_calib_ab.rework_cap_breaker import ReworkCapBreakerService
from watch_calib_ab.watch_req_router import WatchReqRouterService


class TestCaliberAbLedger(unittest.TestCase):
    """Tests for SHA-256 hash-chained A/B ledger, tamper detection, and atomic export."""

    def _seed_two_records(self, ledger: CaliberAbLedgerService, cfg_hash: str) -> None:
        router = WatchReqRouterService()
        matrix = CaliberOrthoMatrixService(initial_config_hash=cfg_hash)
        layers = [
            {
                "layer_id": "layer_ranker_ortho",
                "layer_mode": "orthogonal",
                "mutex_domain": "ranker_slot",
                "layer_salt": "salt_rank",
                "priority_rank": 10,
                "layer_weight": 70,
            }
        ]
        exps = [
            {
                "exp_id": "exp_rank_v1",
                "layer_id": "layer_ranker_ortho",
                "treatment_arm": "caliber_affinity_rerank",
                "control_arm": "control_baseline",
                "traffic_ratio": {"control_baseline": 0.5, "caliber_affinity_rerank": 0.5},
                "start_utc": "2026-01-01T00:00:00Z",
                "end_utc": "2027-01-01T00:00:00Z",
                "status": "ACTIVE",
                "target_complications": ["three_hand_date"],
            }
        ]
        for idx in (1, 2):
            routed = router.route_request(
                {
                    "request_id": f"REQ-LED-{idx}",
                    "dispatcher_id": "DISP-LED",
                    "caliber_raw": "Cal.3235",
                    "complication": "three_hand_date",
                    "timestamp": "2026-06-15T10:00:00Z",
                },
                layers=layers,
                experiments=exps,
                config_hash=cfg_hash,
            )
            slot = routed.active_slots[0]
            mat = matrix.arbitrate(
                [
                    {
                        "exp_id": slot.exp_id,
                        "layer_id": slot.layer_id,
                        "layer_mode": slot.layer_mode,
                        "mutex_domain": slot.mutex_domain,
                        "assigned_arm": slot.assigned_arm,
                        "bucket_id": slot.bucket_id,
                        "priority_rank": slot.priority_rank,
                        "layer_weight": slot.layer_weight,
                    }
                ],
                config_hash=cfg_hash,
            )
            ledger.record_assignment(routed, mat)

    def test_hash_chain_continuity_and_tamper_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = HorologyExpWalStore(Path(tmp) / "ledger.sqlite3")
            ledger = CaliberAbLedgerService(store=store, initial_config_hash="cfg_1")
            self._seed_two_records(ledger, "cfg_1")

            entries = ledger.list_entries()
            self.assertEqual(len(entries), 2)
            self.assertEqual(entries[0].prev_hash, "0" * 64)
            self.assertEqual(entries[1].prev_hash, entries[0].entry_hash)
            self.assertTrue(ledger.verify_integrity().valid)

            tampered = [
                {
                    "seq": entries[0].seq,
                    "entry_id": entries[0].entry_id,
                    "event_kind": entries[0].event_kind,
                    "request_id": entries[0].request_id,
                    "exp_id": entries[0].exp_id,
                    "arm": "tampered_arm",
                    "config_hash": entries[0].config_hash,
                    "payload": entries[0].payload,
                    "prev_hash": entries[0].prev_hash,
                    "entry_hash": entries[0].entry_hash,
                }
            ]
            bad = verify_hash_chain(tampered)
            self.assertFalse(bad.valid)
            self.assertEqual(bad.broken_seq, entries[0].seq)

    def test_atomic_json_export_fsync_replace_no_leftover_tmp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            store = HorologyExpWalStore(tmp_dir / "export.sqlite3")
            ledger = CaliberAbLedgerService(store=store, initial_config_hash="cfg_exp")
            self._seed_two_records(ledger, "cfg_exp")

            export_file = tmp_dir / "out" / "ledger_snapshot.json"
            receipt = ledger.export_atomic_json(export_file)
            self.assertTrue(export_file.is_file())
            self.assertTrue(receipt.chain_valid)
            self.assertEqual(receipt.entry_count, 2)
            leftovers = [p for p in export_file.parent.iterdir() if p.name.startswith(".ledger_tmp_")]
            self.assertEqual(leftovers, [])
            parsed = json.loads(export_file.read_text(encoding="utf-8"))
            self.assertEqual(len(parsed["entries"]), 2)

    def test_summary_cache_hit_and_invalidation_on_config_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = HorologyExpWalStore(Path(tmp) / "cache.sqlite3")
            ledger = CaliberAbLedgerService(store=store, initial_config_hash="cfg_a")
            self._seed_two_records(ledger, "cfg_a")
            s1 = ledger.summarize_by_config_hash("cfg_a")
            s2 = ledger.summarize_by_config_hash("cfg_a")
            self.assertFalse(s1["cache_hit"])
            self.assertTrue(s2["cache_hit"])
            ledger.invalidate_cache("cfg_b", reason="rollout")
            s3 = ledger.summarize_by_config_hash("cfg_b")
            self.assertFalse(s3["cache_hit"])

    def test_breaker_trip_recorded_with_fallback_arm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = HorologyExpWalStore(Path(tmp) / "brk.sqlite3")
            ledger = CaliberAbLedgerService(store=store, initial_config_hash="cfg_b")
            breaker = ReworkCapBreakerService(initial_config_hash="cfg_b")
            decision = breaker.evaluate(
                exp_id="exp_chrono_v2",
                sample_size=100,
                rework_count=15,
                logits=[2.4, -0.3, -1.5],
                config_hash="cfg_b",
            )
            rec = ledger.record_breaker_trip(decision)
            self.assertEqual(rec.event_kind, "BREAKER_TRIP")
            self.assertEqual(rec.arm, "control_baseline")

    def test_export_to_directory_path_raises_value_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            store = HorologyExpWalStore(tmp_dir / "dir_err.sqlite3")
            ledger = CaliberAbLedgerService(store=store)
            with self.assertRaises(ValueError):
                ledger.export_atomic_json(tmp_dir)

    def test_empty_ledger_verifies_valid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = HorologyExpWalStore(Path(tmp) / "empty.sqlite3")
            ledger = CaliberAbLedgerService(store=store)
            res = ledger.verify_integrity()
            self.assertTrue(res.valid)
            self.assertEqual(res.checked_entries, 0)


if __name__ == "__main__":
    unittest.main()
