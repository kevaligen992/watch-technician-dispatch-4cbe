"""Unit tests for watch_req_router subpackage."""

from __future__ import annotations

import unittest

from watch_calib_ab.watch_req_router import (
    ExperimentFlightWindow,
    WatchReqRouterService,
    detect_window_overlaps,
    is_within_half_open,
    parse_utc_epoch,
    salted_sha256_bucket,
)


class TestWatchReqRouter(unittest.TestCase):
    """Tests for horology text cleaning, salted bucketing, and half-open UTC windows."""

    def setUp(self) -> None:
        self.router = WatchReqRouterService()
        self.layers = [
            {
                "layer_id": "layer_ranker_ortho",
                "layer_mode": "orthogonal",
                "mutex_domain": "ranker_slot",
                "layer_salt": "salt_ranker_77c",
                "priority_rank": 10,
                "layer_weight": 70,
            },
            {
                "layer_id": "layer_sla_ortho",
                "layer_mode": "orthogonal",
                "mutex_domain": "sla_slot",
                "layer_salt": "salt_sla_52d",
                "priority_rank": 20,
                "layer_weight": 60,
            },
        ]
        self.experiments = [
            {
                "exp_id": "exp_caliber_rank_v1",
                "layer_id": "layer_ranker_ortho",
                "treatment_arm": "caliber_affinity_rerank",
                "control_arm": "control_baseline",
                "traffic_ratio": {"control_baseline": 0.5, "caliber_affinity_rerank": 0.5},
                "start_utc": "2026-06-01T08:00:00+08:00",
                "end_utc": "2026-07-01T00:00:00Z",
                "status": "ACTIVE",
                "target_complications": ["three_hand_date", "chronograph"],
            },
            {
                "exp_id": "exp_sla_v1",
                "layer_id": "layer_sla_ortho",
                "treatment_arm": "turnaround_balance_v1",
                "control_arm": "control_baseline",
                "traffic_ratio": {"control_baseline": 0.5, "turnaround_balance_v1": 0.5},
                "start_utc": "2026-06-01T00:00:00Z",
                "end_utc": "2026-07-01T00:00:00Z",
                "status": "ACTIVE",
                "target_complications": ["three_hand_date"],
            },
        ]

    def test_dirty_bom_zero_width_fullwidth_caliber_normalization(self) -> None:
        raw = {
            "request_id": "\ufeffREQ-SH-01\u200b",
            "dispatcher_id": "DISP\u200c-01",
            "caliber_raw": "　Ｃａｌ．３２３５　／　７０ｈ　",
            "complication": "three_hand_date",
            "target_cosc_sec_day": 2.0,
            "timestamp": "2026-06-15T12:00:00+08:00",
        }
        req = self.router.normalize_request(raw)
        self.assertEqual(req.request_id, "REQ-SH-01")
        self.assertEqual(req.dispatcher_id, "DISP-01")
        self.assertEqual(req.caliber_spec.caliber_code, "3235")
        self.assertEqual(req.caliber_spec.caliber_family, "INHOUSE_COAX_ROTOR")
        self.assertEqual(req.caliber_spec.precision_grade, "COSC")

    def test_half_open_utc_window_and_overlap_detection(self) -> None:
        start_utc = parse_utc_epoch("2026-06-01T08:00:00+08:00")
        end_utc = parse_utc_epoch("2026-07-01T00:00:00Z")
        self.assertEqual(start_utc, parse_utc_epoch("2026-06-01T00:00:00Z"))
        self.assertTrue(is_within_half_open(start_utc, start_utc, end_utc))
        self.assertFalse(is_within_half_open(end_utc, start_utc, end_utc))
        self.assertFalse(is_within_half_open(start_utc - 1, start_utc, end_utc))

        win_a = ExperimentFlightWindow(
            exp_id="exp_mutex_a",
            layer_id="layer_a",
            mutex_domain="high_comp",
            start_utc=parse_utc_epoch("2026-06-01T00:00:00Z"),
            end_utc=parse_utc_epoch("2026-06-20T00:00:00Z"),
            status="ACTIVE",
            treatment_arm="arm_a",
            control_arm="control_baseline",
            traffic_ratio={"control_baseline": 0.5, "arm_a": 0.5},
        )
        win_b = ExperimentFlightWindow(
            exp_id="exp_mutex_b",
            layer_id="layer_b",
            mutex_domain="high_comp",
            start_utc=parse_utc_epoch("2026-06-15T08:00:00+08:00"),
            end_utc=parse_utc_epoch("2026-06-30T00:00:00Z"),
            status="ACTIVE",
            treatment_arm="arm_b",
            control_arm="control_baseline",
            traffic_ratio={"control_baseline": 0.5, "arm_b": 0.5},
        )
        overlaps = detect_window_overlaps([win_a, win_b])
        self.assertEqual(len(overlaps), 1)
        self.assertEqual(overlaps[0].mutex_domain, "high_comp")
        self.assertGreater(overlaps[0].overlap_seconds, 0)

    def test_salted_sha256_deterministic_bucketing_orthogonal_layers(self) -> None:
        b1 = salted_sha256_bucket("salt_ranker_77c", "DISP-01:3235:REQ-1")
        b2 = salted_sha256_bucket("salt_ranker_77c", "DISP-01:3235:REQ-1")
        b3 = salted_sha256_bucket("salt_sla_52d", "DISP-01:3235:REQ-1")
        self.assertEqual(b1, b2)
        self.assertTrue(0 <= b1 < 10000)
        self.assertNotEqual(b1, b3)

    def test_complication_fallback_inference_and_cosc_grade(self) -> None:
        raw = {
            "request_id": "REQ-CHR-02",
            "dispatcher_id": "DISP-02",
            "caliber_raw": "Valjoux 7750",
            "complication": "unknown_custom",
            "target_cosc_sec_day": 1.0,
            "timestamp": "2026-06-10T10:00:00Z",
        }
        req = self.router.normalize_request(raw)
        self.assertEqual(req.caliber_spec.complication, "chronograph")
        self.assertEqual(req.caliber_spec.caliber_family, "VALJOUX_CHRONO")
        self.assertEqual(req.caliber_spec.precision_grade, "OBSERVATORY")

    def test_naive_timestamp_and_non_finite_logits_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.router.normalize_request(
                {
                    "request_id": "REQ-1",
                    "dispatcher_id": "DISP-1",
                    "caliber_raw": "ETA-2824-2",
                    "timestamp": "2026-06-15T12:00:00",
                }
            )
        with self.assertRaises(ValueError):
            self.router.normalize_request(
                {
                    "request_id": "REQ-2",
                    "dispatcher_id": "DISP-1",
                    "caliber_raw": "ETA-2824-2",
                    "timestamp": "2026-06-15T12:00:00Z",
                    "risk_logits": [1.0, float("nan")],
                }
            )

    def test_inactive_status_override_skips_layer(self) -> None:
        routed = self.router.route_request(
            raw_payload={
                "request_id": "REQ-3",
                "dispatcher_id": "DISP-3",
                "caliber_raw": "Cal.3235",
                "complication": "three_hand_date",
                "timestamp": "2026-06-15T10:00:00Z",
            },
            layers=self.layers,
            experiments=self.experiments,
            status_overrides={"exp_caliber_rank_v1": "TRIPPED"},
        )
        active_ids = {slot.exp_id for slot in routed.active_slots}
        self.assertNotIn("exp_caliber_rank_v1", active_ids)
        self.assertIn("exp_sla_v1", active_ids)
        self.assertTrue(any("exp_caliber_rank_v1:STATUS_TRIPPED" in s for s in routed.skipped_windows))


if __name__ == "__main__":
    unittest.main()
